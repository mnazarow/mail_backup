"""Неполный ответ хранилища не разрешает ротацию предыдущего поколения."""
from __future__ import annotations

import io
from pathlib import Path

import pytest

from mailarchiver.errors import JobCancelled, ReplicaError
from mailarchiver.replica import s3
from mailarchiver.replica.targets import RsyncTarget


@pytest.fixture
def api(monkeypatch):
    """Все ответы приходят из памяти."""
    client = s3.S3Client(s3.S3Config("https://store.invalid", "archive", "testing", "testing"))
    monkeypatch.setattr(s3.time, "sleep", lambda _: None)
    yield client
    client.close()


def _responses(monkeypatch, api, bodies):
    replies = iter(bodies)
    monkeypatch.setattr(api, "_call", lambda *a, **kw: (200, {}, next(replies)))


_PAGE = b"<ListBucketResult><IsTruncated>true</IsTruncated>"
_END = b"</ListBucketResult>"
_NEXT = b"<NextContinuationToken>abc</NextContinuationToken>"


@pytest.mark.parametrize("prefixes", [True, False])
@pytest.mark.parametrize("reply", [
    b"<Error/>", b"broken", b"<ListBucketResult/>", _PAGE + _END, _PAGE + _NEXT + _END
])
def test_incomplete_or_repeated_page(monkeypatch, api, prefixes, reply):
    _responses(monkeypatch, api, [_PAGE + _NEXT + _END, reply])
    with pytest.raises(ReplicaError):
        if prefixes:
            api.list_prefixes("archive/")
        else:
            list(api.list("archive/"))


@pytest.mark.parametrize("element", [
    "<Key>archive/item</Key><Size>invalid</Size>",
    "<Key>archive/item</Key><Size>-1</Size>",
    "<Key>other/item</Key><Size>1</Size>",
    "<Key>archive/item</Key>",
])
def test_untrusted_object_metadata(monkeypatch, api, element):
    _responses(monkeypatch, api, [b"<ListBucketResult><IsTruncated>false</IsTruncated><Contents>"
                                 + element.encode() + b"</Contents>" + _END])
    with pytest.raises(ReplicaError):
        list(api.list("archive/"))


def test_wrong_folder_prefix(monkeypatch, api):
    _responses(monkeypatch, api, [_PAGE + _NEXT + b"<CommonPrefixes><Prefix>wrong/</Prefix></CommonPrefixes>" + _END])
    with pytest.raises(ReplicaError):
        api.list_prefixes("archive/")


@pytest.mark.parametrize("reply", [
    b"", b"<Error/>", b"broken", b"<DeleteResult><Error/></DeleteResult>",
    b"<DeleteResult><Error><Key>different</Key></Error></DeleteResult>"
])
def test_delete_without_acknowledgement(api, monkeypatch, reply):
    _responses(monkeypatch, api, [reply])
    with pytest.raises(ReplicaError):
        api.delete_many(["one", "two"])


def test_partial_and_unsupported_batch_delete(api, monkeypatch):
    _responses(monkeypatch, api, [b"<DeleteResult><Error><Key>two</Key></Error></DeleteResult>"])
    assert api.delete_many(["one", "two"]) == ["two"]

    def unsupported(method, *args, **kwargs):
        if method == "POST":
            raise ReplicaError("MethodNotAllowed")
        if args[0] == "two":
            raise ReplicaError("denied")
        return 204, {}, b""
    monkeypatch.setattr(api, "_call", unsupported)
    assert api.delete_many(["one", "two"]) == ["two"]
    with pytest.raises(ReplicaError):
        monkeypatch.setattr(api, "_call", lambda *a, **kw: (_ for _ in ()).throw(ReplicaError("denied")))
        api.delete_many(["one"])


@pytest.mark.parametrize("fault", ["start", "missing_etag", "abort", "error", "invalid"])
def test_failed_multipart_aborts(api, monkeypatch, tmp_path, fault):
    source = tmp_path / "mail"
    source.write_bytes(b"abcde")
    calls = []

    def reply(method, *args, **kwargs):
        calls.append(method)
        if len(calls) == 1:
            return 200, {}, b"broken" if fault == "start" else b"<Start><UploadId>upload</UploadId></Start>"
        if method == "PUT":
            return 200, {} if fault == "missing_etag" else {"etag":"abc"}, b""
        if method == "DELETE" and fault == "abort":
            raise ReplicaError("connection dropped")
        return 200, {}, b"bad" if fault == "invalid" else b'<Error xmlns="dummy"><Code>Lost</Code></Error>'

    monkeypatch.setattr(api, "_call", reply)
    monkeypatch.setattr(s3, "PART_SIZE", 2)
    api.cfg.storage_class = "cold"
    with pytest.raises(ReplicaError):
        api.put_file("mail", str(source))
    assert calls[-1] == ("POST" if fault == "start" else "DELETE")


