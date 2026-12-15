"""Сводки обращений. Периоды задаются в часах и датах местного календаря службы."""
from __future__ import annotations

import io
import hmac
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

from .errors import ValidationError
from .logging_setup import get_logger

log = get_logger("reports")
_PDF_LOCK = threading.Lock()
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS report_schedules (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, filters TEXT NOT NULL,
        cadence TEXT NOT NULL, days INTEGER NOT NULL, hour INTEGER NOT NULL, minute INTEGER NOT NULL,
        recipients TEXT NOT NULL, format TEXT NOT NULL, author TEXT NOT NULL, created_at TEXT NOT NULL,
        author_id INTEGER NOT NULL, signature TEXT NOT NULL,
        last_slot TEXT NOT NULL DEFAULT '', last_sent TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT ''
    )""")
    conn.commit()


def _stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m.%Y %H:%M")


def _format(v):
    if v is None:
        return "—"
    if isinstance(v, (int, float)):
        return f"{v:,.2f}".rstrip("0").rstrip(".").replace(",", " ").replace(".", ",")
    return str(v)


def pdf(report: dict) -> bytes:
    """Узкие группы столбцов на отдельных листах, метрики не обрезаются по ширине."""
    import font_roboto
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import SimpleDocTemplate, Paragraph, LongTable, TableStyle, Spacer, PageBreak

    width, height = landscape(A4)
    blue, ink = colors.HexColor("#265DD0"), colors.HexColor("#152D4B")
    dest = io.BytesIO()
    doc = SimpleDocTemplate(dest, pagesize=(width, height), title="Обращения · MailArchiver",
                            leftMargin=30, rightMargin=30, topMargin=52, bottomMargin=44)

    def page(canvas, _doc):
        canvas.saveState()
        canvas.setFillColor(blue)
        canvas.setFont("MA-Bold", 11)
        canvas.drawString(36, height - 34, "MailArchiver    /    Обращения")
        canvas.setFont("MA", 9)
        canvas.setFillColor(ink)
        canvas.drawRightString(width - 36, height - 34, "Сформировано " + _stamp(report.get('generated_at', report['as_of'])) + " UTC")
        canvas.drawString(36, 23, "Для внутреннего использования")
        canvas.drawRightString(width - 36, 23, str(canvas.getPageNumber()))
        if report.get("watermark"):
            mark = report["watermark"]
            canvas.setFillColor(blue)
            canvas.setFont("MA-Bold", min(10, 4500 / max(1, pdfmetrics.stringWidth(mark, "MA-Bold", 10))))
            canvas.drawCentredString(width * .59, 23, mark)
            canvas.setFillAlpha(0.11)
            canvas.translate(width / 2, height / 2)
            canvas.rotate(26)
            canvas.setFont("MA-Bold", min(56, 6500 / max(1, pdfmetrics.stringWidth(mark, "MA-Bold", 10))))
            canvas.drawCentredString(0, 0, mark)
        canvas.restoreState()

    def cell(v, bold=False, header=False, numeric=False, size=9):
        text = re.sub(r"[\x00-\x1f]", " ", _format(v))
        style = ParagraphStyle("text", fontName="MA-Bold" if bold or header else "MA", fontSize=size,
                               leading=size+3, alignment=2 if numeric else 0,
                               textColor=colors.white if header else ink)
        return Paragraph(escape(text), style)

    cols = [c for c in report["columns"] if c["key"] != "group"]
    chunks = [cols[n:n+5] for n in range(0, len(cols), 5)] or [[]]
    content: list = []
    with _PDF_LOCK:
        if "MA" not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont("MA", font_roboto.Roboto))
            pdfmetrics.registerFont(TTFont("MA-Bold", font_roboto.RobotoBold))
        for period, label in (("", "Выбранный период"), ("previous", "Предыдущий период")):
            if period and not report.get("previous_rows") and not report.get("previous"):
                continue
            rows = report.get("previous_rows" if period else "rows") or []
            summary = report.get(period or "summary") or {}
            for chunk in chunks:
                if content:
                    content.append(PageBreak())
                content.append(cell(label, bold=True, size=19))
                period_start = report.get("previous_since" if period else "since")
                period_end = report.get("previous_until" if period else "until")
                if period and not period_start:
                    period_start = 2 * report["since"] - report["until"]
                    period_end = report["since"]
                if period_start and period_end:
                    content.extend([Spacer(1, 4), cell(_stamp(period_start) + " — " + _stamp(period_end) + " UTC")])
                cutoff = report.get("previous_as_of" if period else "as_of")
                if cutoff:
                    content.append(cell("Состояние на " + _stamp(cutoff) + " UTC"))
                if not report.get("complete", False):
                    content.extend([Spacer(1, 5), cell("Индекс неполный. Результаты могут измениться.", True)])
                if report.get("estimated_staff"):
                    content.append(cell("Для части писем использовано самое раннее известное назначение."))
                content.append(Spacer(1, 14))
                table = [[cell(report["columns"][0]["title"], header=True)]
                         + [cell(c["title"], header=True, numeric=True) for c in chunk]]
                for item in rows:
                    table.append([cell(item["group"])] + [cell(item.get(c["key"]), numeric=True) for c in chunk])
                table.append([cell("Итого", True)] + [cell(summary.get(c["key"]), True, numeric=True) for c in chunk])
                tw = width - 72
                grid = LongTable(table, colWidths=[tw * .31] + [tw * .69 / len(chunk) for _ in chunk],
                                 repeatRows=1, splitInRow=1, hAlign="LEFT")
                grid.setStyle(TableStyle([
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("BACKGROUND", (0, 0), (-1, 0), ink),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#F3F6FC")]),
                    ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#DBE8FD")),
                    ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ]))
                content.append(grid)
        doc.build(content, onFirstPage=page, onLaterPages=page)
    return dest.getvalue()


def _signature(svc, item):
    fields = ("name", "filters", "cadence", "days", "hour", "minute", "recipients", "format",
              "author", "created_at", "author_id")
    payload = json.dumps([item[k] for k in fields], sort_keys=True).encode()
    return hmac.new(svc.db.secret.derive("report-schedule-v1"), payload, "sha256").hexdigest()


def schedules(svc):
    result = []
    for row in svc.db.query("SELECT * FROM report_schedules ORDER BY id"):
        item = dict(row)
        signature = item.pop("signature")
        try:
            item["filters"] = json.loads(item["filters"])
            if not hmac.compare_digest(signature, _signature(svc, item)):
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            item["filters"] = None
            item["last_error"] = "Нарушена целостность расписания. Создайте его заново."
        result.append(item)
    return result


def addresses(text: str):
    items = list(dict.fromkeys(a.strip() for a in text.split(",")))
    if "\r" in text or "\n" in text or len(items) > 20 or not all(
        re.fullmatch(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9\-]+(?:\.[a-zA-Z0-9\-]+)+", a)
        and len(a) <= 254 for a in items
    ):
        raise ValidationError("Укажите до 20 адресов получателей через запятую.")
    return items


def create(svc, data, author):
    from . import insights
    recipients = addresses(data["recipients"])
    name = data['name'].strip()
    if not name or any(ord(ch) < 32 for ch in name):
        raise ValidationError("Укажите название отчёта без переносов строк.")
    filters = {k: v for k, v in data["filters"].items() if v is not None}
    if set(filters) - {"department", "account_id", "group_by", "metrics", "state", "owner", "priority",
                       "mask", "watermark", "period_end", "formula"}:
        raise ValidationError("Недопустимые параметры отчёта.")
    if filters.get("account_id"):
        svc.require_account(int(filters["account_id"]))
    now = datetime.now(timezone.utc)
    # Проверяем фильтры тем же кодом, который будет строить выгрузку.
    insights.report(svc, since=int(now.timestamp()) - 60, until=int(now.timestamp()), **filters)
    user = svc.db.get_user_by_name(author)
    if not user or user["disabled"] or user["role"] != "admin":
        raise ValidationError("Для рассылки нужен действующий администратор.")
    item = dict(data, name=name, recipients=", ".join(recipients), author=author, author_id=user["id"],
                created_at=now.isoformat(), filters=filters)
    cur = svc.db.execute(
        "INSERT INTO report_schedules(name,filters,cadence,days,hour,minute,recipients,format,author,created_at,"
        "author_id,signature) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (name, json.dumps(filters), data['cadence'], data['days'], data['hour'], data['minute'], item['recipients'],
         data['format'], author, item["created_at"], user["id"], _signature(svc, item)))
    svc.db.add_audit(author, "report_schedule_create", f"#{cur.lastrowid} {name}, получателей {len(recipients)}")
    return {"id": cur.lastrowid}


def dispatch(svc, now=None):
    """Одна попытка на календарный день. Даже при перезапуске после отправки письмо не дублируется."""
    from . import insights
    now = (now or datetime.now(timezone.utc)).astimezone(svc.local_tz())
    slot = now.date().isoformat()
    sent = 0
    for item in schedules(svc):
        if item["filters"] is None:
            continue
        if item["cadence"] == "weekly" and now.weekday() != 0:
            continue
        due = now.replace(hour=item["hour"], minute=item["minute"], second=0, microsecond=0)
        if not 0 <= now.timestamp()-due.timestamp() < 3600:
            continue
        if datetime.fromisoformat(item['created_at']) > due:
            continue
        sid = item["id"]
        if not svc.db.execute("UPDATE report_schedules SET last_slot=?,last_error=? WHERE id=? AND last_slot<?",
                              (slot, "Доставка не подтверждена", sid, slot)).rowcount:
            continue
        try:
            start = due.replace(hour=0, minute=0) - timedelta(days=item["days"])
            end = due.replace(hour=0, minute=0)
            if item['filters'].get("account_id"):
                svc.require_account(item['filters']['account_id'])
            report = insights.report(svc, since=int(start.timestamp()), until=int(end.timestamp()),
                                     now=int(now.timestamp()), **item["filters"])
            files = []
            if item["format"] in ("pdf", "both"):
                files.append((f"report-{slot}.pdf", "application/pdf", pdf(report)))
            if item["format"] in ("xlsx", "both"):
                files.append((f"report-{slot}.xlsx", _XLSX, insights.excel(report)))
            author = svc.db.get_user_by_id(item["author_id"])
            if not author or author["disabled"] or author["role"] != "admin":
                raise PermissionError
            if not files or not svc.db.scalar("SELECT 1 FROM report_schedules WHERE id=? AND signature=?",
                                               (sid, _signature(svc, item))):
                continue
            body = f"Сводка обращений за {start.date()} — {(end - timedelta(days=1)).date()}."
            if not report.get("complete"):
                body += "\nИндекс неполный. Результаты могут измениться."
            svc.notifier.send_email(item["name"], body, recipients=addresses(item["recipients"]), attachments=files)
            svc.db.execute("UPDATE report_schedules SET last_sent=?,last_error='' WHERE id=?", (now.isoformat(), sid))
            svc.db.add_audit("scheduler", "report_sent", f"#{sid} {slot}")
            sent += 1
        except Exception as exc:  # один отчёт не блокирует остальные
            log.warning("Не удалось доставить отчёт #%s (%s)", sid, type(exc).__name__)
            svc.db.execute("UPDATE report_schedules SET last_error=? WHERE id=?",
                           (f"Ошибка доставки ({type(exc).__name__})", sid))
    return sent
