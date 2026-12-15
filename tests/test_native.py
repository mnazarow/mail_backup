"""Полные прогоны нативных снимков с подменой только транспорта и OAuth."""
from __future__ import annotations

import base64
import json
from xml.etree import ElementTree as ET

import pytest
from test_relink_retention import _account, _raw

from mailarchiver import webmail_dav
from mailarchiver.errors import StorageError, ValidationError
from mailarchiver.mailservers import store
from mailarchiver.mailservers.drivers import google, m365
from mailarchiver.mailservers.http import HttpClient, Response
from mailarchiver.models import AuthType
from mailarchiver.native import Archive, backup, cloud, ews, restore, sieve
from mailarchiver.native.__main__ import main


def response(data, status=200):
    if not isinstance(data, bytes):
        data = json.dumps(data).encode()
    return Response(status, {"content-length": str(len(data))}, data)


def cloud_account(svc, driver):
    sid = store.create_server(svc.db, type=driver, name="Native", settings={"tenant_id": "tenant"}, secrets={})
    return _account(svc, username="shared@example.test", server_id=sid, auth_type=AuthType.SERVER)


def test_graph_shared_mailbox_pages_delta_and_delete(services, monkeypatch, tmp_path):
    svc = services
    account = cloud_account(svc, "m365")
    graph = "https://graph.microsoft.com/v1.0"
    owner = "/users/shared%40example.test"
    root = owner + "/mailFolders"
    mode = "first"
    calls = []
    expired = False
    monkeypatch.setattr(m365.M365Driver, "token", lambda self: "FAKE")

    def request(self, method, path, *, params=None, headers, **kw):
        nonlocal expired
        assert self.host == "graph.microsoft.com" and headers["Authorization"] == "Bearer FAKE"
        assert not kw["log_body"] and method == "GET"
        calls.append(path)
        if path == root:
            assert params["includeHiddenFolders"] == "true"
            return response({"value": [{"id": "folder", "displayName": "Входящие", "childFolderCount": 1}],
                             "@odata.nextLink": graph + "/folders-page2"})
        if path == graph + "/folders-page2":
            return response({"value": []})
        if path == root + "/folder/childFolders":
            return response({"value": [{"id": "sub", "displayName": "Дочерняя", "childFolderCount": 0}]})
        assert headers["Prefer"] == 'IdType="ImmutableId"'
        if path == root + "/folder/messages/delta":
            return response({"value": [], "@odata.deltaLink": graph + "/folder-cursor"})
        if path == graph + "/folder-cursor":
            return response({"value": [], "@odata.deltaLink": path})
        if path == root + "/sub/messages/delta":
            return response({"value": [{"id": "one"}], "@odata.nextLink": graph + "/p2"})
        if path == graph + "/p2":
            return response({"value": [{"id": "two"}], "@odata.deltaLink": graph + "/sub-cursor"})
        if path == graph + "/sub-cursor":
            if mode == "expired" and not expired:
                expired = True
                return response({}, 410)
            if mode == "bad-link":
                return response({"value": [], "@odata.nextLink": "https://untrusted.test/collect"})
            if mode == "loop":
                return response({"value": [], "@odata.nextLink": path})
            if mode != "new":
                return response({"value": [], "@odata.deltaLink": path})
            return response({"value": [{"id": "one", "@removed": {"reason": "deleted"}}],
                             "@odata.deltaLink": graph + "/next"})
        if path == graph + "/next":
            return response({"value": [], "@odata.deltaLink": path})
        if path == owner + "/messages/one":
            return response({}, 404)
        if path == owner + "/messages/one/$value":
            return response(_raw(1))
        assert path == owner + "/messages/two/$value"
        return response(_raw(2))

    monkeypatch.setattr(HttpClient, "request", request)
    archive = Archive(svc, account.id, "graph")
    first = backup(svc, account.id, "graph")
    assert first["fetched"] == first["items"] == 2
    assert archive.load()["items"]["one"]["folders"] == ["Входящие", "Дочерняя"]
    assert archive.load()["layout"] == [["Входящие"], ["Входящие", "Дочерняя"]]
    for mode in ("bad-link", "loop"):
        with pytest.raises(ValidationError):
            backup(svc, account.id, "graph")
        assert archive.snapshots() == [first["snapshot"]]
    mode = "expired"
    assert backup(svc, account.id, "graph")["fetched"] == 2 and expired
    mode = "new"
    second = backup(svc, account.id, "graph")
    assert second["items"] == 1 and second["fetched"] == 0
    assert archive.load()["items"].keys() == {"two"}
    archive.verify(first["snapshot"], to=tmp_path / "output")
    assert (tmp_path / "output" / "000000001.eml").read_bytes() == _raw(1)
    assert json.loads((tmp_path / "output" / "manifest.json").read_bytes())["layout"] == archive.load()["layout"]
    assert all(b"shared@example" not in p.read_bytes() and b"sub-cursor" not in p.read_bytes()
               for p in archive.root.rglob("*") if p.is_file())
    assert not svc.db.get_meta(f"backup_complete_v2_at:{account.id}")


