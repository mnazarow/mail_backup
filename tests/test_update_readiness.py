"""Миграции при обновлении допускают откат только до первого внешнего действия."""
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mailarchiver import journal, search
from mailarchiver.errors import StorageError
from mailarchiver.models import JobStatus, JobType
from mailarchiver.queue import retention
from mailarchiver.coordination import UPDATE_MARKER
from mailarchiver.service import Services
from mailarchiver.web.app import create_app
from mailarchiver.web.update import PendingUpdate
from test_imap_reliability import job
from test_ingest_integrity import mailbox  # noqa: F401
from test_relink_retention import _raw, _run

PROBE = {"X-MailArchiver-Update": "prepare"}


def test_cli_writes_blocked_during_update(data_dir, capsys):
    from mailarchiver.__main__ import main
    Path(data_dir, UPDATE_MARKER).mkdir()
    assert main(["version"]) == 0
    assert main(["restore-snapshot", "missing.sql.gz"]) == 1
    assert "подтверждение обновления" in capsys.readouterr().err


def wait_until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, "не дождались перехода состояния службы"
        time.sleep(0.02)


def test_missing_recorded_key_blocks_update(services):
    svc = services
    svc.db.set_meta("storage_key_id", "recorded")
    svc.set_rt("storage", "encrypt", True)
    marker = Path(svc.cfg.data_dir, UPDATE_MARKER)
    marker.mkdir()
    with pytest.raises(StorageError, match="не найден"):
        with TestClient(create_app()):
            pytest.fail("ключ был утрачен, подтверждать обновление нельзя")
    assert marker.exists() and not Path(svc.storage_key_path()).exists()


@pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="нужен bash")
def test_script_probes_live_server(data_dir):
    """Проверяем совместимость заголовков и JSON двух стадий с настоящим common.sh."""
    import uvicorn

    marker = Path(data_dir, UPDATE_MARKER)
    marker.mkdir()
    common = Path(__file__).resolve().parents[1] / "scripts" / "common.sh"
    app = create_app()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/health"
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_config=None, ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            wait_until(lambda: server.started)
            subprocess.run(["bash", "-ec", """
                source "$1"
                venv_py(){ "$PYTHON" -I -B "$@"; }
                PYTHON=$2
                if http_probe "$3"; then exit 11; fi
                UPDATE_PENDING=$4
                http_probe "$3"
                rmdir "$UPDATE_PENDING"
                UPDATE_PENDING=""
                UPDATE_RELEASED=1
                for _ in {1..30}; do
                    if http_probe "$3"; then exit 0; fi
                    sleep 0.2
                done
                exit 12
            """, "probe", str(common), sys.executable, url, str(marker)], check=True, timeout=25)
            assert app.state.services._started
        finally:
            server.should_exit = True
            thread.join(15)
        assert not thread.is_alive()


def test_worker_must_confirm_start(services, monkeypatch):
    from mailarchiver import worker
    monkeypatch.setattr(worker, "worker_process_enabled", lambda cfg: True)
    monkeypatch.setattr(worker.WorkerHost, "start", lambda host: None)
    with pytest.raises(StorageError, match="не подтвердил запуск"):
        services.start()
    assert not services._started and services.worker.is_stopping()


def test_only_preparation_probe_before_release(data_dir, monkeypatch):
    marker = Path(data_dir, UPDATE_MARKER)
    marker.mkdir()
    recovered, resume = threading.Event(), threading.Event()

    def recover(svc):
        recovered.set()
        assert resume.wait(10)

    monkeypatch.setattr(retention, "recover", recover)
    with TestClient(create_app()) as http:
        svc = http.app.state.services
        reply = http.get("/health", headers=PROBE)
        assert reply.status_code == 200 and reply.json() == {"status": "prepared"}
        assert reply.headers["cache-control"] == "no-store"
        assert http.get("/health").status_code == 503
        assert http.post("/health", headers=PROBE).status_code == 503
        for path in ("/", "/static/test.js", "/metrics", "/api/accounts"):
            assert http.get(path, headers=PROBE).status_code == 503
        with pytest.raises(WebSocketDisconnect) as exc:
            with http.websocket_connect("/ws"):
                pytest.fail("WebSocket открыт во время обновления")
        assert exc.value.code == 1013
        with pytest.raises(StorageError, match="подтверждение обновления"):
            svc.start()
        with pytest.raises(StorageError, match="подтверждение обновления"):
            svc.setup()
        assert not recovered.is_set() and not svc.scheduler.running()
        marker.rmdir()
        try:
            assert recovered.wait(5)
            assert http.get("/health", headers=PROBE).status_code == 503
            assert http.get("/").status_code == 503
        finally:
            resume.set()
        wait_until(lambda: http.get("/health").status_code == 200)
        assert http.get("/health", headers=PROBE).json() == {"status": "ok"}
        assert svc.scheduler.running()


def test_failure_after_release_stops_queue_and_withholds_health(data_dir, monkeypatch):
    from mailarchiver.scheduler.scheduler import SchedulerService

    def fail(self):
        raise RuntimeError("ошибка включения планировщика")

    monkeypatch.setattr(SchedulerService, "start", fail)
    marker = Path(data_dir, UPDATE_MARKER)
    marker.mkdir()
    with TestClient(create_app()) as http:
        state = http.app.state
        assert http.get("/health", headers=PROBE).status_code == 200
        marker.rmdir()
        wait_until(lambda: state.pending_update.failed)
        assert http.get("/health", headers=PROBE).status_code == 503
        assert http.get("/health").status_code == 503
        assert state.services.queue.is_shutting_down()
        assert not state.services._started


