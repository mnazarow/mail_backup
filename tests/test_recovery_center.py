"""Независимые версии, принудительный отказ при смене источника, права и учения."""
import json
import time
from pathlib import Path

import pytest

from mailarchiver import recovery
from mailarchiver.errors import JobCancelled, MailArchiverError, StorageError, ValidationError
from mailarchiver.models import JobStatus, JobType
from mailarchiver.queue.jobs import JobContext
from mailarchiver.replica import history
from test_quarantine import _acc, _put, _raw
from test_replies import _admin


def sample(svc, tmp_path):
    roots = [tmp_path / "Первая копия", tmp_path / "вторая"]
    for path in roots:
        path.mkdir()
    svc.cfg.data["history"]["roots"] = list(map(str, roots))
    aid = _acc(svc)
    path = _put(svc, aid, "Входящие", 1, _raw("Заявка <1>"))
    key = next(iter(recovery.roots(svc)))
    return roots, aid, key, Path(svc.store.message_path(aid, path))


def job(svc, aid, op, **params):
    jid = recovery.enqueue(svc, aid, op, params, "admin")
    row = svc.db.get_job(jid)
    return JobContext(svc, jid, row["type"], row["account_id"], json.loads(row["params"]))


def test_replication_and_real_scratch_restore(services, tmp_path):
    svc = services
    roots, aid, key, path = sample(svc, tmp_path)
    keys = list(recovery.roots(svc))
    res = recovery.run_job(job(svc, aid, "capture", stores=keys))
    assert res["final_status"] == "success" and len(res["points"]) == 2
    point = res["points"][0]["point"]
    path.unlink()  # учение должно работать без оригинала
    before = svc.db.count_messages()
    trial = recovery.run_job(job(svc, aid, "trial", point=point, store=key))
    assert trial["verified"] == 1 and svc.db.count_messages() == before and not path.exists()
    assert recovery.health(svc)["accounts"][0]["versions"][key]["trial"]["point"] == point
    check = recovery.run_job(job(svc, aid, "verify", point=point, store=key))
    assert check["live_bad"] == 1 and check["final_status"] == "partial" and not path.exists()
    heal = recovery.run_job(job(svc, aid, "heal", point=point, store=key))
    assert heal["live_repaired"] == 1 and path.read_bytes() == _raw("Заявка <1>")
    svc.cfg.data["history"]["heal_live"] = True
    path.write_bytes(b"corrupt")
    result = recovery.run_job(job(svc, aid, "capture", stores=keys))
    assert path.read_bytes() == _raw("Заявка <1>") and len(result["points"]) == 2
    assert all(p["reused"] == 1 for p in result["points"])
    assert len(history.list_points(svc, roots[1], aid)) == 2


def test_failed_destination_does_not_block_good_one(services, tmp_path):
    roots, aid, key, _ = sample(services, tmp_path)
    roots[0].rmdir()
    keys = list(recovery.roots(services))
    result = recovery.run_job(job(services, aid, "capture", stores=keys))
    assert result["final_status"] == "partial" and len(result["points"]) == 1
    assert not services.db.get_meta(f"history_capture_{key}_{aid}")
    with pytest.raises(StorageError):
        recovery.run_job(job(services, aid, "capture", stores=[key]))
    ctx = job(services, aid, "capture", stores=keys)
    ctx.is_cancelled = lambda: True
    with pytest.raises(JobCancelled):
        recovery.run_job(ctx)


def test_restore_only_to_confirmed_target(services, tmp_path, monkeypatch):
    svc = services
    roots, aid, key, _ = sample(svc, tmp_path)
    target = _acc(svc, "Other")
    snap = history.capture(svc, roots[0], aid)
    p = recovery.preview(svc, aid, key, snap["created_at"], target_id=target, prefix="Вернуть")
    assert p["planned"] == 1 and not svc.db.account_folders(target)
    for selection in [dict(p["selection"], prefix="Новая"), dict(p["selection"], target_id=aid)]:
        with pytest.raises(ValidationError):
            recovery.validate_plan(svc, aid, selection, p["token"])
    with monkeypatch.context() as m:
        m.setattr(time, "time", lambda: p["selection"]["start"] + 1801)
        with pytest.raises(ValidationError, match="устарел"):
            recovery.validate_plan(svc, aid, p["selection"], p["token"])
    ctx = job(svc, aid, "restore", token=p["token"], selection=p["selection"])
    assert ctx.account_id == target
    assert recovery.run_job(ctx)["restored"] == 1
    assert "Вернуть/Входящие" in svc.db.account_folders(target)
    with pytest.raises(ValidationError, match="изменился"):
        recovery.run_job(ctx)
    svc.db.execute("UPDATE accounts SET host='other.invalid' WHERE id=?", (target,))
    with pytest.raises(ValidationError):
        recovery.validate_plan(svc, aid, p["selection"], p["token"])


