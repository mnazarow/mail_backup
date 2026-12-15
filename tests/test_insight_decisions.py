"""Проверки управления обращениями, датированных назначений и вычисляемых показателей."""
import csv
import io
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from mailarchiver import insight_clients as clients
from mailarchiver import insight_kpi, insight_staff, insight_workload, insights, reports, search
from mailarchiver.errors import ValidationError
from test_insight_operations import _edit
from test_insights import T, add, sync
from test_replies import D, H, Box, _raw, _seed
from test_reports_dispatch import _clock, _schedule
from test_search import _accounts


@pytest.mark.parametrize("closed", ["resolved", "excluded"])
def test_reactivated_wait_matches_board_contact_report_and_workload(services, closed):
    svc = services
    a, _ = _accounts(svc)
    q = add(svc, a, "q")
    last = add(svc, a, "clarification", parent="q", minutes=2)
    sync(svc)
    _edit(svc, q, T+H, state=closed, due_at=T+2*H)
    if closed == "excluded":
        with pytest.raises(ValidationError):
            _edit(svc, q, T+D, state="waiting")
    _edit(svc, q, T+5*D, state="working")
    now = T+5*D+60
    [item] = insights.board(svc, now=now)["items"]
    assert item["waiting_for"] == "team" and item["age_s"] == 60
    assert item["customer_wait_s"] == H+60 and not item["overdue"] and item["due_at"] is None
    data = clients.profile(svc, q, now=now, kind="unanswered")
    assert data["unanswered"] == data["matched"] == 1 and data["messages"][0]["id"] == last
    assert data["forgotten"] == 0
    opts = dict(since=T, until=now+1, now=now)
    assert insights.report(svc, **opts)["summary"]["unanswered"] == 1
    assert insights.report(svc, as_of=T+4*D, **opts)["summary"]["unanswered"] == 0
    assert insight_workload.workload(svc, **opts)["staff"][0]["waiting"] == 1
    assert clients.profile(svc, q, now=T+8*D)["forgotten"] == 1
    assert clients.profile(svc, q, now=T+12*D)["lost"] == 1
    add(svc, a, "reply", parent="clarification", sent=True, minutes=6*24*60)
    sync(svc, T+6*D)
    assert clients.profile(svc, q, now=T+6*D)["unanswered"] == 0


def test_account_history_changes_before_delayed_indexing(services, monkeypatch):
    svc = services
    a, b = _accounts(svc)
    clock = T-H
    monkeypatch.setattr(insight_staff, "time", SimpleNamespace(time=lambda: clock))
    first = svc.db.create_employee(full_name="Анна", department="Приём", email="buh@x", account_id=a)
    second = svc.db.create_employee(full_name="Борис", department="Склад", email="sales@x", account_id=b)
    add(svc, a, "incoming")
    clock = T+60
    svc.db.update_employee(first, department="Финансы")
    svc.db.update_employee(first, department="Финансы")
    svc.db.update_employee(second, full_name="Влад", department="Сбыт")
    add(svc, b, "response", parent="incoming", sent=True, minutes=1)
    clock = T+120
    svc.db.unlink_employee_account(b)
    svc.db.delete_employee(first)
    svc.db.link_employee_account(second, a)
    sync(svc, T+H)
    assert svc.db.scalar("SELECT COUNT(*) FROM insight_staff_history WHERE account_id=?", (a,)) == 4
    opts = dict(since=T, until=T+D, now=T+H)
    d = insight_workload.workload(svc, **opts)
    assert not d["estimated_staff"]
    assert d["cross_team"] == [{"source": "Приём", "target": "Сбыт", "count": 1,
                               "mean_response_s": 60, "on_time": 1}]
    assert len(insight_workload.workload(svc, department="Сбыт", **opts)["staff"]) == 1
    assert insights.report(svc, group_by="department", **opts)["rows"][0]["group"] == "Приём"
    assert insights.report(svc, group_by="reply_department", **opts)["rows"][0]["group"] == "Сбыт"
    assert "Влад" in insights.report(svc, group_by="responder", **opts)["rows"][0]["group"]
    assert "Влад" not in str(insights.report(svc, mask=True, group_by="responder", **opts))
    assert insights.report(svc, as_of=T, group_by="responder", **opts)["rows"][0]["group"] == "Без первого ответа"
    m = insight_staff.Directory(svc.db)
    assert m.at(a, T+60)[0] == "Финансы" and m.at(a, clock)[0] == "Сбыт"
    assert m.at(b, clock)[0] == "Без отдела"
    assert m.at(a, T-D)[0] == "Приём" and m.estimated
    svc.db.delete_account(b)
    assert not svc.db.scalar("SELECT 1 FROM insight_staff_history WHERE account_id=?", (b,))


