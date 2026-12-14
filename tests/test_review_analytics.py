# ruff: noqa: F811 -- фикстуры pytest из штатных сценариев
"""Регрессии аналитики, поиска и выгрузки дел, синтетические письма."""
import csv
import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from mailarchiver import analytics, cases, dedup, replies, search, webmail
from mailarchiver.errors import ValidationError
from mailarchiver.export import pst_native, registry
from mailarchiver.models import JobStatus, JobType
from mailarchiver.storage import crypto
from mailarchiver.queue.jobs import JobContext, handle_storage_convert

from pst_reader import Pst
from test_cases import _run_export, world as case_world  # noqa: F401
from test_replies import Box, D, H, NOW, _admin, _raw, _seed, world as reply_world  # noqa: F401
from test_search import _accounts, _add, _msg


def test_answered_matches_the_drilldown(reply_world):
    svc = reply_world["svc"]
    replies.index_pending(svc)
    total = replies.analyze(svc, use_cache=False)["summary"]["answered"]
    # В выборке одно письмо отмечено флагом, но самого ответа в архиве нет.
    assert replies.list_messages(svc, mode="answered")["total"] == total


def test_answered_flag_synchronization(reply_world):
    svc, ids = reply_world["svc"], reply_world["ids"]
    replies.index_pending(svc)
    webmail._set_local_flags(svc, [(ids["u1"], ["\\Answered"])])
    replies.index_pending(svc)
    result = replies.list_messages(svc, mode="unanswered")
    assert ids["u1"] not in {r["id"] for r in result["items"]}


def test_reply_deletion_recomputes_the_original(reply_world):
    svc, ids = reply_world["svc"], reply_world["ids"]
    replies.index_pending(svc)
    svc.db.execute("DELETE FROM messages WHERE id=?", (ids["r1"],))
    replies.index_pending(svc)
    result = replies.list_messages(svc, mode="answered")
    assert ids["m1"] not in {r["id"] for r in result["items"]}


def test_keep_surviving_duplicate_in_report(reply_world):
    svc, ids = reply_world["svc"], reply_world["ids"]
    replies.index_pending(svc)
    svc.db.execute("DELETE FROM messages WHERE id=?", (ids["m1"],))
    replies.index_pending(svc)
    result = replies.list_messages(svc, mode="answered")
    assert ids["m1dup"] in {r["id"] for r in result["items"]}


@pytest.mark.parametrize("friday,monday", [("2026-03-06", "2026-03-09"), ("2026-10-30", "2026-11-02")])
def test_business_hours_across_dst(friday, monday):
    tz = ZoneInfo("America/Los_Angeles")
    work = replies.Schedule(tz, frozenset(range(1, 6)), 9 * 60, 18 * 60)
    t0 = int(datetime.fromisoformat(friday).replace(hour=17, tzinfo=tz).timestamp())
    t1 = int(datetime.fromisoformat(monday).replace(hour=10, tzinfo=tz).timestamp())
    assert work.business_seconds(t0, t1) == 2 * 3600


def test_index_does_not_claim_complete_dates_by_id(services, monkeypatch):
    a, b = _accounts(services)
    _add(services, a, 1, _msg("fresh", "abc"), "fresh", days_ago=1)
    _add(services, b, 2, _msg("old", "abc"), "old", days_ago=200)
    monkeypatch.setattr(replies, "BATCH", 1)
    calls = []
    replies.index_pending(services, progress=lambda *args: calls.append(1), cancelled=lambda: bool(calls))
    status = replies.status(services)
    recent = replies.analyze(services, since=NOW - 30 * D, use_cache=False)["summary"]["in_total"]
    assert not status["since"] or recent == 1, (status["since"], recent)


def test_case_insensitive_subject_in_replies(services):
    a, _ = _accounts(services)
    _add(services, a, 1, _msg("ОТЧЕТ", "abc"), "ОТЧЕТ")
    replies.index_pending(services)
    assert replies.list_messages(services, mode="unanswered", q="отчет")["total"] == 1