def test_gmail_changes_expired_history_atomic_publication_and_cli(services, monkeypatch, capsys, tmp_path):
    svc = services
    acc = cloud_account(svc, "google")
    requests = []
    mode = "first"

    def token(self, sub, scope):
        assert scope == cloud.GMAIL_SCOPE and sub == acc.username
        return "FAKE"

    def request(self, method, path, *, params=None, headers, **kw):
        assert self.host == "gmail.googleapis.com" and headers["Authorization"] == "Bearer FAKE"
        assert method == "GET"
        requests.append(path)
        if path == "/users/me/profile":
            return response({"historyId": "2" if mode == "first" else "12", "messagesTotal": 2})
        if path == "/users/me/labels":
            return response({"labels": [{"id": "tag", "name": "Проекты", "type": "user"},
                                        {"id": "empty", "name": "Проекты/Пусто", "type": "user"}]})
        if path == "/users/me/messages":
            assert params["includeSpamTrash"] == "true"
            if params["pageToken"] is None:
                return response({"messages": [{"id": "10"}], "nextPageToken": "page2"})
            assert params["pageToken"] == "page2"
            return response({"messages": [{"id": "11"}]})
        if path == "/users/me/history":
            if mode == "expired":
                assert params["startHistoryId"] == "7"
                return response({}, 404)
            assert params["startHistoryId"] == "2"
            if not params["pageToken"]:
                return response({"history": [{"messagesAdded": [{"message": {"id": "12"}}]}],
                                 "nextPageToken": "p2", "historyId": "7"})
            return response({"history": [{"messagesDeleted": [{"message": {"id": "10"}}]},
                                         {"labelsAdded": [{"message": {"id": "11"}}]}], "historyId": "7"})
        assert params == {"format": "raw"}
        mid = path.split("/")[-1]
        raw = base64.urlsafe_b64encode(_raw(int(mid))).decode().rstrip("=")
        return response({"id": mid, "threadId": "thread", "labelIds": ["INBOX", "tag"],
                         "raw": "!" if mode == "broken" and mid == "11" else raw})

    monkeypatch.setattr(google.GoogleDriver, "token", token)
    monkeypatch.setattr(HttpClient, "request", request)
    archive = Archive(svc, acc.id, "gmail")
    first = backup(svc, acc.id, "gmail")
    assert first["items"] == 2 and requests[0] == "/users/me/profile"
    mode = "broken"
    with pytest.raises(ValidationError):
        backup(svc, acc.id, "gmail")
    assert archive.load()["state"]["historyId"] == "2" and len(archive.snapshots()) == 1
    mode = "success"
    assert backup(svc, acc.id, "gmail")["fetched"] == 2
    doc = archive.load()
    assert set(doc["items"]) == {"11", "12"}
    assert doc["items"]["11"]["metadata"]["labelIds"] == ["INBOX", "tag"]
    assert doc["items"]["11"]["labels"] == ["INBOX", "Проекты"]
    assert doc["layout"] == [["Проекты"], ["Проекты", "Пусто"]]
    mode = "expired"
    assert backup(svc, acc.id, "gmail")["fetched"] == 2
    assert set(archive.load()["items"]) == {"10", "11"}
    # Проверить отдельную точку входа CLI с теми же временными данными.
    args = ["--account", str(acc.id)]
    assert main(args + ["list", "gmail"]) == 0
    assert first["snapshot"] in json.loads(capsys.readouterr().out)["snapshots"]
    out = tmp_path / "emails"
    assert main(args + ["export", "gmail", "--snapshot", first["snapshot"], "--to", str(out)]) == 0
    assert (out / "000000001.eml").read_bytes() == _raw(10)
    assert main(args + ["export", "gmail", "--to", str(out)]) == 1
    assert main(args + ["verify", "gmail", "--snapshot", "../bad"]) == 1
    assert main(args + ["verify", "gmail"]) == 0
    path = archive._object(doc["items"]["11"]["sha256"])
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(StorageError):
        archive.verify()
    assert main(args + ["verify", "gmail"]) == 1


