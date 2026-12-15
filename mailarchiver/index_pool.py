"""Независимые обработчики векторного индекса без запуска планировщика и служебной очистки."""
from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
from pathlib import Path

from . import semantic
from .config import load_config
from .errors import ValidationError
from .service import Services


def partitions(conn):
    """Существующую таблицу не переписывать. На новом узле создать 8 секций."""
    conn.execute_raw("CREATE TABLE IF NOT EXISTS semantic_terms (term TEXT NOT NULL, message_id BIGINT NOT NULL "
                     "REFERENCES semantic_vectors(message_id) ON DELETE CASCADE, PRIMARY KEY(term,message_id)) "
                     "PARTITION BY HASH (term)")
    if conn.execute_raw("SELECT relkind FROM pg_class WHERE oid='semantic_terms'::regclass").fetchone()[0] == "p":
        for i in range(8):
            conn.execute_raw(f"CREATE TABLE IF NOT EXISTS semantic_terms_p{i} PARTITION OF semantic_terms "
                             f"FOR VALUES WITH (MODULUS 8, REMAINDER {i})")


def token():
    return secrets.token_hex(16)


def read(db, sql, params, owner):
    if not owner:
        return db.query(sql + "ORDER BY s.message_id LIMIT 25", params)
    # Транзакция завершается до токенизации и вызова модели. Время общее для всех узлов.
    with db.transaction() as conn:
        now = int(conn.execute_raw("SELECT EXTRACT(EPOCH FROM clock_timestamp())::bigint").fetchone()[0])
        conn.execute("DELETE FROM semantic_leases WHERE expires<=?", (now,))
        rows = conn.execute(sql + "AND NOT EXISTS (SELECT 1 FROM semantic_leases l WHERE l.message_id=s.message_id) "
                            "ORDER BY s.message_id LIMIT 8 FOR UPDATE OF s", params).fetchall()
        if rows:
            conn.executemany("INSERT INTO semantic_leases(message_id,owner,expires) VALUES(?,?,?)",
                             [(row["message_id"], owner, now+300) for row in rows])
    return rows


def finish(conn, mid, owner):
    # Если аренда перешла другому процессу, его результат нельзя перезаписать.
    return conn.execute("DELETE FROM semantic_leases WHERE message_id=? AND owner=?", (mid, owner)).rowcount == 1


def run(cfg, seconds, watch=False):
    if not cfg.db_url or not cfg.get("search", "distributed_vectors") or not Path(cfg.secret_key_path).is_file():
        raise ValidationError("Нужны настроенные PostgreSQL, search.distributed_vectors и ключ действующей службы.")
    svc = Services(cfg)
    try:
        while True:
            count = semantic.index(svc, helper=True, max_seconds=seconds)
            print(json.dumps({"indexed": count}), flush=True)
            if not watch:
                return 0
            if not count:
                time.sleep(5)
    finally:
        svc.db.close_all()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--seconds", type=int, default=300)
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args(argv)
    if not 1 <= args.seconds <= 86400:
        parser.error("--seconds 1…86400")
    try:
        return run(load_config(args.config, create_dirs=False), args.seconds, args.watch)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"Index worker stopped ({type(exc).__name__}).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
