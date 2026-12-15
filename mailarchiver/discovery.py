"""Отбор кандидатов без открытых слов. Подсказки строятся из возвращённых цитат."""
from __future__ import annotations

import hmac
import re
from collections import Counter

from . import insight_language as language
from . import insight_text as local
from .errors import ValidationError

_REF = re.compile(r"\b(сч[её]т|заказ|договор|invoice|order|contract)\s*(?:№|#|no\.?)?\s*"
                  r"([0-9][0-9a-zа-я/-]{0,35})\b", re.I)
_STATE = re.compile(r"\b(не\s+оплачен[аоы]?|оплачен[аоы]?|not paid|unpaid|paid)\b", re.I)


def _digest(key, term):
    return hmac.digest(key, term.encode(), "sha256")[:16].hex()


def bands(vector):
    """8 групп знаков координат. Совпадение полосы — только повод сравнить точные векторы."""
    if not vector or isinstance(vector, dict) or not any(vector):
        return
    for i in range(8):
        bits = sum((vector[(i + j * 17) % len(vector)] > 0) << j for j in range(8))
        yield f"band:{i}:{bits}"


def keys(svc, texts, vectors):
    words: Counter[str] = Counter()
    for text in texts:
        words.update(local._terms(text)[0])
    buckets = Counter(b for v in vectors for b in bands(v))
    key = svc.db.secret.derive("semantic-terms-v1")
    return [_digest(key, term) for counts, n in ((words, 80), (buckets, 48)) for term, _ in counts.most_common(n)]


def replace(conn, mid, terms):
    conn.execute("DELETE FROM semantic_terms WHERE message_id=?", (mid,))
    if terms:
        conn.executemany("INSERT INTO semantic_terms(term,message_id) VALUES(?,?)", [(k, mid) for k in terms])


def feedback(svc, actor, question, mid, useful, stamp):
    if not question.strip():
        raise ValidationError("Нужен текст запроса.")
    digest = _digest(svc.db.secret.derive("semantic-ratings-v1"), question.casefold().strip())
    result = svc.db.execute("INSERT INTO semantic_feedback(message_id,question,actor,useful) "
                            "SELECT message_id,?,?,? FROM semantic_vectors WHERE message_id=? AND model=? "
                            "ON CONFLICT(message_id,question,actor) DO UPDATE SET useful=excluded.useful",
                            (digest, actor, int(useful), mid, stamp))
    if not result.rowcount:
        raise ValidationError("Результат устарел. Повторите поиск.")
    svc.db.add_audit(actor, "semantic_feedback", f"#{mid} {int(useful)}")


def evidence(question, text):
    """Дословный отрывок, допускающий проверку человеком. Точные суммы и даты без пересчёта."""
    terms = local._terms(question)[0]
    lines = [line.strip() for line in re.split(r"(?<=[.!?])\s+|\n+", text) if line.strip()]
    def weight(line):
        match = sum((local._terms(line)[0] & terms).values())
        return match, bool(language.commitment(line)) + sum(bool(r.search(line)) for r in (local._AMOUNTS, local._DATES, _STATE))
    quote = max(lines, key=weight, default="")
    topics = local._terms(text)[1]
    refs = _REF.findall(quote)
    states = set("open" if s.casefold().startswith(("не", "not", "un")) else "paid" for s in _STATE.findall(quote))
    return dict(quote=quote, dates=local._DATES.findall(quote)[:5], amounts=local._AMOUNTS.findall(quote)[:5],
                commitment=bool(language.commitment(quote)), topics=[k for k, _ in topics.most_common(2)],
                ref=" ".join(refs[0]).casefold().replace("ё", "е") if len(refs) == 1 else "",
                state=next(iter(states)) if len(states) == 1 else "")
