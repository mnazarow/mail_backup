"""Клиенты. Один внешний адрес с личной перепиской во всех ящиках организации."""

from __future__ import annotations

import re
import time
from collections import Counter, defaultdict
from datetime import datetime
from itertools import groupby

from . import insight_language as language
from . import insight_text, insights, replies, search
from .errors import ValidationError

DAY = 86400
# Идём по индексу (peer,ts,id). Каждая страница списка ограничена числом рассматриваемых адресов.
_SCAN = 300
_BATCH = 400
_OFFER = re.compile(r"\b(?:коммерческ\w+\s+предложени\w*|кп|смет[ауые]|quotation|price quote|proposal)\b", re.I)
FOCUS = {"", "dormant", "unanswered", "repeat_complaint", "offer", "promise", "review", "forgotten",
         "risk", "repeat", "lost", "silent", "open_complaint", "unresolved", "leaving", "delay", "evidence"}
KIND = {"", "complaint", "offer", "promise", "review", "unanswered", "unresolved", "leaving", "delay", "evidence"}
_STATUSES = {"promise": {"pending", "kept", "cancelled", "dismissed"},
             "complaint": {"pending", "resolved", "dismissed"}}


def _address(svc, anchor):
    row = svc.db.query_one("SELECT peer FROM reply_msgs WHERE id=?", (anchor,))
    if not row or "@" not in row[0]:
        raise ValidationError("Адрес отсутствует в индексе ответов. Обновите список.")
    return row[0]


def _eligible(svc):
    internal = replies.Context(svc).org_domains
    excluded = replies.compile_excludes(replies.calc_settings(svc)["exclude"])
    return lambda peer: "@" in peer and peer.rsplit("@", 1)[-1] not in internal and not excluded(peer)


def _text_allowed(svc):
    return bool(svc.rt("search", "enabled")) and search.bodies_enabled(svc) and search.fts_available(svc.db)


def _messages(svc, peers, end, read_text, *, message_id=None):
    """Дубликаты из копий скрываются, у связанных сообщений сохраняется связь с обращением."""
    marks = ",".join("?" * len(peers))
    field = "substr(t.body,1,6000)" if read_text else "NULL"
    text_join = (f"LEFT JOIN search_state s ON s.message_id=m.id AND s.stage>={search._BODY} "
                 f"LEFT JOIN {search.FTS_TABLE} t ON t.rowid=s.message_id ") if read_text else ""
    sql = (
        "SELECT r.id,r.account_id,r.peer,r.mid,r.dir,r.ts,r.root,r.parent,m.subject,m.folder,a.name AS mailbox,"
        "p.status AS promise_status,p.revision AS promise_rev,z.status AS complaint_status,z.revision AS complaint_rev,"
        "c.sla_seconds,c.due_at,c.business,c.calendar,c.reopens,c.transfers,"
        f"c.id AS card_id,c.waiting_since,c.state,c.owner,c.closed_at,{field} AS body "
        "FROM reply_msgs r JOIN messages m ON m.id=r.id JOIN accounts a ON a.id=r.account_id "
        "LEFT JOIN insight_reviews p ON p.message_id=r.id AND p.signal='promise' "
        "LEFT JOIN insight_reviews z ON z.message_id=r.id AND z.signal='complaint' "
        "LEFT JOIN insight_members im ON im.message_id=r.id LEFT JOIN insight_cards c ON c.id=im.card_id "
        "LEFT JOIN reply_retry f ON f.message_id=r.id " + text_join +
        f"WHERE r.peer IN ({marks}) AND r.kind=? AND r.dir IN (1,2) AND r.ts>0 AND r.ts<? "
        "AND f.message_id IS NULL AND (c.id IS NULL OR (c.active=1 AND c.state<>'excluded')) "
        # Та же копия может быть в другой папке или другом ящике. Предпочтение имеет копия на доске.
        "AND (im.card_id IS NOT NULL OR NOT EXISTS (SELECT 1 FROM reply_msgs rr "
        "JOIN insight_members ii ON ii.message_id=rr.id WHERE rr.mid=r.mid AND rr.peer=r.peer)) ")
    args = (*peers, replies.PERSONAL, end)
    if message_id is not None:
        sql += "AND r.id=? "
        args = (*args, message_id)
    tail = "ORDER BY r.peer DESC,r.ts DESC,r.id DESC LIMIT ?"
    cursor: tuple = ()
    while True:
        key = "AND (r.peer,r.ts,r.id)<(?,?,?) " if cursor else ""
        rows = svc.db.query(sql + key + tail, (*args, *cursor, _BATCH))
        if read_text and not _text_allowed(svc):
            raise ValidationError("Политика чтения текстов изменилась. Повторите расчёт.")
        yield from rows
        if len(rows) < _BATCH:
            return
        r = rows[-1]
        cursor = (r["peer"], r["ts"], r["id"])


