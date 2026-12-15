"""Нагрузка на настоящий индекс SQLite с синтетическими строками без чтения и записи писем."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mailarchiver.database import Database
from mailarchiver.models import Account
from mailarchiver.security import SecretBox


def batch(aid, start, end):
    for uid in range(start, end):
        # Два одинаковых письма в каждом десятке.
        i = uid - int(uid % 10 == 0)
        yield (aid, "INBOX", 1, uid, f"<{i}@example.test>", 8192, "2026-01-01T12:00:00+00:00",
               "", f"INBOX/cur/{uid}.eml", hashlib.sha256(str(i).encode()).hexdigest(),
               f"Вопрос №{i}", f"sender{i % 2000}@example.test", int(i % 3 == 0))


def check_crash(path):
    # Дочерний процесс обрывается между записью и COMMIT. Имя файла задаётся только родителем.
    code = """import os,sqlite3,sys
db=sqlite3.connect(sys.argv[1])
db.execute("BEGIN IMMEDIATE")
db.execute("DELETE FROM messages WHERE id <= 3000")
os._exit(83)
"""
    child = subprocess.run([sys.executable, "-I", "-c", code, str(path)], timeout=90)
    if child.returncode != 83:
        raise RuntimeError("Не удалось воспроизвести аварийное завершение")


def space_check(area, rows):
    # При 10 млн строк на схеме 1.27.2 измерено около 575 байт на строку.
    # Оставляем запас для индексов, журнала и временных файлов SQLite.
    required = rows * 1024 + 1024**3
    available = shutil.disk_usage(area).free
    return dict(rows=rows, required_bytes=required, free_bytes=available, enough=available >= required)


def _require_space(area, remaining):
    space = space_check(area, remaining)
    if not space["enough"]:
        raise RuntimeError(f"Для теста нужно ещё {space['required_bytes']} байт, доступно {space['free_bytes']}")


def benchmark(area, rows, hours):
    _require_space(area, rows)
    path = area / "synthetic.db"
    secret = SecretBox(os.urandom(32))
    db = Database(str(path), secret)
    try:
        db.init_schema()
        aid = db.create_account(Account(name="Load", host="example.test", username="load"))
        start = time.monotonic()
        for n in range(1, rows + 1, 2000):
            if n > 1 and (n - 1) % 100000 == 0:
                _require_space(area, rows - n + 1)
            part = list(batch(aid, n, min(rows + 1, n + 2000)))
            if db.add_message_index_batch(part) != len(part):
                raise RuntimeError("Пачка записана не целиком")
            if (n - 1) % 500000 == 0 and n > 1:
                print(n-1, "rows", round(time.monotonic()-start, 1), "s", file=sys.stderr, flush=True)
        elapsed = time.monotonic() - start
        db.close_all()
        check_crash(path)
        db = Database(str(path), secret)
        if db.add_message_index_batch(part) or db.scalar("SELECT COUNT(*) FROM messages") != rows:
            raise RuntimeError("Повторная запись породила дубликат или потеряны данные")
        if db.message_totals_mismatch(aid):
            raise RuntimeError("Счётчики писем расходятся с таблицей")
        stop = time.monotonic() + hours * 3600
        sample: deque[float] = deque(maxlen=10000)
        rand = random.Random(42)
        count = 0
        while count < 250 or time.monotonic() < stop:
            uid = rand.randrange(1, rows + 1)
            before = time.perf_counter_ns()
            page = db.messages_after_id(aid, uid-1, limit=50)
            sample.append((time.perf_counter_ns()-before)/1_000_000)
            if len(page) != min(rows-uid+1, 50) or page[0]["uid"] != uid:
                raise RuntimeError("Неверная страница писем")
            count += 1
            if count % 500 == 0:
                _require_space(area, 0)
                db.close_all()
                db = Database(str(path), secret)
                if db.count_messages(aid) != rows:
                    raise RuntimeError("Число писем изменилось после открытия базы")
            if count >= 250 and hours:
                time.sleep(0.05)
        if db.scalar("PRAGMA quick_check") != "ok":
            raise RuntimeError("Повреждение базы после аварии")
        return dict(rows=rows, seconds=round(elapsed, 3), rows_per_second=round(rows/elapsed),
                    page_count=count, page_p95_ms=round(sorted(sample)[int(len(sample) * .95)], 3),
                    db_bytes=path.stat().st_size, rollback_ok=True, quick_check="ok")
    finally:
        db.close_all()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=1000, help="1…100000000")
    parser.add_argument("--check-space", action="store_true", help="только оценить диск без записи базы")
    parser.add_argument("--hours", type=float, default=0, help="циклическое чтение после записи, до 72 часов")
    args = parser.parse_args()
    if not 1 <= args.rows <= 100_000_000 or not 0 <= args.hours <= 72:
        parser.error("Проверьте --rows и --hours")
    with tempfile.TemporaryDirectory(prefix="ma-load-") as tmp:
        print(json.dumps(space_check(Path(tmp), args.rows) if args.check_space
                         else benchmark(Path(tmp), args.rows, args.hours)))
