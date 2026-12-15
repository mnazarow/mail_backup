"""Повторные миграции, позднее поступление писем и перенос истории обращений."""
import json

import pytest

from mailarchiver import insights
from mailarchiver.errors import ValidationError
from mailarchiver.models import JobStatus
from test_insights import D, H, T, _accounts, add, sync
from test_quarantine import _acc


def test_deferred_migration_keeps_removed_login(services):
    db = services.db
    eid = db.create_employee(full_name="Employee", email="employee@example.test")
    aid = _acc(services, name="Main", username="employee@example.test")
    alias = _acc(services, name="Alias", username="alias@example.test")
    db.link_employee_account(eid, aid)
    db.link_employee_account(eid, alias)
    db.unlink_employee_account(alias)

    def known():
        return set(
            json.loads(
                db.scalar("SELECT known_logins FROM employees WHERE id=?", (eid,))
            )
        )

    before = known()
    assert "alias@example.test" in before
    db.delete_meta("employee_accounts_v1")
    db.init_schema()
    assert before <= known()


def test_server_change_does_not_revive_previous_backup_date(services):
    db = services.db
    aid = _acc(services)
    db.execute(
        "INSERT INTO runs(account_id,type,status,finished_at) VALUES(?,'backup','success',?)",
        (aid, "2025-03-02T10:00:00+00:00"),
    )
    account = db.get_account(aid)
    db.note_backup_result(aid, JobStatus.SUCCESS, source_account=account, complete=True)
    account.host = "changed.example.test"
    db.update_account(account)
    assert not db.get_account(aid).last_backup_at
    _acc(services, name="NeverBackedUp")
    db.init_schema()
    assert not db.get_account(aid).last_backup_at
    # Первый запуск версии с маркером миграции на уже изменённом источнике.
    db.delete_meta("backup_dates_v1")
    db.init_schema()
    assert not db.get_account(aid).last_backup_at


def test_dates_restored_only_for_legacy_accounts_and_only_once(services):
    db = services.db
    aid = _acc(services)
    before = "2025-03-02T10:00:00+00:00"
    after = "2025-03-02T11:00:00+00:00"
    add(services, aid, "legacy")
    db.execute("UPDATE messages SET backed_up_at=? WHERE account_id=?", (before, aid))
    db.execute("INSERT INTO runs(account_id,type,status,finished_at) VALUES(?,'backup','partial',?)", (aid, after))
    db.execute("UPDATE accounts SET first_backup_at=NULL,last_backup_at=NULL WHERE id=?", (aid,))
    db.delete_meta("backup_dates_v1")
    db.delete_meta(f"imap_source:{aid}")
    db.init_schema()
    account = db.get_account(aid)
    assert (account.first_backup_at, account.last_backup_at) == (before, after)
    db.execute("UPDATE accounts SET first_backup_at=NULL,last_backup_at=NULL WHERE id=?", (aid,))
    db.delete_meta(f"imap_source:{aid}")
    db.init_schema()
    account = db.get_account(aid)
    assert not account.first_backup_at and not account.last_backup_at


def pair(svc):
    a, b = _accounts(svc)
    for name, aid in (("Support", a), ("Sales", b)):
        eid = svc.db.create_employee(full_name=name + " employee", department=name)
        svc.db.link_employee_account(eid, aid)
    return a, b


def cards(svc):
    return insights.board(svc, now=T + 3 * H)["items"]


def resolve(svc, mid):
    rev = svc.db.scalar("SELECT revision FROM insight_cards WHERE id=?", (mid,))
    insights.edit(
        svc,
        mid,
        "admin",
        {"state": "resolved", "owner": "Petya"},
        revision=rev,
        now=T + H,
    )


def test_earlier_message_corrects_department(services):
    svc = services
    a, b = pair(svc)
    child = add(svc, b, "child", parent="parent", minutes=10, subject="Detail")
    sync(svc, T + H)
    resolve(svc, child)
    parent = add(svc, a, "parent", minutes=0, subject="Initial request")
    sync(svc, T + 2 * H)
    (row,) = cards(svc)
    assert (row["account_id"], row["department"], row["subject"]) == (
        a,
        "Support",
        "Initial request",
    )
    assert (row["id"], row["opened"], row["state"], row["owner"]) == (parent, T, "resolved", "Petya")
    report = insights.report(svc, since=T - 1, until=T + D, group_by="department", now=T + 2 * H)
    assert [(r["group"], r["total"]) for r in report["rows"]] == [("Support", 1)]
    with pytest.raises(ValidationError):
        insights.edit(svc, child, "admin", {"owner": "Stale"}, revision=2, now=T + 2 * H)


def test_decision_survives_losing_one_copy(services):
    svc = services
    a, b = pair(svc)
    first = add(svc, a, "copy")
    second = add(svc, b, "copy")
    sync(svc)
    resolve(svc, first)
    with pytest.raises(RuntimeError):
        with svc.db.transaction() as conn:
            conn.execute("DELETE FROM messages WHERE id=?", (first,))
            raise RuntimeError("abort")
    assert cards(svc)[0]["id"] == first
    svc.db.execute("DELETE FROM messages WHERE id=?", (first,))
    sync(svc, T + 2 * H)
    (row,) = cards(svc)
    assert (row["state"], row["owner"]) == ("resolved", "Petya")
    assert (row["id"], row["department"], row["incoming"]) == (second, "Sales", 1)
    svc.db.execute("DELETE FROM messages WHERE id=?", (second,))
    assert not svc.db.scalar("SELECT COUNT(*) FROM insight_events")
    assert not svc.db.scalar("SELECT COUNT(*) FROM insight_cards")


