"""
Поиск по письмам архива: тема, отправитель и получатели, имена вложений и
текст письма — во всех ящиках или в одном.

Индекс — полнотекстовая таблица SQLite FTS5 ``mail_fts`` (rowid = id письма в
``messages``). Новые письма индексируются фоновым заданием «Индексация поиска»
(планировщик запускает его, когда появились непроиндексированные письма);
удалённые из архива письма удаляются из индекса триггером. Первое
индексирование большого архива идёт долго (читается каждое письмо) — поиск
работает сразу, по уже проиндексированной части.

Текст письма в индексе хранится открытым — поэтому при включённом шифровании
копии текст НЕ индексируется (если явно не разрешено настройкой): иначе база
раскрывала бы то, что шифрование должно прятать. Тема и адреса и так лежат в
базе открыто (в индексе писем).

Если SQLite собран без FTS5, поиск работает «по-простому»: по теме и
отправителю из индекса писем (медленнее, без текста писем).

На PostgreSQL (1.24.0) индекс — обычная таблица ``mail_fts`` с полем ``tsv``
(tsvector, индекс GIN). Слова для неё выделяются здесь же, тем же правилом, что и
слова запроса (буквы и цифры, без учёта регистра, «ё» = «е», без надстрочных
знаков у латиницы), — результат не зависит от настроек языка сервера базы. Поля
различаются весами: A — тема, B — адреса, C — вложения, D — текст.
"""
from __future__ import annotations

import html as html_mod
import re
import time
import unicodedata
from email.errors import UndecodableBytesDefect
from email.utils import getaddresses
from typing import Dict, Iterable, List, Optional, Tuple

from .logging_setup import get_logger
from .util import decode_mime_header

log = get_logger("search")

FTS_TABLE = "mail_fts"
_META_WATERMARK = "search_last_id"
#: «Поколение» индекса: перестройка его меняет, и проход, начатый до неё, не
#: запишет свою порцию поверх очищенного индекса.
_META_GEN = "search_gen"
_REFRESH = "search_refresh_from"
_REFRESH_END = "search_refresh_end"
_CUT_BODY, _CUT_ATTACH, _CUT_ADDRESS, _CUT_SUBJECT = 1, 2, 4, 8
# В старых строках известны только младшие четыре бита. Отметка формата
# позволяет не переписывать весь search_state в транзакции запуска службы.
_CHECKED_SQLITE, _CHECKED_PG = 16, 32
_COVERAGE_VERSION = "search_coverage_version"
_META_BODIES = "search_body_policy"
# Значение stage у письма: -2 ещё не читали, -1 ошибка (повтор в следующем проходе),
# 0 заголовки, 1 текст письма, 2 также вложения, 3 вложения с OCR.
_NEW, _FAILED, _HEADERS, _BODY, _ATTACH, _OCR = range(-2, 4)
# Одна попытка за проход очереди. После двух повторов остаётся ручная переиндексация.
_OCR_ATTEMPTS = 3
#: Сколько писем индексировать за один проход (одна транзакция).
BATCH = 200
#: Сколько закодированного тела письма читать ради текста (дальше — не нужно).
TEXT_CAP_BYTES = 256 * 1024
#: Поле «кому/копия» в индексе ограничено: рассылки на тысячи адресов раздували бы индекс.
ADDRS_CAP = 4000
#: Сколько результатов отдавать за раз.
PAGE = 50

_FIELD_ALIASES = {
    "тема": "subject", "subject": "subject",
    "от": "addrs", "from": "addrs", "кому": "addrs", "to": "addrs", "адрес": "addrs",
    "вложение": "attach", "attach": "attach", "файл": "attach",
    "текст": "body", "body": "body",
}
_WORD_RE = re.compile(r"\w+", re.UNICODE)
_QUOTE_LINE_RE = re.compile(r"^\s*>")
_REPLY_MARKERS = re.compile(
    r"^(?:-{2,}\s*(?:original message|исходное сообщение|пересылаемое сообщение|forwarded message)\s*-{2,}"
    r"|.{0,200}\b(?:wrote|написал(?:\(а\))?|пишет)\s*:\s*$)", re.IGNORECASE)
