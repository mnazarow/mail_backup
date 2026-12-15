"""Разрешение очистки привязано к ящику, описи и результату последней проверки."""
import json

import pytest

from mailarchiver import assurance, recovery
from mailarchiver.errors import JobCancelled, ValidationError
from mailarchiver.models import JobStatus
from mailarchiver.queue.jobs import purge_retention_days
from test_native_reconcile import live  # noqa: F401
from test_quarantine import _acc, _put, _raw
from test_recovery_center import job
from test_replies import _admin


def test_hold_after_loss_then_accept(live):  # noqa: F811
    svc, aid, fake, data = live
    assert not assurance.run(svc, aid, strong=True)["blocked"]
    key = f"imap-reconcile-v1:{aid}"
    saved = svc.db.get_meta(key)
    assert json.loads(saved)["data"]["folders"]["INBOX"]["count"] == 5
    data.pop(4)
    held = recovery.run_job(job(svc, aid, "assurance", strong=True))
    assert held["final_status"] == JobStatus.PARTIAL and held["totals"]["removed"] == 1
    assert saved == svc.db.get_meta(key)
    assert assurance.blocked(svc, aid)
    assert not assurance.blocked(svc, _acc(svc, "Y"))
    acc = svc.db.get_account(aid)
    acc.retention_days = 1
    assert purge_retention_days(svc, acc) == (0, [])
    with pytest.raises(ValidationError, match="заблокирована"):
        assurance.require_safe(svc, aid)
    cid = assurance.history(svc, aid)["items"][0]["id"]
    assert assurance.run(svc, aid)["blocked"]
    user = {"username": "admin"}
    with pytest.raises(ValidationError):
        assurance.release(svc, aid, cid, user)
    check = assurance.history(svc, aid)["items"][0]
    assert check["can_release"] and check["fresh"] and "source" not in check
    assurance.release(svc, aid, check["id"], user)
    assert purge_retention_days(svc, acc) == (1, [])
    assert json.loads(svc.db.get_meta(key))["data"]["folders"]["INBOX"]["count"] == 4
    assert assurance.history(svc, aid)["items"][0]["kind"] == "release"
    assert not assurance.run(svc, aid)["blocked"]
    with pytest.raises(ValidationError):
        assurance.release(svc, aid, check["id"], user)


def test_cancel_integrity_mismatch_and_no_blind_release(live):  # noqa: F811
    svc, aid, fake, data = live
    ticks = iter([False] * 4 + [True])
    with pytest.raises(JobCancelled):
        assurance.run(svc, aid, cancelled=lambda: next(ticks))
    assert not assurance.history(svc, aid)["items"]
    data[1] = _raw("другое письмо")
    assert assurance.run(svc, aid, strong=True)["totals"]["different"] == 1
    record, = assurance.history(svc, aid)["items"]
    assert record["blocked"] and not record["can_release"]
    with pytest.raises(ValidationError):
        assurance.release(svc, aid, record["id"], {})
    svc.db.set_meta(f"imap_source:{aid}", "new")
    assert not assurance.history(svc, aid)["items"][0]["fresh"]
    with pytest.raises(ValidationError):
        assurance.run(svc, aid)
    assert assurance.history(svc, aid)["items"][0]["error"]
    assert assurance.blocked(svc, aid)


def test_growth_is_not_loss_and_paging(live):  # noqa: F811
    svc, aid, fake, data = live
    assurance.run(svc, aid)
    data[6] = _raw("прибавилось")
    _put(svc, aid, "INBOX", 6, data[6])
    assert not assurance.run(svc, aid)["blocked"]
    for i in range(20):
        assurance.trial(svc, aid, "store", {"verified": i})
    first = assurance.history(svc, aid)
    assert len(first["items"]) == 20 and first["next"]
    second = assurance.history(svc, aid, first["next"])
    assert len(second["items"]) == 2 and not second["next"]
    svc.db.execute("UPDATE assurance_log SET kind='check' WHERE account_id=?", (aid,))
    with pytest.raises(ValidationError, match="целостность"):
        assurance.history(svc, aid)


def test_api_dispatch_and_gate(client, monkeypatch):
    _admin(client)
    svc = client.app.state.services
    aid = _acc(svc)
    _put(svc, aid, "INBOX", 1, _raw("a"))
    route = f"/api/recovery/{aid}/"
    assert client.get(route + "checks").json() == {"blocked": False, "items": [], "next": None}
    seen = []
    monkeypatch.setattr(svc.queue, "enqueue", lambda k, target, args, **kw: seen.append(args) or 54)
    assert client.post(route+"run", json={"operation": "assurance", "strong": True}).json()["job_id"] == 54
    assert seen[0]["strong"]
    assurance._save(svc, aid, {"complete": False, "threshold_percent": 10, "totals": {}, "folders": []}, [])
    assert client.delete(f"/api/accounts/{aid}").status_code == 400
    assert client.post(route+"release", json={"check": 1, "confirm": True}).status_code == 400
    assert client.get(route+"checks").json()["blocked"]


