# ruff: noqa: F811 -- импортированные фикстуры pytest
"""Проверки автономного сохранения и восстановления ключей на синтетических файлах."""
import json
from pathlib import Path

import pytest
from review_fixtures import cfg, services  # noqa: F401

from mailarchiver import key_backup, models
from mailarchiver.errors import MailArchiverError, StorageError, ValidationError
from mailarchiver.storage.crypto import generate_key_file

OLD = "synthetic-password-old"
NEW = "synthetic-password-new"


@pytest.fixture
def keys(services, tmp_path):
    svc = services
    svc.db.create_account(models.Account(name="Box", username="u", host="mx.invalid", password="dummy"))
    svc.set_rt("storage", "encrypt", True)
    svc.set_rt("storage", "encryption_key_file", str(tmp_path / "active-storage.key"))
    svc.apply_runtime_settings(generate_key=True, strict=True)
    return svc, Path(svc.cfg.secret_key_path), Path(svc.storage_key_path()), tmp_path / "offline.keys"


def test_restoring_into_new_directory_with_no_active_server(keys, tmp_path):
    svc, secret, storage, dest = keys
    info = key_backup.export(svc.cfg, dest, OLD)
    assert info["storage_id"] == svc.store.cipher.key_id_hex
    assert key_backup.verify(dest, OLD, cfg=svc.cfg)["matched_active"]
    assert not dest.stat().st_mode & 0o077
    expected = {"secret.key": secret.read_bytes(), "storage.key": storage.read_bytes()}
    assert all(value.strip() not in dest.read_bytes() for value in expected.values())
    secret.unlink()
    storage.unlink()
    out = tmp_path / "restored"
    assert key_backup.restore(dest, out, OLD) == info
    assert not out.stat().st_mode & 0o077 and not secret.exists() and not storage.exists()
    for name, raw in expected.items():
        assert (out / name).read_bytes() == raw
        assert not (out / name).stat().st_mode & 0o077
    with pytest.raises(StorageError):
        key_backup.restore(dest, out, OLD)


def test_rotation_retains_old_immutable_copy(keys, tmp_path):
    svc, _, _, path = keys
    key_backup.export(svc.cfg, path, OLD)
    before = path.read_bytes()
    new = tmp_path / "new.keys"
    key_backup.rotate(path, new, OLD, NEW)
    assert path.read_bytes() == before and new.read_bytes() != before
    assert key_backup.verify(new, NEW) == key_backup.verify(path, OLD)
    with pytest.raises(StorageError):
        key_backup.verify(new, OLD)
    with pytest.raises(StorageError):
        key_backup.rotate(path, path, OLD, NEW)
    with pytest.raises(ValidationError):
        key_backup.rotate(path, new, OLD, OLD)


def test_export_requires_existing_correct_keys_and_separate_location(keys, tmp_path):
    svc, secret, storage, dest = keys
    with pytest.raises(ValidationError):
        key_backup.export(svc.cfg, secret.parent / "keys", OLD)
    with pytest.raises(ValidationError):
        key_backup.export(svc.cfg, dest, "short")
    svc.cfg.data["history"]["roots"] = [str(tmp_path / "vault")]
    with pytest.raises(ValidationError):
        key_backup.export(svc.cfg, tmp_path / "vault" / "keys", OLD)
    storage.unlink()
    with pytest.raises(OSError):
        key_backup.export(svc.cfg, dest, OLD)
    assert not dest.exists() and not storage.exists()
    generate_key_file(str(storage))
    with pytest.raises(StorageError, match="Отпечаток"):
        key_backup.export(svc.cfg, dest, OLD)
    secret.write_bytes(b"other" * 12)
    with pytest.raises(MailArchiverError):
        key_backup.export(svc.cfg, dest, OLD)
    assert not dest.exists()


def test_altered_backup_and_wrong_password_leave_no_plaintext(services, tmp_path):
    path = tmp_path / "protected.keys"
    target = tmp_path / "restore"
    assert key_backup.export(services.cfg, path, OLD)["storage_id"] is None
    with pytest.raises(StorageError):
        key_backup.restore(path, target, NEW)
    raw = path.read_bytes()
    path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(StorageError):
        key_backup.restore(path, target, OLD)
    assert not target.exists()


def test_cli_verifies_files_without_printing_secrets(keys, tmp_path, capsys):
    _, secret, storage, dest = keys
    password = tmp_path / "pw"
    password.write_text(OLD + "\n")
    password.chmod(0o644)
    command = ["-c", str(tmp_path / "isolated.yaml"), "export", "-o", str(dest), "--password-file", str(password)]
    assert key_backup.main(command) == 1 and not dest.exists()
    password.chmod(0o600)
    assert key_backup.main(command) == 0
    assert key_backup.main(["verify", str(dest), "--offline", "--password-file", str(password)]) == 0
    captured = capsys.readouterr()
    assert all(s not in captured.out + captured.err for s in (OLD, secret.read_text().strip(), storage.read_text().strip()))
    assert json.loads(captured.out.splitlines()[-1])["matched_active"] is False
