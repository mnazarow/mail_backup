"""Аварийные и пограничные ситуации в исторических отчётах, CRM и учёте работы с почтой."""

import csv
import io
import json
from datetime import datetime, timedelta, timezone

import pytest
from openpyxl import load_workbook

from mailarchiver import insight_clients as contacts, insight_workload as ops
from mailarchiver import insights as ins, reports, search
from mailarchiver.errors import ValidationError
from test_insights import T, add, sync
from test_replies import Box, D, H, _admin, _raw, _seed
from test_reports_dispatch import _clock, _schedule
from test_search import _accounts


def _edit(svc, cid, now, **fields):
    rev = svc.db.scalar("SELECT revision FROM insight_cards WHERE id=?", (cid,))
    ins.edit(svc, cid, "admin", fields, revision=rev, now=now)


def test_reopen_after_phone_call_and_multiple_closed_gaps(services):
    svc = services
    svc.set_rt("replies", "sla_hours", 4)
    a, b = _accounts(svc)
    cid = add(svc, a, "q")
    sync(svc, T)
    _edit(svc, cid, T+600, state="resolved")
    add(svc, a, "again", parent="q", minutes=1440)
    sync(svc, T+D+300)
    [card] = ins.board(svc, now=T+D+300)["items"]
    assert card["state"] == "reopened" and card["reopens"] == 1
    assert card["customer_wait_s"] == 900 and card["age_s"] == 300 and card["sla"] == "unverified"
    assert not card["overdue"] and not card["escalated"]
    _edit(svc, cid, T+D+600, state="resolved")
    add(svc, a, "again2", parent="again", minutes=2880)
    add(svc, b, "reply", parent="again2", minutes=2885, sent=True)
    sync(svc, T+2*D+600)
    [card] = ins.board(svc, now=T+2*D+600)["items"]
    assert card["reopens"] == 2 and card["state"] == "waiting"
    assert card["age_s"] is None and card["customer_wait_s"] == 1500
    assert ins.report(svc, since=T-1, until=T+D, now=T+3*D)["summary"]["sla_total"] == 0


def test_post_resolution_mail_counts_as_work_not_second_answer(services):
    svc = services
    a, b = _accounts(svc)
    cid = add(svc, a, "q")
    add(svc, b, "answered", parent="q", minutes=10, sent=True)
    sync(svc, T+600)
    _edit(svc, cid, T+1200, state="resolved")
    add(svc, b, "courtesy", parent="answered", minutes=60, sent=True)
    sync(svc, T+H)
    opts = dict(since=T, until=T+H+1, now=T+H)
    summary = ins.report(svc, **opts)["summary"]
    assert summary["outgoing"] == 2 and summary["fcr_pct"] == 100 and summary["customer_wait_s"] == 600
    _edit(svc, cid, T+H+5, state="working")
    assert ins.detail(svc, cid, T+H+10)["card"]["age_s"] == 5
    assert ins.report(svc, as_of=T+H, **opts)["summary"]["fcr_pct"] == 100


def test_time_travel_reverts_owner_sla_exclusion_and_future_reply(services):
    svc = services
    a, b = _accounts(svc)
    cid = add(svc, a, "q")
    add(svc, b, "old", minutes=-1440)
    sync(svc, T)
    _edit(svc, cid, T+60, owner="Первый", sla_hours=2, priority="urgent")
    _edit(svc, cid, T+5*60, owner="Второй", state="forwarded")
    add(svc, b, "answer", parent="q", minutes=180, sent=True)
    add(svc, a, "new", minutes=210)
    sync(svc, T+4*H)
    _edit(svc, cid, T+4*H, state="excluded")
    opts = dict(since=T, until=T+D, now=T+2*D)
    d = ins.report(svc, group_by="owner", as_of=T+60, priority="urgent", **opts)
    assert d["summary"]["total"] == 1 and d["summary"]["unanswered"] == 1
    assert d["rows"][0]["group"] == "Первый" and not d["summary"]["transfers"]
    assert ins.report(svc, owner="Второй", as_of=T+180, **opts)["summary"]["total"] == 0
    late = ins.report(svc, as_of=T+2*H+1, state="forwarded", **opts)["summary"]
    assert late["overdue"] == 1 and late["sla_pct"] == 0 and late["transfers"] == 1
    answered = ins.report(svc, as_of=T+3*H, **opts)["summary"]
    assert answered["mean_response_s"] == answered["max_response_s"] == 3*H
    assert ins.report(svc, as_of=T+4*H, owner="Второй", **opts)["summary"]["total"] == 0
    d = ins.report(svc, period_end=True, **opts)
    assert d["as_of"] == T+D-1 and d["previous_as_of"] == T-1
    assert d["previous"]["customer_wait_s"] == D-1 and d["previous"]["overdue"] == 0
    with pytest.raises(ValidationError):
        ins.report(svc, as_of=T+3*D, **opts)
    with pytest.raises(ValidationError):
        ins.report(svc, period_end=True, as_of=T, **opts)


