"""Сверка и дозапись цепочки аудита в выделенное хранилище S3 Object Lock."""
from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import load_config
from .database import Database, audit_kid, audit_sign
from .errors import ValidationError
from .key_backup import _read
from .native.archive import digest, encode
from .native.transport import require, xml
from .replica.s3 import S3Client, S3Config, _md5_b64
from .security import SecretBox
from .storage.crypto import StorageCipher

_BATCH = 250
_MAX_SIZE = 4 * 1024 * 1024
_FIELDS = ("id", "ts", "user", "action", "detail", "prev_hash", "hash", "kid")
_META = "audit-worm-v1"
_LOCK = "x-amz-object-lock-"
_VERSION = "x-amz-version-id"
_CHANGED = "Состав версий в S3 изменился. Повторите сверку."
_BROKEN = "Обнаружен разрыв, подмена или неизвестный ключ в цепочке аудита."


def _versions(client, prefix):
    """ListObjects скрывает предыдущие версии и маркеры удаления."""
    query = {"versions": "", "prefix": prefix, "max-keys": "1000"}
    seen = set()
    versions: dict[str, tuple[str, int]] = {}
    while True:
        _, _, data = client._call("GET", query=query, bucket_level=True, ok=(200,))
        root = xml(data)
        for node in root.iter():
            node.tag = node.tag.rsplit("}", 1)[-1]
        require(root.tag == "ListVersionsResult" and root.findtext("Prefix") == prefix
                and root.find("DeleteMarker") is None and root.find("CommonPrefixes") is None,
                "S3 вернул маркер удаления или некорректный список версий.")
        for item in root.findall("Version"):
            name = item.findtext("Key", "")
            version = item.findtext("VersionId", "")
            size = int(item.findtext("Size", "0"))
            require(re.fullmatch(re.escape(prefix) + r"[0-9]{20}\.block", name)
                    and version not in ("", "null") and name not in versions
                    and item.findtext("IsLatest") == "true" and 0 < size <= _MAX_SIZE,
                    "Обнаружена посторонняя, лишняя или неподтверждённая версия блока аудита.")
            versions[name] = (version, size)
        more = root.findtext("IsTruncated")
        require(more in ("true", "false"), _CHANGED)
        if more == "false":
            return versions
        key, ver = root.findtext("NextKeyMarker"), root.findtext("NextVersionIdMarker")
        require(key and ver and (key, ver) not in seen, "Сбой постраничного чтения версий S3.")
        seen.add((key, ver))
        query = {**query, "key-marker": key, "version-id-marker": ver}


