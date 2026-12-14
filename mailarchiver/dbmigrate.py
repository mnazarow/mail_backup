"""
Перенос базы службы из SQLite в PostgreSQL (``mailarchiver db-migrate``, 1.24.0).

Порядок:

1. Схема файла SQLite обновляется до текущей версии (как при запуске службы), на
   время переноса файл закрыт для записи (``BEGIN IMMEDIATE``) — копируется
   согласованное состояние.
2. Назначение — выделенная пустая схема. Перезапись существующей схемы MailArchiver
   требует ``--force``. Посторонние таблицы и внешние зависимости запрещены всегда.
3. Все таблицы копируются одной транзакцией (``COPY``), внешние ключи проверяются в её
   конце, триггеры на время копирования выключены — счётчики и журналы переносятся как
   есть, а не пересчитываются. Индекс поиска переносится вместе с текстом: перечитывать
   письма не нужно.
4. Счётчики номеров (identity) выставляются за наибольший номер каждой таблицы.
5. Проверка: число строк каждой таблицы, а у писем ещё сумма размеров и наибольший номер
   должны совпасть.

Файл SQLite не меняется (кроме обновления схемы) и остаётся на месте: вернуться
можно, убрав ``database.url`` из настроек.
"""
from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .errors import ConfigError

#: Таблицы SQLite, которые не переносятся: служебные и теневые таблицы FTS5.
_FTS_TABLES = {"mail_fts", *("mail_fts_" + suffix for suffix in ("config", "content", "data", "docsize", "idx"))}
_INT_TYPES = ("bigint", "integer", "smallint")
_FLOAT_TYPES = ("double precision", "real", "numeric")


def _pg_columns(conn, schema: str) -> Dict[str, Dict[str, str]]:
    out: Dict[str, Dict[str, str]] = {}
    for table, column, dtype in conn.execute(
            "SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = %s "
            "ORDER BY table_name, ordinal_position", (schema,)).fetchall():
        out.setdefault(table, {})[column] = dtype
    return out


def _service_tables() -> set:
    """Список разрешённых таблиц из чистой установки, а не из переданных для переноса БД."""
    from . import search
    from .database import Database
    db = Database(":memory:", None, wal=False)
    try:
        db.init_schema()
        return {r[0] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")
                if not r[0].startswith("sqlite_") and r[0] not in _FTS_TABLES} | {search.FTS_TABLE}
    finally:
        db.close_all()


def _check_destination(conn, schema: str, allowed: set, *, force: bool) -> bool:
    """Проверить назначение до DDL и под блокировкой. True для уже установленной службы."""
    if schema in {"public", "information_schema"} or schema.startswith("pg_"):
        raise ConfigError("Укажите отдельную схему MailArchiver для переноса.")
    objects = conn.execute(
        "SELECT c.relname, c.relkind FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
        "ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relkind IN ('r','v','m','p','f')", (schema,)).fetchall()
    if not objects:
        # Даже без таблиц здесь могут находиться, например, чужие функции триггеров.
        if conn.execute(
                "SELECT 1 FROM pg_catalog.pg_depend d JOIN pg_catalog.pg_namespace n ON n.oid=d.refobjid "
                "WHERE d.refclassid='pg_catalog.pg_namespace'::regclass AND n.nspname=%s LIMIT 1",
                (schema,)).fetchone():
            raise ConfigError("Схема PostgreSQL не пуста. Выберите отдельную схему для переноса.")
        return False
    names = {name for name, _ in objects}
    if names - allowed or any(kind != "r" for _, kind in objects) or not {"accounts", "messages", "meta"} <= names:
        raise ConfigError(f"Схема «{schema}» содержит посторонние объекты или не принадлежит MailArchiver. "
                          "Укажите пустую схему, даже при --force.")
    if not force:
        raise ConfigError(f"Схема «{schema}» уже используется. Укажите пустую схему или --force для замены архива.")
    if not conn.execute(f"""SELECT 1 FROM "{schema}"."meta" WHERE key='schema_version'""").fetchone():
        raise ConfigError("Не удалось подтвердить принадлежность схемы MailArchiver.")
    if conn.execute(
            "SELECT 1 FROM pg_catalog.pg_inherits i JOIN pg_catalog.pg_class c "
            "ON c.oid IN (i.inhparent, i.inhrelid) JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=%s LIMIT 1", (schema,)).fetchone():
        raise ConfigError("В целевой схеме есть наследование таблиц. Выберите пустую схему.")
    if conn.execute(
            "SELECT 1 FROM pg_catalog.pg_constraint k JOIN pg_catalog.pg_class c ON c.oid=k.confrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "JOIN pg_catalog.pg_class r ON r.oid=k.conrelid "
            "WHERE n.nspname=%s AND k.contype='f' AND r.relnamespace<>n.oid LIMIT 1", (schema,)).fetchone():
        raise ConfigError("На таблицы архива ссылается другая схема. Выберите пустую схему.")
    return True


