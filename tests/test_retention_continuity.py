# ruff: noqa: F401, F811
"""Удержание при неполном индексе, возобновление IMAP и квитанции тренировок."""

import pytest
from test_cases import Box, world
from test_ingest_integrity import mailbox
from test_recovery_center import job, sample
from test_relink_retention import _raw, _run

from mailarchiver import cases, recovery, search
from mailarchiver.imap.backup import BackupEngine
from mailarchiver.imap.restore import RestoreEngine
from mailarchiver.models import JobType
from mailarchiver.queue.jobs import HANDLERS, JobContext


def exercise_case(world, raw, query):
    svc, aid, _, _ = world
    box = Box(svc)
    subj, _frm, att = BackupEngine._extract_meta(raw)
    key = box.add(aid, raw, ts=1600000000, subject=subj[:500])
    svc.db.execute("UPDATE messages SET has_attach=? WHERE id=?", (att, key))
    search.index_pending(svc)
    svc.db.execute("UPDATE accounts SET retention_days=1 WHERE id=?", (aid,))
    cases.create_case(svc, "admin", name="Test", query=query, account_ids=[aid], hold_scope="matching")
    found = search.match_ids(svc.db, query)
    unknown = search.incomplete_ids(svc, [key], query)
    assert key in found or key in unknown
    job = svc.db.enqueue_job(JobType.RETENTION, aid, {}, 4, 1, "admin")
    HANDLERS[JobType.RETENTION](JobContext(svc, job, JobType.RETENTION, aid, {}))
    left = svc.db.get_message(key) is not None
    assert left


def test_long_header(world):
    raw = (
        b"From: x@example.com\r\n"
        + (b"X-Info: " + b"x" * 950 + b"\r\n") * 275
        + b"Subject: needle\r\nContent-Type: text/plain\r\n\r\nordinary\r\n"
    )
    exercise_case(world, raw, "subject:needle")


def test_ignored_body(world):
    raw = b"From: x@example.com\r\nSubject: ordinary\r\nMIME-Version: 1.0\r\nContent-Type: text/calendar; charset=UTF-8\r\n\r\nBEGIN:VCALENDAR\r\nSUMMARY:needle\r\nEND:VCALENDAR\r\n"
    exercise_case(world, raw, "needle")


def test_repeated_pg(world):
    raw = (
        b"From: x@example.com\r\nSubject: needle\r\nContent-Type: text/plain\r\n\r\n" + (b"needle " * 64 + b"\r\n") * 4
    )
    exercise_case(world, raw, "subject:needle")


@pytest.mark.parametrize("count", [3, 4])
def test_restore_missed(mailbox, count):
    svc, acc, w = mailbox
    for i in range(1, count + 1):
        w.add(acc.username, "INBOX", _raw(i, mid=False))
    assert _run(svc, acc)[0].complete
    ids = [x[0] for x in svc.db.query("SELECT id FROM messages WHERE account_id=? ORDER BY id", (acc.id,))]
    engine = RestoreEngine(svc.db, svc.store, svc.connect_options())
    state = {}

    def checkpoint(c):
        state.clear()
        state.update(c)
        if c["done"] == 1:
            raise SystemExit()

    kw = {
        "message_ids": ids,
        "check_duplicates": False,
        "target_mode": "single",
        "target_folder": "Copy",
    }
    with pytest.raises(SystemExit):
        engine.run(acc, checkpoint_cb=checkpoint, **kw)
    assert svc.db.retire_message_indexes(ids[1:3]) == 2
    if count == 4:
        # Ещё одна остановка после пропуска. Счётчики должны сохраниться.
        def interrupt(c):
            state.clear()
            state.update(c)
            if c["done"] == count:
                raise SystemExit()

        with pytest.raises(SystemExit):
            engine.run(acc, resume=dict(state), checkpoint_cb=interrupt, **kw)
    out = engine.run(acc, resume=state, **kw)
    assert out.errors == 2 and out.total == count
    assert out.status_label == "partial"
    assert out.restored == len(w.uids(acc.username, "Copy")) == count - 2


def test_trial_of_old_point_retains_latest_receipt(services, tmp_path):
    svc = services
    roots, aid, store, _ = sample(svc, tmp_path)

    def capture():
        return recovery.run_job(job(svc, aid, "capture", stores=[store]))["points"][0]["point"]

    first = capture()
    last = capture()
    assert first != last
    for point in (last, first):
        recovery.run_job(job(svc, aid, "trial", point=point, store=store))
        current = recovery.health(svc)["accounts"][0]["versions"][store]
        assert current["point"] == last
        row = next(x for x in recovery.catalog(svc, roots[0], aid, store)["items"] if x["point"] == last)
        assert row["trial"]
        assert current["trial"] == row["trial"]


def test_old_index_is_held_until_reread(world):
    svc, aid, _, _ = world
    mid = Box(svc).add(aid, b"Subject: hello\r\n\r\nhello", ts=1600000000, subject="hello")
    search.index_pending(svc)
    assert not search.incomplete_ids(svc, [mid], "subject:other")
    for prior in (0, search._CHECKED_SQLITE if svc.db.is_pg else search._CHECKED_PG):
        with svc.db.transaction() as conn:
            conn.execute("UPDATE search_state SET incomplete=?", (prior,))
            conn.execute("UPDATE meta SET value=? WHERE key=?", (str(prior), search._COVERAGE_VERSION))
            search.ensure_schema(conn)
        assert search.refreshing(svc.db)
        assert search.match_ids(svc.db, "subject:hello") == {mid}
        assert search.incomplete_ids(svc, [mid], "subject:other") == {mid}
        search.index_pending(svc)
        assert not search.refreshing(svc.db)
        assert not search.incomplete_ids(svc, [mid], "subject:other")
        with svc.db.transaction() as conn:
            search.ensure_schema(conn)
        assert not search.refreshing(svc.db)


def test_pg_vector_keeps_multiple_weights_and_marks_truncated_fields():
    vector, cut = search._vector({"subject": "word", "addrs": "word", "attach": "word", "body": "word " * 300})
    assert all(weight in vector for weight in search._WEIGHTS.values())
    assert cut == search._CUT_BODY
    _, cut = search._vector({"subject": "word", "body": "text " * 17000 + "term"})
    assert cut == search._CUT_BODY
