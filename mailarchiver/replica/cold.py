"""Неизменяемые выгрузки точек history в отдельное пространство подготовленной реплики.

Каждый объект получает ключ по SHA-256 своих байтов. Видимой копию делает только
последняя квитанция, заверенная ключом службы. По умолчанию только проверка.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import hmac
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from itertools import chain
from pathlib import Path

import zstandard

from ..errors import MailArchiverError, ReplicaError, StorageError, ValidationError
from ..native.archive import Archive, EXTENSIONS, SNAPSHOT
from . import history, runner
from .targets import DirTarget, MARKER_NAME, RsyncTarget, S3Target

PREFIX = "cold-history/v1"
_CHUNK = 8 * 1024 * 1024
_SHA = re.compile(r"[0-9a-f]{64}")
_OBJECT = re.compile(r"objects/[0-9a-f]{16}/[0-9a-f]{2}/[0-9a-f]{64}(?:\.parts)?\.(?:gz|zst)\.enc(?:\.repair-[0-9a-f]{32})?")
_POINT = re.compile(r"points/[1-9][0-9]{0,18}/" + history._ID.pattern + r"\.(idx|json)")
_NATIVE_PATH = r"[1-9][0-9]{0,18}/(?:" + "|".join(map(re.escape, EXTENSIONS)) + ")/"
_NATIVE_POINT = re.compile(_NATIVE_PATH + SNAPSHOT.pattern + r"\.snapshot")
_NATIVE_OBJECT = re.compile(_NATIVE_PATH + r"objects/([a-f0-9]{2})/\1[a-f0-9]{62}")
_NATIVE_CHECKPOINT = "history_cold_native_v1"


def native_present(svc):
    """Недоступное или повреждённое хранилище нельзя тихо принять за пустое."""
    if svc.db.get_meta(_NATIVE_CHECKPOINT):
        return True
    path = Path(svc.cfg.data_dir) / "native"
    try:
        return path.is_symlink() or next(path.iterdir(), None) is not None
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _category(path, native=False):
    """Белый список одновременно задаёт порядок передачи и допустимые пути восстановления."""
    if native:
        if _NATIVE_OBJECT.fullmatch(path):
            return "blocks"
        if _NATIVE_POINT.fullmatch(path):
            return "points"
        raise StorageError("Недопустимый путь снимка дополнительного источника.")
    if path == "identity":
        return "identity"
    if _OBJECT.fullmatch(path):
        return "parts" if ".parts." in path else "blocks"
    if _POINT.fullmatch(path):
        return "indexes" if path.endswith(".idx") else "points"
    raise StorageError("Недопустимый путь в описи холодной копии.")


def _stat(path):
    if path.is_symlink() or not path.is_file():
        raise StorageError("Вместо файла версии обнаружена ссылка или файл отсутствует.")
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _native_inventory(svc, root, cancelled=None):
    """Сверяем каждую опись и только её достижимые зашифрованные объекты."""
    if root.is_symlink() or not root.is_dir():
        raise StorageError("Нет каталога снимков дополнительных источников или обнаружена ссылка.")
    files: dict[str, tuple] = {}
    latest = {}
    total = 0

    def read(path, fetch, arg):
        rel = path.relative_to(root).as_posix()
        _category(rel, True)
        before = _stat(path)
        data = fetch(arg)
        if _stat(path) != before:
            raise StorageError("Снимок источника изменился во время проверки.")
        files[rel] = before
        return data

    for account in sorted(root.iterdir()):
        if (account.is_symlink() or not account.is_dir()
                or not re.fullmatch(r"[1-9][0-9]{0,18}", account.name)):
            raise StorageError("Неизвестный каталог ящика в снимках источников.")
        for folder in sorted(account.iterdir()):
            history._check_cancel(cancelled)
            if folder.is_symlink() or not folder.is_dir() or folder.name not in EXTENSIONS:
                raise StorageError("Неизвестный каталог дополнительного источника.")
            archive = Archive(svc, int(account.name), folder.name, cancelled=cancelled)
            archive.root = folder  # при получении проверять только временную копию
            checked: dict[str, int] = {}
            for path in sorted(folder.iterdir()):
                if path.suffix != ".snapshot":
                    continue
                history._check_cancel(cancelled)
                doc = read(path, archive.load, path.stem)
                dt = datetime.strptime(path.stem[:20], "%Y%m%d%H%M%S%f").replace(tzinfo=timezone.utc)
                for item in doc["items"].values():
                    history._check_cancel(cancelled)
                    sha = item["sha256"]
                    if sha in checked:
                        if checked[sha] != item["size"]:
                            raise StorageError("Противоречивые размеры одного объекта снимка.")
                        continue
                    obj = archive._object(sha)
                    history._folder(folder, "objects", sha[:2])
                    read(obj, archive.read, item)
                    checked[sha] = item["size"]
                total += 1
                latest[account.name + ":" + folder.name] = {
                    "point": path.stem, "created_at": dt.isoformat(), "source": doc["source"]}
    if not total:
        raise StorageError("Нет завершённых снимков дополнительных источников.")
    return root, files, total, latest


def _inventory(svc, root, cancelled=None, *, exclude=frozenset()):
    """Только достижимые объекты подписанных версий. Незавершённые захваты и мусор не копируются."""
    vault = history._vault(svc, root)
    files = {"identity": _stat(vault / "identity")}
    completed = set()
    latest = {}
    total = 0

    def include(cipher, row, allow_parts=True):
        key = cipher.key_id_hex, row["sha256"], row["size"], allow_parts
        if key in completed:
            return
        history._check_cancel(cancelled)
        # Ремонт может сохранить новый экземпляр рядом с повреждённым.
        folder = history._object(vault, cipher, row["sha256"]).parent
        # На исправном хранилище не нужно перечитывать весь каталог для каждого письма.
        candidates = chain(history._candidates(vault, cipher, row, allow_parts),
                           folder.glob(row["sha256"] + ".*.enc.repair-*"))
        for path in candidates:
            rel = path.relative_to(vault).as_posix()
            if not _OBJECT.fullmatch(rel) or (not allow_parts and ".parts." in rel):
                continue
            before = _stat(path)
            try:
                history._read_object(vault, path, cipher, row)
            except history._FAILURES:
                continue
            if ".parts." in rel:
                # _read_object уже проверил состав блоков, размеры и SHA-256 собранного письма.
                with cipher.open_reader(path.open("rb")) as reader:
                    decoder = (zstandard.ZstdDecompressor().stream_reader(reader) if ".zst." in rel
                               else gzip.GzipFile(fileobj=reader))
                    with decoder:
                        blocks = json.loads(decoder.read(128 * (3 * (row["size"] // 4096) + 1) + 1))
                for sha, size in blocks:
                    include(cipher, {"mid": row["mid"], "sha256": sha, "size": size}, False)
            if _stat(path) != before:
                raise StorageError("Объект версии изменился при проверке.")
            files[rel] = before
            completed.add(key)
            return
        raise StorageError("В хранилище версий отсутствует исправный блок письма.")

    points = history._folder(vault, "points")
    for directory in sorted(points.iterdir()):
        if directory.is_symlink() or not directory.is_dir() or not re.fullmatch(r"[1-9][0-9]{0,18}", directory.name):
            raise StorageError("Неизвестный каталог точек восстановления.")
        # glob скрывает ошибки обхода. Недоступный ящик должен оборвать публикацию,
        # иначе успешная квитанция может не содержать ни одной из его версий.
        for receipt in sorted(directory.iterdir()):
            if not receipt.name.endswith(".json") or (int(directory.name), receipt.stem) in exclude:
                continue
            history._check_cancel(cancelled)
            index = receipt.with_suffix(".idx")
            for path in (receipt, index):
                rel = path.relative_to(vault).as_posix()
                _category(rel)
                files[rel] = _stat(path)
            info = history._receipt(svc, vault, int(directory.name), receipt.stem)
            cipher = history._cipher(svc, info["key_id"])
            for row in history._index(svc, vault, info):
                include(cipher, row)
            total += 1
            # Имена квитанций отсортированы по времени создания точки. Запоминаем
            # именно проверенные точки, а не более позднее состояние местного диска.
            latest[directory.name] = {k: info[k] for k in ("point", "created_at", "source")}
    if not total:
        raise StorageError("В хранилище нет завершённых версий.")
    return vault, files, total, latest


# У штатного RsyncTarget нет get/digest и условной записи. Тот же SSH-канал,
# приватный временный файл и link(2) на приёмнике. Путь и операция передаются
# argv, по stdin идут только байты блока. Нужен python3 на стороне назначения.
_SSH_HELPER = r"""
import hashlib, os, pathlib, sys, tempfile
action, base, rel, limit = sys.argv[1:]
limit = int(limit)
root = pathlib.Path(base)
if not root.is_absolute() or not root.is_dir() or root.is_symlink():
    raise ValueError()
