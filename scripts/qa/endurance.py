"""Единый запуск изолированных испытаний архива на синтетических данных."""
from __future__ import annotations

import argparse
import io
import json
import os
import random
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))
from scripts.qa import archive_load, history_restore

# Данные, длительность одновременной работы и верхний предел времени этапа.
_STAGES = {
    "index-50m": ("index", 50_000_000, 0, 6 * 3600),
    "index-100m": ("index", 100_000_000, 0, 12 * 3600),
    "eml-1m": ("eml", 1_000_000, 0, 48 * 3600),
    "mixed-72h": ("mixed", 10_000, 72 * 3600, 74 * 3600),
    "small-index": ("index", 500, 0, 90),
    "small-eml": ("eml", 8, 0, 90),
    "small-mixed": ("mixed", 32, 0.4, 90),
}
_FULL = tuple(name for name in _STAGES if not name.startswith("small-"))
_PROFILES = {"smoke": tuple(name for name in _STAGES if name.startswith("small-")), "all": _FULL,
             **{name: (name,) for name in _FULL}}
_CHILD = ("import sys; sys.path.insert(0, sys.argv[1]); from scripts.qa.endurance import _worker; "
          "_worker(sys.argv[2], sys.argv[3])")


def _plan(area, stage, timeout):
    kind, rows, seconds, limit = _STAGES[stage]
    if kind == "index":
        space = archive_load.space_check(area, rows)
    else:
        space = history_restore.estimate(area, rows)
        space["required_inodes"] = rows * 3 + 1000
    return {**space, "stage": stage, "kind": kind, "duration_seconds": seconds,
            "timeout_seconds": min(timeout, limit) if timeout else limit}


def _mixed(area, rows, seconds):
    (area / "test.yaml").write_text("{}\n", encoding="utf-8")
    (area / "data").mkdir()
    svc = history_restore.setup(area)
    failed = threading.Event()
    rand = random.Random(42)

    def read(n):
        uid = rand.randint(1, rows)
        page = svc.db.messages_after_id(1, uid - 1, limit=50)
        if len(page) != min(50, rows - uid + 1) or page[0]["uid"] != uid:
            raise RuntimeError("Неверная страница")
        svc.store.verify_message(1, page[0])

    def write(n):
        uid = n % rows + 1
        flag = "" if n // rows % 2 else r"\Seen"
        with svc.db.transaction() as conn:
            updated = conn.execute("UPDATE messages SET flags=? WHERE account_id=1 AND uid=?", (flag, uid))
            if updated.rowcount != 1:
                raise RuntimeError("Не обновлена запись")
        if svc.db.scalar("SELECT flags FROM messages WHERE account_id=1 AND uid=?", (uid,)) != flag:
            raise RuntimeError("Не подтверждена транзакция")

    def snapshot(n):
        with closing(sqlite3.connect(str(area / "online.sqlite"))) as copy:
            svc.db.connect().backup(copy, pages=512, sleep=0.01)
            if (copy.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                    or copy.execute("SELECT COUNT(*) FROM messages").fetchone()[0] != rows):
                raise RuntimeError("Повреждение горячей копии")

    def loop(operation, delay):
        count = 0
        times: deque[float] = deque(maxlen=10_000)
        peak = 0.0
        try:
            while not failed.is_set() and (not count or time.monotonic() < stop):
                start = time.monotonic()
                operation(count)
                elapsed = (time.monotonic() - start) * 1000
                times.append(elapsed)
                peak = max(peak, elapsed)
                count += 1
                failed.wait(max(0, min(delay, stop - time.monotonic())))
        except BaseException:
            failed.set()
            raise
        return {"operations": count, "max_ms": round(peak, 3),
                "p95_ms": round(sorted(times)[int(len(times)*0.95)], 3) if times else None}

    try:
        history_restore._fill(svc, rows)
        begin = time.monotonic()
        stop = begin + seconds
        with ThreadPoolExecutor(max_workers=3) as pool:
            tasks = {"read": pool.submit(loop, read, 0.04), "write": pool.submit(loop, write, 0.1),
                     "snapshot": pool.submit(loop, snapshot, 300)}
            metrics = {name: job.result() for name, job in tasks.items()}
        elapsed = time.monotonic() - begin
        if (svc.db.scalar("PRAGMA quick_check") != "ok" or svc.db.count_messages(1) != rows
                or svc.db.message_totals_mismatch(1)):
            raise RuntimeError("Ошибка итоговой сверки индекса")
        for row in svc.db.messages_after_id(1, 0, limit=rows):
            svc.store.verify_message(1, row)
        return {"rows": rows, "seconds": elapsed, "quick_check": "ok", **metrics}
    finally:
        svc.db.close_all()


def _worker(name, directory):
    area = Path(directory)
    stage = _plan(area, name, None)
    if not stage["enough"]:
        raise RuntimeError("Недостаточно места для этапа")
    if stage["kind"] == "index":
        result = archive_load.benchmark(area, stage["rows"], 0)
    elif stage["kind"] == "eml":
        output = io.StringIO()
        with redirect_stdout(output):
            history_restore.benchmark(area, stage["rows"], True)
        result = json.loads(output.getvalue().splitlines()[-1])
    else:
        result = _mixed(area, stage["rows"], stage["duration_seconds"])
    with (area / "result.json").open("x", encoding="utf-8") as out:
        json.dump(result, out, allow_nan=False)


