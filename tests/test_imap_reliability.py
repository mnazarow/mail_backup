"""Синтетические IMAP, SQLite/PostgreSQL и Maildir. Никаких сетевых подключений."""
import json
from contextlib import contextmanager

import pytest
from test_imap_resync import SyncIMAP
from test_ingest_integrity import mailbox  # noqa: F401
from test_relink_retention import _account, _patch_connection, _raw, _run

from mailarchiver import webmail
from mailarchiver.errors import ImapProtocolError, ImapTimeoutError, ValidationError
from mailarchiver.imap import client, resync
from mailarchiver.imap.restore import RestoreEngine
from mailarchiver.models import JobStatus, JobType
from mailarchiver.queue.jobs import JobContext, handle_backup, handle_restore


def job(svc, acc, kind, params=None):
    options = params or {}
    jid = svc.db.enqueue_job(kind, acc.id, options, 5, 1, "test")
    return JobContext(svc, jid, kind, acc.id, options)


@pytest.mark.parametrize("mode", ["QRESYNC", "CONDSTORE", "PLAIN"])
@pytest.mark.parametrize("broken", [[1], [1, 1, 3], [1, 2, 4], [1, 0, 3], []])
def test_incomplete_inventory_preserves_state(services, monkeypatch, mode, broken):
    svc, server = services, SyncIMAP(mode)
    acc = _account(svc)
    _patch_connection(monkeypatch, server)
    assert _run(svc, acc)[0].complete
    state = dict(svc.db.get_folder_state(acc.id, "INBOX"))
    cache = svc.db.scalar("SELECT value FROM meta WHERE key LIKE 'resync1:%'")
    server.messages["INBOX"][3] = _raw(3)
    server.uidnext = 4
    server.mod = 4
    monkeypatch.setattr(server, "search", lambda *_: broken)
    out = handle_backup(job(svc, acc, JobType.BACKUP))
    assert not out["complete"] and out["final_status"] != "success"
    assert not svc.db.complete_backup_at(acc.id)
    assert not svc.db.scalar("SELECT SUM(gone) FROM messages")
    assert dict(svc.db.get_folder_state(acc.id, "INBOX")) == state
    assert svc.db.scalar("SELECT value FROM meta WHERE key LIKE 'resync1:%'") == cache


@pytest.mark.parametrize("reset", [False, True])
def test_search_retries_with_fresh_counts(services, monkeypatch, reset):
    svc, server = services, SyncIMAP("QRESYNC")
    acc = _account(svc)
    _patch_connection(monkeypatch, server)
    search = server.search

    def arrived(criteria):
        if not server.searches:
            server.messages["INBOX"][3] = _raw(3)
            server.mod = server.uidnext = 4
            if reset:
                server.uidvalidity += 1
        return search(criteria)

    monkeypatch.setattr(server, "search", arrived)
    result, _ = _run(svc, acc)
    if reset:
        assert not result.complete and not svc.db.get_folder_state(acc.id, "INBOX")
    else:
        assert result.complete and result.messages_new == 3
        assert server.searches == [["ALL"], ["ALL"]]
        assert svc.db.get_folder_state(acc.id, "INBOX")["msg_count"] == 3
        assert json.loads(svc.db.scalar("SELECT value FROM meta WHERE key LIKE 'resync1:%'"))["mod"] == 4


def test_webmail_incomplete_search_keeps_visible(mailbox, monkeypatch):  # noqa: F811
    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1))
    assert webmail.sync_folder(svc, acc, "INBOX")["new"] == 1
    monkeypatch.setattr(client.ImapConnection, "search_uids", lambda *_: [])
    with pytest.raises(ImapProtocolError):
        webmail.sync_folder(svc, acc, "INBOX")
    assert svc.db.scalar("SELECT gone FROM messages") == 0


