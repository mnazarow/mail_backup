"""Размеченные синтетические письма и сквозная проверка контекста одной переписки."""
import json

import pytest

from mailarchiver import discovery, insight_clients, insight_language, insight_text, search
from mailarchiver.errors import ValidationError
from scripts.qa.insight_quality import DEFAULT, LABELS, evaluate
from test_insight_operations import _edit
from test_insights import T, add, sync
from test_replies import D, H, _admin
from test_search import _accounts


def test_labeled_examples_and_quality_denominators():
    result = evaluate(json.loads(DEFAULT.read_text(encoding="utf-8")))
    assert result["samples"] >= 48 and not result["mistakes"]
    for label in LABELS:
        metric = result["scores"][label]
        assert metric["tp"] >= 5 and metric["precision"] == metric["recall"] == 1
    # Ложноположительные и ложноотрицательные примеры, пустой знаменатель.
    report = evaluate([{"body": "Срочно секрет", "labels": ["promise"]},
                       {"subject": "Критично", "labels": ["urgent"]}])
    assert report["scores"]["urgent"]["precision"] == 0.5
    assert report["scores"]["promise"]["recall"] == 0
    assert report["scores"]["promise"]["precision"] is None
    assert report["scores"]["complaint"]["recall"] is None
    assert "секрет" not in str(report)
    for invalid in ([], {}, [None], [{"body": 42, "labels": []}], [{"body": "Hi", "labels": ["typo"]}]):
        with pytest.raises(ValueError):
            evaluate(invalid)


@pytest.mark.parametrize("phrase,tone", [
    ("Мы не довольны", "negative"), ("Я недовольна доставкой", "negative"),
    ("Не доволен и не удовлетворён", "negative"), ("Спасибо. Я довольна доставкой.", "positive"),
    ("Спасибо, но это ужасно", "mixed"), ("Претензий не имею.", None),
    ("Я не собираюсь отказываться от услуг.", None), ("Без претензий", None),
])
def test_negation_and_inflection(phrase, tone):
    signals = insight_language.signals(phrase)
    assert signals["tone"] == tone and not signals["leaving"]
    assert not discovery.evidence("платёж", "Не отправим платёж завтра.")["commitment"]
    assert discovery.evidence("платёж", "Платёж отправим завтра.")["commitment"]


def test_promise_links_later_message_without_automatic_closure(services, monkeypatch):
    svc = services
    a, b = _accounts(svc)
    origin = add(svc, a, "q", subject="Доставка")
    promise = add(svc, a, "promise", parent="q", sent=True, minutes=2, subject="Re: Доставка",
                  body="Завтра отправим заказ №32. Позвоню сегодня.")
    proof = add(svc, b, "done", parent="promise", sent=True, minutes=3, subject="Re: Доставка",
                body="Заказ №32 отправлен.\n> Завтра отправим заказ №32.")
    sync(svc)
    search.index_pending(svc)
    monkeypatch.setattr(insight_clients, "_BATCH", 1)
    now = T+4*D
    assert not insight_clients.profile(svc, origin, kind="evidence", now=now)["matched"]
    data = insight_clients.profile(svc, origin, kind="evidence", now=now, with_text=True)
    assert data["matched"] == data["evidence"] == 1 and data["review"] == 2
    [message] = data["messages"]
    assert message["id"] == promise
    sent, call = message["promises"]
    assert sent["evidence"] == {"message_id": proof, "account_id": b, "folder": "Sent", "ts": T+180}
    assert sent["check"] and "evidence" not in call
    [hit] = insight_text.analyze(svc, only="evidence", now=now)["items"]
    assert hit["promises"] == message["promises"]
    assert not insight_text.analyze(svc, only="evidence", now=now, until=T+180)["items"]
    [contact] = insight_clients.clients(svc, focus="evidence", with_text=True, now=now)["items"]
    assert contact["evidence"] == 1
    insight_clients.review(svc, promise, "admin", signal="promise", status="kept", revision=0,
                           with_text=True, now=now)
    assert not insight_text.analyze(svc, only="check", now=now)["items"]
    svc.set_rt("search", "index_bodies", False)
    assert not insight_text.analyze(svc, only="evidence", now=now)["items"]
    assert not insight_clients.profile(svc, origin, kind="evidence", now=now, with_text=True)["matched"]