p = root
for piece in rel.split('/'):
    if not piece or piece in ('.','..') or p.is_symlink():
        raise ValueError()
    p = p / piece
    if p.is_symlink():
        raise ValueError()
    if action == 'create' and p != root / rel:
        p.mkdir(mode=0o700, exist_ok=True)
if action == 'list':
    if p.is_dir():
        for item in sorted(p.iterdir()):
            if item.name.startswith('.pending-'):
                continue
            if item.is_symlink() or not item.is_file():
                raise ValueError()
            print(item.name)
    elif p.exists():
        raise ValueError()
    sys.exit(0)
if action == 'create':
    body = sys.stdin.buffer.read(limit+1)
    if hashlib.sha256(body).hexdigest() != p.name:
        raise ValueError()
    with tempfile.NamedTemporaryFile(dir=p.parent, prefix='.pending-') as f:
        f.write(body)
        f.flush()
        os.fchmod(f.fileno(),0o400)
        os.fsync(f.fileno())
        try:
            os.link(f.name,p)
            fd=os.open(p.parent,os.O_RDONLY)
            os.fsync(fd)
            os.close(fd)
        except FileExistsError:
            pass
if not p.exists() and action=='digest':
    sys.exit(0)
if p.is_symlink() or not p.is_file() or p.stat().st_size>limit:
    raise ValueError()
