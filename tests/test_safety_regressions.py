"""Регрессии очистки и сверки на временном архиве и имитаторе IMAP."""
# ruff: noqa: F811
import io
from pathlib import Path

import pytest
from imapclient.exceptions import IMAPClientError

from mailarchiver import assurance, cases, recovery, search
from mailarchiver.errors import ValidationError
from mailarchiver.imap.backup import BackupEngine, BackupResult
from mailarchiver.models import JobStatus, JobType
from mailarchiver.queue.jobs import HANDLERS, JobContext, _backup_account
from test_backup_source_race import _job
from test_cases import Box, world, _raw as case_message  # noqa: F401
from test_native_reconcile import live  # noqa: F401
from test_quarantine import _raw, _put


def test_failed_deep_comparison_cannot_clear_requirement(live):
    svc, aid, fake, data = live
    original = data[1]
    data[1] = _raw("changed")
    assert assurance.run(svc, aid, strong=True)["totals"]["different"] == 1
    fake.select_errors = {"INBOX": [IMAPClientError("folder unavailable")]}
    assert not assurance.run(svc, aid, strong=True)["complete"]
    assert assurance.run(svc, aid)["blocked"]
    check = assurance.history(svc, aid)["items"][0]
    assert check["needs_strong"] and not check["can_release"]
    with pytest.raises(ValidationError):
        assurance.release(svc, aid, check["id"], {"username": "admin"})
    data[1] = original
    assert assurance.run(svc, aid, strong=True)["complete"]
    check = assurance.history(svc, aid)["items"][0]
    assurance.release(svc, aid, check["id"], {"username": "admin"})
    assert recovery.health(svc)["accounts"][0]["integrity_ok"]


def test_loss_over_many_runs_and_new_messages(live):
    svc, aid, fake, data = live
    for n in range(6, 21):
        data[n] = _raw(str(n))
        _put(svc, aid, "INBOX", n, data[n])
    assert not assurance.run(svc, aid)["blocked"]
    for n in range(1, 3):
        data.pop(n)
        data[n+20] = _raw("replacement")
        _put(svc, aid, "INBOX", n+20, data[n+20])
        result = assurance.run(svc, aid)
        assert result["blocked"] == (n == 2)
    assert result["cumulative"]["removed"] == 2 and result["cumulative"]["before"] == 20
    check = assurance.history(svc, aid)["items"][0]
    assurance.release(svc, aid, check["id"], {"username": "admin"})
    assert not assurance.run(svc, aid)["blocked"]


@pytest.mark.parametrize("seconds,hours", [
    (86400, 24), (86401, 168), (7 * 86400, 168), (7 * 86400 + 1, None)])
def test_accumulated_losses_across_calendar_boundaries(live, monkeypatch, seconds, hours):
    from datetime import datetime, timedelta, timezone
    from mailarchiver.native import reconcile

    svc, aid, _, data = live
    for uid in range(6, 21):
        data[uid] = _raw(str(uid))
        _put(svc, aid, "INBOX", uid, data[uid])

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    instant = datetime(2024, 2, 28, 23, 59, 59, tzinfo=timezone.utc)
    monkeypatch.setattr(reconcile, "datetime", Clock)
    assert not assurance.run(svc, aid)["blocked"]
    instant += timedelta(seconds=1)
    data.pop(1)
    assert not assurance.run(svc, aid)["blocked"]
    instant += timedelta(seconds=seconds - 1)
    data.pop(2)
    current = assurance.run(svc, aid)
    assert current["blocked"] == (hours is not None)
    if hours is None:
        assert not current["cumulative"]
        assert svc.db.scalar("SELECT COUNT(*) FROM assurance_windows WHERE account_id=?", (aid,)) == 2
    else:
        assert current["cumulative"]["hours"] == hours
        assert current["cumulative"]["removed"] == 2


