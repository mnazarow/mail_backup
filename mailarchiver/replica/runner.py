"""
Копия архива вне сервера: что и как синхронизируется.

В копию попадают:
  * ``mailboxes/`` — файлы писем всех ящиков (как лежат в каталоге данных:
    открытые, сжатые или зашифрованные). Карантинные каталоги прежних копий
    (``account_N_old_…``) не копируются;
  * ``db/`` — последние снимки базы (``replica.db_snapshot_keep``);
  * ``README-MailArchiver.txt`` — как восстановиться из этой копии;
  * ``.mailarchiver-replica`` — метка «это копия именно этого архива».

Ключи (``secret.key``, ключ шифрования писем) в копию НЕ попадают: иначе
укравший копию получил бы и замок, и ключ. Их нужно хранить отдельно.

Как понимаем, что уже скопировано. Для сетевой папки и S3 служба ведёт
таблицу ``replica_files`` (путь, размер, время изменения): каждый прогон
обходит локальные файлы и отправляет только новые и изменённые, а удалённые
локально — удаляет и в копии. По расписанию, при смене места и набора
снимков делается полная сверка SHA-256, включая письма прежних поколений.
Для rsync во время полной сверки письма дополнительно читаются с цели.

Защита от «разрушительной синхронизации»: если прогон собирается удалить в
копии больше ``replica.max_delete_percent`` % файлов (например, отвалился диск с
почтой и локально «всё пропало»), удаление не выполняется, а администратор
получает предупреждение и кнопку «Разрешить удаление».
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import stat
import tempfile
import uuid
import zlib
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple, TypedDict

from ..errors import JobCancelled, MailArchiverError, ReplicaError, StorageError
from ..logging_setup import get_logger
from ..util import human_size
from ..version import __version__
from . import generation, history, integrity, snapshots

#: Снимок базы, снятый не раньше этого (секунды), повторно не снимается — например, ежедневный из обслуживания.
SNAPSHOT_MAX_AGE_S = 600
from .s3 import S3Config
from .targets import (README_NAME, DirTarget, ReplicaTarget, RsyncTarget, S3Target,
                      parse_rsync_stats)

log = get_logger("replica")

ACCOUNT_DIR_RE = re.compile(r"^account_\d+$")
QUARANTINE_DIR_RE = re.compile(r"^(account_\d+)_old_")
DB_GROUP = "db"
#: Копии настроек с паролем (1.27.0) — в копии вне сервера папка settings/.
SETTINGS_GROUP = "settings"
KNOWN_HOSTS_NAME = "replica_known_hosts"
SSH_KEY_NAME = "replica_ssh_key"
#: Сколько ошибок подробно показывать в журнале задания.
MAX_ERROR_EVENTS = 20

_META_STATUS = "replica_last_run"
_META_OK = "replica_last_ok"
_META_VERIFY = "replica_last_verify"
_META_PENDING = "replica_verify_pending"
_META_GENERATIONS = "replica_verified_snapshots"
_META_MARKER = "replica_marker_id"
_META_TARGET = "replica_target_fp"
#: Отпечаток места, где метка этого архива уже была (записана или найдена).
#: Если на таком месте метка пропала — это отключившийся диск (пустая точка
#: монтирования) или удалённая копия, а не новое место: сами метку не пишем.
_META_CONFIRMED = "replica_marker_fp"


# ---------------------------------------------------------------------------
#  Настройки и цель
# ---------------------------------------------------------------------------
def settings(svc) -> Dict:
    keys = ("enabled", "target", "cron", "include_db", "db_snapshot_keep", "mirror_deletions",
            "max_delete_percent", "parallel", "verify_every_days", "timeout_s", "dir_path",
            "rsync_dest", "ssh_port", "ssh_key_file", "bwlimit_kbps", "s3_endpoint", "s3_region",
            "s3_bucket", "s3_prefix", "s3_access_key", "s3_secret_key", "s3_path_style",
            "s3_storage_class", "s3_verify_ssl")
    return {key: svc.rt("replica", key) for key in keys}


def fingerprint(cfg: Dict) -> str:
    """Отпечаток МЕСТА копии: сменилось место — прежние сведения о копии недействительны."""
    kind = cfg.get("target")
    if kind == "dir":
        where = os.path.normpath(str(cfg.get("dir_path") or ""))
    elif kind == "rsync":
        where = str(cfg.get("rsync_dest") or "").rstrip("/")
    else:
        where = "|".join(str(cfg.get(k) or "") for k in ("s3_endpoint", "s3_bucket", "s3_prefix"))
    return f"{kind}:{where}"


def known_hosts_path(svc) -> str:
    return os.path.join(svc.cfg.data_dir, KNOWN_HOSTS_NAME)


def default_ssh_key_path(svc) -> str:
    return os.path.join(svc.cfg.data_dir, SSH_KEY_NAME)


def build_target(svc, cfg: Optional[Dict] = None) -> ReplicaTarget:
    cfg = cfg or settings(svc)
    kind = str(cfg.get("target") or "dir")
    timeout = int(cfg.get("timeout_s") or 120)
    if kind == "dir":
        return DirTarget(str(cfg.get("dir_path") or ""))
    if kind == "rsync":
        key = str(cfg.get("ssh_key_file") or "").strip()
        if not key and os.path.exists(default_ssh_key_path(svc)):
            key = default_ssh_key_path(svc)
        return RsyncTarget(str(cfg.get("rsync_dest") or ""), ssh_port=int(cfg.get("ssh_port") or 22),
                           ssh_key_file=key, known_hosts=known_hosts_path(svc), timeout_s=timeout,
                           bwlimit_kbps=int(cfg.get("bwlimit_kbps") or 0),
                           local_ok=bool(getattr(svc, "replica_allow_local_rsync", False)))
    if kind == "s3":
        s3 = S3Config(endpoint=str(cfg.get("s3_endpoint") or ""), bucket=str(cfg.get("s3_bucket") or ""),
                      access_key=str(cfg.get("s3_access_key") or ""),
                      secret_key=str(cfg.get("s3_secret_key") or ""),
                      region=str(cfg.get("s3_region") or ""), path_style=bool(cfg.get("s3_path_style")),
                      verify_ssl=bool(cfg.get("s3_verify_ssl")), timeout=float(timeout),
                      storage_class=str(cfg.get("s3_storage_class") or "").strip())
        return S3Target(s3, str(cfg.get("s3_prefix") or ""))
    raise ReplicaError(f"Неизвестный вид копии: «{kind}».", hint="Выберите: папка, rsync или S3.")


def readme_text(svc) -> str:
    host = socket.gethostname()
    enc = bool(svc.store.encrypt)
    lines = [
        "Копия архива почты MailArchiver",
        "================================",
        "",
        f"Сервер: {host}. Копию обновляет служба MailArchiver {__version__}.",
        "",
        "Что здесь лежит:",
        "  mailboxes/  — файлы писем всех ящиков (account_N — номер ящика в MailArchiver).",
        "                Письма *.enc зашифрованы ключом шифрования копии." if enc else
        "  mailboxes/  — файлы писем всех ящиков (account_N — номер ящика в MailArchiver).",
        "  db/         — снимки базы MailArchiver (индекс писем, ящики, настройки).",
        "                Снимки *.enc зашифрованы тем же ключом, что и письма; *.sig —",
        "                подписи снимков (проверяются ключом secret.key при восстановлении).",
        "  settings/   — ежедневные копии настроек, зашифрованные паролем копий настроек",
        "                (их открывает пароль и без secret.key: mailarchiver settings-restore).",
        "",
        "Ключей здесь НЕТ — и это правильно. Для восстановления понадобятся:",
        "  * secret.key из каталога данных (им зашифрованы пароли ящиков);",
        "  * файл ключа шифрования писем, если шифрование включено.",
        "Храните их отдельно от этой копии.",
        "",
        "Как восстановить архив на новом сервере:",
        "  1. Установите MailArchiver (scripts/install.sh) и остановите службу:",
        "       sudo systemctl stop mailarchiver",
        "  2. Верните файлы писем. Из сетевой папки или S3 удобнее всего командой",
        "       sudo mailarchiver replica-pull --to /var/lib/mailarchiver",
        "     (она же восстанавливает исходные имена файлов — в сетевой папке «:» в",
        "     именах писем записан как %3A). Копию по SSH верните rsync-ом в",
        "     /var/lib/mailarchiver/mailboxes/.",
        "  3. Положите secret.key в каталог данных (и ключ шифрования — по пути из",
        "     настроек), проверьте: sudo mailarchiver storage-key",
        "  4. Верните базу из самого свежего снимка (подпись снимка проверяется",
        "     ключом secret.key — поэтому сначала шаг 3):",
        "       sudo mailarchiver restore-snapshot /var/lib/mailarchiver/snapshots/<снимок>",
        "  5. Запустите службу: sudo systemctl start mailarchiver",
        "",
        "Подробно — в документации: docs/ru/13-replica.md.",
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
#  Метка копии
# ---------------------------------------------------------------------------
def _new_marker(svc, marker_id: str) -> Dict:
    return {"app": "MailArchiver", "id": marker_id, "host": socket.gethostname(),
            "created_at": datetime.now(timezone.utc).isoformat(), "version": __version__}


def prepare_target(svc, *, force: bool = False) -> Dict:
    """«Подготовить место»: записать метку или принять найденную прежнюю копию."""
    cfg = settings(svc)
    target = build_target(svc, cfg)
    try:
        marker = target.read_marker()
        mine = svc.db.get_meta(_META_MARKER)
        if marker and marker.get("id"):
            if marker["id"] != mine:
                # Копия этого же архива, например после переноса сервера или
                # восстановления базы: принимаем её и при следующем прогоне сверяем.
                svc.db.set_meta(_META_MARKER, marker["id"])
                svc.db.replica_clear()
                svc.db.set_meta(_META_TARGET, fingerprint(cfg))
                svc.db.set_meta(_META_CONFIRMED, fingerprint(cfg))
                svc.db.set_meta(_META_VERIFY, "")
                return {"ok": True, "action": "adopted", "target": target.describe(),
                        "message": "Найдена прежняя копия архива — она принята. Следующий прогон "
                                   "сверит её с архивом и докопирует недостающее."}
            svc.db.set_meta(_META_CONFIRMED, fingerprint(cfg))
            return {"ok": True, "action": "already", "target": target.describe(),
                    "message": "Место уже подготовлено."}
        if not target.is_empty() and not force:
            return {"ok": False, "action": "not_empty", "target": target.describe(),
                    "message": "В этом месте уже есть файлы, а метки MailArchiver нет. Укажите пустую "
                               "папку (префикс) или подтвердите, что это место можно использовать."}
        marker_id = mine or uuid.uuid4().hex
        target.write_marker(_new_marker(svc, marker_id))
        svc.db.set_meta(_META_MARKER, marker_id)
        svc.db.set_meta(_META_TARGET, fingerprint(cfg))
        svc.db.set_meta(_META_CONFIRMED, fingerprint(cfg))
        svc.db.replica_clear()
        svc.db.set_meta(_META_VERIFY, "")
        return {"ok": True, "action": "created", "target": target.describe(),
                "message": "Место для копии подготовлено."}
    finally:
        target.close()


def check_target(svc) -> Dict:
    """Проверить место копии: доступ, запись, метка, свободное место. Не бросает исключений."""
    cfg = settings(svc)
    result: Dict = {"ok": False, "target": "", "kind": cfg.get("target"), "checks": [], "marker": "",
              "free_bytes": None, "error": None, "hint": None}

    def note(ok: bool, text: str) -> None:
        result["checks"].append({"ok": ok, "text": text})

    target = None
    try:
        target = build_target(svc, cfg)
        result["target"] = target.describe()
        if isinstance(target, RsyncTarget):
            RsyncTarget.require_tools(target.remote)
            note(True, "rsync и ssh установлены")
        if isinstance(target, S3Target):
            target.client.head_bucket()
            note(True, f"Бакет «{target.client.bucket}» доступен")
        marker = target.read_marker()
        mine = svc.db.get_meta(_META_MARKER)
        if marker is None:
            empty = target.is_empty()
            if svc.db.get_meta(_META_CONFIRMED) == fingerprint(cfg):
                result["marker"] = "lost"
                note(False, "Метка копии пропала, хотя копия здесь уже была: похоже, сетевая папка или диск "
                            "не подключены, либо копию удалили. Если место действительно новое — нажмите "
                            "«Подготовить место».")
            else:
                result["marker"] = "none_empty" if empty else "none_busy"
                note(True, "Связь есть. Место пустое — метка будет записана при первом прогоне."
                     if empty else "Связь есть, но в месте уже есть чужие файлы — нажмите «Подготовить место».")
        elif marker.get("id") and marker.get("id") == mine:
            result["marker"] = "mine"
            svc.db.set_meta(_META_CONFIRMED, fingerprint(cfg))
            note(True, "Связь есть, это копия этого архива.")
        elif marker.get("id"):
            result["marker"] = "other"
            note(False, f"Здесь копия другого архива (сервер {marker.get('host') or '?'}). Если это ваша "
                        f"прежняя копия — нажмите «Подготовить место», она будет принята.")
        else:
            result["marker"] = "broken"
            note(False, "Метка копии повреждена или чужая.")
        # Пробная запись и удаление — права на запись проверяются по-настоящему.
        if target.per_file:
            probe = f".probe-{uuid.uuid4().hex[:8]}"
            with tempfile.NamedTemporaryFile("wb", delete=False) as fh:
                fh.write(b"mailarchiver probe\n")
                local = fh.name
            try:
                target.put(probe, local)
                failed = target.delete([probe])
                note(not failed, "Запись и удаление работают" if not failed else "Файл записан, но не удаляется")
            finally:
                os.unlink(local)
        result["free_bytes"] = target.free_bytes()
        result["ok"] = all(c["ok"] for c in result["checks"])
    except MailArchiverError as exc:
        result["error"], result["hint"] = exc.message, exc.hint
        note(False, exc.message)
    except OSError as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        note(False, result["error"])
    finally:
        if target is not None:
            target.close()
    return result


def _last_run(raw):
    try:
        last = json.loads(raw) if raw else None
        if last is not None and not isinstance(last, dict):
            last = None
    except ValueError:
        last = None
    return last


def pending_deletion(db, token: str, *, consume=False) -> str:
    """Время подтверждённого плана. Один план может получить только один исполнитель."""
    raw = db.get_meta(_META_STATUS)
    last = _last_run(raw)
    if (not token or not last or last.get("deletion_token") != token or not last.get("started_at")
            or not last.get("deletions_blocked") or last.get("assurance_held")):
        return ""
    if consume:
        del last["deletion_token"]
        if not db.execute("UPDATE meta SET value=? WHERE key=? AND value=?",
                          (json.dumps(last, ensure_ascii=False), _META_STATUS, raw)).rowcount:
            return ""
    return last["started_at"]


def take_deletion_grant(db, job) -> str:
    """Убираем разрешение из сохранённого задания до первого сетевого действия."""
    raw = job["params"]
    params = json.loads(raw or "{}")
    if "allow_mass_delete" not in params and "deletion_token" not in params:
        return ""
    allowed = params.pop("allow_mass_delete", False)
    token = params.pop("deletion_token", "")
    updated = db.execute("UPDATE jobs SET params=? WHERE id=? AND params=?",
                         (json.dumps(params, ensure_ascii=False), job["id"], raw))
    return token if updated.rowcount and allowed is True and isinstance(token, str) else ""


def status(svc) -> Dict:
    """Состояние копии для интерфейса и мониторинга."""
    cfg = settings(svc)
    last = _last_run(svc.db.get_meta(_META_STATUS))
    snaps = snapshots.list_snapshots(svc.cfg)
    return {"enabled": bool(cfg.get("enabled")), "target": cfg.get("target"),
            "last_run": last, "last_ok": svc.db.get_meta(_META_OK) or "",
            "last_verify": svc.db.get_meta(_META_VERIFY) or "",
            "files_known": svc.db.replica_count(),
            "snapshots": [{k: s[k] for k in ("name", "size", "created_at", "encrypted", "signed")} for s in snaps],
            "ssh_public_key": _read_public_key(svc)}


def _read_public_key(svc) -> str:
    path = default_ssh_key_path(svc) + ".pub"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def generate_ssh_key(svc) -> str:
    """Создать ключ SSH для копии (ed25519, без пароля). Возвращает открытый ключ."""
    import shutil
    import subprocess
    if shutil.which("ssh-keygen") is None:
        raise ReplicaError("На сервере нет ssh-keygen.", hint="Установите: sudo apt install openssh-client.")
    path = default_ssh_key_path(svc)
    if os.path.exists(path):
        existing = _read_public_key(svc)
        if existing:
            return existing
        raise ReplicaError(f"Ключ {path} уже есть, но открытой части нет.",
                           hint=f"Восстановите {path}.pub или удалите ключ и создайте заново.")
    proc = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C",
                           f"mailarchiver@{socket.gethostname()}", "-f", path],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise ReplicaError(f"ssh-keygen не создал ключ: {proc.stderr.strip() or proc.stdout.strip()}")
    os.chmod(path, 0o600)
    return _read_public_key(svc)


# ---------------------------------------------------------------------------
#  Прогон
# ---------------------------------------------------------------------------
class _ReplicaStats(TypedDict, total=False):
    files_up: int
    bytes_up: int
    files_deleted: int
    files_total: int
    deletions_blocked: int
    deletion_token: str
    plan_changed: bool
    kept_remote: int
    live_repaired: int
    readback: int
    errors: int
    verified: bool
    snapshot: str
    assurance_held: int
    deletes_held: int
    deletes_held_accounts: int
    generation: str


class ReplicaRunner:
    def __init__(self, svc, ctx=None, *, allow_mass_delete: bool = False, force_verify: bool = False,
                 deletion_token: str = "") -> None:
        self.svc = svc
        self.db = svc.db
        self.ctx = ctx
        self.cfg = settings(svc)
        # Прямой вызов из Python может подтвердить последний план. Заданию
        # очереди всегда нужен явный идентификатор, полученный до постановки.
        if allow_mass_delete and ctx is None and not deletion_token:
            deletion_token = (_last_run(self.db.get_meta(_META_STATUS)) or {}).get("deletion_token", "")
        self._approval = deletion_token if allow_mass_delete else ""
        self._approved_at = ""
        self.force_verify = force_verify
        self.mail_root = svc.cfg.mail_root
        try:
            self.parallel = max(1, min(32, int(self.cfg.get("parallel") or 4)))
        except (TypeError, ValueError):
            self.parallel = 4
        self.mirror = bool(self.cfg.get("mirror_deletions"))
        self.include_db = bool(self.cfg.get("include_db"))
        self.snapshot_keep = int(self.cfg.get("db_snapshot_keep") or 0) if self.include_db else 0
        self._stale_copies: List[str] = []
        self._snapshots: List[Dict] = []
        self._inventory = generation.Inventory()
        self._can_repair = False
        try:
            self.max_delete_pct = max(0, min(100, int(self.cfg.get("max_delete_percent", 50))))
        except (TypeError, ValueError):
            self.max_delete_pct = 50
        self.stats: _ReplicaStats = {"files_up": 0, "bytes_up": 0, "files_deleted": 0, "errors": 0,
                      "deletions_blocked": 0, "kept_remote": 0, "files_total": 0, "verified": False,
                      "snapshot": "", "live_repaired": 0, "readback": 0}
        self._pending_deletes: List[Tuple[str, str]] = []   # (группа, путь)
        self._delete_counts: Counter[str] = Counter()
        self._error_events = 0
        self._started = datetime.now(timezone.utc)

    # -- служебное --------------------------------------------------------------
    def _event(self, level: str, text: str) -> None:
        if self.ctx is not None:
            self.ctx.event(level, text)
        else:
            getattr(log, "warning" if level in ("WARNING", "ERROR") else "info")(text)

    def _progress(self, cur: int, total: int, text: str) -> None:
        if self.ctx is not None:
            self.ctx.progress(cur, total, text)

    def _cancelled(self) -> bool:
        return self.ctx is not None and self.ctx.is_cancelled()

    def _check_cancel(self) -> None:
        if self._cancelled():
            raise JobCancelled((self.ctx.stop_reason() if self.ctx else "Отменено") +
                               ". Уже скопированное сохранено — следующий прогон продолжит.")

    def _require_stable(self) -> None:
        self._check_cancel()
        if self.db.scalar("SELECT 1 FROM retention_batches LIMIT 1"):
            raise ReplicaError("Идёт очистка архива. Публикация копии и удаление отложены.", retryable=True)

    def _require_target(self, target):
        self._require_stable()
        marker = target.read_marker()
        if not marker or marker.get("id") != self.db.get_meta(_META_MARKER):
            raise ReplicaError("Во время копирования изменилась метка места. Удаление отменено.")

    def _rotation_held(self, rsync=None):
        # Снимок БД общий для всех ящиков. Удаление любой его части затронет
        # в том числе ящики, чья сверка сейчас запрещает очистку.
        if not self.db.scalar("SELECT 1 FROM assurance_gate LIMIT 1"):
            return False
        if rsync:
            preview = self._rsync(*rsync, delete=True, dry_run=True)
            if not any(line.startswith("*deleting ") for line in preview.splitlines()):
                return False
        self.stats["assurance_held"] = 1
        self._error("Сверка ящика заблокировала удаление прежних снимков на цели.")
        return True

    def _error(self, text: str) -> None:
        self.stats["errors"] += 1
        if self._error_events < MAX_ERROR_EVENTS:
            self._event("WARNING", text)
        elif self._error_events == MAX_ERROR_EVENTS:
            self._event("WARNING", "Ошибок больше — дальше они только подсчитываются.")
        self._error_events += 1

    # -- метка и место --------------------------------------------------------------
    def _ensure_marker(self, target: ReplicaTarget) -> bool:
        """Проверить метку. Возвращает True, если копию нужно сверить полностью."""
        fp = fingerprint(self.cfg)
        need_verify = False
        if self.db.get_meta(_META_TARGET) != fp:
            # Место копии сменилось: прежние сведения о загруженных файлах к нему не относятся.
            self.db.replica_clear()
            self.db.set_meta(_META_TARGET, fp)
            self.db.set_meta(_META_VERIFY, "")
            need_verify = True
        marker = target.read_marker()
        mine = self.db.get_meta(_META_MARKER)
        if marker is None:
            if self.db.get_meta(_META_CONFIRMED) == fp:
                # Здесь уже лежала наша копия, а метки нет: отключившийся сетевой
                # диск (пустая точка монтирования на системном диске) или удалённая
                # копия. Молча начинать всё заново нельзя — забили бы системный диск.
                raise ReplicaError(
                    f"Метка копии в {target.describe()} пропала, хотя копия здесь уже была.",
                    hint="Похоже, сетевая папка или диск не подключены (смонтированы), либо копию удалили. "
                         "Подключите место копии. Если оно действительно новое или очищено намеренно — "
                         "нажмите «Подготовить место» в настройках копии.", retryable=True)
            if not target.is_empty():
                raise ReplicaError(
                    f"В месте для копии ({target.describe()}) уже есть файлы, а метки MailArchiver нет.",
                    hint="Укажите пустую папку (префикс) или нажмите «Подготовить место» в настройках "
                         "копии, если это место действительно можно использовать. Так служба не станет "
                         "писать в пустую точку монтирования отключённого диска или в чужую папку.")
            marker_id = mine or uuid.uuid4().hex
            target.write_marker(_new_marker(self.svc, marker_id))
            self.db.set_meta(_META_MARKER, marker_id)
            self.db.set_meta(_META_CONFIRMED, fp)
            self._event("INFO", f"Место для копии подготовлено: {target.describe()}.")
            return need_verify
        if not marker.get("id"):
            raise ReplicaError(f"Метка копии в {target.describe()} повреждена или чужая.",
                               hint="Укажите другое место или удалите файл .mailarchiver-replica, "
                                    "если уверены, что место свободно.")
        if mine and marker["id"] != mine:
            raise ReplicaError(
                f"В {target.describe()} лежит копия ДРУГОГО архива (сервер {marker.get('host') or '?'}).",
                hint="Если это ваша прежняя копия (например, после переноса сервера), нажмите «Подготовить "
                     "место» — она будет принята и сверена. Иначе укажите другое место.")
        if not mine:
            self.db.set_meta(_META_MARKER, marker["id"])
            self.db.replica_clear()
            need_verify = True
        self.db.set_meta(_META_CONFIRMED, fp)
        return need_verify

    def _verify_due(self) -> bool:
        if self.force_verify:
            return True
        try:
            days = int(self.cfg.get("verify_every_days") or 0)
        except (TypeError, ValueError):
            days = 0
        last = self.db.get_meta(_META_VERIFY) or ""
        if self.db.get_meta(_META_PENDING):
            return True
        if not last:
            return self.db.replica_count() == 0 or days > 0
        if days <= 0:
            return False
        try:
            when = datetime.fromisoformat(last)
        except ValueError:
            return True
        return datetime.now(timezone.utc) - when >= timedelta(days=days)

    # -- главный вход ------------------------------------------------------------------
    def run(self) -> Dict:
        if self._approval:
            self._approved_at = pending_deletion(self.db, self._approval, consume=True)
            if not self._approved_at:
                raise ReplicaError("Разрешение на удаление устарело. Запустите копирование без разрешения.")
        target = build_target(self.svc, self.cfg)
        self._proof = integrity.Verification(self.svc, target, self._check_cancel, self._cancelled)
        final = "success"
        try:
            self._event("INFO", f"Копия вне сервера: {target.describe()}.")
            self._can_repair = bool(self.svc.cfg.section("replica").get("heal_live") is True
                                    and self.db.get_meta(_META_MARKER)
                                    and self.db.get_meta(_META_CONFIRMED) == fingerprint(self.cfg))
            need_verify = self._ensure_marker(target)
            self._require_stable()
            if self.snapshot_keep > 0:
                self._snapshot()
            if self.include_db:
                self._settings_copy()
            self._check_cancel()
            generations = json.dumps([snap["name"] for snap in self._snapshots])
            # Перед ротацией подтверждаем все остающиеся поколения.
            verify = need_verify or self._verify_due() or bool(
                self._snapshots and self.db.get_meta(_META_GENERATIONS) != generations)
            if verify:
                self.db.set_meta(_META_PENDING, "1")
                self._event("INFO", "Полная сверка списка и SHA-256 файлов копии с архивом.")
            if isinstance(target, RsyncTarget):
                self._run_rsync(target, verify)
            else:
                self._sync_mailboxes(target, verify)
                self._require_stable()
                if self._snapshots and not self.stats["errors"]:
                    self._sync_snapshots(target, verify)
                if self.include_db and not self.stats["errors"]:
                    self._sync_group(target, verify, SETTINGS_GROUP, self._settings_files())
                self._put_readme(target)
                if not self.stats["errors"]:
                    self._apply_deletes(target)
            self.stats["readback"] = self._proof.read
            if self.stats["errors"] or self.stats["deletions_blocked"]:
                final = "partial"
            elif verify:
                self.stats["verified"] = True
                self.db.set_meta(_META_VERIFY, datetime.now(timezone.utc).isoformat())
                self.db.set_meta(_META_GENERATIONS, generations)
                self.db.set_meta(_META_PENDING, "")
        except JobCancelled:
            final = "cancelled"
            self._save_status(target, final, "Прервано — продолжится при следующем прогоне.")
            raise
        except BaseException as exc:
            final = "failed"
            text = exc.message if isinstance(exc, MailArchiverError) else f"{type(exc).__name__}: {exc}"
            self._save_status(target, final, text)
            raise
        finally:
            self._proof.close()
            target.close()
        message = self._summary(target)
        self._save_status(target, final, message)
        return {"status": final, "message": message, **self.stats, "target": target.describe()}

    def _summary(self, target: ReplicaTarget) -> str:
        s = self.stats
        parts = [f"Копия вне сервера ({target.describe()}): отправлено файлов {s['files_up']} "
                 f"({human_size(s['bytes_up'])})"]
        if s["files_deleted"]:
            parts.append(f"удалено в копии {s['files_deleted']}")
        if s["files_total"]:
            parts.append(f"всего в копии файлов писем {s['files_total']}")
        if s["snapshot"]:
            parts.append(f"снимок базы {s['snapshot']}")
        if s["verified"]:
            parts.append("выполнена полная сверка")
        if s["live_repaired"]:
            parts.append(f"восстановлено локальных писем из копии {s['live_repaired']}")
        if s["errors"]:
            parts.append(f"ошибок {s['errors']} (повторим при следующем прогоне)")
        text = ", ".join(parts) + "."
        if s.get("assurance_held"):
            text += " Удаление во внешней копии отложено из-за блокировки сверки ящика."
        elif s.get("plan_changed"):
            text += " Место копии или список удаляемых файлов изменился. Проверьте новый список."
        elif s["deletions_blocked"]:
            text += (f" УДАЛЕНИЕ ПРИОСТАНОВЛЕНО: прогон собирался удалить в копии {s['deletions_blocked']} "
                     f"файлов — больше допустимых {self.max_delete_pct}%. Если это ожидаемо (очистка по сроку, "
                     f"удаление ящиков), нажмите «Разрешить удаление» в настройках копии.")
        if s["kept_remote"]:
            text += f" Удалённых локально файлов оставлено в копии: {s['kept_remote']}."
        return text

    def _save_status(self, target: ReplicaTarget, final: str, message: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        data = {"started_at": self._started.isoformat(), "finished_at": now, "status": final,
                "target": target.describe(), "kind": target.kind, "message": message, **self.stats}
        try:
            self.db.set_meta(_META_STATUS, json.dumps(data, ensure_ascii=False))
            if final == "success":
                self.db.set_meta(_META_OK, now)
        except Exception:  # noqa: BLE001
            log.exception("Не удалось сохранить состояние копии")

    # -- снимок базы -------------------------------------------------------------------------
    def _snapshot(self) -> None:
        try:
            # Снимок не старше 10 минут: снимок часовой давности при восстановлении «не знал» бы о письмах,
            # скопированных за этот час, хотя их файлы в копии уже есть.
            info = snapshots.ensure_fresh(self.svc, SNAPSHOT_MAX_AGE_S)
        except MailArchiverError as exc:
            self._error(f"Снимок базы не снят: {exc.message}")
            return
        if info:
            self.stats["snapshot"] = info["name"]
            self._event("INFO", f"Снят снимок базы {info['name']} ({human_size(info['size'])}).")
        else:
            self._event("INFO", "Используется свежий снимок базы.")
        encrypted = snapshots.snapshot_cipher(self.svc) is not None
        kind = "postgresql" if self.db.is_pg else "sqlite"
        self._snapshots = [s for s in snapshots.list_snapshots(self.svc.cfg, strict=True)
                           if not s["future"] and s["kind"] == kind and s["encrypted"] == encrypted][:self.snapshot_keep]
        if not self._snapshots:
            raise ReplicaError("После снятия снимка базы не найдено ни одного подходящего снимка.")
        self.stats["snapshot"] = self._snapshots[0]["name"]
        for snap in self._snapshots:
            result = snapshots.verify_signature(self.db.secret, snap["path"])
            if result["status"] != "ok":
                raise ReplicaError(f"Снимок {snap['name']}: {result['message']}")

    def _settings_copy(self) -> None:
        """Ежедневная копия настроек (1.27.0) — до отправки, чтобы в копию ушла сегодняшняя."""
        from .. import settings_backup
        made = settings_backup.maybe_daily(self.svc)
        if made and made.get("error"):
            self._error(f"Копия настроек не сделана: {made['error']}")
        elif made:
            self._event("INFO", f"Сделана копия настроек {made['name']}"
                                + ("." if made["password"] else " (без пароля копий настроек — в копию вне "
                                                                "сервера не уходит)."))

    def _settings_files(self) -> Dict[str, Tuple[int, int, str]]:
        """Копии настроек с паролем: путь в копии → (размер, mtime_ns, путь на диске)."""
        from .. import settings_backup
        out: Dict[str, Tuple[int, int, str]] = {}
        for item in settings_backup.list_auto(self.svc.cfg):
            if item["kind"] != "daily":
                continue
            st = os.stat(item["path"])
            out[f"{SETTINGS_GROUP}/{item['name']}"] = (st.st_size, st.st_mtime_ns, item["path"])
        return out

    # -- сетевая папка и S3 -------------------------------------------------------------------
    def _walk_account(self, name: str) -> Dict[str, Tuple[int, int, str]]:
        """Файлы писем ящика: путь в копии → (размер, mtime_ns, путь на диске)."""
        out: Dict[str, Tuple[int, int, str]] = {}
        base = os.path.join(self.mail_root, name)
        seen = set()

        def fail(exc):
            raise ReplicaError(f"Неполный обход ящика {name}: {exc}", retryable=True) from exc

        def checked_stat(path):
            try:
                return os.stat(path)
            except OSError as exc:
                fail(exc)

        for root, _dirs, files in os.walk(base, onerror=fail, followlinks=True):
            directory = checked_stat(root)
            key = directory.st_dev, directory.st_ino
            if key in seen:
                raise ReplicaError(f"Повторный каталог или цикл ссылок в ящике {name}: {root}")
            seen.add(key)
            # Перенос целой папки ссылкой поддерживается хранилищем. Оборванная
            # ссылка в os.walk, напротив, попадает в files независимо от имени.
            for fn in files:
                if fn.startswith(".ma-retiring-"):
                    raise ReplicaError("Найден временный файл очистки. Повторите копирование позже.", retryable=True)
                if os.path.islink(os.path.join(root, fn)):
                    raise ReplicaError(f"Обнаружена ссылка на файл или недоступный каталог: {root}/{fn}")
            if os.path.basename(root) != "cur":
                continue
            rel_root = os.path.relpath(root, self.mail_root).replace(os.sep, "/")
            for fn in files:
                if fn.startswith(".pending-"):
                    continue
                path = os.path.join(root, fn)
                st = checked_stat(path)
                if not stat.S_ISREG(st.st_mode):
                    raise ReplicaError(f"Необычный файл в папке писем: {path}")
                rel = f"mailboxes/{rel_root}/{fn}"
                try:
                    rel.encode("utf-8")
                except UnicodeEncodeError:
                    self._error(f"Имя файла не в UTF-8, пропущено: {path!r}")
                    continue
                out[rel] = (st.st_size, st.st_mtime_ns, path)
        return out

    def _local_groups(self) -> List[str]:
        try:
            names = [n for n in os.listdir(self.mail_root) if ACCOUNT_DIR_RE.fullmatch(n)]
            for name in names:
                if not stat.S_ISDIR(os.stat(os.path.join(self.mail_root, name)).st_mode):
                    raise ReplicaError(f"Каталог {name} недоступен.")
        except OSError as exc:
            raise ReplicaError(f"Каталог писем не читается: {exc}") from exc
        indexed = {f"account_{row[0]}" for row in self.db.query(
            "SELECT DISTINCT account_id FROM messages WHERE stored_path<>''")}
        missing = indexed.difference(names)
        if missing:
            raise ReplicaError(f"Не найдены каталоги ящиков из индекса: {', '.join(sorted(missing)[:10])}")
        return sorted(names, key=lambda n: int(n.split("_")[1]))

    def _check_index(self, name: str, local: Dict, check_paths=None, *, target=None, record=False) -> set:
        """Пустая точка монтирования не означает, что все письма были удалены."""
        account = int(name.split("_")[1])
        heal = self._can_repair and target is not None
        source = None
        unindexed = set(local if check_paths is None else check_paths)
        for row in self.db.iter_message_digests(account):
            path = row["stored_path"]
            if not path:
                continue
            rel = f"mailboxes/{name}/{path}"
            unindexed.discard(rel)
            if rel not in local and not heal:
                raise ReplicaError(f"Файл из индекса не найден при обходе: {rel}")
            if check_paths is not None and rel in local and rel not in check_paths:
                continue
            self._check_cancel()
            if not row["sha256"]:
                raise ReplicaError(f"В индексе нет SHA-256 письма: {rel}")
            if heal and source is None:
                source = history._source(self.svc, account)
            before = history._revision(Path(self.svc.store.message_path(account, path))) if heal else None
            try:
                digest, _ = self.svc.store.hash_message(account, path)
                if digest != row["sha256"]:
                    raise StorageError("SHA-256 локального письма не совпадает с индексом.")
                if rel not in local:
                    raise ReplicaError(f"Изменился список файлов во время проверки: {rel}")
            except (OSError, StorageError, EOFError, zlib.error) as exc:
                if not heal:
                    raise ReplicaError(f"Не подтверждена SHA-256 локального письма {rel}: {exc}") from exc
                local[rel] = integrity.restore_file(self.svc, target, source, account, row, rel, before, self._cancelled)
                self.stats["live_repaired"] += 1
            if record:
                self._proof.record(rel, row["sha256"])
        return unindexed

    def _quarantined(self) -> List[str]:
        """Каталоги ящиков (``account_N``), у которых есть карантин прежней копии (``account_N_old_…``).

        После «копирования с нуля» прежние файлы ящика лежат в карантине, а карантин в копию не уходит:
        зеркальное удаление стёрло бы их и в копии — и письма, которых на почтовом сервере уже нет,
        остались бы в единственном экземпляре на этом же диске. Поэтому, пока карантин не удалён
        (администратор убедился, что новая копия полна), в копии файлы такого ящика не удаляются.
        """
        try:
            names = os.listdir(self.mail_root)
        except OSError as exc:
            raise ReplicaError(f"Не удалось проверить карантин: {exc}") from exc
        found = {m.group(1) for m in map(QUARANTINE_DIR_RE.match, names) if m}
        return sorted(found, key=lambda n: int(n.split("_")[1]))

    def _note_held(self, held_groups: int, held_files: Optional[int]) -> None:
        if not held_groups:
            return
        self.stats["deletes_held"] = int(held_files or 0)
        self.stats["deletes_held_accounts"] = held_groups
        count = f" ({held_files} файлов)" if held_files else ""
        self._event("WARNING", f"В копии оставлены прежние файлы ящиков, копируемых заново: ящиков — "
                               f"{held_groups}{count}. У них есть карантин прежней копии, а он в копию не "
                               f"уходит — без этих файлов письма, которых уже нет на почтовом сервере, "
                               f"остались бы только на этом диске. Файлы удалятся из копии после того, как "
                               f"вы удалите карантин (раздел «Карантин»).")

    def _sync_mailboxes(self, target: ReplicaTarget, verify: bool) -> None:
        names = self._local_groups()
        held = {f"mailboxes/{n}" for n in self._quarantined()} if self.mirror else set()
        held_groups: set = set()
        held_files = 0
        local_groups = set()
        for index, name in enumerate(names, 1):
            self._check_cancel()
            grp = f"mailboxes/{name}"
            local_groups.add(grp)
            local = self._walk_account(name)
            if verify:
                remote = dict(target.list(grp + "/"))
                unindexed = self._check_index(name, local, target=target, record=bool(self._snapshots))
                deletes = [rel for rel in remote if rel not in local]
                # Оставляем кандидатов до фактического удаления. Ошибка, карантин
                # или запрет массового удаления не должны потерять их в кэше.
                self.db.replica_replace_group(grp, [(rel, grp, remote[rel], 0) for rel in deletes])
                self._upload(target, grp, list(local), local, compare=remote, unindexed=unindexed)
                self._delete_counts[name] = len(remote)
            else:
                state = self.db.replica_state_group(grp)
                self._delete_counts[name] = len(state)
                uploads = [rel for rel, v in local.items() if state.get(rel) != (v[0], v[1])]
                unindexed = self._check_index(name, local, set(uploads), target=target)
                deletes = [rel for rel in state if rel not in local]
                # Кэш не доказывает отсутствие файла на цели. Старый снимок
                # может ссылаться на него и при отключённой отправке базы.
                existing = dict(target.list(grp + "/")) if unindexed else None
                self._upload(target, grp, uploads, local, compare=existing, unindexed=unindexed)
            if grp in held:
                if deletes:
                    held_groups.add(grp)
                    held_files += len(deletes)
            else:
                self._pending_deletes.extend((grp, rel) for rel in deletes)
            self._progress(index, len(names),
                           f"Ящиков {index}/{len(names)}: отправлено файлов {self.stats['files_up']} "
                           f"({human_size(self.stats['bytes_up'])})")
        # Ящики, каталогов которых больше нет локально (удалены с диска вручную).
        if verify:
            remote_groups = {f"mailboxes/{d}" for d in target.list_dirs("mailboxes/") if ACCOUNT_DIR_RE.fullmatch(d)}
        else:
            remote_groups = set(g for g in self.db.replica_groups() if g.startswith("mailboxes/"))
        for grp in sorted(remote_groups - local_groups):
            self._check_cancel()
            if verify:
                remote = dict(target.list(grp + "/"))
                rels = list(remote)
                self.db.replica_replace_group(grp, [(rel, grp, size, 0) for rel, size in remote.items()])
            else:
                rels = list(self.db.replica_state_group(grp).keys())
            self._delete_counts[grp.split("/")[1]] = len(rels)
            if grp in held:
                if rels:
                    held_groups.add(grp)
                    held_files += len(rels)
                continue
            self._pending_deletes.extend((grp, rel) for rel in rels)
        self._note_held(len(held_groups), held_files)
        self.stats["files_total"] = self.db.replica_count_prefix("mailboxes/")

    def _upload(self, target: ReplicaTarget, grp: str, rels: List[str],
                local: Dict[str, Tuple[int, int, str]], *, compare: Optional[Dict[str, int]] = None,
                unindexed=()) -> None:
        if not rels:
            return
        done_rows: List[Tuple[str, str, int, int]] = []

        def work(rel: str):
            size, mtime, path = local[rel]
            try:
                digest = snapshots.file_sha256(path)
                same = compare is not None and compare.get(rel) == size and target.digest(rel) == digest
                if not same:
                    if rel in unindexed and compare is not None and rel in compare:
                        raise ReplicaError("Файл вне индекса отличается от копии. Перезапись отменена.")
                    st = os.stat(path)
                    if (st.st_size, st.st_mtime_ns) != (size, mtime):
                        raise ReplicaError("Локальный файл изменился перед отправкой.")
                    if target.put(rel, path) != size or target.digest(rel) != digest:
                        raise ReplicaError("Содержимое после записи не совпадает с оригиналом.")
                st = os.stat(path)
                if (st.st_size, st.st_mtime_ns) != (size, mtime):
                    raise ReplicaError("Локальный файл изменился во время копирования.")
                return rel, size, mtime, not same, None
            except MailArchiverError as exc:
                return rel, size, mtime, False, exc.message
            except Exception as exc:  # noqa: BLE001
                return rel, size, mtime, False, f"{type(exc).__name__}: {exc}"

        def collect(futures) -> None:
            for fut in futures:
                rel, size, mtime, uploaded, err = fut.result()
                if err is None:
                    done_rows.append((rel, grp, size, mtime))
                    if uploaded:
                        self.stats["files_up"] += 1
                        self.stats["bytes_up"] += size
                else:
                    self._error(f"Не отправлен {rel}: {err}")
            if len(done_rows) >= 500:
                self.db.replica_upsert(done_rows)
                done_rows.clear()

        with ThreadPoolExecutor(max_workers=self.parallel, thread_name_prefix="replica") as pool:
            pending = set()
            try:
                for rel in rels:
                    if self._cancelled():
                        break
                    pending.add(pool.submit(work, rel))
                    if len(pending) >= self.parallel * 4:
                        finished, pending = wait(pending, return_when=FIRST_COMPLETED)
                        collect(finished)
                        self._progress(0, 0, f"Отправлено файлов {self.stats['files_up']} "
                                             f"({human_size(self.stats['bytes_up'])})")
            finally:
                if pending:
                    finished, _ = wait(pending)
                    collect(finished)
                if done_rows:
                    self.db.replica_upsert(done_rows)
        self._check_cancel()

    def _snapshot_files(self) -> Dict[str, Tuple[int, int, str]]:
        if self._snapshots and self._snapshots[0]["encrypted"] != (snapshots.snapshot_cipher(self.svc) is not None):
            raise ReplicaError("Во время копирования изменился режим шифрования снимков.")
        local = {}
        for snap in self._snapshots:
            for suffix in ("", snapshots.SIG_SUFFIX):
                st = os.stat(snap["path"] + suffix)
                local[f"{DB_GROUP}/{snap['name']}{suffix}"] = (st.st_size, st.st_mtime_ns, snap["path"] + suffix)
        return local

    def _sync_snapshots(self, target: ReplicaTarget, verify: bool) -> None:
        local = self._snapshot_files()
        pending = {rel for _, rel in self._pending_deletes}
        protected: set = set()
        state = self.db.replica_state_group(DB_GROUP)

        def check(account, path, digest):
            if collect:
                self._inventory.add(account, path, digest)
            rel = f"mailboxes/account_{account}/{path}"
            disk_path = self.svc.store.message_path(account, path)
            if rel in pending:
                protected.add(rel)
            elif not verify and os.path.isfile(disk_path):
                return
            # Полная сверка уже связала SHA-256 из индекса с прочитанными на цели
            # байтами актуального архива. Для старых писем читаем саму реплику.
            self._proof.require(rel, digest)

        for n, snap in enumerate(self._snapshots):
            self._check_cancel()
            collect = n == 0 and isinstance(target, DirTarget)
            rel = f"{DB_GROUP}/{snap['name']}"
            # Снимок может предшествовать очистке и продолжать ссылаться на удалённые
            # письма. Проверяем каждое остающееся поколение до публикации и удаления.
            if collect or verify or pending or state.get(rel) != local[rel][:2]:
                snapshots.visit_messages(self.svc, snap, check)
        self._proof.flush()
        self._pending_deletes = [(g, r) for g, r in self._pending_deletes if r not in protected]
        self.stats["kept_remote"] += len(protected)
        self._sync_group(target, verify, DB_GROUP, local)

    def _sync_group(self, target: ReplicaTarget, verify: bool, group: str,
                    local: Dict[str, Tuple[int, int, str]]) -> None:
        """Сначала подписи, затем снимки. Чтение с цели перед ротацией обязательно."""
        if not local:
            return
        remote = dict(target.list(group + "/"))
        stale = [rel for rel in remote if rel not in local]
        state = self.db.replica_state_group(group)
        uploads = [r for r, v in local.items() if verify or stale or state.get(r) != v[:2] or remote.get(r) != v[0]]
        if group == DB_GROUP:
            sigs = [r for r in uploads if r.endswith(snapshots.SIG_SUFFIX)]
            self._upload(target, group, sigs, local, compare=remote)
            if self.stats["errors"]:
                return
            uploads = [r for r in uploads if not r.endswith(snapshots.SIG_SUFFIX)]
        self._upload(target, group, uploads, local, compare=remote)
        if not self.stats["errors"]:
            self._stale_copies.extend(stale)

    def _put_readme(self, target: ReplicaTarget) -> None:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, suffix=".txt") as fh:
            fh.write(readme_text(self.svc))
            path = fh.name
        try:
            target.put(README_NAME, path)
        except (MailArchiverError, OSError) as exc:
            self._error(f"Файл с инструкцией не записан: {getattr(exc, 'message', exc)}")
        finally:
            os.unlink(path)

    def _deletion_plan(self, paths, protected=()):
        """Проверка доли отдельно для каждого ящика. Большой сосед не маскирует исчезновение малого."""
        protected = set(protected)
        eligible = set(paths) - protected
        counts = Counter(rel.split("/")[1] for rel in eligible)
        holds = Counter(rel.split("/")[1] for rel in protected)
        accounts = []
        for name in sorted(counts.keys() | holds.keys()):
            count = max(self._delete_counts[name], counts[name] + holds[name])
            limit = count * self.max_delete_pct // 100
            accounts.append({"account_id": int(name.split("_")[1]), "total": counts[name],
                             "protected": holds[name], "limit": limit, "blocked": counts[name] > limit})
        sample = [{"account_id": int(rel.split("/")[1].split("_")[1]), "path": rel, "protected": rel in protected}
                  for rel in (sorted(eligible)[:200] + sorted(protected)[:200])[:200]]
        return {"total": len(eligible), "protected": len(protected),
                "blocked": any(row["blocked"] for row in accounts), "limit": sum(row["limit"] for row in accounts),
                "accounts": accounts, "items": sample, "truncated": len(eligible) + len(protected) > len(sample)}

    def _held_paths(self, paths):
        held = {f"account_{r[0]}" for r in self.db.query("SELECT account_id FROM assurance_gate")}
        return {p for p in paths if p.split("/")[1] in held} if held else set()

    def _deletion_token(self, paths, started_at):
        stamp = [started_at, fingerprint(self.cfg), self.db.get_meta(_META_MARKER)]
        digest = hashlib.sha256(json.dumps(stamp).encode())
        for path in sorted(set(paths)):
            digest.update(b"\0" + path.encode())
        return digest.hexdigest()

    def _blocked(self, paths):
        paths = list(paths)
        held = self._held_paths(paths)
        if held:
            self.stats["deletions_blocked"] = len(paths)
            self.stats["assurance_held"] = len(held)
            self._event("WARNING", f"Сверка заблокировала удаление файлов во внешней копии ({len(held)}).")
            return True
        if not paths:
            return False
        if self._approval:
            if self._approval == self._deletion_token(paths, self._approved_at):
                return False
            self.stats["plan_changed"] = True
        elif not self._deletion_plan(paths)["blocked"]:
            return False
        self.stats["deletions_blocked"] = len(paths)
        self.stats["deletion_token"] = self._deletion_token(paths, self._started.isoformat())
        why = ("Место копии или список удаляемых файлов изменился." if self.stats.get("plan_changed")
               else f"Превышен предел {self.max_delete_pct}% хотя бы в одном ящике.")
        self._event("WARNING", f"Удаление {len(paths)} файлов в копии приостановлено. {why}")
        return True

    def _apply_deletes(self, target: ReplicaTarget) -> None:
        pending = self._pending_deletes
        if pending and (not self.mirror or (not self._snapshots and next(target.list("db/"), None))):
            # При отключённой отправке БД на цели ещё могут оставаться прежние
            # снимки. Удалять из-под них файлы без проверки ссылок нельзя.
            self.stats["kept_remote"] += len(pending)
            pending = []
        self._require_target(target)
        if self._blocked(rel for _, rel in pending):
            return
        stale_db = any(rel.startswith(DB_GROUP + "/") for rel in self._stale_copies)
        if stale_db and self._rotation_held():
            return
        if self._snapshots and isinstance(target, DirTarget):
            self.stats["generation"] = generation.publish(self.svc, target, self._snapshots[0], self._inventory)
        self._require_stable()
        if self._stale_copies:
            self._require_target(target)
            failed = set(target.delete(self._stale_copies))
            self.db.replica_delete([r for r in self._stale_copies if r not in failed])
            if failed:
                self._error(f"Не удалось удалить прежние копии ({len(failed)}). Удаление писем отложено.")
                return
        rels = [rel for _g, rel in pending]
        for start in range(0, len(rels), 1000):
            self._require_target(target)
            batch = rels[start:start + 1000]
            if self._held_paths(batch):
                raise ReplicaError("После сверки удаление писем ящика заблокировано.")
            try:
                failed = set(target.delete(batch))
            except MailArchiverError as exc:
                self._error(f"Удаление в копии не удалось: {exc.message}")
                return
            ok = [r for r in batch if r not in failed]
            self.db.replica_delete(ok)
            self.stats["files_deleted"] += len(ok)
            for rel in list(failed)[:5]:
                self._error(f"Не удалён в копии: {rel}")
            if failed:
                break
        self.stats["files_total"] = self.db.replica_count_prefix("mailboxes/")

    # -- rsync ---------------------------------------------------------------------------------
    def _rsync(self, target: RsyncTarget, src: str, group: str, what: str, **opts) -> str:
        self._check_cancel()
        code, out = target.sync_dir(src, group, cancel=self._cancelled, what=what, **opts)
        if code == -1:
            raise JobCancelled("Прервано.")
        if code != 0:
            # Даже исчезновение локального файла (код 24) делает перечень неполным.
            raise target._fail(code, out, what)
        if not opts.get("dry_run"):
            stats = parse_rsync_stats(out)
            self.stats["files_up"] += stats["files"]
            self.stats["bytes_up"] += stats["bytes"]
            if group == "mailboxes":
                self.stats["files_deleted"] += stats["deleted"]
        return out

    def _run_rsync(self, target: RsyncTarget, verify: bool) -> None:
        self._event("INFO", "Синхронизация писем (rsync)…")
        self._progress(0, 3, "Синхронизация писем (rsync)…")
        names = self._local_groups()
        for name in names:
            self._check_cancel()
            local = self._walk_account(name)
            unindexed = self._check_index(name, local, target=target, record=not verify and bool(self._snapshots))
            if unindexed:
                target.check_unindexed(self.mail_root, unindexed, cancel=self._cancelled)
            self._delete_counts[name] = len(local)
            self.stats["files_total"] += len(local)
        if self.stats["errors"]:
            return
        mail = (target, self.mail_root, "mailboxes", "письма")
        options: Dict = {"excludes": ["/account_*_old_*", "*.part", ".ma-retiring-*", ".pending-*"]}
        self._rsync(*mail, **options)
        held = self._quarantined() if self.mirror else []
        self._note_held(len(held), None)
        options["protects"] = [f"/{name}/**" for name in held]
        candidates = set()
        if self.mirror:
            preview = self._rsync(*mail, **options, delete=True, dry_run=True)
            candidates = {line.split(None, 1)[1] for line in preview.splitlines()
                          if line.startswith("*deleting ") and not line.endswith("/")}
            candidates = {r for r in candidates if ACCOUNT_DIR_RE.fullmatch(r.split("/")[0])}
            self._delete_counts.update(r.split("/")[0] for r in candidates)
        if candidates and not self._snapshots:
            # Без отправки БД прежние снимки на цели остаются на месте.
            code, out = target.run(["--list-only", target.remote_path() + "/"], what="просмотр копии")
            if code:
                raise target._fail(code, out, "просмотр копии")
            if any(line.rstrip("/").split()[-1:] == [DB_GROUP] for line in out.splitlines()):
                self.stats["kept_remote"] += len(candidates)
                candidates.clear()

        def protect(account, path, digest):
            self.svc.store.message_path(account, path)
            rel = f"account_{account}/{path}"
            if rel in candidates:
                candidates.remove(rel)
                self.stats["kept_remote"] += 1
            self._proof.require("mailboxes/" + rel, digest)

        for snap in self._snapshots:
            self._check_cancel()
            snapshots.visit_messages(self.svc, snap, protect)
        if verify:
            # Файлы, добавленные позже последнего снимка, также входят в сверку.
            for name in names:
                for row in self.db.iter_message_digests(int(name.split("_")[1])):
                    if row["stored_path"]:
                        self._proof.require(f"mailboxes/{name}/{row['stored_path']}", row["sha256"])
        # В rsync доступны целые каталоги. Собираем частный набор только из
        # разрешённых файлов, чтобы не захватить старый открытый снимок или
        # незавершённую запись. Новая пара отправляется до очистки старых.
        self._progress(1, 3, "Снимки базы (rsync)…")
        self._require_stable()
        with tempfile.TemporaryDirectory(prefix="replica-", dir=self.svc.cfg.data_dir) as stage:
            groups = []
            if self._snapshots:
                groups.append((DB_GROUP, "снимки базы", self._snapshot_files()))
            if self.include_db:
                files = self._settings_files()
                if files:
                    groups.append((SETTINGS_GROUP, "копии настроек", files))
            for group, what, files in groups:
                folder = os.path.join(stage, group)
                os.mkdir(folder)
                for signatures in (True, False):
                    if signatures and group != DB_GROUP:
                        continue
                    for rel, (_, _, path) in files.items():
                        if rel.endswith(snapshots.SIG_SUFFIX) != signatures:
                            continue
                        dest = os.path.join(folder, os.path.basename(rel))
                        try:
                            os.link(path, dest)
                        except OSError:
                            shutil.copy2(path, dest)
                    self._rsync(target, folder, group, what)
                if verify:
                    self._proof.check_group(files)
            self._proof.flush()
            self._progress(2, 3, "Инструкция…")
            self._put_readme(target)
            # До предложения подтвердить план убеждаемся, что цель всё ещё на месте.
            self._require_target(target)
            if self.stats["errors"] or self._blocked("mailboxes/" + rel for rel in candidates):
                return
            for group, what, _ in groups:
                self._require_target(target)
                if group == DB_GROUP and self._rotation_held((target, os.path.join(stage, group), group, what)):
                    return
                self._rsync(target, os.path.join(stage, group), group, what, delete=True)
        if candidates:
            self._require_target(target)
            if self._blocked("mailboxes/" + rel for rel in candidates):
                return
            self._rsync(*mail, **options, delete=True, allow_delete=sorted(candidates),
                        max_delete=len(candidates))
        self._progress(3, 3, "Готово")


def preview_deletions(svc) -> Dict:
    """Прогноз по реальному списку файлов цели. Не обновляет БД, метку и файлы копии."""
    run = ReplicaRunner(svc)
    target = build_target(svc, run.cfg)
    try:
        run._require_stable()
        marker = target.read_marker()
        if not marker and not svc.db.get_meta(_META_MARKER) and target.is_empty():
            return run._deletion_plan([])
        if not marker or marker.get("id") != svc.db.get_meta(_META_MARKER):
            raise ReplicaError("Для просмотра удалений нужна подтверждённая метка этой копии.")
        names = set(run._local_groups())
        candidates = set()
        if isinstance(target, RsyncTarget):
            for name in names:
                local = run._walk_account(name)
                run._check_index(name, local, set())
                run._delete_counts[name] = len(local)
            output = run._rsync(target, run.mail_root, "mailboxes", "прогноз удалений", delete=True, dry_run=True,
                                excludes=["/account_*_old_*", "*.part", ".ma-retiring-*", ".pending-*"])
            for line in output.splitlines():
                if line.startswith("*deleting ") and not line.endswith("/"):
                    path = line.split(None, 1)[1]
                    name = path.split("/")[0]
                    if ACCOUNT_DIR_RE.fullmatch(name):
                        candidates.add("mailboxes/" + path)
                        run._delete_counts[name] += 1
        else:
            remote = {n for n in target.list_dirs("mailboxes/") if ACCOUNT_DIR_RE.fullmatch(n)}
            for name in names | remote:
                local = run._walk_account(name) if name in names else {}
                run._check_index(name, local, set())
                existing = {rel for rel, _ in target.list(f"mailboxes/{name}/")}
                run._delete_counts[name] = len(existing)
                candidates.update(existing.difference(local))
        if run.stats["errors"]:
            raise ReplicaError("Не удалось полностью прочитать перечень писем.")
        if not candidates or not run.mirror:
            return run._deletion_plan(candidates, candidates)
        quarantined = set(run._quarantined())
        protected = {r for r in candidates if r.split("/")[1] in quarantined}
        protected.update(run._held_paths(candidates))
        if run.snapshot_keep > 0:
            encrypted = snapshots.snapshot_cipher(svc) is not None
            kind = "postgresql" if svc.db.is_pg else "sqlite"
            snaps = [s for s in snapshots.list_snapshots(svc.cfg, strict=True)
                     if not s["future"] and s["encrypted"] == encrypted and s["kind"] == kind]
            keep = run.snapshot_keep
            if snaps:
                age = datetime.now(timezone.utc) - datetime.fromisoformat(snaps[0]["created_at"])
                if age.total_seconds() >= SNAPSHOT_MAX_AGE_S:
                    keep -= 1   # свежий снимок при прогоне займёт одно место

            def protect(account, path, digest):
                rel = f"mailboxes/account_{account}/{path}"
                if rel in candidates:
                    protected.add(rel)

            for snap in snaps[:keep]:
                sig = snapshots.verify_signature(svc.db.secret, snap["path"])
                if sig["status"] != "ok":
                    raise ReplicaError(sig["message"])
                snapshots.visit_messages(svc, snap, protect)
        elif isinstance(target, RsyncTarget):
            code, out = target.run(["--list-only", target.remote_path() + "/"], what="просмотр копии")
            if code:
                raise target._fail(code, out, "просмотр копии")
            if any(line.rstrip("/").split()[-1:] == [DB_GROUP] for line in out.splitlines()):
                protected = candidates
        elif next(target.list("db/"), None):
            protected = candidates
        run._require_stable()
        return run._deletion_plan(candidates, protected)
    finally:
        target.close()


# ---------------------------------------------------------------------------
#  Восстановление из копии (командная строка)
# ---------------------------------------------------------------------------
def pull(target: ReplicaTarget, dest_dir: str, *, echo=print, include_mail: bool = True) -> Dict:
    """Скачать копию (письма и снимки базы) в каталог ``dest_dir``.

    Раскладка — как в каталоге данных: ``mailboxes/…`` и ``snapshots/…``.
    Для сетевой папки восстанавливаются исходные имена файлов (``%3A`` → ``:``).
    Уже скачанные файлы с тем же размером и SHA-256 пропускаются. Команду
    можно перезапускать после обрыва.
    """
    if isinstance(target, RsyncTarget):
        raise ReplicaError(
            "Копию по SSH возвращайте самим rsync.",
            hint=f"Например: rsync -a {target.remote_path('mailboxes')}/ {os.path.join(dest_dir, 'mailboxes')}/ "
                 f"и rsync -a {target.remote_path(DB_GROUP)}/ {os.path.join(dest_dir, 'snapshots')}/ "
                 f"(копии настроек: rsync -a {target.remote_path(SETTINGS_GROUP)}/ "
                 f"{os.path.join(dest_dir, 'settings-backups')}/)")
    files = 0
    size_total = 0
    skipped = 0
    marker = target.read_marker()
    if not marker or not marker.get("id"):
        raise ReplicaError(f"В {target.describe()} нет копии MailArchiver (не найдена метка .mailarchiver-replica).",
                           hint="Проверьте путь (бакет, префикс) к копии.")
    from ..settings_backup import AUTO_DIR
    plan = [(DB_GROUP + "/", snapshots.SNAP_DIRNAME), (SETTINGS_GROUP + "/", AUTO_DIR)]
    if include_mail:
        plan.insert(0, ("mailboxes/", "mailboxes"))
    for prefix, local_sub in plan:
        for rel, size in target.list(prefix):
            sub = rel[len(prefix):]
            if not sub or sub.endswith("/"):
                continue
            parts = sub.split("/")
            if any(p in ("", ".", "..") or os.path.isabs(p) or os.sep in p for p in parts):
                raise ReplicaError(f"Недопустимый путь в копии: {rel!r}")
            dest = os.path.join(dest_dir, local_sub, *parts)
            if (os.path.exists(dest) and os.path.getsize(dest) == size
                    and snapshots.file_sha256(dest) == target.digest(rel)):
                skipped += 1
                continue
            # Прежний файл сохранится и при обрыве чтения, и при выдаче
            # испорченных байтов той же длины.
            folder = os.path.dirname(dest)
            os.makedirs(folder, mode=0o700, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=folder, prefix=".replica-") as private:
                staged = os.path.join(private, "received")
                if (target.get(rel, staged) != size or os.stat(staged).st_size != size
                        or snapshots.file_sha256(staged) != target.digest(rel)):
                    raise ReplicaError(f"Не совпадает размер или SHA-256 скачанного файла: {rel}")
                os.chmod(staged, 0o600)
                os.replace(staged, dest)
            files += 1
            size_total += size
            if files % 1000 == 0:
                echo(f"  скачано файлов: {files} ({human_size(size_total)})")
    return {"files": files, "bytes": size_total, "skipped": skipped, "target": target.describe(),
            "marker": marker}