def _source_tables(conn, allowed: set) -> List[str]:
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
             if not r[0].startswith("sqlite_") and r[0] not in _FTS_TABLES]
    if set(names) - allowed:
        raise ConfigError("В исходной базе есть неизвестные таблицы. Неполный перенос отменён.")
    if not {"accounts", "messages", "meta"} <= set(names):
        raise ConfigError("Исходный файл не содержит базы MailArchiver.")
    return names


def _converter(dtype: str, fixed: List[int]):
    """Значение SQLite → значение для столбца PostgreSQL. SQLite хранит в столбце что угодно (в INTEGER —
    строку, в TEXT — число); то, что не переводится, становится NULL и считается в ``fixed``."""
    if dtype in _INT_TYPES:
        def conv(v):
            if v is None or isinstance(v, int):
                return v
            if isinstance(v, (bytes, bytearray)):
                fixed[0] += 1
                return None
            text = str(v).strip()
            try:
                # целое строкой — без float (точность больших чисел, 1.25.0), дробное — с отбрасыванием части
                return int(text) if re.fullmatch(r"[+-]?\d+", text) else int(float(text))
            except (TypeError, ValueError, OverflowError):
                fixed[0] += 1
                return None
        return conv
    if dtype in _FLOAT_TYPES:
        def conv(v):
            if v is None or isinstance(v, (int, float)):
                return v
            try:
                return float(v)
            except (TypeError, ValueError):
                fixed[0] += 1
                return None
        return conv
    if dtype == "bytea":
        def conv(v):
            if v is None or isinstance(v, (bytes, bytearray, memoryview)):
                return v
            return str(v).encode("utf-8")
        return conv

    def conv(v):
        if v is None:
            return None
        if isinstance(v, (bytes, bytearray)):
            v = bytes(v).decode("utf-8", "replace")
        v = v if isinstance(v, str) else str(v)
        if "\x00" in v:
            fixed[0] += 1                 # символ NUL в тексте PostgreSQL не хранит — убирается (и считается)
            return v.replace("\x00", "")
        return v
    return conv


def migrate(sqlite_path: str, url: str, *, force: bool = False,
            say: Optional[Callable[[str], None]] = None) -> Dict:
    """Перенести базу ``sqlite_path`` в PostgreSQL ``url``. Возвращает отчёт: таблицы, строки, проверка."""
    import os

    from . import pgcompat, search
    from .database import Database
    say = say or (lambda _msg: None)
    if not os.path.isfile(sqlite_path):
        raise ConfigError(f"Файл базы SQLite не найден: {sqlite_path}")
    if not pgcompat.is_url(url):
        raise ConfigError("Укажите адрес PostgreSQL: postgresql://пользователь:пароль@сервер:5432/база",
                          hint="Адрес — ключом --to, переменной MAILARCHIVER_DATABASE_URL или database.url в config.yaml.")
    import psycopg
    allowed = _service_tables()
    conninfo, schema = pgcompat.split_url(url)
    with psycopg.connect(conninfo) as preflight:
        existing = _check_destination(preflight, schema, allowed, force=force)
    # Пустой файл нельзя автоматически превращать в новую БД и переносить поверх рабочего архива.
    source = Path(sqlite_path).resolve().as_uri()
    probe = sqlite3.connect(source + "?mode=ro", uri=True, timeout=60)
    try:
        _source_tables(probe, allowed)
    finally:
        probe.close()
    started = time.time()
    say(f"Обновление схемы файла {sqlite_path} до текущей версии…")
    src = Database(sqlite_path, None)
    try:
        src.init_schema()
    finally:
        src.close_all()
    say(f"Схема в PostgreSQL ({pgcompat.redact(url)})…")
    dst = Database(url, None)
    try:
        # Не обновлять существующий архив до транзакции переноса, даже при --force.
        if not existing:
            dst.init_schema()
        engine = dst._pg
        schema = engine.schema
        sconn = sqlite3.connect(source + "?mode=rw", uri=True, timeout=60)
        try:
            sconn.execute("BEGIN IMMEDIATE")       # служба не допишет ничего, пока идёт перенос
            report = _copy(sconn, engine, schema, allowed=allowed, force=force, say=say)
            sconn.rollback()
        finally:
            sconn.close()
        report["seconds"] = round(time.time() - started, 1)
        report["schema"] = schema
        report["fts_rows"] = report.get("fts_rows", 0)
        report["ok"] = not report["verify"]
        if search.FTS_TABLE not in report["tables"]:
            report["tables"][search.FTS_TABLE] = report["fts_rows"]
        return report
    finally:
        dst.close_all()