_HEADER_BLOCK_RE = re.compile(r"^(?:от|from)\s*:.*$", re.IGNORECASE)
_HEADER_FOLLOW_RE = re.compile(r"^(?:отправлено|дата|sent|date)\s*:", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]*>")
_DROP_BLOCKS_RE = re.compile(r"<(script|style|head)[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_BREAK_RE = re.compile(r"<\s*(?:br|/p|/div|/tr|/li|/h\d)\s*/?\s*>", re.IGNORECASE)


# ---------------------------------------------------------------------------
#  Схема
# ---------------------------------------------------------------------------
def is_pg(conn_or_db) -> bool:
    return getattr(conn_or_db, "dialect", "sqlite") == "postgresql"


#: Поля индекса и их веса в tsvector PostgreSQL.
_FIELDS = ("subject", "addrs", "attach", "body")
_WEIGHTS = {"subject": "A", "addrs": "B", "attach": "C", "body": "D"}
_CUT_WEIGHT = {"A": _CUT_SUBJECT, "B": _CUT_ADDRESS, "C": _CUT_ATTACH, "D": _CUT_BODY}
#: Наибольшая позиция слова в tsvector PostgreSQL.
_PG_MAX_POS = 16383


_SEED_BATCH = 50_000


def _seed_state(conn, incremental: bool) -> None:
    """Заполнить состояния старого архива, сохранив уже проиндексированные строки."""
    if not incremental:
        conn.execute("INSERT INTO search_state(message_id) SELECT id FROM messages WHERE 1=1 "
                     "ON CONFLICT(message_id) DO NOTHING")
        return
    # SQLite. До первого commit уже создан триггер новых писем. Граница и
    # вставка фиксируются одновременно, после обрыва продолжаем со следующего id.
    row = conn.execute("SELECT value FROM meta WHERE key='search_seed_after'").fetchone()
    after = int(row[0]) if row else None
    while True:
        clause, args = ("id > ?", (after,)) if after is not None else ("1=1", ())
        end = conn.execute(f"SELECT MAX(id) FROM (SELECT id FROM messages WHERE {clause} "
                           "ORDER BY id LIMIT ?)", (*args, _SEED_BATCH)).fetchone()[0]
        if end is None:
            break
        conn.execute(f"INSERT INTO search_state(message_id) SELECT id FROM messages WHERE {clause} AND id <= ? "
                     "ON CONFLICT(message_id) DO NOTHING", (*args, end))
        conn.execute("INSERT INTO meta(key,value) VALUES('search_seed_after',?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(end),))
        conn.commit()
        after = end
    conn.execute("DELETE FROM meta WHERE key='search_seed_after'")


def ensure_schema(conn, *, partition_terms=False) -> bool:
    """Создать таблицу FTS5 и триггер удаления. False — FTS5 в этой сборке SQLite нет."""
    incremental = not is_pg(conn) and not conn.in_transaction
    # Состояние относится к конкретному письму. Порядок фиксации транзакций в
    # PostgreSQL может отличаться от порядка id, а чтение файла может не удаться.
    conn.execute("CREATE TABLE IF NOT EXISTS semantic_vectors (message_id INTEGER PRIMARY KEY "
                 "REFERENCES messages(id) ON DELETE CASCADE, model TEXT NOT NULL, payload TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS semantic_leases (message_id INTEGER PRIMARY KEY "
                 "REFERENCES messages(id) ON DELETE CASCADE, owner TEXT NOT NULL, expires INTEGER NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sem_expires ON semantic_leases(expires)")
    if partition_terms and is_pg(conn):
        from .index_pool import partitions
        partitions(conn)
    else:
        conn.execute("CREATE TABLE IF NOT EXISTS semantic_terms (term TEXT NOT NULL, message_id INTEGER NOT NULL "
                     "REFERENCES semantic_vectors(message_id) ON DELETE CASCADE, PRIMARY KEY(term,message_id))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sem_terms_msg ON semantic_terms(message_id)")
    conn.execute("CREATE TABLE IF NOT EXISTS semantic_feedback (message_id INTEGER NOT NULL "
                 "REFERENCES semantic_vectors(message_id) ON DELETE CASCADE, question TEXT NOT NULL, "
                 "actor TEXT NOT NULL, useful INTEGER NOT NULL, PRIMARY KEY(message_id,question,actor))")
    conn.execute("CREATE TABLE IF NOT EXISTS search_state (message_id INTEGER PRIMARY KEY "
                 "REFERENCES messages(id) ON DELETE CASCADE, stage INTEGER NOT NULL DEFAULT -2, "
                 "sender TEXT NOT NULL DEFAULT '', recipients TEXT NOT NULL DEFAULT '', "
                 "incomplete INTEGER NOT NULL DEFAULT 15)")
    if "incomplete" not in {r[1] for r in conn.execute("PRAGMA table_info(search_state)").fetchall()}:
        # Старый индекс не различал усечение и полное чтение. Сохраняем его для поиска.
        conn.execute("ALTER TABLE search_state ADD COLUMN incomplete INTEGER NOT NULL DEFAULT 15")
    coverage = str(_CHECKED_PG if is_pg(conn) else _CHECKED_SQLITE)
    old = conn.execute("SELECT value FROM meta WHERE key=?", (_COVERAGE_VERSION,)).fetchone()
    if not old or old[0] != coverage:
        # В том числе при переносе SQLite → PostgreSQL, где позиции слов ограничены.
        _refresh(conn)
        conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (_COVERAGE_VERSION, coverage))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_search_pending ON search_state(message_id) WHERE stage < 0")
    # Только письма с таймаутом. По-прежнему можно искать по уже прочитанным частям письма.
    conn.execute("CREATE TABLE IF NOT EXISTS search_ocr_retry (message_id INTEGER PRIMARY KEY "
                 "REFERENCES messages(id) ON DELETE CASCADE, attempts INTEGER NOT NULL)")
    conn.execute("CREATE TRIGGER IF NOT EXISTS messages_search_ai AFTER INSERT ON messages BEGIN "
                 "INSERT INTO search_state(message_id) VALUES (new.id); END")
    if not conn.execute("SELECT 1 FROM meta WHERE key='search_state_version'").fetchone():
        # Прежняя верхняя отметка не отличала прочитанные письма от ошибок.
        _seed_state(conn, incremental)
        conn.execute("INSERT INTO meta(key,value) VALUES('search_state_version','1') ON CONFLICT(key) DO NOTHING")
    conn.execute("INSERT INTO meta(key,value) VALUES('search_gen','0') ON CONFLICT(key) DO NOTHING")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_search_date ON messages(internaldate, id)")
    if is_pg(conn):
        conn.execute(f"CREATE TABLE IF NOT EXISTS {FTS_TABLE} (rowid BIGINT PRIMARY KEY, subject TEXT, addrs TEXT, "
                     "attach TEXT, body TEXT, tsv TSVECTOR)")
        conn.execute(f"CREATE INDEX IF NOT EXISTS {FTS_TABLE}_tsv ON {FTS_TABLE} USING GIN (tsv)")
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN "
                     f"DELETE FROM {FTS_TABLE} WHERE rowid = old.id; END")
        return True
    try:
        conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE} USING fts5("
                     "subject, addrs, attach, body, tokenize='unicode61 remove_diacritics 2')")
    except Exception as exc:  # noqa: BLE001 - sqlite3.OperationalError: no such module: fts5
        log.warning("Полнотекстовый поиск недоступен (SQLite без FTS5): %s. Поиск будет только по теме "
                    "и отправителю.", exc)
        return False
    conn.execute(f"CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN "
                 f"DELETE FROM {FTS_TABLE} WHERE rowid = old.id; END")
    return True