@pytest.mark.parametrize("switch", [False, True])
def test_webmail_empty_folder_counters_follow_source(mailbox, monkeypatch, switch):  # noqa: F811
    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1))
    assert webmail.sync_folder(svc, acc, "INBOX")["new"] == 1
    world.boxes[acc.username]["INBOX"].messages.clear()
    svc.db.execute("INSERT INTO webmail_folders(account_id,name,total) VALUES(?,'INBOX',1)", (acc.id,))
    if switch:
        original = svc.db.upsert_folder_state

        def changed(*args, **kwargs):
            original(*args, **kwargs)
            svc.db.execute("UPDATE accounts SET host='another.example.invalid' WHERE id=?", (acc.id,))
            svc.db.sync_imap_source(svc.db.get_account(acc.id))
            svc.db.execute("INSERT INTO webmail_folders(account_id,name,total) VALUES(?,'INBOX',5)", (acc.id,))

        monkeypatch.setattr(svc.db, "upsert_folder_state", changed)
        with pytest.raises(ValidationError):
            webmail.sync_folder(svc, acc, "INBOX")
        assert svc.db.scalar("SELECT total FROM webmail_folders") == 5
    else:
        assert webmail.sync_folder(svc, acc, "INBOX")["gone"] == 1
        assert svc.db.scalar("SELECT total FROM webmail_folders") == 0
        assert svc.db.get_folder_state(acc.id, "INBOX")["msg_count"] == 0


@pytest.mark.parametrize("first", ["webmail", "backup"])
@pytest.mark.parametrize("scope", ["account", "default", "hold"])
def test_first_download_honors_retention(mailbox, first, scope):  # noqa: F811
    svc, acc, world = mailbox
    if scope == "default":
        svc.set_rt("retention", "enabled", True)
        svc.set_rt("retention", "keep_days", 3)
    else:
        svc.db.execute("UPDATE accounts SET retention_days=3 WHERE id=?", (acc.id,))
    if scope == "hold":
        svc.db.set_account_hold(acc.id, "2099-01-01", "manual")
    acc = svc.db.get_account(acc.id)
    world.add(acc.username, "INBOX", _raw(1), days_ago=30)
    world.add(acc.username, "INBOX", _raw(2), days_ago=1)
    expected = 2 if scope == "hold" else 1
    if first == "backup":
        assert handle_backup(job(svc, acc, JobType.BACKUP))["complete"]
    result = webmail.sync_folder(svc, acc, "INBOX")
    assert result["pending"] == 0 and result["new"] == (0 if first == "backup" else expected)
    assert svc.db.count_messages(acc.id) == expected
    assert svc.db.count_retired(acc.id) == 2 - expected
    assert handle_backup(job(svc, acc, JobType.BACKUP))["messages_new"] == 0


@pytest.mark.parametrize("mode", ["QRESYNC", "CONDSTORE", "PLAIN"])
def test_flags_synced_for_old_uid(services, monkeypatch, mode):
    svc, server = services, SyncIMAP(mode)
    acc = _account(svc)
    _patch_connection(monkeypatch, server)
    assert _run(svc, acc)[0].complete
    fetches = []

    def flags(uids, fields):
        assert fields == [b"FLAGS"]
        fetches.append(list(uids))
        return {u: {b"FLAGS": (b"\\Flagged", b"$tag", b"\\Recent")} for u in uids}

    monkeypatch.setattr(server, "fetch", flags)
    server.changes = [b"1 (UID 1 MODSEQ (4))"]
    server.mod = 4
    assert _run(svc, acc)[0].complete
    assert fetches == ([[1, 2]] if mode == "PLAIN" else [[1]])
    assert set(svc.db.scalar("SELECT flags FROM messages WHERE uid=1").split(",")) == {"\\Flagged", "$tag"}
    if mode != "PLAIN":
        assert _run(svc, acc)[0].complete and fetches == [[1]]
        monkeypatch.setattr(resync, "FULL_AFTER", 0)
        assert _run(svc, acc)[0].complete and fetches[-1] == [1, 2]


def test_flags_disabled_and_reenabled(mailbox):  # noqa: F811
    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1))
    assert _run(svc, acc)[0].complete
    world.boxes[acc.username]["INBOX"].messages[1].flags.add(b"\\Seen")
    svc.db.execute("UPDATE messages SET gone=1")
    assert _run(svc, acc, download_flags=False)[0].complete
    assert not svc.db.scalar("SELECT flags FROM messages")
    assert not svc.db.scalar("SELECT gone FROM messages")
    assert _run(svc, acc)[0].complete
    assert svc.db.scalar("SELECT flags FROM messages") == "\\Seen"


