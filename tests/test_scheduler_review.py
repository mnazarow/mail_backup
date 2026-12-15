# ruff: noqa: F811 -- импортированные фикстуры pytest
"""Пропуски расписаний и защита от повторов. Без запуска потоков, обработчиков и сети."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from review_fixtures import cfg, services  # noqa: F401

from mailarchiver import models, util
from mailarchiver.errors import ValidationError
from mailarchiver.models import JobStatus, JobType
from mailarchiver.scheduler import scheduler


class Clock(datetime):
    instant: datetime

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)


class Timetable:
    """Регистрация настоящих триггеров APScheduler с фиксированным временем."""

    def __init__(self, timezone):
        self.jobs = {}
        self.running = False

    def start(self):
        self.running = True

    def shutdown(self, wait):
        self.running = False

    def get_jobs(self):
        return list(self.jobs.values())

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def remove_job(self, job_id):
        self.jobs.pop(job_id)

    def add_job(self, callback, trigger, id, **kw):
        nxt = kw.pop("next_run_time", None) or trigger.get_next_fire_time(None, Clock.instant)
        job = SimpleNamespace(id=id, next_run_time=nxt, callback=callback, **kw)
        self.jobs[id] = job
        return job


@pytest.fixture
def svc(services, monkeypatch):
    Clock.instant = datetime(2033, 1, 1, 5, 0, 15, tzinfo=timezone.utc)
    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(util, "datetime", Clock)
    monkeypatch.setattr(scheduler, "BackgroundScheduler", Timetable)
    services.set_rt("scheduler", "timezone", "UTC")
    services.set_rt("scheduler", "misfire_grace_time_s", 3600)
    services.set_rt("replica", "cron", "15 5 * * *")
    services.set_rt("drill", "cron", "15 5 1 * *")
    yield services
    services.scheduler.stop()


def queued(svc):
    return sorted(job["type"] for job in svc.db.active_jobs())


@pytest.mark.parametrize("kind", ["cron", "interval"])
def test_one_catch_up_after_several_intervals_and_recent_success(svc, kind):
    aid = svc.db.create_account(models.Account(name="Box", host="mx.invalid", username="u", password="dummy"))
    sid = svc.db.create_schedule(aid, kind, JobType.BACKUP, "*/15 * * * *", 900, options={"priority": 3})
    svc.db.set_schedule_runtimes(sid, last_run=Clock.instant.isoformat())
    Clock.instant += timedelta(minutes=50)
    svc.scheduler.start()
    assert queued(svc) == [JobType.BACKUP]
    job = svc.db.active_jobs()[0]
    assert job["account_id"] == aid and job["priority"] == 3 and job["created_by"] == "scheduler"
    assert job["max_attempts"] == svc.rt("backup", "retry_attempts")
    assert svc.scheduler.next_run_for(sid) == svc.db.get_schedule(sid)["next_run"]
    svc.db.finish_job(job["id"], JobStatus.SUCCESS)
    svc.scheduler.reload(catch_up=True)
    assert not queued(svc)


@pytest.mark.parametrize(("minutes", "seconds", "due"), [(14, 0, False), (75, -15, True), (75, -14, False)])
def test_catch_up_window_includes_its_first_second(svc, minutes, seconds, due):
    svc.db.create_schedule(None, "cron", JobType.BACKUP_ALL, "15 5 * * *")
    Clock.instant += timedelta(minutes=minutes, seconds=seconds)
    svc.scheduler.start()
    assert queued(svc) == ([JobType.BACKUP_ALL] if due else [])


@pytest.mark.parametrize("enabled", [True, False])
def test_restart_catches_up_only_previously_registered_drill_and_replica(svc, enabled):
    svc.set_rt("replica", "enabled", enabled)
    svc.scheduler.start()
    assert not queued(svc)
    assert svc.scheduler.next_run_of("restore_drill")
    svc.scheduler.stop()
    Clock.instant += timedelta(minutes=20)
    svc.scheduler.start()
    expected = JobType.REPLICATE if enabled else JobType.DB_SNAPSHOT
    assert queued(svc) == sorted([expected, JobType.RESTORE_DRILL])
    svc.scheduler.reload(catch_up=True)
    assert len(queued(svc)) == 2
    for job in svc.db.active_jobs():
        svc.db.finish_job(job["id"], JobStatus.SUCCESS)
    svc.scheduler.stop()
    Clock.instant += timedelta(minutes=2)
    svc.scheduler.start()
    assert not queued(svc)


def test_no_backfill_for_newly_enabled_or_changed_settings(svc):
    svc.set_rt("replica", "enabled", True)
    svc.scheduler.start()
    svc.set_rt("scheduler", "enabled", False)
    svc.scheduler.reload()
    assert not svc.scheduler.running()
    assert set(svc.scheduler._sched.jobs) == set(svc.scheduler.ALWAYS_JOBS)
    Clock.instant += timedelta(minutes=20)
    svc.set_rt("scheduler", "enabled", True)
    svc.scheduler.reload()
    assert svc.scheduler.running() and not queued(svc)
    svc.scheduler.stop()
    svc.set_rt("replica", "cron", "19 5 * * *")
    svc.set_rt("drill", "cron", "18 5 * * *")
    svc.scheduler.start()
    assert not queued(svc)
    svc.scheduler.stop()
    Clock.instant += timedelta(minutes=90)
    svc.scheduler.start()
    assert not queued(svc)


def test_active_and_recent_jobs_are_not_repeated(svc):
    svc.scheduler.start()
    svc.scheduler._fire_restore_drill()
    svc.scheduler._fire_restore_drill()
    first = svc.scheduler._fire_replica()
    assert first and svc.scheduler._fire_replica() is None
    assert queued(svc) == sorted([JobType.RESTORE_DRILL, JobType.DB_SNAPSHOT])
    svc.scheduler.stop()
    Clock.instant += timedelta(minutes=30)
    svc.scheduler.start()
    assert len(queued(svc)) == 2
    svc.db.finish_job(first, JobStatus.SUCCESS)
    from mailarchiver.replica import snapshots
    snapshots.make_snapshot(svc)
    assert svc.scheduler._fire_replica() is None


def test_disabled_tasks_and_invalid_cron_do_not_displace_service_jobs(svc):
    svc.set_rt("replica", "db_snapshot_keep", 0)
    svc.set_rt("drill", "enabled", False)
    svc.scheduler.start()
    assert not svc.scheduler.next_run_of("restore_drill")
    assert not svc.scheduler.next_run_of("replica_sync")
    assert svc.scheduler.next_run_of("maintenance")
    assert svc.scheduler._cron_trigger("1 2", "проверки") is None
    assert svc.scheduler._cron_trigger("99 2 * * *", "проверки") is None
    with pytest.raises(ValidationError):
        svc.scheduler._build_trigger({"kind": "interval", "interval_seconds": 59})
    with pytest.raises(ValidationError):
        svc.scheduler._build_trigger({"kind": "cron", "cron_expr": "99 5 * * *"})
    with pytest.raises(ValidationError):
        svc.scheduler._build_trigger({"kind": "broken"})


@pytest.mark.parametrize("options", [{"enabled": False}, {"password": ""},
                                     {"auth_type": models.AuthType.OAUTH2, "oauth_refresh_token": ""}])
def test_disabled_or_incomplete_account_never_enqueues_backup(svc, options):
    account = dict(name="Box", username="test@example.invalid", password="dummy", host="example.invalid")
    aid = svc.db.create_account(models.Account(**{**account, **options}))
    sid = svc.db.create_schedule(aid, "cron", JobType.BACKUP, "10 5 * * *")
    svc.scheduler._fire(sid)
    assert not queued(svc)
    assert svc.db.get_schedule(sid)["last_run"] == Clock.instant.isoformat()


def test_duplicate_scheduled_backup_and_bulk_server_operations(svc):
    account = models.Account(name="Box", username="test@example.invalid", password="dummy", host="example.invalid")
    aid = svc.db.create_account(account)
    sid = svc.db.create_schedule(aid, "cron", JobType.BACKUP, "10 5 * * *")
    action = svc.db.create_schedule(None, "cron", JobType.SERVER_ACTION, "30 4 * * *")
    svc.db.update_schedule(action, options={"schedule_id": action})
    for _ in range(2):
        svc.scheduler._fire(sid)
        svc.scheduler._fire(action)
        svc.scheduler._fire_mailserver_sync(10)
        svc.scheduler._fire_axigen_sync()
        svc.scheduler._fire_employees_sync()
    svc.scheduler._fire_mailserver_sync(11)
    assert queued(svc) == sorted([JobType.BACKUP, JobType.SERVER_ACTION, JobType.SERVER_SYNC,
                                  JobType.SERVER_SYNC, JobType.AXIGEN_SYNC, JobType.SYNC_EMPLOYEES])


def test_changed_destination_or_broken_history_never_causes_dispatch(svc, tmp_path):
    svc.set_rt("replica", "enabled", True)
    svc.set_rt("replica", "dir_path", str(tmp_path / "before"))
    svc.scheduler.start()
    svc.scheduler.stop()
    Clock.instant += timedelta(minutes=20)
    svc.set_rt("replica", "dir_path", str(tmp_path / "after"))
    svc.db.set_meta("scheduler_window_restore_drill", "invalid")
    svc.scheduler.start()
    assert not queued(svc)
    assert svc.scheduler._fire_replica()
    assert not svc.scheduler._fire_replica()
    assert queued(svc) == [JobType.REPLICATE]


def test_disabled_before_callback_prevents_stale_dispatch(svc):
    svc.scheduler.start()
    replica = svc.scheduler._sched.get_job("replica_sync").callback
    drill = svc.scheduler._sched.get_job("restore_drill").callback
    svc.set_rt("replica", "db_snapshot_keep", 0)
    svc.set_rt("drill", "enabled", False)
    replica()
    drill()
    assert not queued(svc)
    svc.set_rt("replica", "enabled", True)
    svc.set_rt("drill", "enabled", True)
    svc.set_rt("scheduler", "enabled", False)
    replica()
    drill()
    assert not queued(svc)


def test_time_zone_and_nonexistent_schedules_do_not_block_other_jobs(svc):
    svc.set_rt("scheduler", "timezone", "Asia/Yekaterinburg")
    svc.db.create_schedule(None, "cron", JobType.BACKUP_ALL, "invalid")
    sid = svc.db.create_schedule(None, "cron", JobType.BACKUP_ALL, "10 10 * * *")
    Clock.instant += timedelta(minutes=11)
    svc.scheduler.start()
    assert queued(svc) == [JobType.BACKUP_ALL]
    assert svc.db.get_schedule(sid)["last_run"].endswith("+05:00")
    svc.scheduler._fire(sid)
    assert len(queued(svc)) == 1
    svc.db.delete_schedule(sid)
    svc.scheduler._fire(sid)
    assert len(queued(svc)) == 1


def test_queue_error_keeps_backup_eligible_for_catch_up(svc, monkeypatch):
    sid = svc.db.create_schedule(None, "cron", JobType.BACKUP_ALL, "10 5 * * *")
    Clock.instant += timedelta(minutes=11)

    def unavailable(*args, **kwargs):
        raise OSError("queue unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(svc.queue, "enqueue", unavailable)
        svc.scheduler.start()
    assert not svc.db.get_schedule(sid)["last_run"]
    assert not queued(svc)
    svc.scheduler.reload(catch_up=True)
    assert queued(svc) == [JobType.BACKUP_ALL]


def test_retention_only_queues_eligible_accounts_once(svc, monkeypatch):
    from mailarchiver.queue import jobs
    ids = [svc.db.create_account(models.Account(name=name, username=name, host="test.invalid", password="dummy"))
           for name in ("held", "recent", "old")]
    monkeypatch.setattr(jobs, "purge_retention_days", lambda _, acc: (0 if acc.id == ids[0] else 30, ""))
    monkeypatch.setattr(jobs, "_count_older_than", lambda db, aid, cutoff: int(aid != ids[1]))
    svc.scheduler.start()
    (retention,) = svc.scheduler._fire_retention_sweep()
    assert svc.db.get_job(retention)["account_id"] == ids[2]
    assert svc.scheduler._fire_retention_sweep() == []
    assert queued(svc) == [JobType.RETENTION]


def test_index_ticks_skip_empty_disabled_and_duplicate_work(svc, monkeypatch):
    from mailarchiver import replies, search
    svc.set_rt("search", "enabled", False)
    svc.set_rt("replies", "enabled", False)
    tasks = [svc.scheduler._search_index_tick, svc.scheduler._reply_index_tick]
    assert [task() for task in tasks] == [None, None]
    svc.set_rt("search", "enabled", True)
    svc.set_rt("replies", "enabled", True)
    monkeypatch.setattr(search, "fts_available", lambda db: True)
    monkeypatch.setattr(search, "pending_count", lambda db: 0)
    monkeypatch.setattr(replies, "needs_pass", lambda svc: False)
    assert [task() for task in tasks] == [None, None]
    monkeypatch.setattr(search, "pending_count", lambda db: 2)
    monkeypatch.setattr(replies, "needs_pass", lambda svc: True)
    assert all(task() for task in tasks)
    assert [task() for task in tasks] == [None, None]
    assert queued(svc) == sorted([JobType.REPLY_INDEX, JobType.SEARCH_INDEX])


def test_external_integrations_only_registered_when_enabled(svc, monkeypatch):
    from mailarchiver.mailservers import store
    connections = [SimpleNamespace(id=sid, sync_enabled=enabled, sync_cron="35 5 * * *", name=f"server-{sid}")
                   for sid, enabled in [(12, True), (23, False)]]
    monkeypatch.setattr(store, "list_servers", lambda db, enabled_only: connections)
    svc.set_rt("employees", "sync_enabled", True)
    svc.set_rt("notifications", "enabled", True)
    svc.set_rt("notifications", "summary_enabled", True)
    svc.set_rt("axigen", "enabled", True)
    svc.set_rt("axigen", "sync_enabled", True)
    svc.scheduler.start()
    assert all(svc.scheduler.next_run_of(name) for name in (
        "mailserver_sync_12", "employees_sync", "axigen_sync", "weekly_summary"))
    assert not svc.scheduler.next_run_of("mailserver_sync_23")
    assert not queued(svc)


@pytest.mark.parametrize("kind", ["versions", "native", "cold"])
def test_history_catches_up_once_after_downtime(svc, tmp_path, kind):
    aid = svc.db.create_account(models.Account(name="History", username="h@example.test", host="example.test"))
    settings = svc.cfg.data["history"]
    if kind != "native":
        settings["roots"] = [str(tmp_path / "archive")]
    if kind == "cold":
        svc.set_rt("replica", "enabled", True)
        svc.set_rt("replica", "dir_path", str(tmp_path / "external"))
        settings["cold_cron"] = "4 5 * * *"
    else:
        settings["cron"] = "4 5 * * *"
        if kind == "native":
            settings["native"] = [f"{aid}:acl"]
    svc.scheduler.start()
    svc.scheduler.stop()
    Clock.instant += timedelta(minutes=6)
    svc.scheduler.start()
    assert queued(svc) == [dict(versions=JobType.HISTORY, native=JobType.NATIVE, cold=JobType.COLD)[kind]]
    for entry in svc.db.active_jobs():
        svc.db.finish_job(entry["id"], JobStatus.SUCCESS)
    svc.scheduler.reload(catch_up=True)
    assert not queued(svc)


def test_history_change_cancels_catch_up(svc, tmp_path):
    svc.db.create_account(models.Account(name="History", username="h@example.test", host="example.test"))
    settings = svc.cfg.data["history"]
    settings.update(roots=[str(tmp_path / "archive")], cron="4 5 * * *")
    svc.scheduler.start()
    svc.scheduler.stop()
    Clock.instant += timedelta(minutes=6)
    settings["roots"] = [str(tmp_path / "other")]
    svc.scheduler.start()
    assert not queued(svc)
