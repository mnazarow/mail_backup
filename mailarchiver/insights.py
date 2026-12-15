"""Обращения команды. Заголовки и рабочие события, без копирования текстов писем.

Один разговор с внешним адресом = одна карточка. Повторный запрос до ответа
не сбрасывает часы. Переоткрытие возможно только после явного закрытия.
Внутренние события, включая эскалацию, не вызывают отправку писем.
"""
from __future__ import annotations

import csv
import hmac
import io
import json
import math
import time
from array import array
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from itertools import islice
from typing import Any

from . import insight_kpi, insight_staff
from . import replies as rp
from .errors import ValidationError

STATES = {"new": "Новые", "working": "В работе", "forwarded": "Переданы", "waiting": "Ждём клиента",
          "reopened": "Повторно открыты", "resolved": "Решены", "excluded": "Исключены"}
PRIORITIES = {"urgent": "Срочный", "high": "Высокий", "normal": "Обычный", "low": "Низкий"}
CLOSED = {"resolved", "excluded"}
FILTERS = {"backlog", "unassigned", "repeat", "answered_open", "escalated", "overdue", "soon", "forgotten",
           "day1", "day3", "day7", "flag", "fcr", "forwarded", "reopened"}
DAY = 86400
BATCH = 150
RULES_VERSION = 4
_SEED_SIZE = 5000
_SEED = "insights_seed_after"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS insight_pending (link INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS insight_future (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    link INTEGER NOT NULL, ready_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_insight_future ON insight_future(ready_at);
CREATE INDEX IF NOT EXISTS idx_reply_root ON reply_msgs(root);
CREATE INDEX IF NOT EXISTS idx_insight_peer_ts ON reply_msgs(peer,ts,id);
CREATE TABLE IF NOT EXISTS insight_cards (
    id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    active INTEGER NOT NULL DEFAULT 1, revision INTEGER NOT NULL DEFAULT 1,
    account_id INTEGER NOT NULL, department TEXT NOT NULL, opened INTEGER NOT NULL,
    last_at INTEGER NOT NULL, first_reply INTEGER, answered_by INTEGER, waiting_since INTEGER,
    incoming INTEGER NOT NULL, outgoing INTEGER NOT NULL, turns INTEGER NOT NULL, flag INTEGER NOT NULL,
    waited INTEGER NOT NULL, state TEXT NOT NULL, owner TEXT NOT NULL DEFAULT '',
    priority TEXT NOT NULL DEFAULT 'normal', due_at INTEGER, sla_seconds INTEGER NOT NULL,
    business INTEGER NOT NULL, calendar TEXT NOT NULL, closed_at INTEGER, reopens INTEGER NOT NULL DEFAULT 0,
    transfers INTEGER NOT NULL DEFAULT 0, escalated INTEGER, updated INTEGER NOT NULL,
    initial_sla INTEGER, first_closed INTEGER, first_cycle_out INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_insight_date ON insight_cards(active,opened);
CREATE INDEX IF NOT EXISTS idx_insight_closed ON insight_cards(active,state,closed_at,id);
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
CREATE TABLE IF NOT EXISTS insight_reviews (
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    signal TEXT NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL,
    at_ts INTEGER NOT NULL, actor TEXT NOT NULL, PRIMARY KEY(message_id,signal)
);
CREATE TABLE IF NOT EXISTS insight_briefs (
    day_key TEXT PRIMARY KEY, created INTEGER NOT NULL, totals TEXT NOT NULL
);
"""


def _protect_copy(conn):
    """При удалении первой копии сохранить решения на другой копии того же входящего."""
    # Дополнительные копии намеренно не входят в insight_members. Пока старое
    # письмо и его заголовки не удалены каскадом, переносим внешние ключи.
    # Нельзя привязать действия к другому клиенту с тем же Message-ID.
    replacement = (
        "SELECT d.id FROM reply_msgs r JOIN reply_msgs d ON d.mid=r.mid AND d.peer=r.peer "
        "JOIN messages m ON m.id=d.id WHERE r.id=old.id AND d.id<>old.id AND r.dir=1 AND d.dir=1 "
        "AND d.kind=0 AND d.ts>0 AND NOT EXISTS (SELECT 1 FROM reply_retry x WHERE x.message_id=d.id) "
        "AND NOT EXISTS (SELECT 1 FROM insight_cards c WHERE c.id=d.id) "
        "ORDER BY d.ts,(d.addressed=1) DESC,d.id LIMIT 1")
    move = f"UPDATE insight_cards SET id=({replacement}),active=0,revision=revision+1 WHERE id=old.id"
    if getattr(conn, "dialect", "") == "postgresql":
        # PostgreSQL проверяет внешние ключи после каждого оператора функции.
        body = (f"WITH moved AS ({move} RETURNING id), "
                "members AS (UPDATE insight_members SET card_id=(SELECT id FROM moved) WHERE card_id=old.id) "
                "UPDATE insight_events SET card_id=(SELECT id FROM moved) WHERE card_id=old.id;")
    else:
        # В SQLite одна операция DELETE включает все действия её триггеров.
        body = (f"UPDATE insight_members SET card_id=({replacement}) WHERE card_id=old.id; "
                f"UPDATE insight_events SET card_id=({replacement}) WHERE card_id=old.id; {move};")
    conn.execute("CREATE TRIGGER IF NOT EXISTS insight_keep_copy BEFORE DELETE ON messages "
                 "WHEN EXISTS (SELECT 1 FROM insight_cards WHERE id=old.id) "
                 f"AND EXISTS ({replacement}) BEGIN {body} END")


def ensure_schema(conn):
    conn.executescript(_SCHEMA)
    insight_staff.ensure_schema(conn)
    fields = {r[1] for r in conn.execute("PRAGMA table_info(insight_cards)").fetchall()}
    for name, decl in (("initial_sla", "INTEGER"), ("first_closed", "INTEGER"),
                       ("estimated_department", "INTEGER NOT NULL DEFAULT 1"),
                       ("first_cycle_out", "INTEGER NOT NULL DEFAULT 0")):
        if name not in fields:
            conn.execute(f"ALTER TABLE insight_cards ADD COLUMN {name} {decl}")
    if "initial_sla" not in fields:
        conn.execute("UPDATE insight_cards SET initial_sla=sla_seconds, first_cycle_out=outgoing")
    _protect_copy(conn)
    for action, ref in (("INSERT", "new"), ("DELETE", "old")):
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS insight_reply_{action.lower()} AFTER {action} ON reply_msgs "
                     f"BEGIN INSERT OR IGNORE INTO insight_pending(link) VALUES({ref}.mid); "
                     f"INSERT OR IGNORE INTO insight_pending(link) VALUES(COALESCE({ref}.parent,{ref}.mid)); "
                     f"INSERT OR IGNORE INTO insight_pending(link) VALUES(COALESCE({ref}.root,{ref}.mid)); END")
    conn.execute("CREATE TRIGGER IF NOT EXISTS insight_reply_change AFTER UPDATE OF mid,root,parent,dir,kind,ts,"
                 "peer,flag_ans ON reply_msgs BEGIN INSERT OR IGNORE INTO insight_pending(link) VALUES(old.mid); "
                 "INSERT OR IGNORE INTO insight_pending(link) VALUES(COALESCE(old.root,old.mid)); "
                 "INSERT OR IGNORE INTO insight_pending(link) VALUES(new.mid); END")
    if "initial_sla" not in fields or not conn.execute("SELECT 1 FROM meta WHERE key='insights_seeded_v2'").fetchone():
        # До готовности HTTP не копируем миллионы идентификаторов. Первая ссылка
        # нужна, чтобы отчёты сразу показывали незавершённую индексацию.
        conn.execute("DELETE FROM meta WHERE key='insights_scope'")
        conn.execute("INSERT INTO insight_pending(link) SELECT mid FROM reply_msgs WHERE 1=1 ORDER BY id LIMIT 1 "
                     "ON CONFLICT(link) DO NOTHING")
        conn.execute("INSERT INTO meta(key,value) VALUES('insights_seeded_v2','1') ON CONFLICT(key) DO NOTHING")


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


def _edits(e):
    if e["action"] == "escalated" and e["detail"] == "deadline":
        return {"escalated": e["at_ts"]}
    if e["action"] in ("edited", "escalated") and e["detail"]:
        return json.loads(e["detail"])
    return {}


def _timeline(group, events, initial_sla):
    """Восстановить состояние по датам писем и действий, включая решения без ответа.

    При одинаковой секунде письмо учитывается перед ручной отметкой о решении.
    Вычисленная пометка reopened отдельно не воспроизводится, её источник — входящее.
    """
    first = group[0]
    data: dict[str, Any] = dict(opened=first["ts"], last_at=group[-1]["ts"], first_reply=None, answered_by=None,
        waiting_since=None, incoming=0, outgoing=0, turns=0, flag=0, waited=0,
        first_cycle_out=0, first_closed=None, closed_at=None, state="new", owner="", priority="normal",
        sla_seconds=initial_sla, reopens=0, transfers=0, due_at=None, escalated=None)
    notes = iter(events)
    note = next(notes, None)

    def close_interval(ts):
        if data["waiting_since"] is not None:
            data["waited"] += max(0, ts - data["waiting_since"])
            data["waiting_since"] = None
            data["escalated"] = None

    def manual(e):
        change = _edits(e)
        target = change.get("state")
        if target and target != "resolved":
            # Ветка могла открыться до того, как её связали с уже закрытой.
            data["closed_at"] = None
        if target in CLOSED:
            close_interval(e["at_ts"])
            if target == "resolved" and data["first_closed"] is None:
                data["first_closed"] = e["at_ts"]
        elif target and data["state"] == "resolved":
            # Входящее, попавшее в индекс с опозданием, могло уже открыть
            # вопрос до ручного возврата. Учитываем фактический переход один раз.
            data["reopens"] += 1
        restoring = target in ("new", "working", "forwarded") and data["state"] in CLOSED
        if (target == "reopened" or restoring) and data["waiting_since"] is None:
            data.update(waiting_since=e["at_ts"], due_at=None, escalated=None)
        # Счётчики отдельных карточек нельзя переносить как абсолютные значения.
        if "transfers" in change:
            data["transfers"] += 1
        for k in ("owner", "priority", "sla_seconds", "state", "closed_at",
                  "due_at", "escalated"):
            if k in change:
                data[k] = change[k]

    for r in group:
        ts = r["ts"]
        while note is not None and note["at_ts"] < ts:
            manual(note)
            note = next(notes, None)
        if r["dir"] == rp.IN:
            data["incoming"] += 1
            if data["state"] == "excluded":
                continue
            if data["state"] == "resolved":
                data.update(state="reopened", closed_at=None, reopens=data["reopens"] + 1, due_at=None)
            elif data["state"] == "waiting":
                data["state"] = "working"
            if data["waiting_since"] is None:
                data.update(waiting_since=ts, turns=data["turns"]+1, escalated=None)
            if data["first_closed"] is None:
                data["flag"] |= int(r["flag_ans"])
        else:
            data["outgoing"] += 1
            if data["state"] in CLOSED:
                continue
            if data["first_closed"] is None:
                data["first_cycle_out"] += 1
                if data["first_reply"] is None:
                    data.update(first_reply=ts, answered_by=r["account_id"])
            close_interval(ts)
            data["state"] = "waiting"
    while note is not None:
        manual(note)
        note = next(notes, None)
    return data


def _events(conn, cid):
    return conn.execute("SELECT at_ts,action,detail FROM insight_events WHERE card_id=? "
                        "AND action IN ('edited','escalated') ORDER BY at_ts,id", (cid,)).fetchall()


def _sync_group(conn, group, old, departments, opts, calendar, now):
    first = group[0]
    card_id = first["id"]
    # Письма из разных ящиков могут прийти в индекс в обратном порядке.
    # Начальная тема, ящик и отдел должны относиться к одному и тому же письму.
    current = old.get(card_id)
    donors = [old[r["id"]] for r in group[1:] if r["id"] in old]
    previous = current or (donors[0] if donors else None)
    initial = ((previous["initial_sla"] or previous["sla_seconds"]) if previous
               else int(opts["sla_hours"] * 3600))
    origin = {}
    if (not current or not current["active"] or current["account_id"] != first["account_id"]
            or current["opened"] != first["ts"]):
        opening = departments.at(first["account_id"], first["ts"])
        origin = dict(account_id=first["account_id"], department=opening[0] if opening else "Без отдела",
                      estimated_department=int(departments.predates_history(first["account_id"], first["ts"])))
    if not current:
        values = dict(id=card_id, **origin, updated=now, initial_sla=initial,
                      business=previous["business"] if previous else int(opts["sla_business"]),
                      calendar=previous["calendar"] if previous else calendar, **_timeline(group, (), initial))
        conn.execute(f"INSERT INTO insight_cards({','.join(values)}) VALUES({','.join('?' * len(values))})",
                     tuple(values.values()))
        if not donors:
            _activity(conn, card_id, now, "system", "created")
    if donors:
        # Одно запоздавшее письмо может объединить прежде независимые ветки.
        # Сохраняем id событий и повторяем их вместе с письмами по времени.
        for donor in donors:
            conn.execute("UPDATE insight_events SET card_id=? WHERE card_id=?", (card_id, donor["id"]))
            conn.execute("DELETE FROM insight_cards WHERE id=?", (donor["id"],))
    if previous:
        events = _events(conn, card_id) if donors or previous["revision"] > 1 else ()
        data = {**origin, **_timeline(group, events, initial)}
        changed = {k: v for k, v in data.items() if not current or current[k] != v}
        if data["reopens"] > previous["reopens"]:
            _activity(conn, card_id, now, "system", "reopened")
        if changed or donors or not current["active"]:
            changed.update(active=1, updated=now, revision=previous["revision"] + 1)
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
            cid = _sync_group(conn, group, old, departments, opts, calendar, now)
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
    first_end = reply or c["first_closed"] or until
    elapsed = max(0, first_end - opened)
    business = _seconds(c["calendar"], opened, first_end, cache) if reply or c["business"] else None
    balance = c["sla_seconds"] - (business if c["business"] else elapsed)
    sla = ("on_time" if balance >= 0 else "late") if reply else ("expired" if balance < 0 else "pending")
    if not reply and c["flag"]:
        sla = "unverified"
    if not reply and c["first_closed"] is not None and balance >= 0:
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
        fcr=bool(closed and c["turns"] == 1 and c["first_cycle_out"] == 1 and not c["reopens"] and not c["transfers"]
                 and reply and reply <= closed),
        overdue=left is not None and left < 0, soon=left is not None and 0 <= left <= 3600,
        unassigned=live and not c["owner"], repeat=c["incoming"] > 1,
        forgotten=live and waiting is not None and not c["owner"] and now - waiting >= 3 * DAY,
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


def _seed_batch(db, scope):
    """Поставить старые заголовки в очередь порциями. Курсор фиксируется вместе с порцией."""
    with db.transaction() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key=? AND EXISTS "
                           "(SELECT 1 FROM meta WHERE key='insights_scope' AND value=?)",
                           (_SEED, scope)).fetchone()
        if not row:
            return False
        after = int(row[0])
        end, size = conn.execute(
            "SELECT MAX(id),COUNT(*) FROM (SELECT id FROM reply_msgs WHERE id>? ORDER BY id LIMIT ?) batch",
            (after, _SEED_SIZE)).fetchone()
        if size:
            conn.execute("INSERT INTO insight_pending(link) SELECT mid FROM reply_msgs WHERE id>? AND id<=? "
                         "ON CONFLICT(link) DO NOTHING", (after, end))
        if size < _SEED_SIZE:
            conn.execute("DELETE FROM meta WHERE key=?", (_SEED,))
            return False
        conn.execute("UPDATE meta SET value=? WHERE key=?", (str(end), _SEED))
        return True


def _pending_count(db):
    # Пустая очередь между порциями ещё не означает готовность индекса.
    return db.scalar("SELECT COUNT(*) FROM insight_pending") or int(db.get_meta(_SEED) is not None)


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
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,'0')", (_SEED,))
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('insights_scope',?)", (scope,))
    if svc.db.get_meta(_SEED) is not None:
        while _seed_batch(svc.db, scope):
            if time.monotonic() - start >= max_seconds:
                return {"processed": 0, "pending": _pending_count(svc.db), "escalated": 0, "as_of": now}
    with svc.db.transaction() as conn:
        insight_staff.record(conn)
    departments = insight_staff.Directory(svc.db)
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
    pending = _pending_count(svc.db)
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
            if state == "waiting" and (row["waiting_since"] is not None or
                                       (row["state"] == "excluded" and not row["first_reply"])):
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
        if "state" in updates:
            group = conn.execute("SELECT r.* FROM insight_members i JOIN reply_msgs r ON r.id=i.message_id "
                                 "WHERE i.card_id=? ORDER BY r.ts,r.dir,r.id", (card_id,)).fetchall()
            if not group:
                raise ValidationError("Переписка недоступна. Обновите индекс.")
            updates.update(_timeline(group, _events(conn, card_id), row["initial_sla"] or row["sla_seconds"]))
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


def _as_of(db, rows, cutoff):
    """Восстановить карточки на один момент. Читаем события ограниченными пакетами."""
    while batch := list(islice(rows, 100)):
        changed = [r["id"] for r in batch if r["last_at"] > cutoff or r["updated"] > cutoff
                   or (r["escalated"] or 0) > cutoff or r["revision"] > 1]
        messages: defaultdict[int, list] = defaultdict(list)
        events: defaultdict[int, list] = defaultdict(list)
        if changed:
            marks = ",".join("?" * len(changed))
            for r in db.query("SELECT i.card_id,r.dir,r.account_id,r.ts,r.flag_ans FROM insight_members i "
                              "JOIN reply_msgs r ON r.id=i.message_id "
                              f"WHERE i.card_id IN ({marks}) AND r.ts<=? ORDER BY i.card_id,r.ts,r.dir,r.id",
                              (*changed, cutoff)):
                messages[r["card_id"]].append(r)
            for r in db.query("SELECT card_id,at_ts,action,detail FROM insight_events "
                              f"WHERE card_id IN ({marks}) AND at_ts<=? AND action IN ('edited','escalated') "
                              "ORDER BY card_id,at_ts,id", (*changed, cutoff)):
                events[r["card_id"]].append(r)
        for row in batch:
            cid = row["id"]
            if cid not in changed:
                yield row
            elif messages[cid]:
                yield {**dict(row), **_timeline(messages[cid], events[cid], row["initial_sla"] or row["sla_seconds"])}


def _rows(svc, *, since=None, until=None, account_id=None, department="", owner="", priority="", state="",
          focus="", now=None, historical=False):
    if ((state and state not in STATES) or (priority and priority not in PRIORITIES)
            or (focus and focus not in FILTERS)):
        raise ValidationError("Неизвестный фильтр обращений.")
    now = int(time.time() if now is None else now)
    where = ["c.active=1"]
    args = []
    for col, value in (("account_id", account_id), ("department", department), ("owner", owner),
                       ("priority", priority), ("state", state)):
        if value and (not historical or col in ("account_id", "department")):
            where.append("c." + col + "=?")
            args.append(value)
    if historical:
        where.append("c.opened<=?")
        args.append(now)
    elif state != "excluded":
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
    rows = _pages(svc.db, sql, args)
    for row in (_as_of(svc.db, rows, now) if historical else rows):
        if historical and ((state and row["state"] != state) or (owner and row["owner"] != owner)
                           or (priority and row["priority"] != priority)
                           or (state != "excluded" and row["state"] == "excluded")):
            continue
        c = _measure(row, now, calendars)
        if not focus or c[focus]:
            yield c


def _complete(db, coverage, pending, now):
    # Ответ мог прийти позднее периода открытия обращения или из другого ящика.
    return not (coverage["pending"] or pending or db.get_meta(_SEED) is not None or rp.pending_count(db) or db.scalar(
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
    pending = _pending_count(svc.db)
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
          "responder": "Сотрудник первого ответа", "reply_department": "Отдел первого ответа",
          "peer": "Клиент", "domain": "Домен клиента",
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
    "mean_response_s": "Среднее до ответа, с", "max_response_s": "Максимум до ответа, с",
    "forgotten": "Ждут 3 дня без владельца", "transfers": "Число передач",
    "overdue_pct": "Просрочено среди открытых, %", "unanswered": "Без ответа команды",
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
        counts["transfers"] += c["transfers"]
        counts["unanswered"] += c["waiting_for"] == "team"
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
                data["mean_response_s"] = round(sum(ordered) / len(ordered), 1) if ordered else None
                data["max_response_s"] = ordered[-1] if ordered else None
        data.update(sla_pct=rp._rate(c["on_time"], c["sla_total"]),
                    overdue_pct=rp._rate(c["overdue"], c["backlog"]),
                    fcr_pct=rp._rate(c["fcr"], c["resolved"]),
                    reopen_pct=rp._rate(c["reopened"], c["ever_resolved"]),
                    workload=c["incoming"] + c["outgoing"])
        return data


def report(svc, *, since, until, account_id=None, department="", group_by="department", metrics=None,
           state="", owner="", priority="", now=None, as_of=None, period_end=False, mask=False, watermark="",
           formula=""):
    """Показатели по дате открытия. Срез возможен на общую дату либо на конец каждого периода."""
    if since is None or until <= since or until - since > 3660 * DAY:
        raise ValidationError("Для отчёта выберите период до десяти лет.")
    metrics = list(dict.fromkeys(metrics or DEFAULT_METRICS))
    if group_by not in GROUPS or not set(metrics).issubset(METRICS):
        raise ValidationError("Неверная группировка или метрика отчёта.")
    custom = insight_kpi.compile_formula(formula, METRICS)
    now = int(time.time() if now is None else now)
    if (as_of is not None and (period_end or as_of > now or as_of < 1)) or (period_end and until <= 0):
        raise ValidationError("Проверьте дату среза. Можно выбрать один режим расчёта до текущего момента.")
    if len(watermark) > 80 or not watermark.isprintable():
        raise ValidationError("Водяной знак должен занимать одну строку до 80 знаков.")
    watermark = watermark.strip()
    tz = svc.local_tz()
    # При переходе на летнее время сравниваем календарные дни в часовом поясе службы.
    try:
        start_local = datetime.fromtimestamp(since, tz)
        previous_since = int((start_local - (datetime.fromtimestamp(until, tz) - start_local)).timestamp())
        datetime.fromtimestamp(previous_since, timezone.utc)
    except (OverflowError, ValueError, OSError):
        raise ValidationError("Предыдущий период за пределами календаря.") from None
    staff = insight_staff.Directory(svc.db) if group_by in ("responder", "reply_department") else None
    mask_key = svc.db.secret.derive("insights-groups-v1") if mask else None

    def result(group):
        data = group.result()
        if custom:
            data["kpi"] = custom(data)
        return data

    estimated_department = False

    def calculate(start, end, cutoff):
        nonlocal estimated_department
        groups: defaultdict[str, _Aggregate] = defaultdict(_Aggregate)
        overall = _Aggregate()
        for c in _rows(svc, since=start, until=end, account_id=account_id, department=department, owner=owner,
                       state=state, priority=priority, now=cutoff, historical=period_end or as_of is not None):
            if (department or group_by == "department") and c["estimated_department"]:
                estimated_department = True
            if group_by in ("day", "month"):
                key = datetime.fromtimestamp(c["opened"], tz).strftime("%Y-%m" if group_by == "month" else "%Y-%m-%d")
            elif group_by == "domain":
                key = c["peer"].rsplit("@", 1)[-1] if "@" in c["peer"] else "Без домена"
            elif staff is not None:
                assignment = staff.at(c["answered_by"], c["first_reply"])
                key = assignment[int(group_by == "responder")] if assignment else "Без первого ответа"
            else:
                key = c[group_by] or "Без ответственного"
                if group_by in ("state", "priority"):
                    key = (STATES if group_by == "state" else PRIORITIES)[key]
            if mask_key and group_by not in ("day", "month", "state", "priority"):
                key = "Группа " + hmac.new(mask_key, (group_by + "\x00" + key).encode(), "sha256").hexdigest()[:12]
            groups[key].add(c)
            overall.add(c)
        return [{"group": name, **result(group)} for name, group in sorted(groups.items())], result(overall)

    selected_at = min(now, until - 1) if period_end else (as_of or now)
    previous_at = min(now, since - 1) if period_end else (as_of or now)
    rows, summary = calculate(since, until, selected_at)
    previous_rows, previous = calculate(previous_since, since, previous_at)
    ids = [account_id] if account_id else None
    coverage = rp.period_coverage(svc.db, ids, previous_since, until)
    if mask:
        coverage.pop("by_account", None)
    return {"columns": [{"key": "group", "title": GROUPS[group_by]}] +
                       [{"key": k, "title": METRICS[k]} for k in metrics] +
                       ([{"key": "kpi", "title": "KPI · " + formula.strip()}] if custom else []),
            "formula": formula.strip(),
            "rows": rows, "summary": summary, "previous_rows": previous_rows, "previous": previous,
            "since": since, "until": until, "as_of": selected_at, "previous_as_of": previous_at,
            "previous_since": previous_since, "previous_until": since, "period_end": period_end, "generated_at": now,
            "mask": bool(mask), "watermark": watermark, "coverage": coverage,
            "estimated_staff": bool(estimated_department or (staff and staff.estimated)),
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
        if result.get("watermark"):
            row.append("Метка" if stream.tell() == 0 else result["watermark"])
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
    for k in ("since", "until", "as_of", "previous_since", "previous_until", "previous_as_of", "generated_at"):
        if k not in result:
            continue
        info.append([k, datetime.fromtimestamp(result[k], timezone.utc).isoformat()])
    info.append(["Полные данные", result["complete"]])
    info.append(["Маскировка", bool(result.get("mask"))])
    info.append(["Оценка по первому известному назначению", bool(result.get("estimated_staff"))])
    if result.get("formula"):
        info.append(["KPI", result["formula"]])
    if result.get("watermark"):
        mark = result["watermark"]
        for ws in wb.worksheets:
            ws.oddHeader.center.text = mark.replace("&", "&&")
            ws.append(["Метка", mark])
            ws.cell(ws.max_row, 2).data_type = "s"
    stream = io.BytesIO()
    wb.save(stream)
    return stream.getvalue()