def test_invalid_history_never_allows_automatic_release(live):
    svc, aid, _, _ = live
    assert not assurance.run(svc, aid)["blocked"]
    svc.db.execute("UPDATE assurance_windows SET payload=? WHERE account_id=?", (svc.db.secret.encrypt("{}"), aid))
    report = assurance.run(svc, aid, strong=True)
    assert report["blocked"] and not report["complete"]
    last = assurance.history(svc, aid)["items"][0]
    assert last["error"] == "InvalidInventory" and not last["can_release"]
    with pytest.raises(ValidationError):
        assurance.release(svc, aid, last["id"], {"username": "admin"})
    assert assurance.blocked(svc, aid)


@pytest.mark.parametrize("first,second,expected", [
    ("", "", 0), ("1:4294967295", "4:10", 7), ("1,3:10,20:21", "1:3,5,8:20", 7),
    ("1:10", "11", 0), ("42", "42", 1)])
def test_intersection_without_expanding_uids(first, second, expected):
    a = {"uidvalidity": 1, "uids": first}
    b = {"uidvalidity": 1, "uids": second}
    assert assurance._overlap(a, b) == expected == assurance._overlap(b, a)
    assert not assurance._overlap(a, dict(b, uidvalidity=2))


def test_corruption_does_not_advance_rpo(live, monkeypatch):
    svc, aid, fake, data = live
    svc.cfg.data["history"]["assurance_after"] = True
    acc = svc.db.get_account(aid)
    path = svc.db.scalar("SELECT stored_path FROM messages WHERE account_id=? AND uid=3", (aid,))
    Path(svc.store.message_path(aid, path)).unlink()
    monkeypatch.setattr(BackupEngine, "run", lambda *a, **kw: BackupResult(folders_read=1, folders_total=1))
    result = _backup_account(_job(svc, acc), acc)
    assert result["final_status"] == JobStatus.PARTIAL and not result["complete"]
    assert svc.db.get_account(aid).last_backup_status == JobStatus.PARTIAL
    assert not svc.db.complete_backup_at(aid)
    svc.db.note_complete_backup(aid)
    state = recovery.health(svc)
    item = state["accounts"][0]
    assert not state["in_time"] and not state["checked"]
    assert item["fresh_copy"] and item["cleanup_blocked"] and not item["in_time"]


def test_case_retention_keeps_cut_missing_and_matching_bodies(world):
    svc, aid, _, _ = world
    box = Box(svc)
    bodies = ["a needle", "abc " * 5000 + " needle", "quote\r\n> needle", "ordinary", "old"]
    mids = [box.add(aid, case_message(str(i), body), ts=1600000000) for i, body in enumerate(bodies)]
    search.index_pending(svc)
    svc.db.execute("UPDATE search_state SET incomplete=15 WHERE message_id=?", (mids[4],))
    svc.db.execute("UPDATE accounts SET retention_days=1 WHERE id=?", (aid,))
    cases.create_case(svc, "admin", name="Test", query="текст:needle", account_ids=[aid], hold_scope="matching")
    assert search.incomplete_ids(svc, mids, "текст:needle") == {mids[1], mids[2], mids[4]}
    assert not search.incomplete_ids(svc, mids[:4], "тема:needle")
    job = svc.db.enqueue_job(JobType.RETENTION, aid, {}, 4, 1, "admin")
    HANDLERS[JobType.RETENTION](JobContext(svc, job, JobType.RETENTION, aid, {}))
    left = {r[0] for r in svc.db.query("SELECT id FROM messages WHERE account_id=?", (aid,))}
    assert left.intersection(mids) == set(mids) - {mids[3]}


@pytest.mark.parametrize("payload", [b"x"*2048, b"", b"z"*100])
def test_partial_attachment_is_never_negative_evidence(services, payload):
    from email.message import EmailMessage
    services.set_rt("search", "attachment_max_kb", 1)
    message = EmailMessage()
    message.set_content("body")
    message.add_attachment(payload, maintype="application", subtype="octet-stream", filename="x.unknown")
    skipped = []
    assert not search.attachments_text(services, lambda: io.BytesIO(message.as_bytes()), 16,
                                       incomplete=lambda: skipped.append(True))
    assert skipped


