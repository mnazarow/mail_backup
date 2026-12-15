"""Проверки сбоев при создании и разворачивании снимков без внешних служб."""
# ruff: noqa: F811
import errno
import gzip
import io
import json
import os
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mailarchiver import settings_backup as settings
from mailarchiver.errors import ReplicaError, StorageError, ValidationError
from mailarchiver.replica import snapshots as snap, targets
from review_fixtures import cfg, services  # noqa: F401

END = b"-- PostgreSQL database dump complete\n"
COPY = b'COPY "archive"."messages" ("sha256", "stored_path", "account_id") FROM stdin;\n'
DATA = b"abc\tinbox/cur/test\t42\n\\N\tinbox/cur/tab\\tname\t17\nbbb\t\\N\t23\n"
DUMP = b"SET client_encoding = 'UTF8';\n" + COPY + DATA + b"\\.\n" + END


@pytest.mark.parametrize("rc,content", [(0, DUMP), (0, COPY), (2, DUMP)])
def test_pg_dump_stream_and_version_check(tmp_path, monkeypatch, rc, content):
    pytest.importorskip("psycopg")
    svc = SimpleNamespace(cfg=SimpleNamespace(db_url="postgresql://example.invalid/arc?schema=archive"))
    dest = str(tmp_path / "db.sql.gz")
    stream = io.BytesIO(content)

    def spawn(cmd, stdout, stderr, env):
        assert "--schema=archive" in cmd and "--format=plain" in cmd
        if rc:
            stderr.write(b"version mismatch")
        return SimpleNamespace(stdout=stream, wait=lambda: rc)

    monkeypatch.setattr(snap.shutil, "which", lambda name: "/test/" + name)
    monkeypatch.setattr(snap.subprocess, "Popen", spawn)
    if rc or content != DUMP:
        with pytest.raises(StorageError, match="version mismatch" if rc else "оборвалась"):
            snap._pg_dump(svc, dest)
    else:
        snap._pg_dump(svc, dest)
        assert gzip.decompress(Path(dest).read_bytes()) == DUMP
    assert stream.closed


def test_pg_tools_missing(monkeypatch):
    monkeypatch.setattr(snap.shutil, "which", lambda name: None)
    with pytest.raises(StorageError, match="pg_dump"):
        snap.pg_tool("pg_dump")


def test_pg_index_columns_escapes_and_nulls(tmp_path):
    path = tmp_path / "db.sql.gz"
    path.write_bytes(gzip.compress(DUMP))
    messages = []
    svc = SimpleNamespace(store=SimpleNamespace(cipher=None))
    snap.visit_messages(svc, dict(path=str(path), kind="postgresql"), lambda *r: messages.append(r))
    assert messages == [(42, "inbox/cur/test", "abc"), (17, "inbox/cur/tab\tname", "")]
    assert snap.check_pg_snapshot(str(path)) == {"messages": 3}


@pytest.mark.parametrize("payload", [b"not gzip", gzip.compress(END),
                                     gzip.compress(DUMP[:-len(END)]), gzip.compress(DUMP)[:-6]])
def test_pg_snapshot_incomplete_or_missing_index(tmp_path, payload):
    path = tmp_path / "db.sql.gz"
    path.write_bytes(payload)
    with pytest.raises(StorageError):
        snap.check_pg_snapshot(str(path), on_message=lambda *r: None)


def test_pg_restore_copy_stream_and_interruption():
    cur = Mock()
    buf = io.BytesIO()
    cur.copy.return_value = nullcontext(buf)
    state = {"total": 0, "tail": b""}
    snap._run_dump(cur, iter(DUMP.splitlines(True)), snap._DumpGuard(), state)
    cur.execute.assert_called_once()
    assert cur.execute.call_args.kwargs == {"binary": True}
    cur.copy.assert_called_once()
    assert buf.getvalue() == DATA and state == {"total": len(DUMP), "tail": DUMP}
    with pytest.raises(StorageError, match="COPY"):
        snap._run_dump(cur, iter([COPY]), snap._DumpGuard(), {"total": 0, "tail": b""})


def test_prune_failure_preserves_signed_pair_then_retries(cfg, monkeypatch):
    folder = Path(snap.snapshot_dir(cfg))
    assert snap.prune(cfg, 0) == 0
    folder.mkdir(exist_ok=True)
    old, new, invalid = [folder / f"mailarchiver-{day}T000000Z.db.gz"
                         for day in ("20250101", "20250102", "20251399")]
    sig = Path(str(old) + ".sig")
    for f in (old, new, invalid, sig):
        f.touch()
    unlink = os.unlink

    def remove(path, *args, **kwargs):
        if Path(path) == denied:
            raise PermissionError("read only")
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", remove)
    denied = old
    assert snap.prune(cfg, 1) == 0 and old.exists() and sig.exists()
    denied = sig
    assert snap.prune(cfg, 1) == 1 and not old.exists() and sig.exists()
    denied = None
    assert snap.prune(cfg, 1) == 0 and not sig.exists()
    assert new.exists() and invalid.exists()


