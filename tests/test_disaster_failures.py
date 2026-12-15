# ruff: noqa: F811 -- pytest импортирует отдельные изолированные фикстуры
"""Отказы автономного переноса. Некорректная копия не должна быть опубликована."""
import io
import json
import os
import runpy
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from review_fixtures import cfg, services  # noqa: F401
from test_quarantine import _acc, _put, _raw

from mailarchiver import disaster, key_backup, webmail
from mailarchiver.errors import StorageError, ValidationError

PW = "isolated service test passphrase"


def test_cli_copy_check_install(services, tmp_path, capsys, monkeypatch):
    package, keys, dest, pw = [tmp_path / name for name in ("package", "keys", "dest", "pw")]
    _put(services, _acc(services), "INBOX", 1, _raw("cli"))
    services.db.close_all()
    key_backup.export(services.cfg, keys, PW)
    pw.write_text(PW + "\n", encoding="utf-8")
    pw.chmod(0o600)
    monkeypatch.delenv("MAILARCHIVER_RECOVERY_URL", raising=False)
    create = ["create", "--config", str(tmp_path / "isolated.yaml"), "--out", str(package)]
    restore = ["restore", str(package), "--keys", str(keys), "--password-file", str(pw), "--to", str(dest)]
    assert disaster.main(create) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["messages"] == 1
    assert disaster.main(restore + ["--postgres", "--apply"]) == 1
    assert "MAILARCHIVER_RECOVERY_URL" in capsys.readouterr().err
    assert disaster.main(restore) == 0
    assert not json.loads(capsys.readouterr().out)["restored"] and not dest.exists()
    assert disaster.main(restore + ["--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["package"] == created["package"]
    assert (dest / "mailarchiver.db").is_file()
    monkeypatch.setattr(sys, "argv", ["mailarchiver.disaster", *restore, "--apply"])
    monkeypatch.delitem(sys.modules, "mailarchiver.disaster")
    with pytest.raises(SystemExit) as error:
        runpy.run_module("mailarchiver.disaster", run_name="__main__")
    assert error.value.code == 1
    stderr = capsys.readouterr().err
    assert "новым каталогом" in stderr and PW not in stderr


def test_chunk_protocol_rejects_changed_sizes(services):
    output = io.BytesIO()
    box = services.db.secret
    writer = disaster._Frames(output, box, True)
    with pytest.raises(StorageError, match="размер блока"):
        writer.write(bytes(disaster._CHUNK + 1))
    output.seek(0)
    with pytest.raises(StorageError, match="не завершена"):
        disaster._Frames(output, box, False).read()
    for n, error in [(0, "вырос"), (2, "изменился")]:
        with pytest.raises(StorageError, match=error):
            writer.file("example", io.BytesIO(b"x"), n)


@pytest.mark.parametrize("name,size", [("../outside", 1), ("secret.key", 1), ("mailboxes/email", -1),
                                      ("mailboxes/email", 1)])
def test_reject_invalid_file_records(services, tmp_path, name, size):
    box, path = services.db.secret, tmp_path / "package"
    with path.open("w+b") as stream:
        frames = disaster._Frames(stream, box, True)
        frames.write(b"{}")
        frames.write(json.dumps([name, size]).encode())
        frames.write(b"xx")
    with pytest.raises(StorageError, match="Некорректная запись|Размер блока"):
        disaster._unpack(path, tmp_path / "work", box)
    assert not (tmp_path / "outside").exists()


def test_busy_archive_and_missing_message(services, tmp_path):
    aid = _acc(services)
    _put(services, aid, "INBOX", 1, _raw("lost"))
    services.db.execute("UPDATE messages SET stored_path=''")
    with pytest.raises(StorageError, match="локальной копии"):
        disaster.create(services, tmp_path / "package")
    services.db.enqueue_job("backup", aid, {})
    with pytest.raises(StorageError, match="окончания заданий"):
        disaster.create(services, tmp_path / "package")
    with pytest.raises(StorageError, match="незавершённые задания"):
        disaster._isolate(services.db, services.cfg.data, tmp_path / "dest", None)
    assert not (tmp_path / "package").exists()


def test_draft_links_and_bad_metadata(services, tmp_path):
    aid = _acc(services)
    webmail.create_draft(services, services.require_account(aid), "admin", {"subject": "Тест"})
    services.db.execute("UPDATE webmail_drafts SET attachments=?", ('[{"eml":1},{"from":1}]',))
    assert list(disaster._draft_files(services.db, tmp_path)) == []
    services.db.execute("UPDATE webmail_drafts SET attachments='{}'")
    with pytest.raises(StorageError, match="описание вложений"):
        list(disaster._draft_files(services.db, tmp_path))


@pytest.mark.parametrize("change", ["root_link", "entry_link", "replaced", "changed_inode", "changed_time"])
def test_no_package_from_unstable_tree(services, tmp_path, monkeypatch, change):
    base = Path(services.cfg.mail_root)
    source = base / "extra"
    source.write_bytes(b"before")
    if change == "root_link":
        (Path(services.cfg.data_dir) / "native").symlink_to(base)
    elif change == "entry_link":
        (base / "link").symlink_to(source)
    elif change == "replaced":
        def switched(path):
            source.rename(tmp_path / "copy")
            source.symlink_to(tmp_path / "copy")
            yield source
        monkeypatch.setattr(disaster, "_walk", switched)
    elif change == "changed_inode":
        original_open = Path.open

        def swapped(path, *args, **kwargs):
            if path == source:
                source.rename(tmp_path / "copy")
                with original_open(source, "wb") as dst:
                    dst.write(b"after")
            return original_open(path, *args, **kwargs)
        monkeypatch.setattr(Path, "open", swapped)
    else:
        original_file = disaster._Frames.file

        def modified(pack, name, stream, size):
            original_file(pack, name, stream, size)
            if name == "mailboxes/extra":
                os.utime(source, (0, 0))
        monkeypatch.setattr(disaster._Frames, "file", modified)
    with pytest.raises(StorageError, match="ссылк|сменился|изменился"):
        disaster.create(services, tmp_path / "package")
    assert not (tmp_path / "package").exists() and not list(tmp_path.glob(".recovery-*"))


@pytest.fixture()
def bundle(services, tmp_path):
    keys, package = tmp_path / "keys", tmp_path / "archive"
    key_backup.export(services.cfg, keys, PW)
    disaster.create(services, package)
    return package, keys, PW, tmp_path / "dest"


def test_engine_mismatch_and_missing_confirmation(bundle):
    with pytest.raises(ValidationError, match="--apply"):
        disaster.recover(*bundle, postgres="postgresql://localhost/example")
    with pytest.raises(ValidationError, match="Движок"):
        disaster.recover(*bundle, postgres="postgresql://localhost/example", apply=True)
    assert not bundle[-1].exists()


@pytest.mark.parametrize("failure", ["signature", "count", "rename"])
def test_no_publication_on_failed_checks(bundle, monkeypatch, failure):
    dest = bundle[-1]
    unpack = disaster._unpack
    replace = os.replace

    def changed(src, root, box):
        spec = unpack(src, root, box)
        if failure == "signature":
            (root / "snapshots" / (spec["snapshot"] + ".sig")).write_bytes(b"x")
        if failure == "count":
            spec["messages"] += 1
        if failure == "rename":
            # старый формат без счётчика черновиков поддерживается для пустого архива
            del spec["draft_attachments"], spec["draft_sha256"]
        return spec

    def fail_rename(src, dst):
        if dst == dest:
            raise OSError("disk full")
        return replace(src, dst)

    monkeypatch.setattr(disaster, "_unpack", changed)
    monkeypatch.setattr(os, "replace", fail_rename)
    with pytest.raises((StorageError, OSError), match="Подпись|Число объектов|disk full"):
        disaster.recover(*bundle, apply=True)
    assert not dest.exists() and not list(dest.parent.glob(".dr-*"))


@pytest.mark.parametrize("occupied", [True, False])
def test_postgres_refuses_existing_schema_or_warns_of_incomplete_import(bundle, monkeypatch, occupied):
    psycopg = pytest.importorskip("psycopg")
    unpack = disaster._unpack
    monkeypatch.setattr(disaster, "_unpack", lambda *args: dict(unpack(*args), pg=True))
    connection = MagicMock()
    connection.execute.return_value.fetchone.return_value = (1,) if occupied else None
    monkeypatch.setattr(psycopg, "connect", lambda url: connection)
    connection.__enter__.return_value = connection
    restore = MagicMock()
    monkeypatch.setattr(disaster.snapshots, "restore_pg_snapshot", restore)
    db = MagicMock()
    db.query.side_effect = OSError("failure after import")
    monkeypatch.setattr(disaster, "Database", lambda *args: db)
    error, msg = (ValidationError, "нужна новая схема") if occupied else (StorageError, "dr_test.*импортирована")
    with pytest.raises(error, match=msg):
        disaster.recover(*bundle, postgres="postgresql://localhost/example?schema=dr_test", apply=True)
    assert restore.call_count == db.close_all.call_count == (0 if occupied else 1)
    assert not bundle[-1].exists()