def _date(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(parsed.tzinfo is not None, "Для срока хранения нужен часовой пояс.")
    return parsed


def _read_version(client, name, version, size):
    query = {"versionId": version}
    _, info, _ = client._call("HEAD", name, query=query, ok=(200,))
    require(info.get(_VERSION) == version and int(info.get("content-length", "-1")) == size, _CHANGED)
    require(info.get(_LOCK + "mode") == "COMPLIANCE" and info.get(_LOCK + "retain-until-date"),
            "S3 не подтвердил режим COMPLIANCE и срок защиты конкретной версии.")
    expires = _date(info[_LOCK + "retain-until-date"])
    require(expires > datetime.now(timezone.utc), "Защита версии аудита истекла.")
    _, headers, raw = client._call("GET", name, query=query, ok=(200,))
    require(headers.get(_VERSION) == version and len(raw) == size, _CHANGED)
    return raw, expires


def _put(client, name, raw, expires):
    headers = {"if-none-match": "*", "content-md5": _md5_b64(raw), _LOCK + "mode": "COMPLIANCE",
               _LOCK + "retain-until-date": expires.isoformat().replace("+00:00", "Z")}
    _, info, _ = client._call("PUT", name, body=raw, extra_signed=headers, ok=(200,))
    version = info.get(_VERSION)
    require(version and version != "null", "S3 не подтвердил версию новой записи.")
    actual, until = _read_version(client, name, version, len(raw))
    require(actual == raw and until >= expires, "Расхождение содержимого или срока защиты после записи в S3.")
    return version, len(raw)


def _extend(client, name, version, size, sha, until):
    stamp = until.isoformat().replace("+00:00", "Z")
    body = ('<Retention xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f'<Mode>COMPLIANCE</Mode><RetainUntilDate>{stamp}</RetainUntilDate></Retention>').encode()
    client._call("PUT", name, query={"retention": "", "versionId": version}, body=body,
                 extra_signed={"content-md5": _md5_b64(body)})
    raw, expires = _read_version(client, name, version, size)
    require(expires >= until and digest(raw) == sha, "S3 не подтвердил продление защиты версии.")


def _rows(db, first, last):
    data = db.query("SELECT " + ", ".join(_FIELDS) + " FROM audit WHERE id BETWEEN ? AND ? ORDER BY id",
                    (first, last))
    return [{field: row[field] for field in _FIELDS} for row in data]


def _check_rows(rows, key, start, prev):
    require(isinstance(rows, list) and 0 < len(rows) <= _BATCH, _BROKEN)
    kid = audit_kid(key)
    for n, row in enumerate(rows, start):
        require(set(row) == set(_FIELDS) and row["id"] == n and row["prev_hash"] == prev and row["kid"] == kid,
                _BROKEN)
        signature = audit_sign(key, prev, row["ts"], row["user"], row["action"], row["detail"])
        require(hmac.compare_digest(signature, row["hash"]), _BROKEN)
        prev = signature
    return prev


def _pin(box, prefix, head):
    signature = hmac.digest(box.derive(_META + ":pin"), encode([prefix, head]), "sha256").hex()
    return head + "." + signature


def run(db, box, client, prefix, *, sync=False, apply=False, initialize=False, days=365, anchor="", renew=False):
    """Сравнить каждый доступный оригинал с внешней копией вплоть до фиксированного ID."""
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", prefix), "Укажите имя потока аудита.")
    require(client.https and client.cfg.verify_ssl, "Для аудита нужен HTTPS с проверкой сертификата.")
    require(not anchor or re.fullmatch("[a-f0-9]{64}", anchor), "Неверный SHA-256 контрольного блока.")
    require(db is not None or anchor, "Для независимой проверки укажите ранее сохранённый --anchor.")
    require(1 <= days <= 36500 and (not apply or sync) and (not initialize or sync) and (not renew or sync)
            and (not sync or db is not None), "Проверьте параметры записи и срок хранения.")
    base = "mailarchiver-audit-v1/" + prefix + "/"
    cipher = StorageCipher(box.derive(_META + ":" + prefix))
    last, purged = 0, 0
    marker = None
    if db is not None:
        status = db.verify_audit()
        require(status["ok"] and not status["legacy"] and not status["other_key"], _BROKEN)
        purged = status["purged_upto"]
        last = max(status["head_id"], purged)
        marker = db.get_meta(_META)
    versions = _versions(client, base)
    require(versions or (initialize and not marker and not anchor and last > 0),
            "Нет внешних блоков аудита. Для первого заполнения проверьте хранилище и укажите --initialize.")
    first, prev, head = 1, "", ""
    pinned = not marker
    found = not anchor
    earliest: datetime | None = None
    until = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=days, seconds=1)
    extensions = []
    for name, (version, size) in sorted(versions.items()):
        require(name == f"{base}{first:020d}.block", _BROKEN)
        raw, expires = _read_version(client, name, version, size)
        block = json.loads(cipher.decrypt(raw))
        require(block["format"] == 1 and block["stream"] == prefix and block["previous"] == head, _BROKEN)
        require(_date(block["retain_until"]) <= expires, "Срок хранения короче записанного в блоке аудита.")
        rows = block["rows"]
        prev = _check_rows(rows, box.audit_key, first, prev)
        end = first + len(rows) - 1
        if db is not None and end > purged:
            lo = max(purged + 1, first)
            require(rows[lo-first:] == _rows(db, lo, end), "Внешний аудит отличается от локального журнала.")
        first, head = end + 1, digest(raw)
        if renew and expires < until:
            extensions.append((name, version, size, head))
        earliest = expires if earliest is None else min(earliest, expires)
        pinned = pinned or marker == _pin(box, prefix, head)
        found = found or anchor == head
    require(pinned and found, "В хранилище нет подтверждённого ранее блока аудита.")
    require(db is None or purged <= first - 1 <= last, "Недостающие записи уже удалены из локального журнала.")
    # Проверяем весь остаток до первой необратимой операции, включая пропуск
    # номера при правильной подписи соседних записей.
    signature = prev
    for start in range(first, last + 1, _BATCH):
        end = min(last, start + _BATCH - 1)
        rows = _rows(db, start, end)
        require(len(rows) == end - start + 1, _BROKEN)
        signature = _check_rows(rows, box.audit_key, start, signature)
    uploaded = 0
    if sync and apply:
        for record in extensions:
            _extend(client, *record, until)
        if extensions:
            earliest = until
        while first <= last:
            end = min(last, first + _BATCH - 1)
            rows = _rows(db, first, end)
            require(len(rows) == end - first + 1, _BROKEN)
            prev = _check_rows(rows, box.audit_key, first, prev)
            expires = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=days, seconds=1)
            data = {"format": 1, "stream": prefix, "previous": head,
                    "retain_until": expires.isoformat(), "rows": rows}
            raw = cipher.encrypt(encode(data))
            require(len(raw) <= _MAX_SIZE, "Превышен размер блока аудита.")
            name = f"{base}{first:020d}.block"
            versions[name] = _put(client, name, raw, expires)
            earliest = expires if earliest is None else min(earliest, expires)
            first, head = end + 1, digest(raw)
            uploaded += len(rows)
    require(versions == _versions(client, base), _CHANGED)
    if sync and apply:
        require(db.get_meta(_META) == marker, "Другой процесс успел подтвердить аудит.")
        db.set_meta(_META, _pin(box, prefix, head))
    pending = last - first + 1 if db is not None else 0
    return {"ok": pending == 0, "verified": first - 1, "blocks": len(versions), "pending": pending,
            "uploaded": uploaded, "head": head, "remote_only": db is None, "dry_run": not apply,
            "renewals": len(extensions),
            "earliest_expiry": earliest.isoformat() if earliest else None}


