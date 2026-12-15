# ruff: noqa: F811 -- импортированные фикстуры pytest
"""Проверки восстановления и копирования на синтетических данных в tmp_path."""
import errno
import gzip
import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from review_fixtures import cfg, services  # noqa: F401

from mailarchiver import drill, models, settings_backup
from mailarchiver.errors import MailArchiverError, ReplicaError, StorageError
from mailarchiver.replica import generation, runner, snapshots
from mailarchiver.replica.targets import DirTarget, RsyncTarget, parse_rsync_stats
from mailarchiver.web.api_state import _replica_alert


@pytest.fixture
def archive(services, tmp_path):
    dest = tmp_path / "replica"
    dest.mkdir()
    for key, value in {
        "enabled": True, "target": "dir", "dir_path": str(dest), "db_snapshot_keep": 1,
        "mirror_deletions": True, "include_db": True,
    }.items():
        services.set_rt("replica", key, value)
    account = services.db.create_account(models.Account(
        name="Synthetic", host="example.invalid", username="b@example.invalid", password="dummy",
    ))
    raw = b"From: a@example.invalid\r\nTo: b@example.invalid\r\nSubject: Hello\r\n\r\nHello\r\n"
    rel, digest, size = services.store.store_message(account, "INBOX", "/", 1, raw)
    services.db.add_message_index(
        account, "INBOX", 1, 1, "<1@example.invalid>", size, "2020-01-01T00:00:00+00:00",
        "", rel, digest,
    )
    return services, dest, Path(services.store.message_path(account, rel))


def run(svc, **options):
    """Явный отказ допустим при недоступности данных."""
    try:
        return runner.ReplicaRunner(svc, **options).run()["status"]
    except MailArchiverError:
        return "failed"


def test_drill_reports_missing_snapshot(archive):
    svc, _, _ = archive
    svc.set_rt("replica", "enabled", False)
    svc.set_rt("drill", "snapshot", True)
    result = drill.run(svc)
    assert result["checked"] == 1 and not result["ok"]
    assert not result["snapshot"]["name"] and "снимок" in result["summary"].lower()
    svc.set_rt("replica", "db_snapshot_keep", 0)
    assert drill.run(svc)["ok"]


@pytest.fixture
def failed_upload(archive, monkeypatch):
    svc, dest, _ = archive
    assert run(svc) == "success"
    first = next((dest / "db").glob("*.db.gz"))
    old_ok = svc.db.get_meta("replica_last_ok")
    snapshots.make_snapshot(svc)
    put = DirTarget.put

    def no_space(target, rel, path):
        if rel.startswith("db/"):
            raise OSError(errno.ENOSPC, "Сбой записи снимка")
        return put(target, rel, path)

    monkeypatch.setattr(DirTarget, "put", no_space)
    assert run(svc) != "success"
    return svc, first, old_ok


def test_keep_last_signed_copy_after_failed_upload(failed_upload):
    svc, first, _ = failed_upload
    assert first.exists(), "При отказе записи нового снимка удалён единственный прежний снимок на реплике"
    assert snapshots.verify_signature(svc.db.secret, str(first))["status"] == "ok"


def test_partial_run_does_not_advance_last_success(failed_upload):
    svc, _, old_ok = failed_upload
    assert svc.db.get_meta("replica_last_ok") == old_ok, "Ошибка загрузки обновила время успешной копии"


def test_partial_run_shows_dashboard_alert(failed_upload):
    svc, _, _ = failed_upload
    assert _replica_alert(svc), "Сводка скрывает неудачную отправку снимка и подписи"


def test_no_plain_snapshot_when_encryption_key_is_missing(archive):
    svc, dest, _ = archive
    svc.set_rt("storage", "encrypt", True)
    svc.apply_runtime_settings(generate_key=True, strict=True)
    key = Path(svc.storage_key_path())
    key.rename(key.with_suffix(".offline"))
    svc.apply_runtime_settings()
    assert svc.store.encryption_blocked and svc.rt("storage", "encrypt")
    status = run(svc)
    assert not list((dest / "db").glob("*.db.gz")), "При потере ключа на реплику ушла незашифрованная БД"
    assert not list(Path(snapshots.snapshot_dir(svc.cfg)).glob("*.db.gz"))
    assert status != "success"


