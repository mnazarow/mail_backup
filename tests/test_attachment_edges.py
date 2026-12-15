"""Граничные случаи извлечения, полноты и фильтрации. Все документы созданы в памяти."""
from __future__ import annotations

import io
import shutil
import zlib
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mailarchiver import analytics, attachtext as parser, search
from test_attachtext import _pdf, _zip
from test_quarantine import _acc, _put, _raw


def _document(*objects):
    return b"%PDF-1.6\n" + b"".join(
        b"%d 0 obj\n" % n + obj + b"\nendobj\n" for n, obj in enumerate(objects, 1))


def _stream(content, options=b""):
    return b"<< " + options + b" >>\r\nstream\r\n" + content + b"\r\nendstream"


def _attachment(content=b"contract", filename="bill.txt"):
    msg = EmailMessage()
    msg["Subject"] = "Pricing"
    msg["From"] = "company@example.org"
    msg["To"] = "buyer@example.org"
    msg.set_content("offer")
    msg.add_attachment(content, maintype="application", subtype="octet-stream", filename=filename)
    return msg


def test_object_stream_contains_the_only_page_and_inherited_fonts():
    # В PDF 1.5 и новее несколько объектов можно сохранить в одном потоке.
    page = b"<< /Type/Page /Parent 2 0 R /Contents [4 0 R 5 0 R] >>"
    font = b"<< /Type/Font /FirstChar 65 /Widths 7 0 R >>"
    table = b"8 0 9 %d " % len(page)
    packed = _stream(zlib.compress(table + page + font),
                     b"/Type /ObjStm /N 2 /First %d /Filter /FlateDecode" % len(table))
    pdf = _document(b"<< /Type /Catalog /Pages 2 0 R >>",
                    b"<< /Type /Pages /Resources 6 0 R /Kids [8 0 R] >>", packed,
                    _stream(b"BT /F 10 Tf (AB) Tj"), _stream(b"20 0 Td (C) Tj ET"),
                    b"<< /Font << /F 9 0 R >> >>", b"[600 650]")
    assert parser.extract("latin.pdf", "", b"prefix\n" + pdf) == "AB C"
    reader = parser._Pdf(pdf)
    assert reader.pages() == [8]
    assert reader.font(9).advance(b"ABC") == 1750
    assert reader.font(9) is reader.font(9)


def test_composite_font_ranges_and_unknown_glyphs():
    cmap = (b"begincodespacerange <0000> <ffff> endcodespacerange\n"
            b"beginbfrange <0001> <0003> <0410> <0004> <0005> [<0041><0042>] "
            b"<0006> <0007> <d800> <0010> <20010> <0041> endbfrange")
    pdf = _document(b"<< /Type /Page /Resources << /Font << /F1 2 0 R >> >> /Contents 3 0 R >>",
                    b"<< /Subtype /Type0 /Encoding /Identity-V /DescendantFonts [4 0 R] /ToUnicode 5 0 R >>",
                    _stream(b"BT /F1 11 Tf <0001000200030004000500060007> Tj ET"),
                    b"<< /DW 1000 /W [1 [200 300] 3 4 400 5] >>", _stream(cmap))
    assert parser.pdf_text(pdf).strip() == "АБВAB"
    font = parser._Pdf(pdf).font(2)
    assert font.advance(bytes.fromhex("00010002000300040005")) == 2300
    assert font.decode(b"\x00\x10") == ""
    assert parser._utf16(b"ff") == ""
    assert parser._utf16(b"") == ""


def test_page_text_spacing_escapes_and_operators():
    commands = (b"% skip (comment)\nBT /F 10 Tf 1 0 0 1 0 10 Tm "
                b"[(A)-300 (B) -10 <43>] TJ 1 0 0 1 50 10 Tm (D) Tj "
                b"1 0 0 1 0 30 Tm (E) Tj (F) ' 10 3 (G) \" T* <5> Tj ET << >>\n")
    assert parser._page_text(commands, {}, [2048]).strip() == "A BC D\nE\nF\nG\nP"
    raw = b"(a\\n\\t\\r\\142\\(b\\) (nested)\\\nend)"
    assert parser._literal(raw, 0) == (b"a\n\t\rb(b) (nested)end", len(raw))
    assert parser._literal(b"(partial", 0) == (b"partial", 8)
    head = b"<< /Title (x >> (a) \\) b) /Info << /V 1 >> >>"
    assert parser._dict_at(head+b" ignored") == head
    assert parser._skip_literal(b"(truncated", 0) == 10
    assert parser._dict_at(b"<< (bad") == b"<< (bad"


