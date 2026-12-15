"""Возврат в исходный ящик на имитаторах Google и Microsoft без сети."""
import base64
import json
import time

import pytest
from test_native import cloud_account, response
from test_relink_retention import _raw

from mailarchiver.errors import ValidationError
from mailarchiver.mailservers.drivers.google import GoogleDriver
from mailarchiver.mailservers.http import HttpClient
from mailarchiver.native import Archive, cloud, restore
from mailarchiver.native.__main__ import main
from mailarchiver.native.archive import digest, encode
from mailarchiver.native.mail_restore import INSERT, LABELS
from mailarchiver.imap.client import ImapConnection


def snapshot(svc, provider):
    account = cloud_account(svc, "google" if provider == "gmail" else "m365")
    archive = Archive(svc, account.id, provider)
    _, identity = cloud.connection(svc, account, provider)
    data = {"labelIds": ["UNREAD", "STARRED", "TRASH"], "isRead": True, "flag": {"flagStatus": "flagged"},
            "receivedDateTime": "2025-12-03T14:05:56Z"}
    items = {"x": archive.put(_raw(1), metadata=data), "other": archive.put(_raw(1), metadata=data),
             "y": archive.put(_raw(2, mid=False), metadata={})}
    snap = archive.publish(digest(encode(identity)), items, {}, None)
    return account, snap["snapshot"]


@pytest.fixture
def gmail(services, monkeypatch):
    acc, snap = snapshot(services, "gmail")
    state = {"messages": [], "labels": [], "error": "", "posts": []}
    monkeypatch.setattr(GoogleDriver, "token", lambda self, sub, scope: scope)

    def request(self, method, path, *, params=None, headers, **kw):
        assert not kw["log_body"] and kw["log_url"] == "[native]"
        scope = headers["Authorization"].removeprefix("Bearer ")
        rows = state["messages"]
        if method == "POST":
            state["posts"].append(path)
            body = kw["json_body"]
            if path == "/users/me/labels":
                assert scope == LABELS and not state["labels"]
                state["labels"].append(dict(name=body["name"], type="user", id="l1"))
                return response(state["labels"][0])
            assert path == "/users/me/messages" and scope == INSERT
            assert params == {"internalDateSource": "dateHeader"} and not kw["idempotent"]
            assert body["labelIds"] in (["l1"], ["l1", "UNREAD", "STARRED"])
            if state["error"] == "before":
                raise OSError("disconnected")
            rows.append(base64.urlsafe_b64decode(body["raw"]))
            if state["error"] == "after":
                raise OSError("disconnected")
            if state["error"] == "rewrite":
                rows[-1] += b" extra"
            return response({"id": str(len(rows))})
        assert method == "GET" and scope == cloud.GMAIL_SCOPE
        if path == "/users/me/profile":
            return response({"emailAddress": acc.username})
        if path == "/users/me/labels":
            return response({"labels": state["labels"]})
        if path == "/users/me/labels/l1":
            return response({"name": state["labels"][0]["name"], "messagesTotal": len(rows)})
        if path == "/users/me/messages":
            assert params["labelIds"] == "l1"
            return response({"messages": [{"id": str(i)} for i in range(len(rows))]})
        assert path.startswith("/users/me/messages/") and params["format"] == "raw"
        mid = path.split("/")[-1]
        return response({"id": mid, "raw": base64.urlsafe_b64encode(rows[int(mid)]).decode(), "labelIds": ["l1"]})

    monkeypatch.setattr(HttpClient, "request", request)
    return acc.id, snap, state


def test_gmail_restore_readback_confirmation_and_repeat(services, gmail):
    aid, snap, state = gmail
    request = (services, aid, "gmail")
    plan = restore(*request)
    assert plan["missing"] == 3 and not state["posts"]
    with pytest.raises(ValidationError):
        restore(*request, snapshot=snap, confirm=plan["confirm"], apply=True, item_id="x")
    with pytest.raises(ValidationError):
        restore(*request, snapshot=snap, confirm="broken", apply=True)
    assert not state["posts"]
    assert restore(*request, snapshot=snap, confirm=plan["confirm"], apply=True)["written"] == 3
    assert state["messages"] == [_raw(1), _raw(1), _raw(2, mid=False)]
    with pytest.raises(ValidationError):
        restore(*request, snapshot=snap, confirm=plan["confirm"], apply=True)
    again = restore(*request)
    assert again["existing"] == 3 and again["missing"] == 0
    assert restore(*request, snapshot=snap, confirm=again["confirm"], apply=True)["written"] == 0
    assert len(state["posts"]) == 4