def test_refresh_keeps_searchable_messages_and_resumes(world, monkeypatch):
    svc, aid, _, ids = world
    monkeypatch.setattr(search, "BATCH", 1)
    def visible():
        assert search.search(svc, "договор")["results"]
    visible()
    search.refresh_index(svc.db)
    assert search.refreshing(svc.db)
    visible()
    result = search.index_pending(svc, cancelled=lambda: int(svc.db.get_meta(search._REFRESH)) > 0)
    assert result["refreshing"] and result["indexed"] == 1
    visible()
    assert not search.index_pending(svc)["refreshing"]
    visible()
    search.refresh_index(svc.db)
    svc.set_rt("search", "index_bodies", False)
    search.apply_policy(svc)
    assert not search.refreshing(svc.db)
    assert not search.search(svc, "контракта")["results"]


def test_refresh_preserves_votes_only_for_unchanged_content(world):
    svc, _, _, ids = world
    for mid in [ids["a1"], ids["b1"]]:
        svc.db.execute("INSERT INTO semantic_vectors(message_id,model,payload) VALUES(?,?,?)", (mid, "m", "v"))
        svc.db.execute("INSERT INTO semantic_feedback(message_id,question,actor,useful) VALUES(?,?,?,?)",
                       (mid, "question", "operator", 1))
    svc.db.execute(f"UPDATE {search.FTS_TABLE} SET subject=? WHERE rowid=?", ("outdated", ids["b1"]))
    search.refresh_index(svc.db)
    assert not search.index_pending(svc)["refreshing"]
    for table in ("semantic_vectors", "semantic_feedback"):
        assert [r[0] for r in svc.db.query(f"SELECT message_id FROM {table}")] == [ids["a1"]]


def test_multipart_and_pre_normalization_cut(services):
    from email.message import EmailMessage

    mail = EmailMessage()
    mail.set_content("Hello")
    mail.add_alternative("<p>Hello needle</p>", subtype="html")
    fields = search.extract(lambda: io.BytesIO(mail.as_bytes()), with_body=True, body_cap_chars=16384)
    assert int(fields["_incomplete"]) & search._CUT_BODY
    mail.add_attachment(b"Hello" + b" " * 300_000 + b"needle", maintype="text", subtype="plain", filename="x.txt")
    skipped = []
    assert search.attachments_text(services, lambda: io.BytesIO(mail.as_bytes()), 65536,
                                   incomplete=lambda: skipped.append(True)) == "Hello"
    assert skipped


def test_cumulative_after_growth_in_same_hour(live):
    svc, aid, _, data = live
    assert not assurance.run(svc, aid)["blocked"]
    for uid in range(6, 21):
        data[uid] = _raw(str(uid))
        _put(svc, aid, "INBOX", uid, data[uid])
    assert not assurance.run(svc, aid)["blocked"]
    data.pop(20)
    assert not assurance.run(svc, aid)["blocked"]
    data.pop(19)
    result = assurance.run(svc, aid)
    assert result["blocked"] and result["cumulative"]["before"] == 20


def test_repeated_failed_trial_withdraws_current_receipt(services, tmp_path, monkeypatch):
    from mailarchiver.errors import StorageError
    from test_recovery_center import job, sample
    svc = services
    roots, aid, key, _ = sample(svc, tmp_path)
    point = recovery.run_job(job(svc, aid, "capture", stores=[key]))["points"][0]["point"]
    recovery.run_job(job(svc, aid, "trial", point=point, store=key))
    assert recovery.health(svc)["trial_passed"] == 1
    with monkeypatch.context() as m:
        m.setattr(recovery, "_available", lambda *args: False)
        assert recovery.health(svc)["trial_passed"] == 0
    def fail(*args):
        raise StorageError("damaged")
    monkeypatch.setattr(recovery, "_trial", fail)
    with pytest.raises(StorageError):
        recovery.run_job(job(svc, aid, "trial", point=point, store=key))
    assert recovery.health(svc)["trial_passed"] == 0
    assert assurance.history(svc, aid)["items"][0]["kind"] == "trial"
