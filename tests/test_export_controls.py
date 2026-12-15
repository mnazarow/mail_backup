import pytest

from mailarchiver import control
from mailarchiver.errors import ValidationError
from test_control import _person
from test_quarantine import _acc
from test_replies import _admin


def test_context_and_approval(client, monkeypatch):
    _admin(client)
    svc = client.app.state.services
    aid = _acc(svc)
    svc.cfg.data["security"].update(require_export_context=True, dual_control=True)
    second, _ = _person(client, "second", "admin")
    try:
        created = []
        monkeypatch.setattr(svc.queue, "enqueue", lambda *a, **kw: created.append(a) or 987)
        url = f"/api/accounts/{aid}/export"
        for bad in ({}, {"purpose": "    "}, {"purpose": "abc\n#", "recipient": "bob"}):
            assert client.post(url, json=bad).status_code == 400
        assert not svc.db.scalar("SELECT count(*) FROM action_requests")
        data = {"purpose": "Сверка", "recipient": "Служба контроля"}
        assert client.post(url, json=data).status_code == 400
        record, = second.get("/api/control").json()["approvals"]
        assert all(v in record["label"] for v in data.values())
        assert second.post("/api/control/decision", json={"digest": record["digest"], "allow": True}).is_success
        assert client.post(url, json={**data, "recipient": "Внешний"}).status_code == 400
        assert client.post(url, json=data).is_success and len(created) == 1
        assert "Служба контроля" in svc.db.scalar("SELECT detail FROM audit WHERE action='export_context'")
    finally:
        second.close()


def test_alert_independent_of_limit(services, monkeypatch):
    svc = services
    svc.cfg.data["security"].update(download_alert=2)
    calls = []
    monkeypatch.setattr(svc.notifier, "notify_job_async", lambda *args: calls.append(args))
    user = {"id": 123, "role": "admin", "username": "admin"}
    for _ in range(3):
        control.download(svc, user)
    assert len(calls) == 1 and "user:123" in calls[0][-1]
    for uid in (42, 43):
        control.download(svc, dict(user, id=uid))
    svc.cfg.data["security"]["downloads_per_minute"] = 3
    with pytest.raises(ValidationError):
        control.download(svc, user)
    assert svc.db.scalar("SELECT COUNT(*) FROM audit WHERE action='download_alert'") == 1
    svc.db.execute("UPDATE download_budgets SET since=0")
    control.download(svc, user)
    control.download(svc, user)
    assert len(calls) == 2


def test_protected_settings_and_case(client):
    _admin(client)
    svc = client.app.state.services
    aid = _acc(svc)
    cid = client.post("/api/cases", json={"name": "Case", "account_ids": [aid]}).json()["id"]
    svc.cfg.data["security"]["dual_control"] = True
    for k, v in (("retention.enabled", True), ("storage.encrypt", True)):
        assert client.put("/api/settings", json={"values": {k: v}}).status_code == 400
        assert not svc.rt(*k.split("."))
    assert client.post(f"/api/accounts/{aid}/retention", json={"days": 3}).status_code == 400
    assert svc.db.get_account(aid).retention_days != 3
    assert client.post(f"/api/cases/{cid}/close").status_code == 400
    assert client.put(f"/api/cases/{cid}", json={"hold": False}).status_code == 400
    assert client.post(f"/api/cases/{cid}/custodians", json={"remove": [aid]}).status_code == 400
    assert client.post("/api/settings-backup/export", json={"password": "never-log-this"}).status_code == 400
    approvals = client.get("/api/control").json()["approvals"]
    assert len(approvals) == 7 and "never-log-this" not in str(approvals)