def test_incomplete_local_scan_keeps_remote_mail(archive, monkeypatch):
    svc, dest, msg = archive
    assert run(svc) == "success"
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    real_stat = os.stat

    def fail_stat(path, *args, **kwargs):
        if str(path) == str(msg):
            raise OSError(errno.EIO, "Сбой чтения метаданных письма")
        return real_stat(path, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "stat", fail_stat)
        status = run(svc)
    assert msg.exists() and remote.exists(), "Сбой stat принят за удаление оригинала и уничтожил резервное письмо"
    assert status != "success"


def test_mail_folder_on_symlink_does_not_lose_remote_copy(archive):
    svc, dest, msg = archive
    assert run(svc) == "success"
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    inbox = msg.parent.parent
    moved = dest.parent / "other-disk"
    inbox.rename(moved)
    try:
        inbox.symlink_to(moved, target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip("В окружении нельзя создать символическую ссылку")
    assert msg.is_file()
    assert run(svc) == "success"
    assert remote.is_file(), "Переезд папки на другой диск через ссылку привёл к удалению письма на реплике"


def test_include_db_false_keeps_existing_local_snapshot_private(archive):
    svc, dest, _ = archive
    snapshots.make_snapshot(svc)
    svc.set_rt("replica", "include_db", False)
    assert run(svc) == "success"
    assert not list((dest / "db").glob("*")), "Ранее сделанный снимок отправился при include_db=false"


def test_zero_keep_disables_automatic_database_snapshots(archive):
    svc, dest, _ = archive
    svc.set_rt("replica", "db_snapshot_keep", 0)
    assert run(svc) == "success"
    assert not snapshots.list_snapshots(svc.cfg), "При db_snapshot_keep=0 автоматически создан снимок"
    assert not list((dest / "db").glob("*"))


def test_full_verification_detects_same_length_damage(archive):
    """Предлагаемая проверка целостности содержимого реплики."""
    svc, dest, msg = archive
    assert run(svc) == "success"
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    remote.write_bytes(b"X" * msg.stat().st_size)
    status = run(svc, force_verify=True)
    assert status != "success" or remote.read_bytes() == msg.read_bytes(), (
        "Полная сверка сообщила об успехе при повреждении файла той же длины"
    )


def test_restore_latest_replica_after_retention(archive, tmp_path):
    """Смоделировать очистку между двумя прогонами за десять минут."""
    svc, dest, msg = archive
    assert run(svc) == "success"
    row = svc.db.query_one("SELECT id, account_id, stored_path FROM messages")
    assert svc.store.delete_message(row["account_id"], row["stored_path"])
    assert svc.db.retire_message_indexes([row["id"]]) == 1
    assert not msg.exists()
    if run(svc) != "success":
        return
    restored = tmp_path / "restored"
    runner.pull(DirTarget(str(dest)), str(restored), echo=lambda _: None)
    snapshot = snapshots.list_snapshots(SimpleNamespace(data_dir=str(restored)))[0]
    assert snapshots.verify_signature(svc.db.secret, snapshot["path"])["status"] == "ok"
    db_path = restored / "test.db"
    snapshots.restore_snapshot(snapshot["path"], str(db_path))
    with closing(sqlite3.connect(db_path)) as db:
        for account, rel in db.execute("SELECT account_id, stored_path FROM messages"):
            path = restored / "mailboxes" / f"account_{account}" / rel
            assert path.exists(), "Последний подписанный снимок указывает на уже удалённый файл письма"


def test_unavailable_source_does_not_create_empty_sqlite_snapshot(archive):
    svc, _, _ = archive
    old = snapshots.make_snapshot(svc)
    source = Path(svc.cfg.db_path)
    source.rename(source.with_suffix(".offline"))
    try:
        snapshots.make_snapshot(svc)
    except (StorageError, sqlite3.Error, OSError):
        pass
    assert Path(old["path"]).exists(), "Пустая свежесозданная SQLite заменила пригодный снимок"
    assert not source.exists(), "Чтение не должно создавать новый исходный файл БД"


def test_restore_rename_failure_retains_active_database(archive, tmp_path, monkeypatch):
    svc, _, _ = archive
    snap = snapshots.make_snapshot(svc)
    current = tmp_path / "current.db"
    saved = tmp_path / "previous.db"
    with closing(sqlite3.connect(current)) as db:
        db.execute("CREATE TABLE sentinel(id INTEGER)")
        db.commit()
    before = current.read_bytes()
    real_replace = os.replace

    def fail_publish(src, dst):
        if str(dst) == str(current) and str(src) != str(saved):
            raise OSError(errno.EIO, "Сбой публикации развёрнутой базы")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_publish)
    with pytest.raises(StorageError):
        snapshots.restore_snapshot(snap["path"], str(current), keep_as=str(saved))
    assert current.exists(), "При отказе последнего переименования рабочая БД исчезла с прежнего пути"
    assert current.read_bytes() == before