data=p.read_bytes()
sys.stdout.buffer.write(data if action=='read' else hashlib.sha256(data).hexdigest().encode())
"""


def _remote(target, action, rel, body=b""):
    host, root = target.dest.split(":/", 1)
    # ssh принимает IPv6 без квадратных скобок. Не учитывать настройки командной оболочки клиента.
    host = host.replace("[", "").replace("]", "")
    command = shlex.join(["python3", "-I", "-B", "-c", _SSH_HELPER, action, "/" + root, rel, str(_CHUNK)])
    try:
        proc = subprocess.run([*shlex.split(target.ssh_command()), "--", host, command], input=body,
                              capture_output=True, timeout=target.timeout_s)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReplicaError("Не удалось выполнить операцию холодной копии через SSH.") from exc
    if proc.returncode:
        raise ReplicaError("Ошибка при работе с холодной копией по SSH. Проверьте Python 3 и права каталога.")
    return proc.stdout


def _local(target, rel, create=False):
    root = Path(target.root)
    if root.is_symlink() or not root.is_dir():
        raise ReplicaError("Не найден каталог реплики или обнаружена символьная ссылка.")
    *parents, name = rel.split("/")
    path = history._folder(root, *parents, create=create) / name
    if path.is_symlink():
        raise ReplicaError("Символьные ссылки в холодной копии запрещены.")
    return path


def _digest(target, rel):
    if isinstance(target, RsyncTarget):
        return _remote(target, "digest", rel).decode("ascii") or None
    if isinstance(target, DirTarget):
        path = _local(target, rel)
        if not path.exists():
            return None
        if _stat(path)[2] > _CHUNK:
            raise ReplicaError("Размер блока холодной копии превышает допустимый.")
    else:
        size = target.client.head(target._key(rel))
        if size is None:
            return None
        if size > _CHUNK:
            raise ReplicaError("Размер блока холодной копии превышает допустимый.")
    return target.digest(rel)


def _create(target, rel, data, *, lock=None):
    if isinstance(target, DirTarget):
        history._publish(_local(target, rel, create=True), data)
    elif isinstance(target, S3Target):
        from .s3 import _md5_b64
        headers = {"if-none-match": "*", "content-md5": _md5_b64(data)}
        if lock:
            mode, until = lock
            headers.update({"x-amz-object-lock-mode": mode, "x-amz-object-lock-retain-until-date": until.isoformat()})
        if target.client.cfg.storage_class:
            headers["x-amz-storage-class"] = target.client.cfg.storage_class
        # При повторе после потери ответа 412 допустим только после повторного чтения и проверки.
        target.client._call("PUT", target._key(rel), body=data, extra_signed=headers, ok=(200, 201, 204, 412))
    else:
        _remote(target, "create", rel, data)


def _read(target, rel, digest):
    if not _SHA.fullmatch(digest):
        raise StorageError("Недопустимая контрольная сумма холодной копии.")
    name = rel + "/" + digest
    if isinstance(target, RsyncTarget):
        data = _remote(target, "read", name)
    elif isinstance(target, DirTarget):
        path = _local(target, name)
        if _stat(path)[2] > _CHUNK:
            raise StorageError("Размер блока холодной копии превышает допустимый.")
        data = path.read_bytes()
    else:
        size = target.client.head(target._key(name))
        if size is None or size > _CHUNK:
            raise StorageError("Блок холодной копии недоступен.")
        data = target.client.get_bytes(target._key(name))
    if not data or len(data) > _CHUNK or _sha(data) != digest:
        raise StorageError("Контрольная сумма холодной копии не совпала.")
    return data


def _guard(svc, target, marker, fp):
    if isinstance(target, DirTarget):
        path = _local(target, MARKER_NAME)
        if not path.is_file():
            raise ReplicaError("Не подтверждена метка внешней реплики. Проверьте место назначения.")
    if runner.fingerprint(runner.settings(svc)) != fp or svc.db.get_meta(runner._META_CONFIRMED) != fp:
        raise ReplicaError("Не подтверждена метка внешней реплики. Проверьте место назначения.")
    actual = target.read_marker()
    if not marker or not actual or actual.get("id") != marker or svc.db.get_meta(runner._META_MARKER) != marker:
        raise ReplicaError("Не подтверждена метка внешней реплики. Проверьте место назначения.")


@contextmanager
def _destination(svc, store):
    from ..recovery import roots
    choices = roots(svc)
    if not store and len(choices) == 1:
        store = next(iter(choices))
    if store == "native":
        key, root = "native", Path(svc.cfg.data_dir) / "native"
    else:
        for key, root in choices.items():
            if str(store) in (key, str(root)):
                break
        else:
            raise ValidationError("Выберите одно из хранилищ history.roots или native.")
    cfg = runner.settings(svc)
    if svc.db.get_meta(runner._META_CONFIRMED) != runner.fingerprint(cfg):
        raise ReplicaError("Это место реплики ещё не подтверждено.")
    target = runner.build_target(svc, cfg)
    if isinstance(target, RsyncTarget) and not target.remote:
        target = DirTarget(target.dest)
    try:
        fp = runner.fingerprint(cfg)
        if isinstance(target, DirTarget):
            base = Path(target.root).resolve()
            active = [Path(svc.cfg.data_dir).resolve(), Path(svc.cfg.mail_root).resolve()]
            if any(p.is_relative_to(base) or base.is_relative_to(p) for p in [*choices.values(), *active]):
                raise ReplicaError("Каталоги архива, истории и внешней реплики должны быть раздельными.")
        marker = svc.db.get_meta(runner._META_MARKER)
        _guard(svc, target, marker, fp)
        yield target, root, f"{PREFIX}/{key}", marker, fp
    finally:
        target.close()


def _catalog_cipher(svc):
    # SIV защищает также пути объектов (в них есть SHA исходного письма).
    # Одинаковая опись того же места даёт тот же адрес при повторе операции.
    from cryptography.hazmat.primitives.ciphers.aead import AESSIV
    return AESSIV(svc.db.secret.derive("history-cold-catalog-v1"))


def _sign(svc, info):
    return hmac.digest(svc.db.secret.derive("history-cold-receipt-v1"), history._json(info), "sha256").hex()


def _receipt(svc, target, prefix, marker, snapshot):
    if not _SHA.fullmatch(snapshot or ""):
        raise ValidationError("Укажите идентификатор холодной копии.")
    data = _read(target, prefix + "/receipts", snapshot)
    try:
        doc = json.loads(data)
        info = doc["info"]
        if (not hmac.compare_digest(_sign(svc, info), doc["signature"]) or info["prefix"] != prefix
                or info["marker"] != marker or info["version"] != 1 or not info["pages"]):
            raise ValueError
        return info
    except (TypeError, KeyError, ValueError) as exc:
        raise StorageError("Не подтверждена квитанция холодной копии.") from exc


def _path(vault, name, native=False):
    _category(name, native)
    *dirs, file = name.split("/")
    return history._folder(vault, *dirs) / file


def _chunks(path, token):
    if _stat(path) != token:
        raise StorageError("Файл версии изменился после проверки.")
    with path.open("rb") as stream:
        if not os.path.samestat(os.fstat(stream.fileno()), path.stat()):
            raise StorageError("Файл версии изменился после проверки.")
        while data := stream.read(_CHUNK):
            yield data
    if _stat(path) != token:
        raise StorageError("Файл версии изменился после проверки.")


def _native_previous(svc, target, prefix, marker, fp, vault, files, cancelled):
    """До первой записи проверить прежние описи, включая удалённые вместе со всем каталогом."""
    saved = svc.db.get_meta(_NATIVE_CHECKPOINT)
    scheduled = svc.db.get_meta("history_cold_native")
    if not saved and not scheduled:
        return
    try:
        if saved:
            doc = json.loads(saved)
            prior = doc["checkpoint"]
            if not hmac.compare_digest(_sign(svc, prior), doc["signature"]):
                raise ValueError
        else:
            # Для прежних версий приложения есть только отметка планировщика.
            prior = json.loads(scheduled)
        if prior["marker"] != marker or prior["target"] != _sha(fp.encode()):
            return
        snapshot = prior["snapshot"]
    except (KeyError, TypeError, ValueError) as exc:
        raise StorageError("Повреждена отметка предыдущей внешней копии источников.") from exc
    info = _receipt(svc, target, prefix, marker, snapshot)
    count = 0
    for name, kind, size, hashes in _entries(svc, target, info):
        history._check_cancel(cancelled)
        if kind != "points":
            continue
        count += 1
        if name not in files or files[name][2] != size:
            raise StorageError("Пропал или изменился ранее сохранённый снимок источника. Проверьте диск.")
        chunks = _chunks(_path(vault, name, True), files[name])
        if [_sha(data) for data in chunks] != hashes:
            raise StorageError("Изменилась опись ранее сохранённого снимка источника.")
    if count != info["points"]:
        raise StorageError("Не подтверждён состав предыдущей копии источников.")


def push(svc, store=None, *, apply=False, cancelled=None, expected_target=None):
    """Проверить и при явном apply дописать недостающее. Никаких изменений состояния обычной реплики."""
    native = store == "native"
    with (_destination(svc, store) as (target, root, prefix, marker, fp),
          history.store_lock(root, exclusive=native and apply)):
        if expected_target is not None and _sha(fp.encode()) != expected_target:
            raise ValidationError("Изменилось назначение внешней копии.")
        history._check_cancel(cancelled)
        inventory = _native_inventory if native else _inventory
        vault, files, points, latest = inventory(svc, root, cancelled)
        if native:
            _native_previous(svc, target, prefix, marker, fp, vault, files, cancelled)
        cipher = _catalog_cipher(svc)
        stats = {"apply": apply, "files": len(files), "points": points, "new": 0, "new_bytes": 0, "existing": 0}
        seen = set()
        days = int(svc.cfg.get("history", "s3_lock_days", 0))
        lock = None
        if days:
            if not isinstance(target, S3Target):
                raise ValidationError("Для history.s3_lock_days нужно хранилище S3 с Object Lock.")
            until = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=days)
            lock = (svc.cfg.get("history", "s3_lock_mode", "GOVERNANCE"), until)
            # Без версии самой метки невозможно подтвердить назначение даже
            # при наличии всех зашифрованных блоков и квитанций.
            _guard(svc, target, marker, fp)
            protected = target.client.protect_version(target._key(MARKER_NAME), *lock, apply=apply)
            if apply and not protected:
                raise ReplicaError("S3 не подтвердил защиту метки внешней реплики.")
            stats.update(retain_until=until.isoformat(), marker_protected=protected,
                         protected=int(protected), require_lock=int(not protected))

        def guard_publication():
            _guard(svc, target, marker, fp)
            if apply and lock and isinstance(target, S3Target):
                if not target.client.protect_version(target._key(MARKER_NAME), *lock, apply=False):
                    raise ReplicaError("Защита метки реплики изменилась во время передачи в S3.")

        def put(kind, data):
            history._check_cancel(cancelled)
            if not data or len(data) > _CHUNK:
                raise StorageError("Недопустимый размер объекта холодной копии.")
            digest = _sha(data)
            name = f"{prefix}/{kind}/{digest}"
            if name in seen:
                return digest
            found = _digest(target, name)
            if found is None:
                stats["new"] += 1
                stats["new_bytes"] += len(data)
                if apply:
                    if isinstance(target, DirTarget):
                        current = target.read_marker()
                        if not current or current.get("id") != marker:
                            raise ReplicaError("Не подтверждена метка внешней реплики. Проверьте место назначения.")
                    if lock:
                        _create(target, name, data, lock=lock)
                    else:
                        _create(target, name, data)
                    if _digest(target, name) != digest:
                        raise ReplicaError("Не прошла проверка чтением после записи в холодную копию.")
            elif found != digest:
                raise ReplicaError("В холодной копии обнаружен повреждённый блок. Перезапись запрещена.")
            else:
                stats["existing"] += 1
            if lock and isinstance(target, S3Target):
                if (found is not None or apply) and target.client.protect_version(
                        target._key(name), *lock, apply=apply):
                    stats["protected"] += 1
                elif apply:
                    raise ReplicaError("S3 не подтвердил защиту объекта внешней копии.")
                else:
                    stats["require_lock"] += 1
            seen.add(name)
            return digest

        # Ведомость может не поместиться в память. Страницы шифруем до записи
        # во временный файл и отправляем после блоков, но до квитанций.
        with tempfile.TemporaryFile() as catalog:
            page = bytearray()

            def flush():
                if page:
                    encrypted = cipher.encrypt(bytes(page), [prefix.encode(), marker.encode()])
                    catalog.write(len(encrypted).to_bytes(4, "big") + encrypted)
                    page.clear()

            def entry(name, hashes):
                line = history._json([name, files[name][2], hashes]) + b"\n"
                if len(line) + 16 > _CHUNK:
                    raise StorageError("Слишком длинная запись описи холодной копии.")
                if len(page) + len(line) + 16 > _CHUNK:
                    flush()
                page.extend(line)

            receipts = {}
            for kind in ("blocks", "identity", "parts", "indexes", "points"):
                _guard(svc, target, marker, fp)
                for name in sorted(n for n in files if _category(n, native) == kind):
                    history._check_cancel(cancelled)
                    chunks = _chunks(_path(vault, name, native), files[name])
                    if kind == "points":
                        hashes = [_sha(data) for data in chunks]
                        receipts[name] = hashes
                    else:
                        hashes = [put(kind, data) for data in chunks]
                    entry(name, hashes)
            flush()
            catalog.seek(0)
            pages = []
            while header := catalog.read(4):
                pages.append(put("catalog", catalog.read(int.from_bytes(header, "big"))))
        _guard(svc, target, marker, fp)
        for name, hashes in receipts.items():
            if [put("points", data) for data in _chunks(_path(vault, name, native), files[name])] != hashes:
                raise StorageError("Квитанция изменена во время передачи.")
        guard_publication()
        newest = max(Path(name).stem for name in receipts)
        info = {"version": 1, "marker": marker, "prefix": prefix, "pages": pages, "newest": newest,
                "files": len(files), "points": points, "bytes": sum(token[2] for token in files.values())}
        doc = history._json({"info": info, "signature": _sign(svc, info)})
        snapshot = put("receipts", doc)
        guard_publication()
        if native and apply:
            checkpoint = {"snapshot": snapshot, "marker": marker, "target": _sha(fp.encode())}
            svc.db.set_meta(_NATIVE_CHECKPOINT, json.dumps({
                "checkpoint": checkpoint, "signature": _sign(svc, checkpoint)}))
        result = {**stats, "ok": True, "snapshot": snapshot, "store": prefix.rsplit("/", 1)[-1],
                  "published": apply, "newest": newest}
        # Подробная привязка к ящикам остаётся в БД службы, не попадает в открытый
        # заголовок квитанции, вывод CLI или журнал планировщика.
        if expected_target is not None and apply:
            result["coverage"] = {"accounts": latest, "snapshot": snapshot, "marker": marker,
                                  "target": expected_target}
        return result


def snapshots(svc, store=None):
    """Вывести только подписанные завершённые выгрузки. Содержимое сверяется при pull."""
    with _destination(svc, store) as (target, _, prefix, marker, fp):
        path = prefix + "/receipts"
        if isinstance(target, RsyncTarget):
            names = _remote(target, "list", path).decode("ascii").splitlines()
        elif isinstance(target, DirTarget):
            folder = _local(target, path)
            names = [f.name for f in folder.iterdir() if not f.name.startswith(".pending-")] if folder.exists() else []
        else:
            names = [rel.removeprefix(path + "/") for rel, _ in target.list(path + "/")]
        results = []
        for name in names:
            doc = _receipt(svc, target, prefix, marker, name)
            results.append({"snapshot": name, **{k: doc[k] for k in ("newest", "files", "points", "bytes")}})
        _guard(svc, target, marker, fp)
        return sorted(results, key=lambda x: x["newest"], reverse=True)


def _entries(svc, target, info):
    from cryptography.exceptions import InvalidTag
    cipher = _catalog_cipher(svc)
    prefix = info["prefix"]
    seen = set()
    try:
        for page_hash in info["pages"]:
            raw = _read(target, prefix + "/catalog", page_hash)
            page = cipher.decrypt(raw, [prefix.encode(), info["marker"].encode()])
            for line in page.splitlines():
                name, size, hashes = json.loads(line)
                kind = _category(name, prefix == PREFIX + "/native")
                if (name in seen or not isinstance(size, int) or size <= 0 or not isinstance(hashes, list)
                        or not hashes or any(not _SHA.fullmatch(v) for v in hashes)):
                    raise ValueError
                seen.add(name)
                yield name, kind, size, hashes
    except (InvalidTag, TypeError, ValueError) as exc:
        raise StorageError("Повреждена опись холодной копии.") from exc


def _new_location(svc, target, destination):
    from ..recovery import roots
    dest = Path(destination)
    if not dest.is_absolute() or dest.exists() or dest.is_symlink() or not dest.parent.is_dir():
        raise ValidationError("Укажите новый каталог с существующим родительским каталогом.")
    dest = dest.resolve()
    protected = [Path(svc.cfg.data_dir).resolve(), Path(svc.cfg.mail_root).resolve(), *roots(svc).values()]
    if isinstance(target, DirTarget):
        protected.append(Path(target.root).resolve())
    if any(dest.is_relative_to(p) or p.is_relative_to(dest) for p in protected):
        raise ValidationError("Каталог получения должен находиться вне архива, версий и реплики.")
    return dest


def pull(svc, store, snapshot, destination, *, apply=False, cancelled=None):
    """Без apply проверяем удалённые данные, с apply дополнительно воссоздаём и проверяем все EML."""
    with _destination(svc, store) as (target, _, prefix, marker, fp):
        dest = _new_location(svc, target, destination)
        info = _receipt(svc, target, prefix, marker, snapshot)
        files = total = points = 0
        area = tempfile.TemporaryDirectory(prefix=".cold-", dir=dest.parent) if apply else nullcontext(None)
        with area as work:
            native = store == "native"
            vault = (Path(work) if work else dest) / ("native" if native else history._VAULT)
            if apply:
                vault.mkdir(mode=0o700)
            for rel, kind, size, hashes in _entries(svc, target, info):
                history._check_cancel(cancelled)

                def receive(out, hashes=hashes, kind=kind, size=size):
                    written = 0
                    for digest in hashes:
                        history._check_cancel(cancelled)
                        data = _read(target, f"{prefix}/{kind}", digest)
                        written += len(data)
                        if out is not None:
                            out.write(data)
                    if written != size:
                        raise StorageError("Неверный размер полученного файла холодной копии.")

                if apply:
                    *parents, leaf = rel.split("/")
                    path = history._folder(vault, *parents, create=True) / leaf
                    if not history._publish(path, receive):
                        raise StorageError("Путь получения уже занят.")
                else:
                    receive(None)
                files += 1
                points += int(kind == "points")
                total += size
            if (files, points, total) != (info["files"], info["points"], info["bytes"]):
                raise StorageError("В холодной копии отсутствуют файлы.")
            if apply:
                if native:
                    _, restored, verified, _ = _native_inventory(svc, vault, cancelled)
                else:
                    _, restored, verified, _ = _inventory(svc, vault.parent, cancelled)
                if verified != points or len(restored) != files:
                    raise StorageError("Полученная копия не прошла проверку состава.")
            history._check_cancel(cancelled)
            _guard(svc, target, marker, fp)
            if apply:
                dest.mkdir(mode=0o700)
                # Сам каталог никогда не переименовывается поверх чужого пути.
                # mkdir без exist_ok резервирует его только для текущей операции.
                os.rename(vault, dest / vault.name)
                history._sync_dir(dest)
                history._sync_dir(dest.parent)
        verified_key = "verified_native" if native else "verified_history"
        return {"ok": True, "snapshot": snapshot, "files": files, "points": points, "bytes": total,
                "applied": apply, verified_key: apply}


def main(argv=None):
    from ..config import load_config
    from ..service import Services
    cli = argparse.ArgumentParser(description="Копии зашифрованных версий в выделенном префиксе внешней реплики")
    cli.add_argument("action", choices=["push", "list", "pull"])
    cli.add_argument("--config")
    cli.add_argument("--store", "--root", help="Путь из history.roots, его идентификатор или native")
    cli.add_argument("--snapshot", help="Идентификатор из list")
    cli.add_argument("--dest", help="Абсолютный путь к новому каталогу получения")
    cli.add_argument("--apply", action="store_true", help="Выполнить запись после проверки")
    args = cli.parse_args(argv)
    if args.action == "pull" and not (args.snapshot and args.dest):
        cli.error("Для pull нужны --snapshot и --dest.")
    if args.action != "pull" and (args.snapshot or args.dest):
        cli.error("--snapshot и --dest применимы только к pull.")
    try:
        cfg = load_config(args.config, create_dirs=False)
        if not os.path.isfile(cfg.secret_key_path) or (not cfg.db_url and not os.path.isfile(cfg.db_path)):
            raise StorageError("Нет действующей базы или secret.key. Проверьте конфигурацию архива.")
        svc = Services(cfg)
        try:
            svc._apply_encryption(strict=False, allow_generate=False)
            if args.action == "push":
                result = push(svc, args.store, apply=args.apply)
            elif args.action == "pull":
                result = pull(svc, args.store, args.snapshot, args.dest, apply=args.apply)
            else:
                result = snapshots(svc, args.store)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        finally:
            svc.db.close_all()
        return 0
    except (MailArchiverError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
