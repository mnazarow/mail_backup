"""Возврат MIME в отдельную папку снимка. Нет отправки, замены писем или очистки."""
from __future__ import annotations

import base64
import hmac
import json
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from urllib.parse import quote

from ..models import AuthType
from ..replica.history import store_lock
from . import acl, cloud
from .archive import Archive, digest, encode
from .transport import decode64, require

LABELS = "https://www.googleapis.com/auth/gmail.labels"
INSERT = "https://www.googleapis.com/auth/gmail.insert"


def _hash(raw):
    # При передаче через IMAP окончания строк могут быть приведены к CRLF.
    return digest(raw.replace(b"\r\n", b"\n"))


class Gmail:
    def __init__(self, svc, account, name, api):
        self.svc = svc
        self.account = account
        self.name = name
        self.api = api
        self.label = None
        profile = api.document("/users/me/profile")
        require(profile["emailAddress"].casefold() == account.username.casefold(),
                "Основной адрес владельца ящика Gmail не совпадает.")

    def inventory(self):
        labels = self.api.document("/users/me/labels")["labels"]
        matches = [label for label in labels if label["name"].casefold() == self.name.casefold()]
        if not matches:
            require(self.label is None, "Метка восстановления исчезла.")
            return "", Counter()
        require(len(matches) == 1 and matches[0]["type"] == "user" and matches[0]["name"] == self.name)
        current = cloud._id(matches[0])
        require(not self.label or current == self.label, "Изменилась метка восстановления.")
        self.label = current
        seen: set[str | None] = set()
        mids = set()
        counts: Counter[str] = Counter()
        token = None
        while True:
            cloud._page(seen, token)
            page = self.api.document("/users/me/messages", params={
                "labelIds": current, "maxResults": 500, "includeSpamTrash": "true", "pageToken": token})
            for entry in page.get("messages", []):
                mid = cloud._id(entry)
                require(mid not in mids, "Содержимое метки изменилось во время чтения.")
                mids.add(mid)
                message = self.api.document("/users/me/messages/" + quote(mid, safe=""), params={"format": "raw"})
                require(cloud._id(message) == mid and current in message["labelIds"])
                counts[_hash(decode64(message["raw"], url=True))] += 1
            token = page.get("nextPageToken")
            if not token:
                break
        status = self.api.document("/users/me/labels/" + quote(current, safe=""))
        require(status["name"] == self.name and int(status["messagesTotal"]) == len(mids),
                "Не удалось подтвердить число писем под меткой Gmail.")
        return current, counts

    def prepare(self):
        if not self.label:
            api, _ = cloud.connection(self.svc, self.account, "gmail", gmail_scope=LABELS)
            data = api.document("/users/me/labels", method="POST", expect=(200, 201),
                                json_body={"name": self.name, "labelListVisibility": "labelShow"})
            require(data["name"] == self.name)
            self.label = cloud._id(data)
        self.writer, _ = cloud.connection(self.svc, self.account, "gmail", gmail_scope=INSERT)

    def write(self, raw, metadata):
        # users.messages.insert сохраняет письмо только в ящике владельца.
        labels = [self.label]
        for system in ("UNREAD", "STARRED"):
            if system in metadata.get("labelIds", []):
                labels.append(system)
        result = self.writer.document("/users/me/messages", method="POST", expect=(200, 201),
                                      params={"internalDateSource": "dateHeader"}, idempotent=False,
                                      json_body={"labelIds": labels, "raw": base64.urlsafe_b64encode(raw).decode()})
        cloud._id(result)


class Outlook:
    def __init__(self, conn, name):
        self.conn, self.name = conn, name

    def inventory(self):
        if not self.conn.folder_exists(self.name):
            return "", Counter()
        info = self.conn.select(self.name, readonly=True)
        uids = self.conn.search_uids(info)
        remaining = set(uids)
        require(info["uidvalidity"] > 0 and len(remaining) == info["exists"] == len(uids))
        counts: Counter[str] = Counter()
        for item in self.conn.fetch_messages(uids):
            require(item["uid"] in remaining and item["raw"] and r"\Deleted" not in item["flags"],
                    "Изменилась папка восстановления или в ней есть удалённые письма.")
            remaining.remove(item["uid"])
            counts[_hash(item["raw"])] += 1
        after = self.conn.select(self.name, readonly=True)
        require(not remaining and all(after[k] == info[k] for k in ("uidvalidity", "uidnext", "exists")),
                "Папка восстановления изменилась во время чтения.")
        return str(info["uidvalidity"]), counts

    def prepare(self):
        self.conn.ensure_folder(self.name)

    def write(self, raw, metadata):
        flags = [r"\Seen"] if metadata.get("isRead") else []
        if (metadata.get("flag") or {}).get("flagStatus") == "flagged":
            flags.append(r"\Flagged")
        stamp = metadata.get("receivedDateTime")
        date = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else None
        self.conn.append(self.name, raw, flags=flags, msg_time=date)


