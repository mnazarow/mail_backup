"""Получение внешней копии всех источников без рабочего каталога и без сети."""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mailarchiver.errors import JobCancelled, ReplicaError, StorageError, ValidationError
from mailarchiver.native.archive import Archive, EXTENSIONS, digest
from mailarchiver.replica import cold, runner
from mailarchiver.replica.targets import MARKER_NAME
from test_replica import _use_dir


@pytest.fixture
def native_area(services, tmp_path):
    target = tmp_path / "outside"
    target.mkdir()
    _use_dir(services, str(target))
    runner.prepare_target(services)
    assert not cold.native_present(services)
    archive = Archive(services, 1, "gmail")
    item = archive.put(b"From: a@test.org\r\n\r\nhello")
    first = archive.publish("a"*64, {"mail": item}, {"cursor": "private-token"}, None)
    archive.publish("a"*64, {"mail2": item}, {}, first["snapshot"])
    assert cold.native_present(services)
    return services, archive, target


def test_native_versions_all_sources_and_loss(native_area, tmp_path):
    svc, archive, target = native_area
    for provider in EXTENSIONS:
        other = Archive(svc, 2, provider)
        other.publish("f"*64, {"1": other.put(b"example")}, {}, None)
    extra = archive.put(b"pending")
    assert not svc.cfg.get("history", "roots")
    before = cold.push(svc, "native")
    assert not (target / cold.PREFIX).exists()
    assert before["points"] == 2 + len(EXTENSIONS)
    assert before["files"] == before["points"] + 1 + len(EXTENSIONS)
    dest_fp = digest(runner.fingerprint(runner.settings(svc)).encode())
    copied = cold.push(svc, "native", apply=True, expected_target=dest_fp)
    assert copied["snapshot"] == before["snapshot"]
    assert copied["coverage"]["accounts"]["1:gmail"]["point"] == archive.snapshots()[-1]
    assert cold.push(svc, "native", apply=True)["new"] == 0
    assert all(b"private-token" not in f.read_bytes() and b"hello" not in f.read_bytes()
               for f in target.rglob("*") if f.is_file())
    key = cold.snapshots(svc, "native")[0]["snapshot"]
    assert key == copied["snapshot"]
    old = archive.snapshots()
    original = Path(svc.cfg.data_dir) / "native"
    original.rename(tmp_path / "lost")
    dest = tmp_path / "return"
    assert not cold.pull(svc, "native", key, dest)["verified_native"]
    assert not dest.exists()
    with pytest.raises(JobCancelled):
        cold.pull(svc, "native", key, dest, apply=True, cancelled=lambda: True)
    assert not dest.exists()
    assert cold.pull(svc, "native", key, dest, apply=True)["verified_native"]
    assert not original.exists()
    archive.root = dest / "native/1/gmail"
    assert archive.snapshots() == old and archive.verify()["items"] == 1
    assert not archive._object(extra["sha256"]).exists()
    with pytest.raises(ValidationError):
        cold.pull(svc, "native", key, dest, apply=True)


@pytest.mark.parametrize("victim", ["account", "provider", "snapshot", "object", "link", "empty"])
def test_native_reject_invalid_local_files(native_area, tmp_path, victim):
    svc, archive, target = native_area
    path = archive._object(archive.load()["items"]["mail2"]["sha256"])
    if victim == "account":
        (archive.root.parent.parent / "untrusted").mkdir()
    elif victim == "provider":
        (archive.root.parent / "untrusted").mkdir()
    elif victim == "snapshot":
        (archive.root / (archive.snapshots()[0]+".snapshot")).write_bytes(b"oops")
    elif victim == "object":
        path.write_bytes(b"oops")
    elif victim == "link":
        original = path.parent
        original.rename(tmp_path / "objects")
        original.symlink_to(tmp_path / "objects", target_is_directory=True)
    else:
        archive.root.rename(tmp_path / "absent")
    with pytest.raises((StorageError, ValidationError)):
        cold.push(svc, "native", apply=True)
    assert not (target / cold.PREFIX).exists()


def test_native_transfer_corruption_and_paths(native_area, tmp_path):
    svc, archive, target = native_area
    result = cold.push(svc, "native", apply=True)
    block = next((target / cold.PREFIX / "native/blocks").iterdir())
    block.chmod(0o600)
    block.write_bytes(b"corrupted")
    with pytest.raises(ReplicaError):
        cold.push(svc, "native", apply=True)
    dest = tmp_path / "restored"
    with pytest.raises(StorageError):
        cold.pull(svc, "native", result["snapshot"], dest, apply=True)
    assert not dest.exists() and not list(tmp_path.glob(".cold-*"))
    for name in ["../identity", "identity", "0/sieve/" + archive.snapshots()[0] + ".snapshot",
                 "1/gmail/objects/ff/"+"a"*64, "1/../../" + archive.snapshots()[0] + ".snapshot"]:
        with pytest.raises(StorageError):
            cold._category(name, True)
    outside = tmp_path / "drive"
    shutil.move(archive.root.parent.parent, outside)
    Path(svc.cfg.data_dir, "native").symlink_to(outside, target_is_directory=True)
    with pytest.raises(StorageError):
        cold.push(svc, "native", apply=True)


@pytest.mark.parametrize("transport", ["s3", "ssh"])
def test_native_transport_roundtrip_without_network(native_area, tmp_path, monkeypatch, transport):
    from mailarchiver.replica.s3 import S3Config

    svc, archive, target = native_area
    if transport == "s3":
        remote = cold.S3Target(S3Config("https://s3.example.invalid", "bucket", "test", "test"))
        client = remote.client
        saved = {MARKER_NAME: (target / MARKER_NAME).read_bytes()}

        def conditional(method, name, *, body, extra_signed, ok):
            assert method == "PUT" and extra_signed["if-none-match"] == "*" and 412 in ok
            assert name not in saved
            saved[name] = body
            return 200, {}, b""

        monkeypatch.setattr(client, "_conn", lambda: pytest.fail("network"))
        monkeypatch.setattr(client, "_call", conditional)
        monkeypatch.setattr(client, "head", lambda k: len(saved[k]) if k in saved else None)
        monkeypatch.setattr(client, "get_bytes", saved.get)
        monkeypatch.setattr(client, "digest", lambda k: cold._sha(saved[k]))
        monkeypatch.setattr(client, "list", lambda prefix: [(k, len(saved[k])) for k in saved if k.startswith(prefix)])
    else:
        remote = cold.RsyncTarget("test@example.test:/archive")
        monkeypatch.setattr(remote, "read_marker", lambda: cold.DirTarget(str(target)).read_marker())

        def local(_target, action, rel, body=b""):
            cmd = [sys.executable, "-I", "-B", "-c", cold._SSH_HELPER, action, str(target), rel, str(cold._CHUNK)]
            return subprocess.run(cmd, input=body, capture_output=True, check=True).stdout

        monkeypatch.setattr(cold, "_remote", local)
    monkeypatch.setattr(runner, "build_target", lambda *args: remote)
    snap = cold.push(svc, "native", apply=True)["snapshot"]
    assert cold.snapshots(svc, "native")[0]["snapshot"] == snap
    assert cold.push(svc, "native", apply=True)["new"] == 0
    dest = tmp_path / "received"
    assert cold.pull(svc, "native", snap, dest, apply=True)["verified_native"]
    assert (dest / "native/1/gmail" / (archive.snapshots()[-1] + ".snapshot")).is_file()
