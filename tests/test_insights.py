"""Синтетическая переписка для доски и отчётов руководителя."""
import csv
import io
from datetime import datetime, timezone

import pytest
from openpyxl import load_workbook

from mailarchiver import insights as ins, replies
from mailarchiver.errors import ValidationError
from test_replies import Box, H, D, _admin, _raw, _seed
from test_search import _accounts

T = int(datetime(2026, 10, 30, 9, tzinfo=timezone.utc).timestamp())


def add(svc, account, key, *, parent="", refs=(), minutes=0, sent=False, robot=False,
        subject="Оплата", body="", to="client@example.org", flags=""):
    peer = "client@example.org"
    own = svc.db.get_account(account).username
    ts = T + minutes * 60
    raw = _raw(frm=own if sent else peer, to=to if sent else own, mid=key + "@id", ts=ts,
               irt=parent + "@id" if parent else None, refs=[r + "@id" for r in refs], subject=subject,
               extra="Auto-Submitted: auto-replied" if robot else "")
    if body:
        raw = raw.replace("Текст письма".encode(), body.encode())
    return Box(svc).add(account, raw, folder="Sent" if sent else "INBOX", ts=ts, flags=flags, subject=subject)


def sync(svc, when=T + H):
    replies.index_pending(svc)
    return ins.refresh(svc, now=when)


def test_team_conversation_and_explicit_resolution(services):
    svc = services
    a, b = _accounts(svc)
    anchor = add(svc, a, "q")
    add(svc, b, "q")
    add(svc, a, "details", parent="q", minutes=5)
    add(svc, a, "auto", parent="details", minutes=6, sent=True, robot=True)
    add(svc, b, "wrong", parent="q", minutes=10, sent=True, to="other@outside.ru")
    answer = add(svc, b, "answer", parent="details", minutes=20, sent=True)
    sync(svc)
    [c] = ins.board(svc, now=T + H)["items"]
    assert c["id"] == anchor and c["incoming"] == 2 and c["outgoing"] == 1
    assert c["answered_by"] == b and c["first_response_s"] == c["customer_wait_s"] == 1200
    assert c["state"] == "waiting" and c["answered_open"] and c["resolution_s"] is None
    assert ins.detail(svc, anchor)["messages"][-1]["id"] == answer
    ins.edit(svc, anchor, "admin", {"state": "resolved", "owner": "Пётр"}, revision=c["revision"], now=T + H)
    with pytest.raises(ValidationError):
        ins.edit(svc, anchor, "admin", {"state": "working"}, revision=c["revision"])
    res = ins.report(svc, since=T-1, until=T+D, now=T+H)["summary"]
    assert res["fcr_pct"] == res["sla_pct"] == 100 and res["resolution_s"] == H
    add(svc, a, "again", parent="answer", minutes=120)
    sync(svc, T + 3 * H)
    [c] = ins.board(svc, focus="reopened", now=T + 3 * H)["items"]
    assert c["state"] == "reopened" and c["owner"] == "Пётр" and not c["fcr"]
    assert c["turns"] == 2 and c["age_s"] == H and c["customer_wait_s"] == H + 1200
    assert ins.report(svc, since=T-1, until=T+D, now=T+3*H)["summary"]["reopen_pct"] == 100


def test_unverified_sla_escalation_and_deletion(services):
    svc = services
    a, _ = _accounts(svc)
    anchor = add(svc, a, "q", flags="\\Answered")
    add(svc, a, "q2", subject="Оплата", minutes=5)
    add(svc, a, "suggestion", sent=True, minutes=30)
    assert sync(svc, T+8*D)["escalated"] == 2
    assert ins.refresh(svc, now=T+9*D)["escalated"] == 0
    data = ins.board(svc, focus="day7", now=T+9*D)
    assert data["total"] == 2 and data["counts"]["unassigned"] == 2
    assert data["brief"]["totals"][0]["overdue"] == 2
    res = ins.report(svc, since=T-1, until=T+D, now=T+8*D)["summary"]
    assert res["sla_total"] == 1 and res["flag_only"] == 1 and res["sla_pct"] == 0
    assert len([e for e in ins.detail(svc, anchor)["events"] if e["action"] == "escalated"]) == 1
    svc.db.execute("DELETE FROM messages WHERE id=?", (anchor,))
    with pytest.raises(ValidationError):
        ins.detail(svc, anchor)
    assert not svc.db.scalar("SELECT 1 FROM insight_events WHERE card_id=?", (anchor,))