def test_password_protected_copy_available_after_enabling_password(archive):
    """Предлагаемое требование к первому прогону после смены режима копирования."""
    svc, dest, _ = archive
    assert not settings_backup.save_daily(svc)["password"]
    password = "synthetic-only-password"
    svc.set_rt("settings_backup", "password", password)
    assert run(svc) == "success"
    files = list((dest / "settings").glob("daily-*.json"))
    assert files, "Свежая локальная копия отложила первую переносимую копию даже после установки пароля"
    assert settings_backup.open_backup(files[0].read_bytes(), password=password)["secrets"]


def test_password_rotation_makes_new_daily_backup(archive):
    svc, _, _ = archive
    svc.set_rt("settings_backup", "password", "synthetic-old-pass")
    old = settings_backup.maybe_daily(svc)
    assert settings_backup.maybe_daily(svc) is None
    svc.set_rt("settings_backup", "password", "synthetic-new-pass")
    new = settings_backup.maybe_daily(svc)
    assert old["name"] != new["name"]
    data = settings_backup.read_auto(svc.cfg, new["name"])
    assert settings_backup.open_backup(data, password="synthetic-new-pass")["secrets"]


def test_failed_signature_and_failed_readback_are_retried(archive, monkeypatch):
    svc, dest, _ = archive
    svc.set_rt("replica", "verify_every_days", 0)
    assert run(svc) == "success"
    previous = next((dest / "db").glob("*.db.gz"))
    old_generation = (dest / generation.NAME).read_bytes()
    last_verify = svc.db.get_meta("replica_last_verify")
    snap = snapshots.make_snapshot(svc)
    new = dest / "db" / snap["name"]
    put = DirTarget.put

    def fail_sig(target, rel, path):
        if rel.endswith(".sig"):
            raise FileNotFoundError(path)
        return put(target, rel, path)

    def damage(target, rel, path):
        size = put(target, rel, path)
        if rel.endswith(".db.gz"):
            new.write_bytes(b"x" * size)
        return size

    with monkeypatch.context() as scoped:
        scoped.setattr(DirTarget, "put", fail_sig)
        assert run(svc, force_verify=True) == "partial"
        assert previous.is_file() and not new.exists()
        scoped.setattr(DirTarget, "put", damage)
        assert run(svc) == "partial"
        assert previous.is_file() and (dest / generation.NAME).read_bytes() == old_generation
        assert svc.db.get_meta("replica_last_verify") == last_verify
    result = runner.ReplicaRunner(svc).run()
    assert result["verified"] and result["status"] == "success"
    assert not previous.exists()
    assert snapshots.verify_signature(svc.db.secret, str(new))["status"] == "ok"


def test_drill_reads_actual_replica_and_rejects_replay(archive):
    svc, dest, msg = archive
    assert run(svc) == "success"
    genuine = (dest / generation.NAME).read_bytes()
    result = drill.run(svc)
    assert result["ok"], result
    assert result["snapshot"]["replica"]["checked"] == 1
    assert result["snapshot"]["replica"]["indexed"] == 1
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    remote.write_bytes(b"!" * msg.stat().st_size)
    bad = drill.run(svc)
    assert not bad["ok"] and "внешняя копия" in bad["summary"]
    assert run(svc, force_verify=True) == "success"
    assert drill.run(svc)["ok"]
    (dest / generation.NAME).write_bytes(genuine)
    stale = drill.run(svc)
    assert not stale["ok"] and "Поколение" in stale["summary"]
    forged = json.loads(genuine)
    forged["body"]["index"]["count"] += 1
    (dest / generation.NAME).write_text(json.dumps(forged))
    assert "подпись описи" in drill.run(svc)["summary"]


