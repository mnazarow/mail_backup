"""План распределения работает только с очередью, без IMAP."""
import json

import pytest
from test_quarantine import _acc

from mailarchiver.errors import StorageError, ValidationError
from mailarchiver.models import JobStatus, JobType
from mailarchiver.native.distribute import _owner, distribute, main
from mailarchiver.replica.history import store_lock


def test_rendezvous_stability_and_different_local_ids(services):
    svc = services
    svc.set_rt("scheduler", "enabled", False)
    for n in range(100):
        domain = f"d{n}.example"
        assert _owner(domain, 5) in (_owner(domain, 4), 5)
    one = _acc(svc, "one", username="one@COMPANY.example")
    two = _acc(svc, "two", username="two@company.example.")
    first = distribute(svc, worker=1, workers=3)
    assert first["assigned"][0]["owner"] == first["assigned"][1]["owner"]
    owner = first["assigned"][0]["owner"]
    svc.db.execute("UPDATE accounts SET username='other@company.example' WHERE id=?", (one,))
    three = _acc(svc, "three", username="one@company.example")
    _acc(svc, "new", username="new@new.example")
    plans = [distribute(svc, worker=i, workers=3, per_domain=3) for i in range(1, 4)]
    for idx, plan in enumerate(plans, 1):
        assert plan["assigned"][2]["owner"] == owner
        if idx != owner:
            assert not set(plan["selected"]).intersection([one, two, three])
    assert not svc.db.active_jobs()


def test_domain_and_queue_limits_and_replay(services):
    svc = services
    svc.set_rt("scheduler", "enabled", False)
    ids = [_acc(svc, name, username=name+"@example.test") for name in ("a", "b", "c")]
    other = _acc(svc, "d", username="d@other.test")
    _acc(svc, "disabled", enabled=False)
    svc.set_rt("backup", "max_concurrent_jobs", 3)
    args = dict(worker=1, workers=1)
    plan = distribute(svc, **args)
    assert set(plan["selected"]) == {ids[0], other}
    assert not svc.db.active_jobs()
    confirmed = dict(apply=True, confirm=plan["confirm"])
    with pytest.raises(StorageError), store_lock(svc.cfg.data_dir, exclusive=True):
        distribute(svc, **args, **confirmed)
    with pytest.raises(ValidationError):
        distribute(svc, **args, **confirmed, per_domain=2)
    assert len(distribute(svc, **args, **confirmed)["jobs"]) == 2
    assert all(job["type"] == JobType.BACKUP and not json.loads(job["params"]) for job in svc.db.active_jobs())
    with pytest.raises(ValidationError):
        distribute(svc, **args, **confirmed)
    assert not distribute(svc, **args)["selected"]
    for job in svc.db.active_jobs():
        svc.db.finish_job(job["id"], JobStatus.SUCCESS)
    assert distribute(svc, **args)["selected"] == [ids[1]]
    assert distribute(svc, **args, per_domain=3)["selected"] == ids[1:]


def test_global_job_scheduler_and_duplicate_login(services):
    svc = services
    _acc(svc, "one", username="one@company.test")
    args = dict(worker=1, workers=1)
    svc.set_rt("scheduler", "enabled", True)
    plan = distribute(svc, **args)
    assert plan["blocked"] == ["scheduler"]
    with pytest.raises(ValidationError):
        distribute(svc, **args, apply=True, confirm=plan["confirm"])
    svc.set_rt("scheduler", "enabled", False)
    jid = svc.db.enqueue_job(JobType.BACKUP_ALL, None, {})
    assert "global_job" in distribute(svc, **args)["blocked"]
    svc.db.finish_job(jid, JobStatus.CANCELLED)
    _acc(svc, "duplicate", username="ONE@Company.test")
    with pytest.raises(ValidationError, match="Повторный"):
        distribute(svc, **args)


def test_apply_cli_and_rollback(services, monkeypatch, capsys):
    svc = services
    svc.set_rt("scheduler", "enabled", False)
    _acc(svc, "first")
    _acc(svc, "second")
    args = ["--worker", "1", "--workers", "1", "--per-domain", "2"]
    assert main(args) == 0
    token = json.loads(capsys.readouterr().out)["confirm"]
    original = svc.db.enqueue_job

    def fail(*a, **kw):
        original(*a, **kw)
        raise OSError()

    with monkeypatch.context() as patch:
        patch.setattr(svc.db, "enqueue_job", fail)
        with pytest.raises(OSError):
            distribute(svc, worker=1, workers=1, per_domain=2, confirm=token, apply=True)
    assert not svc.db.active_jobs()
    assert main(args + ["--apply", "--confirm", token]) == 0
    assert len(svc.db.active_jobs()) == 2
    assert main(args + ["--apply", "--confirm", token]) == 1