def test_exchange_on_premises_pages_change_key_and_fault(services, monkeypatch):
    svc = services
    acc = _account(svc, host="exchange.example.test")
    failure = False

    def request(self, method, path, *, headers, data, **kwargs):
        assert path == "/EWS/Exchange.asmx" and method == "POST" and self.host == acc.host
        assert headers["Authorization"].startswith("Basic ")
        operation = ET.fromstring(data).find("s:Body/*", ews.NS)
        action = operation.tag.split("}")[-1]
        if action == "FindFolder":
            result = ('<m:RootFolder TotalItemsInView="1" IncludesLastItemInRange="true"><t:Folders>'
                      '<t:Folder><t:FolderId Id="inbox"/><t:DisplayName>Inbox</t:DisplayName></t:Folder>'
                      '</t:Folders></m:RootFolder>')
        elif action == "FindItem":
            offset = operation.find("m:IndexedPageItemView", ews.NS).get("Offset")
            last = "false" if offset == "0" else "true"
            result = (f'<m:RootFolder TotalItemsInView="2" IncludesLastItemInRange="{last}" IndexedPagingOffset="1">'
                      f'<t:Items><t:Message><t:ItemId Id="{offset}" ChangeKey="v1"/></t:Message></t:Items>'
                      '</m:RootFolder>')
        else:
            assert action == "GetItem" and b"<t:IncludeMimeContent>true" in data
            mid = operation.find(".//t:ItemId", ews.NS).get("Id")
            mime = base64.b64encode(_raw(int(mid))).decode()
            result = (f'<m:Items><t:Message><t:ItemId Id="{mid}" ChangeKey="v1"/>'
                      f'<t:MimeContent>{mime}</t:MimeContent></t:Message></m:Items>')
        code = "ErrorAccessDenied" if failure else "NoError"
        ns = " ".join(f'xmlns:{k}="{v}"' for k, v in ews.NS.items())
        return response((f'<s:Envelope {ns}><s:Body><m:{action}Response><m:ResponseMessages>'
                         f'<m:{action}ResponseMessage ResponseClass="Success"><m:ResponseCode>{code}</m:ResponseCode>'
                         f'{result}</m:{action}ResponseMessage></m:ResponseMessages>'
                         f'</m:{action}Response></s:Body></s:Envelope>').encode())

    monkeypatch.setattr(HttpClient, "request", request)
    assert backup(svc, acc.id, "ews")["fetched"] == 2
    assert backup(svc, acc.id, "ews")["fetched"] == 0
    assert backup(svc, acc.id, "ews", full=True)["fetched"] == 2
    failure = True
    with pytest.raises(ValidationError):
        backup(svc, acc.id, "ews")
    assert len(Archive(svc, acc.id, "ews").snapshots()) == 3


@pytest.mark.parametrize("provider,setting,marker", [
    ("caldav", "calendar", "VCALENDAR"), ("carddav", "addressbook", "VCARD")])
def test_dav_read_all_and_create_missing_only(services, monkeypatch, provider, setting, marker):
    svc = services
    acc = _account(svc)
    root = "https://dav.example.test/"
    collection = root + "collection/"
    webmail_dav._store(svc, acc, url=root, **{setting: collection})
    href = "/collection/object"
    raw = f"BEGIN:{marker}\r\nVERSION:3.0\r\nEND:{marker}\r\n".encode()
    state = {collection + "object": raw}
    calls = []

    def request(self, method, path, *, headers, **kw):
        assert self.host == "dav.example.test" and headers["Authorization"].startswith("Basic ")
        calls.append(method)
        if method == "PROPFIND":
            assert headers["Depth"] == "1" and path == collection
            xml = (f'<d:multistatus xmlns:d="DAV:" xmlns:p="urn:ietf:params:xml:ns:{provider}">'
                   '<d:response><d:href>/collection/</d:href><d:propstat><d:prop><d:resourcetype>'
                   f'<d:collection/><p:{setting}/></d:resourcetype></d:prop>'
                   '<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>'
                   f'<d:response><d:href>{href}</d:href><d:propstat><d:prop><d:resourcetype/>'
                   '<d:getetag>"v1"</d:getetag></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>'
                   '</d:response></d:multistatus>')
            return response(xml.encode(), 207)
        assert path == collection + "object"
        if method == "PUT":
            assert path not in state and headers["If-None-Match"] == "*"
            state[path] = kw["data"]
            return response(b"", 201)
        assert method == "GET"
        return response(state[path]) if path in state else response(b"", 404)

    monkeypatch.setattr(HttpClient, "request", request)
    assert backup(svc, acc.id, provider)["fetched"] == 1
    assert backup(svc, acc.id, provider)["fetched"] == 0
    assert calls == ["PROPFIND", "GET", "PROPFIND", "PROPFIND", "PROPFIND"]
    state.clear()
    assert restore(svc, acc.id, provider)["missing"] == 1 and not state
    with pytest.raises(ValidationError):
        restore(svc, acc.id, provider, apply=True, item_id=collection + "missing")
    assert restore(svc, acc.id, provider, apply=True, item_id=collection + "object")["written"] == 1
    assert state == {collection + "object": raw}
    state[collection + "object"] = b"new"
    assert restore(svc, acc.id, provider, apply=True)["conflicts"] == 1
    assert state[collection + "object"] == b"new"
    for href in ("https://external.test/stolen", "/collection/%2e%2e", "/another/folder"):
        with pytest.raises(ValidationError):
            backup(svc, acc.id, provider)
    webmail_dav._store(svc, acc, **{setting: root + "other/"})
    with pytest.raises(ValidationError):
        restore(svc, acc.id, provider, apply=True)
    assert calls.count("PUT") == 1


