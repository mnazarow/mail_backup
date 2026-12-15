"""Изоляция учения, повторное открытие и контроль единственного писателя на реальном стенде."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from mailarchiver import coordination, disaster, disaster_drill, volume_move
from mailarchiver.config import load_config
from mailarchiver.errors import StorageError, ValidationError
from mailarchiver.service import Services
from test_disaster import PW, prepare
from test_quarantine import _acc, _put, _raw

pg = pytest.mark.skipif(not os.environ.get("MA_TEST_PG"), reason="нужен выделенный стенд PostgreSQL")


def test_two_database_owners_cannot_write_same_volume(tmp_path):
    first = coordination.ArchiveLock(tmp_path)
    second = coordination.ArchiveLock(tmp_path)
    try:
        assert first.acquire()
        assert not second.acquire()
        with pytest.raises(StorageError):
            first.acquire()
        first.close()
        assert second.acquire() and second.check()
        second.path.rename(tmp_path / "old")
        second.path.touch()
        assert not second.check()
        second.path.unlink()
        second.path.symlink_to(tmp_path / "old")
        with pytest.raises(StorageError):
            first.acquire()
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("live", [True, False])
def test_second_session_fence(monkeypatch, live):
    active = MagicMock(url="pg")
    monkeypatch.setattr(coordination, "_active", active)
    active.session.check.return_value = live
    marker = object()
    coordination.check_writer(marker, "other")
    active.session.check.assert_not_called()
    if live:
        coordination.check_writer(marker, "pg")
    else:
        with pytest.raises(StorageError):
            coordination.check_writer(marker, "pg")
    active.session.check.assert_called_once_with(marker)


@pytest.mark.parametrize("server", ["", "http://example.invalid", "postgresql://host/db?dbname=other",
                                    "postgresql://host/db#conflict"])
def test_drill_never_reuses_database_parameter(monkeypatch, server):
    monkeypatch.setenv("MAILARCHIVER_DRILL_URL", server)
    with pytest.raises(ValidationError), disaster_drill._test_database():
        pytest.fail("unexpected database")


def test_invalid_move_journal(tmp_path):
    (tmp_path / volume_move._JOURNAL).mkdir()
    with pytest.raises(StorageError):
        volume_move.finish_move(None, tmp_path)


@pg
def test_rollback_if_writer_loses_postgres_lock(services, monkeypatch):
    svc = services
    lock = coordination.SessionLock(svc.cfg.db_url)
    archive = coordination.ArchiveLock(svc.cfg.data_dir)
    try:
        assert lock.acquire() and archive.acquire()
        active = SimpleNamespace(url=svc.cfg.db_url, session=lock, archive=archive, _require_live=lambda: None)
        monkeypatch.setattr(coordination, "_active", active)
        with pytest.raises(StorageError), svc.db.transaction() as conn:
            conn.execute("INSERT INTO meta(key,value) VALUES('transient','1')")
            lock.conn.execute("SELECT pg_advisory_unlock_all()")
        assert not svc.db.get_meta("transient")
        with pytest.raises(StorageError):
            svc.db.set_meta("unfenced", "1")
    finally:
        monkeypatch.setattr(coordination, "_active", None)
        lock.close()
        archive.close()


@pg
@pytest.mark.parametrize("wrong", [False, True])
def test_isolated_pg_drill(services, tmp_path, monkeypatch, capsys, wrong):
    import psycopg
    url = os.environ["MA_TEST_PG"]
    package, keys, _ = prepare(services, tmp_path)
    password = tmp_path / "password"
    password.write_text("incorrect-password" if wrong else PW)
    password.chmod(0o600)
    scratch = tmp_path / "empty"
    scratch.mkdir(mode=0o700)
    with monkeypatch.context() as patch, psycopg.connect(url, autocommit=True) as conn:
        patch.delenv("MA_TEST_PG")
        patch.delenv("MAILARCHIVER_DATA", raising=False)
        patch.setenv("MAILARCHIVER_DRILL_URL", url)
        query = "SELECT datname FROM pg_database WHERE datname LIKE 'ma_drill_%' ORDER BY datname"
        before = conn.execute(query).fetchall()
        args = ["drill", str(package), "--keys", str(keys), "--password-file", str(password),
                "--scratch", str(scratch), "--postgres"]
        assert disaster.main(args) == int(wrong)
        report = json.loads(capsys.readouterr().out)
        assert report["ok"] == (not wrong) and report["engine"] == "postgresql"
        assert not list(scratch.iterdir())
        assert conn.execute(query).fetchall() == before
    assert services.db.count_messages() == 1


@pg
@pytest.mark.parametrize("crash", [True, False, "lost_lock"])
def test_pg_volume_move_after_interruption(services, tmp_path, monkeypatch, crash):
    svc = services
    url = svc.cfg.db_url
    src = Path(svc.cfg.data_dir)
    aid = _acc(svc)
    _put(svc, aid, "INBOX", 1, _raw("before"))
    export = src / "exports" / "file"
    export.write_bytes(b"abcd")
    svc.db.execute("INSERT INTO exports(account_id,path) VALUES(?,?)", (aid, str(export)))
    dest, path = tmp_path / "new", tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({"paths": {"data_dir": str(src)}, "database": {"url": url}}))
    with monkeypatch.context() as patch:
        patch.delenv("MA_TEST_PG")
        patch.delenv("MAILARCHIVER_DATA", raising=False)
        plan = volume_move.prepare(path, dest, postgres=True)
        assert plan["verified_messages"] == 1
        _put(svc, aid, "INBOX", 2, _raw("after"))
        svc.db.close_all()
        args = dict(confirm=plan["confirm"], stopped=True, postgres=True)
        if crash == "lost_lock":
            patch.setattr(coordination.SessionLock, "check", lambda self: False)
            with pytest.raises(StorageError, match="Потеряна блокировка"):
                volume_move.switch(path, dest, **args)
            assert load_config(str(path)).data_dir == str(src)
            return
        if crash:
            publish = volume_move._publish
            def interrupt(*a):
                publish(*a)
                raise OSError("lost after rename")
            patch.setattr(volume_move, "_publish", interrupt)
            with pytest.raises(OSError):
                volume_move.switch(path, dest, **args)
            assert (dest / volume_move._JOURNAL).is_file()
        else:
            result = volume_move.switch(path, dest, **args)
            assert result["reused_messages"] == 1 and result["messages"] == 2
        moved = Services(load_config(str(path)))
        try:
            moved.setup()
            assert moved.db.scalar("SELECT path FROM exports") == str(dest / "exports" / "file")
            assert moved.store.read_verified(aid, moved.db.get_message(2)) == _raw("after")
            assert not (dest / volume_move._JOURNAL).exists()
        finally:
            moved.db.close_all()
