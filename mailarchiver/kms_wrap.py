"""Резервный комплект ключей MailArchiver под управлением Vault Transit."""
from __future__ import annotations

import argparse
import base64
import hmac
import http.client
import json
import os
import re
import ssl
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from . import key_backup
from .config import load_config
from .errors import ValidationError
from .native.archive import encode
from .native.transport import require, required

_FORMAT = "MailArchiver-Vault-1"
_LIMIT = 128 * 1024


class Transit:
    def __init__(self, name):
        url = urlsplit(os.environ.get("VAULT_ADDR", ""))
        self.token = os.environ.get("VAULT_TOKEN", "").strip()
        require(url.scheme == "https" and url.hostname and not url.username and not url.password
                and url.path in ("", "/") and not url.query and not url.fragment and self.token,
                "Укажите VAULT_ADDR с HTTPS и VAULT_TOKEN.")
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", name), "Недопустимое имя ключа Vault.")
        self.host, self.port, self.name = required(url.hostname), url.port or 443, name

    def post(self, operation, payload):
        context = ssl.create_default_context(cafile=os.environ.get("VAULT_CACERT") or None)
        client = http.client.HTTPSConnection(self.host, self.port, context=context, timeout=30)
        try:
            client.request("POST", f"/v1/transit/{operation}/{self.name}", body=encode(payload),
                           headers={"X-Vault-Token": self.token, "Content-Type": "application/json"})
            with client.getresponse() as response:
                require(response.status == 200, "Vault не подтвердил операцию с ключом.")
                data = response.read(_LIMIT + 1)
                require(0 < len(data) <= _LIMIT, "Некорректный размер ответа Vault.")
                return json.loads(data)["data"]
        finally:
            client.close()


def _password(key, data):
    raw = base64.b64decode(data["plaintext"], validate=True)
    require(len(raw) == 32, "Vault не вернул 256-битный ключ данных.")
    return hmac.digest(raw, encode([_FORMAT, key]), "sha256").hex()


def _envelope(path, vault):
    bundle = json.loads(key_backup._read(path, _LIMIT))
    require(set(bundle) == {"format", "key", "wrapped", "payload"}
            and bundle["format"] == _FORMAT and bundle["key"] == vault.name
            and re.fullmatch(r"vault:v[0-9]+:[a-zA-Z0-9+/=]+", bundle["wrapped"]),
            "Неверный формат комплекта или имя ключа Vault.")
    return bundle


@contextmanager
def _opened(bundle, vault):
    # Во временном файле находятся только уже зашифрованные ключи MailArchiver.
    data = vault.post("decrypt", {"ciphertext": bundle["wrapped"]})
    password = _password(vault.name, data)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "keys.enc"
        path.write_bytes(base64.b64decode(bundle["payload"], validate=True))
        yield path, password


def _save(vault, bundle, output, keys):
    output = Path(output)
    with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".vault-", delete=False) as fh:
        temp = Path(fh.name)
        try:
            fh.write(encode(bundle))
            fh.flush()
            os.fsync(fh.fileno())
            with _opened(_envelope(temp, vault), vault) as (path, password):
                key_backup._match(key_backup._open(path, password), keys)
            os.link(temp, output)
            key_backup._sync(output.parent)
        finally:
            temp.unlink(missing_ok=True)
    return key_backup._info(keys)


def export(cfg, vault, output):
    keys, blocked = key_backup._active(cfg)
    require(not os.path.lexists(output), "Укажите новое имя файла.")
    require(not any(Path(output).resolve().is_relative_to(Path(p).resolve()) for p in blocked),
            "Выберите путь вне каталогов данных и резервных копий почты.")
    data = vault.post("datakey/plaintext", {"bits": 256})
    sealed = key_backup._seal(keys, _password(vault.name, data))
    return _save(vault, {"format": _FORMAT, "key": vault.name, "wrapped": data["ciphertext"],
                         "payload": base64.b64encode(sealed).decode("ascii")}, output, keys)


def verify(path, vault, cfg=None):
    with _opened(_envelope(path, vault), vault) as (sealed, password):
        return key_backup.verify(sealed, password, cfg=cfg)


def restore(path, vault, destination):
    with _opened(_envelope(path, vault), vault) as (sealed, password):
        return key_backup.restore(sealed, destination, password)


def rewrap(path, vault, output):
    require(not os.path.lexists(output), "Укажите новое имя файла.")
    bundle = _envelope(path, vault)
    with _opened(bundle, vault) as (sealed, password):
        keys = key_backup._open(sealed, password)
    wrapped = vault.post("rewrap", {"ciphertext": bundle["wrapped"]})["ciphertext"]
    return _save(vault, {**bundle, "wrapped": wrapped}, output, keys)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Резервный комплект ключей через Vault Transit.")
    parser.add_argument("--key", required=True, help="Имя симметричного ключа Vault Transit")
    parser.add_argument("--config")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("export", "verify", "restore", "rewrap"):
        command = commands.add_parser(action)
        if action != "export":
            command.add_argument("file")
        if action != "verify":
            command.add_argument("--to", required=True)
        else:
            command.add_argument("--match-active", action="store_true")
    args = parser.parse_args(argv)
    try:
        vault = Transit(args.key)
        if args.action == "export":
            result = export(load_config(args.config, create_dirs=False), vault, args.to)
        elif args.action == "verify":
            cfg = load_config(args.config, create_dirs=False) if args.match_active else None
            result = verify(args.file, vault, cfg)
        elif args.action == "restore":
            result = restore(args.file, vault, args.to)
        else:
            result = rewrap(args.file, vault, args.to)
        print(json.dumps(result))
        return 0
    except Exception as exc:  # noqa: BLE001 — не выводим ответ Vault и содержимое комплекта.
        print(json.dumps({"error": exc.message if isinstance(exc, ValidationError) else type(exc).__name__},
                         ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
