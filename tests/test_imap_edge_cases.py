"""Неполные ответы, нестандартные папки, исчезновение писем и ошибки ввода-вывода."""
import io
import ssl
import urllib.error
from datetime import datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from imapclient.exceptions import IMAPClientError
from test_imap_resync import SyncIMAP
from test_ingest_integrity import mailbox  # noqa: F401
from test_oauth import _Resp
from test_relink_retention import _account, _patch_connection, _raw, _run

from mailarchiver import webmail
from mailarchiver.errors import (
    ImapAuthError, ImapConnectionError, ImapProtocolError, ImapTimeoutError, MailArchiverError, ValidationError,
)
from mailarchiver.imap import backup, client, oauth, restore, resync
from mailarchiver.imap.client import ConnectOptions, ImapConnection
from mailarchiver.imap.restore import RestoreEngine
from mailarchiver.mailservers.base import ImapAuth
from mailarchiver.models import Account, AuthType, Security


@pytest.fixture
def conn():
    connection = ImapConnection(Account(id=1, host="mail.example.invalid", username="u@example.invalid"))
    connection.client = Mock()
    return connection


@pytest.mark.parametrize("value", [None, b"", "NaN", -1, True, 1.1, 2**32])
def test_missing_folder_count_is_not_empty(conn, value):
    conn.client.select_folder.return_value = {b"EXISTS": value}
    conn.client.folder_status.return_value = {b"MESSAGES": value}
    assert conn.folder_status("A") is None
    assert conn.probe_select("A")[0] is None
    with pytest.raises(ImapProtocolError, match="EXISTS"):
        conn.select("A")


def test_inconsistent_header_fetch_for_duplicate_check(mailbox, monkeypatch):  # noqa: F811
    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1))
    world.add(acc.username, "INBOX", _raw(2))
    assert _run(svc, acc)[0].complete
    fetch = client.IMAPClient.fetch

    def partial(self, uids, items):
        if uids == ["1:*"]:
            return {1: {b"BODY[HEADER.FIELDS (MESSAGE-ID)]": b"\r\n"}}
        return fetch(self, uids, items)

    monkeypatch.setattr(client.IMAPClient, "fetch", partial)
    result = RestoreEngine(svc.db, svc.store, svc.connect_options()).run(acc)
    assert result.skipped == 2 and not result.restored and not result.errors
    assert world.uids(acc.username, "INBOX") == [1, 2]


def test_server_omits_headers_for_existing_uid(conn):
    conn.client.select_folder.return_value = {b"EXISTS": b"1"}
    conn.client.fetch.return_value = {1: {b"UID": 1}}
    with pytest.raises(ImapProtocolError):
        conn.fetch_existing_message_ids("A")
    with pytest.raises(ImapProtocolError):
        conn.matching_message_uids("<1@example.invalid>", "")
    assert not conn.search_header_messageid("")
    conn.client.search.return_value = [1]
    with pytest.raises(ImapProtocolError, match="содержимое"):
        conn.matching_message_uids("x", "1" * 64)


def test_sync_skips_empty_messages_and_size_fallback(mailbox, monkeypatch):  # noqa: F811
    svc, acc, world = mailbox
    svc.set_rt("backup", "skip_larger_than_mb", 1)
    world.add(acc.username, "INBOX", b"")
    world.add(acc.username, "INBOX", _raw(2) + b"x" * 2**20)
    world.add(acc.username, "INBOX", _raw(3))
    monkeypatch.setattr(ImapConnection, "fetch_sizes", lambda *_: {})
    out = webmail.sync_folder(svc, acc, "INBOX")
    assert out["new"] == 1 and out["pending"] == 2
    assert svc.db.scalar("SELECT uid FROM messages") == 3