def test_domain_paging_exact_drilldown_across_boxes_and_risk_reasons(services, monkeypatch):
    svc = services
    a, b = _accounts(svc)
    box = Box(svc)
    for i, (account, sender) in enumerate([(a, "one@z.test"), (a, "two@z.test"), (b, "one@z.test"),
                                          (b, "three@az.test"), (b, "local@x"), (b, "skip@z.test")]):
        raw = _raw(frm=sender, to=svc.db.get_account(account).username, ts=T, mid=f"q{i}@test")
        box.add(account, raw, ts=T, subject="Жалоба")
    svc.set_rt("replies", "exclude_senders", ["skip@z.test"])
    sync(svc, T+8*D)
    monkeypatch.setattr(clients, "_SCAN", 1)
    monkeypatch.setattr(clients, "_BATCH", 1)
    opts = dict(now=T+8*D, since=T+4*D)
    after, rows = None, []
    for _ in range(6):
        result = clients.clients(svc, by_domain=True, limit=1, after=after, **opts)
        rows.extend(result["items"])
        after = result["next"]
        if not after:
            break
    assert [r["domain"] for r in rows] == ["z.test", "az.test"]
    assert rows[0]["contacts"] == rows[0]["risk"] == rows[0]["silent"] == 2
    assert rows[0]["lost"] == rows[0]["cards"] == rows[0]["complaints"] == 3
    assert rows[0]["repeat"] == 1
    assert rows[0]["current"] == 0 and rows[0]["previous"] == 3
    [one] = clients.clients(svc, **opts, domain="Z.TEST", by_domain=True, focus="repeat", account_id=a)["items"]
    assert one["contacts"] == 1 and one["cards"] == one["unanswered"] == 2
    [contact] = clients.clients(svc, query="one@", domain="z.test", focus="risk", **opts)["items"]
    assert set(contact["risks"]) == {"repeat_complaint", "forgotten", "lost", "silent"}
    assert not clients.clients(svc, domain="test", **opts)["items"]
    assert not clients.clients(svc, domain="z.test", by_domain=True, query="%", **opts)["items"]
    assert clients.clients(svc, domain="z.test", focus="silent", by_domain=True, **opts)["items"]
    assert not clients.clients(svc, domain="z.test", focus="lost", by_domain=True, now=T+7*D-1)["items"]


