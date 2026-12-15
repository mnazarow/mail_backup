"""
Движок восстановления писем из локальной копии обратно на IMAP-сервер.

Источник писем — локальный индекс (БД) + файлы Maildir. Для каждого письма:
  * определяется целевая папка (та же, что была; либо с префиксом; либо одна
    общая папка — по выбору пользователя);
  * при необходимости папка создаётся на сервере;
  * по желанию проверяются дубли по SHA-256, с отбором кандидатов по Message-ID;
  * письмо добавляется командой APPEND с сохранением флагов и даты получения.

Поддерживается «сухой прогон» (dry-run) — подсчёт без реальной заливки.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from itertools import chain
from typing import Callable, Dict, List, Optional, Set

from ..errors import (ImapConnectionError, ImapTimeoutError, JobCancelled, MailArchiverError,
                      ValidationError)
from ..logging_setup import get_logger
from ..models import Account
from ..storage import MaildirStore
from ..util import sha256_hex
from .client import ConnectOptions, ImapConnection, ReconnectingSession

log = get_logger("restore")

# Системные флаги, которые сервер назначает сам и НЕ принимает в APPEND.
_NON_SETTABLE_FLAGS = {"\\Recent", "\\*"}
# Разрешённые к установке системные флаги IMAP.
# \Deleted намеренно НЕ входит: иначе восстановленные письма сразу помечаются
# удалёнными и исчезают при ближайшем EXPUNGE.
_SETTABLE_SYSTEM_FLAGS = {"\\Seen", "\\Answered", "\\Flagged", "\\Draft"}


def sanitize_flags_for_append(flags) -> List[str]:
    """
    Оставить только флаги, которые сервер примет в команде APPEND:
    разрешённые системные флаги (\\Seen и т.п.) и пользовательские ключевые
    слова (без обратного слэша). Флаги вроде \\Recent отбрасываются.
    """
    out: List[str] = []
    for fl in flags or ():
        fl = fl.strip()
        if not fl:
            continue
        if fl in _NON_SETTABLE_FLAGS:
            continue
        if fl.startswith("\\") and fl not in _SETTABLE_SYSTEM_FLAGS:
            continue  # неизвестный/системный read-only флаг — пропускаем
        if not fl.isascii() or any(ch in fl for ch in ' (){%*"]'):
            # Флаг IMAP — ASCII-атом. Ключевое слово в cp1251, сохранённое с
            # другого сервера, APPEND не примет и провалит заливку всего письма.
            continue
        out.append(fl)
    return out


ProgressCB = Callable[[int, int, str, int, float], None]
CancelCB = Callable[[], bool]
EventCB = Callable[[str, str], None]

#: Сколько сообщений об отдельных письмах писать в журнал задания за прогон.
MAX_MESSAGE_EVENTS = 100
#: Сколько раз пробовать залить одно письмо, если связь рвётся.
MAX_APPEND_ATTEMPTS = 3

#: Признаки ответа «кончилась квота ящика»: дальше не примется ни одно письмо.
_QUOTA_MARKERS = ("overquota", "over quota", "quota exceeded", "quota exceed", "mailbox is full",
                  "mailbox full", "exceeded storage", "превышен")


def _is_quota_error(exc: BaseException) -> bool:
    text = (getattr(exc, "message", "") or str(exc)).lower()
    return any(marker in text for marker in _QUOTA_MARKERS)


def _normalize_message_id(value: str) -> str:
    """Привести Message-ID к сравнимому виду: без пробелов и угловых скобок."""
    mid = (value or "").strip()
    if mid.startswith("<") and mid.endswith(">"):
        mid = mid[1:-1].strip()
    return mid


def _append_outcome(conn: ImapConnection, folder: str, before: dict, digest: str) -> Optional[bool]:
    """После обрыва APPEND вернуть True при подтверждении, False при неизменном UIDNEXT.

    Если доказательств недостаточно, повтор записи запрещён. Проверяются только
    новые UID, поэтому уже существовавшая до операции копия не засчитывается.
    """
    validity, start = before.get("validity"), before.get("next")
    if (type(start) is not int or type(validity) is not int
            or not 0 < start < 2**32 or not 0 < validity < 2**32):
        return None
    try:
        current = conn.select(folder, readonly=True)
        end = current["uidnext"]
        if current["uidvalidity"] != validity or end < start or end > 0xffffffff:
            return None
        if end == start:
            return False
        # После долгого перерыва не скачивать весь ящик ради сверки одной операции.
        if end - start > 1000:
            return None
        candidates = conn.search(["UID", f"{start}:{end-1}"])
        if not candidates or any(not start <= uid < end for uid in candidates):
            return None
        for msg in conn.fetch_messages(candidates):
            if msg.get("raw") and sha256_hex(msg["raw"]) == digest:
                return True
    except (ImapConnectionError, ImapTimeoutError):
        raise
    except MailArchiverError:
        return None
    return None


class _DuplicateIndex:
    """
    Проверка дублей при заливке — с одним запросом на папку.

    Message-ID писем, уже лежащих в папке, запрашиваются ОДИН раз
    (``FETCH 1:* BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]``) и дальше сверяются в
    памяти. Прежний вариант делал SELECT + SEARCH на каждое письмо: на
    100 000 писем это 200 000 обращений к серверу.

    Сбой получения набора НЕ считается ответом «дублей нет»: папка переводится
    на прежнюю поштучную проверку, а если не работает и она — проверка для
    папки честно помечается недоступной (об этом сообщается в лог/событие).
    """

    def __init__(self, conn: ImapConnection, emit: EventCB) -> None:
        self._conn = conn
        self._emit = emit
        self._known: Dict[str, Set[str]] = {}      # папка -> Message-ID на сервере
        self._appended: Dict[str, Set[tuple]] = {}   # папка -> (Message-ID, SHA-256)
        self._single_mode: Set[str] = set()        # папки на поштучной проверке
        self._off: Set[str] = set()                # папки, где проверка не работает

    def rebind(self, conn: ImapConnection, folder: Optional[str] = None) -> None:
        """Новое соединение после обрыва. Набор Message-ID папки ``folder`` забываем:
        письмо, на котором оборвалась связь, могло успеть лечь на сервер."""
        self._conn = conn
        if folder is not None:
            self._known.pop(folder, None)

    def remember(self, folder: str, message_id: str, digest: str = "") -> None:
        """Запомнить письмо, только что залитое в папку."""
        mid = _normalize_message_id(message_id)
        if mid:
            self._appended.setdefault(folder, set()).add((mid, digest))

    def is_duplicate(self, folder: str, message_id: str, digest: str = "") -> Optional[bool]:
        """True — дубль; False — точно не дубль; None — проверить не удалось."""
        mid = _normalize_message_id(message_id)
        if not mid:
            return False
        if (mid, digest) in self._appended.get(folder, ()):
            return True
        if folder in self._off:
            return None
        known = self._folder_ids(folder)
        if known is not None and (mid not in known or not digest):
            return mid in known
        # Запасной путь: поштучный поиск по серверу — медленно, но лучше, чем
        # заливать вслепую.
        try:
            self._conn.select(folder, readonly=True)
            if digest:
                return bool(self._conn.matching_message_uids(message_id, digest))
            return bool(self._conn.search_header_messageid(message_id))
        except (ImapConnectionError, ImapTimeoutError):
            raise
        except MailArchiverError as exc:
            self._off.add(folder)
            self._emit("WARNING", f"Папка «{folder}»: проверка дублей недоступна ({exc.message}). "
                                  f"Письма будут залиты без проверки — возможны повторы.")
            return None

    def _folder_ids(self, folder: str) -> Optional[Set[str]]:
        cached = self._known.get(folder)
        if cached is not None:
            return cached
        if folder in self._single_mode:
            return None
        try:
            raw_ids = self._conn.fetch_existing_message_ids(folder)
        except (ImapConnectionError, ImapTimeoutError):
            raise
        except MailArchiverError as exc:
            self._single_mode.add(folder)
            self._emit("WARNING", f"Папка «{folder}»: не удалось получить список Message-ID одним запросом "
                                  f"({exc.message}). Дубли будут проверяться по одному письму — это медленнее.")
            return None
        ids = {_normalize_message_id(v) for v in raw_ids}
        ids.discard("")
        self._known[folder] = ids
        self._emit("INFO", f"Папка «{folder}»: для проверки дублей получено Message-ID: {len(ids)}.")
        return ids


@dataclass
class RestoreResult:
    restored: int = 0
    skipped: int = 0
    errors: int = 0
    total: int = 0
    dup_check_unavailable: int = 0  # залито без работающей проверки дублей
    error_details: List[str] = field(default_factory=list)
    cancelled: bool = False
    dry_run: bool = False
    #: почему восстановление остановлено досрочно (квота ящика и т.п.)
    stopped: str = ""
    reconnects: int = 0
    append_uncertain: bool = False

    def add_error(self, text: str, count: int = 1) -> None:
        self.errors += count
        if len(self.error_details) < 200:
            self.error_details.append(text)

    @property
    def status_label(self) -> str:
        if self.cancelled:
            return "cancelled"
        if self.errors and self.restored:
            return "partial"
        if self.errors and not self.restored:
            return "failed"
        return "success"


class RestoreEngine:
    def __init__(self, db, store: MaildirStore, options: ConnectOptions) -> None:
        self.db = db
        self.store = store
        self.options = options

    def run(self, account: Account, *, folders: Optional[List[str]] = None,
            target_mode: str = "original", target_folder: str = "",
            target_prefix: str = "", check_duplicates: bool = True,
            dry_run: bool = False, limit: int = 0,
            progress_cb: Optional[ProgressCB] = None, cancel_cb: Optional[CancelCB] = None,
            event_cb: Optional[EventCB] = None, resume: Optional[dict] = None,
            checkpoint_cb: Optional[Callable[[dict], None]] = None,
            message_ids: Optional[List[int]] = None, source_account_id: Optional[int] = None) -> RestoreResult:
        """Залить письма из архива в ящик ``account`` по IMAP.

        ``message_ids`` — восстановить только эти письма (1.15.0), а не папки целиком: id из индекса
        архива. ``source_account_id`` — из архива какого ящика их брать (по умолчанию — из архива
        самого ``account``); так администратор возвращает письма уволенного в ящик коллеги.

        ``resume`` — отметка, оставленная прерванным прогоном этого же задания (см. ``checkpoint_cb``):
        обход продолжается со следующего письма, счётчики — с прежних значений. Без неё задание, прерванное
        перезапуском службы, начинало с первого письма и заливало уже залитое повторно (без проверки дублей —
        всё, с ней — письма без Message-ID)."""
        result = RestoreResult(dry_run=dry_run)
        started = time.time()
        resume = resume if isinstance(resume, dict) else None
        if resume:
            result.restored = int(resume.get("restored") or 0)
            result.skipped = int(resume.get("skipped") or 0)
            result.errors = int(resume.get("errors") or 0)
            result.dup_check_unavailable = int(resume.get("dup_check_unavailable") or 0)

        def emit(level: str, msg: str) -> None:
            log.log({"INFO": 20, "WARNING": 30, "ERROR": 40}.get(level, 20), "[restore %s] %s", account.name, msg)
            if event_cb:
                event_cb(level, msg)

        def check_cancel() -> None:
            if cancel_cb and cancel_cb():
                raise JobCancelled("Восстановление отменено пользователем.")

        if account.id is None:
            raise ValidationError("Не указан ящик назначения.")
        source_id = int(source_account_id or account.id)
        start_done = int(resume.get("done") or 0) if resume else 0
        pending = resume.get("append") if resume and not dry_run else None
        done = start_done
        per_message_events = [0]

        def emit_msg(level: str, msg: str) -> None:
            per_message_events[0] += 1
            if per_message_events[0] <= MAX_MESSAGE_EVENTS:
                emit(level, msg)
            elif per_message_events[0] == MAX_MESSAGE_EVENTS + 1:
                emit("WARNING", f"Сообщений об отдельных письмах больше {MAX_MESSAGE_EVENTS} — дальше "
                                f"они пишутся только в журнал службы; итог — в конце задания.")
            else:
                log.log({"INFO": 20, "WARNING": 30, "ERROR": 40}.get(level, 20), "[restore %s] %s",
                        account.name, msg)

        if message_ids is not None:
            # Проверяем каждый ещё не обработанный id. Между остановкой и повтором,
            # а также между страницами выборки часть писем может исчезнуть.
            wanted = sorted({int(i) for i in message_ids})
            last = int(resume.get("last_id") or 0) if resume else 0
            remaining = [i for i in wanted if i > last]
            result.total = len(wanted)

            def report_missing(missing):
                nonlocal done
                done += missing
                result.add_error(f"Писем нет в архиве: {missing}", count=missing)
                emit_msg("WARNING", f"Выбрано писем: {len(wanted)}, из них в архиве уже нет {missing} "
                                    "(удалены по сроку хранения или при пересборке копии).")

            def selection():
                index = 0
                for row in self.db.messages_by_ids(source_id, remaining):
                    # Записываем пропуск до следующей отметки APPEND. Тогда после
                    # аварии ошибка останется в счётчиках и не будет учтена дважды.
                    start = index
                    while index < len(remaining) and remaining[index] < row["id"]:
                        index += 1
                    if index > start:
                        report_missing(index - start)
                    index += 1
                    yield 0, row
                if index < len(remaining):
                    report_missing(len(remaining) - index)

            rows = selection()
            first = next(rows, None)
            if first is None:
                if pending:
                    raise ValidationError("Не найдено исходное письмо незавершённого APPEND.")
                return result
            messages = chain((first,), rows)
        else:
            # Письма берём из индекса ПОТОКОМ (генератор с постраничным обходом):
            # прежняя выборка list_messages(limit=1 000 000) материализовала весь
            # индекс в память (~190 МБ на 200 000 писем) и молча теряла всё, что
            # не поместилось в миллион самых новых писем.
            result.total = self._count_messages(source_id, folders, limit)
            messages = self._iter_messages(source_id, folders, limit,
                                           start_folder=int(resume.get("folder_idx") or 0) if resume else 0,
                                           start_id=int(resume.get("last_id") or 0) if resume else 0,
                                           already_sent=start_done)
        emit("INFO", f"К восстановлению отобрано писем: {result.total}"
                     + (" (сухой прогон)" if dry_run else ""))
        if resume:
            emit("INFO", f"Продолжение прерванного восстановления: уже обработано писем — {start_done} "
                         f"(залито {result.restored}, пропущено {result.skipped}); они повторно не заливаются.")
        if progress_cb:
            progress_cb(min(start_done, result.total), result.total, "Подготовка", 0, 0.0)

        if not result.total and not pending:
            return result

        session = ReconnectingSession(account, self.options, emit, check_cancel)
        conn = session.open()
        try:
            conn.list_folders()
            delimiter = conn.delimiter
            ensured: set = set()
            failed_targets: Dict[str, int] = {}     # папки, которые не удалось создать
            dup_index = _DuplicateIndex(conn, emit)

            bytes_done = int(resume.get("bytes") or 0) if resume else 0

            def checkpoint(folder_idx: int, row_id: int) -> None:
                if checkpoint_cb is None or dry_run:
                    return
                # Сбой отметки прерывает прогон. Следующий запуск должен сверить
                # последнюю незавершённую запись до любого нового APPEND.
                state = {"folder_idx": folder_idx, "last_id": row_id, "done": done,
                         "bytes": bytes_done, "restored": result.restored, "skipped": result.skipped,
                         "errors": result.errors, "dup_check_unavailable": result.dup_check_unavailable}
                if pending:
                    state["append"] = pending
                checkpoint_cb(state)

            for folder_idx, row in messages:
                check_cancel()
                src_folder = row["folder"]
                target = self._resolve_target(src_folder, delimiter, target_mode, target_folder, target_prefix)

                if target in failed_targets:
                    # Папку создать не удалось — каждое её письмо заново пыталось
                    # бы создать папку (201 команда CREATE на 200 писем).
                    failed_targets[target] += 1
                    result.add_error(f"UID {row['uid']} -> «{target}»: папка назначения недоступна")
                    done += 1
                    checkpoint(folder_idx, row["id"])
                    continue

                try:
                    raw = self.store.read_verified(source_id, row)
                except MailArchiverError as exc:
                    if pending:
                        raise ValidationError("Не удалось сверить исходное письмо незавершённого APPEND.") from exc
                    result.add_error(f"{row['stored_path']}: {exc.message}")
                    emit_msg("ERROR", f"Файл копии недоступен: {exc.message}")
                    # письмо обработано (пусть и с ошибкой) — иначе прогресс-бар
                    # не дойдёт до 100 %
                    done += 1
                    checkpoint(folder_idx, row["id"])
                    continue

                flags = sanitize_flags_for_append((row["flags"] or "").split(","))
                msg_time = self._iso_to_dt(row["internaldate"])
                digest = row["sha256"] or sha256_hex(raw)
                token = sha256_hex(json.dumps([source_id, row["id"], digest, account.id, account.host,
                                                account.port, account.username, account.server_id, target]).encode())
                if pending and (not isinstance(pending, dict) or pending.get("token") != token):
                    raise ValidationError("Изменилось письмо или назначение незавершённого APPEND. "
                                          "Проверьте результат предыдущего восстановления.")

                def begin_append(unchecked):
                    nonlocal pending
                    status = conn.folder_status(target) or {}
                    pending = {"token": token, "validity": status.get("uidvalidity"),
                               "next": status.get("uidnext"), "unchecked": unchecked}
                    checkpoint(folder_idx, row["id"] - 1)

                outcome = None
                for attempt in range(MAX_APPEND_ATTEMPTS + 1):
                    try:
                        if pending:
                            confirmed = _append_outcome(conn, target, pending, digest)
                            if confirmed is None:
                                break
                            if confirmed:
                                outcome = "restored"
                                result.dup_check_unavailable += int(pending.get("unchecked", False))
                                dup_index.remember(target, row["message_id"], digest)
                                emit_msg("INFO", f"UID {row['uid']}: запись в «{target}» подтверждена по SHA-256.")
                                pending = None
                                break
                            pending = None
                        if attempt == MAX_APPEND_ATTEMPTS:
                            break
                        outcome = self._restore_one(conn, dup_index, ensured, failed_targets,
                                                    target, row, raw, flags, msg_time,
                                                    check_duplicates, result, emit_msg, begin_append)
                        pending = None
                        break
                    except (ImapConnectionError, ImapTimeoutError) as exc:
                        if attempt == MAX_APPEND_ATTEMPTS:
                            break
                        conn = session.reconnect(exc)
                        dup_index.rebind(conn, target)
                        ensured.discard(target)
                if pending:
                    result.append_uncertain = True
                    result.stopped = (f"UID {row['uid']}: неизвестен результат APPEND в «{target}». "
                                      "Автоматический повтор остановлен. Проверьте письмо на сервере.")
                    result.add_error(result.stopped)
                    emit("ERROR", result.stopped)
                    break
                if outcome is None:
                    # связь рвалась на каждой попытке — письмо не залито
                    result.add_error(f"UID {row['uid']} -> «{target}»: связь с сервером обрывалась "
                                     f"при каждой попытке заливки")
                    emit_msg("ERROR", f"Письмо UID {row['uid']} не залито в «{target}»: связь с "
                                      f"сервером обрывалась при каждой попытке.")
                elif outcome == "restored":
                    result.restored += 1
                    bytes_done += row["size"] or len(raw)
                    session.progressed()
                elif outcome == "quota":
                    result.stopped = ("Ящик на сервере переполнен (превышена квота): дальше сервер не "
                                      "примет ни одного письма.")
                    emit("ERROR", result.stopped + " Восстановление остановлено — освободите место в "
                                                   "ящике или увеличьте квоту и запустите его снова "
                                                   "(с проверкой дублей уже залитое повторно не "
                                                   "зальётся).")
                    break
                elif outcome == "skipped":
                    session.progressed()
                done += 1
                # Отметка — после КАЖДОГО письма: запись одна и маленькая, а пропуск стоил бы повторов в ящике.
                checkpoint(folder_idx, row["id"])
                if done > result.total:
                    # индекс пополнился во время прогона: не даём прогрессу
                    # уйти за 100 % и показываем настоящее число
                    result.total = done
                if progress_cb and (done % 10 == 0 or done == result.total):
                    elapsed = max(0.001, time.time() - started)
                    progress_cb(done, result.total, f"Восстановлено {result.restored}/{result.total}",
                                bytes_done, bytes_done / elapsed)
            if pending and not result.stopped:
                raise ValidationError("Не найдено исходное письмо незавершённого APPEND.")
            for folder, count in failed_targets.items():
                if count:
                    emit("ERROR", f"В папку «{folder}» не залито писем: {count} — папку на сервере "
                                  f"не удалось создать.")
        finally:
            result.reconnects = session.reconnects
            session.close()

        emit("INFO", f"Восстановление завершено: залито {result.restored}, пропущено {result.skipped}, "
                     f"ошибок {result.errors}." + (f" Остановлено досрочно: {result.stopped}"
                                                   if result.stopped else ""))
        if result.dup_check_unavailable:
            emit("WARNING", f"Для {result.dup_check_unavailable} писем проверка дублей была недоступна — "
                            f"эти письма залиты без проверки, возможны повторы.")
        if progress_cb:
            progress_cb(result.total, result.total, "Готово", bytes_done, 0.0)
        return result

    def _restore_one(self, conn: ImapConnection, dup_index: "_DuplicateIndex", ensured: set,
                     failed_targets: Dict[str, int], target: str, row, raw: bytes, flags: List[str],
                     msg_time, check_duplicates: bool, result: RestoreResult,
                     emit_msg: EventCB, begin_append: Callable[[bool], None]) -> str:
        """Залить одно письмо. Возвращает restored | skipped | error | quota.

        Ошибки соединения пробрасываются — их обрабатывает вызывающий
        (переподключение и повтор этого же письма).
        """
        if target not in ensured:
            try:
                if not result.dry_run:
                    conn.ensure_folder(target)
                elif not conn.folder_exists(target):
                    # Будущая новая папка пуста. Сухой прогон не выполняет CREATE.
                    dup_index._known[target] = set()
            except (ImapConnectionError, ImapTimeoutError):
                raise
            except MailArchiverError as exc:
                failed_targets[target] = 0
                result.add_error(f"Папка «{target}»: {exc.message}")
                emit_msg("ERROR", f"Не удалось создать папку «{target}»: {exc.message}. Письма этой "
                                  f"папки пропускаются.")
                return "error"
            ensured.add(target)

        unchecked = check_duplicates and not row["message_id"]
        if check_duplicates and row["message_id"]:
            is_dup = dup_index.is_duplicate(target, row["message_id"], row["sha256"])
            if is_dup:
                result.skipped += 1
                return "skipped"
            unchecked = is_dup is None
        if not result.dry_run:
            begin_append(unchecked)
        try:
            if not result.dry_run:
                conn.append(target, raw, flags=flags, msg_time=msg_time)
        except (ImapConnectionError, ImapTimeoutError):
            raise
        except MailArchiverError as exc:
            if _is_quota_error(exc):
                result.add_error(f"UID {row['uid']} -> «{target}»: {exc.message}")
                return "quota"
            result.add_error(f"UID {row['uid']} -> «{target}»: {exc.message}")
            emit_msg("ERROR", f"Ошибка заливки письма: {exc.message}")
            return "error"
        dup_index.remember(target, row["message_id"], row["sha256"])
        result.dup_check_unavailable += int(unchecked)
        return "restored"

    # -- helpers -------------------------------------------------------------
    #: Размер страницы при обходе индекса.
    _PAGE = 5000

    @staticmethod
    def _folder_targets(folders: Optional[List[str]]) -> List[Optional[str]]:
        """Список папок без повторов и пустых имён (или [None] — весь ящик).

        Дубликаты обязательно убираем: одна и та же папка, переданная дважды,
        дала бы двойную заливку на сервер при выключенной проверке дублей.
        Пустые имена тоже отбрасываем: list_messages(folder="") вернул бы
        письма ВСЕГО ящика.
        """
        if not folders:
            return [None]
        seen: Set[str] = set()
        out: List[Optional[str]] = []
        for fld in folders:
            if not fld or fld in seen:
                continue
            seen.add(fld)
            out.append(fld)
        return out

    def _count_messages(self, account_id: int, folders: Optional[List[str]], limit: int) -> int:
        total = 0
        for fld in self._folder_targets(folders):
            total += self.db.count_folder_messages(account_id, fld)
        if limit and limit > 0:
            total = min(total, limit)
        return total

    def _iter_messages(self, account_id: int, folders: Optional[List[str]], limit: int, *,
                       start_folder: int = 0, start_id: int = 0, already_sent: int = 0):
        """Генератор пар (номер папки, строка индекса): постранично по ``id``, без материализации.

        ``start_folder``/``start_id``/``already_sent`` — продолжение прерванного прогона: папки до
        ``start_folder`` пропускаются, в ней самой — письма с id не больше ``start_id``.

        Обход именно по первичному ключу, а не по OFFSET. Прежний вариант
        сортировал по ``internaldate DESC``: письма, пришедшие во время
        восстановления, вставали в НАЧАЛО выборки и сдвигали окно — часть писем
        выдавалась повторно (и при снятой галке «Пропускать дубли» заливалась
        на сервер дважды), а при удалении по ретеншну часть терялась.
        """
        sent = max(0, int(already_sent))
        if limit and limit > 0 and sent >= limit:
            return
        for folder_idx, fld in enumerate(self._folder_targets(folders)):
            if folder_idx < start_folder:
                continue
            last_id = start_id if folder_idx == start_folder else 0
            while True:
                chunk = self.db.messages_after_id(account_id, last_id, folder=fld, limit=self._PAGE)
                if not chunk:
                    break
                for row in chunk:
                    yield folder_idx, row
                    sent += 1
                    if limit and limit > 0 and sent >= limit:
                        return
                last_id = chunk[-1]["id"]
                if len(chunk) < self._PAGE:
                    break

    @staticmethod
    def _resolve_target(src_folder: str, delimiter: str, mode: str, target_folder: str, prefix: str) -> str:
        """Целевая папка на сервере.

        Пустой префикс/имя папки здесь НЕ допускаются: раньше они молча
        сводились к режиму «в исходные папки», то есть архив заливался прямо
        в рабочий INBOX живого ящика. Проверка стоит и в API (start_restore),
        здесь — второй рубеж.
        """
        if mode == "single":
            name = (target_folder or "").strip()
            if not name:
                raise ValidationError("Не указана папка назначения для режима «в одну папку».")
            return name
        if mode == "prefixed":
            pref = (prefix or "").strip()
            if not pref:
                raise ValidationError("Не указан префикс папок для режима «в папки с префиксом».")
            return f"{pref}{delimiter}{src_folder}"
        return src_folder

    @staticmethod
    def _iso_to_dt(iso: str) -> Optional[datetime]:
        if not iso:
            return None
        try:
            return datetime.fromisoformat(iso)
        except (ValueError, TypeError):
            return None