def test_drill_rechecks_private_copy_of_remote_database(archive):
    svc, dest, _ = archive
    assert run(svc) == "success"
    db = next((dest / "db").glob("*.db.gz"))
    db.write_bytes(b"0" * db.stat().st_size)
    bad = drill.run(svc)
    assert not bad["ok"] and "Подпись не совпадает" in bad["summary"]
    assert run(svc, force_verify=True) == "success"
    assert drill.run(svc)["ok"]


def test_restore_resumes_with_correct_contents(archive, tmp_path):
    svc, dest, msg = archive
    assert run(svc) == "success"
    out = tmp_path / "restored"
    target = DirTarget(str(dest))
    runner.pull(target, str(out))
    restored = next((out / "mailboxes").glob("**/cur/*"))
    restored.write_bytes(b"?" * msg.stat().st_size)
    assert runner.pull(target, str(out))["files"] == 1
    assert restored.read_bytes() == msg.read_bytes()
    assert runner.pull(target, str(out))["files"] == 0


def test_local_corruption_cannot_overwrite_good_remote(archive):
    svc, dest, msg = archive
    assert run(svc) == "success"
    before = msg.read_bytes()
    msg.write_bytes(b"0" * len(before))
    assert run(svc, force_verify=True) == "failed"
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    assert remote.read_bytes() == before
    msg.unlink()
    assert run(svc, allow_mass_delete=True) == "failed"
    assert remote.read_bytes() == before


def test_retention_blocks_generation_even_if_started_after_scan(archive, monkeypatch):
    svc, dest, _ = archive
    assert run(svc) == "success"
    old = (dest / generation.NAME).read_bytes()
    original = runner.ReplicaRunner._put_readme

    def overlap(self, target):
        original(self, target)
        svc.db.execute("INSERT INTO retention_batches(token,account_id,paths) VALUES('test',1,'[]')")

    monkeypatch.setattr(runner.ReplicaRunner, "_put_readme", overlap)
    assert run(svc) == "failed"
    assert (dest / generation.NAME).read_bytes() == old


@pytest.mark.parametrize("kind", ["dir", "rsync"])
def test_old_snapshot_holds_mail_until_rotated(archive, kind):
    svc, dest, _ = archive
    if kind == "rsync":
        if not shutil.which("rsync"):
            pytest.skip("нет rsync")
        svc.replica_allow_local_rsync = True
        svc.set_rt("replica", "target", kind)
        svc.set_rt("replica", "rsync_dest", str(dest))
    svc.set_rt("replica", "db_snapshot_keep", 2)
    assert run(svc) == "success"
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    row = svc.db.query_one("SELECT id, account_id, stored_path FROM messages")
    assert svc.store.delete_message(row["account_id"], row["stored_path"])
    svc.db.retire_message_indexes([row["id"]])
    snapshots.make_snapshot(svc)
    assert run(svc, force_verify=True) == "success"
    assert remote.exists()
    snapshots.make_snapshot(svc)
    # Из оставшихся поколений ссылка ушла, но удаление последнего письма требует подтверждения.
    assert run(svc) == "partial" and remote.exists()
    assert run(svc, allow_mass_delete=True) == "success"
    assert not remote.exists()


def test_rsync_failure_does_not_start_cleanup(archive, monkeypatch):
    svc, dest, _ = archive
    target = RsyncTarget(str(dest), local_ok=True)
    ops = []

    def sync(src, group, **kwargs):
        ops.append((group, kwargs.get("delete", False), kwargs.get("dry_run", False)))
        return (24, "vanished") if group == "db" else (0, "")

    monkeypatch.setattr(target, "sync_dir", sync)
    monkeypatch.setattr(target, "run", lambda *a, **kw: pytest.fail("неожиданный вызов внешнего rsync"))
    monkeypatch.setattr(runner, "build_target", lambda *args: target)
    monkeypatch.setattr(runner.ReplicaRunner, "_ensure_marker", lambda *_: True)
    with pytest.raises(ReplicaError, match="снимки базы"):
        runner.ReplicaRunner(svc).run()
    assert any(group == "db" for group, _, _ in ops)
    assert not any(delete and not preview for _, delete, preview in ops)
    stats = parse_rsync_stats("Number of files transferred: 2\n*deleting a/letter\n*deleting a/\n")
    assert stats["files"] == 2 and stats["deleted"] == 1


