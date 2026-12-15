"""Сопоставление экземпляров MIME в одном изолированном назначении."""
from __future__ import annotations

import json
from collections import Counter, defaultdict

from .archive import digest, encode
from .transport import require, required


def fingerprint(sha, paths, flags):
    return digest(encode([sha, sorted(paths), sorted(flags)]))


def receipt(folder, version, uid):
    # В БД не попадают открытые имена папок и идентификаторы писем.
    return digest(encode([folder, version, uid]))


def source_id(key):
    return digest(key.encode())


class Copies:
    """Для совпадающих MIME сохраняем привязку к экземпляру даже при разных флагах.

    Ключ подтверждения записи старых версий остаётся читаемым. Запись создаётся
    до запроса на сервер, привязка — после его ответа. Между ними возможен сбой.
    """

    def __init__(self, db, account, destination, hashes, expected, inventory):
        self.db = db
        self.prefix = f"native-restore-v1:{account}:{destination}"
        self.pending = json.loads(db.get_meta(self.prefix) or "null")
        groups: dict[str, list[str]] = defaultdict(list)
        self.expected = expected
        for key, sha in hashes.items():
            groups[sha].append(key)
        self.tracked = {key for keys in groups.values() if len(keys) > 1 for key in keys}
        self.received: dict[str, set[str]] = defaultdict(set)
        for rid, fingerprint_id in inventory.items():
            self.received[fingerprint_id].add(rid)
        self.links: dict[str, str] = {}
        self.conflicts = sum(len(self.received[value]) for value in self.received.keys() - set(expected.values()))
        self.present: set[str] = set()
        self.retry: str | None = None
        self.recovered: str | None = None
        if self.pending:
            self._resolve_pending(hashes, groups)
        for keys in groups.values():
            counts = Counter(expected[k] for k in keys)
            unknown = {rid for value in counts for rid in self.received.get(value, ())}
            if not unknown:
                continue
            changed = False
            if len(keys) > 1:
                for key in keys:
                    rid = self.links.get(key) or db.get_meta(self._name(key))
                    if rid in unknown:
                        if inventory[rid] != expected[key]:
                            changed = True
                            continue
                        unknown.remove(rid)
                        self.links[key] = rid
                        self.present.add(key)
            if not changed and all(len(self.received.get(v, ())) == n for v, n in counts.items()):
                self.present.update(keys)
                continue
            # До появления привязок могли записать любую из одинаковых копий.
            # Запрещаем угадывать ключ и автоматически дописывать ещё одну.
            self.conflicts += len(unknown)

    def _name(self, key):
        return self.prefix + ":" + source_id(key)

    def _resolve_pending(self, hashes, groups):
        pending = self.pending
        key = required(next((k for k in self.expected if source_id(k) == pending["key"]), None))
        value = self.expected[key]
        ids = self.received[value]
        if "before" not in pending:  # Старая запись вела только суммарный счётчик MIME.
            require(hashes[key] == pending["hash"])
            signatures = {self.expected[k] for k in groups[hashes[key]]}
            if sum(len(self.received.get(v, ())) for v in signatures) < pending["count"]:
                self.retry = key
            return
        require(value == pending["hash"], "Изменились параметры незавершённой записи.")
        before = set(pending["before"])
        if ids == before:
            self.retry = key
        elif before < ids and len(ids - before) == 1:
            # Сервер успел принять письмо перед обрывом связи.
            self.recovered = key
            self.links[key] = next(iter(ids - before))
        else:
            self.conflicts += 1

    def resume(self):
        if self.recovered:
            self.bind(self.recovered, self.links[self.recovered])

    def start(self, key):
        value = self.expected[key]
        self.db.set_meta(self.prefix, json.dumps({"hash": value, "key": source_id(key),
                                                   "before": sorted(self.received[value])}))
        return key in self.tracked

    def bind(self, key, rid):
        if key in self.tracked:
            require(rid, "Не удалось определить экземпляр письма.")
            self.links[key] = rid
            self.received[self.expected[key]].add(rid)
            self.db.set_meta(self._name(key), rid)

    def finish(self):
        self.db.delete_meta(self.prefix)
