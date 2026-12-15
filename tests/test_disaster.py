"""Потеря исходного каталога, зашифрованные письма и нативные файлы."""
import os
from pathlib import Path

import pytest

from mailarchiver import disaster, key_backup
from mailarchiver.config import load_config
from mailarchiver.errors import StorageError, ValidationError
from mailarchiver.native.archive import Archive
from mailarchiver.service import Services
from test_quarantine import _acc, _raw, _put

PW = "synthetic-isolated-password"


def prepare(s, tmp_path, encrypted=True):
    if encrypted:
        s.set_rt("storage", "encrypt", True)
        s.apply_runtime_settings(generate_key=True, strict=True)
    aid = _acc(s)
    _put(s, aid, "INBOX", 1, _raw("disaster-fixture"))
    arc = Archive(s, aid, "sieve")
    arc.publish("source", {"id": arc.put(b"keep;")}, {}, None)
    package, keys = tmp_path / "transfer", tmp_path / "keys"
    key_backup.export(s.cfg, keys, PW)
    result = disaster.create(s, package)
    assert result["messages"] == result["native_snapshots"] == 1
    assert b"disaster-fixture" not in package.read_bytes()
    return package, keys, tmp_path / "restored"


@pytest.mark.parametrize("encrypted", [True, False])
def test_clean_restore(services, tmp_path, monkeypatch, encrypted, request):
    s = services
    package, keys, dest = prepare(s, tmp_path, encrypted)
    pg = s.cfg.db_url
    s.db.close()
    base = Path(s.cfg.data_dir)
    base.rename(tmp_path / "lost")
    monkeypatch.delenv("MAILARCHIVER_DATA", raising=False)
    url = ""
    if pg:
        import uuid
        import psycopg
        from urllib.parse import urlsplit, urlunsplit
        name = "dr_" + uuid.uuid4().hex
        server = os.environ["MA_TEST_PG"]
        with psycopg.connect(server, autocommit=True) as admin:
            admin.execute(f'CREATE DATABASE "{name}" TEMPLATE template0')
        def cleanup():
            with psycopg.connect(server, autocommit=True) as admin:
                admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        request.addfinalizer(cleanup)
        url = urlunsplit(urlsplit(server)._replace(path="/"+name))
        url += ("&" if "?" in url else "?") + "schema=dr_restored"
    else:
        assert not disaster.recover(package, keys, PW, dest)["restored"]
        assert not dest.exists()
    info = disaster.recover(package, keys, PW, dest, apply=True, postgres=url)
    assert info["messages"] == info["native_snapshots"] == 1
    with pytest.raises(ValidationError):
        disaster.recover(package, keys, PW, dest, apply=True, postgres=url)
    cfg = load_config(str(dest / "config.yaml"))
    assert cfg.data_dir == str(dest)
    reborn = Services(cfg)
    try:
        reborn.setup()
        assert not reborn.rt("scheduler", "enabled")
        assert reborn.rt("security", "auth_enabled")
        assert reborn.db.count_messages() == 1
        assert reborn.store.read_verified(1, reborn.db.query_one("SELECT * FROM messages")) == _raw("disaster-fixture")
        assert Archive(reborn, 1, "sieve").verify()["items"] == 1
    finally:
        reborn.db.close_all()


def test_failed_restore_never_published(services, tmp_path):
    package, keys, dest = prepare(services, tmp_path)
    with pytest.raises(StorageError):
        disaster.recover(package, keys, PW+"x", dest)
    raw = package.read_bytes()
    for broken in (raw[:-10], raw + b"tail", b"unknown", raw[:8] + b"x" + raw[9:]):
        package.write_bytes(broken)
        with pytest.raises(StorageError):
            disaster.recover(package, keys, PW, dest)
        assert not dest.exists()
    with pytest.raises(ValidationError):
        disaster.create(services, package)
    assert not list(tmp_path.glob(".dr-*"))
