"""Проверка полноты IMAP и блокировка очистки до принятия новой описи."""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone

from . import control
from .errors import JobCancelled, MailArchiverError, ValidationError

_SCHEMA = """
CREATE TABLE IF NOT EXISTS assurance_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assurance ON assurance_log(account_id,kind,id);
CREATE TABLE IF NOT EXISTS assurance_gate (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    check_id INTEGER NOT NULL, pending TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assurance_windows (
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    hour INTEGER NOT NULL, checked INTEGER NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(account_id,hour)
);
CREATE TABLE IF NOT EXISTS disk_history (
    volume TEXT NOT NULL, day INTEGER NOT NULL, free INTEGER NOT NULL,
    PRIMARY KEY(volume,day)
);
"""
HELD = "Очистка заблокирована по результатам сверки. Проверьте раздел «Гарантия восстановления»."


def ensure_schema(conn):
    conn.executescript(_SCHEMA)


def blocked(svc, aid, conn=None):
    sql = "SELECT 1 FROM assurance_gate WHERE account_id=?"
    if conn is not None:
        return bool(conn.execute(sql, (aid,)).fetchone())
    return bool(svc.db.scalar(sql, (aid,)))


def require_safe(svc, aid, conn=None):
    if blocked(svc, aid, conn):
        raise ValidationError(HELD)


def _record(svc, conn, aid, kind, data):
    payload = svc.db.secret.encrypt(json.dumps([aid, kind, data], ensure_ascii=False, separators=(",", ":")))
    return conn.execute("INSERT INTO assurance_log(account_id,kind,payload) VALUES(?,?,?) RETURNING id",
                        (aid, kind, payload)).fetchone()[0]


def _open(svc, aid, row):
    try:
        box, kind, data = json.loads(svc.db.secret.decrypt(row["payload"]))
        if box != aid or kind != row["kind"]:
            raise ValueError()
    except (ValueError, TypeError, MailArchiverError) as exc:
        raise ValidationError("Нарушена целостность истории сверок.") from exc
    return dict(data, kind=kind, id=row["id"])


def trial(svc, aid, store, result):
    with svc.db.transaction() as conn:
        _record(svc, conn, aid, "trial", dict(result, store=store))


def _loss(report):
    if not report["complete"] or report.get("cumulative") or report.get("needs_strong"):
        return True
    threshold = report["threshold_percent"]
    for row in [report["totals"], *report["folders"]]:
        if row.get("reset") or (row.get("absent") and row["before"]):
            return True
        if row["removed"] and row["removed"] * 100 >= threshold * max(1, row["before"]):
            return True
    return False


def _overlap(old, new):
    """Количество общих UID без раскрытия длинных диапазонов в памяти."""
    from .imap.resync import _ranges

    if not old or not new or old["uidvalidity"] != new["uidvalidity"]:
        return 0
    if old["uids"] == new["uids"] and "count" in old:
        return old["count"]
    if not old["uids"] or not new["uids"]:
        return 0
    a, b = _ranges(old["uids"]), _ranges(new["uids"])
    left, right = next(a, None), next(b, None)
    total = 0
    while left and right:
        total += max(0, min(left[1], right[1]) - max(left[0], right[0]) + 1)
        if left[1] < right[1]:
            left = next(a, None)
        else:
            right = next(b, None)
    return total


def _cumulative(svc, conn, aid, report, wrapper):
    from .native.reconcile import _reference

    source = report["source"]
    current = _reference(svc, wrapper, source)["folders"]
    now = int(datetime.fromisoformat(report["checked_at"]).timestamp())
    # Достаточно почасовых точек. Более ранние описи могли предшествовать
    # пополнению ящика. Читаем по одной, в том числе на PostgreSQL.
    upper = now // 3600 + 1
    while True:
        row = conn.execute("SELECT payload,hour,checked FROM assurance_windows WHERE account_id=? AND checked>=? "
                           "AND checked<=? AND hour<? ORDER BY hour DESC LIMIT 1",
                           (aid, now - 7 * 86400, now, upper)).fetchone()
        if not row:
            break
        upper = row[1]
        hours = 24 if now - row[2] <= 86400 else 168
        old = _reference(svc, svc.db.secret.decrypt(row[0]), source)
        if not old:
            continue
        before = removed = 0
        for name, prior in old["folders"].items():
            count = prior["count"]
            lost = count - _overlap(prior, current.get(name))
            before += count
            removed += lost
            if lost and 100 * lost >= report["threshold_percent"] * count:
                return dict(hours=hours, since=old["created_at"], folder=name, removed=lost, before=count)
        if removed and 100 * removed >= report["threshold_percent"] * before:
            return dict(hours=hours, since=old["created_at"], folder="", removed=removed, before=before)
    return None


