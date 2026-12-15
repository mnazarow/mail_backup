"""Ротация локальных версий GFS. Удалять можно только файлы из проверенного плана."""
from __future__ import annotations

import hashlib
import hmac
import os
from datetime import date, datetime, timezone
from pathlib import Path

from ..errors import StorageError, ValidationError
from . import cold, history


def _eligible(svc, aid, conn):
    """Под блокировкой ящика повторно исключить ручные и судебные удержания."""
    from .. import assurance
    assurance.require_safe(svc, aid, conn)
    identity = history._source(svc, aid, conn)
    history._stable(svc, aid)
    until = conn.execute("SELECT hold_until FROM accounts WHERE id=?", (aid,)).fetchone()[0]
    if until:
        try:
            held = date.fromisoformat(until) >= date.today()
        except (TypeError, ValueError):
            held = True
        if held:
            raise ValidationError("На ящик наложено удержание. Удаление версий запрещено.")
    # Даже для удержания отдельных писем сохраняем версии целиком. Старые
    # письма могут уже отсутствовать в индексе, условия дела не проверить.
    if (conn.execute("SELECT 1 FROM case_holds WHERE account_id=?", (aid,)).fetchone()
            or conn.execute("SELECT 1 FROM case_custodians cc JOIN cases c ON c.id=cc.case_id "
                            "WHERE cc.account_id=? AND c.status='open' AND c.hold=1", (aid,)).fetchone()):
        raise ValidationError("Открыто дело с удержанием. Удаление версий запрещено.")
    return identity


def _expire(points, policy):
    """По одной последней версии за занятый период, независимо для каждого источника."""
    seen: dict[str, list[set]] = {}
    expired = []
    now = datetime.now(timezone.utc)
    for entry in points:  # list_points выдаёт от новых к старым
        if entry.get("damaged"):
            raise StorageError("Нарушена подпись версии. Очистка остановлена.")
        stamp = datetime.fromisoformat(entry["created_at"]).astimezone(timezone.utc)
        if stamp > now:
            raise StorageError("Обнаружена версия из будущего. Проверьте время службы.")
        periods = [stamp.date(), tuple(stamp.isocalendar()[:2]), (stamp.year, stamp.month), stamp.year]
        buckets = seen.setdefault(entry["source"], [set() for _ in policy])
        keep = False
        for period, used, limit in zip(periods, buckets, policy, strict=True):
            if len(used) < limit and period not in used:
                used.add(period)
                keep = True
        if not keep:
            expired.append(entry["point"])
    return expired


def _confirm(svc, root, vault, files):
    if history._vault(svc, root) != vault:
        raise StorageError("Изменился каталог хранилища.")
    for name, token in files.items():
        if cold._stat(cold._path(vault, name)) != token:
            raise StorageError("Изменился состав файлов. Повторите расчёт.")


def prune(svc, root, account_id, *, daily=7, weekly=4, monthly=12, yearly=3,
          dry_run=True, expected_plan=None):
    """Учитываем все ящики и все блоки MIME. Неподписанные файлы никогда не удаляем."""
    aid = history._check_account(account_id)
    limits = (daily, weekly, monthly, yearly)
    if any(type(i) is not int or not 0 <= i <= 10000 for i in limits) or not any(limits):
        raise ValidationError("Укажите от 0 до 10000 периодов. Хотя бы один срок должен быть положительным.")
    if not dry_run and not expected_plan:
        raise ValidationError("Укажите --expected-plan с отпечатком предварительного расчёта.")
    with history.store_lock(root, exclusive=True):
        vault = history._vault(svc, root)
        if not svc.db.get_meta(history._marker_key(root)):
            raise StorageError("Очистка разрешена только в подтверждённом хранилище.")
        with svc.db.transaction() as conn:
            source = _eligible(svc, aid, conn)
        directory = history._point_dir(vault, aid)
        if not directory.is_dir():
            raise ValidationError("Для ящика ещё нет версий.")
        # Замок уже исключительный. Повторно брать общий замок того же каталога нельзя.
        entries = history._list_points(svc, vault, aid)
        expired = _expire(entries, limits)
        _, files, _, _ = cold._inventory(svc, root)
        retained = files
        if expired:
            _, retained, _, _ = cold._inventory(svc, root, exclude={(aid, point) for point in expired})
        remove = sorted(files.keys() - retained.keys())
        # Не затрагиваем блоки, происхождение которых неизвестно, и файлы других ящиков.
        expected = {f"points/{aid}/{point}.{suffix}" for point in expired for suffix in ("idx", "json")}
        if {name for name in remove if not name.startswith("objects/")} != expected:
            raise StorageError("Не удалось подтвердить точный состав удаляемых версий.")
        marker = (vault / "identity").read_bytes().hex()
        plan = hashlib.sha256(history._json([str(Path(root).resolve()), marker, aid, source, limits, expired]))
        for name in sorted(files):
            plan.update(history._json([name, files[name], name in retained]))
        digest = plan.hexdigest()
        result = {"account_id": aid, "dry_run": dry_run, "plan_hash": digest, "expired": expired,
                  "kept": len(entries) - len(expired), "objects": len(remove) - len(expected),
                  "bytes": sum(files[n][2] for n in remove), "deleted": 0}
        if dry_run:
            return result
        if (not isinstance(expected_plan, str) or not expected_plan.isascii()
                or not hmac.compare_digest(digest, expected_plan)):
            raise ValidationError("План очистки изменился. Повторите расчёт.")
        if not remove:
            return result
        _confirm(svc, root, vault, files)
        if any(os.stat(cold._path(vault, name)).st_nlink != 1 for name in remove):
            raise StorageError("У удаляемых файлов есть другие жёсткие ссылки. Очистка запрещена.")
        detail = f"#{aid} {digest}, версий: {len(expired)}, файлов: {len(remove)}"
        svc.db.add_audit("cli", "history_prune_start", detail)
        with svc.db.transaction() as conn:
            if _eligible(svc, aid, conn) != source or history._vault(svc, root) != vault:
                raise StorageError("Источник или хранилище изменились. Повторите расчёт.")
            # Сначала снимаем с публикации все истёкшие точки. Даже при отказе
            # питания ни одна оставшаяся квитанция не потеряет свой индекс/блок.
            for ext in ("json", "idx", "objects"):
                changed = set()
                for name in remove:
                    if not (name.startswith("objects/") if ext == "objects" else name.endswith("." + ext)):
                        continue
                    path = cold._path(vault, name)
                    if cold._stat(path) != files[name] or os.stat(path).st_nlink != 1:
                        raise StorageError("Файл изменился или имеет другие жёсткие ссылки. Очистка остановлена.")
                    path.unlink()
                    changed.add(path.parent)
                for parent in changed:
                    history._sync_dir(parent)
            result["deleted"] = len(expired)
            store = hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:20]
            conn.executemany("DELETE FROM meta WHERE key=?", ((f"history_proof:{store}:{aid}:{p}",) for p in expired))
        svc.db.add_audit("cli", "history_prune_complete", detail)
        return result
