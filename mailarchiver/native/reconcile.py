"""Независимая сверка IMAP с архивом, без записи на сервер и без продвижения курсоров."""
from __future__ import annotations

import hmac
import json
from bisect import bisect_left, bisect_right
from datetime import datetime, timezone

from imapclient.exceptions import IMAPClientError

from ..errors import JobCancelled, MailArchiverError, ValidationError
from ..imap.client import FolderInfo, uid_set
from ..imap.resync import _ranges
from ..models import AuthType
from ..serverops.imap_ops import copied_to_archive
from . import acl
from .archive import digest, encode
from .transport import require

_BATCH = 400
_KEYS = ("server", "indexed", "retired", "missing", "corrupt", "different", "archive_only",
         "before", "added", "removed")


def _source(svc, acc):
    value = svc.db._imap_key(acc.host, acc.port, acc.username, acc.server_id)
    require(svc.db.get_meta(f"imap_source:{acc.id}") == value,
            "Источник IMAP изменился или ещё не подтверждён. Сначала выполните копирование.")
    return digest(encode([acc.id, value, acc.security, acc.auth_type, acc.folder_include, acc.folder_exclude,
                          svc.rt("backup", "folder_include"), svc.rt("backup", "folder_exclude")]))


def _sign(svc, data):
    key = svc.secret_box.derive("imap-reconcile-v1")
    return hmac.digest(key, encode(data), "sha256").hex()


def _reference(svc, raw, source):
    if not raw:
        return {}
    try:
        wrapper = json.loads(raw)
        data = wrapper["data"]
        require(hmac.compare_digest(_sign(svc, data), wrapper["signature"]),
                "Не подтверждена подпись исходной сверки IMAP.")
    except (TypeError, ValueError, KeyError) as exc:
        raise ValidationError("Не читается исходная сверка IMAP.") from exc
    # После смены подключения или отбора сравнение с прежним сервером неприменимо.
    return data if data["source"] == source else {}


def _compare(prior, validity, uids):
    """Не разворачивать прежний набор UID в памяти даже при смене UIDVALIDITY."""
    shared = 0
    if prior["uidvalidity"] == validity and prior["uids"]:
        for start, end in _ranges(prior["uids"]):
            shared += bisect_right(uids, end) - bisect_left(uids, start)
    return {"before": prior["count"], "added": len(uids)-shared, "removed": prior["count"]-shared}


def _examine(conn, name):
    # Для независимого отчёта не переходим к SELECT на запись при отказе EXAMINE.
    data = conn.client.select_folder(name, readonly=True)
    validity = int(data[b"UIDVALIDITY"])
    exists = int(data[b"EXISTS"])
    uidnext = int(data.get(b"UIDNEXT") or 0)
    require(0 < validity <= 0xffffffff and exists >= 0 and uidnext >= 0,
            "Некорректный ответ EXAMINE.")
    return dict(uidvalidity=validity, uidnext=uidnext, exists=exists)


def _examples(row, kind, uids):
    key = kind + "_sample"
    row[kind] += len(uids)
    if uids and len(row.get(key, [])) < 20:
        row.setdefault(key, []).extend(sorted(uids)[:20-len(row.get(key, []))])


def _scan(svc, aid, conn, name, validity, uids, verify_files, verify_server, cancelled=None):
    """Интервалы UID берутся с сервера. Из БД читается только пачка нужных строк."""
    row = dict.fromkeys(_KEYS, 0)
    row["server"] = len(uids)
    row["indexed_bytes"] = 0
    for i in range(0, len(uids), _BATCH):
        _check(cancelled)
        batch = uids[i:i+_BATCH]
        query = "WHERE account_id=? AND folder=? AND uidvalidity=? AND uid IN (" + ",".join("?"*len(batch)) + ")"
        args = (aid, name, validity, *batch)
        found = svc.db.query("SELECT uid, size, sha256, stored_path FROM messages " + query + " AND gone=0", args)
        retired = {m["uid"] for m in svc.db.query("SELECT uid FROM retired_uids " + query, args)}
        matches = {m["uid"]: m for m in found}
        row["indexed"] += len(matches)
        row["indexed_bytes"] += sum(item["size"] for item in found)
        row["retired"] += len(retired.difference(matches))
        _examples(row, "missing", set(batch).difference(matches, retired))
        if verify_files:
            for item in found:
                _check(cancelled)
                try:
                    svc.store.verify_message(aid, item)
                except (MailArchiverError, OSError, EOFError):
                    _examples(row, "corrupt", [item["uid"]])
        if verify_server and matches:
            different = set(matches)
            for msg in conn.fetch_messages(sorted(matches)):
                _check(cancelled)
                uid = msg["uid"]
                require(uid in matches)
                if msg["raw"] and digest(msg["raw"]) == matches[uid]["sha256"]:
                    different.discard(uid)
            _examples(row, "different", different)
    return row


