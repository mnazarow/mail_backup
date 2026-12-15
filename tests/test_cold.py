"""Холодная копия. Только временные каталоги, синтетические EML, без удалённых сервисов."""
import base64
import json
import os
import shutil

import pytest

from mailarchiver.errors import JobCancelled, ReplicaError, StorageError, ValidationError
from mailarchiver.replica import cold, history, runner
from mailarchiver.replica.targets import DirTarget, MARKER_NAME
from test_history import RAW, _multipart, account, mail, remove
from test_replica import _use_dir


@pytest.fixture
def replica(services, tmp_path):
    root, target = tmp_path / "local", tmp_path / "external"
    root.mkdir()
    target.mkdir()
    svc = services
    svc.cfg.data["history"]["roots"] = [str(root)]
    _use_dir(svc, str(target), mirror_deletions=True)
    runner.prepare_target(svc)
    aid = account(svc, "example")
    mail(svc, aid, 1)
    history.capture(svc, root, aid, compression="gzip")
    return svc, root, target, aid


def _files(path):
    return {p.relative_to(path): (p.read_bytes(), p.stat().st_mtime_ns) for p in path.rglob("*") if p.is_file()}


def test_preflight_only_and_full_return_after_loss(replica, tmp_path, monkeypatch):
    svc, root, target, aid = replica
    before = _files(target)
    plan = cold.push(svc, root)
    assert plan["new"] > 0 and not plan["published"] and _files(target) == before
    assert cold.snapshots(svc) == []
    writes = []
    original = cold._create

    def trace(remote, rel, data):
        writes.append(rel.split("/")[-2])
        original(remote, rel, data)

    monkeypatch.setattr(cold, "_create", trace)
    one = cold.push(svc, root, apply=True)
    assert one["snapshot"] == plan["snapshot"]
    assert writes == ["blocks", "identity", "indexes", "catalog", "points", "receipts"]
    first = _files(target)
    again = cold.push(svc, one["store"], apply=True)
    assert again["new"] == 0 and again["existing"] == plan["new"]
    assert _files(target) == first
    second_mail = mail(svc, aid, 2, RAW + b"second")
    history.capture(svc, root, aid, compression="zstd")
    two = cold.push(svc, apply=True)
    assert two["points"] == 2 and two["new"] and two["existing"]
    assert all(_files(target)[p] == v for p, v in first.items())
    assert [r["snapshot"] for r in cold.snapshots(svc)] == [two["snapshot"], one["snapshot"]]
    assert not any(b"Sensitive subject" in data for data, _ in _files(target).values())
    # Обычный прогон с зеркальными удалениями не управляет префиксом cold-history.
    assert runner.ReplicaRunner(svc).run()["status"] == "success"
    old = _files(target / cold.PREFIX)
    remove(svc, second_mail)
    assert runner.ReplicaRunner(svc).run()["status"] == "success"
    assert _files(target / cold.PREFIX) == old
    shutil.rmtree(root)
    dest = tmp_path / "restore"
    assert not cold.pull(svc, None, two["snapshot"], dest)["applied"] and not dest.exists()
    result = cold.pull(svc, None, two["snapshot"], dest, apply=True)
    assert result["verified_history"] and result["points"] == 2
    infos = history.list_points(svc, dest, aid)
    assert [m["messages"] for m in infos] == [2, 1]
    assert history.verify(svc, dest, aid, infos[0]["point"])["ok"]
    with pytest.raises(ValidationError):
        cold.pull(svc, None, two["snapshot"], dest, apply=True)


def test_blocked_message_parts_and_repaired_blob(replica, tmp_path):
    svc, root, target, aid = replica
    peer = tmp_path / "independent"
    peer.mkdir()
    history.capture(svc, peer, aid, compression="zstd")
    original = next((root / history._VAULT / "objects").rglob("*.enc"))
    original.chmod(0o600)
    original.write_bytes(b"corrupted")
    point = history.list_points(svc, root, aid)[0]["point"]
    assert history.verify(svc, root, aid, point, repair=True, peers=[peer])["ok"]
    content = _multipart(b"boundary", base64.b64encode(os.urandom(2300000)), b"\r\n")
    mail(svc, aid, 2, content)
    history.capture(svc, root, aid, compression="zstd")
    result = cold.push(svc, apply=True)
    assert any(target.rglob("parts/*"))
    assert all(data != b"corrupted" for data, _ in _files(target).values())
    dest = tmp_path / "return"
    cold.pull(svc, None, result["snapshot"], dest, apply=True)
    assert history.verify(svc, dest, aid, result["newest"])["checked"] == 2
    assert history.verify(svc, dest, aid, result["newest"])["ok"]


