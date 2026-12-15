"""Локальный анализ источников. Производные тексты и векторы живут только в запросе.

Базовый поиск — TF-IDF с расширением понятий. Опционально применяется
локальный энкодер предложений ONNX, без загрузки файлов или кода из сети.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from functools import lru_cache
from itertools import chain
from pathlib import Path

from . import insight_language as language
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
_DATES = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}[./]\d{4}|сегодня|завтра|today|tomorrow)\b", re.I)
_AMOUNTS = re.compile(r"(?<!\d)(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d{1,12})(?:[.,]\d{1,2})?\s*(?:₽|руб\w*|RUB|USD|EUR|€|\$)", re.I)
_DETAILS = re.compile(r"\b(?:ИНН|ОГРН|КПП|БИК|IBAN|SWIFT|р/с)\s*[:№]?\s*[a-z0-9]{6,34}\b", re.I)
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


def _normalized(counts, idf=None):
    weights = {k: (1 + math.log(n)) * (idf[k] if idf else 1) for k, n in counts.items()}
    norm = math.sqrt(sum(v * v for v in weights.values())) or 1
    return {k: v / norm for k, v in weights.items()}


def _query_vector(query, documents):
    """TF-IDF (SMART lnc.ltc). Частоты нужны лишь для слов запроса, независимо от размера истории."""
    counts = _terms(query)[0]
    frequency: Counter[str] = Counter()
    size = 0
    for terms in documents:
        frequency.update(counts.keys() & terms.keys())
        size += 1
    return _normalized(counts, {k: 1 + math.log((1 + size) / (1 + frequency[k])) for k in counts})


def _lexical_scores(vector, documents):
    return [sum(v * vector.get(k, 0) for k, v in _normalized(c).items()) for c in documents]


def _tfidf(query, docs):
    terms = [_terms(t)[0] for t in docs]
    return _lexical_scores(_query_vector(query, terms), terms)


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
    scored = []
    for idx, line in enumerate(sentences):
        action = language.commitment(line)
        if action:
            date = _DATES.search(line)
            due = _deadline(date.group() if date else "", row["ts"], tz)
            promises.append({"text": line, "due": due, "action": action,
                             "check": bool(due and due <= now and row["state"] != "resolved")})
        score = bool(action) + language.signals(line)["urgent"] + ("?" in line) + bool(_AMOUNTS.search(line))
        scored.append((-score, idx))
    reasons = [name for name, _ in top]
    excerpt = [sentences[idx] for idx in sorted(i for _, i in sorted(scored)[:3])]
    return {"card_id": row["card_id"], "message_id": row["id"], "account_id": row["account_id"],
            "folder": row["folder"], "ts": row["ts"], "dir": row["dir"], "subject": row["subject"],
            "body_used": bool(row["body"]), "topic": topic, "reasons": reasons, **language.signals(text),
            "confidence": "medium" if topic and top[0][1] >= 2 else "low" if top else "unknown",
            "summary": " ".join(excerpt)[:500], "amounts": _AMOUNTS.findall(text)[:10],
            "dates": _DATES.findall(text)[:10], "details": _DETAILS.findall(text)[:10], "promises": promises[:10],
            "lost": bool(row["waiting_since"] and now - row["waiting_since"] >= 3 * 86400
                         and row["state"] not in ("resolved", "excluded") and not row["owner"])}


def _matches(item, only):
    if only == "negative":
        return item["complaint"]
    if only == "promise":
        return bool(item["promises"])
    if only == "check":
        return any(p["check"] for p in item["promises"])
    if only == "evidence":
        return any("evidence" in p for p in item["promises"])
    return not only or item[only]


def _analysis_pages(svc, sql, params, only, now, full_history, with_bodies, stats):
    """При полном проходе карточка читается по порядку, в памяти контекст лишь одной цепочки."""
    from .insight_clients import _eligible

    stats.update(examined=0, with_body=0, topics=Counter(), truncated=False)
    tz = svc.local_tz()
    accept = _eligible(svc)
    context = language.FollowUps()
    previous = None
    cursor: tuple = ()
    while True:
        condition = " AND (i.card_id,r.ts,r.id)<(?,?,?)" if cursor else ""
        order = " ORDER BY i.card_id DESC,r.ts DESC,r.id DESC" if full_history else " ORDER BY r.ts DESC,r.id DESC"
        rows = svc.db.query(sql + condition + order + " LIMIT ?", (*params, *cursor, _LIMIT+1))
        # Сортируем только ключи, текст загружаем отдельно после фильтрации адресов.
        selected = [r for r in rows[:_LIMIT] if accept(r["peer"])]
        sources = _sources(svc, [r["id"] for r in selected], with_bodies)
        batch = []
        for selected_row in selected:
            source = sources.get(selected_row["id"])
            if source is None:
                continue
            row = {**dict(selected_row), **source}
            if full_history and previous != row["card_id"]:
                context = language.FollowUps()
                previous = row["card_id"]
            text, _ = language.message_text(row["subject"], row["body"])
            item = _annotate(row, text, now, tz)
            context.inspect(row, text, item["promises"])
            if row["review"] not in (None, "pending"):
                for promise in item["promises"]:
                    promise["check"] = False
            stats["examined"] += 1
            stats["with_body"] += bool(row["body"])
            if row["dir"] == replies.IN:
                stats["topics"][item["topic"] or "Не определена"] += 1
            if _matches(item, only):
                batch.append((row, item, text))
        if batch:
            yield batch
        if not full_history or len(rows) <= _LIMIT:
            stats["truncated"] = len(rows) > _LIMIT
            return
        last = rows[_LIMIT-1]
        cursor = (last["card_id"], last["ts"], last["id"])


def analyze(svc, *, query="", card_id=None, account_id=None, department="", since=None, until=None,
            only="", now=None, limit=50, full_history=False):
    """По запросу администратора. Полный проход требует явного выбора в интерфейсе."""
    if only not in ("", "lost", "urgent", "promise", "check", "negative", "unresolved", "leaving", "evidence"):
        raise ValidationError("Неизвестный отбор локального анализа.")
    if not _LOCK.acquire(blocking=False):
        raise ValidationError("Локальная модель занята. Повторите запрос позже.")
    try:
        now = int(time.time() if now is None else now)
        with_bodies = _can_read(svc)
        where, params = ["c.active=1", "c.state<>'excluded'", "r.ts<=?", "r.kind=0",
                         "NOT EXISTS (SELECT 1 FROM reply_retry x WHERE x.message_id=r.id)"], [now]
        for col, value in (("i.card_id=?", card_id), ("c.account_id=?", account_id), ("c.department=?", department),
                           ("r.ts>=?", since), ("r.ts<?", until)):
            if value is not None and value != "":
                where.append(col)
                params.append(value)
        sql = ("SELECT c.id AS card_id,c.revision,c.state,c.waiting_since,c.owner,r.id,r.dir,r.ts,r.peer,"
               "p.status AS review FROM insight_members i JOIN insight_cards c ON c.id=i.card_id "
               "JOIN reply_msgs r ON r.id=i.message_id "
               "LEFT JOIN insight_reviews p ON p.message_id=r.id AND p.signal='promise' " +
               "WHERE " + " AND ".join(where))
        stats: dict = {}

        def pages():
            return _analysis_pages(svc, sql, params, only, now, full_history, with_bodies, stats)

        method, top, matched, _, _ = _rank_pages(query.strip(), pages, limit, analysis=True)
        _confirm_sources(svc, [row for row, _, _ in top], with_bodies, analysis=True)
        items = []
        for _, score, item in top:
            if method != "rules":
                item["similarity"] = round(score, 4)
            items.append(item)
        return {**stats, "items": items, "method": method, "matched": matched, "full_history": full_history,
                "limit": None if full_history else _LIMIT, "as_of": now}
    finally:
        _LOCK.release()


def _can_read(svc):
    return bool(svc.rt("search", "enabled")) and search.bodies_enabled(svc) and search.fts_available(svc.db)


def _confirm_sources(svc, snapshot, read, *, analysis=False):
    """Пока работала модель, письмо могли удалить, карточку изменить или собеседника исключить."""
    from .insight_clients import _eligible

    if read and not _can_read(svc):
        raise ValidationError("Политика чтения текстов изменилась. Повторите расчёт.")
    if not snapshot:
        return
    allowed = _eligible(svc)
    if any(not allowed(row["peer"]) for row in snapshot):
        raise ValidationError("Исключения изменились. Повторите расчёт.")
    expected = {row["id"]: (row["card_id"] if analysis else row["id"], row["revision"], row["peer"])
                for row in snapshot}
    current = {r[0]: (r[1], r[2], r[3]) for r in svc.db.query(
        "SELECT i.message_id,i.card_id,c.revision,r.peer FROM insight_members i "
        "JOIN insight_cards c ON c.id=i.card_id JOIN reply_msgs r ON r.id=i.message_id "
        "WHERE c.active=1 AND c.state<>'excluded' AND r.kind=0 "
        "AND NOT EXISTS (SELECT 1 FROM reply_retry x WHERE x.message_id=r.id) "
        "AND i.message_id IN (" + ",".join("?" * len(expected)) + ")", tuple(expected))}
    if current != expected:
        raise ValidationError("Обращения или условия доступа изменились. Повторите поиск.")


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
        _, body = language.message_text("", row["body"])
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


def _resolution_pages(svc, sql, args, eligible, read):
    """Не использовать OFFSET. Проверка доступности выполняется для каждой страницы."""
    cursor: tuple = ()
    while True:
        condition = " WHERE (d.closed_at,d.id)<(?,?)" if cursor else ""
        rows = svc.db.query("SELECT * FROM (" + sql + ") d" + condition +
                            " ORDER BY d.closed_at DESC,d.id DESC LIMIT ?", (*args, *cursor, _LIMIT))
        candidates = [r for r in rows if eligible(r["peer"])]
        sources = _sources(svc, [r["id"] for r in candidates], read)
        batch = []
        for row in candidates:
            question = sources.get(row["id"])
            if question and (doc := _document(question)):
                batch.append((row, question, doc))
        if batch:
            yield batch
        if len(rows) < _LIMIT:
            return
        cursor = (rows[-1]["closed_at"], rows[-1]["id"])


def _rank_pages(query, pages, limit, *, analysis=False):
    """Память ограничена страницами и лучшими совпадениями. TF-IDF одинаков для всех страниц."""
    if not query and not analysis:
        return "rules", [], 0, 0, 0
    iterator = pages()
    first = next(iterator, None)
    if not first:
        return "rules", [], 0, 0, 0
    second = next(iterator, None)
    batches = chain((first, second), iterator) if second else (first,)
    vector = None
    before, after = hashlib.sha256(), hashlib.sha256()

    def fingerprint(digest, row, text):
        digest.update(f'{row["id"]}:{row["revision"]}:{len(text)}:'.encode())
        digest.update(text.encode("utf-8"))

    if query and second and not os.getenv("MAILARCHIVER_INSIGHTS_MODEL"):
        def documents(source):
            for batch in source:
                for row, _, text in batch:
                    fingerprint(before, row, text)
                    yield _terms(text)[0]
        vector = _query_vector(query, documents(batches))
        batches = pages()
    examined = with_body = matched = 0
    top: list[tuple] = []
    method = "tfidf"
    for batch in batches:
        docs = [doc for _, _, doc in batch]
        examined += len(batch)
        if not analysis:
            with_body += sum(bool(q["body"]) for _, q, _ in batch)
        if not query:
            method, scores = "rules", [1.0] * len(docs)
        elif vector is None:
            method, scores = _semantic(query, docs)
        else:
            for row, _, doc in batch:
                fingerprint(after, row, doc)
            scores = _lexical_scores(vector, (_terms(t)[0] for t in docs))
        hits = [(r, score, q) for (r, q, _), score in zip(batch, scores)
                if score > (0.25 if method == "onnx" else 0)]
        matched += len(hits)
        date_key = "ts" if analysis else "closed_at"
        top = sorted(top + hits, key=lambda hit: (-hit[1], -hit[0][date_key], -hit[0]["id"]))[:limit]
    if vector is not None and before.digest() != after.digest():
        raise ValidationError("Во время поиска изменились решённые обращения. Повторите поиск.")
    return method, top, matched, examined, with_body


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
        read = bool(with_text and _can_read(svc))
        question = _sources(svc, [card_id], read).get(card_id)
        if question is None:
            raise ValidationError("Исходное письмо недоступно. Обновите индекс.")
        query = _document(question)

        def pages():
            return _resolution_pages(svc, sql, args, eligible, read)

        method, top, matched, examined, with_body = _rank_pages(query, pages, limit)
        answers = _sources(svc, [r["answer_id"] for r, _, _ in top if r["answer_id"]], read)
        items, terms = [], _terms(query)
        for r, score, candidate in top:
            words, topics = _explain(terms, _document(candidate))
            answer = answers.get(r["answer_id"])
            if require_reply and not answer:
                continue
            items.append({"card_id": r["id"], "department": r["department"], "closed_at": r["closed_at"],
                          "similarity": round(score, 4), "words": words, "topics": topics,
                          "question": _link(candidate), "answer": _link(answer) if answer else None})
        _confirm_sources(svc, [source] + [r for r, _, _ in top], read)
        return {"items": items, "matched": matched, "examined": examined, "truncated": False,
                "source": _link(question), "method": method, "with_text": read, "with_body": with_body}
    finally:
        _LOCK.release()