def fts_available(db) -> bool:
    return bool(db.scalar("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (FTS_TABLE,)))


# ---------------------------------------------------------------------------
#  Извлечение текста
# ---------------------------------------------------------------------------
def normalize(text: str) -> str:
    """Ё → Е: иначе «счет» не находил «счёт» (токенизатор SQLite ё не сводит)."""
    return (text or "").replace("ё", "е").replace("Ё", "Е")


def html_to_text(value: str) -> str:
    value = _DROP_BLOCKS_RE.sub(" ", value or "")
    value = _BREAK_RE.sub("\n", value)
    value = _TAG_RE.sub(" ", value)
    return html_mod.unescape(value)


def strip_quotes(text: str) -> str:
    """Убрать цитаты предыдущих писем: в переписке они повторяются десятки раз
    и раздували бы индекс, ничего не добавляя к поиску."""
    out: List[str] = []
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        if _QUOTE_LINE_RE.match(line):
            continue
        stripped = line.strip()
        if _REPLY_MARKERS.match(stripped):
            break
        if _HEADER_BLOCK_RE.match(stripped) and any(_HEADER_FOLLOW_RE.match(n.strip())
                                                    for n in lines[i + 1:i + 4]):
            break                              # блок «От: … Отправлено: … Тема: …» (Outlook)
        out.append(line)
    return "\n".join(out)


def _addresses(*values: str) -> str:
    parts: List[str] = []
    try:
        pairs = getaddresses([decode_mime_header(v) for v in values if v])
    except Exception:  # noqa: BLE001
        pairs = []
    for name, addr in pairs:
        if name:
            parts.append(name)
        if addr:
            parts.append(addr)
    return " ".join(parts)[:ADDRS_CAP]


def extract(open_fn, *, with_body: bool, body_cap_chars: int) -> Dict[str, str]:
    """Поля для индекса из файла письма (потоковым разбором — крупные письма не читаются в память)."""
    from . import mimestream
    from .mailview import _is_attachment, decode_text_bytes
    with open_fn() as fh:
        res = mimestream.summarize(fh, _is_attachment, TEXT_CAP_BYTES if with_body else 0)
    top = res["headers"]

    incomplete = 0
    def hdr(name):
        nonlocal incomplete
        try:
            values = top.get_all(name, ()) if top is not None else ()
            value = values[0] if values else None
            # email помечает и корректный UTF-8 без MIME-кодирования. Если
            # символы действительно потеряны, при декодировании появится U+FFFD.
            if (len(values) > 1 or "\ufffd" in str(value)
                    or any(not isinstance(err, UndecodableBytesDefect) for err in getattr(value, "defects", ()))):
                incomplete |= _CUT_SUBJECT if name == "Subject" else _CUT_ADDRESS
            return str(value) if value is not None else ""
        except Exception:  # noqa: BLE001
            incomplete |= _CUT_SUBJECT if name == "Subject" else _CUT_ADDRESS
            return ""
    sender, to, cc, reply = (hdr(name) for name in ("From", "To", "Cc", "Reply-To"))
    fields = {"subject": decode_mime_header(hdr("Subject")),
              "addrs": _addresses(sender, to, cc, reply),
              "sender": _addresses(sender),
              "recipients": _addresses(to, cc),
              "attach": " ".join(decode_mime_header(a.get("filename") or "") for a in res["attachments"])[:2000],
              "body": ""}
    if top is None or bool(getattr(top, "defects", ())) or res.get("headers_incomplete"):
        incomplete |= _CUT_SUBJECT | _CUT_ADDRESS | _CUT_BODY | _CUT_ATTACH
    if res.get("parts_incomplete"):
        incomplete |= _CUT_BODY | _CUT_ATTACH
    if (sender and not fields["sender"]) or ((to or cc) and not fields["recipients"]):
        incomplete |= _CUT_ADDRESS
    if any(len(fields[k]) >= ADDRS_CAP for k in ("addrs", "sender", "recipients")):
        incomplete |= _CUT_ADDRESS
    if res["parts_truncated"] or res["attachments_total"] > len(res["attachments"]) or len(fields["attach"]) >= 2000:
        incomplete |= _CUT_ATTACH
    if res["attachments_total"]:
        fields["_has_parts"] = "1"
    if with_body:
        texts = {}
        for ctype, buf in res["captured"].items():
            leaf = res["capture_leaf"][ctype]
            dec = mimestream.decoder_for(leaf.cte)
            data = dec.feed(bytes(buf)) + dec.close()
            texts[ctype] = decode_text_bytes(data, leaf.charset)
        text = texts.get("text/plain") or html_to_text(texts.get("text/html", ""))
        if texts.get("text/plain") and texts.get("text/html"):
            if text.split() != html_to_text(texts["text/html"]).split():
                incomplete |= _CUT_BODY
        stripped = strip_quotes(text)
        if (any(res["cut"].values()) or res["parts_truncated"] or res.get("extra_text")
                or stripped.strip() != text.strip().replace("\r\n", "\n") or "\ufffd" in text):
            incomplete |= _CUT_BODY
        text = stripped
        text = re.sub(r"[ \t\r\f\v]+", " ", text)
        text = re.sub(r"\n\s*\n+", "\n", text).strip()
        fields["body"] = text[:body_cap_chars]
        if len(text) > body_cap_chars:
            incomplete |= _CUT_BODY
    fields["_incomplete"] = str(incomplete)
    return {k: normalize(v) for k, v in fields.items()}


# ---------------------------------------------------------------------------
#  Индексирование
# ---------------------------------------------------------------------------
def bodies_enabled(svc) -> bool:
    if not bool(svc.rt("search", "index_bodies")):
        return False
    if (svc.store.encrypt or svc.rt("storage", "encrypt")) and not svc.rt("search", "index_bodies_encrypted"):
        return False
    return True


def pending_count(db) -> int:
    return int(db.scalar("SELECT (SELECT COUNT(*) FROM search_state WHERE stage < 0) + "
                         "(SELECT COUNT(*) FROM search_ocr_retry WHERE attempts<?)", (_OCR_ATTEMPTS,)) or 0)


def incomplete_ids(svc, ids: Iterable[int], query: str) -> set:
    """Письма, отсутствие которых в выдаче нельзя использовать для снятия удержания."""
    wanted = {int(mid) for mid in ids}
    db = svc.db
    if not wanted or not query.strip():
        return set()
    if not fts_available(db) or not svc.rt("search", "enabled"):
        return wanted
    fields = {field for _, _, field in _query_terms(query)}
    need_body = bool(fields & {"", "body"})
    need_attach = bool(fields & {"", "attach"})
    mask = sum(flag for name, flag in (("body", _CUT_BODY), ("attach", _CUT_ATTACH),
                                      ("addrs", _CUT_ADDRESS), ("subject", _CUT_SUBJECT))
               if "" in fields or name in fields)
    if not fields or (need_body and not bodies_enabled(svc)):
        return wanted
    stage = _BODY if need_body else _HEADERS
    attachment_stage = _OCR if svc.rt("search", "ocr") else _ATTACH
    if need_attach and not attachments_enabled(svc):
        attachment_stage = _OCR + 1
    marks = ",".join("?" * len(wanted))
    # Даже после последней попытки отсутствие совпадения в скане не доказано.
    complete = (" AND NOT EXISTS (SELECT 1 FROM search_ocr_retry r WHERE r.message_id=m.id)"
                if need_attach and attachment_stage == _OCR else "")
    rows = db.query(f"SELECT m.id FROM messages m JOIN search_state s ON s.message_id=m.id "
                    f"JOIN {FTS_TABLE} f ON f.rowid=m.id WHERE m.id IN ({marks}) AND s.stage>=? "
                    "AND (m.has_attach=0 OR s.stage>=?) AND (s.incomplete & ?)=0 "
                    "AND (s.incomplete & ?)<>0" + complete,
                    (*wanted, stage, attachment_stage if need_attach else stage, mask,
                     _CHECKED_PG if is_pg(db) else _CHECKED_SQLITE))
    return wanted.difference(int(r[0]) for r in rows)


def apply_policy(svc) -> None:
    """Не оставлять текст в старом индексе, когда его хранение больше не разрешено."""
    db = svc.db
    if not fts_available(db):
        return
    from .semantic import synchronize
    synchronize(svc)
    enabled = bodies_enabled(svc)
    previous = db.get_meta(_META_BODIES)
    attachments = str(int(attachments_enabled(svc)))
    previous_attachments = db.get_meta("search_attachments")
    ocr = str(int(bool(svc.rt("search", "ocr"))))
    previous_ocr = db.get_meta("search_ocr")
    if not enabled and previous != "0":
        reset_index(db)
    elif enabled and ((attachments == "0" and previous_attachments != "0")
                      or (ocr == "0" and previous_ocr == "1")):
        # В FTS текст OCR хранится вместе с текстом остальных вложений.
        # Перечитываем только письма с вложениями. Остальные по-прежнему доступны.
        reset_index(db, attachments_only=True)
    if previous != str(int(enabled)):
        db.set_meta(_META_BODIES, str(int(enabled)))
    if previous_attachments != attachments:
        db.set_meta("search_attachments", attachments)
    if previous_ocr != ocr:
        db.set_meta("search_ocr", ocr)


def status(svc) -> Dict:
    db = svc.db
    available = fts_available(db)
    last = int(db.get_meta(_META_WATERMARK) or 0)
    total = db.count_messages()
    pending = pending_count(db) if available else 0
    return {"enabled": bool(svc.rt("search", "enabled")), "available": available,
            "indexed": max(0, total - pending), "total": total, "pending": pending, "last_id": last,
            "refreshing": refreshing(db),
            "errors": int(db.scalar("SELECT (SELECT COUNT(*) FROM search_state WHERE stage=-1) + "
                                    "(SELECT COUNT(*) FROM search_ocr_retry)") or 0),
            "bodies": bodies_enabled(svc), "attachments": attachments_enabled(svc),
            "attach_backfill": attach_backfill_pending(db) if available else 0,
            "ocr": bool(svc.rt("search", "ocr")), "ocr_tools": _ocr_tools(),
            "attach_messages": int(db.scalar("SELECT COUNT(*) FROM messages WHERE has_attach=1") or 0),
            "attach_text_kb": _attach_cap(svc) // 1024,
            "db_size": _db_size(db),
            "bodies_blocked_by_encryption": bool(svc.rt("search", "index_bodies")) and bool(svc.rt("storage", "encrypt"))
            and not bool(svc.rt("search", "index_bodies_encrypted"))}


def _ocr_tools() -> Dict[str, bool]:
    from .attachtext import ocr_available
    return ocr_available()


def _db_size(db) -> int:
    try:
        if is_pg(db):
            return db.size_bytes()
        return int(db.scalar("SELECT page_count * page_size FROM pragma_page_count(), pragma_page_size()") or 0)
    except Exception:  # noqa: BLE001
        return 0


def _refresh(conn):
    end = conn.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
    for key, value in ((_REFRESH, 0), (_REFRESH_END, end)):
        conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, str(value)))


def refreshing(db):
    return int(db.get_meta(_REFRESH) or 0) < int(db.get_meta(_REFRESH_END) or 0)


def refresh_index(db):
    """Ручная перестройка. Заменяем записи только после успешного повторного чтения."""
    with db.transaction() as conn:
        conn.execute("UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key=?", (_META_GEN,))
        _refresh(conn)