@pytest.mark.parametrize("kind", ["blocks", "points", "catalog", "receipts", "identity", "indexes"])
def test_remote_failure_never_overwrites_and_restore_not_visible(replica, tmp_path, kind):
    svc, root, target, _ = replica
    copy = cold.push(svc, apply=True)
    victim = next((target / cold.PREFIX).rglob(kind + "/*"))
    victim.chmod(0o600)
    victim.write_bytes(b"corrupt")
    before = _files(target)
    with pytest.raises(ReplicaError):
        cold.push(svc, root, apply=True)
    assert _files(target) == before
    dest = tmp_path / "out"
    with pytest.raises(StorageError):
        cold.pull(svc, None, copy["snapshot"], dest, apply=True)
    assert not dest.exists() and not list(tmp_path.glob(".cold-*"))


def test_failure_before_commit_and_resume(replica, monkeypatch):
    svc, root, target, _ = replica
    put = cold._create

    def fail(remote, rel, data):
        if "/indexes/" in rel:
            raise OSError("short write")
        put(remote, rel, data)

    with monkeypatch.context() as patch:
        patch.setattr(cold, "_create", fail)
        with pytest.raises(OSError):
            cold.push(svc, apply=True)
    assert not cold.snapshots(svc) and not list(target.rglob("receipts/*"))
    assert cold.push(svc, apply=True)["existing"] >= 1
    with pytest.raises(JobCancelled):
        cold.push(svc, apply=True, cancelled=lambda: True)


def test_bad_readback_is_not_published(replica, monkeypatch):
    svc, _, target, _ = replica
    monkeypatch.setattr(DirTarget, "digest", lambda *_: "0"*64)
    with pytest.raises(ReplicaError):
        cold.push(svc, apply=True)
    assert not list(target.rglob("receipts/*"))


def test_local_corruption_and_symlinks_block_copy(replica, tmp_path):
    svc, root, target, _ = replica
    outside = tmp_path / "other"
    outside.mkdir()
    (target / "cold-history").symlink_to(outside, target_is_directory=True)
    with pytest.raises(StorageError):
        cold.push(svc, apply=True)
    assert not list(outside.iterdir())
    (target / "cold-history").unlink()
    # В локальном каталоге есть объекты, но их опись повреждена.
    point = next(root.rglob("*.json"))
    point.chmod(0o600)
    point.write_bytes(b"{}")
    with pytest.raises(StorageError):
        cold.push(svc, apply=True)
    assert not (target / cold.PREFIX).exists()


def test_marker_and_store_are_required(replica, tmp_path):
    svc, root, target, _ = replica
    with pytest.raises(ValidationError):
        cold.push(svc, tmp_path, apply=True)
    marker = target / MARKER_NAME
    marker.write_text(json.dumps({"app": "MailArchiver", "id": "other"}))
    with pytest.raises(ReplicaError):
        cold.push(svc, root, apply=True)
    assert not (target / cold.PREFIX).exists()


def test_command_line_requires_explicit_apply(replica, capsys, tmp_path):
    svc, root, target, _ = replica
    cfg = tmp_path / "config.yaml"
    cfg.write_text(json.dumps({"history": {"roots": [str(root)]}}))
    assert cold.main(["push", "--config", str(cfg)]) == 0
    assert not (target / cold.PREFIX).exists()
    capsys.readouterr()
    assert cold.main(["push", "--config", str(cfg), "--apply"]) == 0
    assert (target / cold.PREFIX).exists()
    assert cold.main(["list", "--config", str(cfg)]) == 0
    assert len(cold.snapshots(svc)) == 1


