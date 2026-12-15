"""Внешняя опись не должна потерять ранее сохранённые источники или метку."""
import json
from pathlib import Path

import pytest

from mailarchiver.errors import ReplicaError, StorageError
from mailarchiver.native.archive import Archive
from mailarchiver.replica import cold, runner
from mailarchiver.replica.s3 import S3Config
from mailarchiver.replica.targets import MARKER_NAME
from test_native_cold import native_area  # noqa: F401
from test_replica import _use_dir


@pytest.mark.parametrize("lost", ["source", "first", "last", "scheduled", "changed", "checkpoint", "external"])
def test_native_previous_is_required(native_area, tmp_path, lost):  # noqa: F811
    svc, gmail, target = native_area
    calendar = Archive(svc, 2, "caldav")
    calendar.publish("b"*64, {"events": calendar.put(b"meeting")}, {}, None)
    fingerprint = cold._sha(runner.fingerprint(runner.settings(svc)).encode())
    saved = cold.push(svc, "native", apply=True, expected_target=fingerprint)
    before = svc.db.get_meta(cold._NATIVE_CHECKPOINT)
    assert json.loads(before)["checkpoint"]["snapshot"] == saved["snapshot"]
    if lost == "source":
        gmail.root.rename(tmp_path / "lost")
    elif lost == "external":
        receipt = next((target / cold.PREFIX / "native" / "receipts").iterdir())
        receipt.rename(tmp_path / "lost")
    elif lost == "checkpoint":
        svc.db.set_meta(cold._NATIVE_CHECKPOINT, before.replace(saved["snapshot"], "0"*64))
    else:
        if lost == "scheduled":
            svc.db.delete_meta(cold._NATIVE_CHECKPOINT)
            svc.db.set_meta("history_cold_native", json.dumps(saved["coverage"]))
        snap = gmail.snapshots()[0 if lost == "first" else -1]
        path = gmail.root / (snap + ".snapshot")
        if lost == "changed":
            # Даже валидная опись с тем же именем не заменяет первоначальную.
            doc = gmail.load(snap)
            doc["state"] = {"changed": True}
            path.write_bytes(gmail.manifests.encrypt(json.dumps(doc).encode()))
        else:
            path.rename(tmp_path / "lost")
    # Есть исправный другой источник и новые данные, которые без контроля
    # превратили бы такой проход в успешную, но неполную внешнюю копию.
    calendar.publish("b"*64, {"events": calendar.put(b"new event")}, {}, calendar.snapshots()[-1])
    marker = svc.db.get_meta(cold._NATIVE_CHECKPOINT)
    files = [f.relative_to(target) for f in target.rglob("*")]
    for apply in (False, True):
        with pytest.raises(StorageError):
            cold.push(svc, "native", apply=apply)
    assert files == [f.relative_to(target) for f in target.rglob("*")]
    assert svc.db.get_meta(cold._NATIVE_CHECKPOINT) == marker


def test_native_new_target_and_offline_source(native_area, tmp_path):  # noqa: F811
    svc, gmail, target = native_area
    cold.push(svc, "native", apply=True)
    old_target = json.loads(svc.db.get_meta(cold._NATIVE_CHECKPOINT))["checkpoint"]["target"]
    other = tmp_path / "different"
    other.mkdir()
    _use_dir(svc, str(other))
    runner.prepare_target(svc)
    result = cold.push(svc, "native", apply=True)
    current = json.loads(svc.db.get_meta(cold._NATIVE_CHECKPOINT))["checkpoint"]
    assert current["target"] != old_target
    assert (other / cold.PREFIX / "native/receipts" / result["snapshot"]).is_file()
    Path(svc.cfg.data_dir, "native").rename(tmp_path / "lost")
    assert cold.native_present(svc)
    with pytest.raises(StorageError):
        cold.push(svc, "native", apply=True)
    assert cold.pull(svc, "native", result["snapshot"], tmp_path / "return", apply=True)["verified_native"]


@pytest.mark.parametrize("issue", ["ok", "unavailable", "replaced", "unprotected_block", "hidden"])
def test_s3_marker_protection_including_recheck(native_area, monkeypatch, issue):  # noqa: F811
    svc, gmail, target = native_area
    svc.cfg.data["history"].update(s3_lock_days=3, s3_lock_mode="GOVERNANCE")
    remote = cold.S3Target(S3Config("https://s3.example.invalid", "test", "test", "test"), "backup")
    key = "backup/" + MARKER_NAME
    data = {key: (target / MARKER_NAME).read_bytes()}
    calls = []
    client = remote.client

    def upload(method, name, **kw):
        assert method == "PUT" and name != key
        data[name] = kw["body"]
        return 200, {}, b""

    def protect(name, mode, until, *, apply):
        assert name in data and mode == "GOVERNANCE"
        calls.append((name, apply))
        if name == key:
            if issue == "unavailable":
                return False
            if issue == "replaced" and not apply:
                return False
            return (key, True) in calls
        if issue == "hidden":
            data.pop(key, None)
        return issue != "unprotected_block"

    monkeypatch.setattr(runner, "build_target", lambda *a: remote)
    monkeypatch.setattr(client, "_call", upload)
    monkeypatch.setattr(client, "head", lambda k: len(data[k]) if k in data else None)
    monkeypatch.setattr(client, "get_bytes", data.get)
    monkeypatch.setattr(client, "digest", lambda k: cold._sha(data[k]))
    monkeypatch.setattr(client, "protect_version", protect)
    plan = cold.push(svc, "native")
    assert not plan["marker_protected"] and plan["require_lock"] == plan["new"] + 1
    assert calls == [(key, False)] and len(data) == 1
    if issue == "ok":
        result = cold.push(svc, "native", apply=True)
        assert result["protected"] == len(data) and result["marker_protected"]
        assert result["require_lock"] == 0 and calls[1] == (key, True)
        assert calls[-1] == (key, False)
    else:
        with pytest.raises(ReplicaError):
            cold.push(svc, "native", apply=True)
        assert not any("/receipts/" in name for name in data)
        assert not svc.db.get_meta(cold._NATIVE_CHECKPOINT)