def _mass_change(row, threshold):
    count = max(row["removed"], row["added"])
    return bool(count and count * 100 >= threshold * max(row["before"], 1))


def _check(cancelled):
    if cancelled and cancelled():
        raise JobCancelled("Сверка остановлена.")


def _local_files(svc, aid, cancelled):
    # Включая скрытые, импортированные и оставшиеся только в архиве письма.
    info: dict = {"count": 0, "bytes": 0, "corrupt": 0, "samples": []}
    last = 0
    while rows := svc.db.messages_after_id(aid, last, limit=_BATCH):
        for item in rows:
            _check(cancelled)
            last = item["id"]
            info["count"] += 1
            info["bytes"] += item["size"]
            try:
                svc.store.verify_message(aid, item)
            except (MailArchiverError, OSError, EOFError):
                info["corrupt"] += 1
                if len(info["samples"]) < 20:
                    info["samples"].append({"id": last, "folder": item["folder"], "uid": item["uid"]})
    return info


def reconcile(svc, account_id, *, threshold=None, verify_files=False, verify_server=False,
              save_baseline=False, cancelled=None, propose=None, full_archive=False):
    """Сравнить текущие UID с архивом и, если есть, с принятой описью конкретного ящика."""
    _check(cancelled)
    acc = svc.require_account(account_id, need_secret=True)
    require(acc.enabled and acc.auth_type != AuthType.AXIGEN_FTP, "Нужен включённый ящик с копированием по IMAP.")
    source = _source(svc, acc)
    key = f"imap-reconcile-v1:{account_id}"
    saved = svc.db.get_meta(key)
    baseline = _reference(svc, saved, source)
    if threshold is None:
        threshold = baseline.get("threshold", 10)
    require(type(threshold) is int and 1 <= threshold <= 100, "Укажите порог от 1 до 100 процентов.")
    verify_files = bool(verify_files or verify_server or full_archive)
    files = _local_files(svc, account_id, cancelled) if full_archive else None
    folders = baseline.get("folders", {})
    states = {r["folder"]: dict(r) for r in svc.db.list_folder_states(account_id)}
    local: dict[str, dict[int, int]] = {}
    active = "" if full_archive and not baseline else " AND gone=0"
    for r in svc.db.query("SELECT folder, uidvalidity, COUNT(*) AS n FROM messages "
                          f"WHERE account_id=? AND uidvalidity>=0{active} GROUP BY folder,uidvalidity",
                          (account_id,)):
        local.setdefault(r["folder"], {})[r["uidvalidity"]] = r["n"]
    rows = []
    excluded = []
    current = {}
    unreadable = []
    alerts = []
    connection, _ = acl.connection(svc, acc)
    with connection as conn:
        live = acl._inventory(conn)
        for name in sorted(set(live) | set(local) | set(folders) | set(states)):
            _check(cancelled)
            if not copied_to_archive(svc, acc, FolderInfo(name, live.get(name, "/"))):
                excluded.append(name)
                continue
            prior = folders.get(name)
            previous = states.get(name, {}).get("uidvalidity")
            present = name in live
            info = {"uidvalidity": 0, "uidnext": 0, "exists": 0}
            try:
                if present:
                    info = _examine(conn, name)
                validity = info["uidvalidity"]
                uids = sorted(conn.search_uids(info)) if present else []
                require(len(uids) == info["exists"] and (not uids or
                        (0 < uids[0] and uids[-1] <= 0xffffffff and
                         (not info["uidnext"] or uids[-1] < info["uidnext"]) and
                         all(uids[i] > uids[i-1] for i in range(1, len(uids))))))
                row = _scan(svc, account_id, conn, name, validity, uids, verify_files and not full_archive, verify_server, cancelled)
                if present:
                    require(info == _examine(conn, name), "Папка изменилась во время сверки.")
                    if save_baseline or propose:
                        current[name] = {"count": len(uids), "uidvalidity": validity, "uids": uid_set(uids)}
            except JobCancelled:
                raise
            except (MailArchiverError, IMAPClientError, OSError, ValueError, TypeError, KeyError) as exc:
                reason = "IMAPClientError" if isinstance(exc, IMAPClientError) else type(exc).__name__
                unreadable.append({"folder": name, "error": reason})
                continue
            groups = local.get(name, {})
            archived = sum(groups.values())
            row["archive_only"] = archived - row["indexed"]
            if prior is not None:
                row.update(_compare(prior, validity, uids))
            elif baseline:
                row.update(before=0, removed=0, added=len(uids))
            else:
                row.update(before=archived, removed=row["archive_only"], added=row["missing"])
            stale = bool(present and ((previous is not None and previous != validity)
                                      or (previous is None and groups and validity not in groups)))
            reset = stale or bool(present and prior and prior["uidvalidity"] != validity)
            mass = _mass_change(row, threshold)
            if mass or reset or not present:
                alerts.append(name)
            rows.append(dict(row, folder=name, uidvalidity=validity, previous_uidvalidity=previous,
                             reset=reset, stale=stale, absent=not present, mass_change=mass))
        require(acl._inventory(conn) == live, "Изменился перечень папок. Повторите сверку.")
    _check(cancelled)
    fresh = svc.require_account(account_id)
    require(fresh.enabled and source == _source(svc, fresh)
            and states == {r["folder"]: dict(r) for r in svc.db.list_folder_states(account_id)},
            "Ящик или индекс папок изменился во время сверки.")
    totals = {k: sum(row[k] for row in rows) for k in _KEYS}
    complete = bool(any(not row["absent"] for row in rows) and not unreadable and not any(row["stale"] for row in rows) and
                    not any(totals[k] for k in ("missing", "corrupt", "different")))
    if files:
        totals["corrupt"] = files["corrupt"]
        complete = complete and not files["corrupt"]
    stamp = datetime.now(timezone.utc).isoformat()
    totals["indexed_bytes"] = sum(row["indexed_bytes"] for row in rows)
    if (save_baseline or propose) and complete:
        data = dict(source=source, threshold=threshold, created_at=stamp, folders=current)
        wrapper = encode(dict(data=data, signature=_sign(svc, data))).decode()
        if propose:
            propose(key, saved, wrapper)
    if save_baseline and complete:
        with svc.db.transaction() as db:
            if saved is None:
                changed = db.execute("INSERT INTO meta(key, value) VALUES(?,?) ON CONFLICT(key) DO NOTHING",
                                     (key, wrapper))
            else:
                changed = db.execute("UPDATE meta SET value=? WHERE key=? AND value=?", (wrapper, key, saved))
            require(changed.rowcount == 1, "Другая сверка уже обновила контрольный список.")
        svc.db.add_audit("system", "imap_reconcile_baseline", f"#{account_id} {threshold}%")
    return dict(account=account_id, local_files=files, checked_at=stamp, threshold_percent=threshold, complete=complete,
                ok=complete and not alerts and not _mass_change(totals, threshold),
                baseline_at=baseline.get("created_at"), baseline_saved=bool(save_baseline and complete),
                verify_files=verify_files, verify_server=verify_server, mass_change=_mass_change(totals, threshold),
                totals=totals, folders=rows, alerts=alerts, excluded=excluded, unreadable=unreadable)
