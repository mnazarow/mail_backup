"""Обращения команды. Заголовки и рабочие события, без копирования текстов писем.

Один разговор с внешним адресом = одна карточка. Повторный запрос до ответа
не сбрасывает часы. Переоткрытие возможно только после явного закрытия.
Внутренние события, включая эскалацию, не вызывают отправку писем.
"""
from __future__ import annotations

import csv
import io
import json
import math
import time
from array import array
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from . import replies as rp
from .errors import ValidationError

STATES = {"new": "Новые", "working": "В работе", "forwarded": "Переданы", "waiting": "Ждём клиента",
          "reopened": "Повторно открыты", "resolved": "Решены", "excluded": "Исключены"}
PRIORITIES = {"urgent": "Срочный", "high": "Высокий", "normal": "Обычный", "low": "Низкий"}
CLOSED = {"resolved", "excluded"}
FILTERS = {"backlog", "unassigned", "repeat", "answered_open", "escalated", "overdue", "soon",
           "day1", "day3", "day7", "flag", "fcr", "forwarded", "reopened"}
DAY = 86400
BATCH = 150
RULES_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS insight_pending (link INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS insight_future (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    link INTEGER NOT NULL, ready_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_insight_future ON insight_future(ready_at);
CREATE INDEX IF NOT EXISTS idx_reply_root ON reply_msgs(root);
CREATE TABLE IF NOT EXISTS insight_cards (
    id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    active INTEGER NOT NULL DEFAULT 1, revision INTEGER NOT NULL DEFAULT 1,
    account_id INTEGER NOT NULL, department TEXT NOT NULL, opened INTEGER NOT NULL,
    last_at INTEGER NOT NULL, first_reply INTEGER, answered_by INTEGER, waiting_since INTEGER,
    incoming INTEGER NOT NULL, outgoing INTEGER NOT NULL, turns INTEGER NOT NULL, flag INTEGER NOT NULL,
    waited INTEGER NOT NULL, state TEXT NOT NULL, owner TEXT NOT NULL DEFAULT '',
    priority TEXT NOT NULL DEFAULT 'normal', due_at INTEGER, sla_seconds INTEGER NOT NULL,
    business INTEGER NOT NULL, calendar TEXT NOT NULL, closed_at INTEGER, reopens INTEGER NOT NULL DEFAULT 0,
    transfers INTEGER NOT NULL DEFAULT 0, escalated INTEGER, updated INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_insight_date ON insight_cards(active,opened);
CREATE INDEX IF NOT EXISTS idx_insight_wait ON insight_cards(active,waiting_since);
CREATE TABLE IF NOT EXISTS insight_members (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    card_id INTEGER NOT NULL REFERENCES insight_cards(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_insight_member ON insight_members(card_id);
CREATE TABLE IF NOT EXISTS insight_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER NOT NULL REFERENCES insight_cards(id) ON DELETE CASCADE,
    at_ts INTEGER NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_insight_events ON insight_events(card_id,id);
CREATE TABLE IF NOT EXISTS insight_briefs (
    day_key TEXT PRIMARY KEY, created INTEGER NOT NULL, totals TEXT NOT NULL
);
"""


def ensure_schema(conn):
    conn.executescript(_SCHEMA)
    for action, ref in (("INSERT", "new"), ("DELETE", "old")):
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS insight_reply_{action.lower()} AFTER {action} ON reply_msgs "
                     f"BEGIN INSERT OR IGNORE INTO insight_pending(link) VALUES({ref}.mid); "
                     f"INSERT OR IGNORE INTO insight_pending(link) VALUES(COALESCE({ref}.parent,{ref}.mid)); "
                     f"INSERT OR IGNORE INTO insight_pending(link) VALUES(COALESCE({ref}.root,{ref}.mid)); END")
    conn.execute("CREATE TRIGGER IF NOT EXISTS insight_reply_change AFTER UPDATE OF mid,root,parent,dir,kind,ts,"
                 "peer,flag_ans ON reply_msgs BEGIN INSERT OR IGNORE INTO insight_pending(link) VALUES(old.mid); "
                 "INSERT OR IGNORE INTO insight_pending(link) VALUES(COALESCE(old.root,old.mid)); "
                 "INSERT OR IGNORE INTO insight_pending(link) VALUES(new.mid); END")
    if not conn.execute("SELECT 1 FROM meta WHERE key='insights_seeded'").fetchone():
        conn.execute("INSERT INTO insight_pending(link) SELECT DISTINCT mid FROM reply_msgs WHERE 1=1 "
                     "ON CONFLICT(link) DO NOTHING")
        conn.execute("INSERT INTO meta(key,value) VALUES('insights_seeded','1') ON CONFLICT(key) DO NOTHING")


def _calendar(svc, opts):
    return json.dumps({"version": RULES_VERSION, "zone": str(svc.local_tz()), "days": sorted(opts["work_days"]),
                       "start": opts["work_start"], "end": opts["work_end"],
                       "holidays": opts["holidays"], "extra_workdays": opts["extra_workdays"]}, sort_keys=True)


def _schedule(calendar):
    from zoneinfo import ZoneInfo
    rule = json.loads(calendar)
    tz = timezone.utc if rule["zone"] == "UTC" else ZoneInfo(rule["zone"])
    return rp.Schedule(tz, frozenset(rule["days"]), rule["start"], rule["end"],
                       rule.get("holidays", []), rule.get("extra_workdays", []))


def _activity(conn, card_id, now, actor, action, detail=""):
    conn.execute("INSERT INTO insight_events(card_id,at_ts,actor,action,detail) VALUES(?,?,?,?,?)",
                 (card_id, now, actor, action, detail))


def _links(conn, seeds):
    """Связная компонента In-Reply-To/References. Только маленькие порции параметров SQL."""
    seen, rows, todo = set(), {}, set(seeds)
    while todo:
        batch = [todo.pop() for _ in range(min(BATCH, len(todo)))]
        seen.update(batch)
        marks = ",".join("?" * len(batch))
        records = conn.execute(
            "SELECT r.id,r.account_id,r.mid,r.root,r.parent,r.ts,r.peer,r.dir,r.flag_ans,r.addressed,r.kind,"
            "f.message_id AS failed,im.card_id AS old_card FROM reply_msgs r "
            "LEFT JOIN reply_retry f ON f.message_id=r.id LEFT JOIN insight_members im ON im.message_id=r.id "
            f"WHERE r.mid IN ({marks}) OR r.parent IN ({marks}) OR r.root IN ({marks})", tuple(batch * 3))
        for r in records.fetchall():
            if r["id"] not in rows:
                rows[r["id"]] = r
                todo.update(k for k in (r["mid"], r["root"], r["parent"]) if k and k not in seen)
        if len(rows) > 50000:
            raise ValidationError("Слишком большая группа связанных писем. Проверьте повторяющиеся Message-ID.")
    return rows, seen


def _conversations(rows, internal, excluded, now):
    # Идентификатор цепочки без адреса не годится: массовые письма используют общий References.
    parent: dict[tuple[str, int], tuple[str, int]] = {}

    def find(k):
        parent.setdefault(k, k)
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def copy_rank(r):
        # Поздняя копия в To не должна вытеснить уже заведённую по Cc карточку с её историей.
        return (r["id"] != r["old_card"], r["ts"], r["dir"], r["addressed"] != rp.ADDR_TO, r["id"])

    usable: dict[tuple[str, int], Any] = {}
    for r in rows:
        peer = r["peer"]
        if (r["failed"] or r["kind"] != rp.PERSONAL or r["dir"] not in (rp.IN, rp.OUT) or "@" not in peer
                or peer.rsplit("@", 1)[-1] in internal or excluded(peer) or r["ts"] <= 0 or r["ts"] > now):
            continue
        mid = (peer, r["mid"])
        for link in (r["parent"], r["root"]):
            if link:
                parent[find((peer, link))] = find(mid)
        if mid not in usable or copy_rank(r) < copy_rank(usable[mid]):
            usable[mid] = r
    groups: defaultdict[tuple[str, int], list] = defaultdict(list)
    # Одно входящее, доставленное нескольким коллегам, считается один раз.
    for r in sorted(usable.values(), key=lambda x: (x["ts"], x["dir"], -int(x["addressed"] == rp.ADDR_TO), x["id"])):
        key = (r["peer"], r["mid"])
        group = groups[find(key)]
        if group or r["dir"] == rp.IN:
            group.append(r)
    return [g for g in groups.values() if g]


def _sequence(group):
    first, last = group[0], group[-1]
    data = dict(opened=first["ts"], last_at=last["ts"], first_reply=None, answered_by=None,
                waiting_since=None, incoming=0, outgoing=0, turns=0, flag=0, waited=0)
    for r in group:
        if r["dir"] == rp.IN:
            data["incoming"] += 1
            if data["waiting_since"] is None:
                data["waiting_since"] = r["ts"]
                data["turns"] += 1
            data["flag"] |= int(r["flag_ans"])
        else:
            data["outgoing"] += 1
            if data["first_reply"] is None:
                data.update(first_reply=r["ts"], answered_by=r["account_id"])
            if data["waiting_since"] is not None:
                data["waited"] += r["ts"] - data["waiting_since"]
                data["waiting_since"] = None
    return data


def _sync_group(conn, group, old, departments, opts, calendar, now):
    first = group[0]
    data = _sequence(group)
    state = "new" if not data["outgoing"] else ("working" if data["waiting_since"] is not None else "waiting")
    if old is None:
        card_id = first["id"]
        values = dict(id=card_id, account_id=first["account_id"], department=departments[first["account_id"]],
                      state=state, updated=now, sla_seconds=int(opts["sla_hours"] * 3600),
                      business=int(opts["sla_business"]), calendar=calendar, **data)
        conn.execute(f"INSERT INTO insight_cards({','.join(values)}) VALUES({','.join('?' * len(values))})",
                     tuple(values.values()))
        _activity(conn, card_id, now, "system", "created")
    else:
        card_id = old["id"]
        changed = {k: v for k, v in data.items() if old[k] != v}
        if old["state"] == "resolved" and any(r["dir"] == rp.IN and r["ts"] > old["closed_at"] for r in group):
            changed.update(state="reopened", closed_at=None, reopens=old["reopens"] + 1, due_at=None)
            _activity(conn, card_id, now, "system", "reopened")
        elif old["state"] not in CLOSED and changed:
            if data["waiting_since"] is None and (
                    data["last_at"] > old["last_at"] or old["waiting_since"] is not None):
                changed["state"] = "waiting"
            elif old["state"] == "waiting" and data["waiting_since"] is not None:
                changed["state"] = "working"
        if data["waiting_since"] != old["waiting_since"]:
            changed["escalated"] = None
        if changed or not old["active"]:
            changed.update(active=1, updated=now, revision=old["revision"] + 1)
            conn.execute(f"UPDATE insight_cards SET {','.join(k + '=?' for k in changed)} WHERE id=?",
                         (*changed.values(), card_id))
    conn.executemany("INSERT INTO insight_members(message_id,card_id) VALUES(?,?)",
                     [(r["id"], card_id) for r in group])
    return card_id


def _batch(svc, now, opts, ctx, departments, calendar):
    with svc.db.transaction() as conn:
        seeds = conn.execute("SELECT link FROM insight_pending ORDER BY link LIMIT ?", (BATCH,)).fetchall()
        if not seeds:
            return 0
        rows, seen = _links(conn, [r[0] for r in seeds])
        old_ids = {r["old_card"] for r in rows.values() if r["old_card"] is not None}
        # При перестройке индекса связи могут временно отсутствовать. Ручные поля карточки сохраняются.
        future = [(r["id"], r["mid"], r["ts"]) for r in rows.values() if r["ts"] > now]
        if future:
            conn.executemany("INSERT OR REPLACE INTO insight_future(message_id,link,ready_at) VALUES(?,?,?)", future)
        candidates = list(old_ids | set(rows))
        old = {}
        for i in range(0, len(candidates), 400):
            chunk = candidates[i:i + 400]
            for r in conn.execute("SELECT * FROM insight_cards WHERE id IN (" + ",".join("?" * len(chunk)) + ")",
                                  tuple(chunk)).fetchall():
                old[r["id"]] = r
        if old:
            conn.executemany("DELETE FROM insight_members WHERE card_id=?", [(v,) for v in old])
        groups = _conversations(rows.values(), ctx.org_domains, rp.compile_excludes(opts["exclude"]), now)
        used = set()
        for group in groups:
            previous = next((old[r["id"]] for r in group if r["id"] in old), None)
            cid = _sync_group(conn, group, previous, departments, opts, calendar, now)
            used.add(cid)
        for cid in set(old) - used:
            conn.execute("UPDATE insight_cards SET active=0 WHERE id=?", (cid,))
        conn.executemany("DELETE FROM insight_pending WHERE link=?", [(v,) for v in seen])
        return len(rows) or len(seeds)


def _seconds(calendar, start, end, cache):
    if calendar not in cache:
        cache[calendar] = _schedule(calendar)
    return cache[calendar].business_seconds(start, end)


def _measure(row, now, cache):
    c = dict(row)
    opened, reply, closed, waiting = (c[k] for k in ("opened", "first_reply", "closed_at", "waiting_since"))
    live = c["state"] not in CLOSED
    until = closed if closed is not None else now
    elapsed = max(0, (reply or until) - opened)
    business = _seconds(c["calendar"], opened, reply or until, cache) if reply or c["business"] else None
    balance = c["sla_seconds"] - (business if c["business"] else elapsed)
    sla = ("on_time" if balance >= 0 else "late") if reply else ("expired" if balance < 0 else "pending")
    if not reply and c["flag"]:
        sla = "unverified"
    if not reply and closed is not None and balance >= 0:
        sla = "unverified"
    left = None
    if live and waiting is not None:
        span = _seconds(c["calendar"], waiting, now, cache) if c["business"] else max(0, now - waiting)
        left = c["sla_seconds"] - span
    if live and c["due_at"] is not None:
        left = min(c["due_at"] - now, left if left is not None else math.inf)
    age = max(0, now - waiting) if live and waiting is not None else None
    c.update(backlog=live, remaining_s=left, age_s=age, waiting_for=(
        "team" if waiting is not None else "customer") if live else None,
        sla=sla, first_response_s=elapsed if reply else None, first_business_s=business if reply else None,
        resolution_s=max(0, closed - opened) if closed is not None else None,
        cycle_s=max(0, until - opened), customer_wait_s=c["waited"] + (
            max(0, until - waiting) if waiting is not None else 0),
        fcr=bool(closed and c["turns"] == 1 and c["outgoing"] == 1 and not c["reopens"] and not c["transfers"]
                 and reply and reply <= closed),
        overdue=left is not None and left < 0, soon=left is not None and 0 <= left <= 3600,
        unassigned=live and not c["owner"], repeat=c["incoming"] > 1,
        answered_open=live and reply is not None, forwarded=bool(c["transfers"]), reopened=bool(c["reopens"]))
    for days in (1, 3, 7):
        c[f"day{days}"] = age is not None and age >= days * DAY
    return c


def _monitor(svc, now, pending):
    """Одно событие на просроченный цикл ожидания. Сводка первого полного прохода после 08:00."""
    local = datetime.fromtimestamp(now, svc.local_tz())
    day = local.date().isoformat()
    morning = local.hour >= 8 and not pending and not rp.pending_count(svc.db) and not svc.db.scalar(
        "SELECT 1 FROM insight_briefs WHERE day_key=?", (day,))
    query = ("SELECT c.* FROM insight_cards c JOIN reply_msgs r ON r.id=c.id WHERE active=1 "
             "AND state NOT IN ('resolved','excluded')")
    if not morning:
        query += " AND escalated IS NULL AND (waiting_since IS NOT NULL OR due_at IS NOT NULL)"
    departments: defaultdict[str, Counter[str]] = defaultdict(Counter)
    calendars: dict[str, rp.Schedule] = {}
    late = []
    for r in _pages(svc.db, query):
        c = _measure(r, now, calendars)
        if morning:
            for key in ("backlog", "overdue", "soon", "unassigned", "day7"):
                departments[c["department"]][key] += bool(c[key])
        if c["overdue"] and not c["escalated"]:
            late.append((c["id"], c["revision"]))
    with svc.db.transaction() as conn:
        count = 0
        for cid, rev in late:
            marked = conn.execute("UPDATE insight_cards SET escalated=?,revision=revision+1 WHERE id=? "
                                  "AND revision=? AND active=1 AND escalated IS NULL", (now, cid, rev))
            if marked.rowcount == 1:
                _activity(conn, cid, now, "system", "escalated", "deadline")
                count += 1
        if morning:
            totals = [{"department": d, **counts} for d, counts in sorted(departments.items())]
            conn.execute("INSERT OR IGNORE INTO insight_briefs(day_key,created,totals) VALUES(?,?,?)",
                         (day, now, json.dumps(totals, ensure_ascii=False)))
            conn.execute("DELETE FROM insight_briefs WHERE day_key<?", ((local.date() - timedelta(days=30)).isoformat(),))
    return count


def refresh(svc, *, now=None, max_seconds=12):
    """Инкрементальная сверка с индексом ответов. Вызывается планировщиком и администратором."""
    now = int(time.time() if now is None else now)
    start = time.monotonic()
    ctx = rp.Context(svc)
    opts = rp.calc_settings(svc)
    calendar = _calendar(svc, opts)
    scope = json.dumps([RULES_VERSION, sorted(ctx.org_domains), sorted(opts["exclude"])])
    if svc.db.get_meta("insights_scope") != scope:
        with svc.db.transaction() as conn:
            conn.execute("INSERT INTO insight_pending(link) SELECT DISTINCT mid FROM reply_msgs WHERE 1=1 "
                         "ON CONFLICT(link) DO NOTHING")
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('insights_scope',?)", (scope,))
    departments = {r[0]: (r[1] or "").strip() or "Без отдела" for r in svc.db.query(
        "SELECT a.id,e.department FROM accounts a LEFT JOIN employees e ON e.id=a.employee_id")}
    if svc.db.scalar("SELECT 1 FROM insight_future WHERE ready_at<=? LIMIT 1", (now,)):
        with svc.db.transaction() as conn:
            conn.execute("INSERT INTO insight_pending(link) SELECT DISTINCT link FROM insight_future WHERE ready_at<=? "
                         "ON CONFLICT(link) DO NOTHING", (now,))
            conn.execute("DELETE FROM insight_future WHERE ready_at<=?", (now,))
    count = 0
    while True:
        added = _batch(svc, now, opts, ctx, departments, calendar)
        count += added
        if not added or time.monotonic() - start >= max_seconds:
            break
    pending = svc.db.scalar("SELECT COUNT(*) FROM insight_pending")
    escalations = _monitor(svc, now, pending)
    return {"processed": count, "pending": pending, "escalated": escalations, "as_of": now}


def edit(svc, card_id, actor, changes, *, revision, now=None):
    """Явное решение, передача и контрольный срок. Сравнение версии защищает от параллельных правок."""
    now = int(time.time() if now is None else now)
    updates = {}
    for k, v in changes.items():
        if k == "state" and v in STATES:
            updates[k] = v
        elif k == "owner" and isinstance(v, str) and len(v) <= 100 and v.isprintable():
            updates[k] = v.strip()
        elif k == "priority" and v in PRIORITIES:
            updates[k] = v
        elif k == "due_at" and (v is None or isinstance(v, int) and 0 < v < 253402300800):
            updates[k] = v
        elif k == "sla_hours" and isinstance(v, (int, float)) and 0.25 <= v <= 8760:
            updates["sla_seconds"] = int(v * 3600)
        elif k != "escalate" or v is not True:
            raise ValidationError("Некорректное поле обращения.")
    with svc.db.transaction() as conn:
        row = conn.execute("SELECT * FROM insight_cards WHERE active=1 AND id=?", (card_id,)).fetchone()
        if not row or row["revision"] != revision:
            raise ValidationError("Карточка изменилась или недоступна. Обновите доску.")
        updates = {k: v for k, v in updates.items() if row[k] != v}
        state = updates.get("state", row["state"])
        if "state" in updates:
            if state == "resolved":
                updates["closed_at"] = now
            elif row["state"] == "resolved":
                updates["closed_at"] = None
                if state != "excluded":
                    updates.update(state="reopened", reopens=row["reopens"] + 1)
            elif state == "reopened":
                raise ValidationError("Повторно открыть можно только решённое обращение.")
            if state == "waiting" and row["waiting_since"] is not None:
                raise ValidationError("В архиве нет ответа на последнее письмо клиента.")
        if state == "forwarded" and not updates.get("owner", row["owner"]):
            raise ValidationError("Укажите получателя передачи.")
        if updates.get("state") == "forwarded" or ("owner" in updates and row["owner"] and updates["owner"]):
            updates["transfers"] = row["transfers"] + 1
        if changes.get("escalate"):
            if state in CLOSED:
                raise ValidationError("Закрытые обращения нельзя эскалировать.")
            updates["escalated"] = now
        elif "due_at" in updates or "sla_seconds" in updates or state in CLOSED:
            updates["escalated"] = None
        if not updates:
            return
        _activity(conn, card_id, now, actor, "escalated" if changes.get("escalate") else "edited",
                  json.dumps(updates, ensure_ascii=False))
        updates.update(updated=now, revision=revision + 1)
        conn.execute(f"UPDATE insight_cards SET {','.join(k+'=?' for k in updates)} WHERE id=?",
                     (*updates.values(), card_id))
    svc.db.add_audit(actor, "insight_edit", f"#{card_id} {','.join(sorted(changes))}")


def _pages(db, sql, args=()):
    """Не держать в памяти таблицу сообщений, особенно у клиента PostgreSQL."""
    last = 0
    while True:
        batch = db.query(sql + " AND c.id>? ORDER BY c.id LIMIT 1000", (*args, last))
        yield from batch
        if len(batch) < 1000:
            return
        last = batch[-1]["id"]


def _rows(svc, *, since=None, until=None, account_id=None, department="", owner="", priority="", state="",
          focus="", now=None):
    if ((state and state not in STATES) or (priority and priority not in PRIORITIES)
            or (focus and focus not in FILTERS)):
        raise ValidationError("Неизвестный фильтр обращений.")
    where = ["c.active=1"]
    args = []
    for col, value in (("account_id", account_id), ("department", department), ("owner", owner),
                       ("priority", priority), ("state", state)):
        if value:
            where.append("c." + col + "=?")
            args.append(value)
    if state != "excluded":
        where.append("c.state<>'excluded'")
    if since is not None:
        where.append("c.opened>=?")
        args.append(since)
    if until is not None:
        where.append("c.opened<?")
        args.append(until)
    sql = ("SELECT c.*,m.subject,m.folder,r.peer,a.name AS mailbox FROM insight_cards c "
           "JOIN messages m ON m.id=c.id JOIN reply_msgs r ON r.id=c.id "
           "JOIN accounts a ON a.id=c.account_id WHERE " + " AND ".join(where))
    calendars: dict[str, rp.Schedule] = {}
    now = int(time.time() if now is None else now)
    for row in _pages(svc.db, sql, args):
        c = _measure(row, now, calendars)
        if not focus or c[focus]:
            yield c


def _complete(db, coverage, pending, now):
    # Ответ мог прийти позднее периода открытия обращения или из другого ящика.
    return not (coverage["pending"] or pending or rp.pending_count(db) or db.scalar(
        "SELECT 1 FROM insight_future WHERE ready_at<=? LIMIT 1", (now,)))


def board(svc, *, offset=0, limit=100, **filters):
    import heapq

    now = int(time.time() if filters.get("now") is None else filters["now"])
    filters["now"] = now
    counts: defaultdict[str, int] = defaultdict(int)

    def records():
        for item in _rows(svc, **filters):
            for k in FILTERS:
                counts[k] += bool(item[k])
            counts["all"] += 1
            yield item

    rank = {k: i for i, k in enumerate(PRIORITIES)}
    rows = heapq.nsmallest(offset + limit, records(), key=lambda c: (
        not c["backlog"], not bool(c["escalated"]), not c["overdue"], not c["soon"], rank[c["priority"]],
        c["remaining_s"] if c["remaining_s"] is not None else math.inf, c["opened"], c["id"]))
    brief = svc.db.query_one("SELECT * FROM insight_briefs ORDER BY day_key DESC LIMIT 1")
    pending = svc.db.scalar("SELECT COUNT(*) FROM insight_pending")
    coverage = rp.period_coverage(svc.db, [filters["account_id"]] if filters.get("account_id") else None,
                                  filters.get("since"), filters.get("until") or now + 1)
    return {"items": rows[offset:], "counts": dict(counts), "total": counts["all"],
            "brief": {"day": brief["day_key"], "totals": json.loads(brief["totals"])} if brief else None,
            "pending": pending, "coverage": coverage, "complete": _complete(svc.db, coverage, pending, now)}


def detail(svc, card_id, now=None):
    row = svc.db.query_one("SELECT * FROM insight_cards WHERE id=? AND active=1", (card_id,))
    if not row:
        raise ValidationError("Обращение недоступно.")
    items = svc.db.query(
        "SELECT m.id,m.account_id,m.subject,m.folder,r.ts,r.dir,r.peer FROM insight_members i "
        "JOIN messages m ON m.id=i.message_id JOIN reply_msgs r ON r.id=m.id "
        "WHERE i.card_id=? ORDER BY r.ts,r.id", (card_id,))
    return {"card": _measure(row, int(time.time() if now is None else now), {}),
            "messages": [dict(r) for r in items],
            "events": [dict(r) for r in svc.db.query(
                "SELECT * FROM insight_events WHERE card_id=? ORDER BY id DESC LIMIT 500", (card_id,))]}


GROUPS = {"department": "Отдел", "owner": "Ответственный", "mailbox": "Ящик", "state": "Статус",
          "priority": "Приоритет", "day": "День", "month": "Месяц"}
METRICS = {
    "total": "Обращения", "incoming": "Входящие", "outgoing": "Ответы", "backlog": "Открытые",
    "unassigned": "Без ответственного", "overdue": "Просрочено", "soon": "Остался час",
    "escalated": "Эскалации", "repeat": "Повторные письма", "answered_open": "Ответили, не решили",
    "forwarded": "Переданы", "day1": "Ждут от суток", "day3": "Ждут от 3 дней", "day7": "Ждут от 7 дней",
    "answered": "Получили ответ", "first_response_s": "Первый ответ, медиана, с",
    "first_business_s": "Первый ответ, раб. с", "p90_s": "Первый ответ, p90, с",
    "customer_wait_s": "Клиент ждёт, медиана, с", "resolved": "Решены", "resolution_s": "Решение, медиана, с",
    "fcr": "Решены с первого ответа", "fcr_pct": "С первого ответа, %", "reopened": "Открывали повторно",
    "reopen_pct": "Повторно открыты, %", "on_time": "В срок", "sla_total": "Проверено по SLA",
    "sla_pct": "В срок, %", "flag_only": "Только отметка", "workload": "Всего писем",
}
DEFAULT_METRICS = ["total", "backlog", "overdue", "unassigned", "first_response_s", "resolution_s",
                   "sla_pct", "fcr_pct", "reopen_pct", "customer_wait_s", "workload"]


class _Aggregate:
    """Счётчики и числовые массивы для точных перцентилей без тем и текстов писем."""

    def __init__(self):
        self.counts: Counter[str] = Counter()
        self.spans = {k: array("q") for k in ("first_response_s", "first_business_s", "resolution_s", "customer_wait_s")}

    def add(self, c):
        counts = self.counts
        for k in FILTERS:
            counts[k] += bool(c[k])
        counts["total"] += 1
        counts["incoming"] += c["incoming"]
        counts["outgoing"] += c["outgoing"]
        counts["answered"] += c["first_reply"] is not None
        counts["flag_only"] += bool(c["flag"] and not c["first_reply"])
        counts["sla_total"] += c["sla"] in ("on_time", "late", "expired")
        counts["on_time"] += c["sla"] == "on_time"
        counts["resolved"] += c["closed_at"] is not None
        counts["ever_resolved"] += c["closed_at"] is not None or c["reopens"] > 0
        for k, values in self.spans.items():
            if c[k] is not None:
                values.append(c[k])

    def result(self):
        c = self.counts
        data: dict[str, float | None] = {k: c[k] for k in METRICS}
        for k, values in self.spans.items():
            ordered = sorted(values)
            data[k] = rp.pct(ordered, 0.5)
            if k == "first_response_s":
                data["p90_s"] = rp.pct(ordered, 0.9)
        data.update(sla_pct=rp._rate(c["on_time"], c["sla_total"]),
                    fcr_pct=rp._rate(c["fcr"], c["resolved"]),
                    reopen_pct=rp._rate(c["reopened"], c["ever_resolved"]),
                    workload=c["incoming"] + c["outgoing"])
        return data


def report(svc, *, since, until, account_id=None, department="", group_by="department", metrics=None,
           state="", owner="", priority="", now=None):
    """Сравнение двух когорт по началу обращения на один и тот же момент расчёта."""
    if since is None or until <= since or until - since > 3660 * DAY:
        raise ValidationError("Для отчёта выберите период до десяти лет.")
    metrics = list(dict.fromkeys(metrics or DEFAULT_METRICS))
    if group_by not in GROUPS or not set(metrics).issubset(METRICS):
        raise ValidationError("Неверная группировка или метрика отчёта.")
    now = int(time.time() if now is None else now)
    tz = svc.local_tz()

    def calculate(start, end):
        groups: defaultdict[str, _Aggregate] = defaultdict(_Aggregate)
        overall = _Aggregate()
        for c in _rows(svc, since=start, until=end, account_id=account_id, department=department, owner=owner,
                       state=state, priority=priority, now=now):
            if group_by in ("day", "month"):
                key = datetime.fromtimestamp(c["opened"], tz).strftime("%Y-%m" if group_by == "month" else "%Y-%m-%d")
            else:
                key = c[group_by] or "Без ответственного"
                if group_by in ("state", "priority"):
                    key = (STATES if group_by == "state" else PRIORITIES)[key]
            groups[key].add(c)
            overall.add(c)
        return [{"group": name, **group.result()} for name, group in sorted(groups.items())], overall.result()

    rows, summary = calculate(since, until)
    previous_rows, previous = calculate(2 * since - until, since)
    ids = [account_id] if account_id else None
    coverage = rp.period_coverage(svc.db, ids, 2 * since - until, until)
    return {"columns": [{"key": "group", "title": GROUPS[group_by]}] +
                       [{"key": k, "title": METRICS[k]} for k in metrics],
            "rows": rows, "summary": summary, "previous_rows": previous_rows, "previous": previous,
            "since": since, "until": until, "as_of": now, "coverage": coverage,
            "complete": _complete(svc.db, coverage, svc.db.scalar("SELECT 1 FROM insight_pending LIMIT 1"), now)}


def _export_rows(result, previous=False):
    columns = result["columns"]
    yield [col["title"] for col in columns]
    rows = result["previous_rows" if previous else "rows"]
    total = result["previous" if previous else "summary"]
    for row in [*rows, {"group": "Всего", **total}]:
        yield [row[col["key"]] for col in columns]


def csv_bytes(result):
    stream = io.StringIO(newline="")
    w = csv.writer(stream, delimiter=";")
    for row in _export_rows(result):
        w.writerow([rp._csv_safe(v.strip()) if isinstance(v, str) else v for v in row])
    return stream.getvalue().encode("utf-8-sig")


def excel(result):
    """Два листа по одинаковым правилам. Названия из справочников записываем только как текст."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    wb.remove(wb.active)
    for previous, title in ((False, "Период"), (True, "Предыдущий")):
        ws = wb.create_sheet(title)
        for row in _export_rows(result, previous):
            ws.append(row)
            if isinstance(row[0], str):
                ws.cell(ws.max_row, 1).data_type = "s"
        ws.freeze_panes = "B2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(result['columns']))}{ws.max_row - 1}"
        for i, cell in enumerate(ws[1], 1):
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="18495F")
            ws.column_dimensions[get_column_letter(i)].width = max(24, len(cell.value) + 4)
        for cell in ws[ws.max_row]:
            cell.font = Font(bold=True)
    info = wb.create_sheet("Расчёт")
    for k in ("since", "until", "as_of"):
        info.append([k, datetime.fromtimestamp(result[k], timezone.utc).isoformat()])
    info.append(["Полные данные", result["complete"]])
    stream = io.BytesIO()
    wb.save(stream)
    return stream.getvalue()
