"""Фактическая обработка внешних писем по сотрудникам, ящикам и отделам."""

from __future__ import annotations

import time
from collections import Counter, defaultdict

from . import insight_staff, insights, replies
from .errors import ValidationError

_BATCH = 1000


def _traffic(db, start, end):
    """В рамках ящика одинаковые Message-ID учитываются один раз, включая копии в разных папках."""
    cursor = (start, 0)
    while True:
        rows = db.query(
            "SELECT r.ts,r.id,r.account_id,r.peer,r.dir FROM reply_msgs r "
            "LEFT JOIN reply_retry f ON f.message_id=r.id "
            "WHERE (r.ts,r.id)>(?,?) AND r.ts<? AND r.kind=0 AND r.dir IN (1,2) AND f.message_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM reply_msgs s WHERE s.mid=r.mid AND s.account_id=r.account_id "
            "AND s.peer=r.peer AND s.dir=r.dir AND s.kind=0 AND s.ts>0 AND (s.ts,s.id)<(r.ts,r.id) "
            "AND NOT EXISTS (SELECT 1 FROM reply_retry x WHERE x.message_id=s.id)) "
            "ORDER BY r.ts,r.id LIMIT ?", (*cursor, end, _BATCH))
        yield from rows
        if len(rows) < _BATCH:
            return
        cursor = (rows[-1]["ts"], rows[-1]["id"])


def _transfers(db, start, end, accepted):
    """История владельцев. Не считать смену имени назначением реальному сотруднику из адресной книги."""
    cursor = (0, 0)
    last_card, old = None, ""
    while True:
        rows = db.query(
            "SELECT e.card_id,e.id,e.at_ts,e.action,e.detail,c.account_id FROM insight_events e "
            "JOIN insight_cards c ON c.id=e.card_id AND c.active=1 AND c.state<>'excluded' "
            "WHERE e.action IN ('edited','escalated') AND c.transfers>0 AND e.at_ts<? AND (e.card_id,e.id)>(?,?) "
            "ORDER BY e.card_id,e.id LIMIT ?", (end, *cursor, _BATCH))
        for r in rows:
            if last_card != r["card_id"]:
                last_card, old = r["card_id"], ""
            updates = insights._edits(r)
            new = updates.get("owner", old)
            if "transfers" in updates and r["at_ts"] >= start and accepted(r["account_id"], r["at_ts"]):
                yield old or "Без ответственного", new or "Без ответственного"
            old = new
        if len(rows) < _BATCH:
            return
        cursor = (rows[-1]["card_id"], rows[-1]["id"])


def workload(svc, *, since, until, now=None, account_id=None, department="", min_open=5, overdue_pct=25):
    """Отсчёт по дате фактического действия. Открытая очередь учитывается независимо от её возраста."""
    if since is None or until <= since or until-since > 3660*insights.DAY:
        raise ValidationError("Выберите период работы от одного дня до десяти лет.")
    if not 1 <= min_open <= 1000000 or not 0 <= overdue_pct <= 100:
        raise ValidationError("Проверьте порог нагрузки.")
    now = int(time.time() if now is None else now)
    end = min(now+1, until)
    ctx = replies.Context(svc)
    settings = replies.calc_settings(svc)
    excluded = replies.compile_excludes(settings["exclude"])
    schedule = insights._schedule(insights._calendar(svc, settings))
    staff = insight_staff.Directory(svc.db)
    people: defaultdict[tuple, Counter] = defaultdict(Counter)
    teams: defaultdict[str, Counter] = defaultdict(Counter)
    responses: defaultdict[tuple, Counter] = defaultdict(Counter)

    def accepted(aid, ts):
        if account_id is not None and aid != account_id:
            return None
        entry = staff.at(aid, ts)
        return entry if entry and (not department or entry[0] == department) else None

    def groups(aid, ts):
        entry = accepted(aid, ts)
        if entry:
            yield people[entry]
            yield teams[entry[0]]

    for r in _traffic(svc.db, since, end):
        peer = r["peer"]
        if "@" not in peer or peer.rsplit("@", 1)[-1] in ctx.org_domains or excluded(peer):
            continue
        ts = r["ts"]
        for g in groups(r["account_id"], ts):
            g["messages"] += 1
            if r["dir"] == replies.IN:
                g["incoming"] += 1
            else:
                g["outgoing"] += 1
                g["weekend"] += schedule.weekday(schedule.local(ts)) >= 5
                g["afterhours"] += not schedule.in_hours(ts)

    calendars: dict = {}
    # Исключение старых закрытых карточек важно для архивов, где годами накапливаются обращения.
    sql = ("SELECT c.* FROM insight_cards c JOIN reply_msgs r ON r.id=c.id WHERE c.active=1 "
           "AND c.state<>'excluded' AND ((c.state<>'resolved' AND c.waiting_since IS NOT NULL) OR "
           "(c.first_reply>=? AND c.first_reply<?))")
    for row in insights._pages(svc.db, sql, (since, end)):
        c = insights._measure(row, now, calendars)
        if c["first_reply"] is not None and since <= c["first_reply"] < end:
            target = accepted(c["answered_by"], c["first_reply"])
            if target and c["estimated_department"]:
                staff.estimated = True
            if target and target[0] != c["department"]:
                pair = responses[(c["department"], target[0])]
                pair["count"] += 1
                pair["on_time"] += c["sla"] == "on_time"
                pair["elapsed"] += c["first_response_s"]
            for g in groups(c["answered_by"], c["first_reply"]):
                g["first_replies"] += 1
                g["on_time"] += c["sla"] == "on_time"
                g["elapsed"] += c["first_response_s"]
                g["max_response_s"] = max(g["max_response_s"], c["first_response_s"])
        if c["waiting_for"] == "team":
            for g in groups(c["account_id"], now):
                g["waiting"] += 1
                g["overdue"] += c["overdue"]
                g["forgotten"] += c["forgotten"]

    def results(counts):
        overdue = replies._rate(counts["overdue"], counts["waiting"])
        mean = round(counts["elapsed"] / counts["first_replies"], 1) if counts["first_replies"] else None
        fields = ("messages", "incoming", "outgoing", "weekend", "afterhours", "first_replies",
                  "on_time", "waiting", "overdue", "forgotten")
        return {**{k: counts[k] for k in fields}, "mean_response_s": mean, "overdue_pct": overdue,
                "max_response_s": counts["max_response_s"] if counts["first_replies"] else None,
                "overloaded": (counts["waiting"] >= min_open and counts["overdue"] > 0
                               and counts["overdue"] * 100 >= overdue_pct * counts["waiting"])}

    flows = Counter(_transfers(svc.db, since, end, accepted))
    return {"staff": [dict(department=d, name=n, **results(c)) for (d, n), c in sorted(people.items())],
            "departments": [dict(department=d, **results(c)) for d, c in sorted(teams.items())],
            "transfers": [{"source": a, "target": b, "count": cnt} for (a, b), cnt in flows.most_common(100)],
            "cross_team": [{"source": a, "target": b, "count": c["count"], "on_time": c["on_time"],
                            "mean_response_s": round(c["elapsed"]/c["count"], 1)}
                           for (a, b), c in sorted(responses.items())],
            "estimated_staff": staff.estimated,
            "transfer_count": sum(flows.values()), "since": since, "until": until, "as_of": now,
            "complete": insights._complete(svc.db, {"pending": 0}, svc.db.scalar(
                "SELECT 1 FROM insight_pending LIMIT 1"), now)}