def test_customer_across_boxes_offers_complaints_promises_and_policy(services):
    svc = services
    svc.set_rt("search", "index_bodies", True)
    a, b = _accounts(svc)
    q = add(svc, a, "q", subject="Жалоба по заказу")
    add(svc, b, "q", subject="Жалоба по заказу")
    add(svc, b, "r", minutes=5, sent=True, parent="q", subject="Ответ", body="Отправим завтра.\nС уважением,\nтайна")
    offer = add(svc, b, "offer", sent=True, minutes=10, subject="Коммерческое предложение")
    add(svc, a, "follow", parent="r", minutes=240, subject="Претензия к работе")
    sync(svc, T+35*D)
    search.index_pending(svc)
    opts = dict(now=T+35*D, since=T+5*D)
    [contact] = contacts.clients(svc, focus="repeat_complaint", account_id=a, **opts)["items"]
    assert contact["incoming"] == contact["outgoing"] == 2 and len(contact["accounts"]) == 2
    assert contact["current"] == 0 and contact["previous"] == 4 and contact["dormant"]
    assert contact["complaints"] == 2 and contact["offers"] == 1 and not contact["promises"]
    assert contact["unanswered"] == contact["forgotten"] == 1
    hist = contacts.profile(svc, q, kind="review", with_text=True, **opts)
    assert hist["promises"] == hist["review"] == hist["matched"] == 1 and hist["activity"]
    assert hist["messages"][0]["promises"][0]["due"] and "тайна" not in str(hist)
    assert contacts.profile(svc, q, kind="offer", **opts)["messages"][0]["id"] == offer
    add(svc, a, "reply-offer", parent="offer", minutes=2400, subject="Согласны")
    sync(svc, T+35*D)
    assert not contacts.clients(svc, focus="offer", **opts)["items"]
    svc.set_rt("search", "index_bodies", False)
    d = contacts.profile(svc, q, with_text=True, **opts)
    assert not d["with_text"] and not d["promises"] and "Отправим" not in str(d)
    assert [m["id"] for m in contacts.profile(svc, q, offset=1, limit=2, **opts)["messages"]] == [
        m["id"] for m in d["messages"][1:3]]
    with pytest.raises(ValidationError):
        contacts.profile(svc, q, kind="all")
    svc.set_rt("replies", "exclude_senders", ["@example.org"])
    with pytest.raises(ValidationError):
        contacts.profile(svc, q)


def test_contacts_pagination_duplicates_and_internal(services, monkeypatch):
    svc = services
    a, _ = _accounts(svc)
    box = Box(svc)
    for i, sender in enumerate(["one@p.test", "two@p.test", "three@p.test", "staff@x"]):
        box.add(a, _raw(frm=sender, to="buh@x", ts=T, mid=f"x{i}@p"), ts=T)
    sync(svc)
    monkeypatch.setattr(contacts, "_SCAN", 2)
    monkeypatch.setattr(contacts, "_BATCH", 1)
    current, found = None, []
    for _ in range(6):
        payload = contacts.clients(svc, now=T+120, after=current, limit=1)
        found.extend(row["peer"] for row in payload["items"])
        current = payload["next"]
        if current is None:
            break
    assert found == ["two@p.test", "three@p.test", "one@p.test"]
    assert not contacts.clients(svc, query="%", now=T+120)["items"]
    assert len(contacts.clients(svc, query="ONE@", now=T+120)["items"]) == 1
    with pytest.raises(ValidationError):
        contacts.clients(svc, after=123456789)
    with pytest.raises(ValidationError):
        contacts.clients(svc, focus="all")


