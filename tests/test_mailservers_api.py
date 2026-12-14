"""HTTP-контракт подключений к почтовым серверам. Драйвер работает только в памяти."""

import json
import sys
from types import ModuleType

import pytest
from test_mailservers_framework import Mem, MemDriver, _acc
from test_server_api import PW, _login

from mailarchiver.mailservers import service, store
from mailarchiver.models import JobType
from mailarchiver.web.mailservers_api import MAX_VALUE

API = "/api/mailservers"
SECRET = "only-in-memory-7!"
EMAIL = "user@example.org"


@pytest.fixture()
def admin(client, monkeypatch):
    svc = client.app.state.services
    svc.queue.stop()
    svc.queue._shutting_down.clear()
    _login(client)
    class LoggedDriver(MemDriver):
        def test(self):
            self.api.note(f"Вход с тестовым секретом {self.secret('admin_password')}")
            return super().test()

    mod = ModuleType("mailservers_api_memory")
    mod.DRIVER = LoggedDriver
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    monkeypatch.setitem(service.DRIVER_MODULES, MemDriver.type, mod.__name__)
    monkeypatch.setattr(service, "TYPE_ORDER", (MemDriver.type,))
    monkeypatch.setattr(Mem, "accounts", {EMAIL: _acc(EMAIL, "Иван", "Иванов")})
    monkeypatch.setattr(Mem, "fail_test", False)
    return client


def _create(admin, **extra):
    values = dict(type=MemDriver.type, name="Тест", host="mail.example.org", admin="admin",
                  admin_password=SECRET, imap_host="imap.example.org", monitor=False, sync_enabled=False)
    values.update(extra)
    r = admin.post(API, json={"values": values})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] and r.json()["warnings"] == [] and SECRET not in r.text
    return r.json()["id"]


def test_connections_require_admin(client):
    assert client.get(API).status_code == 401
    _login(client)
    assert client.post("/api/users", json={"username": "op", "role": "operator", "password": PW}).status_code == 200
    client.post("/api/logout")
    assert client.post("/api/login", json={"username": "op", "password": PW}).status_code == 200
    assert client.get(API).status_code == 403
    assert client.post(API, json={"values": {}}).status_code == 403
    assert client.get(f"{API}/1/log/1").status_code == 403


def test_connection_lifecycle_never_exposes_secrets(admin, monkeypatch):
    assert admin.get(API).json() == {"items": []}
    assert admin.get(f"{API}/types").json()["types"][0]["type"] == MemDriver.type
    sid = _create(admin)
    url = f"{API}/{sid}"
    db = admin.app.state.services.db
    listing = admin.get(API)
    data = admin.get(url).json()
    assert listing.json()["items"] == [data]
    assert data["known"] and data["secrets_set"] == ["admin_password"]
    assert data["accounts"] == {"total": 0, "blocked": 0, "deleted": 0}
    assert SECRET not in listing.text and SECRET not in admin.get(f"{API}/brief").text
    assert admin.get(f"{API}/brief").json()["items"][0]["imap_host"] == "imap.example.org"
    r = admin.put(url, json={"values": {"name": "Вторая версия", "admin_password": ""}})
    assert r.status_code == 200 and store.get_server(db, sid).secrets["admin_password"] == SECRET
    assert admin.get(url).json()["name"] == "Вторая версия"
    r = admin.put(url, json={"values": {"host": "new.example.org", "admin_password": ""}})
    assert r.status_code == 400 and SECRET not in r.text
    assert store.get_server(db, sid).settings["host"] == "mail.example.org"
    # При недоступном драйвере сохраняется возможность прочитать и удалить карточку.
    monkeypatch.delitem(service.DRIVER_MODULES, MemDriver.type)
    assert not admin.get(url).json()["known"]
    assert admin.get(f"{API}/brief").json()["items"] == []
    assert admin.delete(url).json() == {"ok": True}
    for bad_id in (sid, -1, 0, 2**31 + 1, 2**65):
        assert admin.get(f"{API}/{bad_id}").status_code == 404


def test_connection_input_guards(admin):
    for values in ({f"k{i}": i for i in range(101)}, {"x"*65: 1}, {"v": "x"*(MAX_VALUE+1)},
                   {"v": []}, {"v": {}}, {"type": "missing"}):
        r = admin.post(API, json={"values": values})
        assert r.status_code == 400, r.text
    assert admin.get(API).json()["items"] == []