@pytest.mark.parametrize("failure", ["before", "after", "rewrite"])
def test_gmail_disconnection_or_unconfirmed_mime(services, gmail, failure):
    aid, snap, state = gmail
    request = (services, aid, "gmail")
    state["error"] = failure
    plan = restore(*request, item_id="x")
    with pytest.raises((OSError, ValidationError)):
        restore(*request, item_id="x", snapshot=snap, apply=True, confirm=plan["confirm"])
    state["error"] = ""
    again = restore(*request, item_id="x")
    kwargs = dict(item_id="x", snapshot=snap, apply=True, confirm=again["confirm"])
    if failure == "after":
        assert not again["uncertain"] and not again["missing"]
        assert not restore(*request, **kwargs)["written"]
    else:
        assert again["uncertain"]
        with pytest.raises(ValidationError):
            restore(*request, **kwargs)
        if failure == "before":
            assert restore(*request, **kwargs, retry_uncertain=True)["written"] == 1
        else:
            with pytest.raises(ValidationError):
                restore(*request, **kwargs, retry_uncertain=True)
    assert len(state["messages"]) == 1


def test_gmail_cli_single_item_and_expiry(gmail, capsys, monkeypatch):
    aid, snap, state = gmail
    args = ["--account", str(aid), "restore", "gmail", "--item", "y", "--snapshot", snap]
    assert main(args) == 0
    token = json.loads(capsys.readouterr().out)["confirm"]
    with monkeypatch.context() as patch:
        future = time.time()+1900
        patch.setattr(time, "time", lambda: future)
        assert main(args + ["--apply", "--confirm", token]) == 1
    assert not state["posts"]
    assert main(args + ["--apply", "--confirm", token]) == 0
    assert state["messages"] == [_raw(2, mid=False)]


def test_microsoft365_isolated_append_and_repeat(services, monkeypatch):
    acc, snap = snapshot(services, "graph")
    request = (services, acc.id, "graph")
    rows = []
    folders = set()

    def append(self, name, raw, flags, msg_time):
        assert name in folders and name == "MailArchiver-graph-" + snap
        if raw == _raw(1):
            assert flags == [r"\Seen", r"\Flagged"] and msg_time.year == 2025
        else:
            assert not flags and msg_time is None
        rows.append(raw)

    def select(self, name, readonly):
        assert name in folders and readonly
        return {"uidvalidity": 14, "uidnext": len(rows)+1, "exists": len(rows)}

    monkeypatch.setattr(ImapConnection, "_tls", lambda self: {"verify": True})
    monkeypatch.setattr(ImapConnection, "__enter__", lambda self: self)
    monkeypatch.setattr(ImapConnection, "__exit__", lambda *args: None)
    monkeypatch.setattr(ImapConnection, "folder_exists", lambda self, name: name in folders)
    monkeypatch.setattr(ImapConnection, "ensure_folder", lambda self, name: folders.add(name))
    monkeypatch.setattr(ImapConnection, "append", append)
    monkeypatch.setattr(ImapConnection, "select", select)
    monkeypatch.setattr(ImapConnection, "search_all_uids", lambda self: list(range(1, len(rows)+1)))
    monkeypatch.setattr(ImapConnection, "fetch_messages",
                        lambda self, uids: ({"uid": uid, "raw": rows[uid-1], "flags": []} for uid in uids))
    plan = restore(*request)
    assert not folders and not rows
    services.db.execute("UPDATE accounts SET host='other.test' WHERE id=?", (acc.id,))
    with pytest.raises(ValidationError):
        restore(*request, snapshot=snap, apply=True, confirm=plan["confirm"])
    assert not folders and not rows
    plan = restore(*request)
    assert restore(*request, snapshot=snap, apply=True, confirm=plan["confirm"])["verified"]
    again = restore(*request)
    assert again["existing"] == 3 and not again["missing"] and len(rows) == 3
    monkeypatch.setattr(ImapConnection, "_tls", lambda self: {"verify": False})
    with pytest.raises(ValidationError):
        restore(*request)