def test_search_ranges_include_mail_arriving_during_search(conn, monkeypatch):
    monkeypatch.setattr(client, "SEARCH_RANGE_THRESHOLD", 1)
    info = dict(exists=2, uidnext=200001)
    conn.client.search.side_effect = [[7], [199981], [199981, 200001]]
    assert conn.search_uids(info) == [7, 199981, 200001]
    for fail in range(3):
        conn.client.search.side_effect = [[]] * fail + [TimeoutError()]
        with pytest.raises(ImapTimeoutError):
            conn.search_uids(info)


def test_range_checks_and_sizing(conn):
    assert not conn.uids_present([])
    assert not conn.fetch_sizes([]) and not conn.fetch_internaldates([]) and not conn.fetch_ids_and_sizes([])
    assert not list(conn.fetch_messages([]))
    data = {1: {b"RFC822.SIZE": None}, 2: {b"RFC822.SIZE": "bad"},
            3: {b"RFC822.SIZE": 19, b"INTERNALDATE": datetime(2001, 1, 1)}}
    conn.client.fetch.return_value = data
    assert conn.fetch_sizes([1, 2, 3]) == {3: 19}
    assert set(conn.fetch_internaldates([1, 2, 3])) == {3}
    assert conn.fetch_ids_and_sizes([1, 2, 3]) == {3: ("", 19, "")}
    assert list(client._plan_size_chunks([1, 2, 3], {1: 17, 2: 7, 3: 11}, 5, 20)) == [[1], [2, 3]]
    assert client._complete_body({b"BODY[]": b"x", b"RFC822.SIZE": "?"}, 1) is None
    assert client._message_from(3, b"raw", {b"INTERNALDATE": "bad"})["internaldate"] is None


def test_bad_envelope_does_not_abort_unreadable_message(conn):
    address = SimpleNamespace(mailbox=b"u", host=b"example.invalid")
    env = SimpleNamespace(subject=b"=?UTF-8?B?SGVsbG8=?=", from_=[address])
    data = {b"ENVELOPE": env, b"INTERNALDATE": datetime(2024, 1, 30), b"RFC822.SIZE": "unknown"}
    text = client._describe(data)
    assert "30.01.2024" in text and "Hello" in text and "u@example.invalid" in text
    data.update({b"ENVELOPE": object(), b"INTERNALDATE": object()})
    assert not client._describe(data)
    conn.client.fetch.side_effect = [IMAPClientError("metadata"), IMAPClientError("full"),
                                     IMAPClientError("parts")]
    failed = conn._probe_missing(7)
    assert failed["missing"] and failed["reply"] == "parts"
    for fail in range(3):
        conn.client.fetch.side_effect = [{}] * fail + [TimeoutError()]
        with pytest.raises(ImapTimeoutError):
            conn._probe_missing(1)


@pytest.mark.parametrize("method,args", [
    ("list_folders", ()), ("capabilities", ()), ("probe_select", ("A",)),
    ("append", ("A", b"x")), ("search", (["ALL"],)), ("search_all_uids", ()),
    ("fetch_sizes", ([2],)), ("fetch_ids_and_sizes", ([2],)), ("fetch_internaldates", ([2],)),
    ("fetch_existing_message_ids", ("A",)), ("search_header_messageid", ("x",)),
    ("add_flags", ([1], ["$tag"])), ("remove_flags", ([1], ["$tag"])),
    ("expunge_uids", ([1],)), ("expunge_all", ()), ("move_uids", ([1], "B")), ("copy_uids", ([1], "B")),
    ("folder_exists", ("A",)), ("ensure_folder", ("A",)), ("rename_folder", ("A", "B")),
    ("delete_folder", ("A",)), ("subscribe_folder", ("A",)), ("subscribed_folders", ()),
    ("message_counts", ("A",)), ("messages_now", ("A",)), ("quota", ()),
])
def test_lost_session_does_not_return_success(conn, method, args):
    class Disconnected:
        def __getattr__(self, name):
            if name == "has_capability":
                return lambda _: True
            if method == "fetch_existing_message_ids" and name == "select_folder":
                return lambda *a, **kw: {b"EXISTS": 1}
            raise ConnectionResetError("test")

    conn.client = Disconnected()
    with pytest.raises(ImapConnectionError):
        getattr(conn, method)(*args)


