"""Обратимое удаление небольшими порциями с журналом на случай остановки процесса.

Имена временных файлов фиксируются до переименования. Состояние committed
меняется в одной транзакции с индексом. После обрыва до коммита возвращаем
файлы, после коммита заканчиваем очистку. Файлы остаются на том же диске.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat

from ..errors import JobCancelled, StorageError
from ..logging_setup import get_logger

log = get_logger("retention")
PAGE_SIZE = 100


def _paths(svc, account_id, token, mid, rel):
    if not re.fullmatch("[0-9a-f]{32}", token):
        raise StorageError("Повреждена запись журнала очистки.")
    path = svc.store.message_path(account_id, rel)
    tmp = os.path.join(os.path.dirname(path), f".ma-retiring-{token}-{int(mid)}")
    return path, tmp


def _finish(svc, token):
    """Повторный вызов безопасен, в том числе после частичного возврата файлов."""
    with svc.db.transaction() as conn:
        batch = conn.execute("SELECT * FROM retention_batches WHERE token=?", (token,)).fetchone()
        if not batch:
            return
        for mid, rel in json.loads(batch["paths"]):
            original, tmp = _paths(svc, batch["account_id"], token, mid, rel)
            try:
                info = os.lstat(tmp)
            except FileNotFoundError:
                # Если нет самой папки, мог пропасть диск. Сохраняем запись для повтора.
                os.stat(os.path.dirname(tmp))
                if not batch["committed"] and not stat.S_ISREG(os.lstat(original).st_mode):
                    raise StorageError("Вместо временного файла очистки найден объект другого типа.")
                continue
            if not stat.S_ISREG(info.st_mode):
                raise StorageError("Вместо временного файла очистки найден объект другого типа.")
            if batch["committed"]:
                os.unlink(tmp)
            else:
                try:
                    os.lstat(original)
                except FileNotFoundError:
                    os.rename(tmp, original)
                else:
                    raise StorageError(f"Имя восстанавливаемого файла уже занято. Сохранены оба файла: {tmp}")
        conn.execute("DELETE FROM retention_batches WHERE token=?", (token,))


def recover(svc, account_id=None):
    """При запуске восстановить все порции, в задании — только порции своего ящика."""
    sql = "SELECT token FROM retention_batches"
    rows = (svc.db.query(sql) if account_id is None else
            svc.db.query(sql + " WHERE account_id=?", (account_id,)))
    for row in rows:
        _finish(svc, row["token"])


def retire_page(ctx, acc, days, cutoff, rows):
    """Зафиксировать удаление только тех писем, которые по-прежнему подлежат очистке."""
    from .. import cases
    from .jobs import purge_retention_days

    svc = ctx.services
    db = svc.db
    token = secrets.token_hex(16)
    paths = []
    for row in rows:
        mid, rel = int(row["id"]), row["stored_path"]
        try:
            path, _ = _paths(svc, acc.id, token, mid, rel)
            if stat.S_ISREG(os.lstat(path).st_mode):
                paths.append((mid, rel))
        except (StorageError, OSError) as exc:
            log.warning("Не удалось проверить файл письма %s для очистки: %s", mid, exc)
    failed = len(rows) - len(paths)
    if not paths:
        return 0, 0, 0, failed
    db.execute("INSERT INTO retention_batches(token, account_id, paths) VALUES(?,?,?)",
               (token, acc.id, json.dumps(paths)))
    done, freed = [], 0
    try:
        with db.transaction() as conn:
            # Запуск recovery в другом процессе между подготовкой и транзакцией.
            if not conn.execute("SELECT 1 FROM retention_batches WHERE token=?", (token,)).fetchone():
                raise StorageError("Запись журнала очистки уже обработана. Повторите очистку.", retryable=True)
            if db.is_pg:
                conn.execute("SELECT id FROM accounts WHERE id=? FOR UPDATE", (acc.id,))
            fresh = db.get_account(acc.id)
            if not fresh:
                return None
            current_days, scopes = purge_retention_days(svc, fresh)
            if current_days != days:
                return None
            ids = [mid for mid, _ in paths]
            marks = ",".join("?" * len(ids))
            current = conn.execute(
                f"SELECT id, stored_path, size FROM messages WHERE account_id=? AND id IN ({marks}) "
                "AND internaldate<>'' AND internaldate<?" + (" FOR UPDATE" if db.is_pg else ""),
                (acc.id, *ids, cutoff)).fetchall()
            eligible = {(int(r["id"]), r["stored_path"]): r["size"] for r in current}
            keep = cases.protected_ids(svc, scopes, acc.id, ids) if scopes else set()
            for mid, rel in paths:
                if ctx.is_cancelled():
                    raise JobCancelled("Очистка отменена пользователем.")
                if mid in keep or (mid, rel) not in eligible:
                    continue
                path, tmp = _paths(svc, acc.id, token, mid, rel)
                try:
                    if not stat.S_ISREG(os.lstat(path).st_mode):
                        failed += 1
                        continue
                    os.rename(path, tmp)
                except OSError as exc:
                    log.warning("Не удалось переместить письмо %s для очистки: %s", mid, exc)
                    failed += 1
                    continue
                done.append(mid)
                freed += eligible[mid, rel] or 0
            if done and db.retire_message_indexes(done, conn=conn) != len(done):
                raise StorageError("Во время очистки изменился индекс. Удаление отменено.")
            staged = [(mid, rel) for mid, rel in paths if mid in done]
            conn.execute("UPDATE retention_batches SET committed=1, paths=? WHERE token=?",
                         (json.dumps(staged), token))
        return len(done), freed, len(keep), failed
    finally:
        _finish(svc, token)
