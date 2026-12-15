"""Индекс вложений и OCR. Внешние процессы заменены на границе декодера."""
from email.message import EmailMessage
from subprocess import TimeoutExpired
from unittest.mock import Mock

import pytest

from mailarchiver import attachtext, search, semantic
from mailarchiver.errors import ValidationError
from test_quarantine import _acc, _put, _raw


@pytest.fixture()
def scan(services, monkeypatch):
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL", raising=False)
    svc = services
    svc.cfg.data["search"]["semantic"] = True
    svc.set_rt("search", "ocr", True)
    svc.set_rt("search", "ocr_lang", "eng")
    search.apply_policy(svc)
    monkeypatch.setattr(attachtext, "ocr_available", lambda: {"tesseract": True, "pdftoppm": False})
    read = Mock(return_value="PAYMENT ZEBRA")
    monkeypatch.setattr(attachtext, "ocr_image", read)
    aid = _acc(svc)
    msg = EmailMessage()
    msg["From"], msg["Subject"] = "qa@example.test", "Скан"
    msg.set_content("Переписка")
    msg.add_attachment(b"picture", maintype="image", subtype="png", filename="receipt.png")
    _put(svc, aid, "INBOX", 1, msg.as_bytes())
    return svc, aid, read


def test_install_ocr_after_indexing(scan, monkeypatch):
    svc, aid, read = scan
    with monkeypatch.context() as m:
        m.setattr(attachtext, "ocr_available", lambda: {"tesseract": False, "pdftoppm": False})
        assert search.index_pending(svc)["indexed"] == 1
        assert search.attach_backfill_pending(svc.db) == 1
        assert semantic.index(svc) == 1
        assert not semantic.find(svc, "оплата")["items"]
        read.assert_not_called()

    # До установки Tesseract письмо уже было в обоих индексах.
    assert search.backfill_attachments(svc)["pending"] == 0
    read.assert_called_once_with(b"picture", "eng")
    assert semantic.needs_pass(svc) and semantic.status(svc)["indexed"] == 0
    assert semantic.index(svc) == 1
    item, = semantic.find(svc, "оплата")["items"]
    assert item["account_id"] == aid and item["field"] == "attach"
    assert "PAYMENT ZEBRA" in item["excerpt"]
    assert not semantic.needs_pass(svc)


@pytest.mark.parametrize("flag", ["ocr", "index_attachments", "index_bodies"])
def test_revoke_access_to_scan(scan, flag):
    svc, _, read = scan
    search.index_pending(svc)
    assert semantic.index(svc) == 1
    assert semantic.find(svc, "zebra")["items"]
    svc.set_rt("search", flag, False)
    with pytest.raises(ValidationError):
        semantic.find(svc, "zebra")
    search.apply_policy(svc)
    assert not svc.db.scalar("SELECT count(*) FROM semantic_vectors")
    assert not search.search(svc, "attach:zebra")["results"]
    search.index_pending(svc)
    assert semantic.index(svc) == 1
    assert not semantic.find(svc, "zebra")["items"]
    assert semantic.find(svc, "скан")["items"][0]["field"] == "subject"
    assert read.call_count == 1


@pytest.mark.parametrize("flag", ["ocr", "index_attachments"])
def test_revoke_after_timeout_only_reindexes_messages_with_attachments(scan, flag):
    svc, aid, read = scan
    _put(svc, aid, "INBOX", 2, _raw("Другое письмо", "Orchid"))
    assert search.index_pending(svc)["indexed"] == 2
    read.side_effect = TimeoutExpired("tesseract", 1)
    search.reindex_accounts(svc, [aid])
    assert search.pending_count(svc.db) == 1
    assert search.match_ids(svc.db, "attach:zebra")
    svc.set_rt("search", flag, False)
    search.apply_policy(svc)
    assert not search.match_ids(svc.db, "attach:zebra")
    assert search.match_ids(svc.db, "body:orchid")
    assert search.status(svc)["errors"] == 0
    assert search.index_pending(svc)["indexed"] == 1
    assert search.pending_count(svc.db) == 0
    assert semantic.index(svc) == 2
    assert not semantic.find(svc, "zebra")["items"]
    assert semantic.find(svc, "переписка")["items"]
    assert read.call_count == 2


