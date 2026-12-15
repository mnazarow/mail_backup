"""Проверка непрерывности дополнительных источников без обращения к реплике."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from types import SimpleNamespace

from .errors import StorageError
from .native.archive import Archive, CHECKPOINT_PREFIX, SNAPSHOT, checkpoint

_AUDIT = re.compile(r"([a-z]+) #([1-9][0-9]*) (" + SNAPSHOT.pattern + r") [0-9]+")


def _check_previous(db, points):
    if not points and db.get_meta("history_cold_native_v1"):
        raise StorageError("Пропали все ранее скопированные дополнительные источники.")
    known = set()
    for row in db.query("SELECT key,value FROM meta WHERE key LIKE ?", (CHECKPOINT_PREFIX + "%",)):
        name = row["key"][len(CHECKPOINT_PREFIX):]
        if name not in points or not hmac.compare_digest(row["value"], checkpoint(db.secret, name, points[name])):
            raise StorageError("Пропал или изменился ранее сохранённый снимок дополнительного источника.")
        known.add(name)

    # У старых установок ещё нет контрольных отметок. Используем также журнал
    # успешных публикаций и последнюю локальную квитанцию планировщика.
    for row in db.query("SELECT detail FROM audit WHERE action='native_backup'"):
        match = _AUDIT.fullmatch(row["detail"] or "")
        if match and f"{match[2]}:{match[1]}:{match[3]}" not in points:
            raise StorageError("Пропал снимок дополнительного источника из журнала публикаций.")
    scheduled = db.get_meta("history_cold_native")
    if scheduled:
        try:
            accounts = json.loads(scheduled)["accounts"]
            if not isinstance(accounts, dict) or not accounts:
                raise ValueError
            if any(f"{source}:{info['point']}" not in points for source, info in accounts.items()):
                raise StorageError("Пропал снимок дополнительного источника из отчёта планировщика.")
        except (KeyError, TypeError, ValueError) as exc:
            raise StorageError("Повреждена отметка планировщика о дополнительных источниках.") from exc
    return known


def verify(db, base, walk, *, remember=False, required=()):
    root = base / "native"
    svc = SimpleNamespace(cfg=SimpleNamespace(data_dir=str(base)), secret_box=db.secret)
    points = {}
    if os.path.lexists(root):
        for path in walk(root):
            if path.suffix != ".snapshot":
                continue
            parts = path.relative_to(root).parts
            if len(parts) != 3 or not re.fullmatch("[1-9][0-9]*", parts[0]) or not SNAPSHOT.fullmatch(path.stem):
                raise StorageError("Некорректный путь снимка дополнительного источника.")
            aid, provider, _ = parts
            Archive(svc, int(aid), provider).verify(path.stem)
            points[f"{aid}:{provider}:{path.stem}"] = hashlib.sha256(path.read_bytes()).hexdigest()
    known = _check_previous(db, points)
    if set(required) - {name.rsplit(":", 1)[0] for name in points}:
        raise StorageError("Нет снимка настроенного дополнительного источника.")
    if remember and len(known) != len(points):
        with db.transaction() as conn:
            for name in points.keys() - known:
                conn.execute("INSERT INTO meta(key,value) VALUES(?,?)",
                             (CHECKPOINT_PREFIX + name, checkpoint(db.secret, name, points[name])))
    return {"native_snapshots": len(points), "native_sha256": fingerprint(points)}


def fingerprint(points):
    return hashlib.sha256(json.dumps(points, sort_keys=True).encode()).hexdigest()
