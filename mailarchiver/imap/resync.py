"""RFC 7162. Кэшируется список сервера, а не список уже скачанных писем.

В том числе после сбоя загрузки набор сервера снова сравнивается с индексом.
Неверный ответ, устаревший кэш или отсутствие расширений возвращают к SEARCH.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from bisect import bisect_left, bisect_right

from imapclient.exceptions import IMAPClientError
from imapclient.response_parser import parse_fetch_response

from ..errors import ImapConnectionError, ImapError, ImapProtocolError, ImapTimeoutError
from ..logging_setup import get_logger
from .client import _map_exception, uid_set

log = get_logger("imap.resync")
FULL_AFTER = 86400
MAX_UIDS = 5_000_000
_FALLBACK = (IMAPClientError, ImapError, OSError, ValueError, LookupError, TypeError, AttributeError)


def enable(conn):
    """ENABLE допустим только до первого SELECT и действует до конца сеанса."""
    if hasattr(conn, "_resync_mode"):
        return
    conn._resync_mode = ""
    try:
        caps = {name.upper() for name in conn.capabilities()}
        if "ENABLE" not in caps:
            return
        for extension in ("QRESYNC", "CONDSTORE"):
            if extension in caps and extension.encode() in conn.client.enable(extension):
                conn._resync_mode = extension
                return
    except (ImapConnectionError, ImapTimeoutError):
        raise
    except _FALLBACK as exc:
        _fallback(exc)


def _fallback(exc):
    mapped = _map_exception(exc)
    if isinstance(mapped, (ImapConnectionError, ImapTimeoutError)):
        raise mapped from exc
    log.debug("Не удалось применить RFC 7162, используем SEARCH (%s)", type(exc).__name__)


def _ranges(value):
    for part in value.split(","):
        if not re.fullmatch(r"[1-9][0-9]{0,9}(:[1-9][0-9]{0,9})?", part):
            raise ValueError("UID")
        pair = [int(x) for x in part.split(":")]
        if max(pair) > 0xffffffff:
            raise ValueError("UID")
        yield min(pair), max(pair)


def _unpack(value: str) -> list[int]:
    uids: list[int] = []
    for first, last in _ranges(value):
        if len(uids) + last - first + 1 > MAX_UIDS or (uids and first <= uids[-1]):
            raise ValueError("UID")
        uids.extend(range(first, last + 1))
    return uids


def _changes(conn, old, old_mod, old_next, info, changed):
    # IMAPClient.fetch фильтрует результат по заданным UID и не принимает «1:*».
    wire = conn.client._imap
    quick = conn._resync_mode == "QRESYNC"
    modifiers = f"(CHANGEDSINCE {old_mod}" + (" VANISHED)" if quick else ")")
    status, data = wire.uid("FETCH", "1:*", "(UID)", modifiers)
    if status != "OK":
        return None
    values = set(old)
    if quick:
        for line in wire.response("VANISHED")[1] or []:
            if line is None:
                continue
            if not line.startswith(b"(EARLIER) "):
                return None  # сообщения исчезли уже после EXAMINE
            # Не разворачиваем потенциально огромный диапазон удалённых UID.
            for first, last in _ranges(line[10:].decode("ascii")):
                values.difference_update(old[bisect_left(old, first):bisect_right(old, last)])
    for item in parse_fetch_response(data, uid_is_key=False).values():
        uid = item[b"UID"]
        if not 0 < uid < info["uidnext"] or (uid < old_next and uid not in values):
            return None
        if uid < old_next:
            changed.add(uid)
        values.add(uid)
    if len(values) != info["exists"]:
        return None  # в частности, CONDSTORE без VANISHED при удалениях
    if old_next < info["uidnext"]:
        tail = {int(u) for u in conn.client.search(["UID", f"{old_next}:*"]) if int(u) >= old_next}
        if tail != {uid for uid in values if uid >= old_next}:
            return None
    return sorted(values)


def _reuse(conn, data, info, now, changed):
    if (data["validity"] != info["uidvalidity"] or data["next"] > info["uidnext"]
            or data["mod"] > info["highestmodseq"] or not 0 <= now - data["full"] < FULL_AFTER):
        return None
    old = _unpack(data["uids"])
    if len(old) != data["count"] or old[-1] >= data["next"]:
        return None
    if data["mod"] == info["highestmodseq"]:
        if data["next"] == info["uidnext"] and len(old) == info["exists"]:
            return old
        return None
    return _changes(conn, old, int(data["mod"]), int(data["next"]), info, changed)


def full_search(conn, folder, info):
    """Только проверенный набор UID можно использовать для отметок об удалении."""
    for attempt in range(2):
        if attempt:
            fresh = conn.select(folder, readonly=True)
            if fresh["uidvalidity"] != info["uidvalidity"]:
                raise ImapProtocolError("UIDVALIDITY изменилась во время поиска. Повторите копирование.")
            info.clear()
            info.update(fresh)
        values = conn.search_uids(info)
        # Письмо могло поступить или исчезнуть между EXAMINE и SEARCH.
        limit = info.get("uidnext") or 2**32
        if (len(values) == info["exists"] and 0 < limit <= 2**32
                and all(type(uid) is int and 0 < uid < limit for uid in values)
                and len(set(values)) == len(values)):
            return values
    raise ImapProtocolError("Повторный SEARCH не согласуется с EXAMINE. "
                            f"В папке {info['exists']} писем, получено {len(values)} UID. "
                            "Состояние папки сохранено без изменений.")


def _cacheable(info):
    return (info.get("highestmodseq", 0) > 0 and info["uidvalidity"] > 0
            and info["uidnext"] > 1 and 0 < info["exists"] <= MAX_UIDS)


def search(db, conn, acc, folder, info, state, *, sync_flags=None):
    if not (getattr(conn, "_resync_mode", "") and _cacheable(info)
            and hasattr(db, "get_meta") and hasattr(db, "set_imap_cache")):
        values = full_search(conn, folder, info)
        if sync_flags:
            sync_flags(values)
        return values
    source = json.dumps([acc.host, acc.port, acc.username, acc.server_id, folder])
    key = f"resync1:{acc.id}:" + hashlib.sha256(source.encode()).hexdigest()
    raw = db.get_meta(key) if state else None
    now = time.time()
    full, values = now, None
    changed: set[int] = set()
    flags_ok = False
    if raw:
        try:
            data = json.loads(raw)
            values = _reuse(conn, data, info, now, changed)
            if values is not None:
                flags_ok = data.get("flags") is True
                if data["mod"] == info["highestmodseq"] and flags_ok == bool(sync_flags):
                    return values
                full = data["full"]
        except _FALLBACK as exc:
            _fallback(exc)
    if values is None:
        values = full_search(conn, folder, info)
    # После пропущенного FETCH FLAGS перечитываем их целиком, даже при том же MODSEQ.
    synced = bool(sync_flags and sync_flags(sorted(changed) if flags_ok else values))
    if _cacheable(info):
        db.set_imap_cache(acc, key, json.dumps({
            "validity": info["uidvalidity"], "mod": info["highestmodseq"], "next": info["uidnext"],
            "count": info["exists"], "full": full, "uids": uid_set(values), "flags": synced,
        }))
    return values


def refresh_flags(db, conn, account, folder, validity, uids, check_cancel=None):
    """Сверить метаданные известных UID, не запрашивая ни одного тела письма."""
    changed, complete = 0, True
    for start in range(0, len(uids), 500):
        if check_cancel:
            check_cancel()
        part = uids[start:start + 500]
        rows = db.query("SELECT id,uid,flags FROM messages WHERE account_id=? AND folder=? AND uidvalidity=? "
                        f"AND uid IN ({','.join('?' * len(part))}) ORDER BY uid",
                        (account.id, folder, validity, *part))
        if not rows:  # Возможны вычищенные по сроку UID.
            continue
        try:
            data = conn.client.fetch([row["uid"] for row in rows], [b"FLAGS"]) or {}
        except Exception as exc:  # noqa: BLE001 — перевод ошибок транспорта
            mapped = _map_exception(exc)
            if isinstance(mapped, (ImapConnectionError, ImapTimeoutError)):
                raise mapped from exc
            return changed, False
        updates = []
        for row in rows:
            flags = (data.get(row["uid"]) or {}).get(b"FLAGS")
            if not isinstance(flags, (tuple, list, set)):
                complete = False
                continue
            decoded = [f.decode("latin-1") if isinstance(f, bytes) else str(f) for f in flags]
            values = [f for f in decoded if f and f != "\\Recent"]
            old = row["flags"] or ""
            if set(values) != set(filter(None, old.split(","))):
                updates.append((",".join(values), row["id"], account.id, folder, validity, row["uid"], old))
        if updates:
            # Если пользователь изменил флаг из интерфейса во время FETCH, его правка новее.
            with db._backup_write(account.id, account) as tx:
                cur = tx.executemany("UPDATE messages SET flags=? WHERE id=? AND account_id=? AND folder=? "
                                     "AND uidvalidity=? AND uid=? AND COALESCE(flags,'')=?", updates)
                changed += max(cur.rowcount, 0)
                complete = complete and cur.rowcount == len(updates)
    return changed, complete


def mark_present(db, account, folder, validity, server):
    """Вновь найденные после сбоя поиска или перепривязки письма видны в интерфейсе."""
    params = (account.id, folder, validity)
    present = [r[0] for r in db.query("SELECT uid FROM messages WHERE account_id=? AND folder=? "
                                     "AND uidvalidity=? AND gone=1", params) if r[0] in server]
    if present:
        with db._backup_write(account.id, account) as tx:
            for start in range(0, len(present), 500):
                part = present[start:start + 500]
                tx.execute("UPDATE messages SET gone=0 WHERE account_id=? AND folder=? AND uidvalidity=? "
                           f"AND uid IN ({','.join('?' * len(part))})", (*params, *part))