def test_sieve_literal_with_quotes_and_broken_response():
    class Wire:
        def __init__(self, data):
            self.data = data

        def recv(self, count):
            part, self.data = self.data[:3], self.data[3:]
            return part

        def sendall(self, data):
            assert data == b'GETSCRIPT "rules"\r\n'

    client = sieve.Client.__new__(sieve.Client)
    script = b'fileinto "test";\r\n# \\ \\"\r\nOK\r\n'
    client.buf = b""
    client.sock = Wire(b"{%d}\r\n" % len(script) + script + b"\r\nOK\r\n")
    assert client.get("rules") == script
    client.sock = Wire(b'{200}\r\nshort')
    with pytest.raises(ValidationError):
        client.get("rules")
    with pytest.raises(ValidationError):
        client.get('bad\r\nLOGOUT')


def test_sieve_restore_preserves_others_and_requires_explicit_activation(services, monkeypatch):
    svc = services
    acc = _account(svc)
    script = b'fileinto "Inbox";\r\n'
    current = {"rules": script, "empty": b""}
    active = ["rules"]

    class FakeClient(sieve.Client):
        def __init__(self, host, port, security):
            self.caps = {"VERSION": "1.0"}
            assert host == acc.host and port == 4190 and security == "starttls"

        def login(self, user, password):
            assert user == acc.username and password == acc.password

        def close(self):
            pass

        def _cmd(self, command, literal=None):
            import shlex

            op, *args = shlex.split(command)
            if op == "LISTSCRIPTS":
                return [(f'"{name}"' + (" ACTIVE" if name in active else "")).encode() for name in current], ""
            if op == "GETSCRIPT":
                raw = current[args[0]]
                return [b'"' + raw.replace(b'"', b'\\"') + b'"'], ""
            if op == "PUTSCRIPT":
                assert args[0] not in current
                current[args[0]] = literal
            elif op == "RENAMESCRIPT":
                assert args[1] not in current
                current[args[1]] = current.pop(args[0])
            elif op == "SETACTIVE":
                active[:] = args
            else:
                raise AssertionError(command)
            return [], ""

    monkeypatch.setattr(sieve, "Client", FakeClient)
    assert backup(svc, acc.id, "sieve")["items"] == 2
    current.clear()
    current["new"] = b"keep;"
    active[:] = ["new"]
    assert restore(svc, acc.id, "sieve")["missing"] == 2 and list(current) == ["new"]
    assert restore(svc, acc.id, "sieve", item_id="empty", apply=True)["written"] == 1
    assert active == ["new"] and current == {"new": b"keep;", "empty": b""}
    assert restore(svc, acc.id, "sieve", apply=True)["written"] == 1
    assert active == ["new"] and current == {"new": b"keep;", "rules": script, "empty": b""}
    assert restore(svc, acc.id, "sieve", apply=True, activate=True)["activated"]
    assert active == ["rules"]
    current["rules"] = b"new rules"
    active[:] = ["new"]
    result = restore(svc, acc.id, "sieve", apply=True, activate=True)
    assert not result["activated"] and result["conflicts"] == 1 and active == ["new"]