def reset_index(db, *, attachments_only=False) -> None:
    """Очистить индекс — следующий проход проиндексирует архив заново."""
    with db.transaction() as conn:
        conn.execute("INSERT INTO meta(key, value) VALUES(?, '1') ON CONFLICT(key) DO UPDATE SET "
                     "value=CAST(COALESCE(value, '0') AS INTEGER) + 1", (_META_GEN,))
        conn.execute("DELETE FROM semantic_vectors")
        if not attachments_only:
            conn.execute("DELETE FROM meta WHERE key IN (?,?)", (_REFRESH, _REFRESH_END))
        conn.execute("DELETE FROM search_ocr_retry")
        if attachments_only:
            affected = "SELECT id FROM messages WHERE has_attach=1"
            conn.execute(f"DELETE FROM {FTS_TABLE} WHERE rowid IN ({affected})")
            conn.execute(f"UPDATE search_state SET stage=-2, sender='', recipients='' WHERE message_id IN ({affected})")
        else:
            conn.execute(f"DELETE FROM {FTS_TABLE}")
            conn.execute("INSERT INTO meta(key, value) VALUES(?, '0') ON CONFLICT(key) DO UPDATE SET value='0'",
                         (_META_WATERMARK,))
            conn.execute("UPDATE search_state SET stage=-2, sender='', recipients=''")


def _body_cap(svc) -> int:
    try:
        cap_kb = int(svc.rt("search", "body_max_kb") or 16)
    except (TypeError, ValueError):
        cap_kb = 16
    return max(1, cap_kb) * 1024


#: Письма крупнее этого не разбираются ради текста вложений (письмо читается в память целиком).
ATTACH_MESSAGE_MAX = 60 * 1024 * 1024


def attachments_enabled(svc) -> bool:
    """Индексировать ли текст вложений: как текст писем (не при шифровании) и если не выключено."""
    return bodies_enabled(svc) and bool(svc.rt("search", "index_attachments"))


def _attach_cap(svc) -> int:
    """Сколько текста вложений одного письма индексировать (0 — не индексировать)."""
    if not attachments_enabled(svc):
        return 0
    try:
        return max(1, int(svc.rt("search", "attachment_text_kb") or 64)) * 1024
    except (TypeError, ValueError):
        return 64 * 1024


def ocr_settings(svc) -> Optional[Dict]:
    """Распознавание сканов и картинок (``search.ocr``, 1.21.0) — если включено и есть tesseract."""
    if not bool(svc.rt("search", "ocr")):
        return None
    from .attachtext import ocr_available
    if not ocr_available()["tesseract"]:
        return None
    try:
        return {"lang": str(svc.rt("search", "ocr_lang") or "rus+eng"),
                "max_pages": int(svc.rt("search", "ocr_max_pages") or 5),
                "time_s": float(svc.rt("search", "ocr_time_s") or 60)}
    except (TypeError, ValueError):
        return {"lang": "rus+eng", "max_pages": 5, "time_s": 60.0}


def attachments_text(svc, open_fn, cap_chars: int, on_ocr_timeout=None, incomplete=None) -> str:
    """Текст поддерживаемых вложений письма (PDF, Word, Excel…), не больше ``cap_chars``."""
    from email import message_from_binary_file
    from email.policy import compat32
    from . import attachtext
    from .mailview import _decoded_payload, _is_attachment, _iter_parts
    try:
        max_one = max(1, int(svc.rt("search", "attachment_max_kb") or 10240)) * 1024
    except (TypeError, ValueError):
        max_one = 10240 * 1024
    try:
        time_s = float(svc.rt("search", "attachment_time_s") or 10)
    except (TypeError, ValueError):
        time_s = 10.0
    ocr = ocr_settings(svc)
    if ocr:
        time_s = max(time_s, float(ocr["time_s"]))
    with open_fn() as fh:
        msg = message_from_binary_file(fh, policy=compat32)
    out: List[str] = []
    def missing():
        if incomplete:
            incomplete()

    left = cap_chars
    for part in _iter_parts(msg):
        if left <= 0:
            missing()
            break
        ctype = (part.get_content_type() or "").lower()
        try:
            filename = decode_mime_header(part.get_filename() or "")
        except Exception:  # noqa: BLE001
            filename = ""
        disp = part.get_content_disposition()
        if not _is_attachment(ctype, disp, filename):
            continue
        kind = attachtext.kind_of(filename, ctype, ocr=bool(ocr))
        if not kind:
            missing()
            continue
        if ctype == "message/rfc822":
            payload = part.as_bytes() if not part.is_multipart() else b""
            inner = part.get_payload()
            if isinstance(inner, list) and inner:
                try:
                    payload = inner[0].as_bytes()
                except Exception:  # noqa: BLE001
                    payload = b""
        else:
            payload = _decoded_payload(part) or b""
        if not payload or len(payload) > max_one:
            missing()
            continue
        # Лимиты срабатывают до нормализации пробелов. Даже короткий результат
        # не доказывает полноту. В сканах, PDF и вложенных EML часть текста может
        # отсутствовать из-за отбора страниц или вложенных MIME-частей.
        if ((kind in attachtext.TEXT_EXT and len(payload) > left * 4)
                or (kind in attachtext.HTML_EXT and len(payload) > left * 8)
                or kind in attachtext.IMAGE_EXT or kind in (".pdf", ".eml")):
            missing()
        text = attachtext.extract(filename, ctype, payload, left, time_s, ocr=ocr, on_ocr_timeout=on_ocr_timeout)
        if not text or len(text) >= left or "\ufffd" in text:
            missing()
        if text:
            out.append(text)
            left -= len(text)
    joined = "\n".join(out)
    if len(joined) > cap_chars:
        missing()
    return joined[:cap_chars]


def _row_fields(svc, row, with_body: bool, body_cap: int, attach_cap: int = 0) -> Tuple[Dict[str, str], str]:
    """Поля индекса для письма ``row`` и текст ошибки ('' — файл прочитан).

    Файл не читается (его нет, нет ключа, письмо битое) — письмо попадает в
    индекс по теме и отправителю из индекса писем: лучше так, чем никак.
    """
    fields = {"subject": normalize(row["subject"] or ""), "addrs": normalize(row["from_addr"] or ""),
              "attach": "", "body": ""}
    if not (row["stored_path"] or ""):
        return fields, "нет файла копии"
    try:
        full = extract(lambda r=row: svc.store.open_message(r["account_id"], r["stored_path"]),
                       with_body=with_body, body_cap_chars=body_cap)
    except Exception as exc:  # noqa: BLE001 - нет файла, нет ключа, битое письмо
        return fields, str(getattr(exc, "message", None) or exc) or "ошибка чтения"
    if not full["subject"]:
        full["subject"] = fields["subject"]
    def skipped():
        full["_incomplete"] = str(int(full.get("_incomplete", 0)) | _CUT_ATTACH)

    if full.get("_has_parts") and (not _row_has(row, "has_attach") or not attach_cap):
        skipped()
    if attach_cap and _row_has(row, "has_attach") and int(_row_has(row, "size") or 0) <= ATTACH_MESSAGE_MAX:
        try:
            text = attachments_text(svc, lambda r=row: svc.store.open_message(r["account_id"], r["stored_path"]),
                                    attach_cap, lambda: full.update(ocr_timeout="1"), skipped)
        except Exception as exc:  # noqa: BLE001 - вложения не прочитались — письмо остаётся в индексе
            log.debug("Текст вложений письма #%s не извлечён: %s", row["id"], exc)
            return full, str(exc) or "ошибка чтения вложений"
        if text:
            full["attach"] = (full["attach"] + "\n" + normalize(text)).strip()
    return full, ""


def _row_has(row, key: str):
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def tsvector_text(fields: Dict[str, str]) -> str:
    """tsvector PostgreSQL для полей письма: слова с позициями и весом поля (слова выделяет Python, а не
    сервер — так и запрос, и индекс делят текст одинаково)."""
    return _vector(fields)[0]