@contextmanager
def _target(svc, account, doc, name):
    api, identity = cloud.connection(svc, account, doc["provider"])
    require(account.enabled and doc["source"] == digest(encode(identity)),
            "Ящик или источник изменился. Восстановление остановлено.")
    if doc["provider"] == "gmail":
        yield Gmail(svc, account, name, api)
    else:
        require(account.auth_type == AuthType.SERVER, "Для Exchange Online нужен вход IMAP через Microsoft 365.")
        connection, _ = acl.connection(svc, account)
        with connection as conn:
            yield Outlook(conn, name)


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


def restore_mail(svc, archive: Archive, snapshot, *, apply, confirm, item_id, retry_uncertain):
    """Привязать подтверждение к описи, отбору, состоянию назначения и незавершённой записи."""
    require(not apply or (snapshot and confirm), "Для записи нужны --snapshot и --confirm из расчёта.")
    require(not retry_uncertain or apply, "Повтор неясной записи допустим только с --apply.")
    require(archive.snapshots(), "Нет сохранённых снимков этого ящика и источника.")
    with store_lock(archive.root, exclusive=apply):
        doc = archive.load(snapshot)
        require(not item_id or item_id in doc["items"], "В снимке нет письма с указанным идентификатором.")
        selected = {}
        all_items: Counter[str] = Counter()
        for key, item in doc["items"].items():
            raw = archive.read(item)
            sha = _hash(cloud._mime(raw))
            all_items[sha] += 1
            if not item_id or item_id == key:
                selected[key] = sha
        name = f"MailArchiver-{archive.provider}-{doc['snapshot']}"
        pending_key = f"native-restore-v1:{archive.account}:{name}"
        account = svc.require_account(archive.account, need_secret=True)
        with _target(svc, account, doc, name) as destination:
            fid, current = destination.inventory()
            available = current.copy()
            todo = []
            for key, sha in selected.items():
                if available[sha]:
                    available[sha] -= 1
                else:
                    todo.append(key)
            pending = json.loads(svc.db.get_meta(pending_key) or "null")
            uncertain = bool(pending and current[pending["hash"]] < pending["count"])
            conflicts = sum((current - all_items).values())
            plan = [archive.account, _identity(account), doc["source"], doc["snapshot"], digest(encode(doc)),
                    item_id, name, fid, current, pending]
            result = {**archive.summary(doc), "destination": name, "selected": len(selected),
                      "missing": len(todo), "written": 0, "existing": len(selected)-len(todo),
                      "conflicts": conflicts, "uncertain": uncertain, "dry_run": not apply}
            if not apply:
                return {**result, "confirm": _token(svc, plan, int(time.time()))}
            _check(svc, plan, confirm)
            require(not conflicts, "В папке есть посторонние или изменённые письма. Проверьте восстановление.")
            require(not uncertain or retry_uncertain, "Исход предыдущей записи неясен. Сверьте папку вручную.")
            retry = next((k for k in todo if pending and digest(k.encode()) == pending["key"]), None)
            require(not uncertain or retry, "Повторите сверку незавершённого письма.")
            if not todo:
                if pending:
                    svc.db.delete_meta(pending_key)
                return result
            descriptor = f"{archive.provider} #{archive.account} {doc['snapshot']} {len(todo)}"
            svc.db.add_audit("system", "native_mail_restore_start", descriptor)
            try:
                _unchanged(svc, account, doc)
                destination.prepare()
                prepared, checked = destination.inventory()
                require(prepared and (not fid or fid == prepared) and checked == current,
                        "Папка изменилась после расчёта.")
                if uncertain and retry:
                    todo.remove(retry)
                    todo.insert(0, retry)
                for key in todo:
                    item = doc["items"][key]
                    raw = archive.read(item)
                    _unchanged(svc, account, doc)
                    sha = selected[key]
                    current[sha] += 1
                    # Нельзя автоматически повторять запрос, если соединение оборвалось
                    # после фактической записи, но до ответа сервера.
                    svc.db.set_meta(pending_key, json.dumps({
                        "hash": sha, "key": digest(key.encode()), "count": current[sha]}))
                    destination.write(raw, item.get("metadata", {}))
                observed, checked = destination.inventory()
                require(observed == prepared and checked == current, "Не удалось подтвердить письма чтением.")
                svc.db.delete_meta(pending_key)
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