def test_assignment_and_deleted_reply(services):
    a, b = _accounts(services)
    q = add(services, a, "q")
    r = add(services, b, "r", parent="q", sent=True, minutes=30)
    sync(services)
    c = ins.detail(services, q)["card"]
    with pytest.raises(ValidationError):
        ins.edit(services, q, "user", {"state": "forwarded"}, revision=c["revision"])
    ins.edit(services, q, "user", {"state": "forwarded", "owner": "A", "priority": "urgent"},
             revision=c["revision"], now=T+H)
    services.db.execute("DELETE FROM messages WHERE id=?", (r,))
    sync(services)
    [c] = ins.board(services, owner="A", focus="forwarded")["items"]
    assert c["priority"] == "urgent" and c["first_reply"] is None


def test_later_to_copy_preserves_existing_cc_card(services):
    a, b = _accounts(services)
    raw = _raw(frm="client@example.org", to=services.db.get_account(a).username,
               cc=services.db.get_account(b).username, mid="copies@example.org", ts=T)
    anchor = Box(services).add(b, raw, ts=T)
    sync(services)
    ins.edit(services, anchor, "admin", {"owner": "Иван", "sla_hours": 3, "state": "resolved"},
             revision=1, now=T+H)
    before = ins.detail(services, anchor, now=T+2*H)
    Box(services).add(a, raw, ts=T+H)
    sync(services, T+2*H)
    [card] = ins.board(services, now=T+2*H)["items"]
    assert card["id"] == anchor and card["incoming"] == 1
    assert ins.detail(services, anchor, now=T+2*H) == before


def test_pending_reply_outside_opening_period_and_mailbox(services):
    a, b = _accounts(services)
    add(services, a, "question")
    sync(services)
    scope = {"since": T, "until": T+H, "account_id": a, "now": T+3*H}
    assert ins.report(services, **scope)["complete"]
    add(services, b, "colleague", parent="question", minutes=120, sent=True)
    for snapshot in (ins.report(services, **scope), ins.board(services, **scope)):
        assert snapshot["coverage"]["pending"] == 0
        assert not snapshot["complete"]
    replies.index_pending(services)
    assert not ins.report(services, **scope)["complete"]
    ins.refresh(services, now=T+3*H)
    result = ins.report(services, **scope)
    assert result["complete"] and result["summary"]["answered"] == 1
    assert ins.board(services, **scope)["complete"]


def test_unrepresentable_promise_deadline_does_not_abort_analysis(services):
    from mailarchiver import insight_text
    a, _ = _accounts(services)
    add(services, a, "valid", subject="Отправлю завтра")
    add(services, a, "extreme", minutes=1, subject="Отправлю 31.12.9999")
    sync(services)
    invalid, valid = insight_text.analyze(services, now=T+4*D)["items"]
    assert invalid["promises"][0]["due"] is None and not invalid["promises"][0]["check"]
    assert valid["promises"][0]["check"]


def test_report_export_and_controls(services):
    a, _ = _accounts(services)
    q = add(services, a, "q")
    sync(services)
    ins.edit(services, q, "user", {"owner": "=SUM(12)", "due_at": T + H, "sla_hours": 2}, revision=1, now=T+1)
    assert ins.board(services, focus="soon", now=T+H)["total"] == 1
    assert ins.board(services, focus="overdue", now=T+H+1)["total"] == 1
    d = ins.report(services, since=T, until=T+D, now=T+H, group_by="owner", metrics=["total", "backlog"])
    assert d["previous"]["total"] == 0 and d["rows"][0]["total"] == 1
    wb = load_workbook(io.BytesIO(ins.excel(d)))
    assert wb.active["A2"].data_type == "s" and wb.active["A2"].value == "=SUM(12)"
    assert len(wb.worksheets) == 3
    assert list(csv.reader(io.StringIO(ins.csv_bytes(d).decode("utf-8-sig")), delimiter=";"))[1][0].startswith("'=")
    with pytest.raises(ValidationError):
        ins.report(services, since=T, until=T+D, metrics=["private"])