def _validate(stage, result):
    valid = result["rows"] == stage["rows"] and result["quick_check"] == "ok"
    if stage["kind"] == "index":
        valid = valid and result["rollback_ok"] is True and result["page_count"] >= 250
    elif stage["kind"] == "eml":
        valid = valid and result["validated_enospc"] is True and result["resumed"] == stage["rows"]
    else:
        valid = valid and result["seconds"] >= stage["duration_seconds"] and all(
            result[k]["operations"] > 0 for k in ("read", "write", "snapshot"))
    if not valid:
        raise RuntimeError("Неполное подтверждение результата испытания")


def _stop(process):
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:  # В Windows прерываем также вложенный имитатор аварии.
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    process.wait(timeout=30)


def _execute(stage, base):
    with tempfile.TemporaryDirectory(prefix="ma-endurance-", dir=base) as folder:
        area = Path(folder)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MAILARCHIVER_", "MA_", "PYTHON"))}
        env.update(TMPDIR=folder, TEMP=folder, TMP=folder, SQLITE_TMPDIR=folder)
        command = [sys.executable, "-I", "-B", "-c", _CHILD, str(_ROOT), stage["stage"], folder]
        deadline = time.monotonic() + stage["timeout_seconds"]
        with (area / "worker.log").open("wb") as log:
            process = subprocess.Popen(command, cwd=area, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                       stderr=subprocess.STDOUT, start_new_session=os.name == "posix")
            try:
                while True:
                    try:
                        status = process.wait(timeout=max(0, min(15, deadline - time.monotonic())))
                        break
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Исчерпан лимит времени этапа") from None
                        if shutil.disk_usage(area).free < 128 * 1024**2:
                            raise RuntimeError("Остановлено из-за нехватки места")
            finally:
                if process.poll() is None:
                    _stop(process)
        if status:
            with (area / "worker.log").open("rb") as logs:
                logs.seek(max(0, logs.seek(0, 2) - 2048))
                tail = logs.read().decode("utf-8", "replace").splitlines()
            raise RuntimeError(f"Код процесса {status}. " + (tail[-1][:400] if tail else "Нет отчёта"))
        result = json.loads((area / "result.json").read_bytes())
        _validate(stage, result)
        return result


def run(profile, base, *, execute=False, timeout=None):
    if profile not in _PROFILES or (timeout is not None and not 1 <= timeout <= 74 * 3600):
        raise ValueError("Неверный профиль или лимит времени")
    started = time.monotonic()
    report = {"format": 1, "profile": profile, "dry_run": not execute, "ok": False,
              "started_utc": datetime.now(timezone.utc).isoformat(), "stages": []}
    try:
        plan = [_plan(base, stage, timeout) for stage in _PROFILES[profile]]
        report["stages"] = plan
        report["required_bytes"] = max(s["required_bytes"] for s in plan)
        report["timeout_seconds"] = sum(s["timeout_seconds"] for s in plan)
        if not all(s["enough"] for s in plan):
            raise RuntimeError("Недостаточно свободного места или inode")
        if execute:
            for stage in plan:
                start = time.monotonic()
                stage["status"] = "running"
                try:
                    stage["result"] = _execute(stage, base)
                    stage["status"] = "passed"
                except BaseException:
                    stage["status"] = "failed"
                    raise
                finally:
                    stage["elapsed_seconds"] = round(time.monotonic() - start, 3)
        report["ok"] = True
    except (Exception, KeyboardInterrupt) as exc:
        report["error"] = type(exc).__name__
        report["detail"] = str(exc)
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=tuple(_PROFILES), default="smoke")
    parser.add_argument("--work-dir", type=Path, help="Существующий каталог на испытательном диске")
    parser.add_argument("--report", type=Path, help="Новый JSON-файл для отчёта")
    parser.add_argument("--timeout", type=int, help="Сократить лимит каждого этапа, секунды")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-space", action="store_true", help="Только оценить ресурсы, режим по умолчанию")
    mode.add_argument("--run", action="store_true", help="Запустить нагрузку")
    args = parser.parse_args(argv)
    base = (args.work_dir or Path(tempfile.gettempdir())).resolve()
    if not base.is_dir() or args.timeout is not None and not 1 <= args.timeout <= 74 * 3600:
        parser.error("Проверьте --work-dir и --timeout (1…266400 секунд)")
    try:
        # Не проводить многосуточный тест, если нельзя сохранить результат.
        output = args.report.open("x", encoding="utf-8") if args.report else None
        try:
            report = run(args.profile, base, execute=args.run, timeout=args.timeout)
            text = json.dumps(report, ensure_ascii=False, allow_nan=False)
            if output:
                output.write(text + "\n")
                output.flush()
                os.fsync(output.fileno())
            print(text)
            return 0 if report["ok"] else 1
        finally:
            if output:
                output.close()
    except OSError as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
