"""Двухэтапный перенос каталога данных SQLite или PostgreSQL на другой том."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sqlite3
import stat
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from itertools import zip_longest
from pathlib import Path

import yaml

from . import disaster, key_backup
from .config import load_config
from .database import Database
from .errors import MailArchiverError, StorageError, ValidationError
from .replica import snapshots
from .security import SecretBox
from .storage import MaildirStore, crypto

_DB = "mailarchiver.db"
_SQLITE = {_DB + suffix for suffix in ("", "-wal", "-shm", "-journal")}
_BLOCK = 1024 * 1024


def _stamp(st):
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def _identity(path):
    st = path.stat()
    return [st.st_dev, st.st_ino]


def _digest(path, digest=None):
    if digest is None:
        digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(_BLOCK), b""):
            digest.update(block)
    return digest.hexdigest()


def _tree(root, *, live=False):
    """Относительные пути в воспроизводимом порядке, включая пустые каталоги."""
    def visit(folder):
        with os.scandir(folder) as entries:
            children = sorted(entries, key=lambda entry: entry.name)
        for entry in children:
            path = Path(entry.path)
            name = path.relative_to(root).as_posix()
            try:
                st = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    yield name, None
                    yield from visit(path)
                elif not stat.S_ISREG(st.st_mode):
                    raise StorageError("В архиве обнаружена ссылка или специальный файл.")
                elif name not in _SQLITE:
                    yield name, _stamp(st)
            except FileNotFoundError:
                if not live:
                    raise
    yield from visit(root)


def _copy(source, target, expected, *, live=False):
    """Копия без перезаписи, с обратным чтением. Изменяемый файл догонит второй проход."""
    checksum = hashlib.sha256()
    fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as src, target.open("xb") as dst:
        os.chmod(target, 0o600)
        before = os.fstat(src.fileno())
        if stat.S_ISREG(before.st_mode) and _stamp(before) == expected:
            left = before.st_size
            while left:
                block = src.read(min(left, _BLOCK))
                if not block:
                    break
                left -= len(block)
                dst.write(block)
                checksum.update(block)
            dst.flush()
            os.fsync(dst.fileno())
            if not left and _stamp(source.lstat()) == expected:
                os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
                if _digest(target) != checksum.hexdigest():
                    raise StorageError("SHA-256 после записи на другой том не совпал.")
                return checksum.hexdigest()
    if not live:
        raise StorageError("Исходный файл изменился при переключении.")
    return None


@contextmanager
def _source_index(cfg, box):
    if cfg.db_url:
        db = Database(cfg.db_target, box)
        try:
            yield db.connect()
        finally:
            db.close_all()
    else:
        with closing(snapshots._read_sqlite(cfg.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn


def _context(config, to, postgres=False):
    path = Path(config).absolute()
    if not path.is_file() or path.is_symlink() or not Path(to).is_absolute() or ".." in Path(to).parts:
        raise ValidationError("Нужен обычный файл настроек и абсолютный путь назначения без переходов наверх.")
    raw = path.read_bytes()
    cfg = load_config(str(path), create_dirs=False)
    if bool(cfg.db_url) != postgres or os.environ.get("MA_TEST_PG"):
        raise ValidationError("Проверьте тип базы и флаг --postgres. Перенос тестовой схемы MA_TEST_PG запрещён.")
    if not Path(cfg.get("paths", "data_dir") or "").is_absolute():
        raise ValidationError("Укажите абсолютный paths.data_dir в YAML.")
    src = Path(cfg.data_dir)
    dest = Path(to).parent.resolve(strict=True) / Path(to).name
    stage = dest.with_name("." + dest.name + ".mailarchiver-move")
    if (not src.is_dir() or src.is_symlink() or (not postgres and not Path(cfg.db_path).is_file())
            or Path(cfg.db_path).is_symlink()
            or os.path.lexists(dest) or path.resolve().is_relative_to(src.resolve())):
        raise ValidationError("Нужны существующие исходные данные, отдельный конфиг и новый каталог назначения.")
    if os.path.lexists(src / _JOURNAL):
        raise StorageError("Предыдущее переключение тома ещё не завершено.")
    keys, blocked = key_backup._active(cfg)
    box = SecretBox(keys["secret.key"].strip())
    for folder in blocked:
        root = Path(folder).resolve()
        if any(p.is_relative_to(root) or root.is_relative_to(p) for p in (dest, stage)):
            raise ValidationError("Назначение пересекается с данными, репликой или историей.")
    with _source_index(cfg, box) as db:
        identity = (list(db.execute("SELECT current_database(),current_schema(),oid FROM pg_namespace "
                                    "WHERE nspname=current_schema()").fetchone()) + [cfg.db_url]
                    if postgres else _identity(Path(cfg.db_path)))
        for section, option in (("storage", "encryption_key_file"), ("export", "tmp_dir"), ("replica", "dir_path")):
            override = db.execute("SELECT value FROM settings WHERE key=?", (f"{section}.{option}",)).fetchone()
            for value in (cfg.get(section, option), json.loads(override[0]) if override else None):
                if value and (not Path(value).is_absolute() or Path(value).resolve().is_relative_to(src.resolve())):
                    raise ValidationError(f"Вынесите явный путь {section}.{option} за пределы исходного архива.")
    if path.read_bytes() != raw:
        raise StorageError("Настройки изменились во время чтения.")
    signer = hmac.new(box.derive("volume-move-v1"), digestmod="sha256")
    signer.update(json.dumps([str(path), hashlib.sha256(raw).hexdigest(), str(src), _identity(src), str(dest),
                              _identity(dest.parent), identity,
                              hashlib.sha256(keys.get("storage.key", b"")).hexdigest()]).encode())
    cipher = None
    if "storage.key" in keys:
        active, *prior = crypto.decode_keys(keys["storage.key"])
        cipher = crypto.StorageCipher(active)
        cipher.previous = tuple(crypto.StorageCipher(k) for k in prior)
    return path, raw, src, dest, stage, box, signer, cipher, cfg


def _token(stage, signer):
    manifest = stage / "manifest.db"
    if (not stage.is_dir() or stage.is_symlink() or not manifest.is_file() or manifest.is_symlink()
            or (os.name == "posix" and (stage.stat().st_uid != os.geteuid() or stage.stat().st_mode & 0o077))):
        raise StorageError("Не найден закрытый каталог подготовленной копии.")
    signer.update(json.dumps(_identity(stage)).encode())
    return _digest(manifest, signer)


def _preverify(src, tree, catalog, cipher, cfg, box):
    """Проверить почту заранее. Привязать результат к файлу, его версии и строке индекса."""
    store = MaildirStore(str(tree / "mailboxes"), cipher=cipher)
    verified = last = 0
    with _source_index(cfg, box) as db:
        maximum = db.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
        while last < maximum:
            rows = db.execute("SELECT id,account_id,stored_path,sha256,size FROM messages WHERE id>? AND id<=? "
                              "ORDER BY id LIMIT 500", (last, maximum)).fetchall()
            if not rows:
                break
            for row in rows:
                last = row["id"]
                name = Path(store.message_path(row["account_id"], row["stored_path"])).relative_to(tree).as_posix()
                old = catalog.execute("SELECT src FROM files WHERE name=?", (name,)).fetchone()
                if not old:
                    continue
                try:
                    if _stamp((src / name).lstat()) != old[0]:
                        continue
                except FileNotFoundError:
                    continue
                store.verify_message(row["account_id"], row)
                catalog.execute("UPDATE files SET eml=? WHERE name=?", (_index(row), name))
                verified += 1
    return verified


def _index(row):
    return json.dumps([row["account_id"], row["sha256"], row["size"]])


def prepare(config, to, *, postgres=False):
    started = time.monotonic()
    _, _, src, dest, stage, box, signer, cipher, cfg = _context(config, to, postgres)
    stage.mkdir(mode=0o700)
    tree = stage / "tree"
    tree.mkdir(mode=0o700)
    copied = size = deferred = 0
    with closing(sqlite3.connect(stage / "manifest.db")) as catalog:
        catalog.execute("CREATE TABLE files(name TEXT PRIMARY KEY,src TEXT,dst TEXT,sha TEXT,eml TEXT)")
        for name, signature in _tree(src, live=True):
            target = tree / name
            if signature is None:
                target.mkdir(mode=0o700)
                continue
            try:
                digest = _copy(src / name, target, signature, live=True)
            except FileNotFoundError:
                digest = None
            if not digest:
                deferred += 1
                continue
            st = target.stat()
            catalog.execute("INSERT INTO files VALUES (?,?,?,?,NULL)", (name, signature, _stamp(st), digest))
            copied += 1
            size += st.st_size
        verified = _preverify(src, tree, catalog, cipher, cfg, box)
        catalog.commit()
    key_backup._sync(stage)
    return {"destination": str(dest), "prepared": copied, "bytes": size, "deferred": deferred,
            "verified_messages": verified, "confirm": _token(stage, signer), "switched": False,
            "seconds": round(time.monotonic() - started, 3)}


class _MovedStore(MaildirStore):
    """Не расшифровывать второй раз уже проверенную и с тех пор неизменную почту."""
    def __init__(self, root, cipher, catalog):
        super().__init__(str(root / "mailboxes"), cipher=cipher)
        self.root = root
        self.catalog = catalog
        self.reused = 0

    def verify_message(self, account_id, row):
        name = Path(self.message_path(account_id, row["stored_path"])).relative_to(self.root).as_posix()
        previous = self.catalog.execute("SELECT eml FROM reused WHERE name=?", (name,)).fetchone()
        if previous and previous[0] == _index(row):
            self.reused += 1
        else:
            super().verify_message(account_id, row)


def _update_hash(digest, name, source, target):
    data = [name, source, _stamp(target.lstat()) if source else None]
    digest.update(json.dumps(data).encode())


def _delta(src, stage, candidate, catalog, verify_all):
    copied = reused = 0
    digest = hashlib.sha256()
    catalog.execute("CREATE TEMP TABLE reused(name TEXT PRIMARY KEY,eml TEXT)")
    for name, signature in _tree(src):
        target = candidate / name
        if signature is None:
            target.mkdir(mode=0o700)
        else:
            prior = catalog.execute("SELECT src,dst,eml,sha FROM files WHERE name=?", (name,)).fetchone()
            if prior and prior[0] == signature:
                prepared = stage / "tree" / name
                if (prepared.resolve() != prepared or not prepared.is_file()
                        or _stamp(prepared.lstat()) != prior[1]):
                    raise StorageError("Подготовленная копия изменилась. Повторите подготовку.")
                if verify_all and (_digest(prepared) != prior[3] or _digest(src / name) != prior[3]):
                    raise StorageError("При повторном чтении обнаружено расхождение SHA-256.")
                # Переименование внутри нового тома. Исходное дерево не затрагиваем.
                os.rename(prepared, target)
                catalog.execute("INSERT INTO reused VALUES(?,?)", (name, prior[2]))
                reused += 1
            else:
                _copy(src / name, target, signature)
                copied += 1
        _update_hash(digest, name, signature, target)
    return digest.digest(), copied, reused


def _unchanged(src, candidate, previous):
    digest = hashlib.sha256()
    for source, target in zip_longest(_tree(src), _tree(candidate)):
        if not source or not target or source[0] != target[0] or (source[1] is None) != (target[1] is None):
            raise StorageError("Во время переключения состав каталогов изменился.")
        name, signature = source
        _update_hash(digest, name, signature, candidate / name)
        if signature is None:
            key_backup._sync(candidate / name)
    if not hmac.compare_digest(previous, digest.digest()):
        raise StorageError("Во время переключения данные изменились. Проверьте остановку всех процессов.")
    key_backup._sync(candidate)


def _database(src, candidate, dest, box, cipher, catalog, cfg):
    new_db = candidate / _DB
    with closing(snapshots._read_sqlite(str(src / _DB))) as source, closing(sqlite3.connect(new_db)) as copy:
        os.chmod(new_db, 0o600)
        source.backup(copy)
        snapshots._check_sqlite(copy)
        if copy.execute("PRAGMA foreign_key_check").fetchone():
            raise StorageError("Нарушена целостность ссылок SQLite.")
        # Только в копии. Экспорты хранят абсолютные пути, почта — относительные.
        for table in ("exports", "case_exports"):
            for pk, value in copy.execute(f"SELECT id,path FROM {table} WHERE path<>''"):
                old = Path(value)
                if old.is_absolute():
                    if not old.resolve().is_relative_to((src / "exports").resolve()):
                        raise StorageError("Обнаружен экспорт вне каталога данных.")
                    new = dest / "exports" / old.resolve().relative_to((src / "exports").resolve())
                    copy.execute(f"UPDATE {table} SET path=? WHERE id=?", (str(new), pk))
        copy.commit()
    db = Database(str(new_db), box, wal=bool(cfg.get("database", "wal", True)))
    try:
        if db.active_jobs() or db.scalar("SELECT COUNT(*) FROM retention_batches") or db.scalar(
                "SELECT COUNT(*) FROM webmail_drafts WHERE status='sending'"):
            raise StorageError("Дождитесь завершения заданий, очистки и отправки писем.")
        store = _MovedStore(candidate, cipher, catalog)
        result = disaster._verify(db, store, candidate, required=cfg.get("history", "native", []))
        return dict(result, reused_messages=store.reused)
    finally:
        db.close_all()


def _publish(path, raw, candidate, dest, token, expected_url="", check_lock=None):
    document = yaml.safe_load(raw)
    document["paths"]["data_dir"] = str(dest)
    backup = path.with_name(path.name + ".before-" + token[:16])
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        new_path = Path(out.name)
    try:
        with new_path.open("wb") as stream:
            stream.write(yaml.safe_dump(document, allow_unicode=True, sort_keys=False).encode())
            stream.flush()
            os.fsync(stream.fileno())
        checked = load_config(str(new_path), create_dirs=False)
        if checked.db_url != expected_url or checked.data_dir != str(dest):
            raise StorageError("Не подтверждён новый каталог данных.")
        with os.fdopen(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as old:
            old.write(raw)
            old.flush()
            os.fsync(old.fileno())
        key_backup._sync(path.parent)
        dest.mkdir(mode=0o700)
        os.replace(candidate, dest)
        key_backup._sync(dest.parent)
        if path.is_symlink() or path.read_bytes() != raw:
            raise StorageError("Настройки изменены. Переключение отменено.")
        if check_lock:
            check_lock()
        os.replace(new_path, path)
        key_backup._sync(path.parent)
    finally:
        new_path.unlink(missing_ok=True)
    return str(backup)


_JOURNAL = ".mailarchiver-volume-pending"


def _exports(conn, src, dest):
    for table in ("exports", "case_exports"):
        for pk, value in conn.execute(f"SELECT id,path FROM {table} WHERE path<>''").fetchall():
            old = Path(value)
            if not old.is_absolute():
                continue
            if old.is_relative_to(dest / "exports"):
                continue
            if ".." in old.parts or not old.is_relative_to(src / "exports"):
                raise StorageError("Обнаружен экспорт вне каталога данных.")
            new = dest / old.relative_to(src)
            conn.execute(f"UPDATE {table} SET path=? WHERE id=?", (str(new), pk))


def _journal(candidate, src, dest, db):
    data = [str(src), str(dest), hashlib.sha256(db.path.encode()).hexdigest()]
    with (candidate / _JOURNAL).open("x", encoding="ascii") as stream:
        stream.write(db.secret.encrypt(json.dumps(data)))
        stream.flush()
        os.fsync(stream.fileno())
    key_backup._sync(candidate)


def finish_move(db, destination):
    """Повтор после обрыва между атомарной заменой YAML и COMMIT PostgreSQL."""
    dest = Path(destination)
    journal = dest / _JOURNAL
    if not os.path.lexists(journal):
        return
    if journal.is_symlink() or not journal.is_file() or journal.stat().st_size > 65536:
        raise StorageError("Некорректный журнал переноса тома.")
    src, target, stamp = json.loads(db.secret.decrypt(journal.read_text(encoding="ascii")))
    if target != str(dest) or not hmac.compare_digest(stamp, hashlib.sha256(db.path.encode()).hexdigest()):
        raise StorageError("Настройки не совпадают с журналом переноса.")
    with db.transaction() as conn:
        _exports(conn, Path(src), dest)
    journal.unlink()
    key_backup._sync(dest)


@contextmanager
def _locked_index(cfg, src, box):
    if not cfg.db_url:
        with closing(sqlite3.connect((src / _DB).resolve().as_uri() + "?mode=rw", uri=True, timeout=2)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            yield lock, None, None
        return
    from .coordination import ArchiveLock, SessionLock
    session = SessionLock(cfg.db_url)
    archive = ArchiveLock(src)
    db = Database(cfg.db_target, box)
    try:
        if not session.acquire() or not archive.acquire():
            raise StorageError("Остановите все координаторы перед переключением.")
        with db.transaction() as conn:
            def check():
                if not (conn.in_transaction and conn.execute("SELECT 1").fetchone()
                        and session.check() and archive.check()):
                    raise StorageError("Потеряна блокировка при переключении тома.")
            yield conn, db, check
            check()
    finally:
        db.close_all()
        archive.close()
        session.close()


def switch(config, to, *, confirm, stopped=False, verify_all=False, postgres=False):
    if not stopped or not confirm:
        raise ValidationError("Остановите службу и все процессы записи. Нужны --stopped и --confirm из prepare.")
    started = time.monotonic()
    path, raw, src, dest, stage, box, signer, cipher, cfg = _context(config, to, postgres)
    if not hmac.compare_digest(_token(stage, signer.copy()), confirm):
        raise ValidationError("Не совпадают подтверждение, исходный архив, том, настройки или опись.")
    candidate = stage / "candidate"
    with _locked_index(cfg, src, box) as (lock, pg, check_lock):
        if (lock.execute("SELECT 1 FROM jobs WHERE status IN ('queued','running') LIMIT 1").fetchone()
                or lock.execute("SELECT 1 FROM retention_batches LIMIT 1").fetchone()
                or lock.execute("SELECT 1 FROM webmail_drafts WHERE status='sending' LIMIT 1").fetchone()):
            raise StorageError("Дождитесь завершения заданий, очистки и отправки писем.")
        candidate.mkdir(mode=0o700)
        with closing(snapshots._read_sqlite(str(stage / "manifest.db"), immutable=True)) as catalog:
            signature, copied, reused = _delta(src, stage, candidate, catalog, verify_all)
            if pg is None:
                result = _database(src, candidate, dest, box, cipher, catalog, cfg)
            else:
                store = _MovedStore(candidate, cipher, catalog)
                result = disaster._verify(pg, store, candidate, required=cfg.get("history", "native", []))
                result["reused_messages"] = store.reused
                _exports(lock, src, dest)
        _unchanged(src, candidate, signature)
        if not hmac.compare_digest(_context(config, to, postgres)[6].digest(), signer.digest()):
            raise StorageError("Настройки изменились. Переключение отменено.")
        if pg is not None:
            _journal(candidate, src, dest, pg)
        backup = _publish(path, raw, candidate, dest, confirm, cfg.db_url, check_lock)
    if postgres:
        (dest / _JOURNAL).unlink()
        key_backup._sync(dest)
    return dict(result, switched=True, copied=copied, reused=reused, verify_all=verify_all,
                destination=str(dest), backup=backup,
                staging=str(stage), seconds=round(time.monotonic() - started, 3))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="op", required=True)
    for name in ("prepare", "switch"):
        command = sub.add_parser(name)
        command.add_argument("--config", required=True)
        command.add_argument("--postgres", action="store_true", help="перенос файлов без смены базы PostgreSQL")
        command.add_argument("--to", required=True)
        if name == "switch":
            command.add_argument("--confirm", required=True)
            command.add_argument("--stopped", action="store_true", required=True)
            command.add_argument("--verify-all", action="store_true", help="перечитать и уже проверенные файлы")
    args = parser.parse_args(argv)
    try:
        result = (prepare(args.config, args.to, postgres=args.postgres) if args.op == "prepare" else
                  switch(args.config, args.to, confirm=args.confirm, stopped=args.stopped, verify_all=args.verify_all,
                         postgres=args.postgres))
        print(json.dumps(result))
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        print(exc.message if isinstance(exc, MailArchiverError) else
              f"Перенос не завершён ({type(exc).__name__}). Проверьте paths.data_dir.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