def _delay(row, now, calendars):
    """Факты о текущей просрочке. Владелец и передачи видны на момент расчёта."""
    start = row["waiting_since"]
    elapsed = insights._seconds(row["calendar"], start, now, calendars) if row["business"] else now - start
    late = elapsed > row["sla_seconds"]
    deadline = row["due_at"] is not None and now > row["due_at"]
    if not late and not deadline:
        return []
    return [key for key, present in (("sla", late), ("deadline", deadline), ("owner", not row["owner"]),
                                     ("handoff", row["transfers"]), ("reopened", row["reopens"])) if present]


def _history(rows, since, now, tz, idle_days, *, details=False, kind="", offset=0, limit=50):
    """Письма поступают от новых к старым. Поздние входящие закрывают предложения своей цепочки."""
    seen, cards, mailboxes, waiting = set(), set(), set(), set()
    activity: defaultdict[str, Counter] = defaultdict(Counter)
    later: dict[int, int] = {}
    counts: Counter[str] = Counter()
    problems: Counter[str] = Counter()
    delays: Counter[str] = Counter()
    calendars: dict[str, replies.Schedule] = {}
    context = language.FollowUps()
    items = []
    anchor = peer = last = None
    previous = since - (now + 1 - since) if since is not None else None
    for row in rows:
        if row["mid"] in seen:
            continue
        seen.add(row["mid"])
        if anchor is None:
            anchor, peer, last = row["id"], row["peer"], row["ts"]
        ts = row["ts"]
        incoming = row["dir"] == replies.IN
        key = "incoming" if incoming else "outgoing"
        counts[key] += 1
        if since is None or ts >= since:
            counts["current"] += 1
        elif previous is not None and ts >= previous:
            counts["previous"] += 1
            counts["previous_incoming"] += incoming
        mailboxes.add(row["mailbox"])
        if details:
            month = datetime.fromtimestamp(ts, tz).strftime("%Y-%m")
            activity[month][key] += 1
        if incoming:
            for token in (row["parent"], row["root"]):
                if token is not None:
                    later.setdefault(token, ts)
        # При ручном возврате ожидание начинается с действия оператора, а не с даты письма.
        unanswered = (incoming and row["card_id"] is not None and row["state"] not in insights.CLOSED
                      and row["waiting_since"] is not None and row["card_id"] not in waiting)
        if row["card_id"] is not None:
            cards.add(row["card_id"])
            if unanswered:
                waiting.add(row["card_id"])
                counts["unanswered"] += 1
                age = now - row["waiting_since"]
                counts["forgotten"] += int(not row["owner"] and age >= 3 * DAY)
                counts["lost"] += int(age >= 7 * DAY)
        delay = _delay(row, now, calendars) if unanswered else []
        delays.update(delay)
        counts["delay"] += bool(delay)
        value, body = language.message_text(row["subject"], row["body"])
        counts["with_body"] += bool(body)
        signals = language.signals(value) if incoming else {}
        complaint = incoming and signals["complaint"]
        pending = row["complaint_status"] in (None, "pending") and row["state"] not in insights.CLOSED
        leaving = incoming and signals["leaving"] and pending
        unresolved = complaint and pending
        counts["leaving"] += leaving
        counts["unresolved"] += unresolved
        if unresolved:
            topics = insight_text._terms(value)[1]
            topics.pop("Претензия", None)
            problems.update(topics.keys())
        offer = (not incoming and bool(_OFFER.search(value)) and now - ts >= 3 * DAY
                 and not row["closed_at"] and later.get(row["mid"], 0) <= ts and later.get(row["root"], 0) <= ts)
        promises = []
        if language._INTENT.search(value):
            promises = insight_text._annotate(row, value, now, tz)["promises"]
        context.inspect(row, value, promises)
        evidence = any("evidence" in p for p in promises)
        counts["evidence"] += evidence
        if row["promise_status"] not in (None, "pending"):
            for p in promises:
                p["check"] = False
        review = any(v["check"] for v in promises)
        counts["complaints"] += complaint
        counts["open_complaints"] += int(complaint and row["complaint_status"] in (None, "pending"))
        counts["offers"] += offer
        counts["promises"] += len(promises)
        counts["review"] += sum(bool(v["check"]) for v in promises)
        if not details or (kind and not {"complaint": complaint, "offer": offer, "review": review,
                                         "delay": delay, "leaving": leaving, "unresolved": unresolved,
                                         "evidence": evidence,
                                         "promise": bool(promises), "unanswered": unanswered}[kind]):
            continue
        counts["matched"] += 1
        if offset < counts["matched"] <= offset + limit:
            item = {k: row[k] for k in ("id", "card_id", "mailbox", "ts", "account_id", "dir", "folder", "subject")}
            reviews = {k: {"status": row[k+"_status"] or "pending", "revision": row[k+"_rev"] or 0}
                       for k, present in (("complaint", complaint), ("promise", promises)) if present}
            items.append(dict(item, promises=promises, complaint=complaint, offer=offer, unanswered=unanswered,
                              delay=delay, leaving=leaving, unresolved=unresolved, reviews=reviews))
    if last is None:
        return None
    silent = bool(counts["previous_incoming"] and not counts["current"])
    risks = [key for key, condition in (("lost", counts["lost"]), ("forgotten", counts["forgotten"]),
             ("review", counts["review"]), ("repeat_complaint", counts["open_complaints"] >= 2),
             ("offer", counts["offers"]), ("silent", silent), ("leaving", counts["leaving"]),
             ("delay", counts["delay"] and not counts["lost"] and not counts["forgotten"])) if condition]
    return dict(anchor=anchor, peer=peer, last=last, incoming=counts["incoming"], outgoing=counts["outgoing"],
                current=counts["current"], previous=counts["previous"] if since is not None else None,
                cards=len(cards), accounts=sorted(mailboxes), unanswered=counts["unanswered"],
                repeat=len(cards) > 1, lost=counts["lost"], silent=silent, risks=risks,
                delay=counts["delay"], delay_reasons=dict(delays), leaving=counts["leaving"],
                unresolved=counts["unresolved"], repeat_topics={k: v for k, v in problems.most_common() if v >= 2},
                evidence=counts["evidence"],
                open_complaints=counts["open_complaints"],
                forgotten=counts["forgotten"], complaints=counts["complaints"], offers=counts["offers"],
                promises=counts["promises"], review=counts["review"], with_body=counts["with_body"],
                dormant=bool(counts["incoming"] and now - last >= idle_days * DAY),
                activity=[{"month": m, "incoming": v["incoming"], "outgoing": v["outgoing"]}
                          for m, v in sorted(activity.items(), reverse=True)[:24]],
                messages=items, matched=counts["matched"])


