# ruff: noqa: F811 -- импортированные фикстуры pytest
"""Точки восстановления в независимых временных каталогах, без почтового сервера."""
import argparse
import base64
import hashlib
import json
import shutil
from pathlib import Path

import pytest
from review_fixtures import cfg, services  # noqa: F401

from mailarchiver import models
from mailarchiver.errors import JobCancelled, StorageError, ValidationError
from mailarchiver.replica import history, runner

RAW = b"From: letter@example.invalid\r\nSubject: Sensitive subject\r\n\r\n" + b"body of message\n" * 500


def account(svc, name):
    return svc.db.create_account(models.Account(
        name=name, host="example.invalid", username=name + "@example.invalid", password="test"))


def mail(svc, aid, uid, raw=RAW, folder="INBOX"):
    rel, digest, size = svc.store.store_message(aid, folder, "/", uid, raw, flags=["\\Seen"])
    svc.db.add_message_index(aid, folder, 1, uid, "<mail>", size, "2025-12-31T12:00:00+00:00",
                             "\\Seen", rel, digest, subject="Sensitive subject")
    return svc.db.query_one("SELECT * FROM messages WHERE account_id=? AND folder=? AND uid=?",
                            (aid, folder, uid))


def remove(svc, row):
    assert svc.store.delete_message(row["account_id"], row["stored_path"])
    svc.db.delete_message_index(row["id"])


