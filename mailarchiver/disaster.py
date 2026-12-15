"""Перенос остановленной службы. Комплект ключей всегда хранится отдельно."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import stat
import sys
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path

import yaml

from . import disaster_native, key_backup
from .config import Config, load_config
from .database import Database
from .errors import MailArchiverError, StorageError, ValidationError
from .replica import snapshots
from .security import SecretBox
from .service import Services
from .storage import MaildirStore, crypto
from .util import utcnow_iso

_MAGIC = b"MA-RECOVERY-1\0"
_CHUNK = 4 * 1024 * 1024
_TREES = ("mailboxes", "native", "settings-backups")
_DRAFT_FILE = re.compile(r"webmail/drafts/[1-9][0-9]*/[1-9][0-9]*\.bin")
_OFF = ("scheduler", "notifications", "replica", "journal", "webmail", "axigen", "ldap", "oidc", "saml",
        "mailadmin", "drill", "retention")


class _Frames:
    """Каждая запись привязана ключом к своему комплекту и порядковому номеру."""
    def __init__(self, fh, box, writing):
        self.fh, self.box, self.index = fh, box, 0
        if writing:
            fh.write(_MAGIC + os.urandom(16))
            fh.seek(len(_MAGIC))
        elif fh.read(len(_MAGIC)) != _MAGIC:
            raise StorageError("Неизвестный формат аварийной копии.")
        self.tag = fh.read(16).hex()

    def _cipher(self):
        self.index += 1
        return crypto.StorageCipher(self.box.derive(f"dr1:{self.tag}:{self.index}"))

    def write(self, raw):
        if len(raw) > _CHUNK:
            raise StorageError("Превышен размер блока.")
        block = self._cipher().encrypt(raw)
        self.fh.write(len(block).to_bytes(4, "big"))
        self.fh.write(block)

    def read(self):
        size = int.from_bytes(self.fh.read(4), "big")
        if not 0 < size <= _CHUNK + 4096:
            raise StorageError("Аварийная копия повреждена или не завершена.")
        data = self.fh.read(size)
        if len(data) != size:
            raise StorageError("Неполный блок аварийной копии.")
        return self._cipher().decrypt(data)

    def file(self, name, fh, size):
        self.write(json.dumps([name, size]).encode())
        digest = hashlib.sha256() if name.startswith("native/") and name.endswith(".snapshot") else None
        while size:
            raw = fh.read(min(size, _CHUNK))
            if not raw:
                raise StorageError("Размер файла изменился при копировании.")
            self.write(raw)
            if digest:
                digest.update(raw)
            size -= len(raw)
        if fh.read(1):
            raise StorageError("Файл вырос при копировании.")
        return digest.hexdigest() if digest else None


def _walk(path):
    if path.is_symlink() or not path.is_dir():
        raise StorageError("Дерево данных содержит ссылку или недоступный каталог.")
    with os.scandir(path) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                yield from _walk(Path(entry.path))
            elif entry.is_file(follow_symlinks=False):
                yield Path(entry.path)
            else:
                raise StorageError("В каталоге почты обнаружена ссылка или специальный файл.")


def _draft_files(db, base, *, linked=None):
    """Включаем только загруженные файлы черновиков, без временных файлов клиента."""
    last = 0
    while True:
        rows = db.query("SELECT id,account_id,attachments FROM webmail_drafts WHERE id>? ORDER BY id LIMIT 200", (last,))
        if not rows:
            return
        for row in rows:
            last = int(row["id"])
            try:
                items = json.loads(row["attachments"] or "[]")
                if not isinstance(items, list):
                    raise ValueError
                seen = set()
                for item in items:
                    if not isinstance(item, dict):
                        raise ValueError
                    if len({"file", "eml", "from"}.intersection(item)) != 1:
                        raise ValueError
                    if "file" not in item:
                        if linked is not None:
                            linked(last, row["account_id"], item)
                        continue
                    name = f"webmail/drafts/{last}/{item['file']}"
                    if (not _DRAFT_FILE.fullmatch(name) or name in seen or type(item["size"]) is not int
                            or item["size"] < 0 or type(item.get("enc", False)) is not bool):
                        raise ValueError
                    seen.add(name)
                    path = base / name
                    if (not path.is_file() or path.is_symlink() or path.resolve() != base.resolve() / name):
                        raise StorageError(f"Вложение черновика №{last} отсутствует или является ссылкой.")
                    yield path, item
            except (TypeError, ValueError, KeyError) as exc:
                raise StorageError(f"Некорректное описание вложений черновика №{last}.") from exc


def _reference(db, store, draft, account, item):
    """Разрешить ссылку тем же способом, что и при отправке, без сборки письма в памяти."""
    from .mailview import attachment_from_source
    kind = "eml" if "eml" in item else "from"
    ref = item[kind]
    if not isinstance(ref, dict) or type(ref.get("id")) is not int or not 0 < ref["id"] < 2**63:
        raise ValueError
    row = db.get_message(ref["id"])
    if not row or row["account_id"] != account or not row["stored_path"]:
        raise StorageError(f"Исходное письмо вложения черновика №{draft} отсутствует в этом ящике.")
    path = row["stored_path"]
    sha = row["sha256"]
    if kind == "from":
        if type(ref.get("index")) is not int or ref["index"] < 0:
            raise ValueError
        att = attachment_from_source(lambda: store.open_message(account, path), store.message_size(account, path),
                                     ref["index"])
        if att is None:
            raise StorageError(f"Вложение черновика №{draft} отсутствует в исходном письме.")
        digest = hashlib.sha256()
        for chunk in att[2]:
            digest.update(chunk)
        sha = digest.hexdigest()
    return json.dumps([draft, account, kind, ref, sha], sort_keys=True).encode()


def _verify(db, store, base, *, remember=False, required=()):
    count = last = 0
    while True:
        rows = db.query("SELECT id,account_id,sha256,size,stored_path FROM messages "
                        "WHERE id>? ORDER BY id LIMIT 500", (last,))
        if not rows:
            break
        for row in rows:
            if not row["stored_path"]:
                raise StorageError("Письмо в индексе не имеет локальной копии.")
            store.verify_message(row["account_id"], row)
            last = row["id"]
            count += 1
    native = disaster_native.verify(db, base, _walk, remember=remember, required=required)
    drafts = references = 0
    links = hashlib.sha256()

    def linked(draft, account, item):
        nonlocal references
        links.update(_reference(db, store, draft, account, item))
        references += 1

    manifest = hashlib.sha256()
    for attachment, item in _draft_files(db, base, linked=linked):
        digest = hashlib.sha256()
        size = 0
        with attachment.open("rb") as raw:
            with (store._need_cipher().open_reader(raw) if item.get("enc") else raw) as stream:
                for block in iter(lambda: stream.read(_CHUNK), b""):
                    digest.update(block)
                    size += len(block)
        if item["size"] != size:
            raise StorageError("Размер вложения черновика отличается от указанного в базе.")
        manifest.update(attachment.relative_to(base).as_posix().encode() + b"\0" + digest.digest())
        drafts += 1
    return {"messages": count, **native, "draft_attachments": drafts,
            "draft_sha256": manifest.hexdigest(), "draft_references": references,
            "draft_reference_sha256": links.hexdigest()}


def create(svc, output):
    """Проверить данные и опубликовать полный зашифрованный комплект без ключей."""
    base, output = Path(svc.cfg.data_dir), Path(output).absolute()
    _, blocked = key_backup._active(svc.cfg)
    if os.path.lexists(output) or any(output.resolve().is_relative_to(Path(p).resolve()) for p in blocked):
        raise ValidationError("Нужен новый файл вне каталога рабочих данных и реплик.")
    if svc.db.active_jobs() or svc.db.scalar("SELECT COUNT(*) FROM retention_batches"):
        raise StorageError("Дождитесь окончания заданий и очистки, затем остановите службу.")
    stats = _verify(svc.db, svc.store, base, remember=True, required=svc.cfg.get("history", "native", []))
    snap = snapshots.make_snapshot(svc, keep=2**31-1)
    config = yaml.safe_dump(svc.cfg.data, allow_unicode=True).encode()
    with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".recovery-") as tmp:
        pack = _Frames(tmp, svc.db.secret, True)
        pack.write(json.dumps({"version": 2, "pg": svc.db.is_pg, "snapshot": snap["name"],
                               "storage_key_id": svc.db.get_meta("storage_key_id"), **stats}).encode())
        pack.file("source.yaml", io.BytesIO(config), len(config))
        files = 0
        packed_native = {}
        paths: Iterable[Path]
        for section in (*_TREES, "drafts", "snapshots"):
            folder = base / section
            if section == "snapshots":
                paths = (Path(snap["path"]), Path(snap["path"] + snapshots.SIG_SUFFIX))
            elif section == "drafts":
                paths = (p for p, _ in _draft_files(svc.db, base))
            elif os.path.lexists(folder):
                paths = _walk(folder)
            else:
                continue
            for path in paths:
                before = path.lstat()
                if not stat.S_ISREG(before.st_mode):
                    raise StorageError("Файл сменился во время копирования.")
                with path.open("rb") as fh:
                    if not os.path.samestat(before, os.fstat(fh.fileno())):
                        raise StorageError("Исходный файл изменился.")
                    digest = pack.file(path.relative_to(base).as_posix(), fh, before.st_size)
                    if section == "native" and path.suffix == ".snapshot":
                        packed_native[":".join(path.relative_to(folder).with_suffix("").parts)] = digest
                if path.lstat().st_mtime_ns != before.st_mtime_ns:
                    raise StorageError("Файл изменился. Повторите копирование при остановленной службе.")
                files += 1
        if disaster_native.fingerprint(packed_native) != stats["native_sha256"]:
            raise StorageError("Состав снимков дополнительных источников изменился при упаковке.")
        pack.write(b"")
        tmp.flush()
        os.fsync(tmp.fileno())
        os.link(tmp.name, output)
        key_backup._sync(output.parent)
        return dict(stats, files=files, package=pack.tag, bytes=tmp.tell())


def _unpack(src, root, box):
    with Path(src).open("rb") as fh:
        pack = _Frames(fh, box, False)
        header = json.loads(pack.read())
        while doc := pack.read():
            name, size = json.loads(doc)
            parts = name.split("/")
            if (not isinstance(size, int) or size < 0 or any(p in {"", ".", ".."} for p in parts)
                    or "\\" in name or (name != "source.yaml" and parts[0] not in (*_TREES, "snapshots")
                                        and not _DRAFT_FILE.fullmatch(name))):
                raise StorageError("Некорректная запись аварийной копии.")
            target = root.joinpath(*parts)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with target.open("xb") as dst:
                os.chmod(target, 0o600)
                while size:
                    raw = pack.read()
                    if not raw or len(raw) > size:
                        raise StorageError("Размер блока не соответствует описи.")
                    dst.write(raw)
                    size -= len(raw)
                dst.flush()
                os.fsync(dst.fileno())
        if fh.read(1) or not snapshots._NAME_RE.fullmatch(header["snapshot"]):
            raise StorageError("Лишние данные или неверное имя снимка.")
        return dict(header, package=pack.tag)


def _require_generation(recorded, cipher):
    if recorded and recorded not in {k.key_id_hex for k in crypto.keychain(cipher)}:
        raise StorageError("В комплекте нет нужного поколения ключа шифрования архива.")


def _safe_settings(config, destination):
    settings: dict[str, object] = {f"{key}.enabled": False for key in _OFF if key in config and "enabled" in config[key]}
    settings.update({"security.auth_enabled": True, "security.mailbox_login": False,
                     "security.allow_password_login": True, "audit.syslog_host": "", "storage.encryption_key_file": "",
                     "axigen.sync_enabled": False, "axigen.monitor_enabled": False, "employees.sync_enabled": False,
                     "monitoring.metrics_enabled": False, "server.behind_proxy": False, "server.worker_process": False,
                     "paths.data_dir": str(destination), "server.host": "127.0.0.1", "server.public_url": "",
                     "history.roots": [], "history.cron": "", "history.cold_cron": "", "history.native": [],
                     "export.tmp_dir": "", "database.url": ""})
    return settings


def _isolate(db, config, destination, cipher):
    settings = _safe_settings(config, destination)
    with db.transaction() as conn:
        conn.execute("DELETE FROM sessions")
        conn.execute("DELETE FROM api_tokens")
        conn.execute("DELETE FROM access_grants")
        conn.execute("DELETE FROM action_requests")
        conn.execute("UPDATE webmail_drafts SET status='draft',send_at=NULL,updated_at=?,error=? "
                     "WHERE status IN ('scheduled','sending')",
                     (utcnow_iso(), "Расписание сброшено при восстановлении. Проверьте отправку вручную."))
        if db.active_jobs() or db.scalar("SELECT COUNT(*) FROM retention_batches"):
            raise StorageError("Снимок содержит незавершённые задания.")
        for key, value in settings.items():
            section, name = key.split(".")
            config.setdefault(section, {})[name] = value
            conn.execute("DELETE FROM settings WHERE key=?", (key,))
        recorded = db.get_meta("storage_key_id")
        _require_generation(recorded, cipher)
        if recorded:
            conn.execute("UPDATE meta SET value=? WHERE key='storage_key_id'", (cipher.key_id_hex,))


def recover(package, bundle, password, destination, *, apply=False, postgres=""):
    """Без apply — испытание SQLite. PostgreSQL принимает только новую отдельную схему."""
    start = time.monotonic()
    dest = Path(destination).absolute()
    if os.path.lexists(dest):
        raise ValidationError("Назначение должно быть новым каталогом.")
    if postgres and not apply:
        raise ValidationError("Для восстановления PostgreSQL в новую схему подтвердите --apply.")
    keys = key_backup._open(bundle, password)
    box = SecretBox(keys["secret.key"].strip())
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".dr-") as area:
        root = Path(area) / "archive"
        key_backup.restore(bundle, root, password)
        key_backup._match({k: (root / k).read_bytes() for k in keys}, keys)
        cipher = crypto.load_cipher(str(root / "storage.key")) if "storage.key" in keys else None
        spec = _unpack(package, root, box)
        _require_generation(spec.get("storage_key_id"), cipher)
        snap = root / "snapshots" / spec["snapshot"]
        if snapshots.verify_signature(box, str(snap))["status"] != "ok":
            raise StorageError("Подпись снимка базы не подтверждена.")
        if spec["pg"] != bool(postgres):
            raise ValidationError("Движок назначения должен совпадать со снимком.")
        cfg = yaml.safe_load((root / "source.yaml").read_bytes())
        target = postgres or str(root / "mailarchiver.db")
        if postgres:
            import psycopg
            from .pgcompat import split_url
            url, schema = split_url(postgres)
            with psycopg.connect(url) as conn:
                if conn.execute("SELECT 1 FROM pg_namespace WHERE nspname=%s", (schema,)).fetchone():
                    raise ValidationError("Для восстановления нужна новая схема PostgreSQL.")
            snapshots.restore_pg_snapshot(str(snap), postgres, cipher)
        else:
            snapshots.restore_snapshot(str(snap), target, cipher)
        db = Database(target, box)
        try:
            store = MaildirStore(str(root / "mailboxes"), cipher=cipher)
            result = _verify(db, store, root, remember=True, required=cfg["history"].get("native", []))
            if "version" not in spec:
                for key in ("native_sha256", "draft_references", "draft_reference_sha256"):
                    spec.setdefault(key, result[key])
            elif spec["version"] != 2:
                raise StorageError("Неизвестная версия аварийной копии.")
            # Совместимость с первыми комплектами без файлов черновиков.
            if "draft_attachments" not in spec and not result["draft_attachments"]:
                spec.update(draft_attachments=0, draft_sha256=hashlib.sha256().hexdigest())
            if any(result[k] != spec.get(k) for k in result):
                raise StorageError("Число объектов отличается от аварийной описи.")
            _isolate(db, cfg, dest, cipher)
            cfg["database"]["url"] = postgres
            check = Config(cfg)
            check.validate()
            with (root / "config.yaml").open("x", encoding="utf-8") as stream:
                os.chmod(stream.name, 0o600)
                yaml.safe_dump(cfg, stream, allow_unicode=True)
                stream.flush()
                os.fsync(stream.fileno())
        except Exception as exc:
            if postgres:
                raise StorageError(f"Схема PostgreSQL «{schema}» импортирована, проверка не завершена. "
                                   "Не подключайте к ней службу. Для повтора укажите новую схему.") from exc
            raise
        finally:
            db.close_all()
        if apply:
            dest.mkdir(mode=0o700)
            try:
                os.replace(root, dest)
            except BaseException:
                dest.rmdir()
                raise
            key_backup._sync(dest.parent)
        return dict(result, package=spec["package"], snapshot=spec["snapshot"], restored=apply, seconds=round(time.monotonic()-start, 3))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="op", required=True)
    save = sub.add_parser("create")
    save.add_argument("--config", required=True)
    save.add_argument("--out", required=True)
    load = sub.add_parser("restore")
    load.add_argument("package")
    load.add_argument("--keys", required=True)
    load.add_argument("--to", required=True)
    load.add_argument("--password-file")
    load.add_argument("--apply", action="store_true")
    load.add_argument("--postgres", action="store_true", help="новая схема из MAILARCHIVER_RECOVERY_URL")
    drill = sub.add_parser("drill", help="учение на отдельной установке SQLite или PostgreSQL")
    drill.add_argument("--postgres", action="store_true",
                       help="создать временную БД на стенде из MAILARCHIVER_DRILL_URL")
    drill.add_argument("package")
    drill.add_argument("--keys", required=True)
    drill.add_argument("--password-file", required=True)
    drill.add_argument("--scratch", required=True, help="пустой закрытый каталог для временной копии")
    drill.add_argument("--max-age-hours", type=int)
    drill.add_argument("--max-seconds", type=int)
    drill.add_argument("--expect-package")
    try:
        args = p.parse_args(argv)
        if args.op == "drill":
            from .disaster_drill import run
            return run(args)
        if args.op == "create":
            cfg = load_config(args.config, create_dirs=False)
            key_backup._active(cfg)
            svc = Services(cfg)
            try:
                svc._apply_encryption(strict=True)
                result = create(svc, args.out)
            finally:
                svc.db.close_all()
        else:
            url = os.environ.get("MAILARCHIVER_RECOVERY_URL", "") if args.postgres else ""
            if args.postgres and not url:
                raise ValidationError("Задайте MAILARCHIVER_RECOVERY_URL.")
            result = recover(args.package, args.keys, key_backup._password(args.password_file), args.to,
                             apply=args.apply, postgres=url)
        print(json.dumps(result))
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        print(exc.message if isinstance(exc, MailArchiverError) else
              f"Не удалось завершить операцию ({type(exc).__name__}).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
