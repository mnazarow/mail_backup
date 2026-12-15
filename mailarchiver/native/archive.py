"""Версии объектов и зашифрованные описи, отделённые от IMAP и его сроков хранения."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

from ..errors import JobCancelled, StorageError, ValidationError
from ..storage.crypto import StorageCipher
from ..util import atomic_write_bytes

EXTENSIONS = {"graph": "eml", "gmail": "eml", "ews": "eml", "caldav": "ics", "carddav": "vcf",
              "sieve": "sieve", "acl": "json"}
SNAPSHOT = re.compile(r"[0-9]{20}-[a-f0-9]{16}")
CHECKPOINT_PREFIX = "dr-native-v1:"


def checkpoint(box, name, sha):
    return hmac.digest(box.derive(CHECKPOINT_PREFIX), f"{name}:{sha}".encode(), "sha256").hex()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


class Archive:
    def __init__(self, svc, account_id, provider, *, cancelled=None):
        if provider not in EXTENSIONS or int(account_id) < 1:
            raise ValidationError("Укажите источник и номер ящика.")
        self.provider = provider
        self.account = int(account_id)
        self.db = getattr(svc, "db", None)
        self.root = Path(svc.cfg.data_dir) / "native" / str(self.account) / provider
        label = f"native-v1:{self.account}:{provider}"
        self.data = StorageCipher(svc.secret_box.derive(label + ":objects"))
        self.manifests = StorageCipher(svc.secret_box.derive(label + ":manifests"))
        self.fetched = 0
        self.layout: list[list[str]] = []
        self.cancelled = cancelled

    def check_cancel(self):
        if self.cancelled and self.cancelled():
            raise JobCancelled("Копирование отменено пользователем.")

    def snapshots(self):
        if not self.root.exists():
            return []
        return sorted(p.stem for p in self.root.iterdir() if p.suffix == ".snapshot" and SNAPSHOT.fullmatch(p.stem))

    def load(self, snapshot=None):
        if snapshot is None:
            ids = self.snapshots()
            if not ids:
                raise ValidationError("Нет сохранённых снимков этого ящика и источника.")
            snapshot = ids[-1]
        if not SNAPSHOT.fullmatch(snapshot):
            raise ValidationError("Неверный идентификатор снимка.")
        doc = json.loads(self.manifests.decrypt((self.root / (snapshot + ".snapshot")).read_bytes()))
        if (doc["version"], doc["account"], doc["provider"], doc["snapshot"]) != (
                1, self.account, self.provider, snapshot):
            raise StorageError("Опись не соответствует снимку.")
        return doc

    def _object(self, sha):
        if not re.fullmatch("[a-f0-9]{64}", sha):
            raise StorageError("Некорректный SHA-256 объекта.")
        return self.root / "objects" / sha[:2] / sha

    def read(self, item):
        self.check_cancel()
        sha = item["sha256"]
        raw = self.data.decrypt(self._object(sha).read_bytes())
        if len(raw) != item["size"] or digest(raw) != sha:
            raise StorageError("Размер или SHA-256 объекта не соответствует описи.")
        return raw

    def put(self, raw, **metadata):
        self.check_cancel()
        if not raw and self.provider != "sieve":
            raise StorageError("Сервер вернул пустой объект.")
        sha = digest(raw)
        item = dict(metadata, sha256=sha, size=len(raw))
        path = self._object(sha)
        if path.exists():
            self.read(item)
        else:
            atomic_write_bytes(str(path), self.data.encrypt(raw))
        self.fetched += 1
        return item

    def publish(self, source, items, state, previous):
        # Прочитать и неизменённые объекты. Нельзя сдвигать курсор, когда их уже нет.
        for item in items.values():
            self.read(item)
        ids = self.snapshots()
        if (ids[-1] if ids else None) != previous:
            raise StorageError("Другой процесс уже создал снимок. Повторите копирование.")
        name = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f") + "-" + secrets.token_hex(8)
        if previous and name <= previous:
            raise StorageError("Проверьте системное время. Предыдущий снимок новее текущего.")
        doc = {"version": 1, "account": self.account, "provider": self.provider, "snapshot": name,
               "source": source, "state": state, "items": items}
        if self.layout:
            doc["layout"] = self.layout
        self.check_cancel()
        data = self.manifests.encrypt(encode(doc))
        atomic_write_bytes(str(self.root / (name + ".snapshot")), data)
        if self.db is not None:
            # Независимая от каталога отметка. Пропажа даже целого источника
            # должна быть видна при первой последующей аварийной копии.
            point = f"{self.account}:{self.provider}:{name}"
            self.db.set_meta(CHECKPOINT_PREFIX + point, checkpoint(self.db.secret, point, digest(data)))
        return {**self.summary(doc), "fetched": self.fetched}

    @staticmethod
    def summary(doc):
        return {"provider": doc["provider"], "account": doc["account"], "snapshot": doc["snapshot"],
                "items": len(doc["items"]), "bytes": sum(item["size"] for item in doc["items"].values())}

    def verify(self, snapshot=None, *, to=None):
        doc = self.load(snapshot)
        if to is not None:
            dest = Path(to)
            dest.mkdir(mode=0o700, exist_ok=False)
        exported = []
        for number, (key, item) in enumerate(doc["items"].items(), 1):
            raw = self.read(item)
            if to is not None:
                name = f"{number:09d}." + EXTENSIONS[self.provider]
                atomic_write_bytes(str(dest / name), raw)
                exported.append(dict(item, file=name, key=key))
        if to is not None:
            # Не выгружать токены синхронизации. Имена сервера остаются только в JSON.
            manifest = {**self.summary(doc), "files": exported}
            if "layout" in doc:
                manifest["layout"] = doc["layout"]
            atomic_write_bytes(str(dest / "manifest.json"), encode(manifest))
        return self.summary(doc)
