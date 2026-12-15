"""Испытание восстановления из реальных синтетических EML. Только временный каталог."""
from __future__ import annotations

import argparse
import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mailarchiver.config import load_config
from mailarchiver.errors import StorageError
from mailarchiver.models import Account
from mailarchiver.replica import history
from mailarchiver.service import Services
from mailarchiver.storage.maildir_store import MaildirStore


def setup(area):
    os.environ["MAILARCHIVER_DATA"] = str(area / "data")
    for key in ("MA_TEST_PG", "MAILARCHIVER_DATABASE_URL", "MAILARCHIVER_CONFIG"):
        os.environ.pop(key, None)
    svc = Services(load_config(str(area / "test.yaml")))
    svc.setup()
    return svc


def crash(area, rows, point):
    svc = setup(area)

    def stop_before_commit():
        if svc.db.connect().in_transaction and svc.db.count_messages(2) == rows:
            print("Все строки записаны, прерывание до COMMIT", flush=True)
            os._exit(83)
        return False

    history.restore(svc, area / "vault", 1, point, target_id=2, dry_run=False, cancelled=stop_before_commit)
    raise RuntimeError("Не удалось смоделировать отказ")


def estimate(area, rows, written=0):
    # Два Maildir, блоки версии, индексы и журнал. Для APFS лимит inode динамический.
    required = rows * 32768 + 1024**3 - written * 4096
    free = shutil.disk_usage(area).free
    nodes = os.statvfs(area) if hasattr(os, "statvfs") else None
    available = nodes.f_favail if nodes and nodes.f_files > 0 and nodes.f_favail >= 0 else None
    return dict(rows=rows, required_bytes=required, free_bytes=free, free_inodes=available,
                enough=free >= required and (available is None or available >= 3 * rows - written + 1000))


def _fill(svc, rows):
    for i in (1, 2):
        if svc.db.create_account(Account(name=str(i), host="example.test", username=str(i))) != i:
            raise RuntimeError("Нужна пустая тестовая база")
    # Эмулируем уже существующий ящик. Проверяется устойчивость именно возврата.
    svc.store.fsync = False
    part = []
    for uid in range(1, rows + 1):
        raw = f"From: user@example.test\r\nSubject: Letter {uid}\r\n\r\nMessage {uid}\r\n".encode()
        rel, digest, size = svc.store.store_message(1, "INBOX", "/", uid, raw)
        part.append((1, "INBOX", 1, uid, f"<{uid}@example.test>", size, "2026-01-01T00:00:00+00:00",
                     "", rel, digest, f"Letter {uid}", "user@example.test", 0))
        if len(part) == 1000 or uid == rows:
            if svc.db.add_message_index_batch(part) != len(part):
                raise RuntimeError("Ошибка создания исходного индекса")
            part.clear()
            if uid % 25000 == 0:
                print(f"Записано {uid} из {rows}", flush=True)
                if not estimate(svc.cfg.data_dir, rows, written=uid)["enough"]:
                    raise RuntimeError("Не хватает свободного места или свободных inode")
    svc.store.fsync = True


def _test_disk_limit(svc, rows, root, point):
    original = MaildirStore.store_message
    attempted = 0

    def failed(self, *args, **kwargs):
        nonlocal attempted
        attempted += 1
        if attempted > rows // 2:
            raise OSError(errno.ENOSPC, "Имитатор заполненного диска")
        return original(self, *args, **kwargs)

    with patch.object(MaildirStore, "store_message", failed):
        try:
            history.restore(svc, root, 1, point, target_id=2, dry_run=False)
        except (OSError, StorageError) as exc:
            if attempted != rows // 2 + 1 or "Имитатор" not in str(exc):
                raise
        else:
            raise RuntimeError("Нехватка места не обнаружена")
    if (svc.db.count_messages(2) or next(svc.store.iter_messages(2), None)
            or any(Path(svc.store.mail_root).rglob("journal.sqlite"))):
        raise RuntimeError("После отказа остались частичные данные")
    print("Проверка ENOSPC прошла", flush=True)


def benchmark(area, rows, disk_full):
    if not estimate(area, rows)["enough"]:
        raise RuntimeError("Недостаточно места для временных писем")
    (area / "test.yaml").write_text("{}\n", encoding="utf-8")
    (area / "data").mkdir()
    root = area / "vault"
    root.mkdir()
    svc = setup(area)
    try:
        begin = time.monotonic()
        _fill(svc, rows)
        point = history.capture(svc, root, 1)["point"]
        print(rows, "писем в проверенной копии", flush=True)
        if disk_full:
            _test_disk_limit(svc, rows, root, point)
        svc.db.close_all()
        child = subprocess.run([sys.executable, "-B", "-c",
                                "import sys; from pathlib import Path; from history_restore import crash; "
                                "crash(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3])",
                                str(area), str(rows), point], cwd=Path(__file__).resolve().parent,
                               timeout=max(1800, rows // 50))
        if child.returncode != 83 or svc.db.count_messages(2):
            raise RuntimeError("Не подтверждён откат незавершённой транзакции")
        result = history.restore(svc, root, 1, point, target_id=2, dry_run=False)
        count = sum(1 for _ in svc.store.iter_messages(2))
        if (result.get("resumed") != rows or count != rows or svc.db.count_messages(2) != rows
                or svc.db.message_totals_mismatch(2) or svc.db.scalar("PRAGMA quick_check") != "ok"):
            raise RuntimeError("Восстановление не прошло контрольные проверки")
        print(json.dumps(dict(rows=rows, resumed=result["resumed"], seconds=round(time.monotonic()-begin, 3),
                              validated_enospc=disk_full, quick_check="ok")), flush=True)
    finally:
        svc.db.close_all()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=500, help="От 1 до 1000000 писем")
    parser.add_argument("--check-space", action="store_true", help="Оценить место без создания архива")
    parser.add_argument("--disk-full", action="store_true", help="Дополнительно прервать запись ошибкой ENOSPC")
    args = parser.parse_args()
    if not 1 <= args.rows <= 1_000_000:
        parser.error("Допустимо от 1 до 1000000 писем")
    if args.check_space:
        report = estimate(tempfile.gettempdir(), args.rows)
        print(json.dumps(report))
        sys.exit(0 if report["enough"] else 1)
    with tempfile.TemporaryDirectory(prefix="ma-history-qa-") as tmp:
        benchmark(Path(tmp), args.rows, args.disk_full)