def test_snapshot_list_strict_and_cleanup(cfg, monkeypatch):
    folder = Path(snap.snapshot_dir(cfg))
    folder.mkdir(exist_ok=True)
    path = folder / "mailarchiver-20250101T000000Z.db.gz"
    path.touch()
    (folder / ".tmp-file").touch()
    (folder / ".tmp-dir").mkdir()
    snap._clean_leftovers(str(folder))
    assert not (folder / ".tmp-file").exists() and (folder / ".tmp-dir").is_dir()
    monkeypatch.setattr(os.path, "getsize", Mock(side_effect=PermissionError))
    assert snap.list_snapshots(cfg) == []
    with pytest.raises(PermissionError):
        snap.list_snapshots(cfg, strict=True)


@pytest.mark.parametrize("value", [0, -1, "bad", None])
def test_daily_disabled_or_invalid(value):
    assert snap.maybe_daily_snapshot(SimpleNamespace(rt=lambda *args: value)) is None


def test_sqlite_restore_without_hardlinks_and_backup_collision(services, tmp_path, monkeypatch):
    info = snap.make_snapshot(services)
    dest, backup = tmp_path / "live.db", tmp_path / "previous.db"
    dest.write_bytes(b"previous")
    stale = tmp_path / "previous.db-wal"
    stale.write_bytes(b"stale")
    with pytest.raises(StorageError, match="уже существует"):
        snap.restore_snapshot(info["path"], str(dest), keep_as=str(backup))
    assert dest.read_bytes() == b"previous" and stale.read_bytes() == b"stale"
    stale.unlink()
    monkeypatch.setattr(os, "link", Mock(side_effect=OSError("unsupported")))
    snap.restore_snapshot(info["path"], str(dest), keep_as=str(backup))
    assert backup.read_bytes() == b"previous"
    assert dest.read_bytes().startswith(b"SQLite format 3")


def test_sqlite_failed_reopen_removes_first_publication(tmp_path, monkeypatch):
    src, dest = tmp_path / "new", tmp_path / "live"
    src.touch()
    monkeypatch.setattr(snap, "_check_sqlite", Mock(side_effect=StorageError("failed")))
    with pytest.raises(StorageError, match="failed"):
        snap._publish_sqlite(str(src), str(dest), None)
    assert not dest.exists()


@pytest.mark.parametrize("root", ["", "relative/path"])
def test_dir_requires_absolute_root(root):
    with pytest.raises(ReplicaError):
        targets.DirTarget(root)


@pytest.mark.parametrize("error,match", [(PermissionError(), "прав на запись"),
                                          (OSError(errno.EROFS, "ro"), "только для чтения"),
                                          (OSError(errno.EIO, "io"), "Не удалось записать")])
def test_marker_write_errors_preserve_previous_marker(tmp_path, monkeypatch, error, match):
    target = targets.DirTarget(str(tmp_path))
    marker = tmp_path / targets.MARKER_NAME
    marker.write_bytes(b"{")
    with pytest.raises(ReplicaError, match="не читается"):
        target.read_marker()
    monkeypatch.setattr(os, "replace", Mock(side_effect=error))
    with pytest.raises(ReplicaError, match=match):
        target.write_marker({"app": "test"})
    assert marker.read_bytes() == b"{"


def test_dir_copy_interrupted_then_retry_without_timestamps(tmp_path, monkeypatch):
    root = tmp_path / "external"
    root.mkdir()
    target = targets.DirTarget(str(root))
    src, dest = tmp_path / "src", tmp_path / "dest"
    src.write_bytes(b"new")
    (root / "a").write_bytes(b"old")
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", Mock(side_effect=PermissionError))
        with pytest.raises(PermissionError):
            target.put("a", str(src))
    assert (root / "a").read_bytes() == b"old" and not (root / "a.part").exists()
    monkeypatch.setattr(os, "utime", Mock(side_effect=PermissionError))
    assert target.put("a", str(src)) == target.get("a", str(dest)) == 3
    assert dest.read_bytes() == b"new"
    (root / "directory").mkdir()
    assert target.delete(["missing", "directory", "a"]) == ["directory"]
    monkeypatch.setattr(os, "statvfs", Mock(side_effect=OSError), raising=False)
    assert target.free_bytes() is None


