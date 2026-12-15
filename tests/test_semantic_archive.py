from email.message import EmailMessage

import pytest

from mailarchiver import search, semantic
from mailarchiver.errors import ValidationError
from test_quarantine import _acc, _put, _raw


def test_scope_coverage_and_revocation(services, monkeypatch):
    s = services
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL", raising=False)
    s.cfg.data["search"]["semantic"] = True
    a, b = _acc(s), _acc(s, "Y")
    _put(s, a, "INBOX", 1, _raw("Прочее", "начало " * 280 + "февраль контрольныйобразец"))
    _put(s, b, "INBOX", 1, _raw("Прочее", "договор февраль"))
    search.index_pending(s)
    assert semantic.needs_pass(s)
    assert not semantic.index(s, cancelled=lambda: True)
    assert semantic.index(s) == 2
    assert not semantic.needs_pass(s)
    assert semantic.status(s)["indexed"] == 2
    assert "контрольныйобразец" not in s.db.scalar("SELECT payload FROM semantic_vectors LIMIT 1")
    first = semantic.find(s, "февраль", page=1)
    assert first["items"][0]["field"] == "body" and first["next"]
    assert semantic.find(s, "февраль", after=first["next"])["items"][0]["account_id"] == b
    assert not semantic.find(s, "договор", account_id=a)["items"]
    assert len(semantic.find(s, "февраль")["items"]) == 2
    s.set_rt("search", "index_bodies", False)
    with pytest.raises(ValidationError):
        semantic.find(s, "февраль")
    search.apply_policy(s)
    assert s.db.scalar("SELECT count(*) FROM semantic_vectors") == 0
    search.index_pending(s)
    assert semantic.index(s) == 2
    assert not semantic.find(s, "февраль")["items"]
    assert semantic.find(s, "прочее")["items"]
    s.cfg.data["search"]["semantic"] = False
    search.apply_policy(s)
    assert not s.db.scalar("SELECT count(*) FROM semantic_vectors")
    with pytest.raises(ValidationError):
        semantic.index(s)


def test_attachment_reference_and_latest_policy(services, monkeypatch):
    s = services
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL", raising=False)
    s.cfg.data["search"]["semantic"] = True
    box = _acc(s)
    m = EmailMessage()
    m["From"], m["Subject"] = "a@example.test", "Планы"
    m.set_content("Details in attachment")
    m.add_attachment(b"UnusualShipment", maintype="text", subtype="plain", filename="file.txt")
    _put(s, box, "INBOX", 1, m.as_bytes())
    search.index_pending(s)
    assert semantic.index(s) == 1
    item = semantic.find(s, "UnusualShipment")["items"][0]
    assert item["field"] == "attach" and item["account_id"] == box
    s.set_rt("search", "index_attachments", False)
    search.apply_policy(s)
    semantic.index(s)
    assert not semantic.find(s, "UnusualShipment")["items"]
    s.db.execute("DELETE FROM messages WHERE account_id=?", (box,))
    assert not s.db.scalar("SELECT count(*) FROM semantic_vectors")


def test_invalid_model_and_message_binding(services, monkeypatch, tmp_path):
    svc = services
    svc.cfg.data["search"]["semantic"] = True
    monkeypatch.setenv("MAILARCHIVER_INSIGHTS_MODEL", str(tmp_path))
    a = _acc(svc)
    _put(svc, a, "INBOX", 1, _raw("alpha"))
    search.index_pending(svc)
    with pytest.raises(ValidationError, match="Локальная модель"):
        semantic.index(svc)
    assert semantic.status(svc)["indexed"] == 0
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL")
    assert semantic.index(svc) == 1
    with pytest.raises(ValidationError, match="вопрос"):
        semantic.find(svc, "   ")
    svc.db.execute("UPDATE semantic_vectors SET payload=?", (svc.db.secret.encrypt("[0,[]]"),))
    with pytest.raises(ValidationError, match="соответствует"):
        semantic.find(svc, "alpha")
    with pytest.raises(ValidationError, match="модель"):
        semantic._score([1], [0, 1], "model")
    assert semantic._score([0.5, 1], [1, 0], "model") == 0.5


def test_invalidate_during_vectors_and_resume(services, monkeypatch):
    svc = services
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL", raising=False)
    svc.cfg.data["search"]["semantic"] = True
    a = _acc(svc)
    for i in range(1, 28):
        _put(svc, a, "INBOX", i, _raw("alpha"))
    search.index_pending(svc)
    ticks = iter((False, True))
    assert semantic.index(svc, cancelled=lambda: next(ticks)) == 0
    original = semantic._payload

    def revoke(*args):
        data = original(*args)
        svc.cfg.data["search"]["semantic"] = False
        return data

    with monkeypatch.context() as m:
        m.setattr(semantic, "_payload", revoke)
        assert semantic.index(svc) == 0
    svc.cfg.data["search"]["semantic"] = True
    assert semantic.index(svc) == 27
    assert len(semantic.find(svc, "alpha", limit=3)["items"]) == 3
