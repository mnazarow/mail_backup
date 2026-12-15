"""Возврат MIME в изолированную папку снимка. Нет отправки, замены писем или очистки."""
from __future__ import annotations

import base64
import hmac
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from urllib.parse import quote

from ..models import AuthType
from ..replica.history import store_lock
from . import acl, cloud
from .archive import Archive, digest, encode
from .mail_copies import Copies, fingerprint, receipt
from .mail_tree import GMAIL_FLAGS, Tree
from .transport import decode64, require

LABELS = "https://www.googleapis.com/auth/gmail.labels"
INSERT = "https://www.googleapis.com/auth/gmail.insert"
IMAP_FLAGS = (r"\Seen", r"\Flagged", r"\Draft")


def _hash(raw):
    # При передаче через IMAP окончания строк могут быть приведены к CRLF.
    return digest(raw.replace(b"\r\n", b"\n"))


class Gmail:
    def __init__(self, svc, account, api, tree):
        self.svc = svc
        self.account = account
        self.tree = tree
        self.api = api
        profile = api.document("/users/me/profile")
        require(profile["emailAddress"].casefold() == account.username.casefold(),
                "Основной адрес владельца ящика Gmail не совпадает.")

    @staticmethod
    def flags(metadata):
        return [system for system in GMAIL_FLAGS if system in metadata.get("labelIds", [])]

    def inventory(self):
        labels = self.api.document("/users/me/labels")["labels"]
        wanted = {name.casefold() for name in self.tree.all}
        folders = {}
        names = {}
        for label in labels:
            name = label["name"]
            if name.casefold() not in wanted:
                continue
            lid = cloud._id(label)
            require(name in self.tree.all and label["type"] == "user"
                    and name not in folders and lid not in names, "Конфликт имени метки восстановления.")
            folders[name] = lid
            names[lid] = name
        current = folders.get(self.tree.root)
        if not current:
            require(not folders, "В Gmail остались дочерние метки без корневой метки восстановления.")
            return {}, {}
        seen: set[str | None] = set()
        copies: dict[str, str] = {}
        token = None
        while True:
            cloud._page(seen, token)
            page = self.api.document("/users/me/messages", params={
                "labelIds": current, "maxResults": 500, "includeSpamTrash": "true", "pageToken": token})
            for entry in page.get("messages", []):
                mid = cloud._id(entry)
                rid = receipt(self.tree.root, current, mid)
                require(rid not in copies, "Содержимое метки изменилось во время чтения.")
                message = self.api.document("/users/me/messages/" + quote(mid, safe=""), params={"format": "raw"})
                require(cloud._id(message) == mid and current in message["labelIds"])
                paths = [names[lid] for lid in message["labelIds"] if lid in names]
                sha = _hash(decode64(message["raw"], url=True))
                copies[rid] = fingerprint(sha, paths, self.flags(message))
            token = page.get("nextPageToken")
            if not token:
                break
        status = self.api.document("/users/me/labels/" + quote(current, safe=""))
        require(status["name"] == self.tree.root and int(status["messagesTotal"]) == len(copies),
                "Не удалось подтвердить число писем под меткой Gmail.")
        return folders, copies

    def prepare(self, missing, writing):
        if missing:
            api, _ = cloud.connection(self.svc, self.account, "gmail", gmail_scope=LABELS)
            for name in missing:
                data = api.document("/users/me/labels", method="POST", expect=(200, 201), idempotent=False,
                                    json_body={"name": name, "labelListVisibility": "labelShow"})
                require(data["name"] == name and cloud._id(data))
        if writing:
            self.writer, _ = cloud.connection(self.svc, self.account, "gmail", gmail_scope=INSERT)

    def write(self, raw, metadata, paths, folders, track):
        # users.messages.insert сохраняет письмо только в ящике владельца.
        labels = [folders[name] for name in paths] + self.flags(metadata)
        result = self.writer.document("/users/me/messages", method="POST", expect=(200, 201),
                                      params={"internalDateSource": "dateHeader"}, idempotent=False,
                                      json_body={"labelIds": labels, "raw": base64.urlsafe_b64encode(raw).decode()})
        return receipt(self.tree.root, folders[self.tree.root], cloud._id(result))


