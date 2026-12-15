"""Планировщик порций IMAP для независимых установок, каждая со своей БД и очередью."""
from __future__ import annotations

import argparse
import hmac
import json
import sys
import time
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from ..config import load_config
from ..errors import ValidationError
from ..models import AuthType, JobType
from ..replica.history import store_lock
from ..service import Services
from .archive import digest, encode
from .transport import require


def _owner(domain, workers):
    """Rendezvous hashing. При добавлении узла переходы возможны только на него."""
    return max(range(1, workers+1), key=lambda i: digest(encode(["imap-owner-v1", domain, i])))


def _mailbox(row):
    user = unicodedata.normalize("NFC", row["username"].strip().casefold())
    name, separator, domain = user.rpartition("@")
    if not separator:
        name, domain = user, row["host"].strip().casefold()
    require(name and domain and not any(c.isspace() for c in user) and "@" not in name,
            f"Некорректный логин ящика №{row['id']}.")
    domain = domain.rstrip(".").encode("idna").decode("ascii").lower()
    require(domain and not any(c.isspace() for c in domain))
    return name, domain


def _seconds(value):
    if not value:
        return 0.0
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _signature(svc, stamp, plan):
    key = svc.secret_box.derive("imap-distribute-v1")
    return f"{stamp}." + hmac.digest(key, encode([stamp, plan]), "sha256").hex()


def _plan(svc, worker, workers, per_domain, minutes):
    db = svc.db
    jobs = db.active_jobs()
    busy = {j["account_id"] for j in jobs}
    limit = svc.queue.max_workers()
    # Задания без ящика могут сами обойти несколько доменов.
    blocked = []
    if None in busy:
        blocked.append("global_job")
    if svc.rt("scheduler", "enabled"):
        blocked.append("scheduler")
    reservations: Counter[str] = Counter()
    accounts = db.query("SELECT id, username, host, port, server_id, security, auth_type, enabled, "
                        "last_backup_at, dismissed_at FROM accounts ORDER BY id")
    ids = {a["id"] for a in accounts}
    if any(i is not None and i not in ids for i in busy):
        blocked.append("unknown_active_account")
    recent = {r["account_id"]: r["stamp"] for r in db.query(
        "SELECT account_id, MAX(created_at) AS stamp FROM jobs WHERE type=? GROUP BY account_id",
        (JobType.BACKUP,))}
    domain_owners: dict[str, int] = {}
    identities: dict[tuple[str, str], int] = {}
    options = []
    assigned = []
    cutoff = time.time() - minutes*60
    for row in accounts:
        aid = row["id"]
        eligible = row["enabled"] and not row["dismissed_at"] and row["auth_type"] != AuthType.AXIGEN_FTP
        if not eligible and aid not in busy:
            continue
        login, domain = _mailbox(row)
        owner = domain_owners.get(domain)
        if owner is None:
            owner = domain_owners[domain] = _owner(domain, workers)
        if aid in busy:
            reservations[domain] += 1
            if owner != worker:
                blocked.append("misplaced_active_account")
        if not eligible:
            continue
        key = login, domain
        require(key not in identities, f"Повторный логин у ящиков №{identities.get(key)} и №{aid}.")
        identities[key] = aid
        assigned.append({"account": aid, "domain": domain, "owner": owner})
        if owner == worker and aid not in busy:
            last = max(_seconds(recent.get(aid)), _seconds(row["last_backup_at"]))
            if last <= cutoff:
                options.append((last, domain, login, aid))
    selected: list[int] = []
    for _, domain, _, aid in sorted(options):
        if len(selected) + len(jobs) >= limit:
            break
        if reservations[domain] >= per_domain:
            continue
        reservations[domain] += 1
        selected.append(aid)
    report = {"worker": worker, "workers": workers, "per_domain": per_domain, "minimum_minutes": minutes,
              "parallel": limit, "assigned": assigned, "selected": selected, "active": len(jobs),
              "blocked": sorted(set(blocked))}
    # Привязать подтверждение к локальным ID, хостам и владельцам, не выводя адреса в отчёт.
    return report, digest(encode([report, [dict(row) for row in accounts]]))


def distribute(svc, *, worker, workers, per_domain=1, minutes=60, apply=False, confirm=""):
    require(1 <= worker <= workers <= 256 and 1 <= per_domain <= 16 and 1 <= minutes <= 525600,
            "Проверьте номер узла, размер группы, лимит домена и интервал повторения.")
    if not apply:
        report, fingerprint = _plan(svc, worker, workers, per_domain, minutes)
        return {**report, "dry_run": True, "confirm": _signature(svc, int(time.time()), fingerprint)}
    # Блокировка охватывает расчёт и постановку. В сеть здесь никто не обращается.
    with store_lock(svc.cfg.data_dir, exclusive=True), svc.db.transaction() as db:
        report, fingerprint = _plan(svc, worker, workers, per_domain, minutes)
        require(not report["blocked"], "Запуск заблокирован. Проверьте blocked в расчёте.")
        stamp = confirm.partition(".")[0]
        require(confirm.isascii() and stamp.isdecimal() and len(stamp) <= 12
                and 0 <= time.time()-int(stamp) <= 300
                and hmac.compare_digest(confirm, _signature(svc, int(stamp), fingerprint)),
                "Изменилось распределение или расчёт устарел. Обновите расчёт.")
        jobs = [svc.db.enqueue_job(JobType.BACKUP, aid, {}, created_by="distribute", conn=db)
                for aid in report["selected"]]
    if jobs:
        svc.db.add_audit("system", "imap_distribute", f"{worker}/{workers} {jobs}")
    return {**report, "dry_run": False, "jobs": jobs}


def main(argv=None):
    cli = argparse.ArgumentParser(description="Распределение доменов между независимыми архивами")
    cli.add_argument("--config")
    cli.add_argument("--worker", type=int, required=True, help="Номер локальной установки от 1")
    cli.add_argument("--workers", type=int, required=True, help="Общее число установок")
    cli.add_argument("--per-domain", type=int, default=1, help="Не более указанного числа ящиков домена")
    cli.add_argument("--minutes", type=int, default=60, help="Интервал между попытками копирования")
    cli.add_argument("--apply", action="store_true", help="Поставить задания в очередь этой установки")
    cli.add_argument("--confirm", default="", help="Подтверждение из предварительного расчёта")
    args = cli.parse_args(argv)
    try:
        cfg = load_config(args.config, create_dirs=False)
        require(Path(cfg.secret_key_path).is_file() and (cfg.db_url or Path(cfg.db_path).is_file()),
                "Нужна существующая установка с ключом и базой.")
        svc = Services(cfg)
        try:
            result = distribute(svc, worker=args.worker, workers=args.workers, per_domain=args.per_domain,
                                minutes=args.minutes, apply=args.apply, confirm=args.confirm)
        finally:
            svc.db.close_all()
        print(json.dumps(result, ensure_ascii=False))
        return 2 if result["blocked"] else 0
    except Exception as exc:  # noqa: BLE001 — не печатаем секреты подключения
        print(exc.message if isinstance(exc, ValidationError) else type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
