"""Независимые разрешения на заголовки, фрагменты и вложения одного ящика."""
from email.message import EmailMessage
from types import SimpleNamespace

import pytest

from mailarchiver import control
from mailarchiver.web import control_api
from test_control import _grant, limited as limited_fixture
from test_quarantine import _acc, _put

limited = limited_fixture


def _sample(svc, aid):
    msg = EmailMessage()
    msg["From"] = "Иван <secret@example.test>"
    msg["To"] = "person@example.test"
    msg["Subject"] = "Секретный проект"
    msg.set_content("Здравствуйте Иван. Оплата 4332, паспорт 4345 491001, +7 900 123-44-55. "
                    "Пожалуйста отправьте счёт сегодня. info@example.test https://example.test/id/9")
    msg.add_attachment(b"<script>alert(1)</script>", maintype="text", subtype="html", filename="private.html")
    _put(svc, aid, "Private", 1, msg.as_bytes())
    return svc.db.scalar("SELECT id FROM messages WHERE account_id=?", (aid,))


def test_three_permissions_are_independent(client, limited):
    svc, member, uid = limited
    a = _acc(svc)
    mid = _sample(svc, a)
    other = _sample(svc, _acc(svc, "B"))
    grants = {k: _grant(client, uid, k, a) for k in ("headers", "redacted", "mailbox", "attachments")}
    suffix = f"/messages/{mid}"
    [header] = member.get(grants["headers"]).json()["results"]
    assert header["subject"] == "Секретный проект" and "secret@example.test" in header["sender"]
    assert set(header) == {"id", "subject", "date", "sender", "folder"}
    assert member.get(grants["headers"] + suffix).status_code == 400
    for kind in ("redacted", "attachments"):
        [row] = member.get(grants[kind]).json()["results"]
        assert set(row) == {"id", "date"}
        assert member.get(grants[kind] + f"/messages/{other}").status_code == 404
    masked = member.get(grants["redacted"] + suffix).json()
    assert set(masked) == {"text"} and "оплата" in masked["text"] and "счёт сегодня" in masked["text"]
    for value in ("иван", "private", "паспорт", "example", "проект", "http", "4332", "900", "491001"):
        assert value not in str(masked).lower()
    assert "Иван" in member.get(grants["mailbox"] + suffix).json()["text"]
    for k in ("headers", "redacted", "mailbox"):
        assert member.get(grants[k] + suffix + "/attachments/0").status_code == 400
    files = grants["attachments"] + suffix
    listing = member.get(files).json()
    assert set(listing) == {"attachments"} and len(listing["attachments"]) == 1
    assert listing["attachments"][0]["filename"] == "private.html"
    assert set(listing["attachments"][0]) == {"index", "filename", "size"}
    assert member.get(files + "/attachments/1").status_code == 404
    assert member.get(files + "/attachments/-1").status_code == 404
    assert member.get(grants["attachments"] + f"/messages/{other}/attachments/0").status_code == 404
    response = member.get(files + "/attachments/0")
    assert response.status_code == 200 and response.content == b"<script>alert(1)</script>"
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert "no-store" in response.headers["cache-control"] and response.headers["x-content-type-options"] == "nosniff"
    assert svc.db.scalar("SELECT COUNT(*) FROM audit WHERE action='limited_attachment'") == 1


@pytest.mark.parametrize("kind", ["headers", "redacted", "attachments"])
def test_new_rights_fail_closed_on_changes_expiry_and_revocation(client, limited, kind, monkeypatch):
    svc, member, uid = limited
    a = _acc(svc)
    mid = _sample(svc, a)
    url = _grant(client, uid, kind, a)
    gid = int(url.rsplit("/", 1)[1])
    protected = url if kind == "headers" else url + f"/messages/{mid}"
    if kind == "attachments":
        protected += "/attachments/0"
    assert member.get(protected).status_code == 200
    for changed in ("1"*30, "invalid"):
        svc.db.execute("UPDATE access_grants SET scope=? WHERE id=?", (changed, gid))
        assert member.get(protected).status_code == 400
        assert member.get("/api/limited").json()["grants"] == []
    svc.db.execute("UPDATE access_grants SET scope=? WHERE id=?", (str(a), gid))
    assert member.get(protected).status_code == 200
    svc.db.execute("UPDATE accounts SET host='moved.example' WHERE id=?", (a,))
    assert member.get(protected).status_code == 400
    assert member.get("/api/limited").json()["grants"] == []
    svc.db.execute("UPDATE accounts SET host='mx.example.ru' WHERE id=?", (a,))
    expires = member.get("/api/limited").json()["grants"][0]["expires"]
    with monkeypatch.context() as patch:
        patch.setattr(control, "time", SimpleNamespace(time=lambda: expires))
        assert member.get(protected).status_code == 400
        assert member.get("/api/limited").json()["grants"] == []
    assert client.delete(f"/api/control/grants/{gid}").status_code == 200
    assert member.get(protected).status_code == 400


def test_attachment_limit_and_revocation_during_read(client, limited, monkeypatch):
    svc, member, uid = limited
    a = _acc(svc)
    mid = _sample(svc, a)
    url = _grant(client, uid, "attachments", a)
    attachment = url + f"/messages/{mid}/attachments/0"
    svc.cfg.data["security"]["downloads_per_minute"] = 1
    assert member.get(attachment).status_code == 200
    assert member.get(attachment).status_code == 400
    svc.cfg.data["security"]["downloads_per_minute"] = 0
    original = control_api.attachment_from_source

    def revoke(*args):
        result = original(*args)
        svc.db.execute("DELETE FROM access_grants WHERE id=?", (int(url.rsplit("/", 1)[1]),))
        return result

    monkeypatch.setattr(control_api, "attachment_from_source", revoke)
    denied = member.get(attachment)
    assert denied.status_code == 400 and "alert" not in denied.text
