"""Подписанная опись последнего опубликованного снимка в сетевой папке."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import stat
import tempfile
from datetime import datetime, timezone

from ..errors import ReplicaError
from ..util import ensure_dir
from . import snapshots
from .targets import DirTarget

NAME = ".mailarchiver-generation"
_LABEL = "replica-generation-v1"


def _encode(data) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii")


class Inventory:
    """Сводная сумма индекса без тем, имён ящиков и списка путей в открытом виде."""

    def __init__(self):
        self.digest = hashlib.sha256()
        self.count = 0

    def add(self, account: int, path: str, digest: str) -> None:
        self.digest.update(_encode([account, path, digest]) + b"\n")
        self.count += 1

    def summary(self) -> dict:
        return {"count": self.count, "sha256": self.digest.hexdigest()}


def _sign(svc, data: dict) -> str:
    return hmac.new(svc.db.secret.derive(_LABEL), _encode(data), hashlib.sha256).hexdigest()


def publish(svc, target: DirTarget, snap: dict, index: Inventory) -> str:
    """Подтвердить новое поколение до удаления предыдущего. Возвращает отпечаток для журнала."""
    body = {"version": 1, "marker": svc.db.get_meta("replica_marker_id"),
            "created_at": datetime.now(timezone.utc).isoformat(), "snapshot": snap["name"],
            "sha256": snapshots.file_sha256(snap["path"]), "index": index.summary()}
    data = _encode({"body": body, "hmac": _sign(svc, body)})
    digest = hashlib.sha256(data).hexdigest()
    with tempfile.NamedTemporaryFile() as tmp:
        tmp.write(data)
        tmp.flush()
        target.put(NAME, tmp.name)
    if target.digest(NAME) != digest:
        raise ReplicaError("Записанная опись поколения не совпала с отправленной.")
    return digest


def trial(svc, sample: int, expected: str) -> dict:
    """Прочитать снимок и письма только с цели. Рабочая БД и хранилище не меняются."""
    target = DirTarget(svc.rt("replica", "dir_path"))
    marker = target.read_marker()
    if not marker or marker.get("id") != svc.db.get_meta("replica_marker_id"):
        raise ReplicaError("Метка внешней копии отсутствует или принадлежит другому архиву.")
    with open(target._abs(NAME), "rb") as fh:
        raw = fh.read(64 * 1024)
    doc = json.loads(raw)
    body = doc["body"]
    if not hmac.compare_digest(doc["hmac"], _sign(svc, body)):
        raise ReplicaError("Неверная подпись описи внешней копии.")
    if body["version"] != 1 or body["marker"] != marker["id"]:
        raise ReplicaError("Опись внешней копии принадлежит другому архиву или неизвестной версии.")
    if not expected or expected != hashlib.sha256(raw).hexdigest():
        raise ReplicaError("Поколение во внешней копии не совпадает с последним прогоном.")
    name = body["snapshot"]
    if os.path.basename(name) != name:
        raise ReplicaError("Недопустимое имя снимка в описи.")
    index = Inventory()
    rng = random.SystemRandom()
    counts = {}
    selected = {}

    def visit(account, path, digest):
        index.add(account, path, digest)
        svc.store.message_path(account, path)  # проверить относительный путь из снимка
        remote = target._abs(f"mailboxes/account_{account}/{path}")
        if not stat.S_ISREG(os.lstat(remote).st_mode):
            raise ReplicaError(f"На месте письма во внешней копии нет обычного файла: {path}")
        # Равновероятная выборка на каждый ящик за один проход по индексу.
        counts[account] = count = counts.get(account, 0) + 1
        slot = count - 1 if count <= sample else rng.randrange(count)
        if slot < sample:
            selected[account, slot] = (remote, digest)

    folder = ensure_dir(svc.cfg.tmp_dir, 0o700)
    with tempfile.TemporaryDirectory(prefix="replica-trial-", dir=folder) as private:
        path = os.path.join(private, name)
        for suffix in ("", snapshots.SIG_SUFFIX):
            target.get(f"db/{name}{suffix}", path + suffix)
        sig = snapshots.verify_signature(svc.db.secret, path)
        if sig["status"] != "ok" or snapshots.file_sha256(path) != body["sha256"]:
            raise ReplicaError(f"Снимок {name} не соответствует подписанной описи. {sig['message']}")
        kind = "postgresql" if ".sql.gz" in name else "sqlite"
        snapshots.visit_messages(svc, {"path": path, "kind": kind}, visit)
    if index.summary() != body["index"]:
        raise ReplicaError("Индекс восстановленного снимка не совпадает с описью внешней копии.")
    for remote, digest in selected.values():
        actual, _ = svc.store._stream_digest(remote)
        if not digest or digest != actual:
            raise ReplicaError(f"Не подтверждена SHA-256 письма во внешней копии: {remote}")
    return {"snapshot": name, "generation": expected, "indexed": index.count, "checked": len(selected)}
