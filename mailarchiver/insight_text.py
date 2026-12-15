"""Локальный анализ источников. Производные тексты и векторы живут только в запросе.

Базовый поиск — TF-IDF с расширением понятий. Опционально применяется
локальный энкодер предложений ONNX, без загрузки файлов или кода из сети.
"""
from __future__ import annotations

import math
import os
import re
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

from . import replies, search
from .errors import ValidationError

_TOPICS = {
    "Оплата": "оплат платёж платеж счет invoice billing payment pay задолж банк",
    "Возврат": "возврат вернут refund обмен компенсац",
    "Доставка": "достав отгруз посылк отправк курьер перевоз shipping delivery shipment",
    "Доступ": "парол авторизац вход доступ login password access",
    "Сбой": "ошибк сбо слома недоступ завис авар crash error failure outage broken",
    "Продажи": "цен коммерческ предложен прайс стоим заказ quote price order",
    "Документы": "документ договор акт реквизит contract agreement document",
    "Претензия": "жалоб претенз недовол complain escalation",
}
_URGENT = re.compile(r"\b(?:срочн\w*|критич\w*|немедлен\w*|авари\w*|urgent\w*|asap|emergency|critical)\b", re.I)
_NEGATIVE = re.compile(r"недовол|разочар|отврат|безобраз|ужасн|жалоб|претенз|disappoint|angry|terrible|unhappy", re.I)
_POSITIVE = re.compile(r"спасибо|благодар|отличн|довольн|thank|great|excellent", re.I)
_PROMISE = re.compile(r"\b(?:обеща\w+|подготовлю|отправ(?:им|лю)|перешлю|пришл[юе]\w*|верн[уе]\w*|"
                      r"сдела(?:ю|ем)|позвоню|опла(?:чу|тим)|исправ(?:лю|им)|(?:we|i)(?:'ll| will))\b", re.I)
_DATES = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}[./]\d{4}|сегодня|завтра|today|tomorrow)\b", re.I)
_AMOUNTS = re.compile(r"(?<!\d)(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d{1,12})(?:[.,]\d{1,2})?\s*(?:₽|руб\w*|RUB|USD|EUR|€|\$)", re.I)
_DETAILS = re.compile(r"\b(?:ИНН|ОГРН|КПП|БИК|IBAN|SWIFT|р/с)\s*[:№]?\s*[a-z0-9]{6,34}\b", re.I)
_SIGN = re.compile(r"(?im)^\s*(?:--\s*$|с уважением\b|best regards\b|kind regards\b|sent from my\b)")
_WORD = re.compile(r"[a-zа-яё0-9]{3,42}", re.I)
_STOP = set("для про где как мой что это вам нас наш или уже если когда есть так the and for please from your".split())
_LOCK = threading.Lock()
_LIMIT = 300


def _terms(value):
    words = [w for w in _WORD.findall(search.normalize(value).casefold()) if w not in _STOP]
    concepts: Counter[str] = Counter()
    for word in words:
        for name, stems in _TOPICS.items():
            if word.startswith(tuple(stems.split())):
                concepts[name] += 1
    tokens = Counter(w[:6] for w in words)
    for k, n in concepts.items():
        tokens["#" + k] += n * 3
    return tokens, concepts


def _tfidf(query, docs):
    terms = [_terms(t)[0] for t in [query, *docs]]
    frequency = Counter(k for counts in terms for k in counts)

    def normalized(counts):
        weighted = {k: (1 + math.log(n)) * (1 + math.log((1 + len(terms)) / (1 + frequency[k])))
                    for k, n in counts.items()}
        norm = math.sqrt(sum(v * v for v in weighted.values())) or 1
        return {k: v / norm for k, v in weighted.items()}

    q = normalized(terms[0])
    return [sum(v * q.get(k, 0) for k, v in normalized(c).items()) for c in terms[1:]]


