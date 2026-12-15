"""S3 без сети. Проверяются заголовки записи и подтверждение конкретной версии."""
from datetime import datetime, timedelta, timezone

import pytest

from mailarchiver.errors import ReplicaError, ValidationError
from mailarchiver.replica import cold, s3
from test_cold import replica  # noqa: F401


def client():
    return s3.S3Config("https://s3.example.invalid", "test", "dummy", "dummy")


def test_object_lock_on_create(monkeypatch, replica):  # noqa: F811
    service, *_ = replica
    service.cfg.data["history"]["s3_lock_days"] = 30
    with pytest.raises(ValidationError):
        cold.push(service, apply=True)
    remote = cold.S3Target(client(), "test")
    when = datetime.now(timezone.utc) + timedelta(days=30)
    writes = []
    monkeypatch.setattr(remote.client, "_call", lambda *args, **kwargs: writes.append(kwargs))
    cold._create(remote, "item", b"file", lock=("GOVERNANCE", when))
    assert writes[0]["extra_signed"] == {
        "content-md5": s3._md5_b64(b"file"), "if-none-match": "*",
        "x-amz-object-lock-mode": "GOVERNANCE", "x-amz-object-lock-retain-until-date": when.isoformat()}


@pytest.mark.parametrize("failure", ["missing_id", "changed_id", "ignored", "invalid", ""])
def test_protection_of_reused_blocks(monkeypatch, failure):
    api = s3.S3Client(client())
    when = datetime.now(timezone.utc) + timedelta(days=40)
    calls = []
    props = {"x-amz-version-id":"v123", "x-amz-object-lock-mode":"COMPLIANCE",
             "x-amz-object-lock-retain-until-date":(when-timedelta(days=1)).isoformat()}
    if failure == "missing_id":
        props.clear()
    if failure == "invalid":
        props["x-amz-object-lock-retain-until-date"] = "broken"

    def request(method, name, **kwargs):
        if method == "PUT":
            calls.append(name)
            assert b"<Mode>COMPLIANCE</Mode>" in kwargs["body"]
            assert kwargs["query"] == {"retention":"", "versionId":"v123"}
            if failure != "ignored":
                props["x-amz-object-lock-retain-until-date"] = when.isoformat()
            if failure == "changed_id":
                props["x-amz-version-id"] = "v124"
        return 200, props, b""
    monkeypatch.setattr(api, "_call", request)
    if failure:
        with pytest.raises(ReplicaError):
            api.protect_version("foo", "GOVERNANCE", when, apply=True)
    else:
        assert not api.protect_version("foo", "GOVERNANCE", when, apply=False)
        assert not calls
        assert api.protect_version("foo", "GOVERNANCE", when, apply=True)
        assert api.protect_version("foo", "COMPLIANCE", when, apply=True)
        assert calls == ["foo"]