def test_different_client_does_not_inherit_decision(services):
    svc = services
    a, b = pair(svc)
    first = add(svc, a, "same")
    second = add(svc, b, "same")
    sync(svc)
    resolve(svc, first)
    svc.db.execute("UPDATE reply_msgs SET peer='other@example.org' WHERE id=?", (second,))
    svc.db.execute("DELETE FROM messages WHERE id=?", (first,))
    sync(svc, T + 2 * H)
    (row,) = cards(svc)
    assert row["id"] == second and row["state"] == "new" and not row["owner"]


def test_late_bridge_does_not_hide_assignment(services):
    svc = services
    a, b = pair(svc)
    first = add(svc, a, "p1", subject="q1")
    second = add(svc, b, "p2", subject="q2", minutes=10)
    sync(svc)
    for i, cid in enumerate((first, second)):
        owner = "Petya" if i else "Olga"
        insights.edit(svc, cid, "admin", {"state": "forwarded", "owner": owner}, revision=1, now=T + 1800 + i)
    resolve(svc, second)
    add(svc, b, "bridge", subject="merge", parent="p2", refs=("p1", "p2"), minutes=20)
    sync(svc, T + 2 * H)
    (row,) = cards(svc)
    assert (row["id"], row["owner"], row["state"], row["transfers"]) == (first, "Petya", "resolved", 2)
    assert svc.db.scalar("SELECT COUNT(*) FROM insight_events WHERE card_id=? AND action='edited'", (first,)) == 3
    add(svc, b, "reopen", parent="p2", minutes=130)
    sync(svc, T + 3 * H)
    (row,) = cards(svc)
    assert (row["owner"], row["state"], row["reopens"], row["transfers"]) == ("Petya", "reopened", 1, 2)
    report = insights.report(svc, since=T - 1, until=T + 2 * H, state="resolved", now=T + 3 * H, as_of=T + 2 * H)
    assert report["summary"]["total"] == 1


def test_old_index_seeded_in_resumable_batches(services, monkeypatch):
    svc, db = services, services.db
    a, _ = pair(svc)
    for i in range(3):
        add(svc, a, f"old{i}")
    sync(svc)
    db.execute("DELETE FROM insight_cards")
    db.delete_meta("insights_seeded_v2")
    monkeypatch.setattr(insights, "_SEED_SIZE", 1)
    db.init_schema()
    # До запуска планировщика не копируем всю таблицу в очередь.
    assert db.scalar("SELECT COUNT(*) FROM insight_pending") == 1
    assert not insights.board(svc, now=T + H)["complete"]
    assert insights.refresh(svc, now=T + H, max_seconds=0)["pending"]
    after = db.get_meta(insights._SEED)
    assert after and int(after) > 0
    db.init_schema()
    assert db.get_meta(insights._SEED) == after
    assert not insights.refresh(svc, now=T + H)["pending"]
    assert db.get_meta(insights._SEED) is None
    assert insights.board(svc, now=T + H)["complete"] and len(cards(svc)) == 3


def test_newer_assignment_reopens_resolved_branch(services):
    svc = services
    a, b = pair(svc)
    first = add(svc, a, "left")
    second = add(svc, b, "right", minutes=10)
    sync(svc)
    resolve(svc, first)
    insights.edit(svc, second, "admin", {"owner": "Olga", "state": "working"}, revision=1, now=T + 2 * H)
    add(svc, b, "join", parent="right", refs=("left", "right"), minutes=20)
    sync(svc, T + 3 * H)
    (row,) = cards(svc)
    assert (row["state"], row["owner"], row["reopens"]) == ("working", "Olga", 1)
    assert row["closed_at"] is None and row["age_s"] == H and row["cycle_s"] == 3 * H


def test_delayed_incoming_and_manual_reopen_count_once(services):
    svc = services
    a, b = pair(svc)
    first = add(svc, a, "question")
    sync(svc)
    resolve(svc, first)
    insights.edit(svc, first, "admin", {"state": "working"}, revision=2, now=T + 2 * H)
    add(svc, b, "later", parent="question", minutes=90)
    sync(svc, T + 3 * H)
    (row,) = cards(svc)
    assert row["reopens"] == 1 and row["age_s"] == 90 * 60


def test_bulk_delete_rekeys_once_per_surviving_copy(services):
    svc = services
    a, b = pair(svc)
    first = add(svc, a, "q")
    add(svc, a, "q")
    survivor = add(svc, b, "q")
    sync(svc)
    resolve(svc, first)
    svc.db.execute("DELETE FROM messages WHERE account_id=?", (a,))
    sync(svc, T + 2 * H)
    (row,) = cards(svc)
    assert (row["id"], row["owner"], row["state"]) == (survivor, "Petya", "resolved")
