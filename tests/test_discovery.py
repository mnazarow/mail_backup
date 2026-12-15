import pytest

from mailarchiver import discovery, insight_text, search, semantic
from mailarchiver.errors import ValidationError
from test_quarantine import _acc, _put, _raw
from test_replies import _admin


def test_hybrid_ratings_and_reset(client, monkeypatch):
    _admin(client)
    svc = client.app.state.services
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL", raising=False)
    svc.cfg.data["search"]["semantic"] = True
    a, b = _acc(svc), _acc(svc, "Y")
    for who in (a, b):
        _put(svc, who, "INBOX", 1, _raw("Клиент", "Счёт №34 не оплачен. Ждём ответ."))
        _put(svc, who, "INBOX", 2, _raw("Клиент", "Документ уже отправлен."))
    search.index_pending(svc)
    assert semantic.index(svc) == 4
    result = client.post("/api/semantic/find", json={"query": "счет", "hybrid": True, "account_id": a}).json()
    assert result["examined"] == 1
    item, = result["items"]
    assert item["account_id"] == a
    info = item["evidence"]
    assert info["state"] == "open" and info["ref"] == "счет 34" and info["quote"] in item["excerpt"]
    mid = item["message_id"]
    assert all("счет" not in r[0] for r in svc.db.query("SELECT term FROM semantic_terms"))
    for value in (False, True):
        resp = client.post("/api/semantic/feedback", json={"message_id": mid, "query": "счет", "useful": value})
        assert resp.json() == {"ok": True}
        assert semantic.status(svc)["useful"] == int(value) and semantic.status(svc)["ratings"] == 1
    svc.db.execute("DELETE FROM semantic_vectors")
    assert not svc.db.scalar("SELECT COUNT(*) FROM semantic_terms")
    assert not semantic.status(svc)["ratings"]
    for q in (" ", "счет"):
        with pytest.raises(ValidationError):
            discovery.feedback(svc, "test", q, mid, True, semantic._policy(svc)[0])


def test_evidence_does_not_guess():
    evidence = discovery.evidence("invoice", "Invoice 42 paid. I'll send it tomorrow.")
    assert evidence["state"] == "paid" and evidence["ref"] == "invoice 42"
    evidence = discovery.evidence("счёт", "Счёт 42 оплачен, счёт 74 не оплачен.")
    assert not evidence["state"] and not evidence["ref"]
    p = discovery.evidence("верну", "Верну 300 USD завтра.")
    assert p["commitment"] and p["dates"] and p["amounts"] == ["300 USD"]
    assert not discovery.evidence("a", "")["quote"]
    assert len(list(discovery.bands([1, 0]*12))) == 8
    assert not list(discovery.bands([0]*12))


def test_extreme_token_expansion(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(insight_text, "_model_version", lambda f: None)
    def tokenizer(s):
        return SimpleNamespace(ids=[1]*len(s)*4, offsets=[(0, 0)]*len(s)*4)
    monkeypatch.setattr(insight_text, "_reader", lambda *a: SimpleNamespace(encode=tokenizer))
    s = "abc😊" * 350
    pieces = list(insight_text.segments(s, "model"))
    assert all(len(v) <= 64 and v == s[i:i+len(v)] for i, v in pieces)
    assert set().union(*(set(range(i, i+len(v))) for i, v in pieces)) == set(range(len(s)))