def test_cancel_rsync_waits_for_unresponsive_child(tmp_path, monkeypatch):
    target = targets.RsyncTarget(str(tmp_path), local_ok=True)
    proc = Mock()
    proc.wait.side_effect = [subprocess.TimeoutExpired("rsync", 1),
                             subprocess.TimeoutExpired("rsync", 10), -9]
    monkeypatch.setattr(target, "require_tools", lambda remote: None)
    monkeypatch.setattr(targets.subprocess, "Popen", Mock(return_value=proc))
    assert target.run(["--list-only"], cancel=lambda: True) == (-1, "")
    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()
    assert proc.wait.call_count == 3


def test_rsync_ambiguous_marker_and_failed_writes(tmp_path, monkeypatch):
    target = targets.RsyncTarget(str(tmp_path), local_ok=True)
    run = Mock(side_effect=[(0, ""), (0, "drwx 1 date time other folder\n"),
                            (23, "Permission denied"), (0, ""), (23, "Permission denied")])
    monkeypatch.setattr(target, "run", run)
    try:
        assert target.read_marker()["raw"]
        assert not target.is_empty()
        for count in (3, 5):
            with pytest.raises(ReplicaError):
                target.write_marker({"id": "test"})
            assert run.call_count == count
    finally:
        target.close()


def test_s3_prefix_marker_and_partial_delete(monkeypatch):
    client = Mock()
    monkeypatch.setattr(targets, "S3Client", lambda cfg: client)
    target = targets.S3Target(None, "/archive")
    client.get_bytes.return_value = b"\xff"
    assert target.read_marker()["raw"]
    client.list.return_value = [("archive/" + targets.MARKER_NAME, 12), ("archive/db/a", 0)]
    assert not target.is_empty()
    assert list(target.list("")) == [("db/a", 0)]
    client.head.side_effect = [0, None]
    assert target.exists("db/a") and not target.exists("db/b")
    client.delete_many.return_value = ["archive/db/b"]
    assert target.delete(["db/a", "db/b"]) == ["db/b"]
    client.delete_many.assert_called_once_with(["archive/db/a", "archive/db/b"])


def _settings_bytes(**changes):
    doc = dict(format=settings.FORMAT, version=settings.FORMAT_VERSION)
    return json.dumps({**doc, **changes}).encode()


@pytest.mark.parametrize("payload", [
    b"", b"\xff", _settings_bytes(version="invalid"), _settings_bytes(sections=[]),
    _settings_bytes(encrypted=True, cipher="unknown"),
    *[_settings_bytes(encrypted=True, cipher="aes-256-gcm", kdf={"name": name})
      for name in ("unknown", "local", "scrypt")],
])
def test_settings_bad_headers(payload):
    with pytest.raises(settings.BackupError):
        settings.open_backup(payload)


def test_settings_size_and_auto_index(cfg, monkeypatch):
    folder = Path(settings.auto_dir(cfg))
    folder.mkdir(exist_ok=True)
    (folder / "foreign.json").touch()
    (folder / "daily-20251301-000000.json").touch()
    name = "daily-20250101-000000.json"
    with pytest.raises(ValidationError):
        settings.read_auto(cfg, name)
    (folder / name).write_bytes(_settings_bytes(sections={}))
    assert [x["name"] for x in settings.list_auto(cfg)] == [name]
    monkeypatch.setattr(os.path, "getsize", Mock(side_effect=PermissionError))
    assert settings.list_auto(cfg) == []
    monkeypatch.setattr(settings, "MAX_FILE_BYTES", 10)
    with pytest.raises(settings.BackupError, match="слишком большой"):
        settings.read_auto(cfg, name)


@pytest.mark.parametrize("key,raw", [
    ("conditions", "{"), ("conditions", "{}"), ("actions", "[]"),
    ("conditions", '[{"field":"unknown"}]'), ("conditions", '[{"field":"from","op":"bad"}]'),
    ("actions", '[{"type":"unknown"}]'),
])
def test_backup_rule_rejects_invalid_conditions_and_actions(key, raw):
    with pytest.raises(ValidationError):
        settings._clean_rule({key: raw})


def test_backup_rule_cleanup_is_idempotent():
    values = dict(name="  ", match="bad", conditions=json.dumps([
        dict(field="subject", op="contains", value="a" * 400, unknown=True)]),
        actions=json.dumps([dict(type="move", folder="x" * 800), dict(type="read", unknown=True)]))
    settings._clean_rule(values)
    assert values["match"] == "all" and values["name"] == "Правило"
    assert json.loads(values["conditions"]) == [dict(field="subject", op="contains", value="a" * 300)]
    assert json.loads(values["actions"]) == [dict(type="move", folder="x" * 500), dict(type="read")]
    cleaned = values.copy()
    settings._clean_rule(values)
    assert values == cleaned


