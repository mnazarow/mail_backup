"""Сведения о фактическом составе внешней копии при сбоях и параллельных захватах."""
import json
from pathlib import Path

import pytest
from test_history import account, mail
from test_replica import _use_dir

from mailarchiver import recovery
from mailarchiver.errors import ValidationError
from mailarchiver.models import JobStatus, JobType
from mailarchiver.queue.jobs import JobContext
from mailarchiver.replica import cold, history, runner


@pytest.fixture
def archive(services, tmp_path):
    svc = services
    root, dest = tmp_path / "versions", tmp_path / "replica"
    root.mkdir()
    dest.mkdir()
    svc.cfg.data["history"].update(roots=[str(root)], cold_cron="10 3 * * *")
    _use_dir(svc, str(dest), enabled=True)
    runner.prepare_target(svc)
    first, second = account(svc, "first"), account(svc, "second")
    for aid in (first, second):
        mail(svc, aid, 1)
    return svc, root, next(iter(recovery.roots(svc))), first, second


def _job(svc):
    jid = recovery.schedule_cold(svc)
    params = json.loads(svc.db.get_job(jid)["params"])
    return JobContext(svc, jid, JobType.COLD, None, params)


def _coverage(svc, key):
    return {item["id"]: item["versions"][key]["cold"] for item in recovery.health(svc)["accounts"]}


def test_unreadable_account_does_not_publish_subset(archive, monkeypatch):
    svc, root, key, first, second = archive
    for aid in (first, second):
        history.capture(svc, root, aid)
    blocked = root / history._VAULT / "points" / str(second)
    original = Path.iterdir

    def fail(path):
        if path == blocked:
            raise PermissionError("offline")
        return original(path)

    monkeypatch.setattr(Path, "iterdir", fail)
    with pytest.raises(PermissionError):
        cold.push(svc, key, apply=True)
    assert not cold.snapshots(svc, key)


def test_actual_latest_points_not_transfer_time_or_later_capture(archive, monkeypatch):
    svc, root, key, first, second = archive
    old = history.capture(svc, root, first)
    ctx = _job(svc)
    real_create = cold._create
    late = {}

    def create(remote, name, data):
        if not late:
            late[first] = history.capture(svc, root, first)
            late[second] = history.capture(svc, root, second)
        real_create(remote, name, data)

    monkeypatch.setattr(cold, "_create", create)
    assert recovery.run_cold(ctx)["final_status"] == JobStatus.SUCCESS
    records = _coverage(svc, key)
    assert records[second] is None
    assert records[first]["point"] == old["point"]
    assert records[first]["created_at"] == old["created_at"] < records[first]["transferred_at"]
    assert records[first]["snapshot"] == cold.snapshots(svc, key)[0]["snapshot"]
    recovery.run_cold(ctx)
    records = _coverage(svc, key)
    for aid in (first, second):
        assert records[aid]["point"] == late[aid]["point"]
        assert records[aid]["created_at"] == late[aid]["created_at"]
    svc.db.execute("UPDATE accounts SET host='changed.invalid' WHERE id=?", (first,))
    assert _coverage(svc, key) == {first: None, second: records[second]}
    _use_dir(svc, str(root.parent / "elsewhere"))
    assert not any(_coverage(svc, key).values())


def test_no_assumption_from_legacy_timestamp_or_changed_target(archive):
    svc, root, key, first, _ = archive
    history.capture(svc, root, first)
    svc.db.set_meta("history_cold_" + key, svc.now_iso())
    assert not any(_coverage(svc, key).values())
    with pytest.raises(ValidationError):
        cold.push(svc, key, apply=True, expected_target="wrong")
    assert not cold.snapshots(svc, key)
    capture_ids = recovery.schedule(svc)
    ctx = _job(svc)
    assert all(svc.db.get_job(j)["priority"] < svc.db.get_job(ctx.job_id)["priority"] for j in capture_ids)


def test_health_checks_marker_after_first_capture_without_writing(archive):
    svc, root, key, first, _ = archive
    assert recovery.health(svc)["history"][0]["available"] and not list(root.iterdir())
    history.capture(svc, root, first)
    recovery.run_cold(_job(svc))
    before = _coverage(svc, key)
    root.rename(root.with_name("detached"))
    root.mkdir()
    assert not recovery.health(svc)["history"][0]["available"]
    assert not list(root.iterdir())
    assert before[first] and _coverage(svc, key) == before