def test_search_orders_by_date_even_after_historical_import(services):
    a, _ = _accounts(services)
    _add(services, a, 1, _msg("abc fresh", "text"), "abc fresh", days_ago=1)
    _add(services, a, 2, _msg("abc old", "text"), "abc old", days_ago=200)
    search.index_pending(services)
    rows = search.search(services, "abc", order="date")["results"]
    assert [r["subject"] for r in rows] == ["abc fresh", "abc old"]


def test_case_from_filter_is_not_a_recipient_filter(services):
    a, _ = _accounts(services)
    _add(services, a, 1, _msg("hello", "body", sender="a@example.org", to="b@example.org"), "hello")
    search.index_pending(services)
    cid = cases.create_case(services, "admin", name="Filter", query="от:b@example.org", account_ids=[a])
    assert cases.count_messages(services, cases.get_case(services, cid))["count"] == 0


def test_attachments_after_disabled_rebuild(services):
    a, _ = _accounts(services)
    _add(services, a, 1, _msg("abc", "text", attach_name="a.pdf"), "abc", attach=1)
    services.set_rt("search", "index_attachments", False)
    search.reset_index(services.db)
    search.index_pending(services)
    services.set_rt("search", "index_attachments", True)
    assert search.attach_backfill_pending(services.db) == 1


def test_deep_scan_includes_visible_html_text(services):
    a, _ = _accounts(services)
    _add(services, a, 1, _msg("abc", "<p>Important information</p>", html=True), "abc")
    body = analytics.deep_scan(services, a)["body"]
    assert "important" in {word["label"] for word in body["top_words"]}


def _manifest(path):
    with zipfile.ZipFile(path) as z:
        name = next(n for n in z.namelist() if n.endswith("/manifest.csv"))
        return list(csv.DictReader(io.StringIO(z.read(name).decode("utf-8-sig"))))


def _verified_omissions(svc, path):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    key = load_pem_public_key(cases.public_key_info(svc)["pem"].encode())
    with zipfile.ZipFile(path) as z:
        prefix = z.namelist()[0].split("/")[0] + "/"
        report = z.read(prefix + "report.txt")
        key.verify(z.read(prefix + "report.sig"), report)
        for name in ("manifest", "omissions"):
            data = z.read(prefix + name + ".csv")
            sig = z.read(prefix + name + ".sig")
            key.verify(sig, data)
            with pytest.raises(InvalidSignature):
                key.verify(sig, data + b"changed")
            digest = hashlib.sha256(data).hexdigest()
            assert f"{digest}  {name}.csv".encode() in report
        return list(csv.DictReader(io.StringIO(z.read(prefix + "omissions.csv").decode("utf-8-sig"))))


def test_case_export_uses_queued_scope(case_world):
    svc, a, b, ids = case_world
    cid = cases.create_case(svc, "admin", name="Документы", query="договор", account_ids=[a])
    jid = cases.start_export(svc, "admin", cid)["job_id"]
    # Правка дела после постановки в очередь не должна менять уже заказанную выгрузку.
    cases.set_custodians(svc, "admin", cid, add=[b], remove=[a])
    params = json.loads(svc.db.get_job(jid)["params"])
    result = cases.handle_export(JobContext(svc, jid, JobType.CASE_EXPORT, None, params))
    if result["final_status"] == JobStatus.SUCCESS:
        assert [int(row["archive_id"]) for row in _manifest(result["path"])] == [ids["a1"]]


def test_case_export_cancellation_allows_new_request(case_world):
    svc, a, _, _ = case_world
    cid = cases.create_case(svc, "admin", name="Выгрузка", account_ids=[a])
    jid = cases.start_export(svc, "admin", cid)["job_id"]
    svc.queue.cancel(jid)
    assert svc.db.get_job(jid)["status"] == JobStatus.CANCELLED
    assert cases.start_export(svc, "admin", cid)["job_id"] != jid


