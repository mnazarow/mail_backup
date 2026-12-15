"""
Менеджер очереди заданий: пул воркеров, приоритеты, лимит одновременных
заданий, взаимоисключение работы с локальной копией одного ящика, отмена,
повторные попытки, уведомления.

Устройство:
  * поток-поллер регулярно берёт из БД следующее подходящее задание и отдаёт
    его в пул потоков (ThreadPoolExecutor);
  * каждое задание выполняется синхронно в своём потоке (IMAP-библиотека
    синхронна) и сообщает прогресс в БД;
  * отложенный повтор хранится в БД (``jobs.run_after``): задание ждёт в
    статусе «в очереди», отмена на нём работает, а перезапуск службы его не
    теряет;
  * состояние выполняющихся заданий также хранится в памяти для быстрого
    отображения «текущих операций» в веб-интерфейсе.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from ..errors import JobCancelled, MailArchiverError, ValidationError
from ..logging_setup import get_logger, job_log_scope
from ..models import JobStatus, JobType
from ..util import clamp

log = get_logger("queue")

#: Задания, работающие с локальной копией ящика. Два таких задания по одному
#: ящику одновременно не запускаются: бэкап, очистка и перешифровка иначе
#: работали бы с одними и теми же файлами и строками индекса наперегонки
#: (удалённое письмо оставалось сиротой, бэкап качал всё дважды).
LOCAL_JOB_TYPES = (JobType.HISTORY, JobType.NATIVE, JobType.BACKUP, JobType.RETENTION, JobType.STORAGE_CONVERT, JobType.VERIFY,
                   JobType.EXPORT, JobType.ANALYZE, JobType.RESTORE,
                   JobType.QUARANTINE_CHECK, JobType.QUARANTINE_RESCUE,
                   # импорт .pst в локальную копию сам выдаёт письмам номера в индексе:
                   # два импорта в один ящик разом выдали бы одинаковые
                   JobType.IMPORT_PST)
#: Задания, которые не запускаются параллельно сами с собой.
SINGLETON_JOB_TYPES = (JobType.SYNC_EMPLOYEES, JobType.CHECK_LOGINS, JobType.REPLICATE, JobType.COLD,
                       JobType.DB_SNAPSHOT, JobType.SEARCH_INDEX, JobType.DEDUP_REPORT,
                       JobType.BACKUP_ALL, JobType.SEARCH_REINDEX, JobType.FOLDERS_CHECK,
                       JobType.AXIGEN_SYNC, JobType.AXIGEN_ACTION, JobType.SERVER_ACTION, JobType.SERVER_SYNC,
                       JobType.REPLY_INDEX)
#: О каких заданиях не слать уведомления (служебные, по кнопке).
_QUIET_TYPES = (JobType.TEST, JobType.CHECK_LOGINS, JobType.SEARCH_INDEX, JobType.DEDUP_REPORT,
                JobType.QUARANTINE_CHECK, JobType.FOLDERS_CHECK, JobType.SEARCH_REINDEX, JobType.REPLY_INDEX)


_BACKGROUND = frozenset((JobType.SEARCH_INDEX, JobType.SEARCH_ATTACH, JobType.SEARCH_REINDEX,
                         JobType.DEDUP_REPORT, JobType.REPLY_INDEX, JobType.ANALYZE,
                         JobType.EXPORT, JobType.CASE_EXPORT, JobType.STORAGE_CONVERT, JobType.VERIFY))


def _skip(svc, running, size):
    """Лимиты выдачи, без остановки работающих заданий. В пуле всегда доступно хотя бы одно место для фона."""
    kinds = [info["type"] for info in running]
    skip = set(SINGLETON_JOB_TYPES).intersection(kinds)
    # Массовый сброс и повторное чтение одних и тех же вложений несовместимы.
    readers = {JobType.SEARCH_REINDEX, JobType.SEARCH_INDEX, JobType.SEARCH_ATTACH}
    if readers.intersection(kinds):
        skip.update(readers)
    limit = min(size, int(svc.cfg.get("backup", "background_slots", 0)) or size)
    if svc.cfg.get("backup", "adaptive_slots", False):
        limit = min(limit, max(1, size-1))
        try:
            load = os.getloadavg()[0] / (os.cpu_count() or 1)
        except (AttributeError, OSError):
            load = 0
        if load >= 0.85:
            limit = max(1, limit // 2)
    if sum(kind in _BACKGROUND for kind in kinds) >= max(1, limit):
        skip.update(_BACKGROUND)
    return sorted(skip)


class QueueManager:
    def __init__(self, services) -> None:
        self.services = services
        self.db = services.db
        self._stop = threading.Event()
        self._shutting_down = threading.Event()
        self._poller: Optional[threading.Thread] = None
        self._executor: Optional[ThreadPoolExecutor] = None
        self._pool_size = 0                   # фактический размер пула (настройка могла измениться)
        self._running: Dict[int, dict] = {}   # job_id -> {account_id, type, started}
        self._to_requeue: Dict[int, dict] = {}  # job_id -> как вернуть в очередь после снятия с учёта
        self._unsettled: Dict[int, Optional[dict]] = {}  # итог не записался в базу — доводит поллер
        # Ящики, которые сейчас обрабатывает задание без своего ящика (копирование
        # всех ящиков по очереди): account_id -> id задания. Пока ящик занят,
        # другие задания по нему не запускаются — как если бы по ящику шло своё.
        self._held: Dict[int, int] = {}
        self._lock = threading.Lock()
        # Выбор задания из очереди и занятие ящика последовательным копированием
        # взаимно исключаются: иначе между «ящик свободен?» и «занять» поллер
        # успел бы запустить по нему второе задание.
        self._claim_lock = threading.Lock()
        self._wake = threading.Event()
        # сверка «выполняется» в базе с тем, что очередь выполняет на самом деле
        self._orphan_seen: set = set()
        self._orphan_checked = 0.0

    # -- параметры (устойчивы к некорректным значениям настроек) -------------
    def max_workers(self) -> int:
        try:
            return int(clamp(int(self.services.rt("backup", "max_concurrent_jobs") or 2), 1, 16))
        except (ValueError, TypeError):
            return 2

    def per_account_limit(self) -> int:
        """Сохранено для совместимости: с локальной копией ящика всегда работает одно задание."""
        return 1

    def is_shutting_down(self) -> bool:
        return self._shutting_down.is_set()

    # -- жизненный цикл ------------------------------------------------------
    def start(self) -> None:
        self._stop.clear()
        self._shutting_down.clear()
        workers = self.max_workers()
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="job")
        self._pool_size = workers
        self._poller = threading.Thread(target=self._poll_loop, name="queue-poller", daemon=True)
        self._poller.start()
        log.info("Очередь запущена (воркеров: %s).", workers)

    def stop(self, timeout: float = 20.0) -> None:
        """Остановить очередь при остановке службы.

        Выполняющимся заданиям подаётся сигнал «служба останавливается» — НЕ
        отмена: задание, прерванное так, возвращается в очередь и продолжится
        после запуска. Раньше остановка ставила тот же флаг, что кнопка
        «Отмена», и ночные бэкапы после обновления значились «отменёнными
        пользователем» и не возобновлялись.
        """
        self._shutting_down.set()
        self._stop.set()
        self._wake.set()
        if self._poller:
            self._poller.join(timeout=5)
        if self._executor:
            self._executor.shutdown(wait=False, cancel_futures=True)
            deadline = time.time() + max(0.0, timeout)
            while time.time() < deadline:
                with self._lock:
                    if not self._running:
                        break
                time.sleep(0.2)
            with self._lock:
                stuck = list(self._running.keys())
            if stuck:
                log.warning("Задания не успели остановиться за %s с: %s — они продолжатся после "
                            "запуска службы.", timeout, stuck)
        log.info("Очередь остановлена.")

    # -- публичный API -------------------------------------------------------
    def enqueue(self, job_type: str, account_id: Optional[int], params: Optional[dict] = None,
                priority: int = 5, max_attempts: int = 1, created_by: str = "") -> int:
        job_id = self.db.enqueue_job(job_type, account_id, params or {}, priority, max_attempts, created_by)
        self._wake.set()
        log.info("Задание #%s (%s) поставлено в очередь.", job_id, job_type)
        return job_id

    def cancel(self, job_id: int) -> None:
        self.db.request_cancel(job_id)
        row = self.db.get_job(job_id)
        with self._lock:
            active = job_id in self._running
        if row is not None and row["status"] == JobStatus.QUEUED and not active:
            # Задание ещё (или снова — ждёт повтора) в очереди: обработчика,
            # который увидел бы флаг отмены, нет — завершаем его сразу.
            self.db.finish_job(job_id, JobStatus.CANCELLED, error="Отменено пользователем")
            self.db.add_job_event(job_id, "WARNING", "Задание отменено до начала выполнения.")
            log.info("Задание #%s отменено (стояло в очереди).", job_id)
            return
        log.info("Запрошена отмена задания #%s.", job_id)

    def retry(self, job_id: int) -> None:
        """Ручной «Повторить»: снова все попытки и снятый флаг отмены."""
        row = self.db.get_job(job_id)
        if row is not None and row["type"] == JobType.CASE_EXPORT:
            raise ValidationError("Запустите новую выгрузку из дела: состав выдачи и пароль относятся к одному заданию.")
        if row is not None and row["type"] in JobType.NOT_RESUMABLE:
            raise ValidationError(JobType.NO_RETRY_TEXT)
        if row is not None and row["type"] == JobType.BACKUP and row["status"] == JobStatus.SUCCESS:
            # Удачно законченную копию «с нуля» «Повторить» пересоздаёт заново, а не
            # «продолжает» (задание, прерванное сбоем, по-прежнему продолжается).
            for mark in self.db.query("SELECT key FROM meta WHERE key LIKE ?", (f"rebuild_full_done:{int(job_id)}:%",)):
                self.db.delete_meta(mark["key"])
        if row is not None and row["type"] == JobType.BACKUP_ALL:
            self._restart_sequence_window(int(job_id))
        if row is not None and row["type"] == JobType.REPLICATE:
            from ..replica.runner import take_deletion_grant
            take_deletion_grant(self.db, row)
        self.db.requeue_job(job_id, reset_attempts=True, clear_cancel=True)
        self._wake.set()

    def _restart_sequence_window(self, job_id: int) -> None:
        """Ручной повтор прохода «все ящики по очереди»: предел «не начинать после»
        считается заново от времени повтора, а не от давнего запуска по расписанию
        (иначе повтор в 09:00 прохода с пределом 07:00 сразу заканчивался, не
        скопировав ни одного ящика). Ящики, уже скопированные этим проходом,
        повторно не копируются."""
        from .jobs import _SEQ_RETRY, _SEQ_STATE
        self.db.set_meta(f"{_SEQ_RETRY}{job_id}", datetime.now(timezone.utc).isoformat())
        key = f"{_SEQ_STATE}{job_id}"
        raw = self.db.get_meta(key)
        if not raw:
            return
        try:
            state = json.loads(raw) or {}
        except (TypeError, ValueError):
            return
        if isinstance(state, dict) and ("deadline" in state or "started" in state):
            state.pop("deadline", None)
            state.pop("started", None)
            self.db.set_meta(key, json.dumps(state, ensure_ascii=False))

    # -- ящики, занятые последовательным копированием -------------------------
    def acquire_account(self, account_id: int, job_id: int) -> bool:
        """Занять ящик для задания без своего ящика (копирование всех по очереди).

        False — по ящику уже выполняется другое задание с его локальной копией
        (или его занял кто-то ещё): тогда ящик нужно обработать позже.
        """
        with self._claim_lock:
            with self._lock:
                for jid, info in self._running.items():
                    if (jid != job_id and info.get("account_id") == account_id
                            and info.get("type") in LOCAL_JOB_TYPES):
                        return False
                holder = self._held.get(account_id)
                if holder is not None and holder != job_id:
                    return False
                self._held[account_id] = job_id
        return True

    def release_account(self, account_id: int, job_id: Optional[int] = None) -> None:
        """Освободить ящик: отложенные по нему задания снова можно запускать."""
        with self._lock:
            if job_id is None or self._held.get(account_id) == job_id:
                self._held.pop(account_id, None)
        self._wake.set()

    def held_accounts(self) -> Dict[int, int]:
        """Ящики, занятые сейчас последовательным копированием: {account_id: id задания}."""
        with self._lock:
            return dict(self._held)

    def running_ids(self) -> List[int]:
        with self._lock:
            return list(self._running.keys())

    def running_snapshot(self) -> List[dict]:
        with self._lock:
            return [dict(id=jid, **info) for jid, info in self._running.items()]

    # -- цикл поллера --------------------------------------------------------
    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            submitted = False
            try:
                if self._unsettled:
                    self._settle_pending()
                self._reconcile_running()
                self._maybe_resize_pool()
                while not self._stop.is_set():
                    with self._claim_lock:
                        with self._lock:
                            # свободные слоты считаем по ФАКТИЧЕСКОМУ размеру пула
                            free = self._pool_size - len(self._running)
                            busy = sorted({info["account_id"] for info in self._running.values()
                                           if info.get("account_id") is not None
                                           and info.get("type") in LOCAL_JOB_TYPES} | set(self._held))
                            skipped = _skip(self.services, self._running.values(), self._pool_size)
                        if free <= 0:
                            break
                        job = self.db.claim_next_job_filtered(
                            "worker", busy_accounts=busy, local_types=LOCAL_JOB_TYPES,
                            skip_types=skipped)
                        if job is None:
                            break
                        self._submit(job)
                    submitted = True
            except Exception:  # noqa: BLE001
                log.exception("Ошибка в цикле поллера очереди")
            if not submitted:
                self._wake.wait(timeout=1.0)
                self._wake.clear()

    #: Как часто сверять задания «выполняется» в базе с выполняемыми очередью (секунды).
    RECONCILE_EVERY_S = 60.0

    def _reconcile_running(self) -> None:
        """Задание «выполняется» в базе, а очередь его не выполняет (сбой учёта, сорвавшаяся запись) —
        вернуть в очередь, а не держать «выполняется» до перезапуска службы: по ящику с таким заданием
        не запускались бы копии. Задание признаётся потерянным, только если так было на двух сверках
        подряд — мгновения между снятием с учёта и записью итога сверка не трогает."""
        now = time.monotonic()
        if now - self._orphan_checked < self.RECONCILE_EVERY_S:
            return
        self._orphan_checked = now
        rows = self.db.query("SELECT id FROM jobs WHERE status=?", (JobStatus.RUNNING,))
        with self._lock:
            known = set(self._running) | set(self._unsettled) | set(self._to_requeue)
        candidates = {int(r["id"]) for r in rows} - known
        confirmed = candidates & self._orphan_seen
        self._orphan_seen = candidates - confirmed
        if confirmed:
            log.warning("Задания %s числились выполняющимися, но очередь их не выполняла — возвращены в "
                        "очередь.", sorted(confirmed))
            self.db.reset_orphan_jobs(only_ids=sorted(confirmed))

    def _maybe_resize_pool(self) -> None:
        """Привести размер пула к текущей настройке (только когда он свободен)."""
        desired = self.max_workers()
        with self._lock:
            if desired == self._pool_size or self._running:
                return
        old = self._executor
        self._executor = ThreadPoolExecutor(max_workers=desired, thread_name_prefix="job")
        with self._lock:
            self._pool_size = desired
        if old is not None:
            old.shutdown(wait=False)
        log.info("Размер пула воркеров изменён: %s.", desired)

    def _submit(self, job) -> None:
        job_id = job["id"]
        info = {"account_id": job["account_id"], "type": job["type"], "started": time.time()}
        with self._lock:
            self._running[job_id] = info
        job_dict = {k: job[k] for k in job.keys()}
        future = self._executor.submit(self._run_job, job_dict)
        future.add_done_callback(lambda f, jid=job_id: self._on_done(jid, f))

    def _on_done(self, job_id: int, future) -> None:
        # Снимаем задание с учёта и ТОЛЬКО ПОТОМ возвращаем его в очередь —
        # иначе поллер мог бы захватить его вторым воркером до снятия.
        with self._lock:
            info = self._running.pop(job_id, None) or {}
            requeue = self._to_requeue.pop(job_id, None)
            # Задание, занимавшее ящики (копирование по очереди), могло упасть,
            # не освободив текущий: освобождаем всё, что за ним числится.
            for account_id in [a for a, holder in self._held.items() if holder == job_id]:
                self._held.pop(account_id, None)
        if future.cancelled():
            # Так и не начато (остановка службы): в базе оно «выполняется» и вернётся в очередь при запуске.
            self._wake.set()
            return
        exc = future.exception()
        if exc:
            with job_log_scope(info.get("type")):
                log.error("Задание #%s завершилось необработанной ошибкой: %s", job_id, exc)
        try:
            self._settle(job_id, requeue)
        except Exception:  # noqa: BLE001
            # База не приняла итог (нет места, занята): запомним и доведём позже — иначе задание
            # навсегда осталось бы «выполняется», и расписание этого ящика молча пропускалось бы.
            log.exception("Не удалось записать итог задания #%s — повторю позже", job_id)
            with self._lock:
                self._unsettled[job_id] = requeue
        self._wake.set()

    #: Чем заканчивается задание, итог которого не удалось записать вовремя.
    LOST_RESULT_TEXT = ("Итог задания не удалось записать в базу (она была занята или кончилось место на диске). "
                        "Что успело выполниться — в событиях задания и в журнале службы; запустите задание снова.")

    def _settle(self, job_id: int, requeue: Optional[dict]) -> None:
        """Довести состояние закончившего работу задания в базе: вернуть в очередь либо, если обработчик
        вышел, а в базе оно всё ещё «выполняется» (запись итога сорвалась), закрыть как неудачное."""
        if requeue is not None:
            self.db.requeue_job(job_id, run_after=requeue.get("run_after"),
                                refund_attempt=bool(requeue.get("refund")))
            return
        row = self.db.get_job(job_id)
        if row is not None and row["status"] == JobStatus.RUNNING:
            self.db.finish_job(job_id, JobStatus.FAILED, error=self.LOST_RESULT_TEXT)
            self.db.add_job_event(job_id, "ERROR", self.LOST_RESULT_TEXT)
            log.error("Задание #%s: итог не был записан — закрыто как неудачное.", job_id)

    def _settle_pending(self) -> None:
        """Повторить запись итогов, не удавшуюся в ``_on_done`` (вызывается из цикла поллера)."""
        with self._lock:
            pending = dict(self._unsettled)
        for job_id, requeue in pending.items():
            try:
                self._settle(job_id, requeue)
            except Exception as exc:  # noqa: BLE001
                log.warning("Итог задания #%s всё ещё не записан: %s", job_id, exc)
                continue
            with self._lock:
                self._unsettled.pop(job_id, None)

    # -- выполнение задания --------------------------------------------------
    def _run_job(self, job: dict) -> None:
        # всё, что задание пишет в журнал, помечается его видом (кому что показывать — web/api.py: /logs)
        with job_log_scope(job["type"]):
            self._run_job_scoped(job)

    def _run_job_scoped(self, job: dict) -> None:
        from .jobs import HANDLERS, JobContext  # локальный импорт против циклов
        job_id = job["id"]
        job_type = job["type"]
        try:
            params = json.loads(job["params"] or "{}")
        except json.JSONDecodeError:
            params = {}
        ctx = JobContext(self.services, job_id, job_type, job["account_id"], params)
        handler = HANDLERS.get(job_type)
        if handler is None:
            self.db.finish_job(job_id, JobStatus.FAILED, error=f"Неизвестный тип задания: {job_type}")
            return
        try:
            result = handler(ctx)
            final = result.get("final_status", JobStatus.SUCCESS)
            self.db.finish_job(job_id, final, result)
            log.info("Задание #%s (%s) завершено: %s", job_id, job_type, final)
            self._after_final(job, final, result.get("summary") or "", result.get("hint"), result)
        except JobCancelled as exc:
            if self._shutting_down.is_set() and not self.db.is_cancel_requested(job_id) \
                    and job_type in JobType.NOT_RESUMABLE:
                self.db.add_job_event(job_id, "ERROR", JobType.NOT_RESUMED_TEXT)
                self.db.finish_job(job_id, JobStatus.FAILED, error=JobType.NOT_RESUMED_TEXT)
                return
            if self._shutting_down.is_set() and not self.db.is_cancel_requested(job_id):
                # Не отмена пользователем, а остановка службы: задание вернётся
                # в очередь (без траты попытки) и продолжится после запуска.
                self.db.add_job_event(job_id, "WARNING", "Служба останавливается — задание прервано и "
                                                         "продолжится после её запуска.")
                with self._lock:
                    self._to_requeue[job_id] = {"refund": True}
                log.info("Задание #%s прервано остановкой службы и вернётся в очередь.", job_id)
                return
            self.db.add_job_event(job_id, "WARNING", str(exc.message if hasattr(exc, "message") else exc))
            self.db.finish_job(job_id, JobStatus.CANCELLED, error=exc.message)
            log.info("Задание #%s отменено.", job_id)
        except MailArchiverError as exc:
            self._handle_failure(job_id, job, exc, exc.retryable)
        except Exception as exc:  # noqa: BLE001
            log.exception("Задание #%s упало с ошибкой", job_id)
            self._handle_failure(job_id, job, exc, _is_transient(exc))

    def _handle_failure(self, job_id: int, job: dict, exc: BaseException, retryable: bool) -> None:
        attempts = int(job.get("attempts") or 1)
        max_attempts = int(job.get("max_attempts") or 1)
        message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
        hint = getattr(exc, "hint", None)
        self.db.add_job_event(job_id, "ERROR", message + (f" | {hint}" if hint else ""))
        if self.db.is_cancel_requested(job_id):
            self.db.finish_job(job_id, JobStatus.CANCELLED, error="Отменено пользователем")
            return
        if self._shutting_down.is_set() and job.get("type") not in JobType.NOT_RESUMABLE:
            with self._lock:
                self._to_requeue[job_id] = {"refund": True}
            return
        if job.get("type") in JobType.NOT_RESUMABLE:
            retryable = False            # меняет сервер — сам не повторяется
        if retryable and attempts < max_attempts:
            # Пауза растёт в retry_backoff раз с каждой попыткой (2 → 4 → 8 с …).
            try:
                initial = float(self.services.rt("backup", "retry_initial_delay_s") or 2)
                backoff = float(self.services.rt("backup", "retry_backoff") or 2.0)
                delay = int(min(initial * (max(1.0, backoff) ** max(0, attempts - 1)), 600))
            except (ValueError, TypeError):
                delay = 2 * attempts
            run_after = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
            self.db.add_job_event(job_id, "WARNING",
                                  f"Повторная попытка через {delay} с (попытка {attempts + 1}/{max_attempts}). "
                                  f"Пока задание ждёт, его можно отменить.")
            with self._lock:
                self._to_requeue[job_id] = {"run_after": run_after}
            return
        self.db.finish_job(job_id, JobStatus.FAILED, error=message)
        log.error("Задание #%s провалено: %s", job_id, message)
        self._after_final(job, JobStatus.FAILED, message, hint)

    # -- итог задания: статистика и уведомления ------------------------------
    def _after_final(self, job: dict, status: str, summary: str, hint: Optional[str],
                     result: Optional[dict] = None) -> None:
        job_type = job.get("type")
        account_id = job.get("account_id")
        if status == JobStatus.FAILED and job_type == JobType.BACKUP and account_id is not None:
            # Провал бэкапа (сервер недоступен, сменился пароль) тоже должен быть
            # виден в «Активности»: раньше такая ночь показывала 0 заданий.
            try:
                self.db.bump_daily_stats(int(account_id), jobs=1, errors=1)
            except Exception:  # noqa: BLE001
                log.debug("Не удалось учесть провал в статистике", exc_info=True)
        quiet = job_type in _QUIET_TYPES and not (result or {}).get("notify")
        if quiet or status == JobStatus.CANCELLED:
            return
        notifier = getattr(self.services, "notifier", None)
        if notifier is None:
            return
        label = JobType.LABELS.get(job_type, job_type)
        where = ""
        if account_id is not None:
            try:
                acc = self.db.get_account(int(account_id))
                where = f" «{acc.name}»" if acc else ""
            except Exception:  # noqa: BLE001
                where = ""
        status_label = JobStatus.LABELS.get(status, status)
        subject = f"[MailArchiver] {label}{where}: {status_label}"
        body = f"{label}{where}: {status_label}.\n\n{summary}"
        if job_type == JobType.BACKUP_ALL and result:
            # Проход по сотням ящиков: в письме — поимённо, что не получилось.
            from .jobs import backup_all_report
            try:
                report = backup_all_report(result)
            except Exception:  # noqa: BLE001 — подробности не должны мешать самому уведомлению
                log.debug("Не удалось собрать подробности прохода", exc_info=True)
                report = ""
            if report:
                body += "\n\n" + report
            total = int(result.get("total") or 0)
            if total:
                good = int(result.get("ok") or 0) + int(result.get("partial") or 0)
                subject += f" — {good} из {total}" + (f", с ошибкой {int(result['failed'])}"
                                                      if result.get("failed") else "")
        if hint:
            body += f"\n\nЧто сделать: {hint}"
        body += f"\n\nЗадание №{job.get('id')}."
        notifier.notify_job_async(job_type, status, subject, body)


def _is_transient(exc: BaseException) -> bool:
    """Сбой вне иерархии приложения, который стоит повторить (а не провалить сразу)."""
    if isinstance(exc, sqlite3.OperationalError):
        text = str(exc).lower()
        return "locked" in text or "busy" in text
    return isinstance(exc, (ConnectionError, TimeoutError))