def test_marker_swap_stops_publication_and_receipt_tampering(replica, monkeypatch):
    svc, root, target, _ = replica
    put = cold._create
    marker_path = target / MARKER_NAME
    saved = marker_path.read_bytes()

    def disconnect(remote, rel, data):
        put(remote, rel, data)
        if "/blocks/" in rel:
            marker_path.unlink()

    with monkeypatch.context() as patch:
        patch.setattr(cold, "_create", disconnect)
        with pytest.raises(ReplicaError):
            cold.push(svc, root, apply=True)
    assert not list(target.rglob("receipts/*"))
    marker_path.write_bytes(saved)
    result = cold.push(svc, root, apply=True)
    receipt = next((target / cold.PREFIX).rglob("receipts/*"))
    assert receipt.name == result["snapshot"]
    payload = json.loads(receipt.read_bytes())
    payload["info"]["files"] -= 1
    forged = history._json(payload)
    fake = cold._sha(forged)
    (receipt.parent / fake).write_bytes(forged)
    with pytest.raises(StorageError):
        cold.pull(svc, root, fake, target.parent / "new")


def test_chunks_pages_and_hostile_paths(replica, tmp_path, monkeypatch):
    svc, root, target, aid = replica
    monkeypatch.setattr(cold, "_CHUNK", 4096)
    for i in range(2, 23):
        mail(svc, aid, i, RAW + os.urandom(6111))
    snap = history.capture(svc, root, aid)
    result = cold.push(svc, root, apply=True)
    assert len(list((target / cold.PREFIX).rglob("catalog/*"))) > 1
    dest = tmp_path / "received"
    cold.pull(svc, None, result["snapshot"], dest, apply=True)
    assert history.verify(svc, dest, aid, snap["point"])["checked"] == 22
    for name in ("../outside", "/root", "objects//file", "points/1/../bad", "identity/../../outside"):
        with pytest.raises(StorageError):
            cold._category(name)
    for where in (root / "inside", target / "inside", tmp_path):
        with pytest.raises(ValidationError):
            cold.pull(svc, None, result["snapshot"], where, apply=True)


def test_conditional_s3_write_and_readback_without_network(replica, monkeypatch, tmp_path):
    from mailarchiver.replica.s3 import S3Config
    svc, _, target, _ = replica
    remote = cold.S3Target(S3Config("https://s3.example.invalid", "test", "dummy", "dummy"), "prefix")
    client = remote.client
    data = {"prefix/" + MARKER_NAME: (target / MARKER_NAME).read_bytes()}

    def conditional(method, key, *, body, extra_signed, ok):
        assert method == "PUT" and extra_signed["if-none-match"] == "*" and 412 in ok
        assert key.startswith("prefix/" + cold.PREFIX)
        assert key not in data
        data[key] = body
        return 200, {}, b""

    def local_list(prefix):
        return [(k, len(v)) for k, v in data.items() if k.startswith(prefix)]

    monkeypatch.setattr(runner, "build_target", lambda *a: remote)
    monkeypatch.setattr(client, "_call", conditional)
    monkeypatch.setattr(client, "_conn", lambda: pytest.fail("network request"))
    monkeypatch.setattr(client, "head", lambda k: len(data[k]) if k in data else None)
    monkeypatch.setattr(client, "get_bytes", data.get)
    monkeypatch.setattr(client, "digest", lambda k: cold._sha(data[k]))
    monkeypatch.setattr(client, "list", local_list)
    result = cold.push(svc, apply=True)
    assert cold.snapshots(svc)[0]["snapshot"] == result["snapshot"]
    assert cold.push(svc, apply=True)["new"] == 0
    assert cold.pull(svc, None, result["snapshot"], tmp_path / "received", apply=True)["verified_history"]


def test_ssh_helper_only_local_subprocess_no_server(tmp_path):
    import subprocess
    import sys
    directory = tmp_path / "area with spaces"
    directory.mkdir()
    data = b"one"
    rel = "cold-history/v1/blocks/" + cold._sha(data)

    def execute(action, path=rel, body=b""):
        return subprocess.run([sys.executable, "-I", "-B", "-c", cold._SSH_HELPER, action,
                               str(directory), path, str(cold._CHUNK)], input=body, capture_output=True, check=True)

    assert execute("digest").stdout == b""
    assert execute("create", body=data).stdout == cold._sha(data).encode()
    path = directory / rel
    stamp = path.stat().st_ino
    assert execute("create", body=data).stdout == cold._sha(data).encode()
    assert path.stat().st_ino == stamp and execute("read").stdout == data
    assert execute("list", "cold-history/v1/blocks").stdout.strip() == cold._sha(data).encode()
    with pytest.raises(subprocess.CalledProcessError):
        execute("create", body=b"not one")
    assert path.read_bytes() == data
