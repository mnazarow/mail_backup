# ruff: noqa: F811
"""Подписанные снимки, исчезнувшие оригиналы и восстановление без потери испорченных байтов."""
import shutil
from pathlib import Path

import pytest
from review_fixtures import cfg, services  # noqa: F401
from test_replica import _use_s3, s3  # noqa: F401
from test_replica_review import archive, run  # noqa: F401

from mailarchiver import assurance
from mailarchiver.replica import history, runner, snapshots
from mailarchiver.replica.targets import DirTarget


def _rsync(svc, dest):
    if not shutil.which("rsync"):
        pytest.skip("нет rsync")
    svc.replica_allow_local_rsync = True
    svc.set_rt("replica", "target", "rsync")
    svc.set_rt("replica", "rsync_dest", str(dest))


def _retire(svc):
    row = svc.db.query_one("SELECT * FROM messages")
    assert svc.store.delete_message(row["account_id"], row["stored_path"])
    svc.db.retire_message_indexes([row["id"]])


@pytest.mark.parametrize("kind", ["dir", "rsync"])
@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_old_generation_requires_readable_matching_mail(archive, kind, damage):
    svc, dest, _ = archive
    if kind == "rsync":
        _rsync(svc, dest)
    svc.set_rt("replica", "db_snapshot_keep", 2)
    snapshots.make_snapshot(svc)
    snapshots.make_snapshot(svc)
    assert run(svc) == "success"
    original = {f.name for f in (dest / "db").iterdir()}
    ok = svc.db.get_meta("replica_last_ok")
    verified = svc.db.get_meta("replica_last_verify")
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    before = remote.read_bytes()
    _retire(svc)
    snapshots.make_snapshot(svc)
    if damage == "missing":
        remote.unlink()
    else:
        remote.write_bytes(before[:-1] + bytes([before[-1] ^ 1]))
    assert run(svc, force_verify=True, allow_mass_delete=True) != "success"
    assert run(svc) != "success"
    assert svc.db.get_meta("replica_last_ok") == ok
    assert svc.db.get_meta("replica_last_verify") == verified
    assert original <= {f.name for f in (dest / "db").iterdir()}
    remote.write_bytes(before)
    result = runner.ReplicaRunner(svc).run()
    assert result["status"] == "success" and result["verified"]
    assert remote.read_bytes() == before


@pytest.mark.parametrize("kind", ["dir", "rsync"])
@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_live_repair_is_explicit_and_saves_original(archive, kind, damage):
    svc, dest, msg = archive
    if kind == "rsync":
        _rsync(svc, dest)
    assert run(svc) == "success"
    original = msg.read_bytes()
    if damage == "changed":
        msg.write_bytes(b"x" * len(original))
    else:
        msg.unlink()
    assert run(svc, force_verify=True) != "success"
    svc.cfg.data["replica"]["heal_live"] = True
    result = runner.ReplicaRunner(svc, force_verify=True).run()
    assert result["status"] == "success" and result["live_repaired"] == 1
    assert msg.read_bytes() == original
    saved = list((Path(svc.cfg.data_dir) / "damaged").rglob("*.bin"))
    if damage == "changed":
        assert len(saved) == 1 and saved[0].read_bytes() == b"x" * len(original)
        assert not saved[0].stat().st_mode & 0o077
    else:
        assert not saved
    assert runner.ReplicaRunner(svc, force_verify=True).run()["live_repaired"] == 0


def test_corruption_on_both_sides_no_overwrite(archive):
    svc, dest, msg = archive
    svc.cfg.data["replica"]["heal_live"] = True
    assert run(svc) == "success"
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    msg.write_bytes(b"local")
    remote.write_bytes(b"remote")
    assert run(svc, force_verify=True) != "success"
    assert msg.read_bytes() == b"local" and remote.read_bytes() == b"remote"