def _copy(sconn, engine, schema: str, *, allowed: set, force: bool, say) -> Dict:
    from . import search
    pool = engine.pool()
    tables_src = _source_tables(sconn, allowed)
    out: Dict = {"tables": {}, "skipped": [], "fixed": 0}
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (engine.write_key,))
            conn.execute(f'SET LOCAL search_path = "{schema}", public')
            pg_cols = _pg_columns(conn, schema)
            if set(pg_cols) != allowed or set(tables_src) != allowed - {search.FTS_TABLE}:
                raise ConfigError("Состав таблиц не совпадает. Выберите новую пустую схему для переноса.")
            names = ", ".join(f'ONLY "{schema}"."{t}"' for t in sorted(pg_cols))
            conn.execute(f"LOCK TABLE {names} IN ACCESS EXCLUSIVE MODE")
            _check_destination(conn, schema, allowed, force=True)
            for table in tables_src:
                have = {r[1] for r in sconn.execute(f'PRAGMA table_info("{table}")')}
                if have != set(pg_cols[table]):
                    raise ConfigError(f"Состав столбцов таблицы {table} не совпадает. Перенос отменён.")
            if not force:
                for table in pg_cols:
                    if table != "meta" and conn.execute(f'SELECT 1 FROM "{schema}"."{table}" LIMIT 1').fetchone():
                        raise ConfigError(f"В схеме «{schema}» появились данные. Перенос отменён.")
            conn.execute("SET CONSTRAINTS ALL DEFERRED")
            # RESTRICT запрещает очистку зависимых таблиц, даже если зависимость появилась после проверки.
            conn.execute(f"TRUNCATE {names} RESTART IDENTITY RESTRICT")
            for table in pg_cols:
                conn.execute(f'ALTER TABLE "{schema}"."{table}" DISABLE TRIGGER USER')
            for table in tables_src:
                cols = list(pg_cols[table])
                fixed = [0]
                convs = [_converter(pg_cols[table][c], fixed) for c in cols]
                quoted = ", ".join(f'"{c}"' for c in cols)
                n = 0
                with conn.cursor().copy(f'COPY "{schema}"."{table}" ({quoted}) FROM STDIN') as cp:
                    for row in sconn.execute(f'SELECT {quoted} FROM "{table}"'):
                        cp.write_row([f(v) for f, v in zip(convs, row)])
                        n += 1
                out["tables"][table] = n
                out["fixed"] += fixed[0]
                say(f"  {table}: {n}")
            out["fts_rows"] = _copy_fts(sconn, conn, schema, say)
            conn.execute("SET CONSTRAINTS ALL IMMEDIATE")      # проверка внешних ключей — здесь, до включения триггеров
            for table in pg_cols:
                conn.execute(f'ALTER TABLE "{schema}"."{table}" ENABLE TRIGGER USER')
            out["tables"][search.FTS_TABLE] = out["fts_rows"]
            out["verify"] = _verify(sconn, conn, out["tables"])
            if out["verify"]:
                raise ConfigError("Проверка переноса не прошла. Изменения отменены. " + ", ".join(out["verify"]))
            # счётчики номеров: за наибольший номер — и за наибольший выданный в SQLite (sqlite_sequence помнит
            # номера удалённых последних строк: проверка целостности аудита на них опирается)
            try:
                seqs = dict(sconn.execute("SELECT name, seq FROM sqlite_sequence").fetchall())
            except sqlite3.Error:
                seqs = {}
            for table, cols in pg_cols.items():
                if "id" not in cols:
                    continue
                seq_name = conn.execute("SELECT pg_get_serial_sequence(%s, 'id')", (f'"{schema}"."{table}"',)).fetchone()[0]
                if not seq_name:
                    continue
                top = max(int(conn.execute(f'SELECT COALESCE(MAX(id), 0) FROM "{schema}"."{table}"').fetchone()[0]),
                          int(seqs.get(table) or 0))
                if top > 0:
                    conn.execute("SELECT setval(%s, %s, true)", (seq_name, top))
    return out


def _copy_fts(sconn, conn, schema: str, say) -> int:
    """Индекс поиска: текст из FTS5, слова — заново (tsvector)."""
    from . import search
    try:
        rows = sconn.execute(f"SELECT rowid, subject, addrs, attach, body FROM {search.FTS_TABLE}")
    except sqlite3.Error:
        return 0                                    # SQLite без FTS5: индекс построится заново
    conv = _converter("text", [0])
    n = 0
    with conn.cursor().copy(f'COPY "{schema}"."{search.FTS_TABLE}" (rowid, subject, addrs, attach, body, tsv) '
                            f"FROM STDIN") as cp:
        for rowid, *fields in rows:
            fields = [conv(v) or "" for v in fields]
            cp.write_row([rowid, *fields, search.tsvector_text(dict(zip(search._FIELDS, fields)))])
            n += 1
    say(f"  индекс поиска: {n}")
    return n


def _verify(sconn, conn, tables: Dict[str, int]) -> List[str]:
    """Проверить обе базы под теми же блокировками, пока изменения ещё можно откатить."""
    from . import search
    problems: List[str] = []
    for table, copied in tables.items():
        if table == search.FTS_TABLE and not sconn.execute(
                "SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            want = 0
        else:
            want = sconn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        got = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        if not want == got == copied:
            problems.append(f"{table}: в SQLite {want}, перенесено {copied}, в PostgreSQL {got}")
    sql = "SELECT COALESCE(SUM(size), 0), COALESCE(MAX(id), 0) FROM messages"
    want = tuple(sconn.execute(sql).fetchone())
    got = tuple(conn.execute(sql).fetchone())
    if want != got:
        problems.append(f"messages: сумма размеров/наибольший номер {want} ≠ {got}")
    return problems