@pytest.fixture
def box(services, tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    aid = account(services, "box")
    return services, aid, first, second


def test_points_deduplicate_across_accounts_and_keep_old_index(box):
    svc, aid, root, _ = box
    old = mail(svc, aid, 1)
    mail(svc, aid, 2, folder="Work/2026")
    a = history.capture(svc, root, aid)
    assert a["messages"] == 2 and a["new_objects"] == a["reused"] == 1
    assert 0 < a["stored_bytes"] < len(RAW)
    assert a["bytes"] == 2 * len(RAW) and a["encrypted"]
    for path in root.rglob("*"):
        if path.is_file():
            assert b"Sensitive subject" not in path.read_bytes()
            assert not path.stat().st_mode & 0o222
    initial = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    other = account(svc, "other")
    mail(svc, other, 8)
    assert history.capture(svc, root, other)["stored_bytes"] == 0
    remove(svc, old)
    mail(svc, aid, 3, RAW + b"new")
    svc.db.execute("UPDATE messages SET flags='' WHERE account_id=? AND uid=2", (aid,))
    b = history.capture(svc, root, aid)
    assert b["new_objects"] == b["reused"] == 1
    assert history.list_points(svc, root, aid) == [b, a]
    assert all(p.read_bytes() == content for p, content in initial.items())
    for after in (b["point"], None):
        diff = history.compare(svc, root, aid, a["point"], after)
        assert diff["added"] == diff["removed"] == diff["changed"] == 1
        assert {r["mid"] for r in diff["items"]} == {old["id"], 2, 4}
    page = history.browse(svc, root, aid, a["created_at"], folder="INBOX")
    assert page["total"] == 1 and page["items"][0]["mid"] == old["id"]
    assert history.browse(svc, root, aid, b["created_at"][:10])["point"] == b["point"]
    assert history.browse(svc, root, aid, b["point"], offset=1, limit=1)["items"][0]["uid"] == 3
    with pytest.raises(ValidationError):
        history.browse(svc, root, aid, "2000-01-01")


def test_compare_counts_changes_beyond_preview(box):
    svc, aid, root, _ = box
    empty = history.capture(svc, root, aid)
    original = mail(svc, aid, 1)
    for uid in range(2, 204):
        svc.db.add_message_index(aid, "INBOX", 1, uid, "<mail>", len(RAW),
                                 "", "", original["stored_path"], original["sha256"])
    full = history.capture(svc, root, aid)
    for before, after, count in ((full, empty, "removed"), (empty, full, "added")):
        result = history.compare(svc, root, aid, before["point"], after["point"])
        assert result[count] == 203 and result["truncated"] and len(result["items"]) == 200


def test_no_overwrite_dry_run_foreign_target_and_retries(box):
    svc, aid, root, _ = box
    row = mail(svc, aid, 1)
    gone = mail(svc, aid, 2, RAW + b"second")
    point = history.capture(svc, root, aid)["point"]
    remove(svc, row)
    remove(svc, gone)
    newer = mail(svc, aid, 2, RAW + b"changed")
    forecast = history.restore(svc, root, aid, point)
    assert forecast["planned"] == forecast["conflicts"] == 1 and not forecast["restored"]
    assert svc.db.count_messages(aid) == 1
    result = history.restore(svc, root, aid, point, dry_run=False)
    assert result["restored"] == result["conflicts"] == 1
    assert svc.store.read_verified(aid, newer) == RAW + b"changed"
    assert history.restore(svc, root, aid, point, dry_run=False)["skipped"] == 1
    target = account(svc, "destination")
    opts = {"target_id": target, "prefix": "Restored", "mid": gone["id"], "dry_run": False}
    assert history.restore(svc, root, aid, point, **opts)["restored"] == 1
    assert history.restore(svc, root, aid, point, **opts)["skipped"] == 1
    copied = svc.db.query_one("SELECT * FROM messages WHERE account_id=?", (target,))
    assert copied["folder"] == "Restored/INBOX" and copied["uidvalidity"] < 0
    assert svc.store.read_verified(target, copied) == RAW + b"second"
    assert copied["internaldate"] == gone["internaldate"] and copied["flags"] == gone["flags"]


def test_restore_same_count_changed_members_requires_new_preview(box):
    svc, aid, root, _ = box
    one = mail(svc, aid, 1)
    two = mail(svc, aid, 2, RAW + b"second")
    point = history.capture(svc, root, aid)["point"]
    remove(svc, one)
    forecast = history.restore(svc, root, aid, point)
    remove(svc, two)
    mail(svc, aid, 1)
    assert history.restore(svc, root, aid, point)["planned"] == forecast["planned"] == 1
    before = list(svc.store.iter_messages(aid))
    with pytest.raises(ValidationError, match="изменился"):
        history.restore(svc, root, aid, point, dry_run=False, expected_plan=forecast["plan_hash"])
    assert svc.db.count_messages(aid) == 1
    assert list(svc.store.iter_messages(aid)) == before


def _multipart(boundary, body, nl):
    return nl.join([b'Subject: ' + boundary, b'Content-Type: multipart/mixed; boundary="' + boundary + b'"',
                    b"", b"preamble", b"--" + boundary, b"Content-Type: text/plain", b"", b"Hello!",
                    b"--" + boundary, b"Content-Disposition: attachment; filename=" + boundary,
                    b"Content-Transfer-Encoding: BASE64", b"", body, b"--" + boundary + b"--"])


@pytest.mark.parametrize(("codec", "nl"), [("gzip", b"\r\n"), ("zstd", b"\n")])
def test_mime_blocks_exact_bytes_deduplicate_and_repair_across_codecs(box, codec, nl):
    svc, aid, root, second = box
    body = base64.encodebytes(bytes(range(256)) * 4096).rstrip(b"\n").replace(b"\n", nl)
    originals = [_multipart(boundary, body, nl) for boundary in (b"alpha", b"beta")]
    rows = [mail(svc, aid, i, raw) for i, raw in enumerate(originals, start=1)]
    other = "gzip" if codec == "zstd" else "zstd"
    point = history.capture(svc, root, aid, compression=codec)
    assert point["compression"] == codec and point["new_objects"] == 2
    assert point["reused_blocks"] >= 2
    assert history.capture(svc, root, aid, compression=other)["stored_bytes"] == 0
    history.capture(svc, second, aid, compression=other)
    shared = hashlib.sha256(body[:1024 * 1024]).hexdigest()
    shared_block, = root.rglob(shared + history._CODECS[codec])
    shared_block.chmod(0o600)
    shared_block.write_bytes(b"damaged shared block")
    assert history.verify(svc, root, aid, point["point"])["bad"] == 2
    for row in rows:
        remove(svc, row)
    check = history.verify(svc, root, aid, point["point"], repair=True, peers=[second])
    assert check["ok"] and check["repaired"] == 1
    assert shared_block.read_bytes() == b"damaged shared block"
    assert history.restore(svc, root, aid, point["point"], dry_run=False)["restored"] == 2
    restored = svc.db.query("SELECT * FROM messages WHERE account_id=? ORDER BY uid", (aid,))
    assert [svc.store.read_verified(aid, row) for row in restored] == originals


def test_zstd_retains_gzip_and_backs_up_nonstandard_mail_whole(box):
    svc, aid, root, _ = box
    mail(svc, aid, 1)
    older = history.capture(svc, root, aid)
    assert older["compression"] == "gzip"
    mail(svc, aid, 2, b"Content-Transfer-Encoding: base64\r\n\r\n" + b"x" * 2_000_000)
    svc.cfg.data["history"]["compression"] = "zstd"
    latest = history.capture(svc, root, aid)
    assert latest["new_blocks"] == 0 and latest["reused"] == 1
    assert latest["compression"] == "zstd" and len(list(root.rglob("*.zst.enc"))) == 1
    assert history.verify(svc, root, aid, older["point"])["ok"]
    assert history.verify(svc, root, aid, latest["point"])["ok"]
    with pytest.raises(ValidationError):
        history.capture(svc, root, aid, compression="rar")


@pytest.mark.parametrize("lost", [False, True])
def test_silent_damage_readonly_repair_and_peer_restore(box, lost):
    svc, aid, root, second = box
    original = mail(svc, aid, 1)
    point = history.capture(svc, root, aid)["point"]
    history.capture(svc, second, aid)
    path = next(root.rglob("*.gz.enc"))
    path.chmod(0o600)
    if lost:
        path.unlink()
    else:
        path.write_bytes(b"?" * path.stat().st_size)
    assert history.verify(svc, root, aid, point)["bad"] == 1
    assert not history.verify(svc, root, aid, point, repair=True, peers=[root])["ok"]
    remove(svc, original)
    assert history.restore(svc, root, aid, point, peers=[second], dry_run=False)["restored"] == 1
    result = history.verify(svc, root, aid, point, repair=True, peers=[second])
    assert result["ok"] and result["repaired"] == 1 and not result["bad"]
    assert history.verify(svc, root, aid, point)["ok"]


@pytest.mark.parametrize("encrypted", [False, True])
def test_heal_live_requires_exact_identity_and_explicit_flags(box, encrypted):
    svc, aid, root, _ = box
    svc.set_rt("storage", "encrypt", encrypted)
    svc.set_rt("storage", "compress", True)
    svc.apply_runtime_settings(generate_key=True, strict=True)
    original = mail(svc, aid, 1)
    point = history.capture(svc, root, aid)["point"]
    path = Path(svc.store.message_path(aid, original["stored_path"]))
    path.write_bytes(b"bad")
    assert history.verify(svc, root, aid, point, repair=True)["ok"]
    assert history.verify(svc, root, aid, point, heal_live=True)["live_bad"] == 1
    assert path.read_bytes() == b"bad"
    result = history.verify(svc, root, aid, point, repair=True, heal_live=True)
    assert result["ok"] and result["live_repaired"] == 1
    assert svc.store.read_verified(aid, original) == RAW
    path.unlink()
    assert history.verify(svc, root, aid, point, repair=True, heal_live=True)["live_repaired"] == 1
    assert svc.store.read_verified(aid, original) == RAW
    svc.db.execute("UPDATE messages SET uidvalidity=2 WHERE id=?", (original["id"],))
    path.write_bytes(b"other generation")
    assert history.verify(svc, root, aid, point, repair=True, heal_live=True)["live_skipped"] == 1
    assert path.read_bytes() == b"other generation"
    svc.db.execute("UPDATE accounts SET host='other.invalid' WHERE id=?", (aid,))
    with pytest.raises(ValidationError):
        history.verify(svc, root, aid, point, repair=True, heal_live=True)


def test_corrupt_path_cannot_redirect_repair_to_other_message(box):
    svc, aid, root, _ = box
    original = mail(svc, aid, 1)
    other = mail(svc, aid, 2, RAW + b"preserve")
    point = history.capture(svc, root, aid)["point"]
    svc.db.execute("UPDATE messages SET stored_path=? WHERE id=?", (other["stored_path"], original["id"]))
    result = history.verify(svc, root, aid, point, repair=True, heal_live=True)
    assert result["live_skipped"] == 1 and not result["live_repaired"]
    assert svc.store.read_verified(aid, other) == RAW + b"preserve"
    # Ссылка второго письма на тот же путь появилась уже после создания версии.
    path = Path(svc.store.message_path(aid, other["stored_path"]))
    path.write_bytes(b"shared file")
    result = history.verify(svc, root, aid, point, repair=True, heal_live=True)
    assert not result["ok"] and result["live_bad"] == 1 and path.read_bytes() == b"shared file"


@pytest.mark.parametrize("suffix", [".json", ".idx"])
def test_unsigned_or_altered_point_is_not_restored(box, suffix):
    svc, aid, root, _ = box
    row = mail(svc, aid, 1)
    point = history.capture(svc, root, aid)["point"]
    remove(svc, row)
    file = next(root.rglob(point + suffix))
    file.chmod(0o600)
    if suffix == ".json":
        body = json.loads(file.read_bytes())
        body["info"]["messages"] = 0
        file.write_text(json.dumps(body))
    else:
        file.write_bytes(b"other")
    with pytest.raises(StorageError):
        history.restore(svc, root, aid, point, dry_run=False)
    assert not svc.db.count_messages(aid)


def test_interruption_does_not_publish_or_leave_partial_restore(box):
    svc, aid, root, _ = box
    one = mail(svc, aid, 1)
    two = mail(svc, aid, 2)

    def cancel():
        return any(root.rglob("*.gz.enc"))

    with pytest.raises(JobCancelled):
        history.capture(svc, root, aid, cancelled=cancel)
    assert not history.list_points(svc, root, aid)
    point = history.capture(svc, root, aid)["point"]
    with pytest.raises(JobCancelled):
        history.verify(svc, root, aid, point, cancelled=lambda: True)
    remove(svc, one)
    remove(svc, two)
    with pytest.raises(JobCancelled):
        history.restore(svc, root, aid, point, dry_run=False,
                        cancelled=lambda: bool(list(svc.store.iter_messages(aid))))
    assert not svc.db.count_messages(aid)
    assert not list(svc.store.iter_messages(aid))


def test_changed_index_and_encryption_key_fail_closed(box, monkeypatch):
    svc, aid, root, _ = box
    mail(svc, aid, 1)
    reader = svc.store.read_verified

    def change(aid, row):
        svc.db.execute("UPDATE messages SET gone=1")
        return reader(aid, row)

    monkeypatch.setattr(svc.store, "read_verified", change)
    with pytest.raises(StorageError, match="изменились"):
        history.capture(svc, root, aid)
    assert not history.list_points(svc, root, aid)
    svc.set_rt("storage", "encrypt", True)
    svc.apply_runtime_settings(generate_key=True, strict=True)
    Path(svc.storage_key_path()).unlink()
    svc.apply_runtime_settings()
    with pytest.raises(StorageError):
        history.capture(svc, root, aid)
    assert not history.list_points(svc, root, aid)


def test_missing_mount_does_not_create_replacement_vault(box):
    svc, aid, root, _ = box
    assert history.capture(svc, root, aid)["messages"] == 0
    root.rename(root.with_name("offline"))
    root.mkdir()
    with pytest.raises(StorageError, match="метка"):
        history.capture(svc, root, aid)
    assert not list(root.iterdir())
    for bad in (".", svc.cfg.mail_root, svc.cfg.data_dir):
        with pytest.raises(ValidationError):
            history.capture(svc, bad, aid)


def test_cli_round_trip_and_dry_run(box, tmp_path, capsys):
    svc, aid, root, _ = box
    original = mail(svc, aid, 1)
    parser = argparse.ArgumentParser()
    parser.set_defaults(config=str(tmp_path / "isolated.yaml"))
    history.add_cli(parser.add_subparsers(dest="command"))

    def execute(action, *opts):
        args = parser.parse_args(["history", action, "--root", str(root), "--account", str(aid), *opts])
        assert args.func(args) == 0
        return json.loads(capsys.readouterr().out)

    captured = execute("capture", "--compression", "zstd")
    assert captured["compression"] == "zstd"
    point = captured["point"]
    assert execute("list")[0]["point"] == point
    assert execute("browse", "--point", point)["total"] == 1
    assert execute("verify", "--point", point)["ok"]
    remove(svc, original)
    assert execute("compare", "--point", point)["removed"] == 1
    forecast = execute("restore", "--point", point)
    assert forecast["planned"] == 1
    assert not svc.db.count_messages(aid)
    assert execute("restore", "--point", point, "--apply", "--expected-plan", forecast["plan_hash"])["restored"] == 1


@pytest.mark.parametrize("kind", ["dir", "rsync"])
def test_small_mailbox_block_and_read_only_preview(box, kind):
    svc, aid, dest, _ = box
    svc.set_rt("replica", "target", kind)
    svc.set_rt("replica", "include_db", False)
    svc.set_rt("replica", "dir_path", str(dest))
    if kind == "rsync":
        if not shutil.which("rsync"):
            pytest.skip("нет rsync")
        svc.replica_allow_local_rsync = True
        svc.set_rt("replica", "rsync_dest", str(dest))
    single = mail(svc, aid, 1)
    other = account(svc, "other")
    for uid in range(1, 12):
        mail(svc, other, uid)
    assert runner.ReplicaRunner(svc).run()["status"] == "success"
    remove(svc, single)
    before = {p: p.read_bytes() for p in dest.rglob("*") if p.is_file()}
    status = runner.status(svc)
    preview = runner.preview_deletions(svc)
    assert preview["blocked"] and preview["total"] == 1 and preview["limit"] == 0
    assert preview["items"][0]["account_id"] == aid
    assert runner.status(svc) == status
    assert {p: p.read_bytes() for p in dest.rglob("*") if p.is_file()} == before
    result = runner.ReplicaRunner(svc).run()
    assert result["deletions_blocked"] == 1 and not result["files_deleted"]
    assert runner.ReplicaRunner(svc, allow_mass_delete=True).run()["files_deleted"] == 1
    assert runner.preview_deletions(svc)["total"] == 0


def test_snapshot_protection_in_preview(box):
    svc, aid, dest, _ = box
    svc.set_rt("replica", "dir_path", str(dest))
    original = mail(svc, aid, 1)
    runner.ReplicaRunner(svc).run()
    remove(svc, original)
    result = runner.preview_deletions(svc)
    assert result["total"] == 0 and result["protected"] == 1 and not result["blocked"]
    assert result["items"][0]["protected"]