def _vector(fields: Dict[str, str]) -> Tuple[str, int]:
    """Не позволяем повторам в тексте вытеснить тему или адрес из tsvector."""
    lexemes: Dict[str, List[str]] = {}
    pos = cut = 0
    for name in _FIELDS:
        weight = _WEIGHTS[name]
        for word in _terms(fields.get(name) or ""):
            pos += 1
            key = _fold(word)
            if pos > _PG_MAX_POS or len(key) > 500:
                cut |= _CUT_WEIGHT[weight]
            positions = lexemes.setdefault(key[:500], [])
            if len(positions) == 256:
                if positions[-1][-1] == weight:
                    cut |= _CUT_WEIGHT[weight]
                    continue
                # Первое вхождение в новом поле. Убираем одно из повторных
                # вхождений в предыдущих полях, сохраняя хотя бы одно в каждом.
                for i in range(255, 0, -1):
                    if positions[i][-1] == positions[i-1][-1]:
                        cut |= _CUT_WEIGHT[positions.pop(i)[-1]]
                        break
            positions.append(f"{min(pos, _PG_MAX_POS)}{weight}")
        pos += 1              # фраза не переходит из поля в поле
    return " ".join("'" + w + "':" + ",".join(dict.fromkeys(p)) for w, p in lexemes.items()), cut


def _write_rows(conn, batch: List[Tuple]) -> Dict[int, int]:
    """Записать порцию индекса (id, тема, адреса, вложения, текст)."""
    if not batch:
        return {}
    if is_pg(conn):
        rows, omitted = [], {}
        for b in batch:
            vector, cut = _vector(dict(zip(_FIELDS, b[1:])))
            rows.append(tuple(b) + (vector,))
            if cut:
                omitted[b[0]] = cut
        conn.executemany(f"INSERT INTO {FTS_TABLE}(rowid, subject, addrs, attach, body, tsv) "
                         f"VALUES(?,?,?,?,?, CAST(? AS tsvector)) ON CONFLICT (rowid) DO UPDATE SET "
                         f"subject=excluded.subject, addrs=excluded.addrs, attach=excluded.attach, "
                         f"body=excluded.body, tsv=excluded.tsv",
                         rows)
        return omitted
    conn.executemany(f"INSERT OR REPLACE INTO {FTS_TABLE}(rowid, subject, addrs, attach, body) "
                     f"VALUES(?,?,?,?,?)", batch)
    return {}


def _stage(svc, with_body: bool, attach_cap: int) -> int:
    if not with_body:
        return _HEADERS
    if not attach_cap:
        return _BODY
    return _OCR if ocr_settings(svc) else _ATTACH


def _store_batch(conn, batch, stage: int, gen: str, *, refresh: bool = False) -> Optional[int]:
    """Зафиксировать данные и покрытие вместе. Удалённые за время чтения письма не воскрешаем."""
    lock = " FOR UPDATE" if is_pg(conn) else ""
    now_gen = conn.execute("SELECT value FROM meta WHERE key=?" + lock, (_META_GEN,)).fetchone()
    if (now_gen[0] if now_gen else "0") != gen:
        return None
    ids = [int(r["id"]) for r, _, _ in batch]
    marks = ",".join("?" * len(ids))
    live = {int(r[0]) for r in conn.execute(f"SELECT id FROM messages WHERE id IN ({marks})" + lock, tuple(ids))}
    timeouts = {int(r["id"]) for r, fields, error in batch
                if not error and fields.get("ocr_timeout") and r["id"] in live}
    previous = {}
    if timeouts:
        conn.executemany("INSERT INTO search_ocr_retry(message_id, attempts) VALUES(?, 1) "
                         "ON CONFLICT(message_id) DO UPDATE SET attempts=search_ocr_retry.attempts+1",
                         [(mid,) for mid in timeouts])
        # При повторной обработке скана не затираем текст, доступный при той же политике.
        if stage == _OCR:
            previous = {r[0]: r[1] for r in conn.execute(
                f"SELECT s.message_id,f.attach FROM search_state s JOIN {FTS_TABLE} f ON f.rowid=s.message_id "
                f"WHERE s.stage=? AND s.message_id IN ({','.join('?' * len(timeouts))})", (_OCR, *timeouts))}
    clear = live - timeouts
    if clear:
        conn.execute(f"DELETE FROM search_ocr_retry WHERE message_id IN ({','.join('?' * len(clear))})", tuple(clear))
    failed = [r["id"] for r, _, error in batch if error]
    keep = set()
    if failed:
        marks = ",".join("?" * len(failed))
        keep = {int(r[0]) for r in conn.execute(
            f"SELECT rowid FROM {FTS_TABLE} WHERE rowid IN ({marks})", tuple(failed))}
    data, states = [], []
    for r, fields, error in batch:
        mid = int(r["id"])
        if mid not in live:
            continue
        if previous.get(mid) and not fields["attach"].startswith(previous[mid] + "\n"):
            # Оставляем и действующие векторы. Успешный проход заменит их вместе с текстом.
            continue
        if mid in keep:
            # Не затираем прежний текст при временном сбое, но больше ему не доверяем.
            conn.execute("UPDATE search_state SET stage=-1 WHERE message_id=?", (mid,))
            continue
        actual = _FAILED if error else stage
        if actual >= _ATTACH and int(r["size"] or 0) > ATTACH_MESSAGE_MAX:
            actual = _BODY
        data.append((mid, *(fields[k] for k in _FIELDS)))
        states.append((actual, _address_words(fields.get("sender", fields["addrs"])),
                       _address_words(fields.get("recipients", "")), int(fields.get("_incomplete", 15)), mid))
    changed = keep | {row[0] for row in data}
    if refresh and data:
        # Удаление вектора удаляет и оценки пользователя. При фоновой перестройке
        # оставим их, если состав доступных для модели полей полностью совпадает.
        values = {row[0]: (state[0], *row[1:]) for row, state in zip(data, states)}
        for old in conn.execute(
                f"SELECT v.message_id,s.stage,f.subject,f.addrs,f.attach,f.body FROM semantic_vectors v "
                f"JOIN search_state s ON s.message_id=v.message_id JOIN {FTS_TABLE} f ON f.rowid=v.message_id "
                f"WHERE v.message_id IN ({','.join('?' * len(values))})", tuple(values)):
            if values[old[0]] == tuple(old)[1:]:
                changed.discard(old[0])
    if changed:
        conn.execute(f"DELETE FROM semantic_vectors WHERE message_id IN ({','.join('?' * len(changed))})", tuple(changed))
    omitted = _write_rows(conn, data)
    checked = _CHECKED_PG if is_pg(conn) else _CHECKED_SQLITE
    conn.executemany("UPDATE search_state SET stage=?, sender=?, recipients=?, incomplete=? WHERE message_id=?",
                     [(level, src, dst, cut | omitted.get(mid, 0) | checked, mid)
                      for level, src, dst, cut, mid in states])
    return len(data)