def test_case_export_detects_archive_hash_mismatch(case_world):
    svc, a, _, ids = case_world
    # Моделируем несовпадение хеша одного из писем в изолированной тестовой базе.
    svc.db.execute("UPDATE messages SET sha256=? WHERE id=?", ("0" * 64, ids["a1"]))
    cid = cases.create_case(svc, "admin", name="Сверка", query="договор", account_ids=[a])
    result = _run_export(svc, cid)
    assert result["final_status"] != JobStatus.SUCCESS
    assert _verified_omissions(svc, result["path"]) == [{
        "account_id": str(a), "archive_id": str(ids["a1"]), "archive_sha256": "0" * 64,
        "reason": "read_or_integrity_error",
    }]


def test_case_pst_reports_failed_message(case_world, monkeypatch, tmp_path):
    svc, a, _, _ = case_world
    cid = cases.create_case(svc, "admin", name="Три письма", account_ids=[a])
    monkeypatch.setattr(registry, "resolve_engine", lambda *_: pst_native.NativePstExportEngine())
    original = pst_native.write_message
    calls = []

    def fail_one(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("Ошибка записи одного синтетического письма")
        return original(*args, **kwargs)

    monkeypatch.setattr(pst_native, "write_message", fail_one)
    result = _run_export(svc, cid, fmt="pst")
    with zipfile.ZipFile(result["path"]) as z:
        pst_path = tmp_path / "check.pst"
        pst_path.write_bytes(z.read(next(n for n in z.namelist() if n.endswith(".pst"))))
    pst = Pst(str(pst_path))
    actual = sum(len(pst.messages(nid)) for _, nid in pst.folder_tree())
    reported = (result["final_status"], result["count"], result["errors"], len(_manifest(result["path"])))
    assert reported == (JobStatus.PARTIAL, actual, 1, actual)
    skipped = _verified_omissions(svc, result["path"])
    assert len(skipped) == 1 and skipped[0]["reason"] == "pst_write_failed"
    assert skipped[0]["archive_id"] not in {row["archive_id"] for row in _manifest(result["path"])}


def test_case_export_forgets_password_after_completion(case_world):
    svc, a, _, _ = case_world
    cid = cases.create_case(svc, "admin", name="Пароль", query="договор", account_ids=[a])
    jid = cases.start_export(svc, "admin", cid, password="Temporary-test-only")["job_id"]
    svc.queue._run_job(dict(svc.db.get_job(jid)))
    job = svc.db.get_job(jid)
    assert job["status"] == JobStatus.SUCCESS
    saved = bool(json.loads(job["params"]).get("password_enc"))
    assert not saved, "После завершения задания в параметрах остался зашифрованный пароль"


def test_existing_index_after_archive_encryption(services, tmp_path):
    svc = services
    a, _ = _accounts(svc)
    _add(svc, a, 1, _msg("subject", "syntheticprobe"), "subject")
    search.index_pending(svc)
    assert search.search(svc, "syntheticprobe")["results"]
    key = tmp_path / "storage-test.key"
    crypto.generate_key_file(str(key))
    svc.set_rt("storage", "encryption_key_file", str(key))
    svc.set_rt("storage", "encrypt", True)
    svc.apply_runtime_settings()
    params = {"mode": "encrypt"}
    jid = svc.db.enqueue_job(JobType.STORAGE_CONVERT, a, params, 5, 1, "test")
    result = handle_storage_convert(JobContext(svc, jid, JobType.STORAGE_CONVERT, a, params))
    assert result["converted"] == 1 and svc.store.encrypt
    assert search.status(svc)["bodies_blocked_by_encryption"]
    # При отключённой индексации тел в зашифрованном архиве старый текст не должен
    # оставаться в полнотекстовом индексе после завершения перехода.
    assert not svc.db.scalar("SELECT COUNT(*) FROM mail_fts WHERE body LIKE '%syntheticprobe%'")


def test_dedup_read_error_retries(services, monkeypatch):
    s = services
    a, _ = _accounts(s)
    _add(s, a, 1, _msg("test", "body"), "test")

    def read_error(*args, **kwargs):
        raise OSError("Смоделирован временный отказ чтения")

    with monkeypatch.context() as m:
        m.setattr(s.store, "open_message", read_error)
        dedup.process_pending(s)
    report = dedup.build_report(s)["coverage"]
    repeated = dedup.process_pending(s)
    assert not report["complete"] and repeated["processed"] == 1, (
        f"Ошибка чтения единственного письма. Отчёт {report}, при повторе обработано {repeated['processed']}"
    )

def test_sla_and_flag_lists_match_cards_and_csv(reply_world):
    svc = reply_world["svc"]
    replies.index_pending(svc)
    scope = dict(since=NOW - 30 * D, until=NOW + 1, now=NOW, sla_hours=24)
    summary = replies.analyze(svc, use_cache=False, **scope)["summary"]
    assert summary["sla_total"] == summary["ontime"] + summary["late"] + summary["overdue"]
    assert summary["sla_excluded"] == summary["waiting"] + summary["flag"]
    assert summary["sla_total"] + summary["sla_excluded"] == summary["in_total"]
    assert summary["by_headers"] + summary["by_subject_in"] + summary["flag"] == summary["answered"]
    for mode, field in (("answered", "answered"), ("flag_only", "flag"), ("ontime", "ontime"),
                        ("late", "late"), ("overdue", "overdue")):
        listing = replies.list_messages(svc, mode=mode, **scope)
        rows = list(csv.reader(io.StringIO(replies.list_csv(svc, svc.local_tz(), listing)), delimiter=";"))[1:]
        assert listing["total"] == summary[field] == len(rows)
        if mode == "flag_only":
            assert rows[0][-3:] == ["", "", "по флагу"]


def test_index_coverage_per_mailbox_and_receipt_period(client):
    _admin(client)
    svc, a, b = _seed(client)
    svc.queue.stop()
    _add(svc, a, 555, _msg("old", "x"), "old", days_ago=400)
    _add(svc, a, 556, _msg("pending", "x"), "pending")
    data = client.get("/api/replies/summary", params={"days": 30, "account_id": a}).json()
    assert data["coverage"]["by_account"] == [{"account_id": a, "total": 2, "indexed": 1, "pending": 1, "errors": 0}]
    other = client.get("/api/replies/summary", params={"days": 30, "account_id": b}).json()
    assert other["coverage"]["pending"] == 0 and other["coverage"]["total"] == 1
    assert client.get("/api/replies/summary", params={"account_id": b, "refresh": 1}).status_code == 200


def test_index_errors_survive_restart(services, monkeypatch):
    svc = services
    a, _ = _accounts(svc)
    _add(svc, a, 1, _msg("subject", "needle"), "subject")
    mid = svc.db.scalar("SELECT id FROM messages")
    with monkeypatch.context() as m:
        def refuse(*args):
            raise OSError("read error")
        m.setattr(svc.store, "open_message", refuse)
        assert replies.index_pending(svc)["errors"] == search.index_pending(svc)["errors"] == 1
        assert not dedup.process_pending(svc)["attachments"]
    svc.db.close()
    svc.setup()
    assert replies.needs_pass(svc)
    assert replies.period_coverage(svc.db, [a], NOW - 10 * D, NOW)["errors"] == 1
    assert search.incomplete_ids(svc, [mid], "needle") == {mid}
    assert search.status(svc)["pending"] == 1
    assert dedup.status(svc)["errors"] == 1
    assert replies.index_pending(svc)["pending"] == search.index_pending(svc)["pending"] == 0
    assert replies.period_coverage(svc.db, [a], NOW - 10 * D, NOW)["indexed"] == 1
    assert search.incomplete_ids(svc, [mid], "needle") == set()
    assert search.match_ids(svc.db, "needle") == {mid}
    assert dedup.process_pending(svc)["processed"] == 1 and dedup.status(svc)["errors"] == 0


@pytest.mark.parametrize("module,reader,table", [
    (search, "_row_fields", "mail_fts"), (replies, "build_record", "reply_msgs"),
    (dedup, "scan_message", "attach_hashes"),
])
def test_delete_between_read_and_commit(services, monkeypatch, module, reader, table):
    a, _ = _accounts(services)
    _add(services, a, 1, _msg("abc", "body", attach_name="a.pdf"), "abc", attach=1)
    original = getattr(module, reader)

    def delete_during_read(*args, **kwargs):
        if module is dedup:
            kwargs["min_size"] = 1
        result = original(*args, **kwargs)
        services.db.execute("DELETE FROM messages")
        return result

    monkeypatch.setattr(module, reader, delete_during_read)
    if module is dedup:
        dedup.process_pending(services)
    else:
        module.index_pending(services)
    assert services.db.scalar(f"SELECT COUNT(*) FROM {table}") == 0
    assert services.db.scalar("SELECT COUNT(*) FROM search_state") == 0
    assert services.db.count_messages() == 0


def test_disabled_body_and_missing_index_keep_matching_hold(services):
    svc = services
    a, _ = _accounts(svc)
    _add(svc, a, 1, _msg("header", "needle"), "header")
    mid = svc.db.scalar("SELECT id FROM messages")
    svc.set_rt("search", "index_bodies", False)
    svc.apply_runtime_settings()
    search.index_pending(svc)
    assert search.incomplete_ids(svc, [mid], "тема:else") == set()
    assert search.incomplete_ids(svc, [mid], "needle") == {mid}
    svc.db.execute("DELETE FROM mail_fts")
    assert search.incomplete_ids(svc, [mid], "тема:else") == {mid}


def test_address_roles_with_quotes_and_multiple_fields(services):
    a, _ = _accounts(services)
    raw = _msg("one", "body", sender="Sender <a@example.org>", to="First Last <b@example.org>")
    _add(services, a, 1, b"Cc: c@example.org\r\nReply-To: other@example.org\r\n" + raw, "one")
    search.index_pending(services)
    for query in ('from:"sender" to:"First Last"', 'от:a@example.org кому:c@example.org', 'адрес:other'):
        assert len(search.search(services, query)["results"]) == 1
        assert len(search.match_ids(services.db, query)) == 1
    for query in ("to:sender", "from:other", "от:c@example.org", "кому:other"):
        assert not search.search(services, query)["results"]


def test_ocr_can_backfill_without_rebuilding(services, monkeypatch):
    a, _ = _accounts(services)
    _add(services, a, 1, _msg("abc", "text", attach_name="a.pdf"), "abc", attach=1)
    search.index_pending(services)
    services.set_rt("search", "ocr", True)
    assert search.attach_backfill_pending(services.db) == 1
    monkeypatch.setattr(search, "ocr_settings", lambda svc: {"lang": "eng"})
    monkeypatch.setattr(search, "attachments_text", lambda *args: "scannedcontents")
    assert search.backfill_attachments(services)["pending"] == 0
    assert search.search(services, "attach:scannedcontents")["results"]


def test_case_selection_is_frozen_and_deleted_member_reported(case_world):
    svc, a, _, ids = case_world
    cid = cases.create_case(svc, "admin", name="Snapshot", account_ids=[a])
    jid = cases.start_export(svc, "admin", cid)["job_id"]
    _add(svc, a, 12345, _msg("new", "body"), "new")
    svc.db.execute("DELETE FROM messages WHERE id=?", (ids["a1"],))
    svc.queue._run_job(dict(svc.db.get_job(jid)))
    stored = svc.db.get_job(jid)
    assert stored["status"] == JobStatus.PARTIAL
    result = json.loads(stored["result"])
    assert result["errors"] == 1
    assert {int(row["archive_id"]) for row in _manifest(result["path"])} == {ids["a2"], ids["a3"]}
    skipped = _verified_omissions(svc, result["path"])
    assert len(skipped) == 1 and int(skipped[0]["archive_id"]) == ids["a1"]
    assert skipped[0]["reason"] == "removed_or_changed" and len(skipped[0]["archive_sha256"]) == 64
    assert svc.db.scalar("SELECT COUNT(*) FROM case_export_items") == 0


def test_cancel_and_upgrade_remove_stale_secrets(case_world):
    svc, a, _, _ = case_world
    cid = cases.create_case(svc, "admin", name="Cancel", account_ids=[a])
    jid = cases.start_export(svc, "admin", cid, password="Temporary-test-only")["job_id"]
    original = svc.db.get_job(jid)["params"]
    svc.queue.cancel(jid)
    assert "password_enc" not in svc.db.get_job(jid)["params"]
    assert not svc.db.scalar("SELECT COUNT(*) FROM case_export_items")
    with pytest.raises(ValidationError):
        svc.queue.retry(jid)
    svc.db.execute("UPDATE jobs SET params=? WHERE id=?", (original, jid))
    svc.db.execute("UPDATE case_exports SET status='pending' WHERE job_id=?", (jid,))
    svc.db.execute("DELETE FROM meta WHERE key='case_job_cleanup_v1'")
    svc.db.init_schema()
    assert "password_enc" not in svc.db.get_job(jid)["params"]
    assert svc.db.scalar("SELECT status FROM case_exports WHERE job_id=?", (jid,)) == JobStatus.CANCELLED


def test_split_pst_manifest_names_actual_parts(case_world, monkeypatch, tmp_path):
    svc, a, _, _ = case_world
    cid = cases.create_case(svc, "admin", name="Split", account_ids=[a])
    monkeypatch.setattr(registry, "resolve_engine", lambda *_: pst_native.NativePstExportEngine())
    monkeypatch.setattr(pst_native, "MAX_TABLE_ROWS", 1)
    result = _run_export(svc, cid, fmt="pst")
    rows = _manifest(result["path"])
    assert result["count"] == len(rows) == 3
    with zipfile.ZipFile(result["path"]) as z:
        parts = {n.split("/")[-1]: n for n in z.namelist() if n.endswith(".pst")}
        assert {r["file"] for r in rows} == set(parts) and len(parts) > 1
        for name, member in parts.items():
            temp = tmp_path / name
            temp.write_bytes(z.read(member))
            pst = Pst(str(temp))
            assert sum(len(pst.messages(nid)) for _, nid in pst.folder_tree()) == sum(r["file"] == name for r in rows)


def test_reply_cache_uses_revision_and_minute(reply_world):
    svc, ids = reply_world["svc"], reply_world["ids"]
    replies.index_pending(svc)
    now = (NOW // 60 + 1) * 60
    first = replies.analyze(svc, since=now-30*D, now=now)
    assert replies.analyze(svc, since=now-30*D, now=now+1) is first
    webmail._set_local_flags(svc, [(ids["u1"], ["\\Answered"])])
    replies.index_pending(svc)
    second = replies.analyze(svc, since=now-30*D, now=now+1)
    assert second["summary"]["flag"] == first["summary"]["flag"] + 1


def test_omissions_untruncated_across_snapshot_batches(case_world, monkeypatch):
    svc, a, _, ids = case_world
    monkeypatch.setattr(cases, "BATCH", 50)
    cid = cases.create_case(svc, "admin", name="Пропуски", account_ids=[a])
    date = datetime.now(timezone.utc).isoformat()
    svc.db.add_message_index_batch([(a, "INBOX", 1, uid, "", 1, date, "", "", "a" * 64, "", "", 0)
                                    for uid in range(200000, 200201)])
    jid = cases.start_export(svc, "admin", cid)["job_id"]
    before = svc.db.scalar("SELECT sha256 FROM messages WHERE id=?", (ids["a1"],))
    svc.db.execute("UPDATE messages SET sha256=? WHERE id=?", ("b" * 64, ids["a1"]))
    svc.queue._run_job(dict(svc.db.get_job(jid)))
    result = json.loads(svc.db.get_job(jid)["result"])
    rows = _verified_omissions(svc, result["path"])
    assert len(rows) == len({r["archive_id"] for r in rows}) == result["errors"] == 202
    assert rows[0]["archive_sha256"] == before and rows[0]["reason"] == "removed_or_changed"
    assert all(row["reason"] == "missing_file" for row in rows[1:])
    assert len(_manifest(result["path"])) == 2


def test_omissions_respect_disabled_signature(case_world):
    svc, a, _, ids = case_world
    svc.set_rt("cases", "sign_exports", False)
    cid = cases.create_case(svc, "admin", name="Без подписи", account_ids=[a])
    svc.db.execute("UPDATE messages SET stored_path='' WHERE id=?", (ids["a2"],))
    result = _run_export(svc, cid)
    with zipfile.ZipFile(result["path"]) as z:
        assert any(name.endswith("/omissions.csv") for name in z.namelist())
        assert not any(name.endswith((".sig", ".pem")) for name in z.namelist())


@pytest.mark.parametrize("business", [True, False])
def test_due_soon_boundaries_and_weekend(services, business):
    svc = services
    svc.db.set_setting("scheduler.timezone", "UTC")
    acc, _ = _accounts(svc)
    box = Box(svc)
    now = int(datetime(2026, 11, 2, 10, tzinfo=timezone.utc).timestamp())  # понедельник
    base = now - (3 * D - 6 * H if business else 3 * H)  # пт 16:00 (3 рабочих часа) / пн 7:00
    expected = {}
    for i, offset in enumerate((-1, 0, 1, 3599, 3600, 3601, 1200)):
        ts = base + offset
        raw = _raw(frm="x@other.ru", to="buh@x", mid=f"wait{i}@other.ru", ts=ts)
        mid = box.add(acc, raw, ts=ts, flags="\\Answered" if i == 6 else "")
        if 0 <= offset <= 3600 and i != 6:
            expected[mid] = offset
    replies.index_pending(svc)
    scope = dict(since=now - 4 * D, until=now + 1, now=now, sla_hours=3, sla_business=business)
    summary = replies.analyze(svc, use_cache=False, **scope)["summary"]
    listing = replies.list_messages(svc, mode="due_soon", **scope)
    assert summary["overdue"] == 1 and summary["flag"] == 1 and summary["waiting"] == 5
    assert listing["total"] == summary["due_soon"] == 4
    assert {item["id"]: item["remaining_s"] for item in listing["items"]} == expected
    rows = list(csv.reader(io.StringIO(replies.list_csv(svc, svc.local_tz(), listing)), delimiter=";"))
    assert rows[0][-3] == "Осталось до срока"
    assert sorted(int(row[-2]) for row in rows[1:]) == sorted(expected.values())


def test_first_signing_key_is_reused_even_after_concurrent_initialization(services, monkeypatch):
    db = services.db
    trusted = cases.public_key_info(services)
    read = db.query_one
    first = True

    def stale_read(sql, params=()):
        nonlocal first
        if first and params == (cases.SIGN_KEY_META,):
            first = False
            return None
        return read(sql, params)

    with monkeypatch.context() as m:
        m.setattr(db, "query_one", stale_read)
        assert cases.public_key_info(services) == trusted
        assert not first
    assert cases.public_key_info(services) == trusted
    db.execute("UPDATE meta SET value='unreadable' WHERE key=?", (cases.SIGN_KEY_META,))
    with pytest.raises(ValidationError, match="Ключ подписи"):
        cases.public_key_info(services)
    assert db.scalar("SELECT value FROM meta WHERE key=?", (cases.SIGN_KEY_META,)) == "unreadable"