def test_staff_answering_for_another_department_after_hours(services, monkeypatch):
    svc = services
    svc.set_rt("scheduler", "timezone", "UTC")
    a, b = _accounts(svc)
    for account, who, dept in ((a, "Анна", "Приём"), (b, "Влад", "Сбыт")):
        eid = svc.db.create_employee(full_name=who, email=svc.db.get_account(account).username, department=dept)
        svc.db.link_employee_account(eid, account)
    q = add(svc, a, "incoming")
    add(svc, a, "forgotten")
    add(svc, b, "response", sent=True, parent="incoming", minutes=24*60+5)
    add(svc, b, "extra", sent=True, parent="incoming", minutes=24*60+10)
    sync(svc, T+2*D)
    _edit(svc, q, T+2*D, owner="Анна")
    _edit(svc, q, T+2*D+1, owner="Влад", state="forwarded")
    monkeypatch.setattr(ops, "_BATCH", 1)
    opts = dict(since=T, until=T+4*D, now=T+4*D)
    d = ops.workload(svc, **opts, min_open=1, overdue_pct=100)
    assert d["transfer_count"] == 1 and d["transfers"] == [dict(source="Анна", target="Влад", count=1)]
    emp = {r["department"]: r for r in d["staff"]}
    assert emp["Приём"]["incoming"] == 2 and emp["Приём"]["forgotten"] == 1
    assert emp["Приём"]["overloaded"] and not emp["Сбыт"]["overloaded"]
    assert emp["Сбыт"]["outgoing"] == emp["Сбыт"]["weekend"] == emp["Сбыт"]["afterhours"] == 2
    assert emp["Сбыт"]["mean_response_s"] == emp["Сбыт"]["max_response_s"] == D+300
    assert emp["Сбыт"]["first_replies"] == 1 and emp["Сбыт"]["on_time"] == 0
    assert len(ops.workload(svc, department="Сбыт", **opts)["departments"]) == 1
    assert any("Влад" in x["group"] for x in ins.report(svc, group_by="responder", **opts)["rows"])
    with pytest.raises(ValidationError):
        ops.workload(svc, min_open=0, **opts)
    with pytest.raises(ValidationError):
        ops.workload(svc, since=None, now=T+4*D, until=T+4*D)


def test_masks_watermark_in_all_formats_and_schedules(client, monkeypatch):
    svc, due, out = _clock(client, monkeypatch)
    _seed(client)
    ins.refresh(svc)
    query = {"watermark": "=1+1", "mask": True, "group_by": "peer", "period_end": True}
    _schedule(client, filters=query)
    assert reports.dispatch(svc, due) == 1
    xlsx = out[0]["attachments"][1][2]
    wb = load_workbook(io.BytesIO(xlsx))
    for ws in wb:
        cell = ws.cell(ws.max_row, 2)
        assert cell.value == "=1+1" and cell.data_type == "s" and ws.oddHeader.center.text == "=1+1"
        assert not any("@p.ru" in str(c.value) for row in ws for c in row)
    result = client.get("/api/insights/report", params=query).json()
    assert result["mask"] and "by_account" not in result["coverage"]
    assert result["rows"] and "@p.ru" not in json.dumps(result)
    res = client.get("/api/insights/report", params=dict(query, format="csv"))
    assert "@p.ru" not in res.text
    assert list(csv.reader(io.StringIO(res.content.decode("utf-8-sig")), delimiter=";"))[1][-1] == "'=1+1"
    assert out[0]["attachments"][0][2].startswith(b"%PDF-")
    assert client.get("/api/insights/report", params={"watermark": "x\ny"}).status_code == 400


def test_admin_pages_and_bad_dates(client):
    for url in ("workload", "clients/1"):
        assert client.get("/api/insights/" + url).status_code == 401
    assert client.post("/api/insights/clients", json={}).status_code == 401
    _admin(client)
    svc, a, _ = _seed(client)
    ins.refresh(svc)
    q = client.post("/api/insights/clients", json={"account_id": a, "query": "c@"}).json()
    [item] = q["items"]
    assert item["peer"] == "c@p.ru"
    assert client.get(f"/api/insights/clients/{item['anchor']}").json()["incoming"] == 1
    assert client.get("/api/insights/workload").json()["departments"]
    assert client.get("/api/insights/workload?days=0").status_code == 400
    assert client.get("/api/insights/clients/1?offset=-1").status_code == 422
    for v in ["9999-12-31", "2026-01-01T10:00", "invalid", "2050-10-10"]:
        assert client.get("/api/insights/report", params={"as_of": v}).status_code == 400
    now = datetime.now(timezone.utc) - timedelta(days=1)
    r = client.get("/api/insights/report", params={"as_of": now.date().isoformat()})
    assert r.status_code == 200 and r.json()["as_of"] < r.json()["generated_at"]


