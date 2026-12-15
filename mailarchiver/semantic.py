"""Постоянный поисковый индекс. Только разрешённые части FTS, цитаты всегда из текущей записи."""
from __future__ import annotations

import hmac
import heapq
import json
import math
import os
import time

from . import insight_text as local
from . import discovery, search
from .errors import ValidationError

_META = "semantic_policy_v1"
_BLOCK = 640
_STEP = 544


def enabled(svc):
    return bool(svc.cfg.get("search", "semantic") and svc.rt("search", "enabled"))


def _policy(svc):
    model = os.environ.get("MAILARCHIVER_INSIGHTS_MODEL", "")
    info = [search.bodies_enabled(svc), search.attachments_enabled(svc),
            bool(svc.rt("search", "ocr")), model, _BLOCK, _STEP, 2]
    if model:
        try:
            info.extend(local._model_version(model))
        except OSError:
            info.append("missing")
    return hmac.digest(svc.db.secret.derive("semantic-policy-v2"), json.dumps(info).encode(), "sha256").hex(), model


def synchronize(svc):
    stamp = _policy(svc)[0] if enabled(svc) else ""
    if (svc.db.get_meta(_META) or "") != stamp:
        with svc.db.transaction() as conn:
            conn.execute("DELETE FROM semantic_leases")
            conn.execute("DELETE FROM semantic_vectors")
            conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (_META, stamp))
        local._model.cache_clear()


def needs_pass(svc):
    if not enabled(svc):
        return False
    stamp, _ = _policy(svc)
    return bool(svc.db.scalar("SELECT 1 FROM search_state s LEFT JOIN semantic_vectors v ON v.message_id=s.message_id "
                              "WHERE s.stage>=0 AND (v.model IS NULL OR v.model<>?) LIMIT 1", (stamp,)))


def _parts(svc, row, model=None):
    fields = ["subject", "addrs"]
    if search.bodies_enabled(svc):
        fields.append("body")
    if search.attachments_enabled(svc) and (row["stage"] < search._OCR or svc.rt("search", "ocr")):
        fields.append("attach")
    for field in fields:
        text = row[field] or ""
        for pos, part in local.segments(text, model, _BLOCK, _BLOCK - _STEP):
            yield field, pos, part


def _vectors(texts, model):
    if model:
        return [v.tolist() for v in local._vectors(model, texts)]
    vectors = []
    for text in texts:
        terms, _ = local._terms(text)
        weights = {word: 1 + math.log(n) for word, n in terms.items()}
        norm = math.sqrt(sum(w*w for w in weights.values())) or 1
        vectors.append({k: v/norm for k, v in weights.items()})
    return vectors


def _payload(svc, row, model):
    chunks = list(_parts(svc, row, model))
    batch = []
    for i in range(0, len(chunks), 12):
        items = chunks[i:i+12]
        for (field, pos, _), vector in zip(items, _vectors([text for _, _, text in items], model)):
            batch.append([field, pos, vector])
    return svc.db.secret.encrypt(json.dumps([row["message_id"], batch], separators=(",", ":"), ensure_ascii=False))


def index(svc, *, max_seconds=60, cancelled=None, helper=False):
    if not enabled(svc) or not search.fts_available(svc.db):
        raise ValidationError("Включите search.semantic и полнотекстовый поиск в конфигурации.")
    from . import index_pool
    if not helper:
        synchronize(svc)
    stamp, model = _policy(svc)
    distributed = svc.cfg.get("search", "distributed_vectors") and svc.db.is_pg
    if helper and (not distributed or stamp != svc.db.get_meta(_META)):
        raise ValidationError("Основная служба и обработчик используют разные параметры индекса или ключи.")
    start = time.monotonic()
    done = last = 0
    db = svc.db
    owner = index_pool.token() if distributed else ""
    try:
        while time.monotonic() - start < max_seconds:
            if cancelled and cancelled():
                break
            sql = (f"SELECT s.message_id,s.stage,f.subject,f.addrs,f.body,f.attach FROM search_state s "
                   f"JOIN {search.FTS_TABLE} f ON f.rowid=s.message_id LEFT JOIN semantic_vectors v "
                   "ON v.message_id=s.message_id WHERE s.stage>=0 AND s.message_id>? "
                   "AND (v.model IS NULL OR v.model<>?) ")
            rows = index_pool.read(db, sql, (last, stamp), owner)
            if not rows:
                break
            for row in rows:
                if cancelled and cancelled():
                    return done
                last = row["message_id"]
                sealed = _payload(svc, row, model)
                vectors = (v for _, _, v in json.loads(db.secret.decrypt(sealed))[1]) if model else ()
                terms = discovery.keys(svc, (part for _, _, part in _parts(svc, row)), vectors)
                with db.transaction() as conn:
                    lock = " FOR UPDATE" if db.is_pg else ""
                    current = conn.execute("SELECT value FROM meta WHERE key=?" + lock, (_META,)).fetchone()
                    if not current or current[0] != stamp or not enabled(svc) or _policy(svc)[0] != stamp:
                        return done
                    if owner and not index_pool.finish(conn, last, owner):
                        continue
                    # Переиндексация или смена политики могли произойти во время работы модели.
                    live = conn.execute(f"SELECT s.message_id,s.stage,f.subject,f.addrs,f.body,f.attach FROM search_state s "
                                        f"JOIN {search.FTS_TABLE} f ON f.rowid=s.message_id "
                                        "WHERE s.message_id=?" + lock, (last,)).fetchone()
                    if live is None or any(live[k] != row[k] for k in row.keys()):
                        continue
                    conn.execute("INSERT INTO semantic_vectors(message_id,model,payload) VALUES(?,?,?) "
                                 "ON CONFLICT(message_id) DO UPDATE SET model=excluded.model,payload=excluded.payload",
                                 (last, stamp, sealed))
                    discovery.replace(conn, last, terms)
                    done += 1
                if time.monotonic() - start >= max_seconds:
                    break
    finally:
        if owner:
            db.execute("DELETE FROM semantic_leases WHERE owner=?", (owner,))
    return done