def test_cli_settings_rollback_even_if_live_reload_fails(services):
    cli = SimpleNamespace(db=services.db)
    plan = {"replica.parallel": 3, "replica.db_snapshot_keep": 7}
    previous = cli.db.raw_settings(plan.keys())
    result = settings._save_settings(cli, plan)
    assert result["changed"] == sorted(plan) and cli.db.raw_settings(plan.keys()) != previous
    cli.apply_runtime_settings = Mock(side_effect=RuntimeError("offline"))
    settings._undo_settings(cli, result["snapshot"])
    cli.apply_runtime_settings.assert_called_once()
    assert cli.db.raw_settings(plan.keys()) == previous


PG_URL = "postgresql://example.invalid/db?schema=service"
PG_DUMP = b'CREATE SCHEMA "archive";\n' + DUMP


@pytest.fixture
def fake_pg(monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    from mailarchiver import pgcompat

    conn, cur, engine, session = Mock(), Mock(), Mock(), Mock()
    conn.cursor.return_value = nullcontext(cur)
    cur.copy.return_value = nullcontext(io.BytesIO())
    session.execute.return_value.fetchone.return_value = (1,)
    connect = Mock(return_value=conn)
    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(pgcompat, "Engine", Mock(return_value=engine))
    monkeypatch.setattr(pgcompat, "Session", Mock(return_value=session))
    return SimpleNamespace(conn=conn, cur=cur, session=session, engine=engine,
                           connect=connect, driver=psycopg)


@pytest.mark.parametrize("tables", [0, 1])
def test_pg_restore_renames_only_after_complete_dump(tmp_path, fake_pg, tables):
    path = tmp_path / "db.sql.gz"
    path.write_bytes(gzip.compress(PG_DUMP))
    fake_pg.session.execute.return_value.fetchone.return_value = (tables,)
    assert snap.restore_pg_snapshot(str(path), PG_URL, keep_as="previous") == len(PG_DUMP)
    commands = [call.args[0] for call in fake_pg.cur.execute.call_args_list]
    expected = ('ALTER SCHEMA "service" RENAME TO "previous"' if tables
                else 'DROP SCHEMA IF EXISTS "service" RESTRICT')
    assert commands[1] == expected
    assert commands[-1] == 'ALTER SCHEMA "archive" RENAME TO "service"'
    fake_pg.conn.commit.assert_called_once()
    fake_pg.conn.rollback.assert_not_called()
    fake_pg.conn.close.assert_called_once()
    fake_pg.engine.close.assert_called_once()


@pytest.mark.parametrize("mode", ["truncated", "disconnected"])
def test_pg_restore_rolls_back_preserving_original_error(tmp_path, fake_pg, mode):
    path = tmp_path / "db.sql.gz"
    if mode == "truncated":
        path.write_bytes(gzip.compress(PG_DUMP[:-len(END)]))
        expected = "оборван"
    else:
        path.write_bytes(gzip.compress(PG_DUMP))
        fake_pg.cur.copy.side_effect = fake_pg.driver.Error("connection lost")
        fake_pg.conn.rollback.side_effect = fake_pg.driver.Error("already closed")
        expected = "connection lost"
    with pytest.raises(StorageError, match=expected):
        snap.restore_pg_snapshot(str(path), PG_URL, keep_as="previous")
    fake_pg.conn.commit.assert_not_called()
    fake_pg.conn.rollback.assert_called_once()
    fake_pg.conn.close.assert_called_once()


def test_pg_restore_rejects_ambiguous_input_before_transaction(tmp_path, fake_pg):
    path = tmp_path / "db.sql.gz"
    path.write_bytes(gzip.compress(DUMP))
    for url, backup, expected in [
        (PG_URL.replace("service", "public"), "previous", "отдельную схему"),
        (PG_URL, None, "уже есть база"), (PG_URL, "bad name", "Недопустимое имя"),
        (PG_URL, "previous", "нет схемы"),
    ]:
        with pytest.raises(StorageError, match=expected):
            snap.restore_pg_snapshot(str(path), url, keep_as=backup)
    fake_pg.connect.assert_not_called()


@pytest.mark.parametrize("mode", ["ok", "no_privileges", "restore_failed"])
def test_pg_trial_cleanup_after_restore(tmp_path, fake_pg, monkeypatch, mode):
    conn = fake_pg.conn
    fake_pg.connect.side_effect = lambda *a, **kw: nullcontext(conn)
    restore = Mock()
    monkeypatch.setattr(snap, "restore_pg_snapshot", restore)
    path = str(tmp_path / "db.sql.gz")
    if mode == "no_privileges":
        conn.execute.side_effect = fake_pg.driver.errors.InsufficientPrivilege("denied")
        assert "CREATEDB" in snap.trial_pg_restore(PG_URL, path)["skipped"]
        conn.execute.assert_called_once()
        restore.assert_not_called()
        return
    if mode == "restore_failed":
        restore.side_effect = StorageError("invalid dump")
        with pytest.raises(StorageError, match="invalid dump"):
            snap.trial_pg_restore(PG_URL, path)
    else:
        fake_pg.session.execute.return_value.fetchone.side_effect = [(2,), (18,)]
        report = snap.trial_pg_restore(PG_URL, path)
        assert report["accounts"] == 2 and report["messages"] == 18
        assert report["database"] in restore.call_args.args[1]
    created, dropped = [call.args[0] for call in conn.execute.call_args_list]
    db = created.split('"')[1]
    assert db.startswith("mailarchiver_drill_")
    assert f"/{db}?schema=service" in restore.call_args.args[1]
    assert dropped == f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)'


