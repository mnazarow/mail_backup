"""
Планировщик на базе APScheduler.

Расписания хранятся в БД (таблица ``schedules``) и синхронизируются с
APScheduler. Поддерживаются два вида триггеров:
  * cron     — по crontab-выражению (минуты часы день месяц день_недели);
  * interval — каждые N секунд.

При срабатывании расписания в очередь ставится соответствующее задание
(резервное копирование, ретеншн и т.п.). Кроме расписаний из таблицы
планировщик ведёт служебные задания:
  * ежедневную очистку по срокам хранения (retention.cron);
  * синхронизацию сотрудников (employees.cron);
  * обслуживание БД и каталогов — раз в час, ВСЕГДА, даже при выключенном
    планировщике: иначе при scheduler.enabled=false переставали чиститься
    сессии, журнал заданий и попытки входа.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from ..cronutil import crontab_trigger
from ..errors import ValidationError
from ..logging_setup import get_logger
from ..models import AuthType, JobType, ScheduleKind, account_has_credentials

log = get_logger("scheduler")

#: Типы заданий, которым нужен вход на почтовый сервер.
_IMAP_JOB_TYPES = (JobType.BACKUP, JobType.RESTORE)


def _parse_iso(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class SchedulerService:
    def __init__(self, services) -> None:
        self.services = services
        self._sched: Optional[BackgroundScheduler] = None
        self._enabled = False

    def _timezone(self) -> ZoneInfo:
        tzname = self.services.rt("scheduler", "timezone") or "UTC"
        try:
            return ZoneInfo(tzname)
        except Exception:  # noqa: BLE001
            log.warning("Неизвестный часовой пояс «%s», используется UTC.", tzname)
            return ZoneInfo("UTC")

    def _job_kwargs(self) -> dict:
        return {"replace_existing": True,
                "coalesce": bool(self.services.rt("scheduler", "coalesce")),
                "misfire_grace_time": int(self.services.rt("scheduler", "misfire_grace_time_s") or 3600)}

    # -- жизненный цикл ------------------------------------------------------
    def start(self) -> None:
        if self._sched is None:
            self._sched = BackgroundScheduler(timezone=self._timezone())
            self._sched.start()
            # служебное обслуживание раз в час — независимо от scheduler.enabled
            self._sched.add_job(self._maintenance, IntervalTrigger(minutes=60), id="maintenance",
                                replace_existing=True, coalesce=True, misfire_grace_time=600,
                                next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2))
            # индексация новых писем для поиска — каждые 10 минут, если есть что индексировать
            self._sched.add_job(self._search_index_tick, IntervalTrigger(minutes=10), id="search_index",
                                replace_existing=True, coalesce=True, misfire_grace_time=600,
                                next_run_time=datetime.now(timezone.utc) + timedelta(minutes=3))
            # индекс ответов на письма (раздел «Ответы на письма») — тоже каждые 10 минут
            self._sched.add_job(self._reply_index_tick, IntervalTrigger(minutes=10), id="reply_index",
                                replace_existing=True, coalesce=True, misfire_grace_time=600,
                                next_run_time=datetime.now(timezone.utc) + timedelta(minutes=4))
            # почтовый клиент: запланированная отправка, «напомнить позже», правила и автоответ — раз в минуту
            self._sched.add_job(self._webmail_tick, IntervalTrigger(minutes=1), id="webmail",
                                replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=120,
                                next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30))
            # состояние сервера Axigen — каждые 15 минут (сама проверка смотрит, включена ли она)
            self._sched.add_job(self._axigen_monitor_tick, IntervalTrigger(minutes=15), id="axigen_monitor",
                                replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=600,
                                next_run_time=datetime.now(timezone.utc) + timedelta(minutes=1))
            # состояние подключённых почтовых серверов — тоже каждые 15 минут
            self._sched.add_job(self._mailservers_monitor_tick, IntervalTrigger(minutes=15), id="mailservers_monitor",
                                replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=600,
                                next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2))
        self.reload(catch_up=True)

    def stop(self) -> None:
        if self._sched:
            try:
                self._sched.shutdown(wait=False)
            except Exception:  # noqa: BLE001
                pass
            self._sched = None
            self._enabled = False
            log.info("Планировщик остановлен.")

    def running(self) -> bool:
        """Работают ли расписания (служебное обслуживание идёт всегда)."""
        return self._sched is not None and self._sched.running and self._enabled

    # -- синхронизация расписаний -------------------------------------------
    def reload(self, catch_up: bool = False) -> None:
        if self._sched is None:
            return
        enabled = bool(self.services.rt("scheduler", "enabled"))
        # Часовой пояс могли сменить в «Настройках» — триггеры строятся с ним.
        for job in self._sched.get_jobs():
            if job.id not in self.ALWAYS_JOBS:
                self._sched.remove_job(job.id)
        was_enabled, self._enabled = self._enabled, enabled
        if not enabled:
            for job_id in (self.DRILL_JOB_ID, self.REPLICA_JOB_ID, "archive_history", "archive_cold"):
                self.services.db.delete_meta("scheduler_window_" + job_id)
            if was_enabled or catch_up:
                log.info("Планировщик отключён в настройках: расписания не выполняются.")
            return
        for row in self.services.db.list_schedules(only_enabled=True):
            try:
                self._add_job(row, catch_up=catch_up or not was_enabled)
            except Exception as exc:  # noqa: BLE001
                log.error("Не удалось добавить расписание #%s: %s", row["id"], exc)
        self._reload_employees_sync()
        self._reload_retention_sweep()
        self._reload_restore_drill(catch_up=catch_up)
        self._reload_replica(catch_up=catch_up)
        self._reload_summary()
        self._sched.add_job(self._report_tick, IntervalTrigger(minutes=1), id="report_dispatch",
                            max_instances=1, **self._job_kwargs())
        self._reload_history(catch_up)
        self._reload_axigen_sync()
        self._reload_mailserver_syncs()
        if not was_enabled:
            log.info("Планировщик запущен.")

    #: Служебные задания, которые работают всегда (не зависят от scheduler.enabled).
    ALWAYS_JOBS = ("maintenance", "search_index", "reply_index", "webmail", "axigen_monitor", "mailservers_monitor")

    # -- синхронизация сотрудников ------------------------------------------
    EMPLOYEES_JOB_ID = "employees_sync"
    RETENTION_JOB_ID = "retention_sweep"

    def _cron_trigger(self, expr: str, what: str):
        expr = str(expr or "").strip()
        if len(expr.split()) != 5:
            log.error("Некорректное cron-выражение %s: «%s» (нужно 5 полей).", what, expr)
            return None
        try:
            return crontab_trigger(expr, timezone=self._timezone())
        except Exception as exc:  # noqa: BLE001
            log.error("Не удалось разобрать cron %s «%s»: %s", what, expr, exc)
            return None

    def _reload_employees_sync(self) -> None:
        """Пересоздать задание синхронизации сотрудников по настройкам."""
        if not bool(self.services.rt("employees", "sync_enabled")):
            return
        trigger = self._cron_trigger(self.services.rt("employees", "cron"), "синхронизации сотрудников")
        if trigger is None:
            return
        self._sched.add_job(self._fire_employees_sync, trigger, id=self.EMPLOYEES_JOB_ID,
                            **self._job_kwargs())

    def _fire_employees_sync(self) -> None:
        """Поставить в очередь общесистемное задание синхронизации сотрудников."""
        try:
            busy = any(job["type"] == JobType.SYNC_EMPLOYEES for job in self.services.db.active_jobs())
            if busy:
                log.warning("Синхронизация сотрудников по расписанию пропущена: предыдущая ещё идёт.")
                return
            job_id = self.services.queue.enqueue(
                JobType.SYNC_EMPLOYEES, None, {}, created_by="scheduler")
            log.info("Синхронизация сотрудников по расписанию → задание #%s.", job_id)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка при постановке синхронизации сотрудников")

    def _register_recoverable(self, job_id, job_type, trigger, callback, catch_up, destination=""):
        """Догонять только подтверждённое прежнее расписание. На новом месте отправку не начинать."""
        key = "scheduler_window_" + job_id
        db = self.services.db
        if trigger is None:
            db.delete_meta(key)
            return
        job = self._sched.add_job(callback, trigger, id=job_id, **self._job_kwargs())
        rule = json.dumps([job_type, str(trigger), str(self._timezone()), destination])
        fingerprint = hashlib.sha256(rule.encode()).hexdigest()
        try:
            previous = json.loads(db.get_meta(key) or "{}")
        except ValueError:
            previous = {}
        first = _parse_iso(previous.get("first")) if isinstance(previous, dict) else None
        if first is None or previous.get("rule") != fingerprint:
            if job.next_run_time:
                db.set_meta(key, json.dumps({"rule": fingerprint, "first": job.next_run_time.isoformat()}))
            else:
                db.delete_meta(key)
            return
        if not catch_up or first > datetime.now(timezone.utc):
            return
        # История заданий отличает обычное срабатывание от пропуска при перезапуске.
        last = _parse_iso(db.scalar("SELECT created_at FROM jobs WHERE type=? AND created_by='scheduler' "
                                    "ORDER BY id DESC LIMIT 1", (job_type,)))
        if self._missed(trigger, after=last, first=first) is not None:
            callback()    # повторно проверяет активные задания и настройки

    # -- проверка восстановления (1.21.0) ------------------------------------
    DRILL_JOB_ID = "restore_drill"

    def _reload_history(self, catch_up):
        from ..replica.runner import fingerprint, settings
        cfg = self.services.cfg.section("history")
        spec = cfg.get("cron")
        roots, native = cfg.get("roots"), cfg.get("native")
        trigger = self._cron_trigger(spec, "версий архива") if spec and (roots or native) else None
        self._register_recoverable("archive_history", JobType.HISTORY if roots else JobType.NATIVE,
                                   trigger, self._history_tick, catch_up, (roots, native, cfg.get("heal_live")))
        spec = cfg.get("cold_cron")
        trigger = None
        if spec and roots and self.services.rt("replica", "enabled"):
            trigger = self._cron_trigger(spec, "внешней копии версий")
        destination = (roots, fingerprint(settings(self.services))) if trigger else None
        self._register_recoverable("archive_cold", JobType.COLD, trigger, self._cold_tick, catch_up, destination)

    def _reload_restore_drill(self, catch_up: bool = False) -> None:
        trigger = None
        if self.services.rt("drill", "enabled"):
            trigger = self._cron_trigger(self.services.rt("drill", "cron") or "15 5 1 * *", "проверки восстановления")
        self._register_recoverable(self.DRILL_JOB_ID, JobType.RESTORE_DRILL, trigger, self._fire_restore_drill, catch_up)

    def _fire_restore_drill(self) -> None:
        try:
            if not self.services.rt("scheduler", "enabled") or not self.services.rt("drill", "enabled"):
                return
            if any(job["type"] == JobType.RESTORE_DRILL for job in self.services.db.active_jobs()):
                return
            job_id = self.services.queue.enqueue(JobType.RESTORE_DRILL, None, {}, priority=9, created_by="scheduler")
            log.info("Проверка восстановления по расписанию → задание #%s.", job_id)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка при постановке проверки восстановления")

    # -- ежедневная очистка по срокам хранения -------------------------------
    def _reload_retention_sweep(self) -> None:
        trigger = self._cron_trigger(self.services.rt("retention", "cron") or "30 4 * * *",
                                     "очистки по срокам хранения")
        if trigger is None:
            return
        self._sched.add_job(self._fire_retention_sweep, trigger, id=self.RETENTION_JOB_ID,
                            **self._job_kwargs())

    def _fire_retention_sweep(self) -> list:
        """Поставить задания очистки ящикам, у которых есть что удалить по сроку.

        По заданию на ящик (а не одно общее): так очистка ящика не пересекается
        с его же бэкапом или перешифровкой — очередь не пускает их одновременно.
        """
        from ..queue.jobs import _count_older_than, purge_retention_days, retention_cutoff_iso
        svc = self.services
        created = []
        try:
            active = {(job["account_id"], job["type"]) for job in svc.db.active_jobs()}
            for acc in svc.db.list_accounts():
                days = purge_retention_days(svc, acc)[0]   # с учётом дел «письма по условиям» (1.21.0)
                if days <= 0 or (acc.id, JobType.RETENTION) in active:
                    continue
                if not _count_older_than(svc.db, acc.id, retention_cutoff_iso(days)):
                    continue
                created.append(svc.queue.enqueue(JobType.RETENTION, acc.id, {}, priority=7,
                                                 created_by="scheduler"))
            if created:
                log.info("Очистка по срокам хранения: поставлено заданий %d.", len(created))
        except Exception:  # noqa: BLE001
            log.exception("Ошибка при постановке ежедневной очистки")
        return created

    # -- копия вне сервера и снимок базы ------------------------------------
    REPLICA_JOB_ID = "replica_sync"

    def _reload_replica(self, catch_up: bool = False) -> None:
        """Ежедневно в replica.cron: копия вне сервера (со снимком базы) или только снимок базы."""
        svc = self.services
        try:
            keep = int(svc.rt("replica", "db_snapshot_keep") or 0)
        except (TypeError, ValueError):
            keep = 0
        enabled = bool(svc.rt("replica", "enabled"))
        trigger = None
        destination = ""
        if enabled or keep > 0:
            trigger = self._cron_trigger(svc.rt("replica", "cron") or "0 6 * * *", "копии вне сервера")
        if enabled:
            from ..replica.runner import fingerprint
            keys = ("target", "dir_path", "rsync_dest", "s3_endpoint", "s3_bucket", "s3_prefix")
            destination = (fingerprint({key: svc.rt("replica", key) for key in keys}),
                           bool(svc.rt("replica", "include_db")), keep)
        job_type = JobType.REPLICATE if enabled else JobType.DB_SNAPSHOT
        self._register_recoverable(self.REPLICA_JOB_ID, job_type, trigger, self._fire_replica, catch_up, destination)

    def _fire_replica(self) -> Optional[int]:
        svc = self.services
        try:
            if not svc.rt("scheduler", "enabled"):
                return None
            active = {job["type"] for job in svc.db.active_jobs()}
            if JobType.REPLICATE in active:
                log.warning("Копия вне сервера по расписанию пропущена: предыдущая ещё идёт.")
                return None
            if bool(svc.rt("replica", "enabled")):
                job_id = svc.queue.enqueue(JobType.REPLICATE, None, {}, priority=6, created_by="scheduler")
                log.info("Копия вне сервера по расписанию → задание #%s.", job_id)
                return job_id
            if JobType.DB_SNAPSHOT in active or int(svc.rt("replica", "db_snapshot_keep") or 0) <= 0:
                return None
            from ..replica import snapshots
            age = snapshots.newest_age_s(svc.cfg)
            if age is not None and age < 20 * 3600:
                return None
            return svc.queue.enqueue(JobType.DB_SNAPSHOT, None, {}, priority=6, created_by="scheduler")
        except Exception:  # noqa: BLE001
            log.exception("Ошибка при постановке копии вне сервера")
            return None

    # -- сервер Axigen: сверка по расписанию и проверка состояния -----------
    AXIGEN_SYNC_JOB_ID = "axigen_sync"

    def _reload_axigen_sync(self) -> None:
        svc = self.services
        try:
            if not bool(svc.rt("axigen", "enabled")) or not bool(svc.rt("axigen", "sync_enabled")):
                return
            expr = svc.rt("axigen", "sync_cron") or "40 4 * * *"
        except Exception:  # noqa: BLE001
            return
        trigger = self._cron_trigger(expr, "сверки с Axigen")
        if trigger is None:
            return
        self._sched.add_job(self._fire_axigen_sync, trigger, id=self.AXIGEN_SYNC_JOB_ID, **self._job_kwargs())

    def _fire_axigen_sync(self) -> Optional[int]:
        svc = self.services
        try:
            if any(job["type"] == JobType.AXIGEN_SYNC for job in svc.db.active_jobs()):
                log.warning("Сверка с Axigen по расписанию пропущена: предыдущая ещё идёт.")
                return None
            job_id = svc.queue.enqueue(JobType.AXIGEN_SYNC, None, {"requested_by": "scheduler"}, priority=6,
                                       created_by="scheduler")
            log.info("Сверка с Axigen по расписанию → задание #%s.", job_id)
            return job_id
        except Exception:  # noqa: BLE001
            log.exception("Ошибка при постановке сверки с Axigen")
            return None

    # -- подключённые почтовые серверы: сверка по расписанию каждого подключения ------
    def _reload_mailserver_syncs(self) -> None:
        try:
            from ..mailservers import store as msstore
            conns = msstore.list_servers(self.services.db, enabled_only=True)
        except Exception:  # noqa: BLE001
            return
        for conn in conns:
            if not conn.sync_enabled:
                continue
            trigger = self._cron_trigger(conn.sync_cron or "50 4 * * *", f"сверки «{conn.name}»")
            if trigger is None:
                continue
            self._sched.add_job(self._fire_mailserver_sync, trigger, args=[conn.id], id=f"mailserver_sync_{conn.id}",
                                **self._job_kwargs())

    def _fire_mailserver_sync(self, server_id: int) -> Optional[int]:
        svc = self.services
        try:
            for job in svc.db.active_jobs():
                if job["type"] == JobType.SERVER_SYNC and json.loads(job["params"] or "{}").get("server_id") == server_id:
                    log.warning("Сверка с почтовым сервером №%s по расписанию пропущена: предыдущая ещё идёт.",
                                server_id)
                    return None
            job_id = svc.queue.enqueue(JobType.SERVER_SYNC, None, {"server_id": server_id, "requested_by": "scheduler"},
                                       priority=6, created_by="scheduler")
            log.info("Сверка с почтовым сервером №%s по расписанию → задание #%s.", server_id, job_id)
            return job_id
        except Exception:  # noqa: BLE001
            log.exception("Ошибка при постановке сверки с почтовым сервером №%s", server_id)
            return None

    def _mailservers_monitor_tick(self) -> None:
        try:
            from ..mailservers.monitor import tick
            tick(self.services)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка проверки состояния почтовых серверов")

    def _axigen_monitor_tick(self) -> None:
        try:
            from ..axigen.monitor import tick
            tick(self.services)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка проверки состояния сервера Axigen")

    # -- еженедельная сводка ----------------------------------------------
    SUMMARY_JOB_ID = "weekly_summary"

    def _reload_summary(self) -> None:
        svc = self.services
        if not bool(svc.rt("notifications", "enabled")) or not bool(svc.rt("notifications", "summary_enabled")):
            return
        trigger = self._cron_trigger(svc.rt("notifications", "summary_cron") or "0 8 * * 1", "сводки")
        if trigger is None:
            return
        self._sched.add_job(self._fire_summary, trigger, id=self.SUMMARY_JOB_ID, **self._job_kwargs())

    def _fire_summary(self) -> None:
        try:
            from ..monitoring import send_weekly_summary
            result = send_weekly_summary(self.services)
            if result["ok"]:
                log.info("Сводка отправлена: %s", result["subject"])
        except Exception:  # noqa: BLE001
            log.exception("Ошибка при отправке сводки")

    # -- расписания из таблицы ----------------------------------------------
    def _add_job(self, row, catch_up: bool = False) -> None:
        trigger = self._build_trigger(row)
        job = self._sched.add_job(self._fire, trigger, args=[row["id"]], id=f"sched_{row['id']}",
                                  **self._job_kwargs())
        if job.next_run_time:
            self.services.db.set_schedule_runtimes(row["id"], next_run=job.next_run_time.isoformat())
        if catch_up:
            self._catch_up(row, trigger)

    def _catch_up(self, row, trigger) -> None:
        """Догнать запуск, пропущенный, пока служба была выключена.

        Расписания живут в памяти процесса, и после перезагрузки сервера в
        02:05 ночное копирование на 02:00 раньше просто пропадало до следующей
        ночи — хотя настройка «Допуск на пропуск запуска» обещала обратное.
        Запускаем ОДИН раз, если пропущенное время укладывается в допуск и
        расписание с тех пор не срабатывало.
        """
        last_run = _parse_iso(row["last_run"])
        created = _parse_iso(row["created_at"]) if "created_at" in row.keys() else None
        missed = self._missed(trigger, after=last_run or created)
        if missed is None:
            return
        log.warning("Расписание #%s: запуск на %s пропущен (служба не работала) — выполняем сейчас.",
                    row["id"], missed.astimezone(self._timezone()).strftime("%d.%m %H:%M"))
        self._fire(row["id"])

    def _missed(self, trigger, *, after: Optional[datetime], first: Optional[datetime] = None):
        """Ищем первый момент *после* отработанного, даже если в допуск попало несколько запусков."""
        grace = int(self.services.rt("scheduler", "misfire_grace_time_s") or 3600)
        now = datetime.now(timezone.utc)
        since = now - timedelta(seconds=grace)
        if first is not None:
            since = max(since, first)
        if after is not None:
            if after >= now:
                return None
            since = max(since, after.astimezone(timezone.utc) + timedelta(microseconds=1))
        try:
            missed = trigger.get_next_fire_time(None, since)
        except Exception:  # noqa: BLE001
            log.exception("Не удалось определить пропущенный запуск")
            return None
        return missed if missed is not None and since <= missed <= now else None

    def _build_trigger(self, row):
        kind = row["kind"]
        tz = self._timezone()
        if kind == ScheduleKind.CRON:
            expr = (row["cron_expr"] or "").strip()
            parts = expr.split()
            if len(parts) != 5:
                raise ValidationError(f"Некорректное cron-выражение: «{expr}» (нужно 5 полей).",
                                      hint="Пример: «0 3 * * *» — каждый день в 03:00.")
            try:
                return crontab_trigger(expr, timezone=tz)
            except ValueError as exc:
                raise ValidationError(f"Некорректное cron-выражение: «{expr}» ({exc}).",
                                      hint="Пример: «0 3 * * *» — каждый день в 03:00.") from exc
        if kind == ScheduleKind.INTERVAL:
            secs = int(row["interval_seconds"] or 0)
            if secs < 60:
                raise ValidationError("Интервал не может быть меньше 60 секунд.")
            # Отсчёт ведём от последнего ФАКТИЧЕСКОГО запуска, а у нового
            # расписания — от времени его создания: reload() вызывается при
            # каждом сохранении настроек, и триггер «с нуля» обнулял бы таймер —
            # суточное расписание при ежедневных правках не срабатывало бы никогда.
            start = self._interval_start(row, tz)
            if start is not None:
                return IntervalTrigger(seconds=secs, timezone=tz, start_date=start)
            return IntervalTrigger(seconds=secs, timezone=tz)
        raise ValidationError(f"Неизвестный тип расписания: {kind}")

    def _interval_start(self, row, tz) -> Optional[datetime]:
        """Точка отсчёта interval-расписания: последний запуск или создание."""
        keys = row.keys() if hasattr(row, "keys") else ()
        for name in ("last_run", "created_at"):
            if name in keys:
                dt = _parse_iso(row[name])
                if dt is not None:
                    return dt.astimezone(tz)
        return None

    # -- срабатывание --------------------------------------------------------
    def _fire(self, schedule_id: int) -> None:
        svc = self.services
        try:
            row = svc.db.get_schedule(schedule_id)
            if row is None or not row["enabled"]:
                return
            job_type = row["job_type"] or JobType.BACKUP
            try:
                options = json.loads(row["options"] or "{}")
            except (TypeError, ValueError):
                options = {}
            now = datetime.now(self._timezone()).isoformat()
            account_id = row["account_id"]
            if account_id is not None:
                acc = svc.db.get_account(account_id)
                if acc is None:
                    return
                if job_type in _IMAP_JOB_TYPES:
                    reason = ""
                    if not acc.enabled:
                        reason = "копирование ящика выключено"
                    elif acc.auth_type == AuthType.OAUTH2 and not acc.oauth_refresh_token:
                        reason = "не задан refresh-токен OAuth2"
                    elif not account_has_credentials(acc):
                        reason = "у ящика не задан пароль"
                    if reason:
                        # Каждую ночь входить на сервер с пустым паролем — это
                        # неудачный LOGIN с адреса архива, и fail2ban почтового
                        # сервера рано или поздно забанит его целиком.
                        log.info("Расписание #%s пропущено: %s («%s»).", schedule_id, reason, acc.name)
                        svc.db.set_schedule_runtimes(schedule_id, last_run=now)
                        return
                # Не ставим второе такое же задание, если предыдущее ещё в очереди
                # или выполняется: на 500 ящиках при двух воркерах ночные задания
                # иначе копились быстрее, чем выполнялись.
                busy = any(job["account_id"] == account_id and job["type"] == job_type
                           for job in svc.db.active_jobs())
                if busy:
                    log.warning("Расписание #%s пропущено: задание «%s» по этому ящику уже "
                                "в очереди или выполняется.", schedule_id, job_type)
                    svc.db.set_schedule_runtimes(schedule_id, last_run=now)
                    return
            elif job_type == JobType.SERVER_ACTION:
                # Действие с ящиками на сервере по расписанию: прежний запуск этого же расписания ещё
                # в очереди или идёт — второй не ставим (иначе при долгой очистке запуски копились бы).
                def _same(job) -> bool:
                    try:
                        return json.loads(job["params"] or "{}").get("schedule_id") == schedule_id
                    except (TypeError, ValueError):
                        return False
                if any(job["type"] == JobType.SERVER_ACTION and _same(job) for job in svc.db.active_jobs()):
                    log.warning("Расписание #%s пропущено: его прежний запуск ещё в очереди или выполняется.",
                                schedule_id)
                    svc.db.set_schedule_runtimes(schedule_id, last_run=now)
                    return
            elif job_type == JobType.BACKUP_ALL:
                # Проход по всем ящикам по очереди может идти дольше интервала
                # между запусками: второй такой же проход не ставим, прежний
                # просто продолжает работу. Проход по ВЫБРАННЫМ ящикам (групповое
                # действие) общему не мешает: он встанет в очередь следом.
                from ..queue.jobs import is_global_pass
                if any(is_global_pass(job) for job in svc.db.active_jobs()):
                    log.warning("Расписание #%s пропущено: копирование всех ящиков по очереди ещё идёт "
                                "или стоит в очереди.", schedule_id)
                    svc.db.set_schedule_runtimes(schedule_id, last_run=now)
                    return
            max_attempts = (int(svc.rt("backup", "retry_attempts") or 1)
                            if job_type in (JobType.BACKUP, JobType.BACKUP_ALL) else 1)
            try:
                priority = int(options.get("priority", 5))
            except (TypeError, ValueError):
                priority = 5
            job_id = svc.queue.enqueue(job_type, account_id, options, priority=priority,
                                       max_attempts=max_attempts, created_by="scheduler")
            svc.db.set_schedule_runtimes(schedule_id, last_run=now)
            job = self._sched.get_job(f"sched_{schedule_id}") if self._sched else None
            if job and job.next_run_time:
                svc.db.set_schedule_runtimes(schedule_id, next_run=job.next_run_time.isoformat())
            log.info("Расписание #%s сработало → задание #%s (%s).", schedule_id, job_id, job_type)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка при срабатывании расписания #%s", schedule_id)

    def next_run_of(self, job_id: str) -> Optional[str]:
        """Когда сработает служебное задание планировщика (retention_sweep, replica_sync …)."""
        if not self._sched or not self._enabled:
            return None
        job = self._sched.get_job(job_id)
        return job.next_run_time.isoformat() if job and job.next_run_time else None

    def next_run_for(self, schedule_id: int) -> Optional[str]:
        if not self._sched or not self._enabled:
            return None
        job = self._sched.get_job(f"sched_{schedule_id}")
        return job.next_run_time.isoformat() if job and job.next_run_time else None

    def _search_index_tick(self) -> Optional[int]:
        svc = self.services
        try:
            if not bool(svc.rt("search", "enabled")):
                return None
            from ..search import deferred_pending, fts_available, pending_count, refreshing
            from ..semantic import needs_pass as semantic_pending
            if not fts_available(svc.db):
                return None
            active = {job["type"] for job in svc.db.active_jobs()}
            pending = (svc.db.scalar("SELECT 1 FROM search_state WHERE stage<0 LIMIT 1")
                       if svc.cfg.get("search", "defer_attachments") else pending_count(svc.db))
            job_id = None
            if JobType.SEARCH_INDEX not in active and (pending or refreshing(svc.db) or semantic_pending(svc)):
                job_id = svc.queue.enqueue(JobType.SEARCH_INDEX, None, {}, priority=8, created_by="scheduler")
            if JobType.SEARCH_ATTACH not in active and deferred_pending(svc):
                attachment_job = svc.queue.enqueue(JobType.SEARCH_ATTACH, None, {}, priority=8, created_by="scheduler")
                return job_id or attachment_job
            return job_id
        except Exception:  # noqa: BLE001
            log.exception("Ошибка при постановке индексации поиска")
            return None

    def _reply_index_tick(self) -> Optional[int]:
        """Индекс ответов на письма: новые письма — в индекс (раздел «Ответы на письма»)."""
        svc = self.services
        try:
            if not bool(svc.rt("replies", "enabled")):
                return None
            from ..replies import needs_pass
            if not needs_pass(svc):
                from .. import insights
                insights.refresh(svc)
                return None
            if any(job["type"] == JobType.REPLY_INDEX for job in svc.db.active_jobs()):
                return None
            return svc.queue.enqueue(JobType.REPLY_INDEX, None, {}, priority=9, created_by="scheduler")
        except Exception:  # noqa: BLE001
            log.exception("Ошибка при постановке индекса ответов")
            return None

    def _report_tick(self) -> None:
        if self.services.rt("scheduler", "enabled"):
            from ..reports import dispatch
            dispatch(self.services)

    def _history_tick(self) -> None:
        if self.services.rt("scheduler", "enabled"):
            from ..recovery import schedule
            schedule(self.services)

    def _cold_tick(self) -> None:
        if self.services.rt("scheduler", "enabled"):
            from ..recovery import schedule_cold
            schedule_cold(self.services)

    def _webmail_tick(self) -> None:
        """Почтовый клиент: письма, запланированные к отправке, отложенные письма, правила сортировки."""
        try:
            from ..webmail_tools import tick
            tick(self.services)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка почтового клиента (планировщик)")

    # -- обслуживание --------------------------------------------------------
    def _maintenance(self) -> None:
        try:
            from ..maintenance import run_maintenance
            run_maintenance(self.services)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка служебного обслуживания")
