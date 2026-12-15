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
    state = {"messages": [], "labels": [], "flags": [], "error": "", "posts": []}
    monkeypatch.setattr(GoogleDriver, "token", lambda self, sub, scope: scope)

    def request(self, method, path, *, params=None, headers, **kw):
        assert not kw["log_body"] and kw["log_url"] == "[native]"
        scope = headers["Authorization"].removeprefix("Bearer ")
        rows = state["messages"]
        if method == "POST":
            state["posts"].append(path)
            body = kw["json_body"]
            if path == "/users/me/labels":
                assert scope == LABELS and not kw["idempotent"]
                assert body["name"] not in [label["name"] for label in state["labels"]]
                state["labels"].append(dict(name=body["name"], type="user", id=f'l{len(state["labels"])+1}'))
                return response(state["labels"][-1])
            assert path == "/users/me/messages" and scope == INSERT
            assert params == {"internalDateSource": "dateHeader"} and not kw["idempotent"]
            assert body["labelIds"][0] == "l1"
            assert not set(body["labelIds"]).intersection({"TRASH", "SPAM", "INBOX", "DRAFT"})
            if state["error"] == "before":
                raise OSError("disconnected")
            rows.append(base64.urlsafe_b64decode(body["raw"]))
            state["flags"].append(body["labelIds"])
            if state["error"] == "after":
                raise OSError("disconnected")
            if state["error"] == "rewrite":
                rows[-1] += b" extra"
            return response({"id": str(len(rows)-1)})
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
        return response({"id": mid, "raw": base64.urlsafe_b64encode(rows[int(mid)]).decode(),
                         "labelIds": state["flags"][int(mid)]})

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
    saved_flags = []
    folders = set()

    def append(self, name, raw, flags, msg_time):
        assert name in folders and name == "MailArchiver-graph-" + snap
        if raw == _raw(1):
            assert flags == [r"\Seen", r"\Flagged"] and msg_time.year == 2025
        else:
            assert not flags and msg_time is None
        rows.append(raw)
        saved_flags.append(flags)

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
                        lambda self, uids: ({"uid": uid, "raw": rows[uid-1], "flags": saved_flags[uid-1]}
                                            for uid in uids))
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


def _apply(request, snap, **options):
    plan = restore(*request, snapshot=snap, **options)
    return restore(*request, snapshot=snap, confirm=plan["confirm"], apply=True, **options)


@pytest.mark.parametrize("first,second", [("x", "other"), ("other", "x")])
@pytest.mark.parametrize("interrupt", [False, True])
def test_repeated_mime_has_independent_keys_and_survives_disconnect(services, gmail, first, second, interrupt):
    aid, snap, state = gmail
    request = (services, aid, "gmail")
    if interrupt:
        state["error"] = "after"
        with pytest.raises(OSError):
            _apply(request, snap, item_id=first)
        state["error"] = ""
    else:
        assert _apply(request, snap, item_id=first)["written"] == 1
    assert restore(*request, item_id=first)["existing"] == 1
    plan = restore(*request, item_id=second)
    assert not plan["existing"] and not plan["conflicts"] and plan["missing"] == 1
    assert _apply(request, snap, item_id=second)["written"] == 1
    assert _apply(request, snap, item_id=first)["written"] == 0
    assert _apply(request, snap, item_id=second)["written"] == 0
    assert state["messages"] == [_raw(1)] * 2
    assert state["flags"] == [["l1", "UNREAD", "STARRED"]] * 2
    # Удалён последний, идентификатор первой копии сохранился.
    state["messages"].pop()
    state["flags"].pop()
    assert restore(*request, item_id=second)["missing"] == 1
    assert restore(*request, item_id=first)["existing"] == 1


def test_unknown_legacy_partial_copy_does_not_hide_missing_item(services, gmail):
    aid, snap, state = gmail
    request = (services, aid, "gmail")
    root = restore(*request)["destination"]
    state["labels"].append(dict(id="l1", type="user", name=root))
    state["messages"].append(_raw(1))
    state["flags"].append(["l1", "UNREAD", "STARRED"])
    for key in ("x", "other"):
        plan = restore(*request, item_id=key)
        assert not plan["existing"] and plan["conflicts"] == 1
        with pytest.raises(ValidationError):
            _apply(request, snap, item_id=key)
    assert not state["posts"]


def test_gmail_tree_empty_labels_isolated_and_selective(services, gmail):
    aid, old, state = gmail
    request = (services, aid, "gmail")
    archive = Archive(*request)
    source = archive.load()["source"]
    archive.layout = [["Пусто"], ["Проекты", "Договоры"]]
    snap = archive.publish(source, {
        "x": archive.put(_raw(1), metadata={"labelIds": ["UNREAD", "tag", "TRASH", "SPAM"]},
                         labels=["UNREAD", "Проекты/Договоры", "TRASH", "SPAM"]),
        "other": archive.put(_raw(1), metadata={"labelIds": ["STARRED"]}, labels=["STARRED"]),
    }, {}, old)["snapshot"]
    flat = restore(*request, item_id="x")
    with pytest.raises(ValidationError):
        restore(*request, snapshot=snap, item_id="x", structure=True, confirm=flat["confirm"], apply=True)
    assert not state["posts"]
    first = _apply(request, snap, item_id="x", structure=True)
    root = first["destination"]
    assert root == flat["destination"] + "-tree" and first["missing_folders"] == 5
    names = {x["name"]: x["id"] for x in state["labels"]}
    assert set(names) == {root, root + "/Проекты", root + "/Проекты/Договоры", root + "/TRASH", root + "/SPAM"}
    assert state["flags"] == [[names[root], names[root + "/Проекты/Договоры"],
                               names[root + "/TRASH"], names[root + "/SPAM"], "UNREAD"]]
    assert _apply(request, snap, structure=True)["written"] == 1
    assert root + "/Пусто" in {x["name"] for x in state["labels"]}
    assert state["flags"][1] == ["l1", "STARRED"]
    assert _apply(request, snap, structure=True)["written"] == 0
    state["flags"][0].remove("UNREAD")
    assert restore(*request, structure=True)["conflicts"]
    with pytest.raises(ValidationError):
        _apply(request, snap, structure=True)


