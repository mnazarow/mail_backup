"""Клиенты. Один внешний адрес с личной перепиской во всех ящиках организации."""

from __future__ import annotations

import re
import time
from collections import Counter, defaultdict
from datetime import datetime
from itertools import groupby

from . import insight_text, insights, replies, search
from .errors import ValidationError

DAY = 86400
# Идём по индексу (peer,ts,id). Каждая страница списка ограничена числом рассматриваемых адресов.
_SCAN = 300
_BATCH = 400
_COMPLAINT = re.compile(r"\b(?:жалоб\w*|претензи\w*|недовол\w*|рекламаци\w*|complain\w*|unhappy)\b", re.I)
_OFFER = re.compile(r"\b(?:коммерческ\w+\s+предложени\w*|кп|смет[ауые]|quotation|price quote|proposal)\b", re.I)
FOCUS = {"", "dormant", "unanswered", "repeat_complaint", "offer", "promise", "review", "forgotten"}
KIND = {"", "complaint", "offer", "promise", "review", "unanswered"}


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


def _messages(svc, peers, end, read_text):
    """Дубликаты из копий скрываются, у связанных сообщений сохраняется связь с обращением."""
    marks = ",".join("?" * len(peers))
    field = "substr(t.body,1,6000)" if read_text else "NULL"
    text_join = (f"LEFT JOIN search_state s ON s.message_id=m.id AND s.stage>={search._BODY} "
                 f"LEFT JOIN {search.FTS_TABLE} t ON t.rowid=s.message_id ") if read_text else ""
    sql = (
        "SELECT r.id,r.account_id,r.peer,r.mid,r.dir,r.ts,r.root,r.parent,m.subject,m.folder,a.name AS mailbox,"
        f"c.id AS card_id,c.waiting_since,c.state,c.owner,c.closed_at,{field} AS body "
        "FROM reply_msgs r JOIN messages m ON m.id=r.id JOIN accounts a ON a.id=r.account_id "
        "LEFT JOIN insight_members im ON im.message_id=r.id LEFT JOIN insight_cards c ON c.id=im.card_id "
        "LEFT JOIN reply_retry f ON f.message_id=r.id " + text_join +
        f"WHERE r.peer IN ({marks}) AND r.kind=? AND r.dir IN (1,2) AND r.ts>0 AND r.ts<? "
        "AND f.message_id IS NULL AND (c.id IS NULL OR (c.active=1 AND c.state<>'excluded')) "
        # Та же копия может быть в другой папке или другом ящике. Предпочтение имеет копия на доске.
        "AND (im.card_id IS NOT NULL OR NOT EXISTS (SELECT 1 FROM reply_msgs rr "
        "JOIN insight_members ii ON ii.message_id=rr.id WHERE rr.mid=r.mid AND rr.peer=r.peer)) ")
    args = (*peers, replies.PERSONAL, end)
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