@pytest.mark.parametrize("duplicates", [False, True])
@pytest.mark.parametrize("mid", [False, True])
@pytest.mark.parametrize("failure", ["before", "after", "restart"])
def test_append_outcome_is_reconciled(mailbox, monkeypatch, duplicates, mid, failure):  # noqa: F811
    svc, acc, world = mailbox
    raw = _raw(1, mid=mid)
    world.add(acc.username, "INBOX", raw)
    assert _run(svc, acc)[0].complete
    orig = client.ImapConnection.append
    monkeypatch.setattr(client, "RECONNECT_DELAY_S", 0)
    calls = []

    def unreliable(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1 and failure == "before":
            raise ImapTimeoutError("write")
        orig(*args, **kwargs)
        if len(calls) == 1:
            if failure == "restart":
                raise SystemExit()
            raise ImapTimeoutError("ack")

    monkeypatch.setattr(client.ImapConnection, "append", unreliable)
    ctx = job(svc, acc, JobType.RESTORE, {"target_mode": "single", "target_folder": "Copy",
                                          "check_duplicates": duplicates})
    if failure == "restart":
        with pytest.raises(SystemExit):
            handle_restore(ctx)
    out = handle_restore(ctx)
    assert world.uids(acc.username, "Copy") == [1]
    assert out["restored"] == 1 and not out["errors"] and out["final_status"] == "success"
    assert len(calls) == (2 if failure == "before" else 1)


@pytest.mark.parametrize("failure", ["unrelated", "reset", "no-status", "invalid-body"])
def test_ambiguous_append_stops(mailbox, monkeypatch, failure):  # noqa: F811
    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1, mid=False))
    assert _run(svc, acc)[0].complete
    monkeypatch.setattr(client, "RECONNECT_DELAY_S", 0)
    if failure == "no-status":
        monkeypatch.setattr(client.ImapConnection, "folder_status", lambda *_: None)
    calls = []

    def lost(*args, **kw):
        calls.append(1)
        if failure == "reset":
            world.boxes[acc.username]["INBOX"].uidvalidity += 1
        if failure == "unrelated":
            world.add(acc.username, "INBOX", _raw(3))
        if failure == "invalid-body":
            world.add(acc.username, "INBOX", _raw(1, mid=False))
            monkeypatch.setattr(client.ImapConnection, "fetch_messages", lambda *_: iter([{"uid": 2}]))
        raise ImapTimeoutError("ack")

    monkeypatch.setattr(client.ImapConnection, "append", lost)
    result = RestoreEngine(svc.db, svc.store, svc.connect_options()).run(acc)
    assert len(calls) == 1 and result.errors and result.stopped and result.status_label == "failed"


def test_checkpoint_write_must_precede_append(mailbox):  # noqa: F811
    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1))
    assert _run(svc, acc)[0].complete

    def fail(_):
        raise OSError("disk full")

    with pytest.raises((ValidationError, OSError)):
        RestoreEngine(svc.db, svc.store, svc.connect_options()).run(acc, checkpoint_cb=fail, check_duplicates=False)
    assert world.uids(acc.username, "INBOX") == [1]


@pytest.mark.parametrize("crash", ["before_finish", "before_commit"])
def test_restore_checkpoint_survives_until_commit(mailbox, monkeypatch, crash):  # noqa: F811
    svc, acc, world = mailbox
    db = svc.db
    world.add(acc.username, "INBOX", _raw(1, mid=False))
    assert _run(svc, acc)[0].complete
    ctx = job(svc, acc, JobType.RESTORE, {"target_mode": "single", "target_folder": "Copy",
                                          "check_duplicates": False})
    key = f"restore_ckpt:{ctx.job_id}"
    assert db.claim_next_job("first")["id"] == ctx.job_id
    result = handle_restore(ctx)
    assert result["restored"] == 1
    if crash == "before_commit":
        transaction = db.transaction

        @contextmanager
        def interrupted():
            with transaction() as conn:
                yield conn
                assert conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone() is None
                raise OSError("commit failed")

        with monkeypatch.context() as patch:
            patch.setattr(db, "transaction", interrupted)
            with pytest.raises(OSError, match="commit failed"):
                db.finish_job(ctx.job_id, result["final_status"], result)
    assert db.get_job(ctx.job_id)["status"] == JobStatus.RUNNING
    assert json.loads(db.get_meta(key))["done"] == 1
    assert db.reset_orphan_jobs([ctx.job_id]) == 1
    row = db.claim_next_job("second")
    assert row["id"] == ctx.job_id
    result = handle_restore(JobContext(svc, row["id"], row["type"], acc.id, json.loads(row["params"])))
    db.finish_job(ctx.job_id, result["final_status"], result)
    assert db.get_job(ctx.job_id)["status"] == JobStatus.SUCCESS
    assert db.get_meta(key) is None
    assert result["restored"] == 1 and world.uids(acc.username, "Copy") == [1]