def _model_version(folder):
    files = ((Path(folder) / name).stat() for name in ("model.onnx", "tokenizer.json"))
    return tuple((s.st_size, s.st_mtime_ns, s.st_ino) for s in files)


@lru_cache(maxsize=1)
def _model(folder, version):
    import onnxruntime as ort
    from tokenizers import Tokenizer

    root = Path(folder)
    if not root.is_absolute() or not root.is_dir():
        raise ValueError("model directory")
    tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=256)
    tokenizer.enable_padding()
    ort.disable_telemetry_events()
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    model = ort.InferenceSession(str(root / "model.onnx"), sess_options=options, providers=["CPUExecutionProvider"])
    return tokenizer, model


def _vectors(folder, texts):
    try:
        import numpy as np
        tokenizer, model = _model(folder, _model_version(folder))
        vectors = []
        for i in range(0, len(texts), 12):
            batch = tokenizer.encode_batch(texts[i:i + 12])
            inputs = {"input_ids": [v.ids for v in batch], "attention_mask": [v.attention_mask for v in batch],
                      "token_type_ids": [v.type_ids for v in batch]}
            feed = {arg.name: np.asarray(inputs[arg.name], dtype=np.int64) for arg in model.get_inputs()}
            y = model.run(None, feed)[0]
            if y.ndim == 3:
                mask = np.asarray(inputs["attention_mask"])[:, :, None]
                y = (y * mask).sum(1) / np.maximum(mask.sum(1), 1)
            if y.ndim != 2 or y.shape[0] != len(batch) or not np.isfinite(y).all():
                raise ValueError("invalid model output")
            vectors.extend(y / np.maximum(np.linalg.norm(y, axis=1, keepdims=True), 1e-9))
        return vectors
    except Exception as exc:  # не отдавать клиенту путь или тексты
        raise ValidationError("Локальная модель недоступна. Проверьте каталог, формат ONNX и зависимости.") from exc


def _semantic(query, docs):
    folder = os.getenv("MAILARCHIVER_INSIGHTS_MODEL", "")
    if not folder:
        return "tfidf", _tfidf(query, docs)
    vectors = _vectors(folder, [query, *docs])
    return "onnx", [float(v @ vectors[0]) for v in vectors[1:]]