def test_revoke_while_ocr_running_invalidates_batch(scan):
    svc, _, read = scan

    def revoke(*_):
        svc.set_rt("search", "ocr", False)
        search.apply_policy(svc)
        return "ZEBRA"

    read.side_effect = revoke
    assert search.index_pending(svc)["indexed"] == 0
    assert search.index_pending(svc)["indexed"] == 1
    assert semantic.index(svc) == 1
    assert not semantic.find(svc, "zebra")["items"]
    assert not search.match_ids(svc.db, "attach:zebra")


def test_timeout_keeps_available_text_until_retry_succeeds(scan):
    svc, aid, read = scan
    search.index_pending(svc)
    semantic.index(svc)
    assert semantic.find(svc, "zebra")["items"]
    read.side_effect = TimeoutExpired("tesseract", 1)
    assert search.reindex_accounts(svc, [aid])["indexed"] == 0
    assert semantic.find(svc, "zebra")["items"]
    assert search.search(svc, "attach:zebra")["results"]
    assert semantic.find(svc, "переписка")["items"][0]["field"] == "body"
    assert search.pending_count(svc.db) == 1
    assert read.call_count == 2
    read.side_effect = None
    read.return_value = "SHIPMENT"
    assert search.index_pending(svc)["pending"] == 0
    assert semantic.index(svc) == 1
    assert not semantic.find(svc, "zebra")["items"]
    assert semantic.find(svc, "доставка")["items"]


def test_retry_stops_across_restarts_and_manual_reindex_recovers(scan):
    svc, aid, read = scan
    mid = svc.db.scalar("SELECT id FROM messages")
    read.side_effect = TimeoutExpired("tesseract", 1)
    assert search.index_pending(svc)["pending"] == 1
    assert semantic.index(svc) == 1
    assert semantic.find(svc, "переписка")["items"]
    assert not semantic.find(svc, "zebra")["items"]
    assert search.attach_backfill_pending(svc.db) == 1
    assert search.index_pending(svc, cancelled=lambda: True)["pending"] == 1
    assert read.call_count == 1
    svc.db.close()
    svc.setup()
    assert search.backfill_attachments(svc)["pending"] == 1
    assert search.index_pending(svc)["pending"] == 0
    assert search.index_pending(svc)["indexed"] == 0
    assert search.backfill_attachments(svc)["indexed"] == 0
    assert read.call_count == 3
    assert search.status(svc)["errors"] == 1
    assert search.incomplete_ids(svc, [mid], "attach:zebra") == {mid}
    assert search.incomplete_ids(svc, [mid], "zebra") == {mid}
    assert not search.incomplete_ids(svc, [mid], "body:zebra")
    read.side_effect = None
    assert search.reindex_accounts(svc, [aid])["indexed"] == 1
    assert search.status(svc)["errors"] == 0
    assert not svc.db.scalar("SELECT COUNT(*) FROM search_ocr_retry WHERE message_id=?", (mid,))
    assert search.match_ids(svc.db, "zebra") == {mid}
    # OCR пригоден для поиска, но пропуск слова в скане не разрешает очистку.
    assert search.incomplete_ids(svc, [mid], "attach:absent") == {mid}
    assert semantic.index(svc) == 1
    assert semantic.find(svc, "zebra")["items"]


@pytest.mark.parametrize("exc", [TimeoutExpired("pdftoppm", 2), attachtext._Timeout()])
def test_pdf_timeout_keeps_other_attachments(scan, monkeypatch, exc):
    svc, aid, _ = scan
    msg = EmailMessage()
    msg["Subject"] = "Два файла"
    msg.set_content("Текст")
    msg.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="scan.pdf")
    msg.add_attachment(b"Seahorse", maintype="text", subtype="plain", filename="info.txt")
    _put(svc, aid, "INBOX", 2, msg.as_bytes())
    read = Mock(side_effect=[exc, "SHIPMENT"])
    monkeypatch.setattr(attachtext, "ocr_pdf", read)
    assert search.index_pending(svc)["pending"] == 1
    assert semantic.index(svc) == 2
    assert semantic.find(svc, "seahorse")["items"]
    assert not semantic.find(svc, "доставка")["items"]
    assert search.index_pending(svc)["pending"] == 0
    assert semantic.index(svc) == 1
    assert semantic.find(svc, "доставка")["items"]
    assert read.call_count == 2