def test_release_cannot_override_hold_in_mirror(archive):
    svc, dest, _ = archive
    svc.set_rt("replica", "include_db", False)
    assert run(svc) == "success"
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    aid = svc.db.scalar("SELECT account_id FROM messages")
    _retire(svc)
    assurance._save(svc, aid, {"complete": False, "threshold_percent": 10, "totals": {}, "folders": []}, [])
    assert runner.preview_deletions(svc)["protected"] == 1
    assert run(svc, allow_mass_delete=True) != "success"
    assert remote.exists()


def test_s3_checked_after_local_retention(archive, s3):
    svc, _, _ = archive
    _use_s3(svc, s3)
    svc.set_rt("replica", "db_snapshot_keep", 2)
    assert run(svc) == "success"
    key = next(k for k in s3.objects if "/cur/" in k)
    _retire(svc)
    snapshots.make_snapshot(svc)
    s3.objects[key] = b"x" * len(s3.objects[key])
    assert run(svc, force_verify=True) != "success"


def test_history_saves_existing_file(archive, tmp_path):
    svc, _, msg = archive
    aid = svc.db.scalar("SELECT account_id FROM messages")
    vault = tmp_path / "vault"
    vault.mkdir()
    point = history.capture(svc, vault, aid)["point"]
    before = msg.read_bytes()
    msg.write_bytes(b"corrupt")
    assert history.verify(svc, vault, aid, point, repair=True, heal_live=True)["live_repaired"] == 1
    assert msg.read_bytes() == before
    assert next((Path(svc.cfg.data_dir) / "damaged").rglob("*.bin")).read_bytes() == b"corrupt"


@pytest.mark.parametrize("kind", ["dir", "rsync"])
def test_hold_prevents_database_rotation(archive, kind):
    svc, dest, _ = archive
    if kind == "rsync":
        _rsync(svc, dest)
    assert run(svc) == "success"
    previous = next((dest / "db").glob("*.db.gz"))
    aid = svc.db.scalar("SELECT account_id FROM messages")
    assurance._save(svc, aid, {"complete": False, "threshold_percent": 10, "totals": {}, "folders": []}, [])
    snapshots.make_snapshot(svc)
    assert run(svc, allow_mass_delete=True) == "partial"
    assert snapshots.verify_signature(svc.db.secret, str(previous))["status"] == "ok"


@pytest.mark.parametrize("kind", ["dir", "rsync"])
def test_marker_lost_before_deletion(archive, kind, monkeypatch):
    from mailarchiver.replica.targets import MARKER_NAME
    svc, dest, _ = archive
    if kind == "rsync":
        _rsync(svc, dest)
    assert run(svc) == "success"
    previous = next((dest / "db").glob("*.db.gz"))
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    _retire(svc)
    snapshots.make_snapshot(svc)

    def lost(*_):
        (dest / MARKER_NAME).rename(dest / "offline")

    monkeypatch.setattr(runner.ReplicaRunner, "_put_readme", lost)
    assert run(svc, allow_mass_delete=True) == "failed"
    assert previous.is_file() and remote.is_file()


@pytest.mark.parametrize("fault", ["disk", "source", "lost_marker", "replaced", "edited", "vanished"])
def test_local_healing_does_not_overwrite_on_failure(archive, monkeypatch, fault):
    from mailarchiver.replica.targets import MARKER_NAME
    svc, dest, msg = archive
    assert run(svc) == "success"
    svc.cfg.data["replica"]["heal_live"] = True
    msg.write_bytes(b"damaged")
    original = svc.store.hash_message
    changed = b"concurrent operation"

    def fail(*args):
        result = original(*args)
        if fault == "source":
            svc.db.execute("UPDATE accounts SET host='another.invalid'")
        elif fault == "lost_marker":
            (dest / MARKER_NAME).rename(dest / "offline")
        elif fault == "replaced":
            msg.write_bytes(changed)
        elif fault == "edited":
            svc.db.execute("UPDATE messages SET sha256='unknown'")
        elif fault == "vanished":
            next((dest / "mailboxes").glob("**/cur/*")).unlink()
        return result

    monkeypatch.setattr(svc.store, "hash_message", fail)
    if fault == "disk":
        def no_space(*args):
            raise OSError("disk full")
        monkeypatch.setattr(history, "_save_damaged", no_space)
    assert run(svc, force_verify=True) != "success"
    assert msg.read_bytes() == (changed if fault == "replaced" else b"damaged")
    assert not list(msg.parent.glob(".pending-*"))


