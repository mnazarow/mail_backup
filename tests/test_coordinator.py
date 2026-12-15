"""Координатор PostgreSQL. Тесты остановки выполняются в отдельном процессе."""
import os
import subprocess
import sys
import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from mailarchiver import __main__ as cli
from mailarchiver import coordination as guard
from mailarchiver import coordinator
from mailarchiver.config import load_config
from mailarchiver.errors import StorageError, ValidationError
from mailarchiver.service import Services


@pytest.fixture
def postgres_config(tmp_path, monkeypatch):
    for env in ("MAILARCHIVER_CONFIG", "MAILARCHIVER_WORKER_PROCESS", "MAILARCHIVER_DATABASE_URL", "MA_TEST_PG"):
        monkeypatch.delenv(env, raising=False)
    root = tmp_path / "data"
    root.mkdir()
    (root / "mailboxes").mkdir()
    (root / "secret.key").write_bytes(os.urandom(32).hex().encode())
    path = tmp_path / "guard.yaml"
    path.write_text(yaml.safe_dump({"paths": {"data_dir": str(root)},
                                    "database": {"url": "postgresql://db.test/primary?schema=archive"}}))
    yield path
    if guard._active:
        guard._active.close()


def test_dedicated_session_and_explicit_ownership(monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    conn = MagicMock(closed=False)
    conn.execute.return_value.fetchone.side_effect = [(42, False), (42, True), (True,), (False,)]
    connect = MagicMock(return_value=conn)
    monkeypatch.setattr(psycopg, "connect", connect)
    lock = guard.SessionLock("postgresql://db.test/primary?schema=archive")
    assert not lock.check() and not lock.acquire() and lock.acquire()
    assert connect.call_count == 1 and connect.call_args.kwargs["autocommit"]
    assert connect.call_args.args == ("postgresql://db.test/primary",)
    assert lock.check() and not lock.check()
    assert "pg_locks" in conn.execute.call_args.args[0]
    assert conn.execute.call_args.args[1] == (42, *lock.keys)
    with pytest.raises(StorageError):
        lock.acquire()
    lock.close()
    conn.close.assert_called_once()
    assert not lock.check()


def test_lock_before_service_and_standby_wait(postgres_config, monkeypatch):
    events = []
    session = MagicMock()
    answers = iter((False, True))

    def acquire():
        events.append("acquire")
        return next(answers)

    session.acquire.side_effect = acquire
    session.check.return_value = True
    monkeypatch.setattr(guard, "SessionLock", lambda *_: session)
    monkeypatch.setattr(guard.time, "sleep", lambda delay: events.append(delay))

    def serve(args):
        assert guard._active and guard._active.session is session
        events.append("serve")
        return 0

    monkeypatch.setattr(cli, "cmd_serve", serve)
    assert coordinator.main(["--config", str(postgres_config), "--standby"]) == 0
    assert events == ["acquire", guard.POLL_SECONDS, "acquire", guard.TIMEOUT_SECONDS + 2 * guard.POLL_SECONDS, "serve"]
    session.close.assert_not_called()


@pytest.mark.parametrize("mode", ["busy", "disconnected", "wrong_backend", "worker", "sqlite", "missing_root",
                                  "missing_key", "config_change", "broken_acquire"])
def test_unprotected_server_never_starts(postgres_config, mode, capsys, monkeypatch):
    session = MagicMock()
    session.acquire.return_value = mode != "busy"
    session.check.return_value = mode != "wrong_backend"
    monkeypatch.setattr(guard, "SessionLock", lambda *_: session)
    serve = MagicMock()
    monkeypatch.setattr(cli, "cmd_serve", serve)
    if mode == "worker":
        monkeypatch.setenv("MAILARCHIVER_WORKER_PROCESS", "yes")
    elif mode == "sqlite":
        postgres_config.write_text("{}")
    elif mode == "missing_root":
        (postgres_config.parent / "data/mailboxes").rmdir()
    elif mode == "missing_key":
        (postgres_config.parent / "data/secret.key").unlink()
    elif mode == "config_change":
        def changed():
            monkeypatch.setenv("MAILARCHIVER_DATABASE_URL", "postgresql://other.test/replacement")
            return True
        session.acquire.side_effect = changed
    elif mode == "disconnected":
        session.check.side_effect = OSError("should-not-leak")
    elif mode == "broken_acquire":
        session.acquire.side_effect = OSError("should-not-leak")
    assert coordinator.main(["--config", str(postgres_config)]) == 1
    assert not guard._active and "should-not-leak" not in capsys.readouterr().err
    serve.assert_not_called()


@pytest.mark.parametrize("mode", ["stale", "schema", "worker"])
def test_guard_precedes_orphan_reset(postgres_config, monkeypatch, mode):
    cfg = load_config(str(postgres_config), create_dirs=False)
    active = guard.Coordinator(cfg)
    active._deadline = time.monotonic() + 60
    monkeypatch.setattr(guard, "_active", active)
    if mode == "stale":
        active._deadline = 0
    elif mode == "worker":
        cfg.server["worker_process"] = True
    else:
        cfg.data["database"]["url"] += "b"
    service = SimpleNamespace(_started=False, cfg=cfg, db=MagicMock())
    with pytest.raises((StorageError, ValidationError)):
        Services.start(service)
    service.db.reset_orphan_jobs.assert_not_called()
    service.db.reset_orphan_runs.assert_not_called()


@pytest.mark.parametrize("mode", ["exception", "lost", "timeout"])
def test_lost_session_terminates_coordinator(postgres_config, mode):
    command = """
import sys, time
from mailarchiver import coordination as guard
from mailarchiver.config import load_config
class Lock:
    acquired = False
    def acquire(self):
        return True
    def check(self):
        if not self.acquired:
            self.acquired = True
            return True
        if sys.argv[2] == "exception":
            raise OSError("disconnected")
        if sys.argv[2] == "timeout":
            time.sleep(10)
        return False
guard.POLL_SECONDS = .01
guard.TIMEOUT_SECONDS = .2
owner = guard.Coordinator(load_config(sys.argv[1], create_dirs=False))
owner.session = Lock()
owner.activate()
time.sleep(8)
"""
    proc = subprocess.run([sys.executable, "-B", "-c", command, str(postgres_config), mode], timeout=6, check=False)
    assert proc.returncode == guard.LOST_EXIT


@pytest.mark.skipif(not os.environ.get("MA_TEST_PG"), reason="нужен выделенный стенд PostgreSQL")
def test_real_pg_contention_then_transfer():
    from mailarchiver.pgcompat import split_url
    server, _ = split_url(os.environ["MA_TEST_PG"])
    url = server + ("&" if "?" in server else "?") + "schema=coord_" + uuid.uuid4().hex
    first = guard.SessionLock(url)
    second = guard.SessionLock(url)
    separate = guard.SessionLock(url + "b")
    try:
        assert first.acquire() and first.check()
        assert not second.acquire() and not second.check()
        assert separate.acquire() and separate.check()
        first.close()
        deadline = time.monotonic() + 5
        while not second.acquire():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert second.check()
        second.conn.execute("SELECT pg_advisory_unlock_all()")
        assert not second.check() and separate.check()
    finally:
        first.close()
        second.close()
        separate.close()


@pytest.mark.parametrize("failure", ["stale", "disconnected", "timeout", "observe"])
def test_loss_is_final_after_renewal(postgres_config, monkeypatch, failure):
    """Потеря после успешной работы. Два сторожа не должны завершать службу дважды."""
    owner = guard.Coordinator(load_config(postgres_config, create_dirs=False))
    stops = []
    monkeypatch.setattr(guard, "os", SimpleNamespace(_exit=stops.append))
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(guard, "time", SimpleNamespace(monotonic=lambda: clock.now))
    owner._deadline = clock.now + 1
    owner.session = MagicMock()
    if failure == "observe":
        clock.now += 2
        owner._observe()
    else:
        monkeypatch.setattr(guard, "POLL_SECONDS", 0)
        def check():
            if owner.session.check.call_count == 1:
                return True
            assert owner._deadline == 100.0 + guard.TIMEOUT_SECONDS
            if failure == "disconnected":
                raise OSError("connection lost")
            if failure == "timeout":
                clock.now = owner._deadline
                return True
            return False
        owner.session.check.side_effect = check
        owner._heartbeat()
    assert owner.stopped.is_set()
    owner._lost()
    assert stops == [guard.LOST_EXIT]
    with pytest.raises(StorageError):
        owner.activate()
    owner.close()


def test_bad_session_response_and_wrong_backend():
    with pytest.raises(ValidationError):
        guard.SessionLock("sqlite.db")
    lock = guard.SessionLock("postgresql://db.test/primary")
    lock.conn = MagicMock()
    lock.conn.execute.return_value.fetchone.return_value = None
    with pytest.raises(StorageError):
        lock.acquire()
    lock.close()