@pytest.mark.parametrize("reply,visible,expected", [
    ("[ALREADYEXISTS] Exists", True, True), ("[TRYCREATE] Can't create", False, False),
    (None, False, False), (None, True, True), ("NO", True, True),
])
def test_folder_created_concurrently(conn, reply, visible, expected):
    conn.client.folder_exists.side_effect = [False, visible]
    if reply:
        conn.client.create_folder.side_effect = IMAPClientError(reply)
    if expected:
        conn.ensure_folder("Pending")
    else:
        with pytest.raises(ImapProtocolError):
            conn.ensure_folder("Pending")
    assert conn.client.create_folder.call_count == 1


def test_partial_diagnostics(conn):
    conn.client.has_capability.side_effect = AttributeError()
    conn.client.capabilities.return_value = []
    assert conn.quota() == []
    conn.client.capabilities.return_value = [b"QUOTA"]
    conn.client.get_quota_root.side_effect = IMAPClientError("read denied")
    assert conn.quota() == []
    conn.client.get_quota_root.side_effect = None
    conn.client.get_quota_root.return_value = (None, [SimpleNamespace(usage="bad"), SimpleNamespace(
        usage=7, limit=10, quota_root="root", resource=b"storage")])
    assert conn.quota() == [{"resource": "STORAGE", "usage": 7, "limit": 10, "root": "root"}]
    conn.client.folder_status.side_effect = IMAPClientError("NO")
    assert conn.message_counts("A") is None and conn.messages_now("A") is None
    conn.client.folder_status.side_effect = None
    conn.client.folder_status.return_value = {b"UNSEEN": "bad"}
    assert conn.messages_now("A") is None
    assert not conn.message_counts("A")["unseen"]
    conn.client.list_folders.side_effect = IMAPClientError("no list")
    assert conn._folder_is_listed("A") is None and conn._folder_is_listed("%") is None
    assert not conn.folder_children("A") and not conn.folder_children("*")
    assert conn._name_warnings("\r")
    assert client._server_reply(Exception(b"", "b'Alert'", "Alert")) == "Alert"


def test_bad_folder_name_does_not_hide_remaining_mail(conn, monkeypatch):
    from imapclient import imap_utf7
    decode = imap_utf7.decode

    def invalid(name):
        if name == b"bad":
            raise UnicodeError()
        return decode(name)

    monkeypatch.setattr(imap_utf7, "decode", invalid)
    conn.client.folder_encode = True
    conn.client.list_folders.side_effect = [UnicodeError(), [((), b"/", b"bad"), ((), b"/", b"Good")]]
    assert [f.name for f in conn.list_folders()] == ["Good"] and conn.bad_folder_names == ["bad"]
    assert conn.client.folder_encode
    conn.client.list_folders.side_effect = [UnicodeError(), ConnectionResetError()]
    with pytest.raises(ImapConnectionError):
        conn.list_folders()
    assert conn.client.folder_encode


@pytest.mark.parametrize("err", [TimeoutError(), OSError(), urllib.error.URLError("offline")])
def test_token_refresh_temporarily_unavailable(monkeypatch, err):
    monkeypatch.setattr(oauth.urllib.request, "urlopen", Mock(side_effect=err))
    with pytest.raises(ImapConnectionError):
        oauth.refresh_access_token("https://example.invalid/", "i", "s", "r")