def test_legacy_cards_migrate_and_recalculate_without_losing_assignments(services):
    svc = services
    a, _ = _accounts(svc)
    q = add(svc, a, "question")
    add(svc, a, "reply", parent="question", minutes=5, sent=True)
    sync(svc)
    _edit(svc, q, T+H, state="resolved", owner="Дежурный", sla_hours=3)
    add(svc, a, "thanks", parent="reply", minutes=90, sent=True)
    sync(svc, T+2*H)
    conn = svc.db.connect()
    for field in ["first_cycle_out", "first_closed", "initial_sla"]:
        conn.execute("ALTER TABLE insight_cards DROP COLUMN " + field)
    conn.commit()
    ins.ensure_schema(conn)
    conn.commit()
    assert svc.db.scalar("SELECT COUNT(*) FROM insight_pending")
    sync(svc, T+3*H)
    [card] = ins.board(svc, now=T+3*H)["items"]
    assert card["owner"] == "Дежурный" and card["initial_sla"] == 3*H
    assert card["fcr"] and card["outgoing"] == 2 and card["first_cycle_out"] == 1
    ins.ensure_schema(conn)
    conn.commit()
    assert not svc.db.scalar("SELECT COUNT(*) FROM insight_pending")


def test_dashboard_history_requires_admin_even_for_own_mailbox(client):
    from mailarchiver.security import sign_value
    from mailarchiver.web.auth import COOKIE_NAME

    _admin(client)
    svc, a, _ = _seed(client)
    ins.refresh(svc)
    anchor = client.post("/api/insights/clients", json={"department": "Продажи"}).json()["items"][0]["anchor"]
    svc.db.create_session("profile-qa", 0, (datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(),
                          role="mailbox", account_id=a)
    client.cookies.clear()
    client.cookies.set(COOKIE_NAME, sign_value("profile-qa", svc.cfg.secret_key()))
    assert client.post("/api/insights/clients", json={"with_text": True, "account_id": a}).status_code == 403
    assert client.get(f"/api/insights/clients/{anchor}", params={"with_text": True}).status_code == 403
    assert client.get("/api/insights/workload", params={"account_id": a}).status_code == 403
    assert client.get("/api/insights/report", params={"mask": True, "period_end": True}).status_code == 403


def test_dst_comparison_local_midnight_and_redaction_stability(services):
    svc = services
    svc.set_rt("scheduler", "timezone", "America/Los_Angeles")
    start = int(datetime(2026, 11, 1, tzinfo=svc.local_tz()).timestamp())
    a, _ = _accounts(svc)
    add(svc, a, "prev", minutes=(start-T)//60-5)
    add(svc, a, "new", minutes=(start-T)//60+5)
    sync(svc, start+2*D)
    for group in ("day", "owner", "peer", "department", "mailbox", "state", "priority"):
        data = ins.report(svc, since=start, until=start+25*H, now=start+2*D,
                          group_by=group, mask=True, period_end=True)
        assert data["previous_since"] == start-D
        [current] = data["rows"]
        [previous] = data["previous_rows"]
        if group == "day":
            assert previous["group"] == "2026-10-31" and current["group"] == "2026-11-01"
        else:
            assert current["group"] == previous["group"]
        if group in ("peer", "owner", "department", "mailbox"):
            assert current["group"].startswith("Группа ")
    with pytest.raises(ValidationError):
        ins.report(svc, since=start-D, until=start-2*D)
    with pytest.raises(ValidationError):
        ins.report(svc, since=10**12, until=10**12+H)


def test_masked_schedule_cannot_be_silently_unmasked(client, monkeypatch):
    svc, due, out = _clock(client, monkeypatch)
    sid = _schedule(client, filters={"mask": True, "watermark": "Проверка", "group_by": "peer"})
    old = svc.db.scalar("SELECT filters FROM report_schedules WHERE id=?", (sid,))
    filters = json.loads(old)
    filters["mask"] = False
    svc.db.execute("UPDATE report_schedules SET filters=? WHERE id=?", (json.dumps(filters), sid))
    assert reports.dispatch(svc, due) == 0 and not out
    assert reports.schedules(svc)[0]["filters"] is None


def test_no_duplicate_sending_and_policy_change_during_analysis(services, monkeypatch):
    svc = services
    a, _ = _accounts(svc)
    add(svc, a, "offer", sent=True, subject="Смета")
    add(svc, a, "offer", sent=True, subject="Смета")
    sync(svc)
    [row] = contacts.clients(svc, now=T+4*D)["items"]
    assert row["outgoing"] == row["offers"] == 1
    with monkeypatch.context() as mp:
        checks = iter([True, False])
        mp.setattr(contacts, "_text_allowed", lambda svc: next(checks))
        with pytest.raises(ValidationError):
            contacts.profile(svc, row["anchor"], now=T+4*D, with_text=True)
    [staff] = ops.workload(svc, since=T, until=T+H, now=T+4*D)["staff"]
    assert staff["messages"] == staff["outgoing"] == 1
