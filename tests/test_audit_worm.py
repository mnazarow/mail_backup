"""Внешний журнал аудита. Имитатор версии S3 проверяет заголовки и отсутствие перезаписи."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from mailarchiver import audit_worm as worm
from mailarchiver.errors import StorageError, ValidationError
from mailarchiver.replica.s3 import _md5_b64


class S3:
    https = True
    cfg = SimpleNamespace(verify_ssl=True)

    def __init__(self):
        self.objects = {}
        self.fault = ""
        self.calls = []

    def close(self):
        pass

    def _call(self, method, name="", *, body=b"", query=None, extra_signed=None, **kw):
        self.calls.append(method)
        if kw.get("bucket_level"):
            assert method == "GET" and query["versions"] == ""
            root = ET.Element("ListVersionsResult", xmlns="http://s3.amazonaws.com/doc/2006-03-01/")
            ET.SubElement(root, "Prefix").text = query["prefix"]
            if self.fault == "delete":
                ET.SubElement(root, "DeleteMarker")
            if self.fault == "loop":
                ET.SubElement(root, "NextKeyMarker").text = "same"
                ET.SubElement(root, "NextVersionIdMarker").text = "same"
                ET.SubElement(root, "IsTruncated").text = "true"
                return 200, {}, ET.tostring(root)
            # Одна запись на страницу.
            keys = sorted(k for k in self.objects if k > query.get("key-marker", ""))
            if keys:
                key = keys[0]
                raw, headers = self.objects[key]
                ver = headers["x-amz-version-id"]
                for _ in range(2 if self.fault == "double" else 1):
                    obj = ET.SubElement(root, "Version")
                    for k, value in {"Key": key, "VersionId": ver, "IsLatest": "true", "Size": str(len(raw))}.items():
                        ET.SubElement(obj, k).text = value
                if len(keys) > 1:
                    ET.SubElement(root, "NextKeyMarker").text = key
                    ET.SubElement(root, "NextVersionIdMarker").text = ver
            ET.SubElement(root, "IsTruncated").text = str(len(keys) > 1).lower()
            return 200, {}, ET.tostring(root)
        if method == "PUT":
            assert extra_signed["content-md5"] == _md5_b64(body)
            if query:
                old = self.objects[name][1]
                assert query == {"retention": "", "versionId": old["x-amz-version-id"]}
                root = ET.fromstring(body)
                assert root.findtext("{*}Mode") == "COMPLIANCE"
                old["x-amz-object-lock-retain-until-date"] = root.findtext("{*}RetainUntilDate")
                return 200, {}, b""
            assert extra_signed["if-none-match"] == "*" and name not in self.objects
            assert extra_signed["x-amz-object-lock-mode"] == "COMPLIANCE"
            hdrs = {**extra_signed, "x-amz-version-id": f"v{len(self.objects)+1}", "content-length": str(len(body))}
            self.objects[name] = (body, hdrs)
            if self.fault == "timeout":
                raise OSError("private")
            if self.fault == "unversioned":
                return 200, {}, b""
            return 200, hdrs, b""
        assert method in ("GET", "HEAD")
        raw, headers = self.objects[name]
        assert query == {"versionId": headers["x-amz-version-id"]}
        headers = dict(headers)
        if self.fault == "governance":
            headers["x-amz-object-lock-mode"] = "GOVERNANCE"
        if self.fault in ("short", "expired"):
            date = datetime.now(timezone.utc) + timedelta(days=1 if self.fault == "short" else -1)
            headers["x-amz-object-lock-retain-until-date"] = date.isoformat()
        if self.fault == "other" and method == "GET":
            headers["x-amz-version-id"] = "wrong"
        if self.fault == "corrupt" and method == "GET":
            raw = raw[:-1] + bytes([raw[-1] ^ 1])
        return 200, headers, raw if method == "GET" else b""


@pytest.fixture
def stream(services, monkeypatch):
    db = services.db
    for action in ("first", "second", "third"):
        db.add_audit("Иван", action, "confidential")
    monkeypatch.setattr(worm, "_BATCH", 2)
    return db, services.secret_box, S3(), "site1"


def _sync(stream, **kw):
    return worm.run(*stream, sync=True, initialize=True, apply=True, **kw)


def test_pinned_audit_batches_and_independent_verification(stream):
    db, box, s3, name = stream
    preview = worm.run(*stream, sync=True, initialize=True)
    assert preview["pending"] == 3 and not s3.objects and not db.get_meta(worm._META)
    first = _sync(stream)
    assert first["ok"] and first["uploaded"] == first["verified"] == 3 and first["blocks"] == 2
    assert all(b"confidential" not in data for data, _ in s3.objects.values())
    assert not _sync(stream)["uploaded"] and s3.calls.count("PUT") == 2
    db.add_audit("test", "fourth")
    assert worm.run(*stream)["pending"] == 1
    second = _sync(stream)
    assert second["uploaded"] == 1 and second["head"] != first["head"]
    assert worm.run(None, box, s3, name, anchor=first["head"])["verified"] == 4
    with pytest.raises(ValidationError):
        worm.run(None, box, s3, name, anchor="0" * 64)
    assert _sync(stream, renew=True, days=500)["renewals"] == 3
    assert len(s3.objects) == 3
    del s3.objects[max(s3.objects)]
    with pytest.raises(ValidationError, match="подтверждённого"):
        _sync(stream)
    with pytest.raises(ValidationError):
        worm.run(None, box, s3, name, anchor=second["head"])


@pytest.mark.parametrize("fault", ["delete", "loop", "double", "other", "governance", "short", "expired", "corrupt"])
def test_refuse_unconfirmed_or_altered_existing_versions(stream, fault):
    db, _, s3, _ = stream
    _sync(stream)
    db.add_audit("another", "unpublished")
    marker = db.get_meta(worm._META)
    s3.fault = fault
    with pytest.raises((ValidationError, StorageError)):
        _sync(stream)
    assert db.get_meta(worm._META) == marker and len(s3.objects) == 2


@pytest.mark.parametrize("fault", ["timeout", "unversioned", "other", "governance", "short", "expired", "corrupt"])
def test_failed_write_receipt_and_safe_resume(stream, fault):
    db, _, s3, _ = stream
    s3.fault = fault
    with pytest.raises((ValidationError, OSError)):
        _sync(stream)
    assert len(s3.objects) == 1 and not db.get_meta(worm._META)
    s3.fault = ""
    assert _sync(stream)["uploaded"] == 1
    assert len(s3.objects) == 2


def test_audit_gap_and_purged_history(stream):
    db, _, s3, _ = stream
    db.execute("UPDATE audit SET id=10 WHERE id=3")
    with pytest.raises(ValidationError):
        _sync(stream)
    assert not s3.objects
    db.execute("UPDATE audit SET id=3 WHERE id=10")
    _sync(stream)
    db.execute("DELETE FROM audit WHERE id=1")
    with pytest.raises(ValidationError):
        _sync(stream)
    db.set_meta("audit_purged_upto", "1")
    assert worm.run(*stream)["verified"] == 3
    db.execute("UPDATE audit SET detail='oops' WHERE id=2")
    with pytest.raises(ValidationError):
        _sync(stream)


def test_cli_uses_separate_https_target_and_never_logs_response(stream, monkeypatch, capsys):
    db, _, s3, name = stream
    monkeypatch.setattr(worm, "_client", lambda: s3)
    args = ["sync", "--prefix", name, "--initialize"]
    assert worm.main(args) == 2 and not s3.objects
    s3.https = False
    assert worm.main(args + ["--apply"]) == 1
    s3.https = True
    s3.fault = "timeout"
    assert worm.main(args + ["--apply"]) == 1
    assert "private" not in capsys.readouterr().err
    s3.fault = ""
    assert worm.main(args + ["--apply"]) == 0
    head = json.loads(capsys.readouterr().out)["head"]
    assert worm.main(["verify", "--prefix", name, "--remote-only", "--anchor", head]) == 0
    assert db.get_meta(worm._META)