@pytest.mark.parametrize("message,sent,parent,found", [
    ("Получили заказ №32", False, "p", True),
    ("Не получили заказ №32", False, "p", False),
    ("Отправили заказ №32", False, "p", False),
    ("Отправили заказ №32", True, "p", True),
    ("Отправили заказ №33", True, "p", False),
    ("Отправили заказ №32?", True, "p", False),
    ("Не отправили заказ №32", True, "p", False),
    ("Принято.\n> Получили заказ №32.", False, "p", False),
    ("Отправили заказ №32", True, "other", False),
])
def test_followup_needs_positive_matching_action_in_same_thread(services, message, sent, parent, found):
    svc = services
    a, _ = _accounts(svc)
    add(svc, a, "q")
    add(svc, a, "other")
    add(svc, a, "p", parent="q", sent=True, minutes=1, subject="Отправим заказ №32 завтра.")
    add(svc, a, "r", parent=parent, sent=sent, minutes=2, subject="Re: Отправили заказ №32", body=message)
    sync(svc)
    search.index_pending(svc)
    assert bool(insight_text.analyze(svc, only="evidence", now=T+H)["items"]) == found


def test_repeated_unresolved_complaints_delay_and_churn(services):
    svc = services
    a, _ = _accounts(svc)
    svc.set_rt("replies", "sla_hours", 1)
    first = add(svc, a, "problem", subject="Не довольны доставкой", body="Проблема не решена.")
    second = add(svc, a, "two", minutes=1, subject="Жалоба на доставку", body="Уходим к конкуренту.")
    add(svc, a, "ok", minutes=2, subject="Претензий нет.")
    sync(svc)
    search.index_pending(svc)
    now = T + 2*H
    opts = dict(now=now, with_text=True)
    assert not insight_clients.clients(svc, focus="leaving", now=now)["items"]
    [contact] = insight_clients.clients(svc, focus="leaving", **opts)["items"]
    assert contact["repeat_topics"] == {"Доставка": 2} and contact["unresolved"] == 2
    assert contact["delay"] == 3 and contact["delay_reasons"] == {"owner": 3, "sla": 3}
    assert {"repeat_complaint", "delay", "leaving"}.issubset(contact["risks"])
    assert insight_clients.profile(svc, first, kind="delay", **opts)["matched"] == 3
    assert insight_clients.profile(svc, first, kind="leaving", **opts)["messages"][0]["id"] == second
    [domain] = insight_clients.clients(svc, by_domain=True, focus="unresolved", **opts)["items"]
    assert domain["unresolved"] == 2 and domain["leaving"] == 1
    assert insight_text.analyze(svc, only="unresolved", now=now)["items"][0]["message_id"] == first
    _edit(svc, second, now, state="resolved")
    row = insight_clients.profile(svc, first, kind="unresolved", **opts)
    assert row["matched"] == 1 and not row["repeat_topics"] and not row["leaving"]
    insight_clients.review(svc, first, "a", signal="complaint", status="dismissed", revision=0, now=now)
    assert not insight_clients.clients(svc, focus="unresolved", **opts)["items"]


def test_analysis_exclusions_and_changed_policy(services, monkeypatch):
    a, _ = _accounts(services)
    add(services, a, "n", subject="Спасибо, но мы не довольны!")
    sync(services)
    assert insight_text.analyze(services, only="negative", now=T+H)["matched"] == 1

    def change(*_):
        services.set_rt("replies", "exclude_senders", ["@example.org"])
        return "tfidf", [1.0]
    monkeypatch.setattr(insight_text, "_semantic", change)
    with pytest.raises(ValidationError):
        insight_text.analyze(services, now=T+H, query="Спасибо")
    assert not insight_text.analyze(services, now=T+H)["items"]


def test_insight_new_filters_admin_api(client, monkeypatch):
    monkeypatch.setattr("test_insights.T", 1600000000)
    _admin(client)
    svc = client.app.state.services
    a, _ = _accounts(svc)
    cid = add(svc, a, "api", subject="Проблема не решена. Расторгаем договор")
    sync(svc)
    for kind in ("leaving", "unresolved"):
        assert client.post("/api/insights/analysis", json={"days": 0, "only": kind, "full_history": True}).json()["matched"] == 1
        assert client.post("/api/insights/clients", json={"focus": kind}).json()["items"][0][kind] == 1
        assert client.get(f"/api/insights/clients/{cid}", params={"kind": kind}).json()["matched"] == 1