def test_oauth_malformed_replies(monkeypatch):
    for body in (b"", b"[]", b"garbage"):
        assert oauth._safe_oauth_error(io.BytesIO(body)) == ""
    assert not oauth._safe_oauth_error(Mock(read=Mock(side_effect=OSError())))
    assert oauth._safe_oauth_error(io.BytesIO(b'{"error":"bad","error_description":"why"}')).endswith("bad — why")
    monkeypatch.setattr(oauth.urllib.request, "urlopen", Mock(side_effect=[
        _Resp(b'{"refresh_token":"private"}'), _Resp(b'{"access_token":"AT","expires_in":"na"}')]))
    with pytest.raises(ImapAuthError):
        oauth.refresh_access_token("", "i", "s", "r")
    with pytest.raises(ImapAuthError) as exc:
        oauth.refresh_access_token("https://example.invalid/", "i", "s", "r")
    assert "private" not in exc.value.hint
    assert oauth.refresh_access_token("https://example.invalid/", "i", "s", "r") == ("AT", 3600)
    assert "Bearer AT" in oauth.build_xoauth2_string("user", "AT")


@pytest.mark.parametrize("peer", [b"unexpected", None, b"fixture"])
def test_starttls_pinned_certificate_checked_before_login(monkeypatch, peer):
    wire = Mock()
    monkeypatch.setattr(client, "IMAPClient", Mock(return_value=wire))
    if peer is not None:
        wire._imap.sock.getpeercert.return_value = peer
    else:
        wire._imap.sock.getpeercert.side_effect = ssl.SSLError()
    options = ConnectOptions(server_tls=lambda _: {"pin": sha256(b"fixture").hexdigest()},
                             server_auth=lambda _: ImapAuth("xoauth2", "u", "token"))
    account = Account(id=1, auth_type=AuthType.SERVER, security=Security.STARTTLS)
    if peer == b"fixture":
        with ImapConnection(account, options):
            assert wire.oauth2_login.called
    else:
        with pytest.raises(ImapConnectionError):
            ImapConnection(account, options).connect()
        assert wire.shutdown.called and not wire.oauth2_login.called
    assert wire.starttls.called


def test_lost_connection_closed_before_retry(monkeypatch):
    wire = Mock()
    monkeypatch.setattr(client, "IMAPClient", Mock(return_value=wire))
    wire.starttls.side_effect = ssl.SSLError("closed")
    account = Account(id=1, security=Security.STARTTLS)
    assert client.check_login(account)[0] == "conn_error"
    assert wire.shutdown.called
    assert not client.probe_account(account)["ok"]
    wire.starttls.side_effect = None
    wire.logout.side_effect = TimeoutError()
    assert client.check_login(account)[0] == "ok"
    assert wire.shutdown.call_count == 3


@pytest.mark.parametrize("scenario", ["quota", "folder", "refusal", "connection"])
def test_restore_records_terminal_errors(mailbox, monkeypatch, scenario):  # noqa: F811
    svc, acc, world = mailbox
    count = 1 if scenario == "connection" else 4
    for i in range(count):
        world.add(acc.username, "INBOX", _raw(i))
    assert _run(svc, acc)[0].complete
    monkeypatch.setattr(client, "RECONNECT_DELAY_S", 0)
    monkeypatch.setattr(restore, "MAX_MESSAGE_EVENTS", 1)
    if scenario == "folder":
        op = Mock(side_effect=ImapProtocolError("denied"))
        monkeypatch.setattr(ImapConnection, "ensure_folder", op)
    else:
        exc = ImapTimeoutError("lost") if scenario == "connection" else ImapProtocolError(
            "[OVERQUOTA]" if scenario == "quota" else "denied")
        op = Mock(side_effect=exc)
        monkeypatch.setattr(ImapConnection, "append", op)
    result = RestoreEngine(svc.db, svc.store, svc.connect_options()).run(
        acc, target_mode="single", target_folder="Copy", check_duplicates=False)
    assert result.status_label == "failed"
    assert result.errors == (1 if scenario == "quota" else count)
    if scenario in ("folder", "quota"):
        assert op.call_count == 1
    if scenario == "quota":
        assert result.stopped
    if scenario == "connection":
        assert result.reconnects == op.call_count == restore.MAX_APPEND_ATTEMPTS


