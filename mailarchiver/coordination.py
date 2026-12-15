"""Защита одного процесса службы блокировкой отдельной сессии PostgreSQL."""
from __future__ import annotations

import atexit
import hashlib
import os
import stat
import threading
import time
from pathlib import Path

from .errors import StorageError, ValidationError
from .pgcompat import is_url, split_url

POLL_SECONDS = 2.0
TIMEOUT_SECONDS = 10.0
LOST_EXIT = 75
_active: Coordinator | None = None
UPDATE_MARKER = ".mailarchiver-update-pending"


def require_update_complete(data_dir: str) -> None:
    try:
        os.lstat(os.path.join(data_dir, UPDATE_MARKER))
    except FileNotFoundError:
        return
    raise StorageError("Ожидается подтверждение обновления MailArchiver.")


class ArchiveLock:
    """Второй барьер на общем томе. Имя блокировки не удаляем даже при остановке."""

    def __init__(self, root):
        self.path = Path(root) / ".mailarchiver-writer.lock"
        self.fd = None

    def acquire(self):
        if self.fd is not None:
            raise StorageError("Блокировка архива уже занята.")
        try:
            import fcntl
            self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            if not self.check():
                raise StorageError("Файл блокировки архива изменился.")
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.close()
            return False
        except (ImportError, OSError, AttributeError, StorageError) as exc:
            self.close()
            raise StorageError("Для координатора необходима общая файловая блокировка.") from exc
        return True

    def check(self):
        if self.fd is None:
            return False
        descriptor = os.fstat(self.fd)
        return (stat.S_ISREG(descriptor.st_mode) and descriptor.st_nlink == 1
                and os.path.samestat(descriptor, self.path.lstat()))

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class SessionLock:
    """Два ключа int4 используют другое пространство, чем транзакционные блокировки приложения."""
    def __init__(self, url):
        if not is_url(url):
            raise ValidationError("Для координации нужен прямой адрес PostgreSQL.")
        self.conninfo, schema = split_url(url)
        key = hashlib.sha256(("mailarchiver:coordinator:v1:" + schema).encode()).digest()
        self.keys = tuple(int.from_bytes(key[i:i+4], "big") & 0x7fffffff for i in (0, 4))
        self.conn = None
        self.pid = None

    def acquire(self):
        if self.pid is not None:
            raise StorageError("Нельзя захватить блокировку повторно в той же сессии.")
        if self.conn is None:
            import psycopg
            self.conn = psycopg.connect(self.conninfo, autocommit=True, connect_timeout=5,
                                        application_name="mailarchiver-coordinator",
                                        options="-c statement_timeout=5000")
        row = self.conn.execute(
            "SELECT pg_backend_pid(), pg_try_advisory_lock(%s::int4, %s::int4)", self.keys).fetchone()
        if row is None:
            raise StorageError("PostgreSQL не вернул результат захвата блокировки.")
        pid, acquired = row
        if acquired:
            self.pid = pid
        return acquired

    def check(self, connection=None):
        if self.pid is None or self.conn is None or self.conn.closed:
            return False
        # Повторное pg_try_advisory_lock увеличивает счётчик захватов и может
        # скрыть потерю блокировки. Проверяем именно прежнюю сессию и оба ключа.
        row = (connection if connection is not None else self.conn).execute(
            "SELECT EXISTS (SELECT FROM pg_catalog.pg_locks WHERE locktype='advisory' "
            "AND database=(SELECT oid FROM pg_database WHERE datname=current_database()) "
            + ("AND pid=pg_backend_pid() " if connection is None else "") +
            "AND pid=%s AND classid=%s::oid AND objid=%s::oid "
            "AND objsubid=2 AND mode='ExclusiveLock' AND granted)", (self.pid, *self.keys)).fetchone()
        return bool(row and row[0])

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None
        self.pid = None