def test_replaced_marker_keeps_writes_disabled(data_dir):
    marker = Path(data_dir, UPDATE_MARKER)
    marker.mkdir()
    with TestClient(create_app()) as http:
        state = http.app.state
        # Подменяем объект на том же пути, без окна снятия отметки.
        replacement = marker.with_name("other")
        replacement.mkdir()
        os.replace(replacement, marker)
        wait_until(lambda: state.pending_update.failed)
        assert http.get("/health", headers=PROBE).status_code == 503
        assert not state.services._started
    marker.rmdir()
    marker.symlink_to(data_dir)
    with pytest.raises(StorageError, match="файл или ссылка"):
        with TestClient(create_app()):
            pytest.fail("ссылка разрешила запуск")


def test_missing_volume_cannot_confirm_update(data_dir, tmp_path):
    root = Path(data_dir)
    (root / UPDATE_MARKER).mkdir()
    pending = PendingUpdate(data_dir)
    root.rename(tmp_path / "unmounted")
    root.mkdir()
    with pytest.raises(StorageError, match="сменился каталог"):
        pending.waiting()
    # Проба может опередить обнаружение сбоя фоновой задачей.
    app = create_app()
    app.state.pending_update = pending
    http = TestClient(app)
    try:
        assert http.get("/health", headers=PROBE).status_code == 503
    finally:
        http.close()


def test_rollback_never_replays_external_append(mailbox, tmp_path):  # noqa: F811
    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1, mid=False))
    assert _run(svc, acc)[0].complete
    jid = job(svc, acc, JobType.RESTORE, {"target_mode": "single", "target_folder": "Copy",
                                          "check_duplicates": False}).job_id
    snapshot = tmp_path / "before.sqlite"
    if not svc.db.is_pg:
        with closing(sqlite3.connect(snapshot)) as backup:
            svc.db.connect().backup(backup)
    marker = Path(svc.cfg.data_dir, UPDATE_MARKER)
    marker.mkdir()
    with TestClient(create_app()) as http:
        assert http.get("/health", headers=PROBE).json()["status"] == "prepared"
        assert http.app.state.services.db.get_job(jid)["status"] == JobStatus.QUEUED
        assert not http.app.state.services._started
    assert marker.is_dir()
    assert "Copy" not in world.boxes[acc.username]
    if not svc.db.is_pg:
        with closing(sqlite3.connect(snapshot)) as backup:
            backup.backup(svc.db.connect())
    marker.rmdir()
    second = Services(svc.cfg)
    try:
        second.setup()
        second.start()
        wait_until(lambda: second.db.get_job(jid)["status"] == JobStatus.SUCCESS)
    finally:
        second.stop()
    assert len(world.uids(acc.username, "Copy")) == 1


def test_disabled_journal_no_start_and_counters_use_folder_totals(mailbox, monkeypatch):  # noqa: F811
    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1))
    assert _run(svc, acc)[0].complete
    svc.set_rt("journal", "folder", "INBOX")
    monkeypatch.setattr(journal, "ensure", lambda s: pytest.fail("отключённый SMTP вызван при старте"))
    svc.start()
    original = svc.db.scalar

    def checked(sql, *args):
        assert "FROM messages WHERE folder=" not in sql
        return original(sql, *args)

    monkeypatch.setattr(svc.db, "scalar", checked)
    assert journal.status(svc)["in_archive"] == 1


def test_sqlite_seed_resumes_after_interrupted_batch(mailbox, monkeypatch):  # noqa: F811
    svc, acc, world = mailbox
    db = svc.db
    if db.is_pg:
        pytest.skip("порционная миграция SQLite")
    for n in range(5):
        world.add(acc.username, "INBOX", _raw(n + 1))
    assert _run(svc, acc)[0].complete
    monkeypatch.setattr(search, "_SEED_BATCH", 2)
    conn = db.connect()
    ids = [r[0] for r in conn.execute("SELECT id FROM messages ORDER BY id")]
    with db.transaction() as tx:
        tx.execute("DELETE FROM meta WHERE key='search_state_version'")
        tx.execute("DELETE FROM search_state WHERE message_id<>?", (ids[0],))
        tx.execute("UPDATE search_state SET stage=2")
        tx.execute(f"CREATE TEMP TRIGGER interrupt_seed BEFORE INSERT ON search_state "
                   f"WHEN new.message_id={ids[2]} BEGIN SELECT RAISE(ABORT, 'test interrupt'); END")
    with pytest.raises(sqlite3.IntegrityError, match="test interrupt"):
        db.init_schema(progress=True)
    assert db.get_meta("search_seed_after") == str(ids[1])
    assert not db.get_meta("search_state_version")
    conn.execute("DROP TRIGGER interrupt_seed")
    db.init_schema(progress=True)
    assert db.get_meta("search_state_version") == "1"
    assert not db.get_meta("search_seed_after")
    assert [r[0] for r in conn.execute("SELECT stage FROM search_state ORDER BY message_id")] == [2, -2, -2, -2, -2]
    assert db.scalar("PRAGMA quick_check") == "ok"


@pytest.mark.skipif(not os.getenv("MA_TEST_PG"), reason="нужен сервер PostgreSQL")
def test_postgres_prepare_obeys_lock_timeout(monkeypatch):
    import psycopg
    from mailarchiver import pgcompat

    # Свой ключ, чтобы другие параллельные тесты могли подключаться к серверу.
    key = 779000000000 + os.getpid()
    monkeypatch.setattr(pgcompat, "WRITE_LOCK_KEY", key)
    engine = pgcompat.Engine(os.environ["MA_TEST_PG"], lock_timeout_ms=100)
    with psycopg.connect(engine.conninfo, autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (key + 1,))
        safety = threading.Timer(4, holder.close)
        safety.start()
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                engine._prepare()
        finally:
            safety.cancel()
            safety.join()
    engine.close()
