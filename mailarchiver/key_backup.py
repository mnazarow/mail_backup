"""Отдельная парольная копия ключей архива. Не запускается службой и не меняет действующие ключи.

Формат v1 фиксирует алгоритмы и стоимость KDF. Заголовок (версия, соль и nonce)
аутентифицирован вместе с содержимым. Копия не содержит адресов, настроек или паролей ящиков.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hmac
import json
import os
import sqlite3
import stat
import sys
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .config import load_config
from .errors import MailArchiverError, StorageError, ValidationError
from .replica import snapshots
from .security import SecretBox
from .storage.crypto import key_id_of, decode_keys, next_generation, MAX_KEY_FILE

_MAGIC = b"MailArchiver-keys\x01"
_MAX = 64 * 1024
_SECRET, _STORAGE = "secret.key", "storage.key"


def _read(path, limit=_MAX, *, private=False):
    path = Path(path)
    attrs = path.lstat()
    if not stat.S_ISREG(attrs.st_mode):
        raise StorageError(f"Ожидается обычный файл без символической ссылки: {path}")
    if private and os.name == "posix" and attrs.st_mode & 0o077:
        raise StorageError(f"Закройте доступ других пользователей к файлу пароля: chmod 600 {path}")
    with path.open("rb") as fh:
        data = fh.read(limit + 1)
    if not data or len(data) > limit:
        raise StorageError(f"Пустой или слишком большой файл: {path}")
    return data


def _info(keys):
    if set(keys) not in ({_SECRET}, {_SECRET, _STORAGE}) or len(keys[_SECRET].strip()) < 32:
        raise StorageError("Не хватает данных secret.key или неизвестный состав копии.")
    box = SecretBox(keys[_SECRET].strip())
    result = {"ok": True, "secret_id": snapshots._sig_kid(snapshots._sig_key(box)), "storage_id": None}
    if _STORAGE in keys:
        try:
            raw = decode_keys(keys[_STORAGE])[0]
        except ValueError as exc:
            raise StorageError("Ключ шифрования писем не читается.") from exc
        if len(raw) != 32:
            raise StorageError("Ключ шифрования писем имеет неверную длину.")
        result["storage_id"] = key_id_of(raw).hex()
    return result


def _active(cfg):
    """Только чтение. Не создавать secret.key, storage.key или пустую БД при их потере."""
    keys = {_SECRET: _read(cfg.secret_key_path, 4096)}
    _info(keys)
    box = SecretBox(keys[_SECRET].strip())
    db = None
    if cfg.db_url:
        from .database import Database
        db = Database(cfg.db_target, box)
        conn = db.connect()
    else:
        conn = snapshots._read_sqlite(cfg.db_path)
    try:
        def setting(section, name):
            row = conn.execute("SELECT value FROM settings WHERE key=?", (section + "." + name,)).fetchone()
            return json.loads(row[0]) if row is not None else cfg.get(section, name)

        # Независимое подтверждение ключа, когда в базе уже есть секрет ящика.
        token = conn.execute("SELECT password_enc FROM accounts WHERE password_enc<>'' LIMIT 1").fetchone()
        if token:
            box.decrypt(token[0])
        recorded = conn.execute("SELECT value FROM meta WHERE key='storage_key_id'").fetchone()
        name = str(setting("storage", "encryption_key_file") or "").strip()
        storage = Path(name).absolute() if name else Path(cfg.data_dir) / _STORAGE
        if ((recorded and recorded[0]) or setting("storage", "encrypt") or os.path.lexists(storage)
                or conn.execute("SELECT 1 FROM messages WHERE stored_path LIKE '%.enc' LIMIT 1").fetchone()):
            keys[_STORAGE] = _read(storage, MAX_KEY_FILE)
        info = _info(keys)
        if recorded and recorded[0] and info["storage_id"] != recorded[0]:
            raise StorageError("Отпечаток storage.key отличается от сохранённого в базе.")
        if not token:
            snap = next((s for s in snapshots.list_snapshots(cfg) if s["signed"]), None)
            if snap and snapshots.verify_signature(box, snap["path"])["status"] != "ok":
                raise StorageError("Не удалось подтвердить secret.key по последнему подписанному снимку.")
        blocked = [cfg.data_dir, *(cfg.get("history", "roots") or [])]
        directory = setting("replica", "dir_path")
        if directory:
            blocked.append(directory)
        return keys, blocked
    finally:
        if db:
            db.close_all()
        else:
            conn.close()


def _aes(password, salt):
    if not isinstance(password, str) or len(password.strip()) < 12:
        raise ValidationError("Укажите пароль не короче 12 символов.")
    key = Scrypt(salt=salt, length=32, n=2**16, r=8, p=1).derive(password.encode("utf-8"))
    return AESGCM(key)


def _seal(keys, password):
    salt, nonce = os.urandom(16), os.urandom(12)
    header = _MAGIC + salt + nonce
    data = json.dumps({name: base64.b64encode(key).decode("ascii") for name, key in keys.items()}).encode()
    return header + _aes(password, salt).encrypt(nonce, data, header)


def _open(path, password):
    data = _read(path)
    start = len(_MAGIC)
    if not data.startswith(_MAGIC) or len(data) < start + 28 + 16:
        raise StorageError("Неизвестная или неполная копия ключей.")
    header = data[:start + 28]
    aes = _aes(password, header[start:start + 16])
    try:
        body = aes.decrypt(header[-12:], data[len(header):], header)
        keys = {k: base64.b64decode(v, validate=True) for k, v in json.loads(body).items()}
    except (InvalidTag, ValueError, AttributeError, TypeError) as exc:
        raise StorageError("Неверный пароль или повреждена копия ключей.") from exc
    _info(keys)
    return keys


def _match(actual, expected):
    if set(actual) != set(expected) or not all(hmac.compare_digest(actual[k], expected[k]) for k in expected):
        raise StorageError("Ключи не совпадают с проверяемым комплектом.")


def _sync(directory):
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write(keys, output, password):
    output = Path(output)
    if os.path.lexists(output):
        raise StorageError("Файл назначения уже существует. Выберите новое имя.")
    sealed = _seal(keys, password)
    with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".keys-", delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(sealed)
            tmp.flush()
            os.fsync(tmp.fileno())
            _match(_open(name, password), keys)
            os.link(name, output)  # никогда не затирает предшествующую копию
            _sync(output.parent)
        finally:
            name.unlink(missing_ok=True)
    return _info(keys)


def export(cfg, output, password):
    keys, blocked = _active(cfg)
    if any(Path(output).resolve().is_relative_to(Path(p).resolve()) for p in blocked):
        raise ValidationError("Храните копию ключей вне каталога данных и каталогов копий почты.")
    return _write(keys, output, password)


def verify(path, password, *, cfg=None):
    keys = _open(path, password)
    if cfg is not None:
        _match(keys, _active(cfg)[0])
    return {**_info(keys), "matched_active": cfg is not None}


def rotate(path, output, password, new_password):
    if password == new_password:
        raise ValidationError("Новый пароль должен отличаться от прежнего.")
    return _write(_open(path, password), output, new_password)


def restore(path, destination, password):
    """Восстановление только в новый закрытый каталог. Имена файлов определены программой."""
    keys = _open(path, password)
    destination = Path(destination)
    try:
        destination.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise StorageError("Каталог уже существует. Укажите новый каталог для восстановления ключей.") from exc
    created = []
    try:
        for name in (_SECRET, _STORAGE):
            if name not in keys:
                continue
            file = destination / name
            with os.fdopen(os.open(file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as fh:
                created.append(file)
                fh.write(keys[name])
                fh.flush()
                os.fsync(fh.fileno())
        _match({f.name: _read(f) for f in created}, keys)
        _sync(destination)
        _sync(destination.parent)
    except BaseException:
        for file in created:
            file.unlink(missing_ok=True)
        destination.rmdir()
        raise
    return _info(keys)


def _password(path, *, confirm=False):
    if path:
        value = _read(path, 4096, private=True).decode("utf-8").rstrip("\r\n")
        if "\n" in value or "\r" in value:
            raise ValidationError("В файле пароля должна быть одна строка.")
        return value
    if not sys.stdin.isatty():
        raise ValidationError("Нет интерактивного терминала. Укажите защищённый файл пароля.")
    password = getpass.getpass("Новый пароль копии: " if confirm else "Пароль копии: ")
    if confirm and password != getpass.getpass("Повторите пароль: "):
        raise ValidationError("Введённые пароли отличаются.")
    return password


def rekey(cfg, destination, output, password=None, expected=None):
    """Меняет указатель в базе после проверки новой копии. Прежний файл остаётся нетронутым."""
    from .database import Database
    keys, blocked = _active(cfg)
    current = _info(keys)["storage_id"]
    if not current:
        raise StorageError("Нет действующего ключа шифрования архива.")
    destination, output = Path(destination).absolute(), Path(output).absolute()
    if (destination.resolve() == output.resolve() or os.path.lexists(destination) or os.path.lexists(output)
            or any(p.resolve().is_relative_to(Path(b).resolve()) for b in blocked for p in (destination, output))):
        raise ValidationError("Укажите два новых файла вне каталога данных и его реплик.")
    if expected is None:
        return {"current": current, "apply": False, "previous": len(decode_keys(keys[_STORAGE])) - 1}
    if expected != current or not password:
        raise ValidationError("Проверьте отпечаток рабочего ключа и пароль копии.")
    original = keys[_STORAGE]
    keys[_STORAGE] = next_generation(original)
    db = Database(cfg.db_target, SecretBox(keys[_SECRET].strip()))
    try:
        if db.active_jobs():
            raise StorageError("Перед сменой ключа дождитесь завершения заданий и остановите службу.")
        info = _write(keys, output, password)
        with os.fdopen(os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
            fh.write(keys[_STORAGE])
            fh.flush()
            os.fsync(fh.fileno())
        _sync(destination.parent)
        _match(_open(output, password), {_SECRET: keys[_SECRET], _STORAGE: _read(destination)})
        with db.transaction() as conn:
            if db.active_jobs() or not conn.execute(
                    "UPDATE meta SET value=? WHERE key='storage_key_id' AND value=?",
                    (info["storage_id"], current)).rowcount:
                raise StorageError("Состояние архива изменилось. Переключение ключа отменено.")
            conn.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         ("storage.encryption_key_file", json.dumps(str(destination))))
        db.add_audit("cli", "storage_rekey", f"{current} -> {info['storage_id']}")
        return dict(info, apply=True, previous=len(decode_keys(original)))
    finally:
        db.close_all()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m mailarchiver.key_backup",
                                     description="Отдельная зашифрованная копия ключей MailArchiver")
    parser.add_argument("-c", "--config", help="путь к config.yaml")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("export", "verify", "rotate", "restore"):
        command = sub.add_parser(name)
        command.add_argument("--password-file", help="путь к файлу пароля (права 0600)")
        if name != "export":
            command.add_argument("file", help="зашифрованная копия ключей")
        if name in ("export", "rotate"):
            command.add_argument("-o", "--output", required=True, help="новый файл для копии")
        if name == "verify":
            command.add_argument("--offline", action="store_true", help="без сравнения с рабочими ключами")
        if name == "rotate":
            command.add_argument("--new-password-file", help="файл нового пароля (права 0600)")
        if name == "restore":
            command.add_argument("--to", required=True, help="новый каталог для ключей")
    change = sub.add_parser("rekey", help="план смены рабочего ключа при остановленной службе")
    change.add_argument("--password-file")
    change.add_argument("--to", required=True, help="новый путь рабочего ключа")
    change.add_argument("-o", "--output", required=True, help="отдельный файл новой зашифрованной копии")
    change.add_argument("--apply", metavar="CURRENT_ID", help="отпечаток из плана")
    args = parser.parse_args(argv)
    try:
        if args.action == "rekey":
            password = _password(args.password_file, confirm=True) if args.apply else None
            print(json.dumps(rekey(load_config(args.config), args.to, args.output, password, args.apply)))
            return 0
        password = _password(args.password_file, confirm=args.action == "export")
        if args.action == "export":
            result = export(load_config(args.config), args.output, password)
        elif args.action == "verify":
            result = verify(args.file, password, cfg=None if args.offline else load_config(args.config))
        elif args.action == "rotate":
            result = rotate(args.file, args.output, password, _password(args.new_password_file, confirm=True))
        else:
            result = restore(args.file, args.to, password)
    except (MailArchiverError, OSError, ValueError, sqlite3.Error) as exc:
        message = exc.message if isinstance(exc, MailArchiverError) else "Проверьте файлы, права и доступность базы."
        print(f"Ошибка: {message}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
