"""Датированный справочник для отчётов. Не меняет права и текущие назначения."""

from __future__ import annotations

import time
from bisect import bisect_right
from collections import defaultdict

_SCHEMA = """
CREATE TABLE IF NOT EXISTS insight_staff_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    at_ts INTEGER NOT NULL, employee_id INTEGER, person TEXT NOT NULL, department TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_insight_staff ON insight_staff_history(account_id,at_ts,id);
"""

_CURRENT = ("SELECT a.id,a.name,e.id,e.full_name,e.department FROM accounts a "
            "LEFT JOIN employees e ON e.id=a.employee_id")


def ensure_schema(conn):
    conn.executescript(_SCHEMA)
    # При обновлении зафиксировать справочник до первой правки сотрудника.
    record(conn)


def _label(row):
    aid, name, eid, full_name, department = tuple(row)
    person = f"{full_name} · #{eid}" if eid else f"{name} · ящик #{aid}"
    return (department or "").strip() or "Без отдела", person


def record(conn, *, account_id=None, employee_id=None, now=None):
    """В транзакции назначения или при сверке сохранить только изменившиеся назначения."""
    query = _CURRENT
    args: tuple = ()
    if account_id is not None:
        query, args = query + " WHERE a.id=?", (account_id,)
    elif employee_id is not None:
        query, args = query + " WHERE e.id=?", (employee_id,)
    previous = {}
    if account_id is None and employee_id is None:
        sql = ("SELECT a.id,h.department,h.person FROM accounts a JOIN insight_staff_history h ON h.id="
               "(SELECT p.id FROM insight_staff_history p WHERE p.account_id=a.id "
               "ORDER BY p.at_ts DESC,p.id DESC LIMIT 1)")
        previous = {r[0]: (r[1], r[2]) for r in conn.execute(sql).fetchall()}
    ts = int(time.time() if now is None else now)
    pending = []
    for row in conn.execute(query, args).fetchall():
        aid = row[0]
        if args:
            old = conn.execute("SELECT department,person FROM insight_staff_history WHERE account_id=? "
                               "ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
            if old:
                previous[aid] = (old[0], old[1])
        label = _label(row)
        if label != previous.get(aid):
            pending.append((aid, ts, row[2], *label))
    if pending:
        conn.executemany("INSERT INTO insight_staff_history(account_id,at_ts,employee_id,department,person) "
                         "VALUES(?,?,?,?,?)", pending)


class Directory:
    """До первой записи доступна лишь оценка по наиболее раннему известному назначению."""

    def __init__(self, db):
        self.estimated = False
        self.history: dict[int, list[tuple[int, tuple[str, str]]]] = defaultdict(list)
        for r in db.query("SELECT account_id,at_ts,department,person FROM insight_staff_history "
                          "ORDER BY account_id,at_ts,id"):
            self.history[r[0]].append((r[1], (r[2], r[3])))
        for r in db.query(_CURRENT):
            if r[0] not in self.history:
                self.history[r[0]].append((int(time.time()), _label(r)))

    def at(self, aid, ts):
        entries = self.history.get(aid)
        if not entries or ts is None:
            return None
        pos = bisect_right(entries, ts, key=lambda item: item[0])
        if not pos:
            self.estimated = True
        return entries[max(0, pos - 1)][1]

    def predates_history(self, aid, ts):
        entries = self.history.get(aid)
        return not entries or entries[0][0] > ts