def test_manual_signal_reviews_honor_text_policy_exclusion_and_conflicts(services):
    svc = services
    svc.set_rt("search", "index_bodies", True)
    a, b = _accounts(svc)
    q = add(svc, a, "question", subject="Жалоба")
    answer = add(svc, b, "answer", parent="question", sent=True, minutes=5, body="Отправим завтра. Позвоню сегодня.")
    sync(svc, T+4*D)
    search.index_pending(svc)
    now = T+4*D
    params = dict(signal="promise", status="kept", revision=0, now=now)
    assert clients.profile(svc, q, now=now, with_text=True)["review"] == 2
    with pytest.raises(ValidationError):
        clients.review(svc, answer, "admin", **params)
    assert clients.review(svc, answer, "admin", with_text=True, **params)["revision"] == 1
    with pytest.raises(ValidationError):
        clients.review(svc, answer, "admin", with_text=True, **params)
    assert not clients.clients(svc, now=now, with_text=True, focus="review")["items"]
    assert "kept" not in str(clients.profile(svc, q, now=now))
    clients.review(svc, q, "admin", signal="complaint", status="resolved", revision=0, now=now)
    assert not clients.clients(svc, now=now, focus="open_complaint")["items"]
    assert clients.profile(svc, q, now=now)["complaints"] == 1
    assert "Отправим" not in str([dict(r) for r in svc.db.query("SELECT * FROM insight_reviews")])
    params.update(status="pending", revision=1)
    assert clients.review(svc, answer, "admin", with_text=True, **params)["revision"] == 2
    assert clients.profile(svc, q, now=now, with_text=True)["review"] == 2
    svc.set_rt("search", "index_bodies", False)
    profile = clients.profile(svc, q, with_text=True, now=now)
    assert "Отправим" not in str(profile) and profile["messages"][0]["reviews"] == {}
    with pytest.raises(ValidationError):
        clients.review(svc, answer, "admin", with_text=True, **params)
    svc.set_rt("replies", "exclude_senders", ["@example.org"])
    with pytest.raises(ValidationError):
        clients.review(svc, q, "admin", signal="complaint", status="pending", revision=1, now=now)
    svc.db.delete_message_index(q)
    assert not svc.db.scalar("SELECT 1 FROM insight_reviews WHERE message_id=?", (q,))


@pytest.mark.parametrize("source", [
    "total ** 2", "open(1)", "total.__class__", "unknown", "1e10", "1+2)", "(total", "()", "1,5",
    "(total)2", "1 2", "**", "1 /", "1\n2", "total * [0]", "(1)"*90, "("*13+"1"+")"*13, "1+"*32+"1",
])
def test_formula_rejects_invalid_and_excessive_input(source):
    with pytest.raises(ValidationError):
        insight_kpi.compile_formula(source, insights.METRICS)


@pytest.mark.parametrize(("source", "expected"), [
    ("100 * (answered - 1) / total", 33.3333), ("-(1+2)*-4/3", 4), ("2+3*4-6/3", 12),
    ("1/0", None), ("1 / (total-3)", None), ("total + first_response_s", None),
    ("9"*120, None), ("1 - -0.1 - 0.2", 0.9), ("--total", 3),
])
def test_formula_arithmetic(source, expected):
    formula = insight_kpi.compile_formula(source, insights.METRICS)
    assert formula({"answered": 2, "total": 3, "first_response_s": None}) == expected


def test_admin_company_formula_export_and_signed_schedule(client, monkeypatch):
    svc, due, out = _clock(client, monkeypatch)
    _seed(client)
    insights.refresh(svc)
    [company] = client.post("/api/insights/clients", json={"by_domain": True}).json()["items"]
    assert company["domain"] == "p.ru" and company["contacts"] == 2
    query = dict(group_by="domain", formula="100 * unanswered / total", mask=True)
    result = client.get("/api/insights/report", params=query).json()
    assert "p.ru" not in str(result) and result["summary"]["kpi"] == 100
    assert result["previous"]["kpi"] is None and result["rows"][0]["kpi"] == 100
    assert result["columns"][-1]["key"] == "kpi"
    csv_text = client.get("/api/insights/report", params=dict(query, format="csv")).content.decode("utf-8-sig")
    assert list(csv.reader(io.StringIO(csv_text), delimiter=";"))[-1][-1] == "100.0"
    assert client.get("/api/insights/report", params={"formula": "a()"}).status_code == 400
    _schedule(client, filters=query)
    assert reports.dispatch(svc, due) == 1
    wb = load_workbook(io.BytesIO(out[0]["attachments"][1][2]))
    assert wb.active.cell(wb.active.max_row, wb.active.max_column).value == 100
    assert wb.active.cell(1, wb.active.max_column).value.endswith(query["formula"])
    assert out[0]["attachments"][0][2].startswith(b"%PDF-")
    wb.close()