def test_repeating_ambiguous_append_rechecks_instead_of_rewriting(mailbox, monkeypatch):  # noqa: F811
    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1, mid=False))
    assert _run(svc, acc)[0].complete
    ctx = job(svc, acc, JobType.RESTORE, {"target_mode": "single", "target_folder": "Copy",
                                          "check_duplicates": False})
    key = f"restore_ckpt:{ctx.job_id}"
    append = client.ImapConnection.append

    def timeout(*args, **kwargs):
        append(*args, **kwargs)
        raise ImapTimeoutError("ack")

    with monkeypatch.context() as patch:
        patch.setattr(client, "RECONNECT_DELAY_S", 0)
        patch.setattr(client.ImapConnection, "append", timeout)
        patch.setattr(client.ImapConnection, "fetch_messages", lambda *_: iter([{"uid": 1}]))
        result = handle_restore(ctx)
        svc.db.finish_job(ctx.job_id, result["final_status"], result)
    assert result["errors"] and json.loads(svc.db.get_meta(key))["append"]
    assert world.uids(acc.username, "Copy") == [1]
    svc.db.requeue_job(ctx.job_id, reset_attempts=True)
    result = handle_restore(ctx)
    svc.db.finish_job(ctx.job_id, result["final_status"], result)
    assert result["restored"] == 1
    assert not svc.db.get_meta(key) and world.uids(acc.username, "Copy") == [1]


@pytest.mark.parametrize("change", ["server", "parameters", "broken", "missing", "new_body"])
def test_restart_checks_pending_destination(mailbox, monkeypatch, change):  # noqa: F811
    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1))
    assert _run(svc, acc)[0].complete
    ctx = job(svc, acc, JobType.RESTORE, {"target_mode": "single", "target_folder": "Copy"})
    key = f"restore_ckpt:{ctx.job_id}"
    append = client.ImapConnection.append

    def crash(*args, **kwargs):
        append(*args, **kwargs)
        raise SystemExit()

    monkeypatch.setattr(client.ImapConnection, "append", crash)
    with pytest.raises(SystemExit):
        handle_restore(ctx)
    if change == "server":
        svc.db.execute("UPDATE accounts SET host='another.example.invalid' WHERE id=?", (acc.id,))
    if change == "parameters":
        ctx.params["target_folder"] = "Another"
    if change == "broken":
        svc.db.set_meta(key, "{oops")
    if change == "missing":
        svc.db.execute("DELETE FROM messages WHERE account_id=?", (acc.id,))
    if change == "new_body":
        svc.db.execute("UPDATE messages SET sha256=? WHERE account_id=?", ("1" * 64, acc.id))
    with pytest.raises(ValidationError):
        handle_restore(ctx)
    assert world.uids(acc.username, "Copy") == [1] and svc.db.get_meta(key)


def test_source_changed_before_append(mailbox, monkeypatch):  # noqa: F811
    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1))
    assert _run(svc, acc)[0].complete
    ctx = job(svc, acc, JobType.RESTORE, {"target_mode": "single", "target_folder": "Copy"})
    status = client.ImapConnection.folder_status

    def switch(*args):
        current = status(*args)
        svc.db.execute("UPDATE accounts SET username='other@example.invalid' WHERE id=?", (acc.id,))
        return current

    monkeypatch.setattr(client.ImapConnection, "folder_status", switch)
    with pytest.raises(ValidationError):
        handle_restore(ctx)
    assert not world.uids(acc.username, "Copy")


@pytest.mark.parametrize("fault", ["partial", "invalid", "uidnext", "uidvalidity"])
def test_predelete_inventory_requires_all_uids(mailbox, monkeypatch, fault):  # noqa: F811
    from types import SimpleNamespace
    from mailarchiver.serverops.server_accounts import imap_coverage

    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1))
    world.add(acc.username, "INBOX", _raw(2))
    assert _run(svc, acc)[0].complete
    ctx = SimpleNamespace(svc=svc, db=svc.db, job=None)
    assert imap_coverage(ctx, acc, None)[0]
    select = client.ImapConnection.select

    def no_counter(self, *args, **kwargs):
        info = select(self, *args, **kwargs)
        info[fault] = 0
        return info

    if fault == "partial":
        monkeypatch.setattr(client.ImapConnection, "search_uids", lambda *_: [1])
    elif fault == "invalid":
        monkeypatch.setattr(client.ImapConnection, "search_uids", lambda *_: [1, 1])
    else:
        monkeypatch.setattr(client.ImapConnection, "select", no_counter)
    state = {}
    covered, detail = imap_coverage(ctx, acc, None, state)
    assert not covered and "INBOX" in detail and not state