def test_check_trust_and_log_are_scoped_to_the_connection(admin):
    sid = _create(admin)
    url = f"{API}/{sid}"
    other = f"{API}/{_create(admin, name='Другой сервер')}"
    assert admin.post(f"{url}/test").json()["ok"]
    Mem.fail_test = True
    assert admin.post(f"{url}/test").json()["ok"] is False
    assert admin.get(url).json()["last_check_ok"] is False
    assert admin.post(f"{url}/trust", json={"fingerprint": "ab"}).status_code == 400
    assert admin.post(f"{url}/trust", json={"fingerprint": "AB" * 32}).json() == {"ok": True}
    assert admin.get(url).json()["settings"]["cert_sha256"].lower() == "ab" * 32
    assert admin.get(f"{url}/log?kind=invalid").status_code == 400
    assert admin.get(f"{url}/log", params={"before": 2**63}).status_code == 400
    logs = admin.get(f"{url}/log", params={"kind": "check", "limit": 0, "before": 2**63 - 1})
    assert logs.status_code == 200 and len(logs.json()["items"]) == 1
    last = logs.json()["items"][0]
    lid = last["id"]
    assert last["username"] == "admin" and not last["ok"]
    older = admin.get(f"{url}/log", params={"before": lid, "limit": 1000}).json()["items"]
    assert len(older) == 1 and older[0]["id"] < lid and older[0]["ok"]
    log = admin.get(f"{url}/log/{lid}")
    assert log.json()["server_id"] == sid and SECRET not in log.text
    assert "Вход с тестовым секретом" in log.json()["transcript"]
    assert admin.get(f"{other}/log/{lid}").status_code == 404
    for bad_id in (0, -1, 2**63, lid + 10):
        assert admin.get(f"{url}/log/{bad_id}").status_code == 404


def test_sync_rejects_disabled_and_duplicate_jobs(admin, monkeypatch):
    sid = _create(admin)
    svc = admin.app.state.services
    url = f"{API}/{sid}"
    disabled = _create(admin, enabled=False)
    assert admin.post(f"{API}/{disabled}/sync").status_code == 400
    first = admin.post(f"{url}/sync")
    assert first.status_code == 200, first.text
    job = svc.db.get_job(first.json()["job_id"])
    assert job["type"] == JobType.SERVER_SYNC
    assert json.loads(job["params"]) == {"server_id": sid, "requested_by": "admin"}
    active = list(svc.db.active_jobs())
    active.extend({"type": JobType.SERVER_SYNC, "params": p} for p in ("invalid", "[1]", '{"server_id":"?"}'))
    monkeypatch.setattr(svc.db, "active_jobs", lambda: active)
    assert admin.get(url).json()["sync_running"]
    assert admin.post(f"{url}/sync").status_code == 400


def test_account_snapshot_preview_matches_execution(admin):
    sid = _create(admin)
    url = f"{API}/{sid}"
    svc = admin.app.state.services
    old = "old@example.org"
    Mem.accounts[old] = _acc(old, "Пётр", "Петров")
    service.sync(svc, sid)
    del Mem.accounts[old]
    service.sync(svc, sid)
    assert admin.get(f"{url}/accounts").json()["total"] == 2
    active = admin.get(f"{url}/accounts?deleted=false").json()
    assert active["total"] == 1 and active["items"][0]["email"] == EMAIL
    assert admin.get(url).json()["accounts"] == {"total": 1, "blocked": 0, "deleted": 1}
    assert admin.post(f"{url}/mailboxes", json={"emails": [EMAIL] * 20001}).status_code == 400
    body = {"emails": [EMAIL, f" {EMAIL.upper()} ", old, "absent@example.org"], "enable": False}
    preview = admin.post(f"{url}/mailboxes", json=body).json()
    assert preview["ok"] == 1 and preview["skipped"] == 3
    assert not svc.db.list_accounts()
    body["preview"] = False
    live = admin.post(f"{url}/mailboxes", json=body).json()
    assert [r["status"] for r in live["items"]] == [r["status"] for r in preview["items"]]
    assert live["ok"] == 1 and live["skipped"] == 3
    assert admin.post(f"{url}/mailboxes", json=body).json()["ok"] == 0
    [account] = svc.db.list_accounts()
    assert account.server_id == sid and not account.enabled
    assert admin.get(url).json()["mailboxes"] == 1
    assert admin.delete(url).status_code == 400
