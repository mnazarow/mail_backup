"""ManageSieve RFC 5804, включая литералы с произвольными кавычками и переводами строк."""
from __future__ import annotations

import re
import secrets
from contextlib import closing, contextmanager
from socket import socket

from ..models import AuthType
from ..webmail_more import ManageSieve, _q, sieve_settings
from .transport import require, required

_QUOTED = rb'"((?:[^"\\]|\\["\\])*)"'
MAX_SCRIPT = 16 * 1024 * 1024


def _unquote(value):
    return re.sub(rb'\\(["\\])', rb'\1', value)


def _name(name):
    require(name and not any(ord(c) < 32 or ord(c) == 127 for c in name),
            "Некорректное имя сценария Sieve.")
    return name


class Client(ManageSieve):
    sock: socket

    def _more(self):
        chunk = self.sock.recv(65536)
        require(chunk, "ManageSieve прервал передачу данных.")
        self.buf += chunk

    def _line(self):
        # Клиент интерфейса показывает литералы как текст. Здесь байты
        # сценария обязаны пережить даже кавычки, слеши и встроенные CRLF.
        while b"\r\n" not in self.buf:
            require(len(self.buf) < MAX_SCRIPT)
            self._more()
        line, self.buf = self.buf.split(b"\r\n", 1)
        match = re.fullmatch(rb'\{([0-9]+)\+?\}', line)
        if not match:
            return line
        size = int(match[1])
        require(size <= MAX_SCRIPT, "Сценарий Sieve превышает 16 МиБ.")
        while len(self.buf) < size or b"\r\n" not in self.buf[size:]:
            require(len(self.buf) < MAX_SCRIPT + 65536)
            self._more()
        raw = self.buf[:size]
        suffix, self.buf = self.buf[size:].split(b"\r\n", 1)
        return b'"' + raw.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"' + suffix

    def inventory(self):
        scripts = {}
        for line in self._cmd("LISTSCRIPTS")[0]:
            parsed = required(re.fullmatch(_QUOTED + rb"(?: +([Aa][Cc][Tt][Ii][Vv][Ee]))?", line))
            name = _name(_unquote(parsed[1]).decode("utf-8"))
            require(name not in scripts)
            scripts[name] = bool(parsed[2])
        require(sum(scripts.values()) <= 1)
        return scripts

    def get(self, name):
        lines, _ = self._cmd("GETSCRIPT " + _q(_name(name)))
        require(len(lines) == 1)
        match = required(re.fullmatch(_QUOTED, lines[0]))
        return _unquote(match[1])

    def create(self, name, raw):
        require(self.caps.get("VERSION") == "1.0", "Нужна поддержка RENAMESCRIPT (ManageSieve 1.0).")
        tmp = "ma-" + secrets.token_hex(16)
        self._cmd("PUTSCRIPT " + _q(tmp), raw)
        try:
            require(self.get(tmp) == raw, "Сервер изменил сценарий при записи.")
            self._cmd(f"RENAMESCRIPT {_q(tmp)} {_q(_name(name))}")
        except Exception:
            # При потере связи временный сценарий останется неактивным.
            if tmp in self.inventory():
                self.delete(tmp)
            raise


def connection(svc, acc):
    st = sieve_settings(svc, acc)
    require(acc.auth_type == AuthType.PASSWORD and acc.password and st["security"] in ("ssl", "starttls"),
            "Для ManageSieve требуется ящик с паролем и TLS.")
    return st, [st["host"], st["port"], acc.username]


@contextmanager
def session(acc, settings):
    with closing(Client(settings["host"], settings["port"], settings["security"])) as client:
        client.login(acc.username, acc.password)
        yield client


def backup(archive, client):
    names = client.inventory()
    items = {name: archive.put(client.get(name), active=active) for name, active in names.items()}
    require(names == client.inventory()
            and all(client.get(name) == archive.read(item) for name, item in items.items()),
            "Список или содержимое сценариев изменились во время копирования.")
    return items, {}


def restore(archive, client, items, apply, activate):
    existing = client.inventory()
    missing = []
    conflicts = 0
    active = None
    for name, item in items.items():
        _name(name)
        if name not in existing:
            missing.append(name)
        elif client.get(name) != archive.read(item):
            conflicts += 1
        if item["active"]:
            active = name
    written, activated = 0, False
    if apply:
        for name in missing:
            raw = archive.read(items[name])
            client.create(name, raw)
            require(client.get(name) == raw, "Не удалось подтвердить созданный сценарий.")
            written += 1
        if activate and active and not conflicts and not existing.get(active):
            require(client.inventory() == {**existing, **dict.fromkeys(missing, False)}
                    and all(client.get(name) == archive.read(item) for name, item in items.items()),
                    "Сценарии изменились перед активацией. Проверьте правила на сервере.")
            client.activate(active)
            require(client.inventory().get(active), "Не удалось подтвердить активацию сценария.")
            activated = True
    return {"missing": len(missing), "written": written, "conflicts": conflicts,
            "active_in_snapshot": active, "activated": activated}
