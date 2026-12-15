"""Рассылки не должны уходить при подмене фильтров, получателей или отзыве прав."""
from datetime import datetime, timedelta

import pytest

from mailarchiver import reports
from mailarchiver.errors import ValidationError
from test_replies import _admin


URL = "/api/reports/schedules"


def _schedule(client, **params):
    data = dict(name="Проверка", recipients="admin@example.test", hour=8, minute=5,
                cadence="daily", days=7, format="both", filters={"group_by": "department"})
    data.update(params)
    res = client.post(URL, json=data)
    assert res.status_code == 200, res.text
    return res.json()["id"]


def _clock(client, monkeypatch):
    _admin(client)
    svc = client.app.state.services
    out = []
    monkeypatch.setattr(svc.notifier, "send_email", lambda *args, **kwargs: out.append(kwargs))
    due = datetime.now(svc.local_tz()).replace(hour=8, minute=5, second=0) + timedelta(days=1)
    return svc, due, out


def test_schedule_files_and_no_duplicate(client, monkeypatch):
    svc, due, out = _clock(client, monkeypatch)
    sid = _schedule(client, recipients="a@example.test, b@example.test, a@example.test")
    assert reports.dispatch(svc, due-timedelta(minutes=1)) == 0
    assert reports.dispatch(svc, due) == 1
    assert reports.dispatch(svc, due+timedelta(minutes=1)) == 0
    assert len(out) == 1
    assert out[0]["recipients"] == ["a@example.test", "b@example.test"]
    pdf, xlsx = out[0]["attachments"]
    assert pdf[2].startswith(b"%PDF-") and xlsx[2].startswith(b"PK")
    items = client.get(URL).json()["items"]
    assert items[0]["last_sent"] and not items[0]["last_error"]
    assert "signature" not in items[0]
    assert client.delete(f"{URL}/{sid}").status_code == 200
    assert client.delete(f"{URL}/{sid}").status_code == 404
    assert reports.dispatch(svc, due+timedelta(days=1)) == 0


def test_bad_row_cannot_redirect_or_stop_other_reports(client, monkeypatch):
    svc, due, out = _clock(client, monkeypatch)
    for field, val in (("filters", "{"), ("filters", "{}"), ("recipients", "x@example.test"), ("hour", 65)):
        svc.db.execute(f"UPDATE report_schedules SET {field}=? WHERE id=?", (val, _schedule(client)))
    _schedule(client, format="pdf")
    assert reports.dispatch(svc, due) == 1
    assert len(out) == 1 and out[0]["recipients"] == ["admin@example.test"]
    assert all(item["last_error"] for item in reports.schedules(svc)[:4])


@pytest.mark.parametrize("field,value", [("disabled", 1), ("role", "operator")])
def test_revoked_admin(client, monkeypatch, field, value):
    svc, due, out = _clock(client, monkeypatch)
    _schedule(client, format="xlsx")
    svc.db.execute(f"UPDATE users SET {field}=? WHERE username='adm'", (value,))
    assert reports.dispatch(svc, due) == 0 and not out
    assert "PermissionError" in reports.schedules(svc)[0]["last_error"]


def test_weekly_and_single_attempt(client, monkeypatch):
    svc, due, out = _clock(client, monkeypatch)
    due += timedelta(days=(7-due.weekday()) % 7 + 7)
    _schedule(client, cadence="weekly")

    def fail(*args, **kwargs):
        raise RuntimeError("secret")

    with monkeypatch.context() as mp:
        mp.setattr(svc.notifier, "send_email", fail)
        assert reports.dispatch(svc, due) == 0
        err = reports.schedules(svc)[0]["last_error"]
        assert "RuntimeError" in err and "secret" not in err
    assert not any(reports.dispatch(svc, due+timedelta(days=i)) for i in range(7))
    assert reports.dispatch(svc, due+timedelta(days=7)) == 1
    assert len(out) == 1


@pytest.mark.parametrize("text", ["bad", "a@example.test\nBcc:x@example.test", "a@b.test,",
                                  ",".join(f"a{i}@example.test" for i in range(21))])
def test_bad_recipient(text):
    with pytest.raises(ValidationError):
        reports.addresses(text)


@pytest.mark.parametrize("security", ["ssl", "starttls", "none"])
def test_reject_partial_success_and_plaintext(services, monkeypatch, security):
    calls = []

    class Server:
        def __init__(self, *args, **kwargs):
            calls.append("connect")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def starttls(self, **kwargs):
            calls.append("tls")

        def send_message(self, msg):
            assert msg.is_multipart()
            return {"b@example.test": (550, b"rejected")}

    for key in ("SMTP", "SMTP_SSL"):
        monkeypatch.setattr("mailarchiver.notify.smtplib."+key, Server)
    for k, v in {"smtp_host": "stub.invalid", "mail_from": "test@example.test", "smtp_security": security}.items():
        services.db.set_setting("notifications."+k, v)
    with pytest.raises(RuntimeError, match="TLS" if security == "none" else "отклонил"):
        services.notifier.send_email("Test", "Body", recipients=["a@example.test", "b@example.test"],
                                     attachments=[("t.pdf", "application/pdf", b"%PDF")])
    assert calls == {"none": [], "ssl": ["connect"], "starttls": ["connect", "tls"]}[security]
