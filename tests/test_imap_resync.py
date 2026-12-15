"""Быстрая инвентаризация RFC 7162 поверх существующей IMAP-копии."""
import json

import pytest
from test_relink_retention import DatedIMAP, _account, _patch_connection, _raw, _run

from mailarchiver.imap import resync


class SyncIMAP(DatedIMAP):
    def __init__(self, mode):
        super().__init__([((), "/", "INBOX")], messages={"INBOX": {1: _raw(1), 2: _raw(2)}})
        self.mode = mode
        self.mod = 3
        self.uidnext = 3
        self.searches = []
        self.commands = []
        self.changes = [None]
        self.vanished = [None]
        self._imap.uid = self.uid
        self._imap.response = self.response

    def capabilities(self):
        return [b"IMAP4REV1", b"ENABLE", self.mode.encode()]

    def enable(self, name):
        assert name == self.mode
        return [name.encode()]

    def select_folder(self, folder, readonly=False):
        out = super().select_folder(folder, readonly)
        out[b"UIDNEXT"] = self.uidnext
        out[b"HIGHESTMODSEQ"] = self.mod
        return out

    def search(self, criteria):
        self.searches.append(criteria)
        return super().search(criteria)

    def uid(self, *args):
        self.commands.append(args)
        return "OK", self.changes

    def response(self, name):
        assert name == "VANISHED"
        return name, self.vanished


@pytest.mark.parametrize("mode", ["CONDSTORE", "QRESYNC"])
def test_resync_new_message_and_expunge(services, monkeypatch, mode):
    svc = services
    acc = _account(svc)
    server = SyncIMAP(mode)
    _patch_connection(monkeypatch, server)
    assert _run(svc, acc)[0].messages_new == 2
    assert _run(svc, acc)[0].complete
    assert server.searches == [["ALL"]]
    server.messages["INBOX"][3] = _raw(3)
    server.uidnext = 4
    server.mod = 4
    server.changes = [b"3 (UID 3 MODSEQ (4))"]
    assert _run(svc, acc)[0].messages_new == 1
    assert server.searches[-1] == ["UID", "3:*"]
    modifier = "(CHANGEDSINCE 3 VANISHED)" if mode == "QRESYNC" else "(CHANGEDSINCE 3)"
    assert server.commands == [("FETCH", "1:*", "(UID)", modifier)]
    del server.messages["INBOX"][1]
    server.mod = 5
    server.vanished = [b"(EARLIER) 1"]
    server.changes = [None]
    assert _run(svc, acc)[0].complete
    assert server.searches.count(["ALL"]) == (1 if mode == "QRESYNC" else 2)
    assert svc.db.count_messages(acc.id) == 3
    assert svc.db.scalar("SELECT gone FROM messages WHERE account_id=? AND uid=1", (acc.id,)) == 1


@pytest.mark.parametrize("bad", ["uidvalidity", "nomodseq", "regression", "invalid", "expired",
                                 "bad-cache", "missing-fetch", "invalid-vanished", "server-refusal"])
def test_resync_falls_back_to_full_search(services, monkeypatch, bad):
    svc = services
    acc = _account(svc)
    server = SyncIMAP("QRESYNC")
    _patch_connection(monkeypatch, server)
    assert _run(svc, acc)[0].complete
    server.messages["INBOX"][3] = _raw(3)
    server.uidnext = 4
    server.mod = 4
    server.changes = [b"3 (UID 3 MODSEQ (4))"]
    if bad == "uidvalidity":
        server.uidvalidity += 1
    elif bad == "nomodseq":
        server.mod = 0
    elif bad == "regression":
        server.mod = 1
    elif bad == "invalid":
        server.changes = [b"invalid"]
    elif bad == "expired":
        monkeypatch.setattr(resync, "FULL_AFTER", 0)
    elif bad == "bad-cache":
        key = svc.db.scalar("SELECT key FROM meta WHERE key LIKE 'resync1:%'")
        data = json.loads(svc.db.get_meta(key))
        data["uids"] = "1:4294967295"
        svc.db.set_meta(key, json.dumps(data))
    elif bad == "missing-fetch":
        server.changes = [None]
    elif bad == "invalid-vanished":
        server.vanished = [b"(EARLIER) ?"]
    elif bad == "server-refusal":
        server._imap.uid = lambda *_: ("NO", [])
    result = _run(svc, acc)[0]
    assert result.complete and result.messages_new == 1
    assert server.searches.count(["ALL"]) == 2


def test_cached_uids_still_retry_failed_fetch_and_deleted_index(services, monkeypatch):
    svc = services
    acc = _account(svc)
    server = SyncIMAP("QRESYNC")
    server.not_returned = {2}
    _patch_connection(monkeypatch, server)
    assert not _run(svc, acc)[0].complete
    server.not_returned.clear()
    assert _run(svc, acc)[0].messages_new == 1
    assert svc.db.count_messages(acc.id) == 2
    svc.db.delete_message_index(svc.db.scalar("SELECT id FROM messages WHERE uid=1"))
    assert _run(svc, acc)[0].messages_new == 1
    assert server.searches.count(["ALL"]) == 1