def test_truncated_streams_and_dictionary_references_are_local_failures():
    pdf = parser._Pdf(_document(_stream(b"missing index", b"/Type /ObjStm"),
                               b"<< /Type /ObjStm >>",
                               b"<< /Type /Page >>", b"not-an-array",
                               b"<< /Subtype /Type0 /DescendantFonts [] >>") + b"6 0 obj << /Type/Page >>")
    assert pdf.pages() == [3, 6]
    assert not pdf.contents(3) and not pdf.font(5).decode(b"\x00\x01")
    assert pdf._array(b"/Widths 4 0 R", b"/Widths") == b""
    assert pdf._array(b"/Widths [500 600", b"/Widths") == b"500 600"
    assert pdf.value(b"/Count 12", b"/Count") == b"12"
    assert pdf.value(b"/Kids [1 0 R", b"/Kids") == b"[1 0 R"
    for key in (b"/Encrypt 1 0 R", b"/Encrypt << /V 0 >>"):
        assert not parser.pdf_text(_pdf(["hidden"]) + key)
    assert not parser.pdf_text(b"not a document")
    assert not parser.pdf_text(_document(b"<< /Type/Page >>"))


@pytest.mark.parametrize("options,content,expected", [
    (b"/Filter /ASCIIHexDecode", b"41 42 43> junk", b"ABC"),
    (b"/Filter /Fl", b"XX" + zlib.compress(b"recovered")[2:], b"recovered"),
    (b"/Filter /FlateDecode", b"\xff" * 6, None),
    (b"/Filter /DCTDecode", b"photo", None),
    (b"/Encrypt true", b"locked", None),
])
def test_pdf_filters(options, content, expected):
    pdf = parser._Pdf(b"")
    assert pdf.stream(_stream(content, options)) == expected


def test_parser_budgets_and_timeouts_are_reset_after_each_document(monkeypatch):
    data = _pdf(["word"], compress=False)
    with monkeypatch.context() as m:
        m.setattr(parser, "MAX_PDF_OPS", 1)
        assert not parser.pdf_text(data)
    with monkeypatch.context() as m:
        m.setattr(parser, "MAX_UNPACKED", 4)
        assert parser._Pdf(b"").stream(_stream(zlib.compress(b"abcdef"), b"/Fl")) is None
        doc = _zip({"word/document.xml": "<p>too long</p>"})
        assert not parser.extract("limited.docx", "", doc)
    with monkeypatch.context() as m:
        m.setattr(parser, "time", SimpleNamespace(monotonic=Mock(side_effect=[0, 1, 4])))
        assert parser.extract("first.pdf", "", data, time_s=0.1) == ""
        assert parser._deadline.at is None
    with monkeypatch.context() as m:
        # Срыв срока между двумя страницами сохраняет текст первой.
        m.setattr(parser, "_tick", Mock(side_effect=[None, None, parser._Timeout()]))
        pdf = _document(b"<< /Type/Page /Contents 3 0 R >>", b"<< /Type/Page /Contents 4 0 R >>",
                        _stream(b"BT (first) Tj ET"), _stream(b"BT (second) Tj ET"))
        assert parser.pdf_text(pdf).strip() == "first"
    assert parser.extract("next.pdf", "", data) == "word"