def test_schedule_enabled_boxes_only_and_no_duplicate(services, tmp_path):
    svc = services
    _, aid, _, _ = sample(svc, tmp_path)
    _acc(svc, "Disabled", enabled=False)
    svc.cfg.data["history"].update(native=[f"{aid}:sieve", "bogus"], cron="35 1 * * *")
    jobs = recovery.schedule(svc)
    assert {svc.db.get_job(j)["type"] for j in jobs} == {JobType.HISTORY, JobType.NATIVE}
    assert recovery.schedule(svc) == []
    for jid in jobs:
        svc.db.finish_job(jid, JobStatus.SUCCESS)
    svc.set_rt("scheduler", "enabled", False)
    svc.scheduler._history_tick()
    assert not svc.db.active_jobs()


def test_health_and_api_access(client, tmp_path):
    svc = client.app.state.services
    roots, aid, key, _ = sample(svc, tmp_path)
    point = history.capture(svc, roots[0], aid)["point"]
    base = f"/api/recovery/{aid}"
    q = {"point": point, "store": key}
    assert client.get("/api/recovery/health").status_code == 401
    _admin(client)
    data = client.get("/api/recovery/health").json()
    assert data['enabled'] == 1 and data['in_time'] == 0 and len(data['forecast']) == 3
    assert len(data['history']) == 2
    assert client.get(base+"/points", params={"store": str(tmp_path)}).status_code == 400
    assert client.get(base+"/points", params={"store": key}).json()["items"][0]["point"] == point
    assert client.get(base+"/browse", params=q).json()["items"][0]["folder"] == "Входящие"
    assert client.get(base+"/compare", params=q).json()["unchanged"] == 1
    p = client.post(base+"/preview", json=dict(q, prefix="Проверка")).json()
    assert p["planned"] == 1
    assert client.post(base+"/restore", json={"selection": p["selection"], "token": "a"*64}).status_code == 400
    assert client.post(base+"/run", json=dict(q, operation="heal")).status_code == 400
    assert client.post(base+"/run", json={"operation": "native", "provider": "other"}).status_code == 400
    assert client.post(base+"/restore", json={"selection": p["selection"], "token": p["token"]}).json()["job_id"] > 0


def test_bad_location_and_changed_source(services, tmp_path):
    s = services
    paths, aid, key, _ = sample(s, tmp_path)
    ctx = job(s, aid, "capture", stores=[key])
    s.db.execute("UPDATE accounts SET username='changed' WHERE id=?", (aid,))
    with pytest.raises(ValidationError):
        recovery.run_job(ctx)
    for where in (["."], ["/"], [s.cfg.data_dir], [str(paths[0]), str(paths[0]/"nested")]):
        s.cfg.data["history"]["roots"] = where
        with pytest.raises(MailArchiverError):
            recovery.roots(s)


def test_automatic_drill_savings_and_config(services, tmp_path):
    from mailarchiver.errors import ConfigError

    svc = services
    roots, aid, key, _ = sample(svc, tmp_path)
    _put(svc, aid, "Папка 2", 2, _raw("Заявка <1>"))
    conf = svc.cfg.data["history"]
    conf.update(trial_after=True, compression="zstd", cron="0 4 * * *", native=[f"{aid}:acl"])
    svc.cfg.validate()
    res = recovery.run_job(job(svc, aid, "capture", stores=[key]))
    assert res["points"][0]["compression"] == "zstd"
    assert recovery.health(svc)["accounts"][0]["versions"][key]["trial"]["verified"] == 2
    stat = recovery.savings(svc)
    assert stat["total"] == 2 and stat["unique_count"] == 1
    assert stat["logical_size"] == 2*stat["saved"] and stat["saved"] > 0
    for parameter, value in (("roots", [str(roots[0]), str(roots[0] / "nested")]), ("roots", ["../a"]),
                             ("cron", "99 8 * * *"), ("native", ["abc:graph"]), ("native", [True])):
        old = conf[parameter]
        conf[parameter] = value
        with pytest.raises(ConfigError):
            svc.cfg.validate()
        conf[parameter] = old


def test_cold_queue_requires_opt_in_and_unchanged_target(services, tmp_path):
    from mailarchiver.replica import runner, cold
    from test_replica import _use_dir

    svc = services
    stores, aid, key, _ = sample(svc, tmp_path)
    history.capture(svc, stores[0], aid)
    dest = tmp_path/"offsite"
    dest.mkdir()
    _use_dir(svc, str(dest), enabled=True)
    assert not recovery.schedule_cold(svc)
    runner.prepare_target(svc)
    svc.cfg.data["history"]["cold_cron"] = "0 6 * * 0"
    jid = recovery.schedule_cold(svc)
    assert jid and not recovery.schedule_cold(svc)
    args = json.loads(svc.db.get_job(jid)["params"])
    ctx = JobContext(svc, jid, JobType.COLD, None, args)
    _use_dir(svc, str(tmp_path/"changed"))
    with pytest.raises(ValidationError):
        recovery.run_cold(ctx)
    _use_dir(svc, str(dest))
    # Одно из хранилищ ещё не содержит версий.
    assert recovery.run_cold(ctx)["final_status"] == JobStatus.PARTIAL
    assert len(cold.snapshots(svc, key)) == 1
    assert recovery.health(svc)["accounts"][0]["versions"][key]["cold"]["snapshot"] == cold.snapshots(svc, key)[0]["snapshot"]
    svc.set_rt("replica", "enabled", False)
    with pytest.raises(ValidationError):
        recovery.run_cold(ctx)