def validate(cfg):
    from .worker import worker_process_enabled
    if not is_url(cfg.db_url):
        raise ValidationError("Режим координатора доступен только для PostgreSQL.")
    if worker_process_enabled(cfg):
        raise ValidationError("Отключите server.worker_process и MAILARCHIVER_WORKER_PROCESS на всех узлах.")
    if not Path(cfg.secret_key_path).is_file() or not Path(cfg.mail_root).is_dir():
        raise ValidationError("Подключите существующий каталог с ключом и почтой архива.")


class Coordinator:
    def __init__(self, cfg):
        validate(cfg)
        self.url = cfg.db_url
        self.root = cfg.data_dir
        self.session = SessionLock(self.url)
        self.archive = ArchiveLock(self.root)
        self.stopped = threading.Event()
        self._mutex = threading.Lock()
        self._deadline = 0.0
        self._threads: list[threading.Thread] = []

    def activate(self, *, standby=False):
        global _active
        if _active is not None or self.stopped.is_set():
            raise StorageError("Координатор уже запускался в этом процессе.")
        while not self.session.acquire():
            if not standby:
                raise StorageError("В этой схеме уже работает координатор. Для ожидания укажите --standby.")
            time.sleep(POLL_SECONDS)
        while not self.archive.acquire():
            if not standby or not self.session.check():
                raise StorageError("Архив на общем томе уже занят другим процессом.")
            time.sleep(POLL_SECONDS)
        if not self.session.check():
            raise StorageError("PostgreSQL не подтвердил блокировку координатора.")
        self._deadline = time.monotonic() + TIMEOUT_SECONDS
        _active = self
        # При выходе Python сначала дожидается оставшихся потоков ThreadPoolExecutor.
        # Не освобождаем блокировку сразу после возврата из uvicorn.run().
        atexit.register(self.close)
        for task in (self._observe, self._heartbeat):
            thread = threading.Thread(target=task, daemon=True, name=f"coordinator-{task.__name__}")
            thread.start()
            self._threads.append(thread)
        if standby:
            # Пауза на обнаружение разрыва прежним узлом до любого изменения данных.
            time.sleep(TIMEOUT_SECONDS + 2 * POLL_SECONDS)
        self._require_live()

    def _require_live(self):
        if self.stopped.is_set() or time.monotonic() >= self._deadline:
            raise StorageError("Не подтверждено владение блокировкой координатора.")

    def _lost(self):
        with self._mutex:
            if self.stopped.is_set():
                return
            self.stopped.set()
        # У очереди есть задания в потоках. Мягкое завершение не гарантирует
        # прекращения записи и может ждать зависшего сетевого ввода-вывода.
        os._exit(LOST_EXIT)

    def _heartbeat(self):
        while not self.stopped.wait(POLL_SECONDS):
            started = time.monotonic()
            try:
                if not self.archive.check() or not self.session.check() or time.monotonic() >= self._deadline:
                    self._lost()
                    return
                self._deadline = started + TIMEOUT_SECONDS
            except Exception:
                self._lost()
                return

    def _observe(self):
        # Запрос через libpq может зависнуть даже при серверном statement_timeout.
        while not self.stopped.wait(0.25):
            if time.monotonic() >= self._deadline:
                self._lost()
                return

    def close(self):
        global _active
        with self._mutex:
            self.stopped.set()
        for thread in self._threads:
            thread.join(timeout=1)
        if not any(thread.is_alive() for thread in self._threads):
            try:
                self.session.close()
            finally:
                self.archive.close()
        if _active is self:
            _active = None
        atexit.unregister(self.close)


def check_writer(connection, url):
    """Проверка на соединении писателя, включая возобновление после паузы ОС."""
    active = _active
    if active is None or url != active.url:
        return
    active._require_live()
    if not active.archive.check() or not active.session.check(connection):
        raise StorageError("Утрачено право записи в общий архив.")
    active._require_live()


def check_service(cfg):
    active = _active
    if active is None:
        return
    active._require_live()
    validate(cfg)
    if cfg.db_url != active.url or cfg.data_dir != active.root:
        raise StorageError("После захвата блокировки изменились схема, база или каталог архива.")