def _deadline(date, sent, tz):
    if not date:
        return None
    try:
        if date.casefold() in ("сегодня", "завтра", "today", "tomorrow"):
            local = datetime.fromtimestamp(sent, tz)
            day = local.date() + timedelta(days=date.casefold() in ("завтра", "tomorrow"))
        else:
            day = datetime.strptime(date.replace("/", "."), "%Y-%m-%d" if "-" in date else "%d.%m.%Y").date()
        return int(datetime.combine(day + timedelta(days=1), datetime.min.time(), tz).timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def _annotate(row, text, now, tz):
    _, concepts = _terms(text)
    top = concepts.most_common(2)
    topic = top[0][0] if top and (len(top) == 1 or top[0][1] > top[1][1]) else None
    sentences = [s.strip()[:400] for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]
    promises = []
    for line in sentences:
        if not _PROMISE.search(line):
            continue
        date = _DATES.search(line)
        due = _deadline(date.group() if date else "", row["ts"], tz)
        promises.append({"text": line, "due": due, "check": bool(due and due <= now and row["state"] != "resolved")})
    positive, negative = bool(_POSITIVE.search(text)), bool(_NEGATIVE.search(text))
    reasons = [name for name, _ in top]
    urgent = bool(_URGENT.search(text))
    score = lambda line: (bool(_PROMISE.search(line)) + bool(_URGENT.search(line)) + int("?" in line)
                          + bool(_AMOUNTS.search(line)))
    excerpt = sorted(sorted(enumerate(sentences), key=lambda p: -score(p[1]))[:3])
    return {"card_id": row["card_id"], "message_id": row["id"], "account_id": row["account_id"],
            "folder": row["folder"], "ts": row["ts"], "dir": row["dir"], "subject": row["subject"],
            "body_used": bool(row["body"]), "topic": topic, "reasons": reasons, "urgent": urgent,
            "confidence": "medium" if topic and top[0][1] >= 2 else "low" if top else "unknown",
            "tone": "mixed" if negative and positive else "negative" if negative else "positive" if positive else None,
            "summary": " ".join(s for _, s in excerpt)[:500], "amounts": _AMOUNTS.findall(text)[:10],
            "dates": _DATES.findall(text)[:10], "details": _DETAILS.findall(text)[:10], "promises": promises[:10],
            "lost": bool(row["waiting_since"] and now - row["waiting_since"] >= 3 * 86400
                         and row["state"] not in ("resolved", "excluded") and not row["owner"])}


def analyze(svc, *, query="", card_id=None, account_id=None, department="", since=None, until=None,
            only="", now=None, limit=50):
    """Ограниченный корпус последних писем. Обращение администратора запускает вычисление явно."""
    if only not in ("", "lost", "urgent", "promise", "check", "negative"):
        raise ValidationError("Неизвестный отбор локального анализа.")
    if not _LOCK.acquire(blocking=False):
        raise ValidationError("Локальная модель занята. Повторите запрос позже.")
    try:
        now = int(time.time() if now is None else now)
        with_bodies = search.bodies_enabled(svc) and search.fts_available(svc.db)
        fields = "substr(f.body,1,6000)" if with_bodies else "NULL"
        joins = ("LEFT JOIN search_state s ON s.message_id=m.id AND s.stage>=1 "
                 f"LEFT JOIN {search.FTS_TABLE} f ON f.rowid=s.message_id ") if with_bodies else ""
        where, params = ["c.active=1", "c.state<>'excluded'"], []
        for col, value in (("i.card_id=?", card_id), ("c.account_id=?", account_id), ("c.department=?", department),
                           ("r.ts>=?", since), ("r.ts<?", until)):
            if value is not None and value != "":
                where.append(col)
                params.append(value)
        rows = svc.db.query(
            "SELECT c.id AS card_id,c.state,c.waiting_since,c.owner,m.id,m.account_id,m.folder,m.subject,r.dir,r.ts,"
            f"{fields} AS body FROM insight_members i JOIN insight_cards c ON c.id=i.card_id "
            "JOIN messages m ON m.id=i.message_id JOIN reply_msgs r ON r.id=m.id " + joins +
            "WHERE " + " AND ".join(where) + " ORDER BY r.ts DESC,r.id DESC LIMIT ?", (*params, _LIMIT+1))
        docs, items = [], []
        topics: Counter[str] = Counter()
        tz = svc.local_tz()
        for row in rows[:_LIMIT]:
            body = _SIGN.split(search.strip_quotes(row["body"] or ""), 1)[0]
            text = ((row["subject"] or "")[:512] + "\n" + body).strip()
            item = _annotate(row, text, now, tz)
            if row["dir"] == replies.IN:
                topics[item["topic"] or "Не определена"] += 1
            if only and not {"lost": item["lost"], "urgent": item["urgent"], "negative": item["tone"] == "negative",
                             "promise": bool(item["promises"]), "check": any(p["check"] for p in item["promises"])}[only]:
                continue
            items.append(item)
            docs.append(text)
        method = "rules"
        if query.strip() and docs:
            method, scores = _semantic(query.strip(), docs)
            for item, score in zip(items, scores):
                item["similarity"] = round(score, 4)
            items = sorted([i for i in items if i["similarity"] > (0.25 if method == "onnx" else 0)],
                           key=lambda i: -i["similarity"])
        return {"items": items[:limit], "method": method, "matched": len(items), "topics": dict(topics),
                "examined": min(_LIMIT, len(rows)), "truncated": len(rows) > _LIMIT, "limit": _LIMIT,
                "with_body": sum(bool(r["body"]) for r in rows[:_LIMIT]), "as_of": now}
    finally:
        _LOCK.release()