def status(svc):
    stamp, model = _policy(svc)
    total = svc.db.count_messages()
    active = enabled(svc)
    count = svc.db.scalar("SELECT COUNT(*) FROM semantic_vectors WHERE model=?", (stamp,)) if active else 0
    votes = svc.db.query_one("SELECT COUNT(*),COALESCE(SUM(useful),0) FROM semantic_feedback")
    return {"ratings": votes[0], "useful": votes[1], "enabled": active, "indexed": count, "total": total, "method": "ONNX" if model else "terms",
            "body": search.bodies_enabled(svc), "attachments": search.attachments_enabled(svc)}


def _score(query, doc, model):
    if model:
        if len(query) != len(doc):
            raise ValidationError("Локальная модель изменилась. Перестройте индекс.")
        return sum(a * b for a, b in zip(query, doc))
    return sum(v * doc.get(k, 0) for k, v in query.items())


def find(svc, question, *, account_id=None, after=0, limit=25, page=2000, hybrid=False):
    """Порции ограничены по памяти. Клиент объединяет лучшие результаты всех страниц."""
    if not enabled(svc) or not question.strip():
        raise ValidationError("Нужен вопрос и включённый локальный индекс.")
    stamp, model = _policy(svc)
    if svc.db.get_meta(_META) != stamp:
        raise ValidationError("Обновите индекс после изменения настроек.")
    queries = _vectors([v for _, v in local.segments(question, model)], model)
    terms = discovery.keys(svc, [question], queries) if hybrid else []
    clause = ("AND v.message_id IN (SELECT message_id FROM semantic_terms WHERE term IN ("
              + ",".join("?" * len(terms)) + ")) ") if terms else ""
    db = svc.db
    best: list[tuple[float, int, str, int]] = []
    count, more = 0, True
    while count < page:
        n = min(100, page-count)
        rows = db.query("SELECT v.message_id,v.payload FROM semantic_vectors v JOIN messages m ON m.id=v.message_id "
                        "JOIN search_state s ON s.message_id=m.id WHERE s.stage>=0 AND v.model=? AND v.message_id>? "
                        + ("AND m.account_id=? " if account_id is not None else "")
                        + clause + "ORDER BY v.message_id LIMIT ?",
                        (stamp, after, *([account_id] if account_id is not None else []), *terms, n))
        for row in rows:
            after = row["message_id"]
            count += 1
            mid, chunks = json.loads(db.secret.decrypt(row["payload"]))
            if mid != after:
                raise ValidationError("Индекс не соответствует письму. Перестройте его.")
            top = max(((max(_score(q, vector, model) for q in queries), field, offset) for field, offset, vector in chunks),
                      default=(0, "", 0))
            if top[0] > (0.25 if model else 0):
                heapq.heappush(best, (top[0], mid, top[1], top[2]))
                if len(best) > limit:
                    heapq.heappop(best)
        if len(rows) < n:
            more = False
            break
    results = []
    for score, mid, field, offset in sorted(best, reverse=True):
        record = db.query_one(f"SELECT s.stage,f.subject,f.addrs,f.body,f.attach,m.account_id,m.folder,m.internaldate "
                              f"FROM messages m JOIN {search.FTS_TABLE} f ON f.rowid=m.id "
                              "JOIN semantic_vectors v ON v.message_id=m.id JOIN search_state s ON s.message_id=m.id "
                              "WHERE m.id=? AND v.model=? AND s.stage>=0", (mid, stamp))
        if not record or (account_id and record["account_id"] != account_id):
            continue
        excerpt = next((v for key, pos, v in _parts(svc, record, model) if key == field and pos == offset), "")
        if excerpt:
            results.append(dict(message_id=mid, account_id=record["account_id"], folder=record["folder"],
                                date=record["internaldate"], subject=record["subject"], field=field, excerpt=excerpt,
                                evidence=discovery.evidence(question, excerpt), score=round(score, 6)))
    if _policy(svc)[0] != stamp or not enabled(svc):
        raise ValidationError("Политика индексирования изменилась. Повторите поиск.")
    return {"items": results, "next": after if more else None, "examined": count}