@pytest.mark.parametrize("change,expected", [
    ({"data": "!"}, "заголовок шифрования"),
    ({"created_at": "2030-01-01"}, "проверка целостности"),
    ({"data": "YWJjZA=="}, "проверка целостности"),
])
def test_local_settings_detect_damaged_data_and_metadata(services, change, expected):
    data, _ = settings.build(services, local=True, sections=["settings"])
    altered = json.dumps({**json.loads(data), **change}).encode()
    with pytest.raises(settings.BackupError, match=expected):
        settings.open_backup(altered, box=services.db.secret)


def test_local_settings_decompression_limit(services, monkeypatch):
    data, _ = settings.build(services, local=True, sections=["settings"])
    monkeypatch.setattr(settings, "MAX_PAYLOAD_BYTES", 16)
    with pytest.raises(settings.BackupError, match="после распаковки"):
        settings.open_backup(data, box=services.db.secret)


def test_snapshot_signature_invalid_format_and_missing_key(tmp_path):
    box = SimpleNamespace(derive=lambda *args: b"1" * 32)
    path = tmp_path / "db.sql.gz"
    path.write_bytes(gzip.compress(DUMP))
    signature = Path(snap.write_signature(box, str(path)))
    assert snap.verify_signature(None, str(path))["status"] == "no_key"
    signature.write_bytes(b"[]")
    assert snap.verify_signature(box, str(path))["status"] == "bad"


@pytest.mark.parametrize("mac", ["ы" * 64, ["0" * 64], None, "ab"])
def test_snapshot_rejects_invalid_mac_before_reading_dump(tmp_path, monkeypatch, mac):
    box = SimpleNamespace(derive=lambda *args: b"1" * 32)
    path = tmp_path / "db.sql.gz"
    path.write_bytes(gzip.compress(DUMP))
    signature = Path(snap.write_signature(box, str(path)))
    assert snap.verify_signature(box, str(path))["status"] == "ok"
    doc = json.loads(signature.read_bytes())
    signature.write_text(json.dumps({**doc, "hmac": mac}), encoding="utf-8")
    digest = Mock(return_value=doc["sha256"])
    monkeypatch.setattr(snap, "file_sha256", digest)
    assert snap.verify_signature(box, str(path))["status"] == "bad"
    digest.assert_not_called()


@pytest.mark.parametrize("nonce", [None, "", "YWJjZA==", "YQ==" * 5, "AAECAwQFBgcICQoLDA=="])
def test_local_settings_reject_missing_or_malformed_nonce(services, nonce):
    data, _ = settings.build(services, local=True, sections=["settings"])
    doc = json.loads(data)
    if nonce is None:
        del doc["nonce"]
    else:
        doc["nonce"] = nonce
    with pytest.raises(settings.BackupError, match="заголовок шифрования"):
        settings.open_backup(json.dumps(doc).encode(), box=services.db.secret)


@pytest.mark.parametrize("kdf", [["local"], "scrypt", 3, None])
def test_settings_invalid_kdf_is_reported_consistently(kdf):
    raw = _settings_bytes(encrypted=True, cipher="aes-256-gcm", kdf=kdf)
    for read in (settings.describe, settings.open_backup):
        with pytest.raises(settings.BackupError, match="заголовок шифрования"):
            read(raw)
