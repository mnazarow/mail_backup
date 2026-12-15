"""Снимок ACL по RFC 4314. Ни одной команды записи или открытия папки."""
from __future__ import annotations

import re

from imapclient import imap_utf7
from imapclient.exceptions import IMAPClientError
from imapclient.response_lexer import TokenSource

from ..imap.client import ImapConnection
from ..models import Security, imap_login_possible
from .archive import encode
from .transport import require


def connection(svc, account):
    require(account.host and imap_login_possible(account), "Для копирования прав нужен доступ к ящику по IMAP.")
    require(account.security in (Security.SSL, Security.STARTTLS), "Для чтения ACL требуется TLS.")
    conn = ImapConnection(account, svc.connect_options())
    tls = conn._tls()
    verified = conn.opt.verify_ssl if tls is None else (tls.get("verify", True) or tls.get("pin"))
    require(verified, "Для чтения ACL нужна проверка сертификата IMAP.")
    return conn, [account.host, account.port, account.username, account.server_id, account.security]


def _inventory(conn):
    folders: dict[str, str] = {}
    for folder in conn.list_folders():
        if not folder.selectable:
            continue
        name = folder.name
        require(name and not any(ord(c) < 32 for c in name) and "\ufffd" not in name,
                "Нечитаемое имя папки IMAP.")
        if name.upper() == "INBOX":
            name = "INBOX"
        require(name not in folders or folders[name] == folder.delimiter)
        folders[name] = folder.delimiter
    require(folders and not conn.bad_folder_names, "Не удалось прочитать полный список папок IMAP.")
    return folders


def _tokens(data):
    # IMAPClient.getacl отбрасывает имя папки и теряет содержимое литералов.
    # В отличие от общего parse_response, сохраняем 001 и NIL как идентификаторы.
    require(data and isinstance(data[-1], bytes) and all(isinstance(x, tuple) for x in data[:-1]))
    source = TokenSource(data)
    for token in source:
        if token.startswith(b'"'):
            require(token.endswith(b'"') and len(token) >= 2)
            yield token[1:-1]
        elif token.startswith(b"{"):
            literal = source.current_literal
            require(literal is not None and token == b"{%d}" % len(literal))
            yield literal
        else:
            yield token


def _entries(client, name):
    try:
        data = client._command_and_check("getacl", client._normalise_folder(name))
        fields = list(_tokens(data))
        require(len(fields) % 2 == 1)
        returned = imap_utf7.decode(fields[0])
        require(returned == name or (name == "INBOX" and returned.upper() == "INBOX"),
                "Ответ ACL относится к другой папке.")
        entries = []
        for i in range(1, len(fields), 2):
            identifier, rights = fields[i].decode("utf-8"), fields[i + 1].decode("ascii")
            require(identifier and not any(ord(c) < 32 for c in identifier) and re.fullmatch("[a-z0-9]*", rights),
                    "Некорректная запись ACL.")
            entries.append({"identifier": identifier, "rights": rights})
        return entries
    except (IMAPClientError, UnicodeError, ValueError, IndexError, TypeError):
        # В ответе сервера могут быть сведения о пользователях. В журнал их не выводим.
        require(False, "Не удалось получить ACL папки IMAP. Проверьте доступ к GETACL.")


def backup(archive, connection):
    items = {}
    with connection as conn:
        caps = conn.capabilities()
        require("ACL" in {name.upper() for name in caps}, "Сервер IMAP не поддерживает ACL.")
        extensions = [value for value in caps if value.upper().startswith("RIGHTS=")]
        folders = _inventory(conn)
        for name, delimiter in folders.items():
            archive.check_cancel()
            entries = _entries(conn.client, name)
            payload = {"folder": name, "delimiter": delimiter, "entries": entries, "capabilities": extensions}
            items[name] = archive.put(encode(payload), entries=len(entries))
        require(_inventory(conn) == folders, "Список папок IMAP изменился при чтении ACL.")
    return items, {}