def _remember(svc, conn, aid, report, wrapper, *, reset=False):
    """По одной описи на час. Дополняем текущую только при сохранении всех прежних UID."""
    from .native.reconcile import _reference

    now = int(datetime.fromisoformat(report["checked_at"]).timestamp())
    if reset or not report.get("baseline_at"):
        conn.execute("DELETE FROM assurance_windows WHERE account_id=?", (aid,))
    conn.execute("DELETE FROM assurance_windows WHERE account_id=? AND checked<?", (aid, now - 7 * 86400))
    hour = now // 3600
    row = conn.execute("SELECT payload FROM assurance_windows WHERE account_id=? AND hour=?", (aid, hour)).fetchone()
    if row:
        prior = _reference(svc, svc.db.secret.decrypt(row[0]), report["source"])
        current = _reference(svc, wrapper, report["source"])["folders"]
        previous = prior.get("folders", {})
        if previous == current or any(
                _overlap(group, current.get(name)) != group["count"] for name, group in previous.items()):
            return
    conn.execute("INSERT INTO assurance_windows(account_id,hour,checked,payload) VALUES(?,?,?,?) "
                 "ON CONFLICT(account_id,hour) DO UPDATE SET checked=excluded.checked,payload=excluded.payload",
                 (aid, hour, now, svc.db.secret.encrypt(wrapper)))


def _accept(conn, key, saved, wrapper):
    if saved is None:
        changed = conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING", (key, wrapper))
    else:
        changed = conn.execute("UPDATE meta SET value=? WHERE key=? AND value=?", (wrapper, key, saved))
    if changed.rowcount != 1:
        raise ValidationError("Контрольная опись уже изменилась. Повторите сверку.")


def _save(svc, aid, report, proposed):
    with svc.db.transaction() as conn:
        if svc.db.is_pg:
            conn.execute("SELECT id FROM accounts WHERE id=? FOR UPDATE", (aid,)).fetchone()
        prior = conn.execute("SELECT l.* FROM assurance_gate g JOIN assurance_log l ON l.id=g.check_id "
                             "WHERE g.account_id=?", (aid,)).fetchone()
        if prior:
            previous = _open(svc, aid, prior)
            if previous.get("needs_strong") and not (report.get("verify_server") and report["complete"]):
                report["needs_strong"] = True
                proposed = []
        if report["totals"].get("different"):
            report["needs_strong"] = True
        if proposed:
            try:
                report["cumulative"] = _cumulative(svc, conn, aid, report, proposed[2])
            except (ValueError, TypeError, KeyError, MailArchiverError):
                report.update(complete=False, error="InvalidInventory")
                proposed = []
        hold = _loss(report) or bool(prior)
        if not hold and proposed:
            _accept(conn, *proposed)
            _remember(svc, conn, aid, report, proposed[2])
            report["baseline_saved"] = True
        report["blocked"] = hold
        cid = _record(svc, conn, aid, "check", report)
        if hold:
            pending = svc.db.secret.encrypt(json.dumps([aid, cid, proposed])) if proposed else ""
            conn.execute("INSERT INTO assurance_gate(account_id,check_id,pending) VALUES(?,?,?) "
                         "ON CONFLICT(account_id) DO UPDATE SET check_id=excluded.check_id,pending=excluded.pending",
                         (aid, cid, pending))
    svc.db.add_audit("system", "assurance_hold" if hold else "assurance_check", f"#{aid} check={cid}")
    return hold