def index_pending(svc, *, progress=None, cancelled=None, event=None, max_seconds: Optional[float] = None) -> Dict:
    """Прочитать пропущенные и новые письма. Один сбой не задерживает следующие письма."""
    db = svc.db
    if not fts_available(db):
        return {"indexed": 0, "errors": 0, "pending": 0, "available": False}
    gen = db.get_meta(_META_GEN) or "0"
    with_body = bodies_enabled(svc)
    body_cap = _body_cap(svc)
    deferred = bool(svc.cfg.get("search", "defer_attachments"))
    attach_cap = 0 if deferred else _attach_cap(svc)
    stage = _stage(svc, with_body, attach_cap)
    total_pending = pending_count(db)
    cursor = int(db.get_meta(_REFRESH) or 0)
    end = int(db.get_meta(_REFRESH_END) or 0)
    if cursor < end:
        total_pending += int(db.scalar("SELECT COUNT(*) FROM search_state WHERE stage>=0 AND message_id>? "
                                       "AND message_id<=?", (cursor, end)))
    last = done = errors = 0
    started = time.monotonic()
    while True:
        if cancelled is not None and cancelled():
            break
        if max_seconds is not None and time.monotonic() - started > max_seconds:
            break
        refreshing_batch = cursor < end
        query = "SELECT id, account_id, stored_path, subject, from_addr, size, has_attach FROM messages "
        if refreshing_batch:
            rows = db.query(query + "WHERE id>? AND id<=? ORDER BY id LIMIT ?", (cursor, end, BATCH))
            if not rows:
                with db.transaction() as conn:
                    conn.execute("UPDATE meta SET value=? WHERE key=? AND value=? "
                                 "AND (SELECT value FROM meta WHERE key=?)=?",
                                 (str(end), _REFRESH, str(cursor), _META_GEN, gen))
                cursor = end
                continue
        else:
            rows = db.query(query + "WHERE id IN (SELECT message_id FROM search_state WHERE stage < 0 AND message_id > ? "
                            "UNION ALL SELECT message_id FROM search_ocr_retry WHERE attempts<? AND message_id>? "
                            "ORDER BY message_id LIMIT ?) ORDER BY id", (last, 0 if deferred else _OCR_ATTEMPTS, last, BATCH))
        if not rows:
            break
        batch = []
        for row in rows:
            fields, error = _row_fields(svc, row, with_body, body_cap,
                                        _attach_cap(svc) if refreshing_batch and deferred else attach_cap)
            if error:
                errors += 1
                if errors <= 20 and event is not None:
                    event("WARNING", f"Письмо #{row['id']} проиндексировано не полностью, повторим: {error}")
            batch.append((row, fields, error))
            last = int(row["id"])
        with db.transaction() as conn:
            batch_stage = _stage(svc, with_body, _attach_cap(svc)) if refreshing_batch and deferred else stage
            count = _store_batch(conn, batch, batch_stage, gen, refresh=refreshing_batch)
            if count is None:
                break
            if refreshing_batch:
                conn.execute("UPDATE meta SET value=? WHERE key=? AND value=?", (str(last), _REFRESH, str(cursor)))
                cursor = last
            conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET "
                         "value=excluded.value WHERE CAST(meta.value AS BIGINT)< ?", (_META_WATERMARK, str(last), last))
        done += count
        if progress is not None:
            progress(done, max(total_pending, done), f"Проиндексировано писем: {done} из {total_pending}")
    return {"indexed": done, "errors": errors, "pending": pending_count(db), "available": True,
            "refreshing": refreshing(db),
            "bodies": with_body}


def reindex_accounts(svc, account_ids: Iterable[int], *, progress=None, cancelled=None, event=None,
                     on_account=None) -> Dict:
    """Проиндексировать заново письма выбранных ящиков; остальной индекс не трогается.

    Нужно, когда записи ящика в индексе устарели или неполны: текст писем
    начали индексировать уже после первого прохода, файлы не читались (не было
    ключа шифрования), поиск не находит письма конкретного ящика. Перестраивать
    ради этого индекс всего архива — часы работы.

    Переиндексируются письма, которые общий проход уже прошёл (номер не больше
    его отметки); более новые он проиндексирует сам. ``on_account(id, итог)``
    вызывается после каждого ящика. Индекс перестроили целиком во время работы —
    остановка (``stopped="reset"``): записывать старые порции поверх нового
    индекса нельзя, а новый индекс и так прочитает все письма.
    """
    db = svc.db
    ids = [int(i) for i in account_ids]
    if not fts_available(db):
        return {"available": False, "indexed": 0, "errors": 0, "total": 0, "accounts": {}, "stopped": ""}
    gen = db.get_meta(_META_GEN) or "0"
    with_body = bodies_enabled(svc)
    body_cap = _body_cap(svc)
    attach_cap = _attach_cap(svc)
    stage = _stage(svc, with_body, attach_cap)
    watermark = int(db.get_meta(_META_WATERMARK) or 0)
    total = 0
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        marks = ",".join("?" * len(chunk))
        total += int(db.scalar(f"SELECT COUNT(*) FROM messages WHERE account_id IN ({marks}) AND id <= ?",
                               (*chunk, watermark)) or 0)
    done = errors = 0
    per: Dict[int, Dict[str, int]] = {}
    stopped = ""
    for account_id in ids:
        stat = per.setdefault(account_id, {"indexed": 0, "errors": 0})
        last = 0
        while not stopped:
            if cancelled is not None and cancelled():
                stopped = "cancelled"
                break
            rows = db.query("SELECT id, account_id, stored_path, subject, from_addr, size, has_attach FROM messages "
                            "WHERE account_id=? AND id > ? AND id <= ? ORDER BY id LIMIT ?",
                            (account_id, last, watermark, BATCH))
            if not rows:
                break
            batch: List[Tuple] = []
            for row in rows:
                fields, error = _row_fields(svc, row, with_body, body_cap, attach_cap)
                if error:
                    stat["errors"] += 1
                    errors += 1
                    if errors <= 20 and event is not None:
                        event("WARNING", f"Письмо #{row['id']} не перечитано (в индексе остаётся прежняя запись): "
                                         f"{error}")
                batch.append((row, fields, error))
                last = int(row["id"])
            with db.transaction() as conn:
                count = _store_batch(conn, batch, stage, gen)
                if count is None:
                    stopped = "reset"
                    break
            stat["indexed"] += count
            done += count
            if progress is not None:
                progress(done, max(total, done), f"Переиндексировано писем: {done} из {total}")
        if stopped:
            break
        if on_account is not None:
            on_account(account_id, dict(stat))
    return {"available": True, "indexed": done, "errors": errors, "total": total, "accounts": per,
            "stopped": stopped, "bodies": with_body}


def _attachment_stage(db) -> int:
    return _OCR if db.get_setting("search.ocr", db.get_meta("search_ocr") == "1") else _ATTACH


def deferred_pending(svc):
    """Не перечитывать обычные вложения по кругу, если запрошенный OCR пока недоступен."""
    if not svc.cfg.get("search", "defer_attachments") or not attachments_enabled(svc):
        return False
    stage = _stage(svc, True, _attach_cap(svc))
    retry = _OCR_ATTEMPTS if stage == _OCR else 0
    return bool(svc.db.scalar("SELECT 1 FROM messages m JOIN search_state s ON m.id=s.message_id "
                              "WHERE m.has_attach=1 AND s.stage>=0 AND (s.stage<? OR s.message_id IN "
                              "(SELECT message_id FROM search_ocr_retry WHERE attempts<?)) LIMIT 1",
                              (stage, retry)))


def attach_backfill_pending(db) -> int:
    """Ранее проиндексированные письма, которым ещё нужен разбор вложений или OCR."""
    if not fts_available(db):
        return 0
    return int(db.scalar("SELECT COUNT(*) FROM messages m JOIN search_state s ON m.id=s.message_id "
                         "WHERE m.has_attach=1 AND s.stage>=-1 AND (s.stage<? OR s.message_id IN "
                         "(SELECT message_id FROM search_ocr_retry WHERE attempts<?))",
                         (_attachment_stage(db), _OCR_ATTEMPTS)) or 0)


