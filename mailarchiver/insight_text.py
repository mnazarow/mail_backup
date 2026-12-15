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
def _reader(folder, version):
    from tokenizers import Tokenizer
    tokenizer = Tokenizer.from_file(str(Path(folder) / "tokenizer.json"))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    return tokenizer


def segments(text, folder, size=640, overlap=96):
    """Координаты в исходной строке. Учитывать спецтокены и повторную токенизацию среза."""
    try:
        reader = _reader(folder, _model_version(folder)) if folder else None
        start = 0
        while start < len(text):
            part = text[start:start + size]
            if reader:
                while len((tokens := reader.encode(part)).ids) > 256:
                    end = max((b for a, b in tokens.offsets[:240] if b > a), default=0)
                    if not 0 < end < len(part):
                        end = len(part) // 2
                    if not end:
                        raise ValueError("one character exceeds model window")
                    part = part[:end]
            yield start, part
            if start + len(part) == len(text):
                break
            start += len(part) - min(overlap, len(part) // 3)
    except Exception as exc:
        raise ValidationError("Локальная модель недоступна. Проверьте каталог, формат ONNX и зависимости.") from exc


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
    questions = _vectors(folder, [part for _, part in segments(query, folder)] or [""])
    spans = [(i, part) for i, doc in enumerate(docs) for _, part in segments(doc, folder)]
    scores = [-1.0 if doc else 0.0 for doc in docs]
    for offset in range(0, len(spans), 48):
        batch = spans[offset:offset + 48]
        for (i, _), v in zip(batch, _vectors(folder, [part for _, part in batch])):
            scores[i] = max(scores[i], max(float(v @ q) for q in questions))
    return "onnx", scores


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
        with_bodies = _can_read(svc)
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
        if with_bodies and not _can_read(svc):
            raise ValidationError("Политика чтения текстов изменилась. Повторите расчёт.")
        return {"items": items[:limit], "method": method, "matched": len(items), "topics": dict(topics),
                "examined": min(_LIMIT, len(rows)), "truncated": len(rows) > _LIMIT, "limit": _LIMIT,
                "with_body": sum(bool(r["body"]) for r in rows[:_LIMIT]), "as_of": now}
    finally:
        _LOCK.release()


def _can_read(svc):
    return bool(svc.rt("search", "enabled")) and search.bodies_enabled(svc) and search.fts_available(svc.db)


def _sources(svc, ids, read):
    """Только отобранные письма, без вложений и сырого MIME."""
    ids = sorted(set(ids))
    if not ids:
        return {}
    if read and not _can_read(svc):
        raise ValidationError("Политика чтения текстов изменилась. Повторите расчёт.")
    field = "substr(f.body,1,6000)" if read else "NULL"
    joins = (f"LEFT JOIN search_state s ON s.message_id=m.id AND s.stage>={search._BODY} "
             f"LEFT JOIN {search.FTS_TABLE} f ON f.rowid=s.message_id ") if read else ""
    rows = svc.db.query("SELECT m.id AS message_id,m.account_id,m.folder,m.subject,r.ts," + field +
                        " AS body FROM messages m JOIN reply_msgs r ON r.id=m.id " + joins +
                        "WHERE m.id IN (" + ",".join("?" * len(ids)) + ") "
                        "AND NOT EXISTS (SELECT 1 FROM reply_retry x WHERE x.message_id=m.id)", ids)
    result = {}
    for row in rows:
        body = _SIGN.split(search.strip_quotes(row["body"] or ""), 1)[0].strip()
        info = {k: row[k] for k in ("message_id", "account_id", "folder", "ts")}
        result[row["message_id"]] = dict(info, subject=(row["subject"] or "")[:512], body=body)
    return result


def _document(source):
    return (source["subject"] + "\n" + source["body"]).strip()


def _link(source):
    return {**{k: v for k, v in source.items() if k != "body"}, "excerpt": source["body"][:300]}


def _explain(query, document):
    terms, concepts = _terms(document)
    common = query[0] & terms
    words: dict[str, str] = {}
    for word in _WORD.findall(search.normalize(document).casefold()):
        if word[:6] in common and word.isalpha():
            words.setdefault(word[:6], word)
    shared = [words[k] for k, _ in common.most_common() if k in words]
    return shared[:6], [name for name, _ in (query[1] & concepts).most_common(4)]


def similar(svc, *, card_id, account_id=None, department="", since=None, until=None, with_text=False,
            require_reply=False, limit=5, now=None):
    """Сравнение первых входящих вопросов. Последний ответ до решения служит отдельным источником."""
    from .insight_clients import _eligible

    if not 1 <= limit <= 20 or (since is not None and until is not None and since >= until):
        raise ValidationError("Проверьте период и число похожих обращений.")
    if not _LOCK.acquire(blocking=False):
        raise ValidationError("Локальная модель занята. Повторите запрос позже.")
    try:
        now = int(time.time() if now is None else now)
        eligible = _eligible(svc)
        base = (" FROM insight_cards c JOIN insight_members i ON i.card_id=c.id AND i.message_id=c.id "
                "JOIN reply_msgs r ON r.id=c.id WHERE c.active=1 AND r.dir=1 AND r.kind=0 "
                "AND NOT EXISTS (SELECT 1 FROM reply_retry x WHERE x.message_id=r.id) ")
        source = svc.db.query_one("SELECT c.id,c.revision,r.peer" + base +
                                  "AND c.id=? AND c.state<>'excluded' AND r.ts<=?", (card_id, now))
        if not source or not eligible(source["peer"]):
            raise ValidationError("Обращение недоступно. Проверьте индекс и исключения.")
        sql = ("SELECT c.id,c.revision,c.department,c.closed_at,r.peer,"
               "(SELECT y.id FROM insight_members n JOIN reply_msgs y ON y.id=n.message_id "
               "WHERE n.card_id=c.id AND y.dir=2 AND y.kind=0 AND y.ts<=c.closed_at AND y.peer=r.peer "
               "AND NOT EXISTS (SELECT 1 FROM reply_retry f WHERE f.message_id=y.id) "
               "ORDER BY y.ts DESC,y.id DESC LIMIT 1) AS answer_id" + base +
               "AND c.state='resolved' AND c.id<>? AND c.closed_at<?")
        args = [card_id, min(now+1, until) if until is not None else now+1]
        for col, val in (("c.closed_at>=?", since), ("c.account_id=?", account_id), ("c.department=?", department)):
            if val is not None and val != "":
                sql += " AND " + col
                args.append(val)
        if require_reply:
            sql = "SELECT * FROM (" + sql + ") c WHERE c.answer_id IS NOT NULL"
        rows = svc.db.query(sql + " ORDER BY c.closed_at DESC,c.id DESC LIMIT ?", (*args, _LIMIT+1))
        candidates = [r for r in rows[:_LIMIT] if eligible(r["peer"])]
        read = bool(with_text and _can_read(svc))
        questions = _sources(svc, [card_id] + [r["id"] for r in candidates], read)
        if card_id not in questions:
            raise ValidationError("Исходное письмо недоступно. Обновите индекс.")
        query = _document(questions[card_id])
        candidates = [r for r in candidates if r["id"] in questions and _document(questions[r["id"]])]
        docs = [_document(questions[r["id"]]) for r in candidates]
        method, scores = _semantic(query, docs) if docs and query else ("rules", [])
        hits = [(r, score, doc) for r, score, doc in zip(candidates, scores, docs)
                if score > (0.25 if method == "onnx" else 0)]
        top = sorted(hits, key=lambda item: -item[1])[:limit]
        answers = _sources(svc, [r["answer_id"] for r, _, _ in top if r["answer_id"]], read)
        items, terms = [], _terms(query)
        for r, score, doc in top:
            words, topics = _explain(terms, doc)
            answer = answers.get(r["answer_id"])
            if require_reply and not answer:
                continue
            items.append({"card_id": r["id"], "department": r["department"], "closed_at": r["closed_at"],
                          "similarity": round(score, 4), "words": words, "topics": topics,
                          "question": _link(questions[r["id"]]), "answer": _link(answer) if answer else None})
        # Пока выполнялась модель, карточку могли открыть заново, исключить или удалить.
        snapshot = [source] + [r for r, _, _ in top]
        revisions = {r[0]: r[1] for r in svc.db.query(
            "SELECT id,revision FROM insight_cards WHERE active=1 AND id IN (" + ",".join("?" * len(snapshot))
            + ")", [r["id"] for r in snapshot])}
        allowed = _eligible(svc)
        if ((read and not _can_read(svc)) or any(revisions.get(r["id"]) != r["revision"]
                                                or not allowed(r["peer"]) for r in snapshot)):
            raise ValidationError("Обращения или условия доступа изменились. Повторите поиск.")
        return {"items": items, "matched": len(hits), "examined": len(docs), "truncated": len(rows) > _LIMIT,
                "source": _link(questions[card_id]), "method": method, "with_text": read,
                "with_body": sum(bool(questions[r["id"]]["body"]) for r in candidates)}
    finally:
        _LOCK.release()