def run(svc, aid, *, strong=False, cancelled=None):
    from .native.reconcile import reconcile, _source

    proposed = []
    try:
        source = _source(svc, svc.require_account(aid))
        report = reconcile(svc, aid, threshold=svc.cfg.get("history", "loss_percent"), cancelled=cancelled,
                           verify_files=True, full_archive=True, verify_server=strong, propose=lambda *args: proposed.extend(args))
        if source != _source(svc, svc.require_account(aid)):
            raise ValidationError("Источник ящика изменился. Повторите сверку.")
        report["source"] = source
    except JobCancelled:
        raise
    except Exception as exc:
        _save(svc, aid, {"checked_at": svc.now_iso(), "error": type(exc).__name__, "complete": False,
                         "totals": {}, "folders": [], "threshold_percent": 100}, [])
        raise
    held = _save(svc, aid, report, proposed)
    totals = report["totals"]
    return {"blocked": held, "totals": totals, "complete": report["complete"], "cumulative": report.get("cumulative"),
            "summary": (HELD + " " if held else "") +
            f"На сервере {totals['server']}, в архиве {totals['indexed']}, пропущено {totals['missing']}, "
            f"повреждено {totals['corrupt']}, различается {totals['different']}."}


def _fresh(svc, aid, row):
    from .native.reconcile import _source
    try:
        stamp = datetime.fromisoformat(row["checked_at"])
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        return (0 <= age <= svc.cfg.get("history", "rpo_hours") * 3600
                and row["source"] == _source(svc, svc.require_account(aid)))
    except (KeyError, ValueError, TypeError, MailArchiverError):
        return False


def history(svc, aid, before=None):
    svc.require_account(aid)
    gate = svc.db.query_one("SELECT check_id FROM assurance_gate WHERE account_id=?", (aid,))
    result = []
    rows = svc.db.query("SELECT * FROM assurance_log WHERE account_id=? AND id<? ORDER BY id DESC LIMIT 21",
                        (aid, before or 2**63-1))
    for row in rows[:20]:
        item = _open(svc, aid, row)
        if item["kind"] == "check":
            item["fresh"] = _fresh(svc, aid, item)
            item["can_release"] = bool(gate and gate[0] == row["id"] and item["complete"] and item["fresh"]
                                       and not item.get("needs_strong"))
        item.pop("source", None)
        result.append(item)
    return {"items": result, "blocked": bool(gate), "next": rows[19]["id"] if len(rows) > 20 else None}


def release(svc, aid, cid, user):
    from .native.reconcile import _reference, _source
    row = svc.db.query_one("SELECT l.*,g.pending FROM assurance_gate g JOIN assurance_log l ON l.id=g.check_id "
                           "AND l.account_id=g.account_id WHERE g.account_id=? AND g.check_id=?", (aid, cid))
    if row is None or not row["pending"]:
        raise ValidationError("Нужна свежая полная сверка.")
    report = _open(svc, aid, row)
    box, current, (key, saved, wrapper) = json.loads(svc.db.secret.decrypt(row["pending"]))
    if (box != aid or current != cid or not report["complete"] or report.get("needs_strong")
            or not _fresh(svc, aid, report)
            or not _reference(svc, wrapper, _source(svc, svc.require_account(aid)))):
        raise ValidationError("Сверка устарела. Повторите проверку.")
    control.approval(svc, user, "assurance_release", accounts=[aid], options={"job": cid})
    with svc.db.transaction() as conn:
        if conn.execute("DELETE FROM assurance_gate WHERE account_id=? AND check_id=?", (aid, cid)).rowcount != 1:
            raise ValidationError("Состояние блокировки изменилось.")
        _accept(conn, key, saved, wrapper)
        _remember(svc, conn, aid, report, wrapper, reset=True)
        _record(svc, conn, aid, "release", {"at": svc.now_iso(), "actor": user["username"], "check": cid})
    svc.db.add_audit(user["username"], "assurance_release", f"#{aid} check={cid}")


def disk_rate(svc, disk):
    """Изменение свободного места на томе за 2–28 суток. Одна точка на день."""
    if not disk["total"]:
        return None
    root = svc.cfg.mail_root
    try:
        identity = f"{root}:{os.stat(root).st_dev}:{disk['total']}"
    except OSError:
        return None
    volume = hashlib.sha256(identity.encode()).hexdigest()
    today = int(time.time() // 86400)
    with svc.db.transaction() as conn:
        conn.execute("DELETE FROM disk_history WHERE day<?", (today - 28,))
        conn.execute("INSERT INTO disk_history(volume,day,free) VALUES(?,?,?) ON CONFLICT(volume,day) DO NOTHING",
                     (volume, today, disk["free"]))
        first = conn.execute("SELECT day,free FROM disk_history WHERE volume=? AND day<=? ORDER BY day LIMIT 1",
                             (volume, today-2)).fetchone()
    return max(0, round((first[1]-disk["free"])/(today-first[0]))) if first else None