def backfill_attachments(svc, *, progress=None, cancelled=None, event=None,
                         max_seconds: Optional[float] = None) -> Dict:
    """Дочитать текст вложений писем, проиндексированных без него (1.21.0).

    Архив, проиндексированный до 1.20.0 (или с выключенным ``search.index_attachments``), не нужно
    перестраивать целиком: перечитываются только письма с вложениями, по порядку, с отметкой — прерванное
    задание продолжит с того же места. Новые письма общий проход индексирует сам, вместе с вложениями.
    """
    db = svc.db
    if not fts_available(db):
        return {"available": False, "indexed": 0, "errors": 0, "pending": 0}
    if not attachments_enabled(svc):
        return {"available": True, "indexed": 0, "errors": 0, "pending": attach_backfill_pending(db),
                "disabled": True}
    gen = db.get_meta(_META_GEN) or "0"
    with_body = bodies_enabled(svc)
    body_cap = _body_cap(svc)
    attach_cap = _attach_cap(svc)
    stage = _stage(svc, with_body, attach_cap)
    last = 0
    total = attach_backfill_pending(db)
    deferred = bool(svc.cfg.get("search", "defer_attachments"))
    required = stage if deferred else _attachment_stage(db)
    retries = 0 if deferred and stage < _OCR else _OCR_ATTEMPTS
    done = errors = 0
    started = time.time()
    while True:
        if cancelled is not None and cancelled():
            break
        if max_seconds is not None and time.time() - started > max_seconds:
            break
        rows = db.query("SELECT id, account_id, stored_path, subject, from_addr, size, has_attach FROM messages "
                        "JOIN search_state s ON s.message_id=id WHERE has_attach=1 AND id>? AND s.stage>=-1 "
                        "AND (s.stage<? OR s.message_id IN (SELECT message_id FROM search_ocr_retry WHERE attempts<?)) "
                        "ORDER BY id LIMIT ?", (last, required, retries, BATCH))
        if not rows:
            break
        batch: List[Tuple] = []
        for row in rows:
            fields, error = _row_fields(svc, row, with_body, body_cap, attach_cap)
            last = int(row["id"])
            if error:
                errors += 1                       # файл не прочитан — прежнюю запись индекса не трогаем
                if errors <= 20 and event is not None:
                    event("WARNING", f"Письмо #{row['id']}: вложения не прочитаны: {error}")
            batch.append((row, fields, error))
        with db.transaction() as conn:
            count = _store_batch(conn, batch, stage, gen)
            if count is None:
                break
        done += count
        if progress is not None:
            progress(done + errors, max(total, done + errors), f"Прочитаны вложения писем: {done} из {total}")
    return {"available": True, "indexed": done, "errors": errors, "pending": attach_backfill_pending(db)}


# ---------------------------------------------------------------------------
#  Поиск
# ---------------------------------------------------------------------------
def _terms(text: str) -> List[str]:
    return _WORD_RE.findall(normalize(text).lower())


def _fold(word: str) -> str:
    """Без надстрочных знаков у латиницы («café» = «cafe»), как ``remove_diacritics`` в SQLite; «й» остаётся «й»."""
    if word.isascii():
        return word
    out: List[str] = []
    for ch in unicodedata.normalize("NFD", word):
        if unicodedata.combining(ch) and out and out[-1].isascii():
            continue
        out.append(ch)
    return unicodedata.normalize("NFC", "".join(out))


#: Слова запроса: «поле:"фраза"» (1.25.0 — раньше делилось по пробелу внутри кавычек), «"фраза"», слово.
_TOKEN_RE = re.compile(r'[^\W\d_]+:"[^"]*"|"[^"]*"|\S+', re.UNICODE)


def build_tsquery(query: str) -> str:
    """Запрос пользователя → tsquery PostgreSQL с тем же смыслом, что и ``build_match``."""
    tokens = _TOKEN_RE.findall(query or "")
    parts: List[str] = []
    for tok in tokens:
        weight = ""
        m = re.match(r"^([^\W\d_]+):(.*)$", tok, re.UNICODE)
        if m and m.group(1).lower() in _FIELD_ALIASES:
            weight = _WEIGHTS[_FIELD_ALIASES[m.group(1).lower()]]
            tok = m.group(2)
        phrase = tok.startswith('"') and tok.endswith('"') and len(tok) >= 2
        words = [_fold(w)[:500] for w in _terms(tok[1:-1] if phrase else tok)]
        if not words:
            continue
        lex = [f"'{w}'" + (":" + weight if weight else "") for w in words]
        if not phrase:
            lex[-1] = f"'{words[-1]}':*" + weight
        parts.append("(" + " <-> ".join(lex) + ")" if len(lex) > 1 else lex[0])
    return " & ".join(parts)


def _query_terms(query: str) -> List[Tuple[str, bool, str]]:
    """Слова запроса для выделения в отрывке: (слово, по началу ли, поле или '')."""
    out: List[Tuple[str, bool, str]] = []
    for tok in _TOKEN_RE.findall(query or ""):
        field = ""
        m = re.match(r"^([^\W\d_]+):(.*)$", tok, re.UNICODE)
        if m and m.group(1).lower() in _FIELD_ALIASES:
            field = _FIELD_ALIASES[m.group(1).lower()]
            tok = m.group(2)
        phrase = tok.startswith('"') and tok.endswith('"') and len(tok) >= 2
        words = [_fold(w) for w in _terms(tok[1:-1] if phrase else tok)]
        for i, w in enumerate(words):
            out.append((w, not phrase and i == len(words) - 1, field))
    return out


def make_snippet(fields: Dict[str, str], query: str, tokens: int = 12) -> str:
    """Отрывок с найденными словами (``\x02``…``\x03``) — как ``snippet()`` FTS5: поле, где совпадений больше,
    окно в ``tokens`` слов."""
    terms = _query_terms(query)
    best: Tuple[int, str, list, List[int]] = (0, "", [], [])
    for name in _FIELDS:
        text = fields.get(name) or ""
        if not text:
            continue
        words = list(_WORD_RE.finditer(normalize(text)))
        hits = []
        for i, w in enumerate(words):
            low = _fold(w.group(0).lower())
            if any((low.startswith(t) if pre else low == t) for t, pre, f in terms if not f or f == name):
                hits.append(i)
        score = len({_fold(words[i].group(0).lower()) for i in hits})
        if score > best[0]:
            best = (score, name, words, hits)
    score, name, words, hits = best
    if not score:
        return ""
    text = fields[name]
    start = max(0, min(hits[0] - 2, len(words) - tokens))
    stop = min(len(words), start + tokens)
    out = ["…"] if start > 0 else []
    pos = words[start].start()
    hitset = set(hits)
    for i in range(start, stop):
        w = words[i]
        out.append(text[pos:w.start()])
        out.append("\x02" + text[w.start():w.end()] + "\x03" if i in hitset else text[w.start():w.end()])
        pos = w.end()
    if stop < len(words):
        out.append("…")
    elif stop:
        out.append(text[pos:])
    return "".join(out).strip()


def build_match(query: str) -> str:
    """Запрос пользователя → выражение FTS5 (безопасно: только слова, в кавычках).

    Слова ищутся по началу («счет» находит «счета»), все должны встретиться.
    «Фраза в кавычках» — слова подряд. Поля: тема:, от:/кому:, вложение:, текст:.
    Составное слово (адрес, номер через дефис) ищется фразой.
    """
    tokens = _TOKEN_RE.findall(query or "")
    parts: List[str] = []
    for tok in tokens:
        field = None
        m = re.match(r"^([^\W\d_]+):(.*)$", tok, re.UNICODE)
        if m and m.group(1).lower() in _FIELD_ALIASES:
            field = _FIELD_ALIASES[m.group(1).lower()]
            tok = m.group(2)
        if tok.startswith('"') and tok.endswith('"') and len(tok) >= 2:
            words = _terms(tok[1:-1])
            expr = '"' + " ".join(words) + '"' if words else ""
        else:
            words = _terms(tok)
            expr = ('"' + " ".join(words) + '" *') if words else ""
        if not expr:
            continue
        parts.append(f"{field} : {expr}" if field else expr)
    return " AND ".join(parts)


def _address_words(value: str) -> str:
    return " " + " ".join(_fold(word) for word in _terms(value)) + " "