def test_disk_observations(services, monkeypatch):
    from types import SimpleNamespace
    svc = services
    now = 100
    monkeypatch.setattr(assurance, "time", SimpleNamespace(time=lambda: now*86400))
    assert assurance.disk_rate(svc, {"total": 0}) is None
    assert assurance.disk_rate(svc, {"total": 1000, "free": 800}) is None
    now += 4
    assert assurance.disk_rate(svc, {"total": 1000, "free": 400}) == 100
    assert assurance.disk_rate(svc, {"total": 2000, "free": 400}) is None
    now += 32
    assert assurance.disk_rate(svc, {"total": 1000, "free": 0}) is None


def test_archived_only_damaged_and_deep_check_sticky(live):  # noqa: F811
    from pathlib import Path
    svc, aid, fake, data = live
    original = data[1]
    data[1] = _raw("изменено")
    assert assurance.run(svc, aid, strong=True)["blocked"]
    assurance.run(svc, aid)
    item = assurance.history(svc, aid)["items"][0]
    assert not item["can_release"] and item["needs_strong"]
    with pytest.raises(ValidationError):
        assurance.release(svc, aid, item["id"], {})
    data[1] = original
    assurance.run(svc, aid, strong=True)
    item = assurance.history(svc, aid)["items"][0]
    assert item["can_release"]
    assurance.release(svc, aid, item["id"], {"username": "admin"})
    data.pop(3)
    svc.db.execute("UPDATE messages SET gone=1 WHERE account_id=? AND uid=3", (aid,))
    path = svc.db.scalar("SELECT stored_path FROM messages WHERE account_id=? AND uid=3", (aid,))
    Path(svc.store.message_path(aid, path)).unlink()
    result = assurance.run(svc, aid)
    assert result["blocked"] and result["totals"]["corrupt"] == 1 and not result["complete"]
    item = assurance.history(svc, aid)["items"][0]
    assert item["local_files"]["count"] == 5 and item["local_files"]["samples"][0]["uid"] == 3
    assert not item["can_release"]


def test_metrics_and_maintenance(live):  # noqa: F811
    from mailarchiver import maintenance, monitoring
    svc, aid, fake, data = live
    maintenance.run_maintenance(svc)
    assert svc.db.scalar("SELECT COUNT(*) FROM disk_history") == 1
    assurance.run(svc, aid)
    data.pop(1)
    assurance.run(svc, aid)
    assert "mailarchiver_assurance_blocked 1" in monitoring.render_prometheus(svc)
    assert recovery.health(svc)["accounts"][0]["cleanup_blocked"]


def test_automatic_after_complete_backup(live, monkeypatch):  # noqa: F811
    from mailarchiver.imap.backup import BackupEngine, BackupResult
    from mailarchiver.queue.jobs import _backup_account
    from test_backup_source_race import _job

    svc, aid, fake, data = live
    svc.cfg.data["history"]["assurance_after"] = True
    acc = svc.db.get_account(aid)
    outcome = BackupResult(folders_read=1, folders_total=1)
    monkeypatch.setattr(BackupEngine, "run", lambda *a, **kw: outcome)
    assert _backup_account(_job(svc, acc), acc)["final_status"] == JobStatus.SUCCESS
    assert assurance.history(svc, aid)["items"][0]["complete"]
    data.pop(1)
    assert _backup_account(_job(svc, acc), acc)["final_status"] == JobStatus.PARTIAL
    assert assurance.blocked(svc, aid)
    outcome.messages_skipped = 1
    assert not _backup_account(_job(svc, acc), acc)["complete"]
    assert len(assurance.history(svc, aid)["items"]) == 2
    outcome.messages_skipped = 0
    monkeypatch.setattr(fake, "list_folders", lambda *args, **kw: (_ for _ in ()).throw(OSError("private")))
    result = _backup_account(_job(svc, acc), acc)
    assert result["final_status"] == JobStatus.PARTIAL and "private" not in result["summary"]
    assert assurance.history(svc, aid)["items"][0]["error"]


def test_accept_compare_and_swap_and_reset(live):  # noqa: F811
    svc, aid, fake, data = live
    assert assurance.run(svc, aid)["complete"]
    assert assurance._loss({"complete": True, "threshold_percent": 10, "totals": {"removed": 0},
                            "folders": [{"reset": True}]})
    data.pop(1)
    assurance.run(svc, aid)
    check = assurance.history(svc, aid)["items"][0]
    key = f"imap-reconcile-v1:{aid}"
    svc.db.set_meta(key, "new")
    with pytest.raises(ValidationError, match="опись"):
        assurance.release(svc, aid, check["id"], {"username": "test"})
    assert assurance.blocked(svc, aid) and svc.db.get_meta(key) == "new"
    svc.db.set_meta(f"imap_source:{aid}", "different")
    with pytest.raises(ValidationError, match="устарела"):
        assurance.release(svc, aid, check["id"], {})