def test_restore_bad_dates_and_flags():
    assert restore.sanitize_flags_for_append(["", "\\Deleted", "\\Recent", "\\Answered", "$tag", "\\*",
                                              "Нельзя", "bad tag"]) == ["\\Answered", "$tag"]
    assert RestoreEngine._iso_to_dt("bad") is None
    assert RestoreEngine._iso_to_dt(None) is None
    assert restore.RestoreResult(cancelled=True).status_label == "cancelled"
    assert restore.RestoreResult(errors=1, restored=1).status_label == "partial"
    assert backup.BackupResult(cancelled=True).status_label == "cancelled"


def test_unsupported_dup_checks_remember_failure(conn):
    conn.client.fetch.side_effect = IMAPClientError("unavailable")
    conn.client.select_folder.return_value = {b"EXISTS": 2}
    conn.client.search.side_effect = IMAPClientError("unavailable")
    events = []
    index = restore._DuplicateIndex(conn, lambda lvl, text: events.append(lvl))
    assert index.is_duplicate("A", "<>", "sha") is False
    assert index.is_duplicate("A", "<id>", "sha") is None
    assert index.is_duplicate("A", "<id>", "sha") is None
    assert events == ["WARNING", "WARNING"] and conn.client.search.call_count == 1
    index.remember("A", "<id>", "sha")
    assert index.is_duplicate("A", "id", "sha")


def test_storage_failures_stop_after_limit(mailbox, monkeypatch):  # noqa: F811
    svc, acc, world = mailbox
    for i in range(5):
        world.add(acc.username, "INBOX", _raw(i))
    monkeypatch.setattr(backup, "MAX_CONSECUTIVE_STORE_ERRORS", 3)
    monkeypatch.setattr(backup, "MAX_MESSAGE_EVENTS", 1)
    store = Mock(side_effect=[OSError(), MailArchiverError("io"), OSError()])
    monkeypatch.setattr(svc.store, "store_message", store)
    result, _ = _run(svc, acc)
    assert result.skipped_folders == ["INBOX"] and not result.complete and store.call_count == 3
    assert not svc.db.count_messages(acc.id)


@pytest.mark.parametrize("failure", ["stale", "dropped", "no_flags", "policy", "timeout"])
def test_flag_races_are_rechecked(services, monkeypatch, failure):
    svc, server = services, SyncIMAP("QRESYNC")
    acc = _account(svc)
    _patch_connection(monkeypatch, server)
    assert _run(svc, acc)[0].complete
    server.changes = [b"1 (UID 1 MODSEQ (4))"]
    server.mod = 4
    original = server.fetch
    calls = []

    def fetch(uids, fields):
        if fields != [b"FLAGS"]:
            return original(uids, fields)
        calls.append(list(uids))
        if len(calls) == 1:
            if failure == "stale":
                svc.db.execute("UPDATE messages SET flags='updated' WHERE uid=1")
            if failure == "dropped":
                raise IMAPClientError("ignore")
            if failure == "no_flags":
                return {}
            if failure == "policy":
                svc.db.execute("UPDATE accounts SET username='changed' WHERE id=?", (acc.id,))
            if failure == "timeout":
                raise TimeoutError()
        return {u: {b"FLAGS": (b"current",)} for u in uids}

    monkeypatch.setattr(server, "fetch", fetch)
    if failure == "policy":
        with pytest.raises(ValidationError):
            _run(svc, acc)
        return
    result, _ = _run(svc, acc)
    assert result.complete
    if failure == "timeout":
        assert result.reconnects == 1 and calls[-1] == [1]
    else:
        assert svc.db.scalar("SELECT flags FROM messages WHERE uid=1") != "current"
        assert _run(svc, acc)[0].complete and calls[-1] == [1, 2]
    assert svc.db.scalar("SELECT flags FROM messages WHERE uid=1") == "current"


def test_resync_cache_limits():
    for invalid in ("3,2", "99999999999", "4294967296", "42:4294967295"):
        with pytest.raises(ValueError):
            resync._unpack(invalid)
    assert resync._unpack("3:1,10") == [1, 2, 3, 10]