class Response(io.BytesIO):
    will_close = True

    def __init__(self, content, status, length):
        super().__init__(content)
        self.status = status
        self.length = length

    def getheader(self, name):
        return self.length


@pytest.mark.parametrize("fault", ["503", "403", "short", "invalid", "disconnect"])
def test_interrupted_fetch_preserves_destination(monkeypatch, api, tmp_path, fault):
    dest = tmp_path / "restore"
    dest.write_bytes(b"keep")
    calls = []

    def send(*args, **kwargs):
        calls.append(1)
        if fault == "disconnect":
            raise ConnectionResetError()
        status = int(fault) if fault in ("503", "403") else 200
        return Response(b"partial", status, "invalid" if fault == "invalid" else "80")

    monkeypatch.setattr(api, "_send", send)
    with pytest.raises(ReplicaError):
        api.get_to_file("mail", str(dest))
    assert dest.read_bytes() == b"keep" and not Path(str(dest) + ".part").exists()
    assert len(calls) == (1 if fault in ("403", "invalid") else s3.RETRIES + 1)


def test_short_network_failure_fails_after_retries(monkeypatch, api):
    def disconnected(*args, **kwargs):
        raise ConnectionResetError()
    monkeypatch.setattr(api, "_send", disconnected)
    with pytest.raises(ReplicaError) as failure:
        api.get_bytes("mail")
    assert failure.value.retryable


@pytest.mark.parametrize("status", [301, 403, 404])
def test_bad_bucket_response(api, monkeypatch, status):
    monkeypatch.setattr(api, "_call", lambda *a, **kw: (status, {}, b""))
    with pytest.raises(ReplicaError):
        api.head_bucket()


def test_rsync_unreadable_marker_is_not_empty(monkeypatch, tmp_path):
    target = RsyncTarget(str(tmp_path / "target"), local_ok=True)
    try:
        monkeypatch.setattr(target, "run", lambda *a, **kw: (23, "link_stat failed: Permission denied"))
        for probe in (target.read_marker, target.is_empty):
            with pytest.raises(ReplicaError):
                probe()
        with pytest.raises(ReplicaError):
            target.fetch_files(["../bad"], str(tmp_path))
        monkeypatch.setattr(target, "run", lambda *a, **kw: (-1, ""))
        with pytest.raises(JobCancelled):
            target.fetch_files(["mailboxes/item"], str(tmp_path))
    finally:
        target.close()


def test_disconnected_mount_replaced_by_empty_directory(tmp_path):
    from mailarchiver.replica.targets import DirTarget
    root = tmp_path / "drive"
    root.mkdir()
    target = DirTarget(str(root))
    target.write_marker({"app": "MailArchiver", "id": "test"})
    assert target.read_marker()["id"] == "test"
    root.rename(tmp_path / "offline")
    root.mkdir()
    with pytest.raises(ReplicaError):
        target.put("mailboxes/file", "unused")
    with pytest.raises(ReplicaError):
        target.delete(["mailboxes/file"])
    assert not list(root.iterdir())


@pytest.mark.parametrize("dest", ["", "relative", "user@host:relative"])
def test_invalid_rsync_target(dest):
    with pytest.raises(ReplicaError):
        RsyncTarget(dest)


def test_unavailable_rsync_or_ssh(monkeypatch):
    from mailarchiver.replica import targets
    monkeypatch.setattr(targets.shutil, "which", lambda name: None)
    with pytest.raises(ReplicaError):
        RsyncTarget.require_tools()
    monkeypatch.setattr(targets.shutil, "which", lambda name: name if name == "rsync" else None)
    with pytest.raises(ReplicaError):
        RsyncTarget.require_tools()


def test_lost_access_during_rsync(monkeypatch):
    target = RsyncTarget("me@host.invalid:/archive", ssh_port=1234, known_hosts="host list",
                         ssh_key_file="test key", bwlimit_kbps=200)
    args = target.base_args()
    assert "--bwlimit=200" in args and "-p 1234" in args[args.index("-e") + 1]
    try:
        monkeypatch.setattr(target, "run", lambda *a, **kw: (255, "Connection refused"))
        with pytest.raises(ReplicaError) as loss:
            target.write_marker({"app": "MailArchiver"})
        assert loss.value.retryable
        with pytest.raises(ReplicaError):
            target.put("file", "source")
    finally:
        target.close()


@pytest.mark.parametrize("field", ["endpoint", "bucket", "access_key", "secret_key"])
def test_incomplete_storage_settings(field):
    cfg = s3.S3Config("https://store.invalid", "archive", "testing", "testing")
    setattr(cfg, field, "")
    with pytest.raises(ReplicaError):
        s3.S3Client(cfg)