def address_filters(query: str, where: List[str], args: List) -> None:
    """Уточнить направление в результатах общего адресного индекса до LIMIT и COUNT."""
    clauses, values = [], []
    aliases = {"от": "sender", "from": "sender", "кому": "recipients", "to": "recipients"}
    for token in _TOKEN_RE.findall(query or ""):
        prefix, _, value = token.partition(":")
        column = aliases.get(prefix.lower())
        if not column or not _terms(value):
            continue
        phrase = value.startswith('"') and value.endswith('"')
        words = _address_words(value).replace("_", r"\_")
        clauses.append(f"s.{column} LIKE ? ESCAPE '\\'")
        values.append("%" + (words if phrase else words.rstrip()) + "%")
    if clauses:
        where.append("EXISTS (SELECT 1 FROM search_state s WHERE s.message_id=m.id AND "
                     + " AND ".join(clauses) + ")")
        args.extend(values)


def match_ids(db, query: str) -> set:
    """Номера писем индекса, подходящих под запрос (без отбора по ящикам; для проверок и отладки)."""
    q = build_tsquery(query) if is_pg(db) else build_match(query)
    where = ["tsv @@ CAST(? AS tsquery)" if is_pg(db) else f"{FTS_TABLE} MATCH ?"]
    args = [q]
    address_filters(query, where, args)
    sql = f"SELECT m.id FROM {FTS_TABLE} JOIN messages m ON m.id={FTS_TABLE}.rowid WHERE " + " AND ".join(where)
    return {int(r[0]) for r in db.query(sql, tuple(args))} if q else set()


# Окно отбирается в порядке даты письма, а не последовательности импорта.
_PG_WINDOW = 50_000
_PG_CANDIDATES = 300_000
_DATE_ORDER = "m.internaldate DESC NULLS LAST, m.id DESC"


def _pg_newest(db, fcols: str, match: str, where: List[str], args: List, ids: Optional[List[int]],
               need: int) -> List:
    """Для частых слов достаточно последних писем, для остальных собираем все совпадения GIN."""
    hit = "(CASE WHEN f.tsv @@ CAST(? AS tsquery) THEN 1 ELSE 0 END) = 1"
    joins = "JOIN messages m ON m.id = f.rowid JOIN accounts a ON a.id = m.account_id"
    filt = " AND ".join(where) or "1=1"
    if ids is not None:
        many = int(db.scalar(f"SELECT COALESCE(SUM(messages), 0) FROM folder_totals WHERE account_id IN "
                             f"({','.join('?' * len(ids))})", tuple(int(i) for i in ids)) or 0)
        if many <= _PG_CANDIDATES:
            return db.query(f"SELECT {fcols} FROM {FTS_TABLE} f {joins} WHERE {hit} AND {filt} "
                            f"ORDER BY {_DATE_ORDER} LIMIT ?", (match, *args, need))
    if _PG_WINDOW >= need:
        rows = db.query(f"SELECT {fcols} FROM (SELECT m.id FROM messages m ORDER BY {_DATE_ORDER} LIMIT ?) c "
                        f"JOIN {FTS_TABLE} f ON f.rowid=c.id {joins} WHERE {hit} AND {filt} "
                        f"ORDER BY {_DATE_ORDER} LIMIT ?", (_PG_WINDOW, match, *args, need))
        if len(rows) >= need:
            return rows
    return db.query(f"WITH hits AS MATERIALIZED (SELECT rowid FROM {FTS_TABLE} WHERE tsv @@ CAST(? AS tsquery)) "
                    f"SELECT {fcols} FROM hits h JOIN {FTS_TABLE} f ON f.rowid = h.rowid {joins} WHERE {filt} "
                    f"ORDER BY {_DATE_ORDER} LIMIT ?", (match, *args, need))


def search(svc, query: str, *, account_ids: Optional[Iterable[int]] = None, folder: str = "",
           date_from: str = "", date_to: str = "", with_attachments: bool = False,
           order: str = "date", offset: int = 0, limit: int = PAGE) -> Dict:
    db = svc.db
    limit = max(1, min(200, int(limit)))
    offset = max(0, int(offset))
    where: List[str] = []
    args: List = []
    ids = list(account_ids) if account_ids is not None else None
    if ids is not None:
        if not ids:
            return {"results": [], "more": False, "fts": fts_available(db)}
        where.append(f"m.account_id IN ({','.join('?' * len(ids))})")
        args.extend(int(i) for i in ids)
    if folder:
        where.append("m.folder = ?")
        args.append(folder)
    since, until = svc.day_bounds_utc(date_from or None, date_to or None)
    if since:
        where.append("m.internaldate >= ?")
        args.append(since)
    if until:
        where.append("m.internaldate < ?")
        args.append(until)
    if with_attachments:
        where.append("m.has_attach = 1")
    use_fts = fts_available(db)
    pg = is_pg(db)
    match = build_tsquery(query) if pg else build_match(query)
    if not match:
        return {"results": [], "more": False, "fts": use_fts, "empty_query": True}
    cols = ("m.id, m.account_id, m.folder, m.internaldate, m.subject, m.from_addr, m.has_attach, m.size, "
            "a.name AS account_name")
    pg_newest = False
    if use_fts:
        address_filters(query, where, args)
    if use_fts and pg:
        fcols = f"{cols}, f.subject AS f_subject, f.addrs AS f_addrs, f.attach AS f_attach, f.body AS f_body"
        sql = (f"SELECT {fcols} FROM {FTS_TABLE} f JOIN messages m ON m.id = f.rowid "
               f"JOIN accounts a ON a.id = m.account_id WHERE f.tsv @@ CAST(? AS tsquery)")
        params = [match] + args
        if where:
            sql += " AND " + " AND ".join(where)
        if order == "rank":
            sql += " ORDER BY ts_rank(f.tsv, CAST(? AS tsquery)) DESC, f.rowid DESC"
            params.append(match)
        else:
            pg_newest = True
    elif use_fts:
        sql = (f"SELECT {cols}, snippet({FTS_TABLE}, -1, char(2), char(3), '…', 12) AS snip "
               f"FROM {FTS_TABLE} JOIN messages m ON m.id = {FTS_TABLE}.rowid "
               f"JOIN accounts a ON a.id = m.account_id WHERE {FTS_TABLE} MATCH ?")
        params = [match] + args
        if where:
            sql += " AND " + " AND ".join(where)
        sql += " ORDER BY rank" if order == "rank" else f" ORDER BY {_DATE_ORDER}"
    else:
        # Без FTS5: каждое слово — в теме или отправителе (LIKE по нижнему регистру).
        conds, params = [], []
        for word in _terms(query):
            conds.append("(ma_lower(COALESCE(m.subject,'')) LIKE ? OR ma_lower(COALESCE(m.from_addr,'')) LIKE ?)")
            like = f"%{word}%"
            params += [like, like]
        sql = (f"SELECT {cols}, '' AS snip FROM messages m JOIN accounts a ON a.id = m.account_id WHERE "
               + " AND ".join(conds + where))
        params += args
        sql += f" ORDER BY {_DATE_ORDER}"
    sql += " LIMIT ? OFFSET ?"
    params += [limit + 1, offset]
    try:
        if pg_newest:
            rows = _pg_newest(db, fcols, match, where, args, ids, offset + limit + 1)[offset:]
        else:
            rows = db.query(sql, tuple(params))
    except Exception as exc:  # noqa: BLE001 - синтаксис FTS5, который не удалось собрать
        from .errors import ValidationError
        raise ValidationError(f"Не удалось выполнить поиск: {exc}",
                              hint="Упростите запрос: слова через пробел, фраза — в кавычках.") from exc
    results = []
    for row in rows[:limit]:
        results.append({"id": row["id"], "account_id": row["account_id"], "account_name": row["account_name"],
                        "folder": row["folder"], "date": row["internaldate"], "subject": row["subject"] or "",
                        "from": row["from_addr"] or "", "has_attach": bool(row["has_attach"]),
                        "size": int(row["size"] or 0),
                        "snippet": (make_snippet({k: row["f_" + k] for k in _FIELDS}, query) if use_fts and pg
                                    else row["snip"] or "")})
    return {"results": results, "more": len(rows) > limit, "fts": use_fts, "offset": offset}