@pytest.mark.parametrize("failure", ["search", "bad_status", "reset"])
def test_targeted_search_cannot_hide_missing_fetch(services, monkeypatch, failure):
    server = SyncIMAP("PLAIN")
    acc = _account(services)
    _patch_connection(monkeypatch, server)
    server.not_returned = {1}
    search = server.search

    def partial(criteria):
        if criteria[0] == "UID":
            if failure == "bad_status":
                raise IMAPClientError("unavailable")
            if failure == "reset":
                server.uidvalidity += 1
            return []
        return search(criteria)

    monkeypatch.setattr(server, "search", partial)
    result, _ = _run(services, acc)
    assert not result.complete and result.messages_failed == 1
    assert not result.messages_vanished and services.db.count_messages(acc.id) == 1


@pytest.mark.parametrize("cause", ["uidvalidity", "select", "parse", "limit"])
def test_backup_continues_other_folders_after_load_error(services, monkeypatch, cause):
    server = SyncIMAP("PLAIN")
    acc = _account(services)
    _patch_connection(monkeypatch, server)
    server.folders.append(((), "/", "Other"))
    server.messages["Other"] = {1: _raw(3)}
    monkeypatch.setattr(backup, "INDEX_BATCH", 1)
    if cause == "uidvalidity":
        select = server.select_folder

        def moved(folder, **kw):
            info = select(folder, **kw)
            if folder == "INBOX" and server.select_calls.count("INBOX") == 2:
                info[b"UIDVALIDITY"] += 1
            return info

        monkeypatch.setattr(server, "select_folder", moved)
    elif cause == "select":
        server.select_errors["INBOX"] = [TimeoutError(), TimeoutError()]
    elif cause == "parse":
        fetch = ImapConnection.fetch_messages

        def malformed(conn, *args, **kwargs):
            if conn.client.current == "INBOX":
                raise ValueError("parse")
            return fetch(conn, *args, **kwargs)

        monkeypatch.setattr(ImapConnection, "fetch_messages", malformed)
    else:
        server.messages["INBOX"][1] += b"a" * 2**20
        monkeypatch.setattr(ImapConnection, "fetch_sizes", lambda *_: {})
    result, _ = _run(services, acc, skip_larger_than_mb=1)
    assert not result.complete and services.db.count_folder_messages(acc.id, "Other") == 1
    if cause == "limit":
        assert result.messages_skipped == 1 and result.messages_new == 2
    else:
        assert result.skipped_folders == ["INBOX"]


@pytest.mark.parametrize("phase", ["inventory", "body", "relink", "unreadable_file"])
def test_unavailable_nonessential_storage_state(services, monkeypatch, phase):
    acc = _account(services)
    server = SyncIMAP("PLAIN")
    _patch_connection(monkeypatch, server)
    assert _run(services, acc)[0].complete
    if phase == "inventory":
        for name in ("mark_messages_gone", "prune_retired_uids"):
            monkeypatch.setattr(services.db, name, Mock(side_effect=OSError()))
        assert _run(services, acc)[0].complete
        return
    server.uidvalidity += 1
    if phase == "body":
        monkeypatch.setattr(services.store, "verify_message", Mock(side_effect=OSError()))
    elif phase == "relink":
        monkeypatch.setattr(ImapConnection, "fetch_ids_and_sizes", Mock(side_effect=ImapProtocolError("no")))
    else:
        monkeypatch.setattr(services.store, "open_message", Mock(side_effect=OSError()))
    result, _ = _run(services, acc)
    assert result.complete and result.messages_new == 2 and not result.messages_relinked