def test_text_model_body_policy_and_sources(services, monkeypatch):
    from mailarchiver import search, insight_text
    svc = services
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL", raising=False)
    svc.set_rt("search", "index_bodies", True)
    a, _ = _accounts(svc)
    body = ("Срочно! Недоволен доставкой. Отправим завтра. Сумма 1200 руб. ИНН 1234567890\n"
            "С уважением, Иван\npassword_secret\n> цитата")
    mid = add(svc, a, "q", subject="Доставка", body=body)
    sync(svc)
    search.index_pending(svc)
    d = insight_text.analyze(svc, query="shipping", now=T+4*D)
    assert d["method"] == "tfidf" and d["with_body"] == d["matched"] == 1
    [hit] = d["items"]
    assert hit["urgent"] and hit["tone"] == "negative" and hit["topic"] == "Доставка"
    assert hit["promises"][0]["check"] and hit["lost"] and hit["details"] and hit["amounts"]
    assert hit["message_id"] == mid and hit["account_id"] == a and hit["folder"] == "INBOX"
    assert "password_secret" not in str(d) and "цитата" not in str(d)
    svc.set_rt("search", "index_bodies", False)
    d = insight_text.analyze(svc, query="shipping")
    assert d["with_body"] == 0 and not d["items"][0]["amounts"] and not d["items"][0]["promises"]
    assert not insight_text.analyze(svc, query="незнакомое")["items"]
    monkeypatch.setenv("MAILARCHIVER_INSIGHTS_MODEL", "/no-such-model-directory")
    with pytest.raises(ValidationError):
        insight_text.analyze(svc, query="shipping")


def test_insight_admin_endpoints(client):
    _admin(client)
    svc, a, _ = _seed(client)
    assert client.get("/api/insights/meta").status_code == 200
    assert client.post("/api/insights/refresh").json()["pending"] == 0
    board = client.get("/api/insights/board", params={"account_id": a}).json()
    [c] = board["items"]
    url = f"/api/insights/cards/{c['id']}"
    assert client.get(url).json()["messages"][0]["account_id"] == a
    change = {"revision": c["revision"], "owner": "Администратор"}
    assert client.patch(url, json=change).json()["card"]["owner"] == "Администратор"
    assert client.patch(url, json=change).status_code >= 400
    assert client.post("/api/insights/analysis", json={"card_id": c["id"]}).json()["examined"] == 1
    summary = client.get("/api/insights/report", params={"department": "Продажи"}).json()
    assert summary["summary"]["total"] == 1
    for fmt, magic in (("xlsx", b"PK"), ("csv", b"\xef\xbb\xbf"), ("pdf", b"%PDF")):
        r = client.get("/api/insights/report", params={"format": fmt})
        assert r.status_code == 200 and r.content.startswith(magic)
    assert client.get("/api/insights/report", params={"metrics": "subject"}).status_code >= 400
    assert client.get("/api/insights/board", params={"focus": "unknown"}).status_code >= 400
    assert client.get(f"/api/insights/cards/{2**70}").status_code == 404
    assert 400 <= client.get("/api/insights/board", params={"account_id": 2**80}).status_code < 500
    client.post("/api/logout")
    assert client.get("/api/insights/board").status_code == 401