def test_timeout_reset_and_delete_remove_pending_retry(scan):
    svc, _, read = scan
    read.side_effect = TimeoutExpired("tesseract", 1)
    assert search.index_pending(svc)["pending"] == 1
    search.reset_index(svc.db)
    assert search.pending_count(svc.db) == 1
    assert search.status(svc)["errors"] == 0
    assert search.index_pending(svc)["pending"] == 1
    svc.db.execute("DELETE FROM messages")
    assert search.pending_count(svc.db) == search.status(svc)["errors"] == 0


def test_scan_replaced_while_building_vectors(scan, monkeypatch):
    svc, aid, read = scan
    search.index_pending(svc)
    payload = semantic._payload

    def replace_scan(*args):
        sealed = payload(*args)
        read.return_value = "SHIPMENT"
        assert search.reindex_accounts(svc, [aid])["indexed"] == 1
        return sealed

    with monkeypatch.context() as m:
        m.setattr(semantic, "_payload", replace_scan)
        assert semantic.index(svc) == 0
    assert semantic.needs_pass(svc)
    assert semantic.index(svc) == 1
    assert not semantic.find(svc, "оплата")["items"]
    assert "SHIPMENT" in semantic.find(svc, "доставка")["items"][0]["excerpt"]


def test_revoke_during_search_discards_result(scan, monkeypatch):
    svc, _, _ = scan
    search.index_pending(svc)
    semantic.index(svc)
    decrypt = svc.db.secret.decrypt

    def revoke(payload):
        value = decrypt(payload)
        svc.set_rt("search", "ocr", False)
        search.apply_policy(svc)
        return value

    monkeypatch.setattr(svc.db.secret, "decrypt", revoke)
    with pytest.raises(ValidationError):
        semantic.find(svc, "zebra")
    assert not svc.db.scalar("SELECT count(*) FROM semantic_vectors")


def test_defer_scan_and_schedule_once(scan, monkeypatch):
    from mailarchiver.models import JobType
    svc, aid, read = scan
    svc.cfg.data["search"]["defer_attachments"] = True
    assert not search.deferred_pending(svc)
    assert search.index_pending(svc)["indexed"] == 1
    assert search.deferred_pending(svc)
    assert semantic.index(svc) == 1
    assert semantic.find(svc, "переписка")["items"] and not semantic.find(svc, "оплата")["items"]
    read.assert_not_called()
    jid = svc.scheduler._search_index_tick()
    assert svc.db.get_job(jid)["type"] == JobType.SEARCH_ATTACH
    assert svc.scheduler._search_index_tick() is None
    with monkeypatch.context() as m:
        m.setattr(attachtext, "ocr_available", lambda: {"tesseract": False, "pdftoppm": False})
        assert search.backfill_attachments(svc)["indexed"] == 1
        assert not search.deferred_pending(svc)
        assert not search.backfill_attachments(svc)["indexed"]
    assert search.deferred_pending(svc)
    assert search.backfill_attachments(svc)["indexed"] == 1
    read.assert_called_once()
    assert not search.deferred_pending(svc)
    assert semantic.index(svc) == 1
    assert semantic.find(svc, "оплата")["items"]


def test_defer_timeout_preserves_text(scan):
    svc, aid, read = scan
    svc.cfg.data["search"]["defer_attachments"] = True
    assert search.index_pending(svc)["indexed"] == 1
    read.side_effect = TimeoutExpired("tesseract", 1)
    search.backfill_attachments(svc)
    assert search.deferred_pending(svc)
    assert search.index_pending(svc)["indexed"] == 0
    assert search.deferred_pending(svc)
    read.side_effect = None
    search.backfill_attachments(svc)
    assert not search.deferred_pending(svc)