def test_folder_history_failure_and_changed_source(services, monkeypatch):
    acc = _account(services)
    engine = backup.BackupEngine(services.db, services.store, ConnectOptions())
    for method in ("record_folder_problem", "clear_folder_problem", "get_folder_problem"):
        monkeypatch.setattr(services.db, method, Mock(side_effect=OSError()))
    assert engine._note_unreadable(acc, "x", "why") == 1
    assert not engine._unreadable_since(acc, "x")
    engine._forget_unreadable(acc, "x")
    for method in ("record_folder_problem", "clear_folder_problem"):
        monkeypatch.setattr(services.db, method, Mock(side_effect=ValidationError("changed")))
    with pytest.raises(ValidationError):
        engine._note_unreadable(acc, "x", "why")
    with pytest.raises(ValidationError):
        engine._forget_unreadable(acc, "x")


@pytest.mark.parametrize("method", ["mark_messages_gone", "prune_retired_uids"])
def test_folder_metadata_write_aborts_on_changed_source(services, monkeypatch, method):
    acc = _account(services)
    server = SyncIMAP("PLAIN")
    _patch_connection(monkeypatch, server)
    monkeypatch.setattr(services.db, method, Mock(side_effect=ValidationError("changed")))
    with pytest.raises(ValidationError, match="changed"):
        _run(services, acc)
    assert not services.db.get_folder_state(acc.id, "INBOX")


def test_headers_read_errors_preserve_unambiguous_fields(services, monkeypatch):
    from email.parser import BytesHeaderParser

    acc = _account(services)
    engine = backup.BackupEngine(services.db, services.store, ConnectOptions())
    assert not engine._header_block(b"\r\nno fields")
    raw = b"Subject: topic\r\nFrom: u@example.invalid\r\nContent-Type: multipart/mixed\r\n\r\n"
    monkeypatch.setattr(BytesHeaderParser, "parsebytes", Mock(return_value=Mock(get=Mock(side_effect=ValueError()))))
    assert engine._extract_meta(raw) == ("topic", "u@example.invalid", 1)
    monkeypatch.setattr(BytesHeaderParser, "parsebytes", Mock(side_effect=ValueError()))
    assert engine._extract_meta(raw) == ("", "", 0)
    fh = Mock()
    fh.read.side_effect = [b"Date: day", b"", OSError()]
    fh.close.side_effect = OSError()
    monkeypatch.setattr(services.store, "open_message", Mock(return_value=fh))
    assert engine._archived_date(acc, "a") == "day"
    assert engine._archived_date(acc, "b") is None


@pytest.mark.parametrize("mode", ["invalid", "missing", "extra", "bad-tail", "wrong-cache"])
def test_resync_invalidates_inconsistent_delta(services, monkeypatch, mode):
    server = SyncIMAP("QRESYNC")
    acc = _account(services)
    _patch_connection(monkeypatch, server)
    assert _run(services, acc)[0].complete
    server.mod += 1
    if mode == "invalid":
        server.vanished = [b"1"]
    elif mode == "missing":
        server.changes = [b"2 (UID 3 MODSEQ (4))"]
    elif mode == "extra":
        server.uidnext += 1
        server.changes = [b"3 (UID 3 MODSEQ (4))"]
        server.vanished = [b"(EARLIER) 1"]
    elif mode == "bad-tail":
        server.uidnext += 1
        server.messages["INBOX"][4] = _raw(4)
        server.uidnext += 1
        server.changes = [b"3 (UID 3 MODSEQ (4))"]
    else:
        services.db.execute("UPDATE meta SET value=REPLACE(value, ?, ?) WHERE key LIKE 'resync1:%'",
                            ('"count": 2', '"count": 4'))
    assert _run(services, acc)[0].complete and server.searches[-1] == ["ALL"]
    assert server.searches.count(["ALL"]) == 2


def test_resync_enable_distinguishes_network_and_protocol(conn):
    conn.client.capabilities.return_value = [b"ENABLE", b"QRESYNC"]
    conn.client.enable.side_effect = IMAPClientError("NO")
    resync.enable(conn)
    assert not conn._resync_mode
    del conn._resync_mode
    conn.client.enable.side_effect = TimeoutError()
    with pytest.raises(ImapTimeoutError):
        resync.enable(conn)
    del conn._resync_mode
    conn.client.capabilities.side_effect = ConnectionResetError()
    with pytest.raises(ImapConnectionError):
        resync.enable(conn)


