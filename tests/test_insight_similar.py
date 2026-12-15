"""Похожие решения используют только доступные локальные источники."""
import pytest

from mailarchiver import insight_text, insights, search
from mailarchiver.errors import ValidationError
from test_insight_operations import _edit
from test_insights import T, add, sync
from test_replies import H, _admin, _seed
from test_search import _accounts


def test_similar_solutions_are_explainable_and_link_the_last_answer_before_closure(services, monkeypatch):
    svc = services
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL", raising=False)
    a, b = _accounts(svc)
    svc.db.create_employee(full_name="Иван", department="Склад", account_id=b)
    source = add(svc, a, "now", subject="Срочная доставка")
    old = add(svc, b, "old", subject="Доставка курьером")
    add(svc, b, "reply", parent="old", sent=True, minutes=1)
    final = add(svc, a, "solved", parent="reply", sent=True, minutes=2, subject="В пути")
    phone = add(svc, a, "phone", subject="Shipping")
    excluded = add(svc, a, "excluded", subject="Срочная доставка")
    add(svc, a, "open", subject="Срочная доставка")
    sync(svc)
    for cid, ts in ((old, T+200), (phone, T+210), (source, T+220)):
        _edit(svc, cid, ts, state="resolved")
    _edit(svc, excluded, T+200, state="excluded")
    add(svc, b, "after", parent="solved", sent=True, minutes=30, subject="Очень поздно")
    sync(svc, T+H)
    opts = dict(card_id=source, now=T+H)
    hits = insight_text.similar(svc, **opts)
    assert hits["method"] == "tfidf" and hits["source"]["message_id"] == source
    assert {x["card_id"] for x in hits["items"]} == {old, phone}
    assert "Очень поздно" not in str(hits) and "excluded" not in str(hits)
    [hit] = insight_text.similar(svc, require_reply=True, account_id=b, department="Склад", **opts)["items"]
    assert hit["question"]["message_id"] == old and hit["answer"]["message_id"] == final
    assert hit["answer"]["folder"] == "Sent" and hit["answer"]["account_id"] == a
    assert "доставка" in hit["words"] and "Доставка" in hit["topics"]
    assert hit["similarity"] > 0
    [other] = insight_text.similar(svc, since=T+210, **opts)["items"]
    assert other["answer"] is None and other["topics"] == ["Доставка"]
    assert not insight_text.similar(svc, until=T+200, **opts)["items"]
    assert not insight_text.similar(svc, department="Другое", **opts)["items"]
    monkeypatch.setattr(insight_text, "_LIMIT", 1)
    assert insight_text.similar(svc, **opts) == hits  # оценка не зависит от размера страницы
    with pytest.raises(ValidationError):
        insight_text.similar(svc, card_id=excluded)
    with pytest.raises(ValidationError):
        insight_text.similar(svc, limit=21, **opts)


def test_similarity_honors_policy_even_during_inference(services, monkeypatch):
    svc = services
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL", raising=False)
    svc.set_rt("search", "index_bodies", True)
    a, _ = _accounts(svc)
    source = add(svc, a, "today", subject="Здравствуйте", body="Доставьте вчера\nС уважением,\nподпись")
    old = add(svc, a, "old", subject="Архив", body="Доставка отправлена\n> цитата")
    add(svc, a, "reply", parent="old", sent=True, minutes=5, body="Прибудет утром.")
    sync(svc)
    _edit(svc, old, T+H, state="resolved")
    search.index_pending(svc)
    opts = dict(card_id=source, now=T+H)
    assert not insight_text.similar(svc, **opts)["items"]
    hits = insight_text.similar(svc, with_text=True, **opts)
    assert hits["with_body"] == 1 and hits["items"][0]["answer"]["excerpt"] == "Прибудет утром."
    assert "цитата" not in str(hits) and "подпись" not in str(hits)
    svc.set_rt("search", "enabled", False)
    assert not insight_text.similar(svc, with_text=True, **opts)["items"]
    assert not insight_text.analyze(svc, **opts)["with_body"]
    svc.set_rt("search", "enabled", True)

    def changed(query, docs):
        svc.set_rt("search", "index_bodies", False)
        return "onnx", [0.9] * len(docs)

    monkeypatch.setattr(insight_text, "_semantic", changed)
    with pytest.raises(ValidationError, match="измени"):
        insight_text.similar(svc, with_text=True, **opts)
    assert insight_text.similar(svc, with_text=True, **opts)["with_body"] == 0
    svc.set_rt("replies", "exclude_senders", ["@example.org"])
    with pytest.raises(ValidationError):
        insight_text.similar(svc, **opts)


def test_similar_admin_route_and_bounded_arguments(client):
    _admin(client)
    svc, _, _ = _seed(client)
    insights.refresh(svc)
    first, second = insights.board(svc)["items"]
    insights.edit(svc, second["id"], "adm", {"state": "resolved"}, revision=second["revision"])
    url = f"/api/insights/cards/{first['id']}/similar"
    assert client.post(url, json={"days": 30, "limit": 3}).json()["examined"] == 1
    assert client.post(url, json={"days": -1}).status_code == 422
    assert client.post(url, json={"limit": 21}).status_code == 422
    assert client.post(url, json={"query": "secret"}).status_code == 422
    assert client.post("/api/insights/cards/999999/similar", json={}).status_code == 400


def test_resolution_outside_last_300_competes_with_all_candidates(services, monkeypatch):
    svc = services
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL", raising=False)
    a, _ = _accounts(svc)
    first = add(svc, a, "earliest", subject="Срочная доставка")
    for i in range(305):
        add(svc, a, f"mail{i}", subject="Документы")
    source = add(svc, a, "source", subject="Срочная доставка")
    sync(svc)
    svc.db.execute("UPDATE insight_cards SET state='resolved',closed_at=? WHERE id<>?", (T+60, source))
    opts = dict(card_id=source, limit=1, now=T+H)
    result = insight_text.similar(svc, **opts)
    assert result["examined"] == 306 and result["matched"] == 1 and not result["truncated"]
    assert result["items"][0]["card_id"] == first
    monkeypatch.setattr(insight_text, "_LIMIT", 48)
    assert insight_text.similar(svc, **opts) == result
    monkeypatch.setenv("MAILARCHIVER_INSIGHTS_MODEL", "/synthetic")
    monkeypatch.setattr(insight_text, "_semantic", lambda q, docs: ("onnx", [float(d == q) for d in docs]))
    model_result = insight_text.similar(svc, **opts)
    assert model_result["method"] == "onnx" and model_result["items"] == result["items"]


def test_reject_if_search_data_changed_between_tfidf_passes(monkeypatch):
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL", raising=False)
    revision = 0

    def pages():
        nonlocal revision
        revision += 1
        for i in (1, 2):
            yield [({"id": i, "revision": revision, "closed_at": 1}, {"body": ""}, "термин")]

    with pytest.raises(ValidationError, match="изменились"):
        insight_text._rank_pages("термин", pages, 5)