def test_external_symlink_is_not_a_backup(archive):
    svc, dest, msg = archive
    assert run(svc) == "success"
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    remote.unlink()
    remote.symlink_to(msg)
    assert run(svc, force_verify=True) != "success"
    assert msg.is_file()


def test_lost_destination_does_not_recreate_mount(archive, monkeypatch):
    svc, dest, msg = archive
    assert run(svc) == "success"
    offline = dest.with_name("disconnected")
    dest.rename(offline)
    assert not runner.check_target(svc)["ok"]
    assert run(svc) == "failed"
    assert not dest.exists()
    original = DirTarget.put

    def no_access(self, rel, local_path):
        if rel.startswith(".probe-"):
            raise PermissionError("no access")
        return original(self, rel, local_path)
    offline.rename(dest)
    monkeypatch.setattr(DirTarget, "put", no_access)
    result = runner.check_target(svc)
    assert not result["ok"] and "PermissionError" in result["error"]
    assert msg.is_file()


def test_pull_stages_before_replacing_existing_file(archive, tmp_path, monkeypatch):
    svc, dest, _ = archive
    assert run(svc) == "success"
    root = tmp_path / "returned"
    target = DirTarget(str(dest))
    runner.pull(target, str(root))
    returned = next((root / "mailboxes").glob("**/cur/*"))
    returned.write_bytes(b"keep")
    original = target.get

    def broken(rel, path):
        size = original(rel, path)
        Path(path).write_bytes(b"?" * size)
        return size

    monkeypatch.setattr(target, "get", broken)
    with pytest.raises(runner.ReplicaError, match="SHA-256"):
        runner.pull(target, str(root))
    assert returned.read_bytes() == b"keep"
    assert not list(returned.parent.glob(".replica-*"))


def test_encoded_repair_and_history_only_check(archive):
    from test_history import mail
    svc, dest, _ = archive
    account = svc.db.scalar("SELECT account_id FROM messages")
    _retire(svc)
    svc.set_rt("replica", "db_snapshot_keep", 2)
    svc.set_rt("storage", "compress", True)
    svc.set_rt("storage", "encrypt", True)
    svc.apply_runtime_settings(generate_key=True, strict=True)
    svc.cfg.data["replica"]["heal_live"] = True
    row = mail(svc, account, 2)
    msg = Path(svc.store.message_path(account, row["stored_path"]))
    assert str(msg).endswith(".gz.enc")
    assert run(svc) == "success"
    original = msg.read_bytes()
    msg.write_bytes(b"broken")
    assert run(svc, force_verify=True) == "success"
    assert msg.read_bytes() == original
    assert svc.db.scalar("SELECT COUNT(*) FROM audit WHERE action='replica_heal'") == 1
    _retire(svc)
    snapshots.make_snapshot(svc)
    assert run(svc) == "success"
    remote = next((dest / "mailboxes").glob("**/cur/*.gz.enc"))
    remote.write_bytes(original[:-1])
    assert run(svc, force_verify=True) != "success"


def test_s3_restores_from_existing_object(archive, s3):
    svc, _, msg = archive
    _use_s3(svc, s3)
    assert run(svc) == "success"
    original = msg.read_bytes()
    msg.write_bytes(b"corrupt")
    svc.cfg.data["replica"]["heal_live"] = True
    assert run(svc) == "success"
    assert msg.read_bytes() == original


def test_verification_requires_same_hash_for_repeated_paths():
    from mailarchiver.replica.integrity import Verification
    state = Verification(None, None, None, None)
    try:
        with pytest.raises(runner.ReplicaError):
            state.record("mail", "")
        assert state.record("mail", "1" * 64)
        assert not state.record("mail", "1" * 64)
        with pytest.raises(runner.ReplicaError):
            state.record("mail", "2" * 64)
    finally:
        state.close()
