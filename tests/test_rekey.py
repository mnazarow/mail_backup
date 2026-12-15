"""Ротация рабочего ключа без перезаписи истории."""
from pathlib import Path
import pytest

from mailarchiver import key_backup
from mailarchiver.replica import history
from mailarchiver.storage import crypto
from mailarchiver.errors import StorageError, ValidationError
from test_quarantine import _acc, _raw, _put

PW = "synthetic-secure-pass"


def test_live_generations_and_fresh_machine(services, tmp_path):
    s = services
    root = tmp_path / "points"
    root.mkdir()
    s.set_rt("storage", "encrypt", True)
    s.apply_runtime_settings(generate_key=True, strict=True)
    aid = _acc(s)
    _put(s, aid, "INBOX", 1, _raw("Сохранить"))
    point = history.capture(s, root, aid)["point"]
    old = s.store.cipher
    original = Path(s.storage_key_path()).read_bytes()
    blob = old.encrypt(b"before")
    for n in (1, 2):
        dest = tmp_path / f"generation-{n}"
        output = tmp_path / f"protected-{n}"
        plan = key_backup.rekey(s.cfg, dest, output)
        assert plan["current"] == s.store.cipher.key_id_hex
        assert not dest.exists() and not output.exists()
        with pytest.raises(ValidationError):
            key_backup.rekey(s.cfg, dest, output, PW, "bad")
        result = key_backup.rekey(s.cfg, dest, output, PW, plan["current"])
        assert result["previous"] == n
        s.apply_runtime_settings(strict=True)
        assert s.store.cipher.key_id_hex == result["storage_id"] != old.key_id_hex
        assert s.store.cipher.decrypt(blob) == b"before"
        assert history.verify(s, root, aid, point)["ok"]
        assert key_backup.verify(output, PW, cfg=s.cfg)["matched_active"]
        recovered = tmp_path / f"keys-{n}"
        key_backup.restore(output, recovered, PW)
        cipher = crypto.load_cipher(str(recovered / "storage.key"))
        assert cipher.decrypt(blob) == b"before"
        assert cipher.decrypt(s.store.cipher.encrypt(b"after")) == b"after"
        with pytest.raises(StorageError):
            old.decrypt(cipher.encrypt(b"after"))
        with pytest.raises(StorageError):
            crypto.decode_keys(dest.read_bytes()[:-1])
    assert original == (Path(s.cfg.data_dir) / "storage.key").read_bytes()


def test_no_active_key(services, tmp_path):
    with pytest.raises(StorageError):
        key_backup.rekey(services.cfg, tmp_path / "next", tmp_path / "backup")
