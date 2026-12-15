# ruff: noqa: F811 -- импортированные фикстуры pytest
"""Проверка автономного возврата черновиков и работы со связкой ключей."""
import io
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from review_fixtures import cfg, services  # noqa: F401
from test_quarantine import _acc

from mailarchiver import __main__ as cli
from mailarchiver import disaster, key_backup, webmail
from mailarchiver.config import load_config
from mailarchiver.errors import StorageError
from mailarchiver.replica import snapshots
from mailarchiver.service import Services

PASSWORD = "my isolated package password"
BLOB = b"private draft attachment\x00\xff"


def _draft(svc):
    aid = _acc(svc)
    draft = webmail.create_draft(svc, svc.require_account(aid), "admin", {"subject": "Черновик"})
    draft_id = draft["id"]
    webmail.add_attachment(svc, draft_id, "admin", "Текст.txt", "text/plain", io.BytesIO(BLOB))
    return draft_id


@pytest.mark.parametrize("encrypted,status", [(True, "scheduled"), (False, "sending")])
def test_draft_after_total_loss(services, tmp_path, monkeypatch, encrypted, status):
    svc = services
    if encrypted:
        svc.set_rt("storage", "encrypt", True)
        svc.apply_runtime_settings(generate_key=True, strict=True)
    draft = _draft(svc)
    svc.db.execute("UPDATE webmail_drafts SET status=?, send_at='2031-05-01' WHERE id=?", (status, draft))
    base = Path(svc.cfg.data_dir)
    (base / "webmail/tmp").mkdir()
    (base / "webmail/tmp/ignore").write_bytes(BLOB)
    package, keys, dest = (tmp_path / n for n in ("package", "keys", "restored"))
    key_backup.export(svc.cfg, keys, PASSWORD)
    assert disaster.create(svc, package)["draft_attachments"] == 1
    assert BLOB not in package.read_bytes()
    svc.db.close_all()
    base.rename(tmp_path / "original")
    monkeypatch.delenv("MAILARCHIVER_DATA", raising=False)
    assert disaster.recover(package, keys, PASSWORD, dest, apply=True)["draft_attachments"] == 1
    assert not (dest / "webmail/tmp").exists()
    recovered = Services(load_config(str(dest / "config.yaml")))
    try:
        recovered.setup()
        row = webmail.get_draft_row(recovered, draft, "admin")
        assert row["status"] == "draft" and not row["send_at"]
        attachment, = json.loads(row["attachments"])
        assert webmail._attachment_bytes(recovered, recovered.require_account(row["account_id"]),
                                         draft, attachment) == BLOB
    finally:
        recovered.db.close_all()


@pytest.mark.parametrize("mode", ["missing", "link", "path", "truncated", "corrupt"])
def test_incomplete_drafts_abort_package(services, tmp_path, mode):
    svc = services
    draft = _draft(svc)
    path = Path(webmail._draft_dir(svc, draft)) / "1.bin"
    if mode == "missing":
        path.unlink()
    elif mode == "link":
        path.rename(tmp_path / "real")
        path.symlink_to(tmp_path / "real")
    elif mode == "truncated":
        path.write_bytes(BLOB[:3])
    else:
        meta = '[{"file":"../outside","size":1}]' if mode == "path" else "[null]"
        svc.db.execute("UPDATE webmail_drafts SET attachments=? WHERE id=?", (meta, draft))
    with pytest.raises(StorageError, match="черновика"):
        disaster.create(svc, tmp_path / "package")
    assert not (tmp_path / "package").exists()


def test_bundle_missing_historical_key_while_encryption_is_off(services, tmp_path):
    svc = services
    package, keys, dest = (tmp_path / n for n in ("package", "old-keys", "restored"))
    key_backup.export(svc.cfg, keys, PASSWORD)
    svc.set_rt("storage", "encrypt", True)
    svc.apply_runtime_settings(generate_key=True, strict=True)
    svc.set_rt("storage", "encrypt", False)
    svc.apply_runtime_settings(strict=True)
    disaster.create(svc, package)
    with pytest.raises(StorageError, match="поколения"):
        disaster.recover(package, keys, PASSWORD, dest, apply=True)
    assert not dest.exists()


def test_cli_snapshot_after_rekey(services, tmp_path, monkeypatch):
    svc = services
    svc.set_rt("storage", "encrypt", True)
    svc.apply_runtime_settings(generate_key=True, strict=True)
    destination = tmp_path / "new.key"
    explicit = tmp_path / "explicit.key"
    key_backup.rekey(svc.cfg, destination, tmp_path / "keys", PASSWORD, svc.store.cipher.key_id_hex)
    svc.apply_runtime_settings(strict=True)
    _acc(svc)
    snap = snapshots.make_snapshot(svc)
    svc.db.close_all()
    assert cli._snapshot_key_path(svc.cfg, None) == str(destination)
    assert cli._snapshot_key_path(svc.cfg, str(explicit)) == str(explicit)
    args = SimpleNamespace(secret_key=None, allow_unsigned=False, key=None, force=True)
    assert cli._restore_snapshot_file(svc.cfg, args, snap["path"], snap["path"]) == 0
    svc.apply_runtime_settings(strict=True)
    assert len(svc.db.list_accounts()) == 1 and svc.storage_key_path() == str(destination)
    svc.db.close_all()
    monkeypatch.setattr(cli, "_ro_rows", lambda *_: (_ for _ in ()).throw(sqlite3.Error()))
    assert cli._snapshot_key_path(svc.cfg, "") == str(Path(svc.cfg.data_dir) / "storage.key")