def test_external_labeled_sample_is_distinct_from_regression_examples():
    trained = json.loads(DEFAULT.read_text(encoding="utf-8"))
    examples = json.loads(DEFAULT.with_name("insight_holdout.json").read_text(encoding="utf-8"))
    assert not ({r["body"] for r in trained if "body" in r} & {r["body"] for r in examples})
    result = evaluate(examples)
    assert result["samples"] == 24
    for label, minimum in {"complaint": 6, "urgent": 3, "promise": 5, "unresolved": 4, "leaving": 2}.items():
        assert result["scores"][label]["tp"] >= minimum


def test_customer_and_full_text_history_over_multiple_pages(services, monkeypatch):
    svc = services
    a, _ = _accounts(svc)
    first = add(svc, a, "old", subject="Недовольны доставкой", body="Отправим завтра.")
    for i in range(401):
        add(svc, a, f"plain{i}", subject="Новый вопрос", minutes=10)
    latest = add(svc, a, "last", subject="Жалоба на доставку", minutes=15)
    sync(svc, T+D)
    search.index_pending(svc)
    assert insight_text.analyze(svc, now=T+D, only="promise")["truncated"]
    opts = dict(now=T+D, full_history=True)
    data = insight_text.analyze(svc, **opts, only="promise")
    assert data["examined"] == 403 and not data["truncated"]
    assert data["matched"] == 1 and data["items"][0]["message_id"] == first
    assert insight_text.analyze(svc, **opts, limit=1)["items"][0]["message_id"] == latest
    docs = insight_text.analyze(svc, **opts, query="доставка", limit=1)
    assert docs["examined"] == 403 and docs["matched"] == 2 and len(docs["items"]) == 1
    assert insight_text.analyze(svc, **opts, since=T+1, only="promise")["matched"] == 0
    monkeypatch.setattr(insight_text, "_LIMIT", 57)
    assert insight_text.analyze(svc, **opts, query="доставка", limit=1) == docs
    contact = insight_clients.profile(svc, first, now=T+D, offset=400, limit=3)
    assert contact["matched"] == contact["cards"] == 403
    assert contact["repeat_topics"] == {"Доставка": 2}
    assert contact["messages"][-1]["id"] == first


def test_followup_across_analysis_pages_and_tied_timestamps(services, monkeypatch):
    svc = services
    a, _ = _accounts(svc)
    add(svc, a, "one", subject="Срочно")
    promise = add(svc, a, "p", sent=True, parent="one", subject="Верну деньги", minutes=1)
    add(svc, a, "two", subject="Второй вопрос", minutes=1)
    add(svc, a, "r", sent=True, parent="p", subject="Спасибо", minutes=1)
    proof = add(svc, a, "return", sent=True, parent="r", subject="Деньги вернул", minutes=2)
    sync(svc)
    opts = dict(full_history=True, now=T+H)
    expected = insight_text.analyze(svc, **opts)
    monkeypatch.setattr(insight_text, "_LIMIT", 1)
    assert insight_text.analyze(svc, **opts) == expected
    [result] = insight_text.analyze(svc, only="evidence", **opts)["items"]
    assert result["message_id"] == promise
    assert result["promises"][0]["evidence"]["message_id"] == proof


@pytest.mark.parametrize("operation", ["exclude", "remove", "policy"])
def test_analysis_rechecks_returned_sources_after_inference(services, monkeypatch, operation):
    a, _ = _accounts(services)
    mid = add(services, a, "q", subject="Доставка")
    sync(services)
    search.index_pending(services)

    def concurrent_change(query, docs):
        if operation == "exclude":
            _edit(services, mid, T+H, state="excluded")
        elif operation == "remove":
            services.db.delete_message_index(mid)
        else:
            services.set_rt("search", "index_bodies", False)
        return "tfidf", [1.0]

    monkeypatch.setattr(insight_text, "_semantic", concurrent_change)
    with pytest.raises(ValidationError, match="изменил"):
        insight_text.analyze(services, now=T+H, query="доставка", full_history=True)