@pytest.mark.parametrize("role", ["mailbox", "operator"])
def test_insights_do_not_expose_other_accounts(client, role):
    from datetime import timedelta
    from mailarchiver.security import sign_value, hash_password
    from mailarchiver.web.auth import COOKIE_NAME
    from test_replies import PW

    _admin(client)
    svc, a, _ = _seed(client)
    ins.refresh(svc)
    if role == "mailbox":
        svc.db.create_session("mbx-q", 0, (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                              role=role, account_id=a)
        client.cookies.clear()
        client.cookies.set(COOKIE_NAME, sign_value("mbx-q", svc.cfg.secret_key()))
    else:
        svc.db.create_user("op", hash_password(PW), role=role)
        client.post("/api/logout")
        assert client.post("/api/login", json={"username": "op", "password": PW}).status_code == 200
    for path in ("meta", "board", "cards/1", "report?format=csv"):
        assert client.get("/api/insights/" + path).status_code == 403
    assert client.patch("/api/insights/cards/1", json={"owner": "x", "revision": 1}).status_code == 403
    assert client.patch("/api/insights/reviews/1", json={
        "signal": "promise", "status": "kept", "revision": 0}).status_code == 403
    assert client.post("/api/insights/clients", json={"by_domain": True, "with_text": True}).status_code == 403
    assert client.post("/api/insights/cards/1/similar", json={"with_text": True}).status_code == 403
    assert client.post("/api/insights/analysis", json={}).status_code == 403
    assert client.post("/api/insights/refresh").status_code == 403


def test_holiday_makeup_shift_and_frozen_calendar(services, tmp_path):
    from mailarchiver.config import load_config
    from mailarchiver.errors import ConfigError
    cfg = tmp_path / "days.yaml"
    cfg.write_text("replies:\n  holidays: [2026-10-30]\n  extra_workdays: ['2026-10-31']\n", encoding="utf-8")
    parsed = load_config(str(cfg), create_dirs=False)
    assert parsed.get("replies", "holidays") == ["2026-10-30"]
    for value in ["'2026-02-29'", "'20261030'", "2026-10-31"]:
        cfg.write_text(f"replies:\n  holidays: [{value}]\n  extra_workdays: [2026-10-31]\n", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(str(cfg), create_dirs=False)
    svc = services
    svc.set_rt("scheduler", "timezone", "Europe/Moscow")
    svc.set_rt("replies", "holidays", ["2026-10-30"])
    svc.set_rt("replies", "extra_workdays", ["2026-10-31"])
    svc.set_rt("replies", "sla_business", True)
    svc.set_rt("replies", "sla_hours", 2)
    a, _ = _accounts(svc)
    q = add(svc, a, "q")
    add(svc, a, "r", parent="q", sent=True, minutes=22*60)
    sync(svc, T + D)
    # Пятница 12:00 — праздничная, суббота рабочая с 09:00. Ответ в 10:00 Москвы.
    opts = dict(since=T-1, until=T+D, now=T+D)
    assert replies.analyze(svc, **opts)["summary"]["ontime"] == 1
    assert replies.list_messages(svc, mode="ontime", **opts)["total"] == 1
    c = ins.detail(svc, q, now=T+D)["card"]
    assert c["first_business_s"] == H and c["sla"] == "on_time"
    svc.set_rt("replies", "holidays", [])
    assert replies.analyze(svc, **opts)["summary"]["late"] == 1
    assert ins.detail(svc, q, now=T+D)["card"]["first_business_s"] == H


def _indexed_threads(svc, n):
    """Штатная структура уже разобранных писем, без загрузки сетевых ящиков и содержимого."""
    a, b = _accounts(svc)
    when = datetime.fromtimestamp(T, timezone.utc).isoformat()
    received = [(i, a if i % 2 else b, "INBOX", i, when) for i in range(1, n+1)]
    answered = [(n+i, a, "Sent", n+i, when) for i in range(2, n+1, 2)]
    with svc.db.transaction() as conn:
        conn.executemany("INSERT INTO messages(id,account_id,folder,uid,internaldate,uidvalidity) VALUES(?,?,?,?,?,1)",
                         [*received, *answered])
        conn.executemany("INSERT INTO reply_msgs(id,account_id,mid,root,parent,peer,ts,dir) VALUES(?,?,?,?,?,?,?,?)",
                         [(i, aid, i, i, None, f"customer{i}@outside.ru", T, 1) for i, aid, *_ in received] +
                         [(i, aid, i, i-n, i-n, f"customer{i-n}@outside.ru", T+1200, 2) for i, aid, *_ in answered])
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('replies_last_id',?)", (str(n*2),))
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('replies_low_id','1')")
    return a, b


def test_large_mailbox_crosses_pages_and_reprocesses_only_dirty_thread(services):
    n = 2112
    a, b = _indexed_threads(services, n)
    assert ins.refresh(services, now=T+H, max_seconds=120)["pending"] == 0
    summary = ins.report(services, since=T, until=T+D, now=T+H)["summary"]
    assert summary["total"] == n and summary["answered"] == n // 2 and summary["p90_s"] == 1200
    assert ins.board(services, now=T+H, account_id=b)["counts"]["answered_open"] == n//2
    assert ins.refresh(services, now=T+H)["processed"] == 0
    with services.db.transaction() as conn:
        conn.execute("INSERT INTO messages(id,account_id,folder,uid,uidvalidity) VALUES(?,?,?,1,1)", (3*n, a, "Sent"))
        conn.execute("INSERT INTO reply_msgs(id,account_id,mid,root,parent,peer,ts,dir) VALUES(?,?,?,1,1,?,?,2)",
                     (3*n, a, 3*n, "customer1@outside.ru", T+3500))
    r = ins.refresh(services, now=T+H)
    assert r["processed"] == 2 and r["pending"] == 0
    assert ins.detail(services, 1, now=T+H)["card"]["first_response_s"] == 3500


def test_future_headers_enter_at_recorded_time(services):
    a, _ = _accounts(services)
    add(services, a, "future", minutes=5)
    sync(services, T)
    assert ins.board(services, now=T)["total"] == 0
    assert ins.board(services, now=T)["complete"]
    assert not ins.board(services, now=T+300)["complete"]
    assert ins.refresh(services, now=T+300)["processed"] == 1
    result = ins.board(services, now=T+300)
    assert result["total"] == 1 and result["complete"]
