"""Проверки полномочий, независимости учётных записей и отказов после изменения доступа."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from mailarchiver import cases, control, recovery, search, semantic
from mailarchiver.errors import ValidationError
from mailarchiver.replica import history
from test_quarantine import _acc, _put, _raw
from test_recovery_center import sample
from test_replies import PW, _admin


def _person(client, name="limited_user", role="limited"):
    user = {"username": name, "password": PW}
    r = client.post("/api/users", json=dict(user, role=role))
    assert r.status_code == 200, r.text
    other = TestClient(client.app, headers={"X-Requested-With": "fetch"})
    assert other.post("/api/login", json=user).status_code == 200
    assert other.get("/api/me").json()["role"] == role
    return other, r.json()["id"]


@pytest.fixture
def limited(client):
    _admin(client)
    member, uid = _person(client)
    try:
        yield client.app.state.services, member, uid
    finally:
        member.close()


def _grant(client, uid, kind, scope=""):
    r = client.post("/api/control/grants", json=dict(user_id=uid, kind=kind, scope=str(scope), hours=1))
    assert r.status_code == 200, r.text
    return '/api/limited/' + str(r.json()["id"])


def test_restricted_access_matrix(client, limited):
    from test_operator_role import SELF_ROUTES, _api_routes, _path_for

    svc, member, uid = limited
    checked = 0
    for route in _api_routes(client.app.routes):
        if not route.path.startswith("/api/") or route.path.startswith("/api/limited"):
            continue
        for method in sorted(route.methods - {"HEAD"}):
            if (method, route.path) in SELF_ROUTES:
                continue
            response = member.request(method, _path_for(route), json={})
            assert response.status_code == 403, (route.path, method, response.status_code)
            checked += 1
    assert checked > 100


def test_access_is_explicit_and_bound_to_source(client, limited):
    svc, member, uid = limited
    a, b = _acc(svc), _acc(svc, "B")
    _put(svc, a, "INBOX", 1, _raw("test", "Private <1>"))
    _put(svc, b, "INBOX", 1, _raw("other", "Private <2>"))
    assert not member.get("/api/limited").json()["grants"]
    for url in ("accounts", "jobs", "control", "semantic", "recovery/health", "users", "cases"):
        assert member.get("/api/" + url).status_code == 403, url
    assert client.get("/api/limited").status_code == 403
    assert member.post("/api/control/grants", json={}).status_code == 403
    url = _grant(client, uid, "mailbox", a)
    first, = member.get(url).json()["results"]
    assert first["subject"] == "test"
    direct = url + f'/messages/{first["id"]}'
    assert "Private <1>" in member.get(direct).json()["text"]
    assert member.get(url + f'/messages/{first["id"]+1}').status_code == 404
    stranger, _ = _person(client, "other_reader")
    try:
        assert stranger.get(url).status_code == 400
        assert stranger.get(direct).status_code == 400
    finally:
        stranger.close()
    svc.db.execute("UPDATE accounts SET host='moved.test' WHERE id=?", (a,))
    assert member.get(direct).status_code == 400
    assert client.delete('/api/control/grants/' + url.split('/')[-1]).status_code == 200
    assert not member.get("/api/limited").json()["grants"]


def test_case_and_revocation(client, limited):
    svc, member, uid = limited
    a = _acc(svc)
    for n, term in enumerate(("contract", "secret"), 1):
        _put(svc, a, "INBOX", n, _raw(term, term))
    search.index_pending(svc)
    cid = cases.create_case(svc, "adm", name="Review", query="contract", account_ids=[a])
    url = _grant(client, uid, "case", cid)
    first, = member.get(url).json()["results"]
    direct = url + f'/messages/{first["id"]}'
    assert "contract" in member.get(direct).json()["text"]
    assert member.get(url + f'/messages/{first["id"]+1}').status_code == 404
    svc.db.execute("UPDATE cases SET query='' WHERE id=?", (cid,))
    assert member.get(direct).status_code == 400
    assert member.get(url).status_code == 400
    assert client.post(f"/api/users/{uid}/role", json={"role": "operator"}).status_code == 200
    assert not svc.db.scalar("SELECT COUNT(*) FROM access_grants")
    assert member.get(url).status_code == 401


def test_manager_analyst_and_audit_without_bodies(client, limited):
    svc, member, uid = limited
    a, b = _acc(svc), _acc(svc, "B")
    for i, dep in ((a, "IT"), (b, "A")):
        eid = svc.db.create_employee(full_name=dep, email=f"{i}@example.org", department=dep)
        svc.db.link_employee_account(eid, i)
        _put(svc, i, "INBOX", 1, _raw("private-message"))
    for kind, area in (("manager", "IT"), ("analyst", a)):
        url = _grant(client, uid, kind, area)
        response = member.get(url)
        assert "private-message" not in response.text
        one, = response.json()["totals"]
        assert one["name"] == "Q" and "unanswered" in one["values"]
        assert member.get(url + "/messages/1").status_code == 400
    url = _grant(client, uid, "auditor")
    lines = member.get(url).json()["audit"]
    assert lines and set(lines[0]) == {"id", "ts", "action", "user"}
    assert len(client.get("/api/control").json()["grants"]) == 3
    assert client.post(f"/api/users/{uid}/disable").status_code == 200
    assert not svc.db.scalar("SELECT COUNT(*) FROM access_grants")


def test_grant_bounds_limits_expiration_and_modified_scope(client, limited, monkeypatch):
    svc, member, uid = limited
    a = _acc(svc)
    b = _acc(svc, "B")
    _put(svc, a, "INBOX", 1, _raw("test"))
    svc.cfg.data["security"]["downloads_per_minute"] = 1
    for kind, scope, hours in (("mailbox", "0", 1), ("manager", "missing", 2), ("case", "∞", 1),
                               ("mailbox", str(a), 0), ("mailbox", str(a), 2161), ("admin", "", 24)):
        assert client.post("/api/control/grants", json=dict(user_id=uid, kind=kind, scope=scope,
                                                            hours=hours)).status_code in (400, 422)
    url = _grant(client, uid, "mailbox", a)
    idx = member.get(url).json()["results"][0]["id"]
    direct = url + f"/messages/{idx}"
    assert member.get(direct).status_code == 200
    for _ in range(2):
        assert member.get(direct).status_code == 400
    assert svc.db.scalar("SELECT count(*) FROM audit WHERE action='mass_download_blocked'") == 1
    now = control.time.time()
    monkeypatch.setattr(control, "time", SimpleNamespace(time=lambda: now+60))
    assert member.get(direct).status_code == 200
    svc.db.execute("UPDATE access_grants SET scope=?", (str(b),))
    assert member.get(url).status_code == 400
    svc.db.execute("UPDATE access_grants SET scope=?", (str(a),))
    monkeypatch.setattr(control, "time", SimpleNamespace(time=lambda: now+3601))
    assert member.get(url).status_code == 400


def test_planned_restore_bound_to_user_and_destination(client, limited, tmp_path, monkeypatch):
    svc, member, uid = limited
    roots, aid, key, _ = sample(svc, tmp_path)
    point = history.capture(svc, roots[0], aid)
    url = _grant(client, uid, "recovery", aid)
    version, = member.get(url).json()["versions"]
    assert version["point"] == point["point"]
    req = dict(store=key, point=point["point"])
    payloads = []

    def enqueue(kind, target, args, **kwargs):
        payloads.append(SimpleNamespace(services=svc, params=args, account_id=target, is_cancelled=lambda: False))
        return 1

    monkeypatch.setattr(svc.queue, "enqueue", enqueue)
    assert member.post(url+"/point", json=dict(req, operation="trial")).json()["job_id"]
    data = member.post(url+"/point", json=dict(req, operation="preview")).json()
    plan = dict(selection=data["selection"], token=data["token"])
    assert member.post(url+"/restore", json=dict(plan, selection=dict(data["selection"], prefix=""))).status_code == 400
    assert member.post(url+"/restore", json=plan).status_code == 200
    assert recovery.run_job(payloads[0])["verified"] == 1
    assert recovery.run_job(payloads[1])["restored"] == 1
    assert client.delete('/api/control/grants/' + url.split('/')[-1]).status_code == 200
    for ctx in payloads:
        with pytest.raises(ValidationError, match="Разрешение"):
            recovery.run_job(ctx)


def test_decision_bound_to_request_once(client, monkeypatch):
    _admin(client)
    svc = client.app.state.services
    a = _acc(svc)
    svc.cfg.data["security"]["dual_control"] = True
    second, uid = _person(client, "admin2", "admin")
    try:
        url = f"/api/accounts/{a}/export"
        decision = "/api/control/decision"
        queued = []
        monkeypatch.setattr(svc.queue, "enqueue", lambda *args, **kw: queued.append(args) or 1)
        assert client.post(url, json={"limit": 3}).status_code == 400
        record, = second.get("/api/control").json()["approvals"]
        assert '"limit": 3' in record["label"]
        payload = dict(digest=record["digest"], allow=True)
        assert client.post(decision, json=payload).status_code == 400
        with pytest.raises(ValidationError):
            control.decide(svc, {"id": uid, "role": "admin", "via_token": True}, payload["digest"], True)
        assert second.post(decision, json=payload).status_code == 200
        assert second.post(decision, json=payload).status_code == 400
        assert client.post(url, json={"limit": 4}).status_code == 400
        assert not queued
        assert client.post(url, json={"limit": 3}).status_code == 200
        assert client.post(url, json={"limit": 3}).status_code == 400
        assert len(queued) == 1
        svc.db.execute("UPDATE action_requests SET label='changed'")
        assert second.post(decision, json=payload).status_code == 400
        assert second.post(decision, json=dict(payload, allow=False)).status_code == 200
        assert client.delete(f"/api/accounts/{a}").status_code == 400
        assert svc.db.get_account(a)
        assert client.post(f"/api/users/{uid}/disable").status_code == 200
    finally:
        second.close()


def test_semantic_api(client, limited, monkeypatch):
    svc, member, uid = limited
    assert not client.get("/api/semantic").json()["enabled"]
    assert client.post("/api/semantic/index").status_code == 400
    assert member.post("/api/semantic/find", json={"query": "test"}).status_code == 403
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL", raising=False)
    svc.cfg.data["search"]["semantic"] = True
    a = _acc(svc)
    _put(svc, a, "INBOX", 1, _raw("test", "contract received"))
    search.index_pending(svc)
    semantic.index(svc)
    item, = client.post("/api/semantic/find", json={"query": "contract"}).json()["items"]
    assert "contract" in item["excerpt"] and item["account_id"] == a
    monkeypatch.setattr(svc.queue, "enqueue", lambda *a, **kw: 321)
    assert client.post("/api/semantic/index").json() == {"job_id": 321}


def test_grant_validation_and_issuer_status(client, limited):
    svc, member, uid = limited
    actor = dict(svc.db.get_user_by_name("adm"))
    a = _acc(svc)
    with pytest.raises(ValidationError):
        control.grant(svc, dict(actor, via_token=9), uid, "analyst", str(a), 1)
    with pytest.raises(ValidationError):
        control.grant(svc, actor, actor["id"], "analyst", str(a), 1)
    with pytest.raises(ValidationError):
        control.grant(svc, actor, uid, "wrong", str(a), 1)
    assert client.delete("/api/control/grants/9999999").status_code == 404
    url = _grant(client, uid, "auditor")
    svc.db.execute("UPDATE users SET disabled=1 WHERE id=?", (actor["id"],))
    assert member.get(url).status_code == 400


def test_dual_control_expired_denied_token_and_hidden_credentials(client, limited, monkeypatch):
    svc, member, uid = limited
    svc.cfg.data["security"]["dual_control"] = True
    actor = dict(svc.db.get_user_by_name("adm"))
    approver, uid2 = _person(client, "reviewer", "admin")
    approver.close()
    admin2 = dict(svc.db.get_user_by_id(uid2))
    a = _acc(svc)
    for user in (dict(actor, via_token=1), dict(actor, role="operator"), {"id": uid, "role": "limited"}):
        with pytest.raises(ValidationError, match="личного"):
            control.approval(svc, user, "export", accounts=[a])
    with pytest.raises(ValidationError, match="номера"):
        control.approval(svc, actor, "delete", accounts=[0])
    now = control.time.time()
    for params in ('invalid metadata', '{"format":"eml","password":"very private"}'):
        with pytest.raises(ValidationError, match="согласование"):
            control.approval(svc, actor, "retry_export", accounts=[a], options={"params": params})
    for row in svc.db.query("SELECT * FROM action_requests"):
        assert "very private" not in str(dict(row))
        control.decide(svc, admin2, row["digest"], True)
    monkeypatch.setattr(control, "time", SimpleNamespace(time=lambda: now + 1801))
    with pytest.raises(ValidationError, match="согласование"):
        control.approval(svc, actor, "retry_export", accounts=[a], options={"params": params})
    assert svc.db.scalar("SELECT count(*) FROM action_requests WHERE approver IS NULL") == 1
    assert svc.db.scalar("SELECT count(*) FROM action_requests WHERE approver IS NOT NULL") == 0


def test_recovery_source_change_is_not_offered(client, limited, tmp_path):
    svc, member, uid = limited
    roots, a, key, _ = sample(svc, tmp_path)
    snap = history.capture(svc, roots[0], a)
    svc.db.execute("UPDATE accounts SET host='new.invalid' WHERE id=?", (a,))
    url = _grant(client, uid, "recovery", a)
    assert not member.get(url).json()["versions"]
    r = member.post(url + "/point", json={"operation": "trial", "store": key, "point": snap["point"]})
    assert r.status_code == 400


def test_duplicate_semantic_index_rejected(client, limited, monkeypatch):
    from mailarchiver.models import JobType
    svc, member, uid = limited
    svc.cfg.data["search"]["semantic"] = True
    monkeypatch.setattr(svc.db, "active_jobs", lambda: [{"type": JobType.SEARCH_INDEX}])
    assert client.post("/api/semantic/index").status_code == 400
