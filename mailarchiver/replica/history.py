"""Независимые зашифрованные версии почтовых ящиков в локальном каталоге.

Адрес объекта зависит от SHA-256 исходных байтов и ключа. EML хранится целиком
или в виде последовательности блоков, разделённых по границам MIME.
Индекс версии содержит только метаданные и ссылки на объекты. Точка становится
видна после публикации подписанной квитанции, существующие версии не заменяются.
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
import zlib
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from datetime import datetime, time, timezone
from functools import wraps
from pathlib import Path

import zstandard

from ..errors import JobCancelled, MailArchiverError, StorageError, ValidationError
from ..storage.crypto import StorageCipher, keychain
from ..util import utcnow_iso
from . import snapshots

_VAULT = ".mailarchiver-history"
_ID = re.compile(r"\d{8}T\d{12}Z-[0-9a-f]{16}")
_FIELDS = ("folder", "uidvalidity", "uid", "message_id", "size", "internaldate", "flags",
           "sha256", "subject", "from_addr", "has_attach", "gone")
_FAILURES = (OSError, StorageError, EOFError, zlib.error, zstandard.ZstdError, ValueError)
_CODECS = {"gzip": ".gz.enc", "zstd": ".zst.enc"}
_MIME_LINE = re.compile(rb"^--[^\r\n]{1,200}(?:\r?\n|$)", re.MULTILINE)
_HEAD_END = re.compile(rb"\r?\n\r?\n")
_ATTACHMENT = re.compile(rb"^(?:content-transfer-encoding:\s*base64|content-disposition:\s*attachment)",
                          re.IGNORECASE | re.MULTILINE)


def _json(data) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _check_account(account_id):
    if isinstance(account_id, bool) or not isinstance(account_id, int) or account_id <= 0:
        raise ValidationError("Укажите положительный номер ящика.")
    return account_id


def _source(svc, aid, conn=None):
    sql = "SELECT host, port, username, server_id FROM accounts WHERE id=?"
    if conn is not None and svc.db.is_pg:
        sql += " FOR UPDATE"
    row = conn.execute(sql, (aid,)).fetchone() if conn is not None else svc.db.query_one(sql, (aid,))
    if not row:
        raise ValidationError(f"Ящик №{aid} не найден.")
    return svc.db._imap_key(row["host"], row["port"], row["username"], row["server_id"])


def _stable(svc, aid):
    if svc.db.scalar("SELECT 1 FROM retention_batches WHERE account_id=? LIMIT 1", (aid,)):
        raise StorageError("Не завершена очистка ящика. Повторите операцию позже.")


def _check_cancel(cancelled):
    if cancelled and cancelled():
        raise JobCancelled("Работа с версией архива отменена.")


def _marker_key(root):
    return "history_root:" + hashlib.sha256(os.fsencode(os.path.normpath(root))).hexdigest()


@contextmanager
def store_lock(root, *, exclusive=False):
    """Общий замок защищает весь проход, включая ещё не опубликованные блоки.

    На каталоге, без создания файлов в режиме просмотра. Очистка и восстановление
    с журналом требуют поддержки flock, при занятом замке нет ожидания в очереди.
    """
    if os.name != "posix":
        if exclusive:
            raise StorageError("Для этой операции нужна файловая система с flock.")
        yield
        return
    import fcntl
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise StorageError("Не удалось открыть каталог хранилища для блокировки.") from exc
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except OSError as exc:
            raise StorageError("Хранилище занято или не поддерживает блокировку. Повторите позже.") from exc
        yield
    finally:
        os.close(fd)


def _shared(fn):
    @wraps(fn)
    def guarded(svc, root, *args, **kwargs):
        with store_lock(root):
            return fn(svc, root, *args, **kwargs)
    return guarded


def _folder(root, *parts, create=False):
    current = Path(root)
    for part in parts:
        current /= part
        if create and not current.exists():
            current.mkdir(mode=0o700, exist_ok=True)
            _sync_dir(current.parent)
        if current.is_symlink():
            raise StorageError("Символическая ссылка внутри хранилища версий запрещена.")
    return current


def _vault(svc, root, *, create=False):
    base = Path(root)
    if not base.is_absolute() or not base.is_dir() or base.is_symlink() or base == base.parent:
        raise ValidationError("Укажите абсолютный путь к существующему каталогу хранилища версий.")
    base = base.resolve(strict=True)
    active = Path(svc.cfg.mail_root).resolve()
    if (base.is_relative_to(Path(svc.cfg.data_dir).resolve()) or active.is_relative_to(base)
            or base.is_relative_to(active)):
        raise ValidationError("Хранилище версий должно быть отдельно от каталога писем.")
    previous = svc.db.get_meta(_marker_key(root))
    vault = _folder(base, _VAULT, create=create and not previous)
    marker = vault / "identity"
    key = svc.db.secret.derive("history-v1-identity")
    if not vault.exists() and not create and not previous:
        return vault
    if create and not previous and not marker.exists() and not any(vault.iterdir()):
        nonce = uuid.uuid4().bytes
        _publish(marker, nonce + hmac.digest(key, nonce, "sha256"))
    if marker.is_symlink() or not marker.is_file() or marker.stat().st_size != 48:
        raise StorageError("Отсутствует метка хранилища версий. Проверьте подключение диска.")
    identity = marker.read_bytes()
    if (not hmac.compare_digest(identity[16:], hmac.digest(key, identity[:16], "sha256"))
            or (previous and previous != identity.hex())):
        raise StorageError("Хранилище версий не принадлежит этому архиву или отсутствует метка.")
    return vault


def _cipher(svc, kid=None):
    fallback = StorageCipher(svc.db.secret.derive("history-v1-data"))
    if kid is None:
        return snapshots.snapshot_cipher(svc) or fallback
    for cipher in (*keychain(svc.store.cipher), fallback):
        if cipher is not None and cipher.key_id_hex == kid:
            return cipher
    raise StorageError("Ключ этой версии недоступен. Верните исходный ключ шифрования.")


@contextmanager
def _staged(path, *, suffix=""):
    """Приватный временный файл на том же томе. Сбой до публикации не создаёт точки."""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", suffix=suffix, delete=False) as fh:
        tmp = Path(fh.name)
        try:
            yield fh
        finally:
            tmp.unlink(missing_ok=True)


def _sync_dir(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _publish(path, data):
    """Атомарное создание без перезаписи, включая конкурирующих писателей."""
    with _staged(path) as out:
        if callable(data):
            data(out)
        else:
            out.write(data)
        out.flush()
        os.fchmod(out.fileno(), 0o400)
        os.fsync(out.fileno())
        try:
            os.link(out.name, path)
        except FileExistsError:
            return False
        _sync_dir(path.parent)
    return True


def _sign(svc, info):
    return hmac.new(svc.db.secret.derive("history-v1-receipt"), _json(info), hashlib.sha256).hexdigest()


def _point_dir(vault, aid, create=False):
    return _folder(vault, "points", str(_check_account(aid)), create=create)


def _receipt(svc, vault, aid, point):
    if not _ID.fullmatch(point):
        raise ValidationError("Некорректный идентификатор версии.")
    path = _point_dir(vault, aid) / (point + ".json")
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
            raise ValueError
        document = json.loads(path.read_bytes())
        info = document["info"]
        if (not hmac.compare_digest(_sign(svc, info), document["signature"]) or info["version"] != 1
                or info["account_id"] != aid or info["point"] != point):
            raise ValueError
        return info
    except (ValueError, TypeError, KeyError, OSError, RecursionError) as exc:
        raise StorageError(f"Отсутствует версия {point} или нарушена подпись описи.") from exc


@_shared
def list_points(svc, root, account_id):
    """Повреждённые квитанции видны отдельно, без доверия данным из них."""
    return _list_points(svc, _vault(svc, root), account_id)


def _list_points(svc, vault, account_id):
    directory = _point_dir(vault, account_id)
    if not directory.exists():
        return []
    entries = []
    for path in sorted(directory.iterdir(), reverse=True):
        if path.suffix != ".json":
            continue
        try:
            entries.append(_receipt(svc, vault, account_id, path.stem))
        except (StorageError, ValidationError):
            entries.append({"point": path.stem if _ID.fullmatch(path.stem) else "?", "damaged": True})
    return entries


def _select(svc, root, aid, point):
    value = str(point or "").strip()
    if _ID.fullmatch(value):
        return _receipt(svc, _vault(svc, root), aid, value)
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if len(value) == 10:
            at = datetime.combine(at.date(), time.max)
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValidationError("Нужен идентификатор точки, дата или время ISO 8601.") from exc
    for info in list_points(svc, root, aid):
        if info.get("damaged"):
            # Имя файла не даёт права восстановить письмо. Запрещаем
            # молча откатывать выбор на более старую версию.
            if not _ID.fullmatch(info["point"]) or info["point"][:22] <= at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"):
                raise StorageError("Подпись версии не подтверждена. Выберите исправную версию по идентификатору.")
            continue
        if datetime.fromisoformat(info["created_at"]) <= at:
            return info
    raise ValidationError("На указанную дату нет завершённой версии этого ящика.")


@contextmanager
def _pack_index(stream, cipher):
    """Отдельно зашифрованные блоки JSONL. Даже на временном диске нет открытого индекса."""
    batch = bytearray()

    def flush():
        payload = cipher.encrypt(gzip.compress(batch, compresslevel=6, mtime=0))
        stream.write(len(payload).to_bytes(4, "big"))
        stream.write(payload)
        batch.clear()

    def write(line):
        batch.extend(line)
        if len(batch) >= 1024 * 1024:
            flush()

    yield write
    if batch or not stream.tell():
        flush()


def _index(svc, vault, info):
    """Сначала проверить привязку зашифрованного индекса к подписанной точке."""
    path = _point_dir(vault, info["account_id"]) / (info["point"] + ".idx")
    cipher = _cipher(svc, info["key_id"])
    try:
        if path.is_symlink() or not path.is_file():
            raise StorageError("Индекс версии отсутствует.")
        # После проверки не читаем хранилище повторно. Иначе при сбое или
        # подмене между проходами могла использоваться другая версия файла.
        with path.open("rb") as stream, tempfile.TemporaryFile() as verified:
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
                verified.write(block)
            if digest.hexdigest() != info["index_sha256"]:
                raise StorageError("SHA-256 индекса не совпадает с подписанной описью.")
            verified.seek(0)
            count = 0
            while header := verified.read(4):
                size = int.from_bytes(header, "big")
                data = gzip.decompress(cipher.decrypt(verified.read(size)))
                for line in data.splitlines():
                    count += 1
                    yield json.loads(line)
            if count != info["messages"]:
                raise StorageError("Индекс версии прочитан не полностью.")
    except (OSError, EOFError, ValueError, zlib.error) as exc:
        raise StorageError(f"Не удалось прочитать индекс версии: {exc}") from exc


def _live(svc, aid, high=None):
    last = 0
    while True:
        rows = svc.db.messages_after_id(aid, last, limit=1000)
        if not rows:
            return
        for row in rows:
            last = int(row["id"])
            if high is not None and last > high:
                return
            record = {field: row[field] for field in _FIELDS}
            record["mid"] = last
            record["path_sha256"] = hashlib.sha256(os.fsencode(row["stored_path"] or "")).hexdigest()
            yield record, row["stored_path"]


def _object(vault, cipher, digest, create=False, *, compression="gzip", parts=False):
    if not re.fullmatch("[a-f0-9]{64}", digest or ""):
        raise StorageError("Некорректный SHA-256 в индексе писем.")
    folder = _folder(vault, "objects", cipher.key_id_hex, digest[:2], create=create)
    return folder / (digest + (".parts" if parts else "") + _CODECS[compression])


def _parts(raw):
    """Только разрезаем байты. Нестандартная MIME-разметка может снизить дедупликацию."""
    offset = previous = 0
    for boundary in _MIME_LINE.finditer(raw):
        end = boundary.start()
        start, previous = previous, boundary.end()
        if not start or end - start < 4096:
            continue
        sep = _HEAD_END.search(raw, start, min(end, start + 32768))
        if not sep or end - sep.end() < 4096 or not _ATTACHMENT.search(raw, start, sep.start()):
            continue
        yield raw[offset:sep.end()]
        # Байты MIME-тела, включая оригинальные переносы строк, без декодирования.
        for pos in range(sep.end(), end, 1024 * 1024):
            yield raw[pos:min(end, pos + 1024 * 1024)]
        offset = end
    if offset:
        yield raw[offset:]


def _read_object(vault, path, cipher, row):
    if path.is_symlink() or not path.is_file():
        raise StorageError("Нет обычного файла объекта.")
    parts = ".parts." in path.name
    max_blocks = 3 * (row["size"] // 4096) + 1
    with cipher.open_reader(path.open("rb")) as reader:
        stream: gzip.GzipFile | zstandard.ZstdDecompressionReader
        if ".zst.enc" in path.name:
            stream = zstandard.ZstdDecompressor().stream_reader(reader)
        else:
            stream = gzip.GzipFile(fileobj=reader)
        with stream:
            raw = stream.read((128 * max_blocks if parts else row["size"]) + 1)
    if parts:
        # Плоский список. Вложенные ссылки исключены даже при ошибке носителя.
        blocks = json.loads(raw)
        if (not isinstance(blocks, list) or not blocks or len(blocks) > max_blocks
                or not all(isinstance(b, list) and len(b) == 2 and isinstance(b[0], str)
                           and type(b[1]) is int and b[1] > 0 for b in blocks)
                or sum(b[1] for b in blocks) != row["size"]):
            raise StorageError("Неверная опись блоков письма.")
        raw = b"".join(_raw(vault, cipher, {"mid": row["mid"], "sha256": sha, "size": size},
                            allow_parts=False) for sha, size in blocks)
    if len(raw) != row["size"] or hashlib.sha256(raw).hexdigest() != row["sha256"]:
        raise StorageError("Не совпадает размер или SHA-256 объекта.")
    return raw


def _candidates(vault, cipher, row, allow_parts):
    for parts in ((False, True) if allow_parts else (False,)):
        for codec in _CODECS:
            path = _object(vault, cipher, row["sha256"], compression=codec, parts=parts)
            if path.exists():
                yield path


def _raw(vault, cipher, row, *, allow_parts=True):
    for path in _candidates(vault, cipher, row, allow_parts):
        try:
            return _read_object(vault, path, cipher, row)
        except _FAILURES:
            pass
    # Дополнительные экземпляры могут сохраниться даже при утрате исходного объекта.
    folder = _object(vault, cipher, row["sha256"]).parent
    for copy in folder.glob(row["sha256"] + ".*.enc.repair-*"):
        if not allow_parts and ".parts." in copy.name:
            continue
        try:
            return _read_object(vault, copy, cipher, row)
        except _FAILURES:
            continue
    raise StorageError(f"Объект письма №{row['mid']} утрачен или повреждён.")


def _save_object(vault, cipher, row, raw, compression, stats=None, *, allow_parts=True):
    existing = any(_candidates(vault, cipher, row, allow_parts))
    if existing:
        try:
            _raw(vault, cipher, row, allow_parts=allow_parts)
            return 0
        except StorageError:
            pass
    blocks, written = [], 0
    if allow_parts:
        for block in _parts(raw):
            sha = hashlib.sha256(block).hexdigest()
            ref = {"mid": row["mid"], "sha256": sha, "size": len(block)}
            size = _save_object(vault, cipher, ref, block, compression, allow_parts=False)
            written += size
            blocks.append([sha, len(block)])
            if stats is not None:
                stats["new_blocks" if size else "reused_blocks"] += 1
    path = _object(vault, cipher, row["sha256"], create=True, compression=compression, parts=bool(blocks))
    if existing and path.exists():
        path = path.with_name(path.name + ".repair-" + uuid.uuid4().hex)
    payload = _json(blocks) if blocks else raw
    compressed = (zstandard.ZstdCompressor(level=3).compress(payload) if compression == "zstd"
                  else gzip.compress(payload, compresslevel=6, mtime=0))
    blob = cipher.encrypt(compressed, orig_size=len(raw))
    created = _publish(path, blob)
    _read_object(vault, path, cipher, row)
    return written + (len(blob) if created else 0)


def _from_peers(svc, vault, peers, row, cipher):
    for root in peers:
        try:
            other = _vault(svc, root)
            if not other.is_dir() or other.samefile(vault):
                continue
            for key in (cipher, *keychain(svc.store.cipher), StorageCipher(svc.db.secret.derive("history-v1-data"))):
                if key is not None:
                    try:
                        return _raw(other, key, row)
                    except StorageError:
                        continue
        except (OSError, MailArchiverError):
            continue
    raise StorageError(f"Нет проверенного экземпляра письма №{row['mid']} в другом хранилище.")


@_shared
def capture(svc, root, account_id, *, peers=(), cancelled=None, compression=None):
    """Снять полную версию индекса. Повторяющиеся EML хранятся один раз на ключ и хранилище."""
    aid = _check_account(account_id)
    _check_cancel(cancelled)
    if compression is None:
        compression = svc.cfg.get("history", "compression", "gzip")
    if not isinstance(compression, str) or compression not in _CODECS:
        raise ValidationError("Для сжатия выберите gzip или zstd.")
    source = _source(svc, aid)
    _stable(svc, aid)
    cipher = _cipher(svc)
    vault = _vault(svc, root, create=True)
    identity = (vault / "identity").read_bytes()
    directory = _point_dir(vault, aid, create=True)
    started = datetime.now(timezone.utc)
    high = int(svc.db.scalar("SELECT MAX(id) FROM messages WHERE account_id=?", (aid,)) or 0)
    point = started.strftime("%Y%m%dT%H%M%S%fZ-") + uuid.uuid4().hex[:16]
    info = {"version": 1, "point": point, "account_id": aid, "created_at": started.isoformat(),
            "messages": 0, "bytes": 0, "stored_bytes": 0, "new_objects": 0, "reused": 0,
            "new_blocks": 0, "reused_blocks": 0, "encrypted": True,
            "key_id": cipher.key_id_hex, "source": source, "compression": compression}
    original = hashlib.sha256()
    index = directory / (point + ".idx")
    with tempfile.TemporaryFile() as encrypted:
        with _pack_index(encrypted, cipher) as write:
            for row, rel in _live(svc, aid, high):
                _check_cancel(cancelled)
                _object(vault, cipher, row["sha256"])
                try:
                    raw = svc.store.read_verified(aid, {**row, "stored_path": rel})
                except _FAILURES:
                    if not peers:
                        raise
                    raw = _from_peers(svc, vault, peers, row, cipher)
                written = _save_object(vault, cipher, row, raw, compression, info)
                info["new_objects" if written else "reused"] += 1
                info["stored_bytes"] += written
                info["messages"] += 1
                info["bytes"] += row["size"]
                line = _json(row) + b"\n"
                original.update(line)
                write(line)
        # Поступившие позже письма относятся к следующей версии. Изменение
        # или удаление ранее учтённой строки блокирует публикацию этой версии.
        current = hashlib.sha256()
        for row, _ in _live(svc, aid, high):
            _check_cancel(cancelled)
            current.update(_json(row) + b"\n")
        _stable(svc, aid)
        if (current.digest() != original.digest() or _source(svc, aid) != source
                or _cipher(svc).key_id_hex != cipher.key_id_hex):
            raise StorageError("Ящик или ключ изменились в процессе копирования. Повторите создание версии.")
        encrypted.seek(0)
        if not _publish(index, lambda out: shutil.copyfileobj(encrypted, out)):
            raise StorageError("Идентификатор версии уже занят.")
    info["index_sha256"] = snapshots.file_sha256(str(index))
    actual = hashlib.sha256()
    for record in _index(svc, vault, info):
        _check_cancel(cancelled)
        actual.update(_json(record) + b"\n")
    if actual.digest() != original.digest():
        raise StorageError("Индекс изменился при записи.")
    receipt = _json({"info": info, "signature": _sign(svc, info)})
    _check_cancel(cancelled)
    if (vault / "identity").read_bytes() != identity:
        raise StorageError("Метка хранилища изменилась во время создания версии.")
    if not _publish(directory / (point + ".json"), receipt):
        raise StorageError("Такая версия уже существует.")
    result = _receipt(svc, vault, aid, point)
    svc.db.set_meta(_marker_key(root), identity.hex())
    return result


@_shared
def browse(svc, root, account_id, point, *, folder=None, offset=0, limit=100):
    info = _select(svc, root, account_id, point)
    items, count = [], 0
    offset, limit = max(0, int(offset)), max(1, min(500, int(limit)))
    for row in _index(svc, _vault(svc, root), info):
        if folder and row["folder"] != folder:
            continue
        if offset <= count < offset + limit:
            items.append(row)
        count += 1
    return {"point": info["point"], "total": count, "items": items}


def _key(row):
    return row["folder"], row["uidvalidity"], row["uid"]


@_shared
def compare(svc, root, account_id, point, other=None):
    """Изменения от point к other. Без other — сравнение с текущим индексом ящика."""
    vault = _vault(svc, root)
    before = _select(svc, root, account_id, point)
    after = _select(svc, root, account_id, other) if other else None
    result = {"point": before["point"], "other": after["point"] if after else None,
              "added": 0, "removed": 0, "changed": 0, "unchanged": 0, "items": [], "truncated": False}

    salt = os.urandom(32)

    def key(row):
        return hashlib.sha256(salt + _json(_key(row))).digest()

    def value(row):
        return hashlib.sha256(salt + _json([row[k] for k in _FIELDS])).digest()

    def note(change, row):
        result[change] += 1
        if change != "unchanged" and len(result["items"]) < 200:
            result["items"].append({"change": change, **row})

    # Временная БД хранит только хеши и не требует помещать весь ящик в память.
    db = sqlite3.connect("")
    try:
        db.execute("CREATE TABLE previous(k BLOB PRIMARY KEY, v BLOB) WITHOUT ROWID")
        db.executemany("INSERT INTO previous VALUES(?,?)",
                       ((key(r), value(r)) for r in _index(svc, vault, before)))
        records = _index(svc, vault, after) if after else (r for r, _ in _live(svc, account_id))
        for row in records:
            params = (key(row),)
            old = db.execute("SELECT v FROM previous WHERE k=?", params).fetchone()
            if old is None:
                note("added", row)
            else:
                db.execute("DELETE FROM previous WHERE k=?", params)
                note("changed" if old[0] != value(row) else "unchanged", row)
        result["removed"] = db.execute("SELECT COUNT(*) FROM previous").fetchone()[0]
        if result["removed"] and len(result["items"]) < 200:
            for row in _index(svc, vault, before):
                if db.execute("SELECT 1 FROM previous WHERE k=?", (key(row),)).fetchone():
                    result["items"].append({"change": "removed", **row})
                    if len(result["items"]) == 200:
                        break
        result["truncated"] = result["added"] + result["changed"] + result["removed"] > 200
    finally:
        db.close()
    return result


def _same_live(record, live, aid):
    return (live is not None and live["account_id"] == aid and live["id"] == record["mid"]
            and _key(live) == _key(record) and live["size"] == record["size"]
            and live["sha256"] == record["sha256"] and bool(live["stored_path"])
            and ("path_sha256" not in record
                 or record["path_sha256"] == hashlib.sha256(os.fsencode(live["stored_path"])).hexdigest()))


def _revision(path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _save_damaged(svc, aid, mid, path, before):
    """Не затирать последние имеющиеся байты, в том числе при нехватке места."""
    if _revision(path) != before:
        raise StorageError("Во время проверки изменился файл письма.")
    if before is None:
        return
    parent = _folder(svc.cfg.data_dir, "damaged", f"account_{aid}", create=True)
    dest = parent / f"{mid}-{uuid.uuid4().hex}.bin"
    with _staged(dest) as copy:
        with path.open("rb") as original:
            shutil.copyfileobj(original, copy, 1024 * 1024)
        copy.flush()
        os.fsync(copy.fileno())
        if copy.tell() != before[2] or _revision(path) != before:
            raise StorageError("Во время сохранения повреждённых байтов изменился файл письма.")
        os.replace(copy.name, dest)
        _sync_dir(parent)


def _heal(svc, info, row, live, raw, *, before, stored=None):
    """Заменить повреждённые байты только под прежней строкой того же источника."""
    aid = info["account_id"]
    rel = live["stored_path"]
    path = Path(svc.store.message_path(aid, rel))
    base = Path(svc.store.account_dir(aid))
    if (path.parent.name != "cur" or not path.resolve().is_relative_to(base.resolve())
            or path.is_symlink() or (path.exists() and not path.is_file())):
        raise StorageError("Автоматическое исправление по этому пути запрещено.")
    encrypted = rel.endswith(".enc")
    required = snapshots.snapshot_cipher(svc)
    if required and not encrypted:
        raise StorageError("Включено шифрование. Исправление открытым файлом запрещено.")
    suffix = (".gz" if rel.removesuffix(".enc").endswith(".gz") else "") + (".enc" if encrypted else "")
    # Отсутствие каталога может означать отключённый том, автоматически его не создаём.
    with _staged(path, suffix=suffix) as out:
        if stored is None:
            payload = gzip.compress(raw, compresslevel=6) if suffix.startswith(".gz") else raw
            if encrypted:
                if not svc.store.cipher:
                    raise StorageError("Нет ключа рабочего архива.")
                payload = svc.store.cipher.encrypt(payload, orig_size=len(raw))
            out.write(payload)
        else:
            with open(stored, "rb") as source:
                shutil.copyfileobj(source, out, 1024 * 1024)
        out.flush()
        os.fsync(out.fileno())
        # Проверяем именно временный файл, включая расшифровку и распаковку.
        svc.store.check_index(live, *svc.store._stream_digest(out.name))
        _save_damaged(svc, aid, row["mid"], path, before)
        with svc.db.transaction() as conn:
            if _source(svc, aid, conn) != info["source"]:
                raise StorageError("Источник ящика изменился.")
            _stable(svc, aid)
            current = conn.execute("SELECT * FROM messages WHERE id=?" + (" FOR UPDATE" if svc.db.is_pg else ""),
                                   (row["mid"],)).fetchone()
            if not _same_live(row, current, aid) or current["stored_path"] != rel:
                raise StorageError("Во время исправления изменилась запись письма.")
            if conn.execute("SELECT 1 FROM messages WHERE account_id=? AND stored_path=? AND id<>? LIMIT 1",
                            (aid, rel, row["mid"])).fetchone():
                raise StorageError("Файл одновременно указан для нескольких писем. Проверьте индекс.")
            if snapshots.snapshot_cipher(svc) is not required:
                raise StorageError("Во время исправления изменился режим шифрования.")
            if _revision(path) != before or not path.resolve().is_relative_to(base.resolve()):
                raise StorageError("Во время исправления изменился файл письма.")
            os.replace(out.name, path)
            _sync_dir(path.parent)
            svc.store.verify_message(aid, current)


@_shared
def verify(svc, root, account_id, point, repair=False, *, peers=(), heal_live=False, cancelled=None):
    """Проверка объектов и, по явному запросу, файлов текущего ящика."""
    _check_cancel(cancelled)
    info = _select(svc, root, account_id, point)
    vault = _vault(svc, root)
    cipher = _cipher(svc, info["key_id"])
    result = {"point": info["point"], "ok": True, "checked": 0, "bad": 0, "repaired": 0,
              "live_checked": 0, "live_bad": 0, "live_repaired": 0, "live_skipped": 0, "errors": []}

    def error(row, exc, field="bad"):
        result["ok"] = False
        result[field] += 1
        if len(result["errors"]) < 20:
            result["errors"].append(f"Письмо №{row['mid']}: {exc}")

    if heal_live and _source(svc, account_id) != info["source"]:
        raise ValidationError("Источник ящика изменился. Исправление его файлов запрещено.")
    for row in _index(svc, vault, info):
        _check_cancel(cancelled)
        result["checked"] += 1
        try:
            raw = _raw(vault, cipher, row)
        except StorageError as exc:
            if not repair:
                error(row, exc)
                continue
            try:
                raw = _from_peers(svc, vault, peers, row, cipher)
                _save_object(vault, cipher, row, raw, info.get("compression", "gzip"))
                result["repaired"] += 1
            except _FAILURES as cause:
                error(row, cause)
                continue
        if not heal_live:
            continue
        live = svc.db.get_message(row["mid"])
        if not _same_live(row, live, account_id):
            result["live_skipped"] += 1
            continue
        result["live_checked"] += 1
        try:
            before = _revision(Path(svc.store.message_path(account_id, live["stored_path"])))
        except _FAILURES as exc:
            error(row, exc, "live_bad")
            continue
        try:
            svc.store.verify_message(account_id, live)
        except _FAILURES as exc:
            if not repair:
                error(row, exc, "live_bad")
                continue
            try:
                _heal(svc, info, row, live, raw, before=before)
                result["live_repaired"] += 1
            except (MailArchiverError, OSError, EOFError, ValueError, zlib.error) as cause:
                error(row, cause, "live_bad")
    return result


def _destination(row, aid, prefix, separate):
    folder = f"{prefix}/{row['folder']}" if prefix else row["folder"]
    if not separate:
        return folder, row["uidvalidity"], row["uid"]
    # Локальный импорт не должен продвигать UID IMAP и занимать UID другого сервера.
    identity = _json([aid, *_key(row), row["sha256"]])
    uid = int.from_bytes(hashlib.sha256(identity).digest()[:7], "big") or 1
    return folder, -5, uid


@_shared
def restore(svc, root, account_id, point, *, folder=None, prefix="", dry_run=True, peers=(),
            mid=None, target_id=None, cancelled=None, expected_plan=None):
    """Добавить отсутствующие письма. Конфликты не затираются. По умолчанию только прогноз."""
    from .history_restore import staging
    _check_cancel(cancelled)
    info = _select(svc, root, account_id, point)
    vault = _vault(svc, root)
    target = _check_account(target_id if target_id is not None else account_id)
    source = _source(svc, target)
    prefix = str(prefix or "").strip().strip("/")
    if prefix and (len(prefix) > 255 or any(p in ("", ".", "..") for p in prefix.split("/"))
                   or any(ord(ch) < 32 for ch in prefix)):
        raise ValidationError("Некорректный префикс папки восстановления.")
    if mid is not None and (not isinstance(mid, int) or isinstance(mid, bool) or mid <= 0):
        raise ValidationError("Некорректный номер письма в версии.")
    if expected_plan is not None and (not isinstance(expected_plan, str) or not re.fullmatch("[a-f0-9]{64}", expected_plan)):
        raise ValidationError("Некорректный отпечаток плана восстановления.")
    separate = target != account_id or bool(prefix) or source != info["source"]
    cipher = _cipher(svc, info["key_id"])
    plan = hashlib.sha256(_json([info["point"], info["index_sha256"], target, source, prefix, folder, mid]))
    result = {"point": info["point"], "target_id": target, "matched": 0, "restored": 0, "planned": 0,
              "skipped": 0, "conflicts": 0, "dry_run": bool(dry_run)}
    _stable(svc, target)
    with (nullcontext() if dry_run else staging(svc, target, plan.hexdigest())) as staged:
        for row in _index(svc, vault, info):
            _check_cancel(cancelled)
            if (folder and row["folder"] != folder) or (mid is not None and row["mid"] != mid):
                continue
            result["matched"] += 1
            name, validity, uid = _destination(row, account_id, prefix, separate)
            saved = svc.db.query_one(
                "SELECT * FROM messages WHERE account_id=? AND folder=? AND uidvalidity=? AND uid=?",
                (target, name, validity, uid))
            if saved is not None:
                same = saved["sha256"] == row["sha256"]
                if same:
                    try:
                        svc.store.verify_message(target, saved)
                    except _FAILURES:
                        same = False
                state = "skipped" if same else "conflicts"
                plan.update(_json([row["mid"], state, saved["id"], saved["sha256"]]))
                result[state] += 1
                continue
            plan.update(_json([row["mid"], "add", name, validity, uid, row["sha256"]]))
            result["planned"] += 1
            if staged is not None and staged.resume(row):
                continue
            try:
                raw = _raw(vault, cipher, row)
            except StorageError:
                raw = _from_peers(svc, vault, peers, row, cipher)
            if staged is None:
                continue
            flags = row["flags"] or ""
            rel, digest, size = staged.write(name, uid, raw, flags.split(","))
            svc.store.check_index(row, digest, size)
            staged.add(row["mid"], (target, name, validity, uid, row["message_id"], size, row["internaldate"],
                                    flags, rel, digest, row["subject"], row["from_addr"], row["has_attach"],
                                    utcnow_iso(), 1 if separate else row["gone"]))
        result["plan_hash"] = plan.hexdigest()
        if expected_plan is not None and not hmac.compare_digest(expected_plan, result["plan_hash"]):
            raise ValidationError("Состав восстановления изменился. Повторите предварительный расчёт.")
        if staged is not None and result["planned"]:
            staged.publish(result["planned"], source, cancelled)
            result["restored"] = staged.count
            result["resumed"] = staged.reused
        return result


def add_cli(subparsers):
    command = subparsers.add_parser("history", help="Независимые версии локального архива")
    actions = command.add_subparsers(dest="action", required=True)
    for name in ("capture", "list", "browse", "compare", "restore", "verify", "prune"):
        parser = actions.add_parser(name)
        parser.add_argument("--root", required=True, help="каталог хранилища")
        parser.add_argument("--account", required=True, type=int, help="номер ящика")
        if name == "capture":
            parser.add_argument("--compression", choices=tuple(_CODECS), help="сжатие новых объектов")
        if name == "prune":
            for period, count in (("daily", 7), ("weekly", 4), ("monthly", 12), ("yearly", 3)):
                parser.add_argument("--" + period, type=int, default=count, help=f"число периодов (по умолчанию {count})")
            parser.add_argument("--expected-plan", help="поле plan_hash из предварительного расчёта")
            parser.add_argument("--apply", action="store_true", help="удалить только версии из подтверждённого плана")
        if name not in ("capture", "list", "prune"):
            parser.add_argument("--point", required=True, help="версия или дата ISO 8601")
        if name in ("capture", "restore", "verify"):
            parser.add_argument("--peer", action="append", default=[], help="другая копия (повторяемый ключ)")
        if name == "compare":
            parser.add_argument("--other", help="вторая версия, иначе текущий индекс")
        if name in ("restore", "browse"):
            parser.add_argument("--folder")
        if name == "browse":
            parser.add_argument("--offset", type=int, default=0)
            parser.add_argument("--limit", type=int, default=100)
        if name == "restore":
            parser.add_argument("--mid", type=int)
            parser.add_argument("--target-id", type=int)
            parser.add_argument("--expected-plan", help="поле plan_hash из предварительного расчёта")
            parser.add_argument("--prefix", default="")
            parser.add_argument("--apply", action="store_true", help="записать письма (без этого только прогноз)")
        if name == "verify":
            parser.add_argument("--repair", action="store_true")
            parser.add_argument("--heal-live", action="store_true", help="проверить также текущие файлы ящика")
        parser.set_defaults(func=_command)
    preview = subparsers.add_parser("replica-preview", help="Предпросмотр удалений в копии")
    preview.set_defaults(func=_command)


def _command(args):
    from ..config import load_config
    from ..service import Services
    from .runner import preview_deletions
    from .history_gfs import prune

    cfg = load_config(args.config)
    if not os.path.isfile(cfg.secret_key_path) or (not cfg.db_url and not os.path.isfile(cfg.db_path)):
        raise StorageError("Нет действующей базы или secret.key. Проверьте конфигурацию архива.")
    svc = Services(cfg)
    try:
        # Не запускать фоновые задания и восстановление очереди из команды просмотра.
        svc._apply_encryption(strict=False, allow_generate=False)
        svc.store.compress = bool(svc.rt("storage", "compress"))
        result: dict | list
        if args.command == "replica-preview":
            result = preview_deletions(svc)
        else:
            funcs: dict[str, Callable[..., dict | list]] = {
                "capture": capture, "list": list_points, "verify": verify, "prune": prune,
                "compare": compare, "restore": restore, "browse": browse,
            }
            opts = {key: value for key, value in vars(args).items()
                    if key not in ("func", "config", "command", "action", "account", "root")}
            if "apply" in opts:
                opts["dry_run"] = not opts.pop("apply")
            if "peer" in opts:
                opts["peers"] = opts.pop("peer")
            result = funcs[args.action](svc, args.root, args.account, **opts)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(isinstance(result, dict) and not result.get("ok", True))
    finally:
        svc.db.close_all()