def test_wrong_driver_and_broken_payload_do_not_publish(services, monkeypatch):
    svc = services
    acc = cloud_account(svc, "m365")
    with pytest.raises(ValidationError):
        backup(svc, acc.id, "gmail")
    with pytest.raises(ValidationError):
        restore(svc, acc.id, "graph", apply=True)
    monkeypatch.setattr(m365.M365Driver, "token", lambda self: "FAKE")
    monkeypatch.setattr(HttpClient, "request", lambda *a, **kw: Response(200, {"content-length": "50"}, b"{}"))
    with pytest.raises(ValidationError):
        backup(svc, acc.id, "graph")
    assert not Archive(svc, acc.id, "graph").snapshots()


def test_queued_backup_cancellation_and_source_change(services, monkeypatch):
    from mailarchiver import recovery
    from mailarchiver.errors import JobCancelled
    from mailarchiver.models import JobType
    from mailarchiver.queue.jobs import HANDLERS, JobContext

    svc = services
    acc = cloud_account(svc, "google")
    archive = Archive(svc, acc.id, "gmail")
    calls = []
    monkeypatch.setattr(google.GoogleDriver, "token", lambda *_: "FAKE")

    def request(self, method, path, **kw):
        calls.append(path)
        if path == "/users/me/profile":
            return response({"historyId": "42", "messagesTotal": 1})
        if path == "/users/me/messages":
            return response({"messages": [{"id": "one"}]})
        if path == "/users/me/messages/one":
            return response({"id": "one", "raw": base64.urlsafe_b64encode(_raw(1)).decode()})
        assert path == "/users/me/labels"
        return response({"labels": []})

    monkeypatch.setattr(HttpClient, "request", request)
    svc.cfg.data["history"]["native"] = [f"{acc.id}:gmail"]
    [jid] = recovery.schedule(svc)
    row = svc.db.get_job(jid)
    assert row["type"] == JobType.NATIVE
    ctx = JobContext(svc, jid, row["type"], acc.id, json.loads(row["params"]))
    with monkeypatch.context() as patch:
        patch.setattr(ctx, "is_cancelled", lambda: len(calls) >= 3)
        with pytest.raises(JobCancelled):
            HANDLERS[JobType.NATIVE](ctx)
    assert len(calls) == 3 and not archive.snapshots()
    result = HANDLERS[JobType.NATIVE](ctx)
    assert result["items"] == 1 and result["snapshot"] == archive.snapshots()[0]
    svc.db.execute("UPDATE accounts SET username=? WHERE id=?", ("renamed@example.test", acc.id))
    with pytest.raises(ValidationError):
        HANDLERS[JobType.NATIVE](ctx)
    assert len(archive.snapshots()) == 1


def test_corrupt_unchanged_object_blocks_publication_and_restore(services, monkeypatch):
    from mailarchiver.native.archive import digest, encode

    svc = services
    acc = _account(svc)
    root = "https://dav.example.test/"
    webmail_dav._store(svc, acc, url=root, addressbook=root + "book/")
    archive = Archive(svc, acc.id, "carddav")
    item = archive.put(b"BEGIN:VCARD\r\nEND:VCARD", etag='"same"')
    source = digest(encode([root + "book/", acc.username, acc.username]))
    first = archive.publish(source, {"key": item}, {}, None)
    path = archive._object(item["sha256"])
    path.write_bytes(b"truncated")
    with pytest.raises(StorageError):
        archive.publish(source, {"key": item}, {}, first["snapshot"])
    assert archive.snapshots() == [first["snapshot"]]
    monkeypatch.setattr(HttpClient, "request", lambda *a, **kw: pytest.fail("Не должно быть обращения к DAV"))
    with pytest.raises(StorageError):
        restore(svc, acc.id, "carddav", apply=True)


@pytest.mark.parametrize("status,retryable", [(429, True), (503, True), (403, False)])
def test_http_error_has_no_response_body_in_queue(services, monkeypatch, status, retryable):
    from mailarchiver.errors import MailArchiverError

    svc = services
    acc = cloud_account(svc, "m365")
    monkeypatch.setattr(m365.M365Driver, "token", lambda *_: "FAKE")
    monkeypatch.setattr(HttpClient, "request", lambda *a, **kw: response(b"private-mail-content", status))
    with pytest.raises(MailArchiverError) as err:
        backup(svc, acc.id, "graph")
    assert err.value.retryable is retryable
    assert "private-mail-content" not in str(err.value) and str(status) in str(err.value)


