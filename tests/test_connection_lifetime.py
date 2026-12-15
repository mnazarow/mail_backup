"""Соединения SQLite принадлежат потоку даже при общей службе."""
import sqlite3
import logging
from threading import Thread

import pytest

from mailarchiver.database import Database
from mailarchiver.security import SecretBox


def test_short_lived_thread_closes_connection_and_rolls_back(tmp_path):
    db = Database(str(tmp_path / "temporary.db"), SecretBox(b"qa"))
    db.execute("CREATE TABLE items(id INTEGER)")
    foreign = []

    def worker():
        conn = db.connect()
        conn.execute("INSERT INTO items VALUES (1)")
        foreign.append(conn)

    thread = Thread(target=worker)
    thread.start()
    thread.join(5)
    assert not thread.is_alive() and foreign
    with pytest.raises(sqlite3.ProgrammingError):
        foreign[0].execute("SELECT 1")
    assert db.scalar("SELECT COUNT(*) FROM items") == 0
    db.execute("INSERT INTO items VALUES (2)")
    db.close()
    db.close()
    assert db.scalar("SELECT id FROM items") == 2
    db.close_all()


def test_service_shutdown_closes_caller_connection(services):
    if services.db.is_pg:
        pytest.skip("жизненный цикл пула PostgreSQL проверяется отдельно")
    conn = services.db.connect()
    services.stop()
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_log_reload_closes_own_file_only(tmp_path, monkeypatch):
    from mailarchiver import logging_setup

    root = logging.Logger("test")
    foreign = logging.FileHandler(tmp_path / "other.log")
    root.addHandler(foreign)
    get = logging.getLogger
    monkeypatch.setattr(logging, "getLogger", lambda name=None: get(name) if name else root)
    monkeypatch.setattr(logging_setup, "memory_handler", logging_setup.MemoryLogHandler())
    try:
        logging_setup.setup_logging(str(tmp_path), to_stdout=False)
        first = root.handlers[0]
        assert first.stream is not None
        logging_setup.setup_logging(str(tmp_path), to_stdout=False)
        assert first.stream is None and not foreign.stream.closed
    finally:
        foreign.close()
        for handler in root.handlers:
            handler.close()