def _complete(svc, now):
    return insights._complete(svc.db, {"pending": 0}, svc.db.scalar("SELECT 1 FROM insight_pending LIMIT 1"), now)


def review(svc, message_id, actor, *, signal, status, revision, with_text=False, now=None):
    """Решение по всем совпадениям одного типа в письме. Цитаты в БД не сохраняем."""
    if status not in _STATUSES.get(signal, set()) or revision < 0:
        raise ValidationError("Проверьте тип и результат проверки.")
    now = int(time.time() if now is None else now)
    peer = _address(svc, message_id)
    item = None
    if _eligible(svc)(peer):
        rows = _messages(svc, [peer], now+1, with_text and _text_allowed(svc), message_id=message_id)
        item = _history(rows, None, now, svc.local_tz(), 30, details=True, kind=signal)
    if not item or not item["matched"]:
        raise ValidationError("Отметка недоступна. Обновите переписку и проверьте настройки чтения.")
    with svc.db.transaction() as conn:
        if revision:
            cursor = conn.execute("UPDATE insight_reviews SET status=?,revision=revision+1,at_ts=?,actor=? "
                                  "WHERE message_id=? AND signal=? AND revision=?",
                                  (status, now, actor, message_id, signal, revision))
        else:
            cursor = conn.execute("INSERT INTO insight_reviews(message_id,signal,status,revision,at_ts,actor) "
                                  "VALUES(?,?,?,1,?,?) ON CONFLICT(message_id,signal) DO NOTHING",
                                  (message_id, signal, status, now, actor))
        if cursor.rowcount != 1:
            raise ValidationError("Отметку уже изменили. Обновите переписку.")
    svc.db.add_audit(actor, "insight_review", f"#{message_id} {signal} {status}")
    return {"status": status, "revision": revision + 1}