def _acl_wire(monkeypatch):
    from imapclient import IMAPClient

    from mailarchiver.native import acl

    class ReadOnly:
        def __init__(self):
            self.calls = []
            self.folders = [((), b"/", "INBOX"), ((b"\\Noselect",), b"/", "Shared"),
                            ((), b"/", "Shared/Отдел продаж")]
            self.caps = [b"IMAP4REV1", b"ACL", b"RIGHTS=texk"]
            self.reply = ("OK", [b'"INBOX" owner lrswipkxte01a "anyone" "" 001 lr NIL s'])

        def getacl(self, name):
            self.calls.append(name)
            if name == b'"INBOX"':
                return self.reply
            # Литерал с пробелом, отрицательная запись и числовое расширение.
            return "OK", [(name + b" {10}", b"sales team"), b' lr "-auditor" w1']

    wire = ReadOnly()
    client = IMAPClient.__new__(IMAPClient)
    client.folder_encode = True
    client._imap = wire
    client.capabilities = lambda: wire.caps
    client.list_folders = lambda: wire.folders
    monkeypatch.setattr(acl.ImapConnection, "connect", lambda self: setattr(self, "client", client))
    monkeypatch.setattr(acl.ImapConnection, "close", lambda self, **kw: None)
    return wire


def test_acl_snapshot_and_export_preserve_all_rights_without_write_access(services, monkeypatch, tmp_path):
    svc = services
    acc = _account(svc)
    wire = _acl_wire(monkeypatch)
    archive = Archive(svc, acc.id, "acl")
    first = backup(svc, acc.id, "acl")
    assert first["items"] == 2 and len(wire.calls) == 2
    assert wire.calls[1].startswith(b'"Shared/&') and wire.calls[1].endswith(b'"')
    items = archive.load()["items"]
    assert set(items) == {"INBOX", "Shared/Отдел продаж"}
    raw = archive.read(items["Shared/Отдел продаж"])
    assert json.loads(raw)["entries"] == [{"identifier": "sales team", "rights": "lr"},
                                          {"identifier": "-auditor", "rights": "w1"}]
    assert b"sales team" not in archive._object(items["Shared/Отдел продаж"]["sha256"]).read_bytes()
    wire.reply = "OK", [b"INBOX"]
    assert backup(svc, acc.id, "acl")["items"] == 2
    assert json.loads(archive.read(archive.load()["items"]["INBOX"]))["entries"] == []
    out = tmp_path / "acl"
    archive.verify(first["snapshot"], to=out)
    saved = json.loads((out / "000000001.json").read_bytes())
    assert saved["folder"] == "INBOX" and saved["capabilities"] == ["RIGHTS=texk"]
    assert saved["entries"] == [{"identifier": "owner", "rights": "lrswipkxte01a"},
                                {"identifier": "anyone", "rights": ""},
                                {"identifier": "001", "rights": "lr"}, {"identifier": "NIL", "rights": "s"}]
    with pytest.raises(ValidationError):
        restore(svc, acc.id, "acl", apply=True)
    assert len(wire.calls) == 4 and len(archive.snapshots()) == 2


@pytest.mark.parametrize("failure", ["denied", "wrong-mailbox", "truncated", "bad-literal", "unsupported",
                                     "empty-list", "bad-rights", "bad-name", "tls"])
def test_acl_incomplete_response_preserves_last_snapshot(services, monkeypatch, failure):
    svc = services
    acc = _account(svc)
    wire = _acl_wire(monkeypatch)
    first = backup(svc, acc.id, "acl")
    if failure == "denied":
        wire.reply = "NO", [b"permission denied to private-person"]
    elif failure == "wrong-mailbox":
        wire.reply = "OK", [b"Other user lr"]
    elif failure == "truncated":
        wire.reply = "OK", [b"INBOX user"]
    elif failure == "bad-literal":
        wire.reply = "OK", [(b"INBOX {20}", b"short"), b" lr"]
    elif failure == "unsupported":
        wire.caps = [b"IMAP4REV1"]
    elif failure == "empty-list":
        wire.folders = []
    elif failure == "bad-rights":
        wire.reply = "OK", [b"INBOX user ??"]
    elif failure == "bad-name":
        wire.folders = [((), b"/", "bad\r\nname")]
    elif failure == "tls":
        svc.set_rt("security", "imap_ssl_verify", False)
    with pytest.raises(ValidationError) as failure_info:
        backup(svc, acc.id, "acl")
    assert "private-person" not in str(failure_info.value)
    assert Archive(svc, acc.id, "acl").snapshots() == [first["snapshot"]]
