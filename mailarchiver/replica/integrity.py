"""Проверка писем удерживаемых снимков и восстановление отдельных файлов зеркала."""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import tempfile
import zlib
from contextlib import contextmanager, nullcontext
from pathlib import Path

from ..errors import ReplicaError, StorageError
from ..util import ensure_dir
from . import history, snapshots
from .targets import DirTarget, RsyncTarget


@contextmanager
def fetched(svc, target, rels, cancelled):
    """Чтение с цели с сохранением кодека Maildir. На SSH одна сессия на пачку."""
    local = isinstance(target, DirTarget)
    scratch = nullcontext(target.root) if local else tempfile.TemporaryDirectory(
        prefix="replica-read-", dir=ensure_dir(svc.cfg.tmp_dir))
    with scratch as work:
        if isinstance(target, RsyncTarget):
            target.fetch_files(rels, work, cancel=cancelled)
        result = {}
        root = Path(work)
        for rel in rels:
            if not rel or any(part in ("", ".", "..") for part in rel.split("/")):
                raise ReplicaError("Недопустимый путь в описи копии.")
            path = Path(target._abs(rel)) if local else root / rel
            if not local and not isinstance(target, RsyncTarget):
                target.get(rel, str(path))
            try:
                mode = path.lstat().st_mode
            except OSError as exc:
                raise ReplicaError(f"Нет доступа к файлу во внешней копии: {rel}") from exc
            if not stat.S_ISREG(mode) or not path.resolve().is_relative_to(root.resolve()):
                raise ReplicaError(f"Недопустимый файл в копии: {rel}")
            result[rel] = str(path)
        yield result


class Verification:
    """Одно чтение на уникальный путь. Временный индекс хранит только отпечатки."""

    def __init__(self, svc, target, check_cancel, cancelled):
        self.svc = svc
        self.target = target
        self.check_cancel = check_cancel
        self.cancelled = cancelled
        self.batch = {}
        self.read = 0
        self.index = None

    def close(self):
        if self.index is not None:
            self.index.close()

    def record(self, rel, digest):
        if not digest or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ReplicaError(f"Не задана корректная SHA-256 письма: {rel}")
        if self.index is None:
            # SQLite удаляет временный файл при закрытии. Не накапливаем списки
            # путей всех поколений в памяти и не пишем туда имена папок.
            self.index = sqlite3.connect("")
            self.index.execute("CREATE TABLE seen(k BLOB PRIMARY KEY, sha BLOB) WITHOUT ROWID")
        key = hashlib.sha256(rel.encode()).digest()
        value = bytes.fromhex(digest)
        if self.index.execute("INSERT OR IGNORE INTO seen VALUES(?,?)", (key, value)).rowcount:
            return True
        if self.index.execute("SELECT sha FROM seen WHERE k=?", (key,)).fetchone()[0] != value:
            raise ReplicaError(f"В индексах разные SHA-256 одного файла: {rel}")
        return False

    def require(self, rel, digest):
        if self.record(rel, digest):
            self.batch[rel] = digest
            if len(self.batch) >= (32 if isinstance(self.target, RsyncTarget) else 1):
                self.flush()

    def flush(self):
        if not self.batch:
            return
        self.check_cancel()
        try:
            with fetched(self.svc, self.target, self.batch, self.cancelled) as files:
                for rel, path in files.items():
                    self.check_cancel()
                    digest, size = self.svc.store._stream_digest(path)
                    if size <= 0 or digest != self.batch[rel]:
                        raise ReplicaError(f"SHA-256 письма во внешней копии не совпадает со снимком: {rel}")
                    self.read += 1
        except (OSError, StorageError, EOFError, zlib.error) as exc:
            raise ReplicaError(f"Не удалось прочитать письмо из снимка на цели: {exc}") from exc
        self.batch.clear()

    def check_group(self, files):
        """Обратное чтение отправленных rsync снимков и подписей до ротации."""
        for rel, (_, _, local_path) in files.items():
            self.check_cancel()
            with fetched(self.svc, self.target, [rel], self.cancelled) as received:
                if snapshots.file_sha256(received[rel]) != snapshots.file_sha256(local_path):
                    raise ReplicaError(f"SHA-256 копии не совпадает с отправленным файлом: {rel}")


def restore_file(svc, target, source, aid, row, rel, before, cancelled):
    """Восстановить из помеченного зеркала только файл с SHA-256 и размером текущей строки."""
    live = svc.db.get_message(row["id"])
    if (not live or live["account_id"] != aid or live["stored_path"] != row["stored_path"]
            or live["sha256"] != row["sha256"]):
        raise ReplicaError("Во время проверки изменилась запись письма.")
    with fetched(svc, target, [rel], cancelled) as files:
        history._check_cancel(cancelled)
        marker = target.read_marker()
        if not marker or marker.get("id") != svc.db.get_meta("replica_marker_id"):
            raise ReplicaError("Во время восстановления изменилась метка места копии.")
        try:
            history._heal(svc, {"account_id": aid, "source": source}, dict(live, mid=row["id"]), live, None,
                          before=before, stored=files[rel])
        except (StorageError, OSError, EOFError, zlib.error) as exc:
            raise ReplicaError(f"Не удалось восстановить письмо №{row['id']} из внешней копии: {exc}") from exc
    svc.db.add_audit("system", "replica_heal", f"#{aid} message={row['id']} saved={int(before is not None)}")
    path = svc.store.message_path(aid, row["stored_path"])
    st = os.stat(path)
    return st.st_size, st.st_mtime_ns, path