def _matches(data, focus):
    return not focus or bool({
        "dormant": data["dormant"], "repeat_complaint": data["complaints"] >= 2,
        "offer": data["offers"], "promise": data["promises"], "review": data["review"],
        "unanswered": data["unanswered"], "forgotten": data["forgotten"], "lost": data["lost"],
        "repeat": data["repeat"], "risk": data["risks"], "open_complaint": data["open_complaints"],
        "silent": data["silent"], "delay": data["delay"], "evidence": data["evidence"],
        "leaving": data["leaving"], "unresolved": data["unresolved"]}[focus])


def _domain_sql(db):
    if db.is_pg:
        return "split_part(r.peer,'@',2)"
    return "substr(r.peer,instr(r.peer,'@')+1)"


def _companies(svc, where, args, since, now, limit, focus, idle_days, read):
    """Ограничиваем страницу доменами. Один крупный домен читаем порциями по индексу адресов."""
    accept, tz = _eligible(svc), svc.local_tz()
    expr = _domain_sql(svc.db)
    source = " FROM reply_msgs r WHERE " + " AND ".join(where)
    limit = min(limit, 20)
    domains = svc.db.query(f"SELECT {expr} AS domain, MAX(r.id) AS anchor" + source +
                           f" GROUP BY {expr} ORDER BY domain DESC LIMIT ?", (*args, limit+1))
    selected = [r[0] for r in domains[:limit]]
    groups: defaultdict[str, Counter] = defaultdict(Counter)
    columns = ("incoming", "outgoing", "current", "previous", "cards", "unanswered", "forgotten", "lost",
               "complaints", "open_complaints", "offers", "promises", "review", "repeat", "silent", "dormant",
               "delay", "evidence", "leaving", "unresolved")
    last_peer = ""
    while selected:
        marks = ",".join("?" * len(selected))
        candidates = svc.db.query("SELECT DISTINCT r.peer" + source +
                                  f" AND {expr} IN ({marks}) AND r.peer>? ORDER BY r.peer LIMIT ?",
                                  (*args, *selected, last_peer, _SCAN))
        peers = [r[0] for r in candidates if accept(r[0])]
        if peers:
            rows = _messages(svc, peers, now+1, read)
            for peer, hist in groupby(rows, key=lambda r: r["peer"]):
                data = _history(hist, since, now, tz, idle_days)
                if not data or not _matches(data, focus):
                    continue
                g = groups[peer.rsplit("@", 1)[-1]]
                g["contacts"] += 1
                g["last"] = max(g["last"], data["last"])
                g["risk"] += bool(data["risks"])
                for col in columns:
                    g[col] += data[col] or 0
        if len(candidates) < _SCAN:
            break
        last_peer = candidates[-1][0]
    return {"items": [{"domain": d, **groups[d]} for d in selected if d in groups],
            "next": domains[limit-1][1] if len(domains) > limit else None,
            "with_text": read, "as_of": now, "complete": _complete(svc, now)}


