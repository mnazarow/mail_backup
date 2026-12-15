"""Журнал восстановления. Недописанные файлы остаются в отдельном каталоге.

Перед первым link все имена уже есть в журнале. После сбоя отличаем свои
незавершённые ссылки по inode, а зафиксированные письма — по индексу ящика.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESSIV

from ..errors import StorageError
from ..storage.maildir_store import MaildirStore
from . import history, snapshots

_INSERT = ("INSERT INTO messages(account_id,folder,uidvalidity,uid,message_id,size,internaldate,flags,"
           "stored_path,sha256,subject,from_addr,has_attach,backed_up_at,gone) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
_BATCH = 128


@contextmanager
def staging(svc, target, selection):
    """По одному владельцу на получателя, включая отдельный процесс CLI."""
    root = Path(svc.store.mail_root).resolve(strict=True)
    directory = history._folder(root, ".history-restore", str(target), create=True)
    with history.store_lock(directory, exclusive=True):
        workspace = history._folder(directory, "pending", create=True)
        stamp = workspace / "identity"
        identity = hmac.digest(svc.db.secret.derive("history-restore-area-v1"), str(target).encode(), "sha256")
        if not any(workspace.iterdir()):
            history._publish(stamp, identity)
        if (stamp.is_symlink() or not stamp.is_file() or stamp.stat().st_size != len(identity)
                or not hmac.compare_digest(stamp.read_bytes(), identity)):
            raise StorageError("Не подтверждена метка служебного каталога восстановления.")
        file = workspace / "journal.sqlite"
        for suffix in ("", "-journal", "-wal", "-shm"):
            sidecar = file.with_name(file.name + suffix)
            if sidecar.is_symlink() or (sidecar.exists() and (not sidecar.is_file() or sidecar.stat().st_nlink != 1)):
                raise StorageError("Ссылка вместо журнала восстановления.")
        finished = False
        try:
            with closing(sqlite3.connect(file)) as db:
                session = _Staging(svc, db, target, workspace, selection)
                try:
                    yield session
                except BaseException:
                    db.rollback()
                    session.rollback_links()
                    raise
                finally:
                    # Оставляем журнал, если сам откат не смог подтвердить состояние БД.
                    finished = not session.publishing
        finally:
            if finished:
                # Следующий запуск не должен увидеть частично удалённый журнал.
                retired = directory / ("finished-" + uuid.uuid4().hex)
                workspace.rename(retired)
                history._sync_dir(directory)
                shutil.rmtree(retired)


class _Staging:
    def __init__(self, svc, db, target, workspace, selection):
        self.svc = svc
        self.db = db
        self.target = target
        self.count = 0
        self.reused = 0
        self.cipher = snapshots.snapshot_cipher(svc)
        self.codec = AESSIV(svc.db.secret.derive("history-restore-journal-v1"))
        key_id = self.cipher.key_id_hex if self.cipher else None
        operation = hashlib.sha256(history._json([selection, target, key_id, bool(svc.store.compress)])).digest()
        folder = history._folder(workspace, "letters", create=True)
        self.store = MaildirStore(str(folder), compress=svc.store.compress, fsync=True, min_free_mb=0,
                                  cipher=self.cipher, encrypt=bool(self.cipher), verify_after_write=True)
        self.store.min_free_bytes = svc.store.min_free_bytes
        self.checked_folders: set[str] = set()
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("CREATE TABLE IF NOT EXISTS job(id INTEGER PRIMARY KEY, selection BLOB, publishing INTEGER)")
        db.execute("CREATE TABLE IF NOT EXISTS buffer(mid INTEGER PRIMARY KEY, item BLOB NOT NULL, active INTEGER)")
        row = db.execute("SELECT selection,publishing FROM job WHERE id=1").fetchone()
        self.operation = row[0] if row else operation
        self.publishing = bool(row and row[1])
        self.rollback_links()
        if self.operation != operation:
            # Другой отбор, ключ или источник. Прежние строки не переиспользуем.
            db.execute("DELETE FROM buffer")
            self.operation = operation
        db.execute("INSERT OR REPLACE INTO job VALUES(1,?,0)", (operation,))
        db.execute("UPDATE buffer SET active=0")
        db.commit()
        self.workspace = workspace
        history._sync_dir(workspace)

    def _aad(self, mid):
        return [str(self.target).encode(), self.operation, str(mid).encode()]

    def _read(self, mid, blob):
        try:
            row = json.loads(self.codec.decrypt(blob, self._aad(mid)))
        except (ValueError, InvalidTag, TypeError) as exc:
            raise StorageError("Нарушена целостность журнала восстановления.") from exc
        if not isinstance(row, list) or len(row) != 15 or row[0] != self.target:
            raise StorageError("Недопустимая запись журнала восстановления.")
        return row

    def _rows(self):
        with closing(self.db.execute("SELECT mid,item FROM buffer WHERE active=1 ORDER BY mid")) as rows:
            for mid, blob in rows:
                yield self._read(mid, blob)

    def _paths(self, rel):
        src = Path(self.store.message_path(self.target, rel))
        dst = Path(self.svc.store.message_path(self.target, rel))
        for path, base in ((src, self.store.mail_root), (dst, self.svc.store.mail_root)):
            if (path.parent.name != "cur" or path.is_symlink()
                    or path.parent.resolve() != Path(base).resolve() / f"account_{self.target}" / Path(rel).parent):
                raise StorageError("Недопустимый путь при восстановлении письма.")
        return src, dst

    def write(self, name, uid, raw, flags):
        if name not in self.checked_folders:
            rel = Path(self.store.folder_relpath(name, "/"))
            folder = history._folder(self.store.mail_root, f"account_{self.target}", *rel.parts)
            for part in ("cur", "new", "tmp"):
                history._folder(folder, part)
            if len(self.checked_folders) >= 1000:
                self.checked_folders.clear()
            self.checked_folders.add(name)
        return self.store.store_message(self.target, name, "/", uid, raw, flags=flags)

    def resume(self, row):
        mid = row["mid"]
        data = self.db.execute("SELECT item FROM buffer WHERE mid=?", (mid,)).fetchone()
        if not data:
            return False
        saved = self._read(mid, data[0])
        src, _ = self._paths(saved[8])
        if not src.exists():
            return False
        self.store.verify_message(self.target, {**row, "stored_path": saved[8]})
        self.reused += 1
        self.db.execute("UPDATE buffer SET active=1 WHERE mid=?", (mid,))
        self._checkpoint()
        return True

    def add(self, mid, entry):
        blob = self.codec.encrypt(history._json(entry), self._aad(mid))
        self.db.execute("INSERT OR REPLACE INTO buffer VALUES(?,?,1)", (mid, blob))
        self._checkpoint()

    def _checkpoint(self):
        self.count += 1
        if self.count < 4 or self.count % _BATCH == 0:
            self.db.commit()

    def rollback_links(self):
        if not self.publishing:
            return
        # Даже при неопределённом результате COMMIT нельзя удалять опубликованные файлы.
        # Хеши путей на диске исключают полный проход по таблице messages для каждой ссылки.
        target = self.target
        with self.svc.db.transaction() as conn:
            history._source(self.svc, target, conn)
            self.db.execute("CREATE TEMP TABLE IF NOT EXISTS refs(digest BLOB PRIMARY KEY) WITHOUT ROWID")
            self.db.execute("DELETE FROM refs")
            last = 0
            while True:
                page = self.svc.db.messages_after_id(target, last, limit=500)
                if not page:
                    break
                self.db.executemany("INSERT OR IGNORE INTO refs VALUES(?)",
                                    ((hashlib.sha256(os.fsencode(r["stored_path"])).digest(),) for r in page))
                last = int(page[-1]["id"])
            dirty = set()
            for entry in self._rows():
                key = hashlib.sha256(os.fsencode(entry[8])).digest()
                if self.db.execute("SELECT 1 FROM refs WHERE digest=?", (key,)).fetchone():
                    continue
                src, dst = self._paths(entry[8])
                if dst.exists() and src.samefile(dst):
                    dst.unlink()
                    dirty.add(dst.parent)
                    if len(dirty) >= _BATCH:
                        for path in dirty:
                            history._sync_dir(path)
                        dirty.clear()
            for path in dirty:
                history._sync_dir(path)
        self.db.execute("UPDATE job SET publishing=0 WHERE id=1")
        self.db.commit()
        self.publishing = False

    def publish(self, expected, source, cancelled):
        if expected != self.count or self.db.execute("SELECT COUNT(*) FROM buffer WHERE active=1").fetchone()[0] != expected:
            raise StorageError("Журнал содержит неполный набор писем.")
        self.db.execute("UPDATE job SET publishing=1 WHERE id=1")
        self.db.commit()
        history._sync_dir(self.workspace)
        self.publishing = True
        dirty = set()
        for entry in self._rows():
            history._check_cancel(cancelled)
            if snapshots.snapshot_cipher(self.svc) is not self.cipher:
                raise StorageError("Ключ или режим шифрования изменился при восстановлении.")
            src, dst = self._paths(entry[8])
            self.svc.store.folder_dir(self.target, entry[1])
            try:
                os.link(src, dst)
            except OSError as exc:
                raise StorageError("Не удалось опубликовать письмо. Проверьте поддержку жёстких ссылок и место на диске.") from exc
            self.svc.store.verify_message(self.target, {"stored_path": entry[8], "size": entry[5], "sha256": entry[9]})
            dirty.add(dst.parent)
            if len(dirty) >= _BATCH:
                for path in dirty:
                    history._sync_dir(path)
                dirty.clear()
        for path in dirty:
            history._sync_dir(path)
        history._check_cancel(cancelled)
        with self.svc.db.transaction() as conn:
            history._stable(self.svc, self.target)
            if source != history._source(self.svc, self.target, conn) or snapshots.snapshot_cipher(self.svc) is not self.cipher:
                raise StorageError("Ящик или ключ изменились при восстановлении.")
            with closing(self._rows()) as entries:
                conn.executemany(_INSERT, entries)
            history._check_cancel(cancelled)
        self.publishing = False