def _client():
    def env(name):
        return os.environ.get("MA_AUDIT_S3_" + name, "").strip()

    return S3Client(S3Config(endpoint=env("ENDPOINT"), bucket=env("BUCKET"), region=env("REGION") or "us-east-1",
                             access_key=env("ACCESS_KEY"), secret_key=env("SECRET_KEY"), verify_ssl=True))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Внешняя проверка аудита MailArchiver в S3 Object Lock.")
    parser.add_argument("action", choices=["verify", "sync"])
    parser.add_argument("--config")
    parser.add_argument("--prefix", required=True, help="Уникальное имя потока аудита")
    parser.add_argument("--days", type=int, default=365, help="Срок COMPLIANCE новых блоков в днях")
    parser.add_argument("--initialize", action="store_true", help="Первичное заполнение пустого потока")
    parser.add_argument("--renew", action="store_true", help="Продлить защиту старых блоков до --days от сегодня")
    parser.add_argument("--anchor", default="", help="SHA-256 ранее подтверждённого блока")
    parser.add_argument("--remote-only", action="store_true", help="Проверить только S3, без подключения к БД")
    parser.add_argument("--apply", action="store_true", help="Записать отсутствующие блоки")
    args = parser.parse_args(argv)
    db = client = None
    try:
        cfg = load_config(args.config, create_dirs=False)
        secret = _read(cfg.secret_key_path, 4096).strip()
        require(len(secret) >= 32)
        box = SecretBox(secret)
        if not args.remote_only:
            require(cfg.db_url or Path(cfg.db_path).is_file(), "Не найден журнал аудита.")
            db = Database(cfg.db_target, box)
        client = _client()
        result = run(db, box, client, args.prefix, sync=args.action == "sync", apply=args.apply,
                     days=args.days, initialize=args.initialize, anchor=args.anchor, renew=args.renew)
        print(json.dumps(result))
        return 0 if result["ok"] else 2
    except Exception as exc:  # noqa: BLE001 — ответы S3 могут содержать закрытые данные.
        print(json.dumps({"error": exc.message if isinstance(exc, ValidationError) else type(exc).__name__},
                         ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        if db:
            db.close_all()
        if client:
            client.close()


if __name__ == "__main__":
    raise SystemExit(main())
