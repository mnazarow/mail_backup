"""Управление независимыми версиями ящиков из очереди, расписания и панели администратора."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from . import assurance, monitoring
from .database import Database
from .errors import JobCancelled, MailArchiverError, StorageError, ValidationError
from .logging_setup import get_logger
from .models import Account, JobStatus, JobType
from .replica import history
from .replica import runner
from .storage.crypto import StorageCipher
from .storage.maildir_store import MaildirStore

log = get_logger("recovery")
PROVIDERS = ("gmail", "graph", "ews", "caldav", "carddav", "sieve", "acl")


def roots(svc):
    """Администратор машины заранее разрешает места через config.yaml."""
    out: dict[str, Path] = {}
    for name in svc.cfg.get("history", "roots", []):
        p = Path(name)
        if not p.is_absolute() or p.is_symlink() or ".." in p.parts:
            raise ValidationError("Для хранения версий нужен абсолютный путь без символьной ссылки.")
        path = p.resolve()
        data = Path(svc.cfg.data_dir).resolve()
        if path.is_relative_to(data) or data.is_relative_to(path):
            raise ValidationError("Версии следует хранить вне рабочего каталога данных.")
        if any(path.is_relative_to(prior) or prior.is_relative_to(path) for prior in out.values()):
            raise ValidationError("Каталоги версий не должны содержать друг друга.")
        key = hashlib.sha256(str(path).encode()).hexdigest()[:20]
        out[key] = path
    return out


def select(svc, store):
    options = roots(svc)
    if store not in options:
        raise ValidationError("Это хранилище не настроено. Проверьте history.roots.")
    return options[store], [v for k, v in options.items() if k != store]


def _source(svc, aid):
    acc = svc.require_account(aid)
    return svc.db._imap_key(acc.host, acc.port, acc.username, acc.server_id)


def _plan(svc, aid, options):
    token = json.dumps([_source(svc, aid), _source(svc, options['target_id']), aid, options],
                       sort_keys=True, ensure_ascii=True).encode()
    return hmac.new(svc.db.secret.derive("history-preview-v1"), token, hashlib.sha256).hexdigest()


def preview(svc, aid, store, point, *, mid=None, folder=None, target_id=None, prefix=""):
    root, peers = select(svc, store)
    opts = dict(mid=mid, folder=folder, target_id=target_id or aid, prefix=prefix)
    svc.require_account(opts["target_id"])
    before = _source(svc, opts["target_id"])
    result = history.restore(svc, root, aid, point, peers=peers, dry_run=True, **opts)
    if before != _source(svc, opts["target_id"]):
        raise ValidationError("Целевой ящик изменился. Повторите расчёт.")
    opts.update(point=result["point"], store=store, start=int(time.time()), planned=result["planned"],
                plan_hash=result["plan_hash"])
    return {**result, "selection": opts, "token": _plan(svc, aid, opts)}


def validate_plan(svc, aid, selection, token):
    if not hmac.compare_digest(_plan(svc, aid, selection), token):
        raise ValidationError("Изменился ящик или отбор. Повторите предварительный расчёт.")
    if not 0 <= time.time() - selection["start"] <= 1800:
        raise ValidationError("Предварительный расчёт устарел. Запустите его ещё раз.")
    select(svc, selection["store"])


def enqueue(svc, aid, operation, params, actor):
    target = aid
    if operation == "restore":
        validate_plan(svc, aid, params["selection"], params["token"])
        target = params["selection"]["target_id"]
    source = _source(svc, aid)
    kind = JobType.NATIVE if operation == "native" else JobType.HISTORY
    jid = svc.queue.enqueue(kind, target, dict(params, operation=operation, origin=aid, identity=source),
                            priority=1 if operation == "restore" else 7, created_by=actor)
    svc.db.add_audit(actor, "history_" + operation, f"#{jid}, {aid} → {target}")
    return jid


def schedule(svc):
    configured = roots(svc)
    active = {(j["type"], j["account_id"]) for j in svc.db.active_jobs()}
    ids = []
    for acc in svc.db.list_accounts(only_enabled=True):
        if configured and (JobType.HISTORY, acc.id) not in active:
            ids.append(enqueue(svc, acc.id, "capture", {"stores": list(configured)}, "scheduler"))
    for rule in svc.cfg.get("history", "native", []):
        num, _, provider = rule.partition(":")
        if not num.isdecimal() or len(num) > 18 or provider not in PROVIDERS:
            log.warning("Неверная запись в history.native")
            continue
        account = svc.db.get_account(int(num))
        if account and account.enabled and (JobType.NATIVE, account.id) not in active:
            ids.append(enqueue(svc, account.id, "native", {"provider": provider}, "scheduler"))
    return ids


def _cold_dest(svc):
    cfg = runner.settings(svc)
    if not cfg["enabled"] or not svc.cfg.get("history", "cold_cron", ""):
        raise ValidationError("Внешняя копия версий отключена.")
    return hashlib.sha256(runner.fingerprint(cfg).encode()).hexdigest()


def schedule_cold(svc):
    from .replica import cold

    if not svc.rt("replica", "enabled") or not svc.cfg.get("history", "cold_cron", ""):
        return
    if any(j["type"] == JobType.COLD for j in svc.db.active_jobs()):
        return
    stores = list(roots(svc))
    # Исчезновение каталога после успешной выгрузки не должно тихо отключить контроль.
    if cold.native_present(svc) or svc.cfg.get("history", "native", []) or svc.db.get_meta("history_cold_native"):
        stores.append("native")
    if stores:
        # Запускать после уже ожидающих заданий создания локальных версий.
        jid = svc.queue.enqueue(JobType.COLD, None, {"stores": stores, "target": _cold_dest(svc)},
                                priority=8, created_by="scheduler")
        svc.db.add_audit("scheduler", "history_cold", f"#{jid}")
        return jid


def run_cold(ctx):
    from .replica import cold
    svc, stores = ctx.services, ctx.params["stores"]
    completed = 0
    for i, key in enumerate(stores):
        if ctx.is_cancelled():
            raise JobCancelled("Копирование версий отменено.")
        if ctx.params["target"] != _cold_dest(svc):
            raise ValidationError("Изменилось назначение внешней копии.")
        if key != "native":
            select(svc, key)
        ctx.progress(i, len(stores), f"Хранилище {i+1} из {len(stores)}")
        try:
            result = cold.push(svc, key, apply=True, cancelled=ctx.is_cancelled, expected_target=ctx.params["target"])
            # Публикуем сведения обо всех ящиках одной записью только после проверки
            # внешней квитанции. При ошибке предыдущие подтверждённые данные остаются.
            stamp = {**result["coverage"], "transferred_at": svc.now_iso()}
            svc.db.set_meta("history_cold_" + key, json.dumps(stamp))
            completed += 1
        except JobCancelled:
            raise
        except Exception as exc:
            ctx.event("ERROR", f"Хранилище {i+1}: {type(exc).__name__}")
    if not completed:
        raise StorageError("Не удалось скопировать версии во внешнее хранилище.")
    return {"summary": f"Скопировано хранилищ: {completed} из {len(stores)}.",
            "final_status": JobStatus.SUCCESS if completed == len(stores) else JobStatus.PARTIAL}


def _trial(svc, aid, root, point, cancelled):
    """Реально восстановить ящик во временную SQLite без доступа к исходным EML."""
    started = time.monotonic()
    info = history._select(svc, root, aid, point)
    with tempfile.TemporaryDirectory(prefix="ma-history-drill-") as area:
        # Метаданные остаются в памяти. Временные письма на диске всегда зашифрованы.
        db = Database(":memory:", svc.db.secret, wal=False)
        try:
            db.init_schema()
            target = db.create_account(Account(name="trial", host="trial.invalid", username="trial"))
            store = MaildirStore(area, compress=False, min_free_mb=500, fsync=True, verify_after_write=True)
            store.cipher = svc.store.cipher or StorageCipher(os.urandom(32))
            store.encrypt = True
            scratch = SimpleNamespace(db=db, store=store, cfg=svc.cfg, rt=svc.rt)
            result = history.restore(scratch, root, aid, info["point"], target_id=target,
                                     prefix="trial", dry_run=False, cancelled=cancelled)
            if result["restored"] != info["messages"] or result["conflicts"]:
                raise StorageError("При пробном восстановлении число писем не совпало с описью.")
            count, last = 0, 0
            while True:
                rows = db.messages_after_id(target, last, limit=500)
                if not rows:
                    break
                for row in rows:
                    if cancelled():
                        raise JobCancelled("Пробное восстановление отменено.")
                    store.verify_message(target, row)
                    last = int(row["id"])
                    count += 1
            if count != info["messages"]:
                raise StorageError("Число проверенных писем отличается от описи.")
        finally:
            db.close_all()
    return {"verified": count, "bytes": info["bytes"], "point": info["point"],
            "source": info["source"], "index_sha256": info["index_sha256"],
            "created_at": info["created_at"], "at": svc.now_iso(), "seconds": round(time.monotonic()-started, 3)}


def _trial_signature(svc, store, aid, data):
    return hmac.new(svc.db.secret.derive("history-trial-v1"), history._json([store, aid, data]),
                    hashlib.sha256).hexdigest()


def _record_trial(svc, store, aid, result):
    stamp = json.dumps({"test": result, "signature": _trial_signature(svc, store, aid, result)})
    svc.db.set_meta(f"history_proof:{store}:{aid}:{result['point']}", stamp)
    svc.db.set_meta(f"history_trial_{store}_{aid}", stamp)
    assurance.trial(svc, aid, store, result)


def _attempt_trial(svc, store, aid, root, point, cancelled):
    # При сбое или прерывании не показывать прежнюю квитанцию как текущую.
    # Неудачная проверка старой точки не должна отменять проверку новой.
    current = f"history_trial_{store}_{aid}"
    proof = f"history_proof:{store}:{aid}:{point}"
    with svc.db.transaction() as conn:
        conn.execute("DELETE FROM meta WHERE key=? AND value=(SELECT value FROM meta WHERE key=?)",
                     (current, proof))
        conn.execute("DELETE FROM meta WHERE key=?", (proof,))
    result = _trial(svc, aid, root, point, cancelled)
    _record_trial(svc, store, aid, result)
    return result


def _proof(svc, store, aid, value, source, point=None):
    try:
        saved = json.loads(value)
        test = saved["test"]
        if (isinstance(test, dict) and source and test.get("source") == source
                and hmac.compare_digest(saved["signature"], _trial_signature(svc, store, aid, test))
                and (not point or (point["point"] == test["point"]
                                   and point["index_sha256"] == test["index_sha256"]))):
            return test
    except (KeyError, ValueError, TypeError):
        pass
    return None


def catalog(svc, root, aid, store):
    entries = history.list_points(svc, root, aid)
    source = _source(svc, aid)
    prefix = f"history_proof:{store}:{aid}:"
    proofs = {r["key"]: r["value"] for r in svc.db.query(
        "SELECT key,value FROM meta WHERE key LIKE ?", (prefix + "%",))}
    items = []
    for p in entries:
        if not p.get("damaged"):
            test = _proof(svc, store, aid, proofs.get(prefix + p["point"]), source, p)
            items.append({**p, "current_source": p["source"] == source, "trial": test})
    return {"items": items, "damaged": [p["point"] for p in entries if p.get("damaged")]}


def _capture(ctx, aid, keys):
    svc = ctx.services
    if not keys:
        raise ValidationError("Нет настроенных хранилищ версий.")
    cfg = svc.cfg.section("history")
    done, errors = [], []
    for i, key in enumerate(keys):
        if ctx.is_cancelled():
            raise JobCancelled("Создание версии остановлено.")
        ctx.progress(i, len(keys), f"Хранилище {i+1} из {len(keys)}")
        try:
            root, peers = select(svc, key)
            if cfg["heal_live"]:
                previous = history.list_points(svc, root, aid)
                if previous and previous[0].get("damaged"):
                    errors.append(key)
                    ctx.event("WARNING", "Предыдущая версия повреждена. Автоматическое исправление пропущено.")
                elif previous and previous[0]["source"] == _source(svc, aid):
                    check = history.verify(svc, root, aid, previous[0]["point"], repair=True, heal_live=True,
                                           peers=peers, cancelled=ctx.is_cancelled)
                    if check["live_repaired"] or check["repaired"]:
                        ctx.event("INFO", f"Исправлено файлов: {check['live_repaired']+check['repaired']}")
                    if not check["ok"]:
                        errors.append(key)
                        ctx.event("WARNING", "Предыдущая версия не прошла проверку.")
            entry = history.capture(svc, root, aid, peers=peers, cancelled=ctx.is_cancelled)
            if cfg["verify_after"]:
                verification = history.verify(svc, root, aid, entry["point"], peers=peers, cancelled=ctx.is_cancelled)
                if not verification["ok"]:
                    raise StorageError("Новая версия не прошла проверку.")
            if cfg["trial_after"]:
                trial = _attempt_trial(svc, key, aid, root, entry["point"], ctx.is_cancelled)
                if trial["seconds"] > cfg["rto_minutes"] * 60:
                    errors.append(key)
                    ctx.event("WARNING", "Время пробного восстановления превысило заданное RTO.")
            done.append({k: entry[k] for k in ("point", "messages", "bytes", "reused", "stored_bytes",
                                                "compression", "new_blocks", "reused_blocks")})
            stamp = {k: entry[k] for k in ("point", "source", "created_at", "index_sha256")}
            svc.db.set_meta(f"history_capture_{key}_{aid}", json.dumps(stamp))
        except JobCancelled:
            raise
        except (OSError, MailArchiverError, ValueError) as exc:
            errors.append(key)
            ctx.event("ERROR", f"Хранилище {i+1}: {exc}")
    if not done:
        raise StorageError("Не удалось создать подтверждённую версию ни в одном хранилище.")
    return {"summary": f"Создано версий: {len(done)} из {len(keys)}.", "points": done,
            "final_status": JobStatus.PARTIAL if errors else JobStatus.SUCCESS}


def run_job(ctx):
    svc, args = ctx.services, ctx.params
    op, aid = args["operation"], args["origin"]
    if "grant_id" in args:
        from . import control
        user = svc.db.get_user_by_id(args["grantee"])
        if not user or user["disabled"]:
            raise ValidationError("Пользователь недоступен.")
        grant = control.require(svc, dict(user), args["grant_id"], ("recovery",))
        if (int(grant["scope"]) != aid or ctx.account_id != aid or op not in ("trial", "restore")
                or (op == "restore" and args["selection"]["prefix"] != f"Recovered-{args['grant_id']}")):
            raise ValidationError("Параметры задания выходят за пределы разрешения.")
    if _source(svc, aid) != args["identity"]:
        raise ValidationError("Источник ящика изменился. Создайте задание заново.")
    if ctx.is_cancelled():
        raise JobCancelled("Задание отменено.")
    if op == "assurance":
        result = assurance.run(svc, aid, strong=args.get("strong", False), cancelled=ctx.is_cancelled)
        return {**result, "final_status": JobStatus.PARTIAL if result["blocked"] else JobStatus.SUCCESS}
    if op == "native":
        from .native import backup
        if args["provider"] not in PROVIDERS or not svc.require_account(aid).enabled:
            raise ValidationError("Неизвестный источник резервного копирования.")
        result = backup(svc, aid, args["provider"], full=args.get("full", False), cancelled=ctx.is_cancelled)
        return {**result, "summary": f"Обработано объектов: {result['items']}."}
    if op == "capture":
        return _capture(ctx, aid, args["stores"])
    if op == "restore":
        opts = dict(args["selection"])
        validate_plan(svc, aid, opts, args["token"])
        root, peers = select(svc, opts.pop("store"))
        planned = opts.pop("planned")
        opts["expected_plan"] = opts.pop("plan_hash")
        opts.pop("start")
        if opts["target_id"] != ctx.account_id:
            raise ValidationError("Неверный получатель восстановления.")
        check = history.restore(svc, root, aid, **opts, peers=peers, dry_run=True, cancelled=ctx.is_cancelled)
        if check["planned"] != planned:
            raise ValidationError("Объём восстановления изменился. Повторите расчёт.")
        result = history.restore(svc, root, aid, **opts, peers=peers, dry_run=False, cancelled=ctx.is_cancelled)
        return {**result, "summary": f"Восстановлено: {result['restored']}. Конфликтов: {result['conflicts']}.",
                "final_status": JobStatus.PARTIAL if result['conflicts'] else JobStatus.SUCCESS}
    root, peers = select(svc, args["store"])
    if op == "trial":
        result = _attempt_trial(svc, args["store"], aid, root, args["point"], ctx.is_cancelled)
        return {**result, "summary": f"Восстановлено и проверено во временном ящике: {result['verified']}."}
    if op not in ("verify", "heal"):
        raise ValidationError("Неизвестный вид проверки.")
    result = history.verify(svc, root, aid, args["point"], peers=peers, repair=op == "heal",
                            heal_live=True, cancelled=ctx.is_cancelled)
    errors = result['bad'] + result['live_bad']
    return {**result, "summary": f"Ошибок: {errors}. Исправлено: {result['repaired'] + result['live_repaired']}.",
            "final_status": JobStatus.SUCCESS if result["ok"] else JobStatus.PARTIAL}


def savings(svc):
    """Оценка до сжатия. Не читаем содержимое EML, не даём оснований для удаления."""
    row = svc.db.query_one("""
        SELECT COALESCE(SUM(n),0) AS total, COUNT(*) AS unique_count,
               COALESCE(SUM(n*size),0) AS logical_size, COALESCE(SUM((n-1)*size),0) AS saved
        FROM (SELECT sha256, size, COUNT(*) AS n FROM messages
              WHERE LENGTH(sha256)=64 AND size>0 GROUP BY sha256,size) AS copies""")
    return {k: int(row[k]) for k in ("total", "unique_count", "logical_size", "saved")}


def _available(svc, root):
    """Пустой каталог после отключения уже знакомого диска не считается доступным."""
    try:
        history._vault(svc, root)
    except (OSError, MailArchiverError):
        return False
    return True


def _coverage(svc, keys):
    """Учитывать только подтверждения для действующего места реплики и того же источника."""
    verified: dict[tuple[str, int], dict] = {}
    marker = svc.db.get_meta(runner._META_MARKER)
    if not keys or not marker:
        return verified
    fp = runner.fingerprint(runner.settings(svc))
    if svc.db.get_meta(runner._META_CONFIRMED) != fp:
        return verified
    target = hashlib.sha256(fp.encode()).hexdigest()
    sources = {r["id"]: svc.db._imap_key(r["host"], r["port"], r["username"], r["server_id"])
               for r in svc.db.query("SELECT id,host,port,username,server_id FROM accounts")}
    for key in keys:
        try:
            stamp = json.loads(svc.db.get_meta("history_cold_" + key) or "null")
        except ValueError:
            # Прежняя отметка содержала только время выгрузки без состава ящиков.
            continue
        if (not isinstance(stamp, dict) or stamp.get("target") != target or stamp.get("marker") != marker
                or not isinstance(stamp.get("accounts"), dict) or not stamp.get("snapshot")
                or not monitoring._parse_iso(stamp.get("transferred_at"))):
            continue
        for aid, source in sources.items():
            point = stamp["accounts"].get(str(aid))
            if (isinstance(point, dict) and point.get("source") == source and point.get("point")
                    and monitoring._parse_iso(point.get("created_at"))):
                verified[key, aid] = {"snapshot": stamp["snapshot"], "transferred_at": stamp["transferred_at"],
                                      "point": point["point"], "created_at": point["created_at"]}
    return verified


def _latest_trials(svc, mapping, sources):
    """Квитанции именно последних версий. Более старую могли проверить позднее."""
    captures = {r[0]: r[1] for r in svc.db.query("SELECT key,value FROM meta WHERE key LIKE 'history_capture_%'")}
    latest = {}
    requests = {}
    for aid, source in sources.items():
        if not source:
            continue
        for store in mapping:
            value = captures.get(f"history_capture_{store}_{aid}")
            if not value:
                continue
            try:
                item = json.loads(value)
            except (TypeError, ValueError):
                continue
            if (isinstance(item, dict) and item.get("source") == source
                    and item.get("index_sha256") and item.get("point")):
                latest[store, aid] = item
                requests[f"history_proof:{store}:{aid}:{item['point']}"] = (store, aid)
    keys = list(requests)
    trials = {}
    for start in range(0, len(keys), 500):
        batch = keys[start:start+500]
        sql = f"SELECT key,value FROM meta WHERE key IN ({','.join('?' * len(batch))})"
        for name, stamp in svc.db.query(sql, tuple(batch)):
            store, aid = requests[name]
            trials[store, aid] = _proof(svc, store, aid, stamp, sources[aid], latest[store, aid])
    return latest, trials


def health(svc):
    state = monitoring.collect(svc)
    now = datetime.now(timezone.utc)
    cfg = svc.cfg.section("history")
    accounts = [dict(row) for row in state["accounts"]["accounts"]]
    target = cfg['rpo_hours'] * 3600
    mapping = roots(svc)
    coverage = _coverage(svc, mapping)
    available = {key: _available(svc, root) for key, root in mapping.items()}
    sources = {r["id"]: svc.db._imap_key(r["host"], r["port"], r["username"], r["server_id"])
               for r in svc.db.query("SELECT id,host,port,username,server_id FROM accounts")}
    captures, trials = _latest_trials(svc, mapping, sources)
    protected = checked = restored = 0
    held = {r[0] for r in svc.db.query("SELECT account_id FROM assurance_gate")}
    checks = {r[0]: r[1] for r in svc.db.query(
        "SELECT account_id, MAX(id) FROM assurance_log WHERE kind='check' GROUP BY account_id")}
    for item in accounts:
        aid = item["id"]
        item["cleanup_blocked"] = aid in held
        item.update(checked_at=None, integrity_ok=False, trial_at=None)
        if aid in checks:
            row = svc.db.query_one("SELECT * FROM assurance_log WHERE id=?", (checks[aid],))
            if row:
                try:
                    check = assurance._open(svc, aid, row)
                    item["checked_at"] = check.get("checked_at")
                    item["integrity_ok"] = bool(aid not in held and check.get("complete")
                                                and not check.get("needs_strong") and assurance._fresh(svc, aid, check))
                except ValidationError:
                    item["integrity_ok"] = False
        item["versions"] = {}
        for key in mapping:
            latest = captures.get((key, aid), {})
            test = trials.get((key, aid))
            if test and test.get("at") and available[key]:
                item["trial_at"] = max(item["trial_at"] or "", test["at"])
            item["versions"][key] = {"last_capture": latest.get("created_at"), "point": latest.get("point"),
                                     "trial": test, "cold": coverage.get((key, aid))}
        last = monitoring._parse_iso(item["complete_at"])
        item["age"] = int((now-last).total_seconds()) if last and last <= now else None
        item["fresh_copy"] = item["age"] is not None and item["age"] <= target
        item["in_time"] = item["fresh_copy"] and not item["cleanup_blocked"]
        protected += int(item["enabled"] and item["in_time"])
        checked += int(item["enabled"] and item["integrity_ok"])
        restored += int(bool(item["enabled"] and item["trial_at"]))
    daily = max(0, monitoring._daily_growth(svc, 28))
    disk = state["disk"]
    measured = assurance.disk_rate(svc, disk)
    growth = daily if measured is None else measured
    return {"daily_disk": measured, "accounts": accounts, "in_time": protected, "enabled": state["accounts"]["enabled"],
            "checked": checked, "trial_passed": restored,
            "messages": state["accounts"]["messages"], "bytes": state["accounts"]["bytes"],
            "rpo_hours": cfg["rpo_hours"], "rto_minutes": cfg["rto_minutes"],
            "encryption": state["encryption"], "last_drill": state["drill"],
            "replica": {k: state['replica'][k] for k in ("enabled", "target", "last_ok", "last_verify")},
            "history": [{"id": k, "path": str(v), "available": available[k]} for k, v in mapping.items()],
            "cron": cfg["cron"], "disk": disk, "daily_input": round(daily),
            "forecast": [{"days": d, "input_bytes": round(d*daily), "free_after": round(disk["free"]-d*growth)}
                         for d in (30, 90, 365)], "pending_cleanup": svc.db.scalar("SELECT COUNT(*) FROM retention_batches"),
            "providers": PROVIDERS}