def _history(rows, since, now, tz, idle_days, *, details=False, kind="", offset=0, limit=50):
    """Письма поступают от новых к старым. Поздние входящие закрывают предложения своей цепочки."""
    seen, cards, mailboxes, waiting = set(), set(), set(), set()
    activity: defaultdict[str, Counter] = defaultdict(Counter)
    later: dict[int, int] = {}
    counts: Counter[str] = Counter()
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
        mailboxes.add(row["mailbox"])
        if details:
            month = datetime.fromtimestamp(ts, tz).strftime("%Y-%m")
            activity[month][key] += 1
        if incoming:
            for token in (row["parent"], row["root"]):
                if token is not None:
                    later.setdefault(token, ts)
        unanswered = (incoming and row["card_id"] is not None and row["state"] not in insights.CLOSED
                      and ts == row["waiting_since"])
        if row["card_id"] is not None:
            cards.add(row["card_id"])
            if unanswered and row["card_id"] not in waiting:
                waiting.add(row["card_id"])
                counts["unanswered"] += 1
                counts["forgotten"] += int(not row["owner"] and now - ts >= 3 * DAY)
        body = insight_text._SIGN.split(search.strip_quotes(row["body"] or ""), 1)[0]
        counts["with_body"] += bool(body)
        value = (row["subject"] or "")[:512] + "\n" + body
        complaint = incoming and bool(_COMPLAINT.search(value))
        offer = (not incoming and bool(_OFFER.search(value)) and now - ts >= 3 * DAY
                 and not row["closed_at"] and later.get(row["mid"], 0) <= ts and later.get(row["root"], 0) <= ts)
        promises = []
        if insight_text._PROMISE.search(value):
            promises = insight_text._annotate(row, value, now, tz)["promises"]
        review = any(v["check"] for v in promises)
        counts["complaints"] += complaint
        counts["offers"] += offer
        counts["promises"] += len(promises)
        counts["review"] += sum(bool(v["check"]) for v in promises)
        if not details or (kind and not {"complaint": complaint, "offer": offer, "review": review,
                                         "promise": bool(promises), "unanswered": unanswered}[kind]):
            continue
        counts["matched"] += 1
        if offset < counts["matched"] <= offset + limit:
            item = {k: row[k] for k in ("id", "card_id", "mailbox", "ts", "account_id", "dir", "folder", "subject")}
            items.append(dict(item, promises=promises, complaint=complaint, offer=offer, unanswered=unanswered))
    if last is None:
        return None
    return dict(anchor=anchor, peer=peer, last=last, incoming=counts["incoming"], outgoing=counts["outgoing"],
                current=counts["current"], previous=counts["previous"] if since is not None else None,
                cards=len(cards), accounts=sorted(mailboxes), unanswered=counts["unanswered"],
                forgotten=counts["forgotten"], complaints=counts["complaints"], offers=counts["offers"],
                promises=counts["promises"], review=counts["review"], with_body=counts["with_body"],
                dormant=bool(counts["incoming"] and now - last >= idle_days * DAY),
                activity=[{"month": m, "incoming": v["incoming"], "outgoing": v["outgoing"]}
                          for m, v in sorted(activity.items(), reverse=True)[:24]],
                messages=items, matched=counts["matched"])


def _complete(svc, now):
    return insights._complete(svc.db, {"pending": 0}, svc.db.scalar("SELECT 1 FROM insight_pending LIMIT 1"), now)


def clients(svc, *, since=None, now=None, account_id=None, department="", query="", focus="", after=None,
            idle_days=30, with_text=False, limit=50):
    """Фильтры находят клиента. Отсутствие ответа проверяется во всех ящиках, включая коллег."""
    if focus not in FOCUS or not 1 <= idle_days <= 3650 or not 1 <= limit <= 100:
        raise ValidationError("Проверьте отбор клиентов.")
    now = int(time.time() if now is None else now)
    accept, tz = _eligible(svc), svc.local_tz()
    where = ["r.kind=?", "r.dir IN (1,2)", "r.ts>0", "r.ts<=?", "r.peer<>''"]
    args = [replies.PERSONAL, now]
    if after:
        where.append("r.peer<?")
        args.append(_address(svc, after))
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
    candidates = svc.db.query("SELECT r.peer, MAX(r.id) AS anchor FROM reply_msgs r WHERE " +
                              " AND ".join(where) + " GROUP BY r.peer ORDER BY r.peer DESC LIMIT ?", (*args, _SCAN+1))
    read = with_text and _text_allowed(svc)
    visible = [r for r in candidates[:_SCAN] if accept(r["peer"])]
    items, cursor = [], None
    if visible:
        rows = _messages(svc, [r["peer"] for r in visible], now+1, read)
        for _, group in groupby(rows, key=lambda r: r["peer"]):
            data = _history(group, since, now, tz, idle_days)
            if not data:
                continue
            if focus and not {"dormant": data["dormant"], "repeat_complaint": data["complaints"] >= 2,
                              "offer": data["offers"], "promise": data["promises"], "review": data["review"],
                              "unanswered": data["unanswered"], "forgotten": data["forgotten"]}[focus]:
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