@pytest.mark.parametrize("kind", ["dir", "rsync"])
def test_enabling_encryption_does_not_forward_recent_plain_database(archive, kind):
    svc, dest, _ = archive
    if kind == "rsync":
        if not shutil.which("rsync"):
            pytest.skip("нет rsync")
        svc.replica_allow_local_rsync = True
        svc.set_rt("replica", "target", kind)
        svc.set_rt("replica", "rsync_dest", str(dest))
    svc.set_rt("replica", "db_snapshot_keep", 2)
    snapshots.make_snapshot(svc)
    svc.set_rt("storage", "encrypt", True)
    svc.apply_runtime_settings(generate_key=True, strict=True)
    assert run(svc) == "success"
    assert not list((dest / "db").glob("*.db.gz"))
    assert len(list((dest / "db").glob("*.db.gz.enc"))) == 1


def test_pg_inventory_uses_copy_column_names_and_escaped_paths(tmp_path):
    path = tmp_path / "index.sql.gz"
    with gzip.open(path, "wb") as out:
        out.write(b'COPY "archive"."messages" ("sha256", "stored_path", "account_id") FROM stdin;\n'
                  b'abc\tinbox/cur/a\\\\b\\t.eml\t42\n'
                  b'\\N\t\\N\t43\n\\.\n-- PostgreSQL database dump complete\n')
    rows = []
    snapshots.check_pg_snapshot(str(path), on_message=lambda *row: rows.append(row))
    assert rows == [(42, "inbox/cur/a\\b\t.eml", "abc")]


@pytest.mark.parametrize("keep", [True, False])
def test_reopen_failure_rolls_back_database_and_sidecars(archive, tmp_path, monkeypatch, keep):
    svc, _, _ = archive
    snapshot = snapshots.make_snapshot(svc)
    dest = str(tmp_path / "db")
    files = {suffix: os.urandom(32) for suffix in ("", "-wal", "-shm", "-journal")}
    for suffix, data in files.items():
        Path(dest + suffix).write_bytes(data)
    original = snapshots._read_sqlite

    def fail(path, **options):
        if path == dest:
            raise sqlite3.DatabaseError("reopen failed")
        return original(path, **options)

    monkeypatch.setattr(snapshots, "_read_sqlite", fail)
    with pytest.raises(StorageError):
        snapshots.restore_snapshot(snapshot["path"], dest, keep_as=str(tmp_path / "saved") if keep else None)
    for suffix, data in files.items():
        assert Path(dest + suffix).read_bytes() == data


def test_existing_but_foreign_sqlite_cannot_replace_last_snapshot(archive):
    svc, _, _ = archive
    assert run(svc) == "success"
    old = snapshots.list_snapshots(svc.cfg)[0]
    source = Path(svc.cfg.db_path)
    source.rename(source.with_suffix(".offline"))
    try:
        with closing(sqlite3.connect(source)) as other:
            other.execute("CREATE TABLE unrelated(id INTEGER)")
            other.commit()
        with pytest.raises(StorageError):
            snapshots.make_snapshot(svc)
        assert Path(old["path"]).exists()
    finally:
        source.with_suffix(".offline").replace(source)


@pytest.mark.parametrize("kind", ["dir", "rsync"])
def test_disabling_db_does_not_break_prior_external_snapshot(archive, kind):
    svc, dest, _ = archive
    if kind == "rsync":
        if not shutil.which("rsync"):
            pytest.skip("нет rsync")
        svc.replica_allow_local_rsync = True
        svc.set_rt("replica", "target", kind)
        svc.set_rt("replica", "rsync_dest", str(dest))
    assert run(svc) == "success"
    old = next((dest / "db").glob("*.db.gz"))
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    row = svc.db.query_one("SELECT id, account_id, stored_path FROM messages")
    assert svc.store.delete_message(row["account_id"], row["stored_path"])
    svc.db.retire_message_indexes([row["id"]])
    svc.set_rt("replica", "include_db", False)
    assert run(svc) == "success"
    assert old.is_file() and remote.is_file()