def test_ocr_absent_or_crashed_keeps_available_text(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert not parser.ocr_image(b"picture")
    assert not parser.ocr_pdf(b"document")
    monkeypatch.setattr(parser, "ocr_pdf", Mock(side_effect=OSError("missing binary")))
    assert parser.extract("bill.pdf", "", _pdf(["bill"]), ocr={"lang": "eng"}) == "bill"
    assert not parser.extract("a.unknown", "", b"unknown")
    assert not parser.extract("a.txt", "", b"")
    assert parser._decode(b"\x98") == "\x98"
    assert parser._extract("a", ".bad", b"text", 1) == ""


def test_nested_html_and_documents_with_missing_parts():
    nested = EmailMessage()
    nested["Subject"] = "Nested"
    nested.set_content("<p>receipt</p><script>private</script>", subtype="html")
    assert parser.extract("fwd.eml", "", nested.as_bytes()) == "Nested\nreceipt"
    assert parser.extract("fwd.eml", "", nested.as_bytes(), cap_chars=3) == "Nes"
    assert parser.extract("x.xlsx", "", _zip({"xl/worksheets/sheet2.xml": "<c><v>77</v></c>"})) == "77"
    for name in ("file.odt", "file.docx", "file.pptx", "file.xlsx"):
        assert not parser.extract(name, "", b"bad ZIP")


def test_bad_options_and_oversize_parts_keep_incomplete_marker(monkeypatch):
    svc = SimpleNamespace(rt=lambda *_: "broken", store=SimpleNamespace(encrypt=False))
    monkeypatch.setattr(parser, "ocr_available", lambda: {"tesseract": True})
    assert search._body_cap(svc) == 16384 and search._attach_cap(svc) == 65536
    assert search.ocr_settings(svc) == {"lang": "rus+eng", "max_pages": 5, "time_s": 60.0}
    msg = _attachment(b"123456789")
    msg.add_attachment(b"ABC", maintype="application", subtype="octet-stream", filename="other.txt")
    missing = Mock()
    assert search.attachments_text(svc, lambda: io.BytesIO(msg.as_bytes()), 4, incomplete=missing) == "1234"
    assert missing.called
    svc.rt = lambda _, k: {"attachment_max_kb": 1}.get(k)
    missing.reset_mock()
    raw = _attachment(b"x" * 1025).as_bytes()
    assert not search.attachments_text(svc, lambda: io.BytesIO(raw), 500, incomplete=missing)
    assert missing.called


def test_nested_email_indicates_incomplete_for_holds(services):
    nested = EmailMessage()
    nested["Subject"] = "Embedded"
    nested.set_content("letter text")
    msg = EmailMessage()
    msg.set_content("cover")
    msg.add_attachment(nested, filename="mail.eml")
    missing = Mock()
    text = search.attachments_text(services, lambda: io.BytesIO(msg.as_bytes()), 100, incomplete=missing)
    assert "Embedded" in text and "letter text" in text and missing.called


def test_incomplete_fields_and_recovery_after_parser_error(services, monkeypatch):
    svc = services
    aid = _acc(svc)
    msg = _attachment()
    _put(svc, aid, "INBOX", 1, msg.as_bytes())
    _put(svc, aid, "INBOX", 2, _raw("Another", "details"))
    first, second = [r[0] for r in svc.db.query("SELECT id FROM messages ORDER BY uid")]
    assert not search.incomplete_ids(svc, [], "needle")
    assert not search.incomplete_ids(svc, [first], "  ")
    assert search.incomplete_ids(svc, [first], "offer") == {first}
    with monkeypatch.context() as m:
        m.setattr(search, "attachments_text", Mock(side_effect=OSError("read error")))
        search.index_pending(svc)
        assert search.incomplete_ids(svc, [first, second], "attach:contract") == {first}
    search.reindex_accounts(svc, [aid])
    assert search.match_ids(svc.db, "attach:contract") == {first}
    assert not search.incomplete_ids(svc, [first, second], "body:offer")
    assert search.search(svc, "offer", account_ids=[])["results"] == []
    result = search.search(svc, "pricing", account_ids=[aid], folder="INBOX",
                           date_from="1990-01-01", date_to="2099-01-01", with_attachments=True, order="rank")
    assert [r["id"] for r in result["results"]] == [first]
    monkeypatch.setattr(search, "fts_available", lambda _: False)
    assert search.incomplete_ids(svc, [first, second], "body:offer") == {first, second}
    assert search.search(svc, "pricing", folder="INBOX", account_ids=[aid])["results"][0]["id"] == first


def test_analytics_median_language_and_missing_sizes():
    assert analytics._lang_bucket("42") is None
    assert analytics._lang_bucket("Привет hello") == "Смешанный"
    assert analytics._lang_bucket("application") == "Латиница"
    assert analytics._ext_of("readme") == "(без расш.)"
    db = Mock()
    assert analytics._median_size(db, None, 0, 0, 0) == 0
    assert analytics._median_size(db, 1, 5, 3, 0) == 0
    db.query.return_value = [{"size": -2}]
    assert analytics._median_size(db, 1, 5, 0, 3) == -2
    assert db.query.call_args.args[1] == (1, 2)
    db.query.return_value = []
    assert analytics._median_size(db, None, 5, 1, 1) == 0


def test_pdf_stream_does_not_restart_after_decompression_budget(monkeypatch):
    monkeypatch.setattr(parser, "MAX_UNPACKED", 5)
    pdf = parser._Pdf(b"")
    body = _stream(zlib.compress(b"12345"), b"/FlateDecode")
    assert pdf.stream(body) is None and pdf.unpacked == 5
    decompress = Mock(wraps=zlib.decompressobj)
    monkeypatch.setattr(zlib, "decompressobj", decompress)
    assert pdf.stream(body) is None and pdf.unpacked == 5
    decompress.assert_not_called()


def test_partial_office_file_is_not_authoritative_for_a_hold(services, monkeypatch):
    aid = _acc(services)
    doc = b"<w:p>first</w:p>"
    data = _zip({"word/document.xml": doc, "word/header1.xml": "<w:p>needle</w:p>"})
    _put(services, aid, "INBOX", 1, _attachment(data, "note.docx").as_bytes())
    mid = services.db.scalar("SELECT id FROM messages")
    with monkeypatch.context() as patch:
        patch.setattr(parser, "MAX_UNPACKED", len(doc))
        assert parser.extract("note.docx", "", data) == ""
        search.index_pending(services)
        assert search.incomplete_ids(services, [mid], "attach:needle") == {mid}
        assert not search.incomplete_ids(services, [mid], "body:needle")
    search.reindex_accounts(services, [aid])
    assert search.match_ids(services.db, "attach:needle") == {mid}
    assert not search.incomplete_ids(services, [mid], "attach:needle")


def test_deep_scan_keeps_statistics_when_one_message_is_unreadable(services, monkeypatch):
    from mailarchiver.errors import JobCancelled
    svc = services
    aid = _acc(svc)
    for uid in range(1, 6):
        _put(svc, aid, "INBOX", uid, _raw("Sample"))
    sequence = [OSError("failed"), {"html": "<p>invoice text 1234</p>"},
                {"html": "sample", "text": "текст example"},
                {"text": "документы", "headers": {"cc": "foo@example.org"},
                 "attachments": [{"size": 17, "filename": "file", "content_type": "image/png"}]}, {}]
    monkeypatch.setattr("mailarchiver.mailview.summarize_source", Mock(side_effect=sequence))
    monkeypatch.setattr(analytics, "_WORDS_SOFT_LIMIT", 1)
    monkeypatch.setattr(analytics, "_SCAN_PAGE_SIZE", 2)
    progress, event = Mock(), Mock()
    result = analytics.deep_scan(svc, aid, progress_cb=progress, event_cb=event)
    assert result["errors"] == 1 and result["scanned"] == 4
    assert result["attachments"]["bytes"] == 17 and result["recipients"]["unique_domains"] == 1
    assert [r["value"] for r in result["body"]["kinds"]] == [1, 1, 1, 1]
    assert progress.call_args.args[:2] == (5, 5) and event.call_count == 1
    with pytest.raises(JobCancelled):
        analytics.deep_scan(svc, cancel_cb=lambda: True)


def test_attachment_backfill_interruption_and_read_error(services, monkeypatch):
    svc = services
    aid = _acc(svc)
    _put(svc, aid, "INBOX", 1, _attachment().as_bytes())
    svc.set_rt("search", "index_attachments", False)
    search.index_pending(svc)
    assert search.backfill_attachments(svc)["disabled"]
    svc.set_rt("search", "index_attachments", True)
    assert not search.backfill_attachments(svc, cancelled=lambda: True)["indexed"]
    assert not search.backfill_attachments(svc, max_seconds=-1)["indexed"]
    progress, event = Mock(), Mock()
    with monkeypatch.context() as m:
        m.setattr(svc.store, "open_message", Mock(side_effect=OSError("read failed")))
        result = search.backfill_attachments(svc, progress=progress, event=event)
        assert result["errors"] == 1 and progress.called and event.call_args.args[0] == "WARNING"
    assert search.backfill_attachments(svc)["indexed"] == 1
    monkeypatch.setattr(search, "fts_available", lambda _: False)
    assert not search.backfill_attachments(svc)["available"]
    assert not search.index_pending(svc)["available"]
    assert search.apply_policy(svc) is None


def test_pdf_ocr_reads_pages_in_order_and_cleans_up(monkeypatch):
    from pathlib import Path

    seen = []
    roots = []
    monkeypatch.setattr(shutil, "which", lambda name: "/fake/" + name)

    def run(cmd, *, input, capture_output, timeout, check):
        assert not check and capture_output and timeout > 0
        if cmd[0] == "/fake/pdftoppm":
            src = Path(cmd[-2])
            roots.append(src.parent)
            assert src.read_bytes() == b"scan" and cmd[-3] == "2"
            for suffix in ("02", "01"):
                (src.parent / f"p-{suffix}.png").write_bytes(suffix.encode())
            return SimpleNamespace(returncode=0, stdout=b"")
        assert cmd[0] == "/fake/tesseract" and cmd[4] == "rus+eng"
        seen.append(input)
        return SimpleNamespace(returncode=0, stdout=b"page " + input)

    monkeypatch.setattr("subprocess.run", run)
    assert parser.ocr_pdf(b"scan", "RUS+eng", max_pages=2) == "page 01\npage 02"
    assert seen == [b"01", b"02"] and not roots[0].exists()
    monkeypatch.setattr("subprocess.run", Mock(return_value=SimpleNamespace(returncode=1, stdout=b"incomplete")))
    assert not parser.ocr_image(b"image")