def clients(svc, *, since=None, now=None, account_id=None, department="", query="", focus="", after=None,
            idle_days=30, with_text=False, limit=50, by_domain=False, domain=""):
    """Фильтры находят клиента. Отсутствие ответа проверяется во всех ящиках, включая коллег."""
    if focus not in FOCUS or not 1 <= idle_days <= 3650 or not 1 <= limit <= 100:
        raise ValidationError("Проверьте отбор клиентов.")
    now = int(time.time() if now is None else now)
    accept, tz = _eligible(svc), svc.local_tz()
    where = ["r.kind=?", "r.dir IN (1,2)", "r.ts>0", "r.ts<=?", "r.peer<>''"]
    args = [replies.PERSONAL, now]
    if after:
        anchor = _address(svc, after)
        where.append((_domain_sql(svc.db) if by_domain else "r.peer") + "<?")
        args.append(anchor.rsplit("@", 1)[-1] if by_domain else anchor)
    if by_domain:
        where.append("r.peer LIKE '%@_%'")
    if domain:
        where.append(_domain_sql(svc.db) + "=?")
        args.append(domain.strip().lower())
    if query.strip():
        where.append("r.peer LIKE ? ESCAPE '!'")
        q = query.strip().lower().replace("!", "!!").replace("%", "!%").replace("_", "!_")
        args.append("%" + q + "%")
    if account_id is not None:
        where.append("r.account_id=?")
        args.append(account_id)
    if department:
        where.append("r.account_id IN (SELECT a.id FROM accounts a LEFT JOIN employees e ON e.id=a.employee_id "
                     "WHERE COALESCE(NULLIF(TRIM(e.department),''),'Без отдела')=?)")
        args.append(department)
    read = with_text and _text_allowed(svc)
    if by_domain:
        return _companies(svc, where, args, since, now, limit, focus, idle_days, read)
    candidates = svc.db.query("SELECT r.peer, MAX(r.id) AS anchor FROM reply_msgs r WHERE " +
                              " AND ".join(where) + " GROUP BY r.peer ORDER BY r.peer DESC LIMIT ?", (*args, _SCAN+1))
    visible = [r for r in candidates[:_SCAN] if accept(r["peer"])]
    items, cursor = [], None
    if visible:
        rows = _messages(svc, [r["peer"] for r in visible], now+1, read)
        for _, group in groupby(rows, key=lambda r: r["peer"]):
            data = _history(group, since, now, tz, idle_days)
            if not data:
                continue
            if not _matches(data, focus):
                continue
            items.append(data)
            if len(items) >= limit and data["peer"] != candidates[-1]["peer"]:
                cursor = data["anchor"]
                break
    if not cursor and len(candidates) > _SCAN:
        cursor = candidates[_SCAN-1]["anchor"]
    return {"items": items, "next": cursor, "with_text": read, "as_of": now, "complete": _complete(svc, now)}


def profile(svc, anchor, *, since=None, now=None, idle_days=30, with_text=False, kind="", limit=50, offset=0):
    if kind not in KIND:
        raise ValidationError("Проверьте отбор переписки.")
    now = int(time.time() if now is None else now)
    peer = _address(svc, anchor)
    read = with_text and _text_allowed(svc)
    if _eligible(svc)(peer):
        data = _history(_messages(svc, [peer], now+1, read), since, now, svc.local_tz(), idle_days,
                        details=True, kind=kind, limit=limit, offset=offset)
        if data:
            return {**data, "with_text": read, "as_of": now, "complete": _complete(svc, now)}
    raise ValidationError("Клиент недоступен. Проверьте индекс и исключения.")