class Outlook:
    def __init__(self, conn, tree):
        self.conn, self.tree = conn, tree

    @staticmethod
    def flags(metadata):
        flags = [r"\Seen"] if metadata.get("isRead") else []
        if (metadata.get("flag") or {}).get("flagStatus") == "flagged":
            flags.append(r"\Flagged")
        if metadata.get("isDraft"):
            flags.append(r"\Draft")
        return flags

    def inventory(self):
        folders = {}
        copies = {}
        for name in sorted(self.tree.all):
            if not self.conn.folder_exists(name):
                continue
            info = self.conn.select(name, readonly=True)
            uids = self.conn.search_uids(info)
            remaining = set(uids)
            require(info["uidvalidity"] > 0 and len(remaining) == info["exists"] == len(uids))
            folders[name] = info["uidvalidity"]
            for item in self.conn.fetch_messages(uids):
                flags = {flag.casefold() for flag in item["flags"]}
                require(item["uid"] in remaining and item["raw"] and r"\deleted" not in flags,
                        "Изменилась папка восстановления или в ней есть удалённые письма.")
                remaining.remove(item["uid"])
                rid = receipt(name, info["uidvalidity"], item["uid"])
                known = [flag for flag in IMAP_FLAGS if flag.casefold() in flags]
                copies[rid] = fingerprint(_hash(item["raw"]), [name], known)
            after = self.conn.select(name, readonly=True)
            require(not remaining and all(after[k] == info[k] for k in ("uidvalidity", "uidnext", "exists")),
                    "Папка восстановления изменилась во время чтения.")
        return folders, copies

    def prepare(self, missing, writing):
        for name in missing:
            self.conn.ensure_folder(name)

    def write(self, raw, metadata, paths, folders, track):
        name = paths[0]
        stamp = metadata.get("receivedDateTime")
        date = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else None
        if track:
            before = self.conn.select(name, readonly=True)
            require(before["uidvalidity"] == folders[name] and before["uidnext"] > 0)
        self.conn.append(name, raw, flags=self.flags(metadata), msg_time=date)
        if not track:
            return None
        after = self.conn.select(name, readonly=True)
        require(after["uidvalidity"] == folders[name] and after["exists"] == before["exists"] + 1,
                "Папка изменилась во время APPEND.")
        uid = before["uidnext"]
        if after["uidnext"] != uid + 1:
            # Сервер вправе пропускать UID. Не считаем UIDNEXT номером нового письма.
            added = [num for num in self.conn.search_uids(after) if uid <= num < after["uidnext"]]
            require(len(added) == 1, "Не удалось определить UID копии после APPEND.")
            uid = added[0]
        return receipt(name, folders[name], uid)


@contextmanager
def _target(svc, account, doc, name, structure, item_id):
    api, identity = cloud.connection(svc, account, doc["provider"])
    require(account.enabled and doc["source"] == digest(encode(identity)),
            "Ящик или источник изменился. Восстановление остановлено.")
    if doc["provider"] == "gmail":
        yield Gmail(svc, account, api, Tree(name, doc, structure, item_id, "/"))
    else:
        require(account.auth_type == AuthType.SERVER, "Для Exchange Online нужен вход IMAP через Microsoft 365.")
        connection, _ = acl.connection(svc, account)
        with connection as conn:
            if structure:
                listed = conn.list_folders()
                require(listed and not conn.bad_folder_names and all(f.delimiter == conn.delimiter for f in listed),
                        "Не удалось определить единый разделитель папок IMAP.")
            yield Outlook(conn, Tree(name, doc, structure, item_id, conn.delimiter if structure else "/"))


def _token(svc, plan, stamp):
    secret = svc.secret_box.derive("native-mail-plan-v1")
    return f"{stamp}." + hmac.digest(secret, encode([stamp, plan]), "sha256").hex()


def _check(svc, plan, token):
    stamp = token.partition(".")[0]
    require(stamp.isascii() and stamp.isdecimal() and len(stamp) <= 12 and token.isascii()
            and 0 <= int(time.time()) - int(stamp) <= 1800
            and hmac.compare_digest(token, _token(svc, plan, int(stamp))),
            "Расчёт изменился или устарел. Повторите сверку и укажите --confirm.")


def _identity(acc):
    return [acc.host, acc.port, acc.username, acc.server_id, acc.auth_type, acc.security, acc.enabled]