def test_ambiguous_append_never_uses_old_message(conn):
    before = dict(validity=1, next=2)
    conn.client.select_folder.return_value = {b"UIDVALIDITY": 1, b"UIDNEXT": 2000, b"EXISTS": 1}
    assert restore._append_outcome(conn, "A", before, "digest") is None
    conn.client.select_folder.return_value[b"UIDNEXT"] = 4
    conn.client.search.return_value = [1]
    assert restore._append_outcome(conn, "A", before, "digest") is None
    conn.client.search.side_effect = IMAPClientError("no search")
    assert restore._append_outcome(conn, "A", before, "digest") is None
    conn.client.search.side_effect = TimeoutError()
    with pytest.raises(ImapTimeoutError):
        restore._append_outcome(conn, "A", before, "digest")


def test_duplicate_lookup_falls_back_per_message(conn):
    conn.client.select_folder.return_value = {b"EXISTS": 4}
    conn.client.fetch.side_effect = IMAPClientError("NO")
    conn.client.search.side_effect = [[1], [], TimeoutError()]
    idx = restore._DuplicateIndex(conn, Mock())
    assert idx.is_duplicate("A", "first")
    assert not idx.is_duplicate("A", "second")
    with pytest.raises(ImapTimeoutError):
        idx.is_duplicate("A", "third")
    conn.client.fetch.side_effect = TimeoutError()
    with pytest.raises(ImapTimeoutError):
        idx.is_duplicate("B", "fourth")


def test_oauth_new_token_retained_if_callback_fails(conn, monkeypatch):
    conn.account.auth_type = AuthType.OAUTH2
    conn.opt.on_refresh_token = Mock(side_effect=OSError("service unavailable"))
    monkeypatch.setattr(client, "refresh_access_token", Mock(return_value=("token", 3600, "rotated")))
    conn._login()
    conn.opt.on_refresh_token.assert_called_once_with(conn.account, "rotated")
    assert conn.account.oauth_refresh_token == "rotated"
    conn.client.oauth2_login.assert_called_once_with(conn.account.username, "token")


def test_oauth_and_server_failure_types(conn):
    from imapclient.exceptions import LoginError
    conn.account.auth_type = AuthType.SERVER
    with pytest.raises(ImapAuthError):
        conn._login()
    conn.opt.server_auth = lambda _: ImapAuth("xoauth2", "u", "fixture")
    conn.client.oauth2_login.side_effect = LoginError("denied")
    with pytest.raises(ImapAuthError):
        conn._login()
    conn.account.auth_type = AuthType.AXIGEN_FTP
    with pytest.raises(MailArchiverError) as info:
        conn._login()
    assert info.value.code == "no_password"
    conn.client.login.assert_not_called()


def test_diagnose_unreadable_and_bad_encoding(services, monkeypatch):
    server = SyncIMAP("PLAIN")
    acc = _account(services)
    acc.folder_include = ["INBOX", "Broken", "Empty"]
    server.folders.extend([((), "/", f) for f in ("Empty", "Other", "Broken", "Broken/Child", "INBOX")])
    server.select_errors = {"Empty": [IMAPClientError("no")], "Broken": [IMAPClientError("no")]}
    server.status_messages["Empty"] = 0
    wrapper = _patch_connection(monkeypatch, server)
    orig = wrapper.list_folders

    def bad_names(self):
        self.bad_folder_names = ["bad"]
        return orig(self)

    monkeypatch.setattr(wrapper, "list_folders", bad_names)
    report = client.diagnose_folders(acc)
    assert report["counts"]["broken"] == 2 and report["counts"]["excluded"] == 1
    assert report["counts"]["empty_broken"] == 1 and "bad" in report["broken_folders"]
    result, _ = _run(services, acc)
    assert not result.complete and "bad" in result.skipped_folders
