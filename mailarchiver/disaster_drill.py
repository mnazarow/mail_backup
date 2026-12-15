"""Автономное учение с открытием и удалением восстановленной установки SQLite."""
from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import disaster, key_backup
from .config import load_config
from .errors import StorageError, ValidationError
from .replica import snapshots
from .service import Services
from .util import utcnow_iso


def _guard(cfg, destination, db=None):
    if cfg.db_url or cfg.db_path != str(destination / "mailarchiver.db"):
        raise StorageError("Учение допускает только локальную базу восстановленного экземпляра.")
    for key, expected in disaster._safe_settings(cfg.data, destination).items():
        section, option = key.split(".")
        value = cfg.get(section, option)
        if (type(value) is not type(expected) or value != expected
                or (db is not None and db.query_one("SELECT 1 FROM settings WHERE key=?", (key,)))):
            raise StorageError("Обнаружено небезопасное значение настроек восстановленной службы.")
    if db is not None:
        for table in ("sessions", "api_tokens", "access_grants", "action_requests", "retention_batches"):
            if db.scalar(f"SELECT COUNT(*) FROM {table}"):
                raise StorageError("Не очищено состояние исходного сервера.")
        if db.active_jobs() or db.scalar("SELECT COUNT(*) FROM webmail_drafts WHERE status IN ('scheduled','sending')"):
            raise StorageError("Остались незавершённые задания или отправки.")


def _reopen(destination, expected):
    cfg = load_config(str(destination / "config.yaml"), create_dirs=False)
    _guard(cfg, destination)
    if not Path(cfg.db_path).is_file() or not Path(cfg.secret_key_path).is_file():
        raise StorageError("Не найдены файлы восстановленной установки.")
    svc = Services(cfg)
    try:
        _guard(cfg, destination, svc.db)
        # Открываем обычным путём без start(), HTTP, очереди и планировщика.
        svc.setup()
        _guard(cfg, destination, svc.db)
        svc._apply_encryption(strict=True)
        if svc.db.scalar("PRAGMA quick_check") != "ok" or svc.db.query_one("PRAGMA foreign_key_check"):
            raise StorageError("Ошибка проверки SQLite.")
        verified = disaster._verify(svc.db, svc.store, destination)
        if any(expected[key] != value for key, value in verified.items()):
            raise StorageError("Состав данных после повторного открытия изменился.")
    finally:
        svc.db.close_all()


def _scratch(name):
    path = Path(name)
    if path.is_symlink() or not path.is_dir() or any(path.iterdir()):
        raise ValidationError("Нужен пустой отдельный каталог.")
    if os.name == "posix" and (path.stat().st_mode & 0o077 or path.stat().st_uid != os.geteuid()):
        raise ValidationError("Учение требует собственного каталога с правами 0700.")
    path = path.resolve()
    if any((p / "mailarchiver.db").exists() or (p / "secret.key").exists() for p in path.parents):
        raise ValidationError("Учение нельзя проводить внутри архива.")
    return path


def run(args):
    start = time.monotonic()
    status = {"ok": False, "started_at": utcnow_iso(), "stage": "preflight"}
    try:
        if (os.environ.get("MA_TEST_PG") or os.environ.get("MAILARCHIVER_DATABASE_URL")
                or any(v is not None and v <= 0 for v in (args.max_seconds, args.max_age_hours))):
            raise ValidationError("Проверьте переменные PostgreSQL и положительные значения порогов.")
        scratch = _scratch(args.scratch)
        status["stage"] = "restore"
        with tempfile.TemporaryDirectory(dir=scratch, prefix="isolated-") as area:
            destination = Path(area) / "archive"
            result = disaster.recover(args.package, args.keys, key_backup._password(args.password_file),
                                      destination, apply=True)
            for key in ("package", "messages", "native_snapshots", "draft_attachments", "draft_references"):
                status[key] = result[key]
            status["stage"] = "reopen"
            _reopen(destination, result)
            status["stage"] = "cleanup"
        status["stage"] = "targets"
        match = snapshots._NAME_RE.fullmatch(result["snapshot"])
        if not match:
            raise StorageError("Некорректная дата снимка.")
        stamp = match[1]
        created = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - created).total_seconds()
        status.update(isolated=True, snapshot_at=created.isoformat(), age_seconds=int(age))
        violations = []
        if args.expect_package is not None and args.expect_package != result["package"]:
            violations.append("package")
        if age < -60 or (args.max_age_hours and age > args.max_age_hours * 3600):
            violations.append("age")
        if args.max_seconds and time.monotonic() - start > args.max_seconds:
            violations.append("duration")
        status.update(ok=not violations, violations=violations, stage="complete")
    except (Exception, KeyboardInterrupt) as exc:
        # В планировщик не должны попадать пути, адреса и сообщения провайдеров.
        status["error"] = type(exc).__name__
    status.update(seconds=round(time.monotonic() - start, 3), finished_at=utcnow_iso())
    print(json.dumps(status))
    return 0 if status["ok"] else 1