def restore_mail(svc, archive: Archive, snapshot, *, apply, confirm, item_id, retry_uncertain, structure=False):
    """Привязать подтверждение к описи, отбору, состоянию назначения и незавершённой записи."""
    require(not apply or (snapshot and confirm), "Для записи нужны --snapshot и --confirm из расчёта.")
    require(not retry_uncertain or apply, "Повтор неясной записи допустим только с --apply.")
    require(archive.snapshots(), "Нет сохранённых снимков этого ящика и источника.")
    with store_lock(archive.root, exclusive=apply):
        doc = archive.load(snapshot)
        require(not item_id or item_id in doc["items"], "В снимке нет письма с указанным идентификатором.")
        hashes = {key: _hash(cloud._mime(archive.read(item))) for key, item in doc["items"].items()}
        name = f"MailArchiver-{archive.provider}-{doc['snapshot']}" + ("-tree" if structure else "")
        account = svc.require_account(archive.account, need_secret=True)
        with _target(svc, account, doc, name, structure, item_id) as destination:
            tree = destination.tree
            expected = {key: fingerprint(hashes[key], tree.routes[key], destination.flags(item.get("metadata", {})))
                        for key, item in doc["items"].items()}
            folders, current = destination.inventory()
            missing = tree.missing(folders) if structure or expected else []
            copies = Copies(svc.db, archive.account, name, hashes, expected, current)
            selected = [item_id] if item_id else list(expected)
            todo = [key for key in selected if key not in copies.present]
            plan = [archive.account, _identity(account), doc["source"], doc["snapshot"], digest(encode(doc)),
                    item_id, name, folders, current, missing, copies.pending, copies.links, todo]
            result = {**archive.summary(doc), "destination": name, "selected": len(selected),
                      "missing": len(todo), "written": 0, "existing": len(selected)-len(todo),
                      "structure": structure, "missing_folders": len(missing),
                      "conflicts": copies.conflicts, "uncertain": bool(copies.retry), "dry_run": not apply}
            if not apply:
                return {**result, "confirm": _token(svc, plan, int(time.time()))}
            _check(svc, plan, confirm)
            require(not copies.conflicts, "Постороннее письмо, изменённые флаги или неясная принадлежность копий.")
            require(not copies.retry or retry_uncertain, "Исход предыдущей записи неясен. Сверьте папку вручную.")
            if copies.retry:
                require(copies.retry in todo, "Повторите сверку незавершённого письма.")
                todo.remove(copies.retry)
                todo.insert(0, copies.retry)
            copies.resume()
            if not todo and not missing:
                if copies.pending:
                    copies.finish()
                return result
            descriptor = f"{archive.provider} #{archive.account} {doc['snapshot']} {len(todo)}"
            svc.db.add_audit("system", "native_mail_restore_start", descriptor)
            try:
                _unchanged(svc, account, doc)
                destination.prepare(missing, bool(todo))
                prepared, checked = destination.inventory()
                require(folders.items() <= prepared.items() and set(prepared) == set(folders).union(missing)
                        and checked == current, "Папка изменилась после расчёта.")
                counts = Counter(current.values())
                for key in todo:
                    item = doc["items"][key]
                    raw = archive.read(item)
                    _unchanged(svc, account, doc)
                    track = copies.start(key)
                    rid = destination.write(raw, item.get("metadata", {}), tree.routes[key], prepared, track)
                    copies.bind(key, rid)
                    counts[expected[key]] += 1
                observed, checked = destination.inventory()
                require(observed == prepared and current.items() <= checked.items()
                        and Counter(checked.values()) == counts
                        and all(checked.get(rid) == expected[key] for key, rid in copies.links.items()),
                        "Не удалось подтвердить письма и флаги чтением.")
                copies.finish()
            except Exception:
                svc.db.add_audit("system", "native_mail_restore_failed", descriptor)
                raise
            svc.db.add_audit("system", "native_mail_restore_done", descriptor)
            return {**result, "written": len(todo), "uncertain": False, "verified": True}


def _unchanged(svc, account, doc):
    fresh = svc.require_account(account.id, need_secret=True)
    require(_identity(account) == _identity(fresh), "Ящик изменился во время восстановления.")
    _, identity = cloud.connection(svc, fresh, doc["provider"])
    require(doc["source"] == digest(encode(identity)), "Подключение изменилось во время восстановления.")