def test_gmail_swapped_flags_do_not_switch_item_identity(services, gmail):
    aid, old, state = gmail
    request = (services, aid, "gmail")
    archive = Archive(*request)
    items = {name: archive.put(_raw(1), metadata={"labelIds": [name]}) for name in ("UNREAD", "STARRED")}
    snap = archive.publish(archive.load()["source"], items, {}, old)["snapshot"]
    assert _apply(request, snap)["written"] == 2
    state["flags"].reverse()
    for key in items:
        plan = restore(*request, item_id=key)
        assert plan["conflicts"] and not plan["existing"]
        with pytest.raises(ValidationError):
            _apply(request, snap, item_id=key)


@pytest.mark.parametrize("bad", [[["A"], ["a"]], [["a"], ["a"]], [[".."]], [["a/b"]], [["a\n"]], [[""]]])
def test_unsafe_structure_rejected_before_writes(services, gmail, bad):
    aid, old, state = gmail
    request = (services, aid, "gmail")
    archive = Archive(*request)
    archive.layout = bad
    archive.publish(archive.load()["source"], {}, {}, old)
    with pytest.raises(ValidationError):
        restore(*request, structure=True)
    assert not state["posts"]


def test_graph_tree_sparse_uid_recreation_and_draft(services, monkeypatch):
    from types import SimpleNamespace

    from mailarchiver.native import acl

    acc, old = snapshot(services, "graph")
    request = (services, acc.id, "graph")
    archive = Archive(*request)
    archive.layout = [["Дела"], ["Дела", "Почта"], ["Пусто"]]
    items = {key: archive.put(_raw(1), metadata={"isDraft": True, "isRead": True}, folders=["Дела", "Почта"])
             for key in ("x", "other")}
    snap = archive.publish(archive.load()["source"], items, {}, old)["snapshot"]

    class Imap:
        rows = {}
        delimiter = "."
        validity = 12
        bad_folder_names = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def list_folders(self):
            return [SimpleNamespace(name="INBOX", delimiter=".")]

        def select(self, name, readonly=True):
            assert readonly
            self.folder = name
            rows = self.rows[name]
            return {"uidvalidity": self.validity, "uidnext": max(rows, default=0) + 1, "exists": len(rows)}

        def folder_exists(self, name):
            return name in self.rows

        def ensure_folder(self, name):
            assert name not in self.rows
            self.rows[name] = {}

        def append(self, name, raw, flags, msg_time):
            assert name.endswith(".Дела.Почта") and flags == [r"\Seen", r"\Draft"]
            rows = self.rows[name]
            uid = max(rows, default=0) + 5
            rows[uid] = dict(uid=uid, raw=raw, flags=[flag.lower() for flag in flags])

        def search_uids(self, info):
            return list(self.rows[self.folder])

        def fetch_messages(self, uids):
            return [self.rows[self.folder][uid] for uid in uids]

    imap = Imap()
    monkeypatch.setattr(acl, "connection", lambda svc, acc: (imap, []))
    first = _apply(request, snap, item_id="x", structure=True)
    root = first["destination"]
    assert list(imap.rows) == [root, root + ".Дела", root + ".Дела.Почта"]
    plan = restore(*request, structure=True)
    assert plan["missing_folders"] == 1 and plan["missing"] == plan["existing"] == 1
    imap.validity += 1
    with pytest.raises(ValidationError, match="Расчёт"):
        restore(*request, snapshot=snap, apply=True, confirm=plan["confirm"], structure=True)
    assert restore(*request, item_id="x", structure=True)["conflicts"]
    imap.validity -= 1
    assert _apply(request, snap, item_id="other", structure=True)["written"] == 1
    assert _apply(request, snap, structure=True)["verified"]
    assert imap.rows[root + ".Пусто"] == {}
    assert set(imap.rows[root + ".Дела.Почта"]) == {5, 10}
    assert not restore(*request, structure=True)["missing"]


def test_pending_legacy_and_ambiguous_instances(services):
    import json
    from mailarchiver.native.mail_copies import Copies, source_id

    db = services.db
    hashes = {"first": "mime", "second": "mime"}
    signs = {"first": "unread", "second": "read"}
    marker = "native-restore-v1:1:target"
    db.set_meta(marker, json.dumps({"hash": "mime", "key": source_id("first"), "count": 2}))
    pending = Copies(db, 1, "target", hashes, signs, {"1": "read"})
    assert pending.retry == "first" and pending.recovered is None
    done = Copies(db, 1, "target", hashes, signs, {"1": "read", "2": "unread"})
    assert done.retry is None and done.present == {"first", "second"}
    db.set_meta(marker, json.dumps({"hash": "unread", "key": source_id("first"), "before": []}))
    unknown = Copies(db, 1, "target", hashes, signs, {"1": "unread", "2": "unread"})
    assert unknown.conflicts and not unknown.recovered and not unknown.retry
