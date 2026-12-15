"""
Центральный объект приложения :class:`Services` — связывает конфигурацию, БД,
хранилище, очередь заданий, планировщик и уведомления. Используется веб-слоем,
CLI и фоновыми воркерами.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Dict, Iterator, List, Optional

from .config import Config
from .coordination import check_service, require_update_complete
from .database import Database
from .errors import StorageError, ValidationError
from .imap.client import ConnectOptions
from .logging_setup import get_logger
from .models import Account
from .notify import Notifier
from .queue.manager import QueueManager
from .scheduler.scheduler import SchedulerService
from .security import SecretBox
from .storage import MaildirStore
from .export.base import MailItem

if TYPE_CHECKING:
    from .worker import QueueProxy, SchedulerProxy, WorkerHost

log = get_logger("service")


class Services:
    def __init__(self, cfg: Config) -> None:
        check_service(cfg)
        self.cfg = cfg
        self.secret_box = SecretBox(cfg.secret_key())
        self.db = Database(
            cfg.db_target, self.secret_box,
            busy_timeout_ms=int(cfg.get("database", "busy_timeout_ms", 10000)),
            wal=bool(cfg.get("database", "wal", True)),
            pool_size=int(cfg.get("database", "pool_size", 20) or 20),
        )
        self.store = MaildirStore(
            cfg.mail_root,
            compress=bool(cfg.storage.get("compress", False)),
            fsync=bool(cfg.storage.get("fsync", True)),
            min_free_mb=int(cfg.storage.get("min_free_space_mb", 500)),
            verify_after_write=bool(cfg.storage.get("verify_after_write", True)),
        )
        from .auditlog import install as _audit_forward
        _audit_forward(self)                   # копия аудита в syslog/SIEM (1.21.0), если задан сервер
        # «Сегодня» для дневной статистики — по часам пользователя, а не UTC
        self.db.day_provider = lambda: datetime.now(self.local_tz()).date().isoformat()
        self.notifier = Notifier(self)
        self.queue: QueueManager | QueueProxy = QueueManager(self)
        self.scheduler: SchedulerService | SchedulerProxy = SchedulerService(self)
        self._started = False
        self._recovery_pending = False
        #: Процесс заданий (server.worker_process): в веб-процессе — WorkerHost, иначе None.
        self.worker: WorkerHost | None = None
        #: «web» — служба (или консоль), «worker» — дочерний процесс заданий.
        self.role = "web"

    # -- жизненный цикл ------------------------------------------------------
    def setup(self, *, generate_key: bool = False, prepare_update: bool = False) -> None:
        """Подготовить каталоги, схему БД и настройки.

        ``generate_key`` — можно ли СОЗДАТЬ ключ шифрования, если шифрование
        включено, а ключа ещё нет. Разрешено только самой службе (serve):
        консольные команды обычно запускают от root, и созданный ими ключ
        (root:root 0600) служба потом не смогла бы прочитать.
        """
        check_service(self.cfg)
        self.cfg.ensure_dirs()
        if not prepare_update:
            require_update_complete(self.cfg.data_dir)
        self.db.init_schema(partition_terms=self.cfg.get("search", "distributed_vectors"), progress=generate_key)
        # Настройки из раздела «Настройки» (БД) перекрывают config.yaml. Раньше
        # параметры хранилища брались только из файла, и переключатели «Сжимать
        # письма», fsync, «Минимум свободного места», «Проверять после записи»
        # в интерфейсе сохранялись, но ни на что не влияли.
        self.apply_runtime_settings(generate_key=generate_key, strict=prepare_update)
        # Возврат снимка базы не отменит перемещения и удаления файлов.
        self._recovery_pending = prepare_update
        if not prepare_update:
            self._recover_files()

    def _recover_files(self) -> None:
        if self.db.is_pg:
            from .volume_move import finish_move
            finish_move(self.db, self.cfg.data_dir)
        from .queue import retention
        try:
            retention.recover(self)
        except (StorageError, OSError, ValueError):
            # Не мешаем администратору вернуть диск. Пока в журнале есть записи,
            # очистка затронутого ящика и публикация реплики заблокированы.
            log.exception("Не завершено восстановление после очистки. Проверьте хранилище почты.")

    # -- применение настроек на лету ---------------------------------------
    def storage_key_path(self) -> str:
        path = str(self.rt("storage", "encryption_key_file") or "").strip()
        return os.path.abspath(path) if path else os.path.join(self.cfg.data_dir, "storage.key")

    def apply_runtime_settings(self, *, generate_key: bool = False, strict: bool = False) -> dict:
        """Применить к работающему сервису настройки, которые можно менять без перезапуска.

        Возвращает состояние шифрования (для интерфейса). При ``strict``
        исключение, если включить шифрование нельзя (потерян ключ, которым уже
        шифровали, нет прав создать ключ).
        """
        store = self.store
        store.compress = bool(self.rt("storage", "compress"))
        store.fsync = bool(self.rt("storage", "fsync"))
        store.verify_after_write = bool(self.rt("storage", "verify_after_write"))
        try:
            store.min_free_bytes = int(self.rt("storage", "min_free_space_mb") or 0) * 1024 * 1024
        except (TypeError, ValueError):
            pass
        # уровень журнала — тоже на лету (вывод в stdout — только после перезапуска)
        try:
            from .logging_setup import set_level
            set_level(str(self.rt("logging", "level") or "INFO"))
        except Exception:  # noqa: BLE001
            pass
        from .search import apply_policy
        state = self._apply_encryption(strict=strict, allow_generate=generate_key)
        apply_policy(self)
        if self.worker is not None:
            # процесс заданий пишет письма сам — те же настройки хранилища и шифрования нужны и ему
            self.worker.notify("settings")
        return state

    def _apply_encryption(self, strict: bool, allow_generate: bool = False) -> dict:
        from .errors import StorageError
        from .storage import crypto
        want = bool(self.rt("storage", "encrypt"))
        path = self.storage_key_path()
        recorded = self.db.get_meta("storage_key_id")
        state: dict = {"requested": want, "active": False, "key_path": path,
                 "key_id": None, "recorded_key_id": recorded, "error": None, "generated": False,
                 "warnings": []}
        cipher = None
        if os.path.exists(path):
            try:
                cipher = crypto.load_cipher(path)
                state["key_id"] = cipher.key_id_hex
                state["warnings"] = crypto.key_file_warnings(path)
            except (OSError, StorageError) as exc:
                state["error"] = f"Файл ключа шифрования не читается: {getattr(exc, 'message', exc)}"
        elif want and not recorded and not allow_generate:
            # Ключ создаёт только сама служба (при запуске или при сохранении
            # настроек), а не просмотр состояния и не консольная команда.
            state["error"] = (f"Шифрование включено, но ключа ещё нет ({path}). Он будет создан при "
                              f"запуске службы или при сохранении настроек хранилища.")
        elif want and not recorded:
            # Первое включение: ключа ещё нет и никогда не было — создаём.
            try:
                cipher = crypto.StorageCipher(crypto.generate_key_file(path))
                state["key_id"] = cipher.key_id_hex
                state["generated"] = True
                log.warning("Создан ключ шифрования локальной копии: %s. СОХРАНИТЕ ЕГО В РЕЗЕРВНОЙ "
                            "КОПИИ ОТДЕЛЬНО ОТ КАТАЛОГА ДАННЫХ — без него зашифрованные письма не прочитать.",
                            path)
            except (OSError, StorageError) as exc:
                state["error"] = f"Не удалось создать ключ шифрования {path}: {exc}"
        elif want or recorded:
            state["error"] = (f"Файл ключа шифрования не найден: {path}. Письма, уже зашифрованные "
                              f"им, прочитать нельзя; новый ключ автоматически НЕ создаётся.")
        if cipher is not None and recorded and recorded != cipher.key_id_hex:
            state["error"] = (f"Ключ {path} не тот, которым шифровался архив "
                              f"(ожидался отпечаток {recorded}, а у файла — {cipher.key_id_hex}).")
            cipher = None
        self.store.cipher = cipher
        self.store.encrypt = bool(want and cipher is not None)
        # Шифрование включено, а ключа нет — писать письма открытым текстом
        # нельзя: бэкап откажется сохранять их (см. MaildirStore.store_message).
        self.store.encryption_blocked = (state["error"] or "Ключ шифрования недоступен.") \
            if (want and cipher is None) else ""
        state["active"] = self.store.encrypt
        state["blocked"] = bool(self.store.encryption_blocked)
        for warning in state["warnings"]:
            log.warning("Шифрование копии: %s", warning)
        if self.store.encrypt and cipher is not None and not recorded:
            self.db.set_meta("storage_key_id", cipher.key_id_hex)
            state["recorded_key_id"] = cipher.key_id_hex
        if state["error"]:
            log.error("Шифрование копии: %s", state["error"])
            if strict and want:
                raise StorageError(state["error"],
                                   hint="Верните файл ключа из резервной копии или укажите его путь "
                                        "в storage.encryption_key_file.")
        if self.store.encrypt and path.startswith(os.path.abspath(self.cfg.data_dir) + os.sep):
            log.warning("Ключ шифрования лежит внутри каталога данных (%s): он защищает письма, "
                        "только если копию каталога писем уносят без него. Надёжнее хранить ключ "
                        "отдельно (storage.encryption_key_file) и копировать его в другое место.", path)
        return state

    def encryption_status(self) -> dict:
        """Состояние шифрования для интерфейса и консоли. Ключ здесь НЕ создаётся."""
        state = self._apply_encryption(strict=False, allow_generate=False)
        state.update(self.db.count_encrypted_messages())
        inside = state["key_path"].startswith(os.path.abspath(self.cfg.data_dir) + os.sep)
        state["key_inside_data_dir"] = inside
        return state

    def start(self) -> None:
        if self._started:
            return
        check_service(self.cfg)
        require_update_complete(self.cfg.data_dir)
        if self._recovery_pending:
            self._recover_files()
            self._recovery_pending = False
        orphans = self.db.reset_orphan_jobs()
        stale_runs = self.db.reset_orphan_runs()
        try:
            from .maintenance import startup_cleanup
            startup_cleanup(self)
        except Exception:  # noqa: BLE001
            log.exception("Уборка после прошлого запуска не удалась")
        if stale_runs:
            log.info("Закрыто незавершённых записей прогонов: %d.", stale_runs)
        if orphans:
            log.warning("Обнаружено прерванных заданий при старте: %s (возвращены в очередь/помечены)", orphans)
        self._started = True
        try:
            self._start_background()
        except BaseException:
            self.stop()
            raise
        log.info("Сервис запущен.")

    def _start_background(self) -> None:
        from .worker import QueueProxy, SchedulerProxy, WorkerHost, worker_process_enabled
        if self.role == "web" and worker_process_enabled(self.cfg):
            # Задания и расписания — в отдельном процессе: веб-интерфейс не делит с ними интерпретатор
            # (GIL) и не тормозит, пока идут копии. Здесь — их заместители (см. mailarchiver/worker.py).
            self.worker = WorkerHost(self)
            self.worker.start()
            if not self.worker.pid or not self.worker.alive():
                raise StorageError("Процесс заданий не подтвердил запуск.")
            self.queue = QueueProxy(self.worker, self)
            self.scheduler = SchedulerProxy(self.worker)
        else:
            self.queue.start()
            self.scheduler.start()
        if self.role == "web" and self.rt("journal", "enabled"):
            try:
                from .journal import ensure as _journal_ensure
                _journal_ensure(self)          # приём журналирования по SMTP (1.20.0), если включён
            except Exception:  # noqa: BLE001
                log.exception("Приём журналирования не запущен")

    def stop(self) -> None:
        try:
            from .journal import _server as _journal_server, stop as _journal_stop
            if _journal_server is not None and _journal_server.svc is self:
                _journal_stop()
        except Exception:  # noqa: BLE001
            log.debug("Приём журналирования не остановлен", exc_info=True)
        try:
            from .webmail import shutdown as _webmail_shutdown
            _webmail_shutdown(self)        # соединения почтового клиента с ящиками
        except Exception:  # noqa: BLE001
            log.debug("Соединения почтового клиента не закрыты", exc_info=True)
        if not self._started:
            self._close_db()
            return
        if self.worker is not None:
            self.worker.stop()
        else:
            self.scheduler.stop()
            self.queue.stop()
        self._started = False
        self._close_db()
        log.info("Сервис остановлен.")

    def _close_db(self) -> None:
        """Закрыть соединение потока службы и, для PostgreSQL, пул соединений."""
        if self.db is not None:
            try:
                self.db.close_all()
            except Exception:  # noqa: BLE001
                log.debug("Ошибка закрытия базы данных", exc_info=True)

    # -- настройки (БД переопределяет конфиг) --------------------------------
    def rt(self, section: str, key: str):
        """Значение настройки: переопределение из БД или значение из конфига."""
        override = self.db.get_setting(f"{section}.{key}", None)
        if override is not None:
            return override
        return self.cfg.get(section, key)

    def set_rt(self, section: str, key: str, value) -> None:
        self.db.set_setting(f"{section}.{key}", value)

    # -- параметры подключения ----------------------------------------------
    def connect_options(self) -> ConnectOptions:
        return ConnectOptions(
            connect_timeout_s=int(self.rt("backup", "connect_timeout_s")),
            socket_timeout_s=int(self.rt("backup", "socket_timeout_s")),
            verify_ssl=bool(self.rt("security", "imap_ssl_verify")),
            fetch_batch_size=int(self.rt("backup", "fetch_batch_size")),
            on_refresh_token=self._save_refresh_token,
            master=self.master_credentials(),
            server_auth=self.server_imap_auth,
            server_tls=self.server_imap_tls,
        )

    def server_imap_tls(self, account: Account) -> dict:
        """Проверка сертификата для ящика «через подключение» — по настройкам подключения."""
        from .mailservers.service import imap_tls_for
        return imap_tls_for(self, account)

    def server_imap_auth(self, account: Account):
        """Как войти в ящик, который копируется через подключение к почтовому серверу."""
        from .mailservers.service import imap_auth_for
        return imap_auth_for(self, account)

    def master_credentials(self) -> Optional[dict]:
        """Учётная запись администратора почты для ящиков «вход через администратора»."""
        if not bool(self.rt("mailadmin", "enabled")):
            return None
        return {"host": str(self.rt("mailadmin", "host") or "").strip(),
                "user": str(self.rt("mailadmin", "user") or "").strip(),
                "password": str(self.rt("mailadmin", "password") or ""),
                "mode": str(self.rt("mailadmin", "mode") or "sasl_plain"),
                "separator": str(self.rt("mailadmin", "separator") or "*")}

    def _save_refresh_token(self, account: Account, token: str) -> None:
        """Сервер OAuth2 выдал новый refresh-токен — сохранить его (Microsoft 365
        меняет токен при каждом обновлении, и старый со временем перестаёт работать)."""
        if account.id:
            self.db.set_account_oauth_refresh(int(account.id), token)
            log.info("Ящик «%s»: сохранён новый refresh-токен OAuth2.", account.name)

    # -- источник писем для экспорта/восстановления -------------------------
    def local_tz(self):
        """Часовой пояс пользователя (scheduler.timezone) — для границ дат и графиков."""
        from zoneinfo import ZoneInfo
        try:
            return ZoneInfo(str(self.rt("scheduler", "timezone") or "UTC"))
        except Exception:  # noqa: BLE001
            return ZoneInfo("UTC")

    def day_bounds_utc(self, date_from: Optional[str], date_to: Optional[str]):
        """Границы периода в UTC по датам в МЕСТНОМ времени пользователя.

        Даты писем хранятся в UTC, а «с 15.09 по 15.09» пользователь в Москве
        понимает по своим часам: письмо, пришедшее 15.09 в 01:30 по Москве
        (14.09 в 22:30 UTC), должно попасть в выгрузку за 15-е. Возвращает
        ``(начало, конец)`` — ISO-строки UTC или None, конец не включается.
        """
        from datetime import timedelta
        from .util import parse_day
        tz = self.local_tz()
        start = end = None
        d_from = parse_day(date_from) if date_from else None
        d_to = parse_day(date_to) if date_to else None
        if d_from and d_to and d_from > d_to:
            raise ValidationError("Начало периода позже его конца.", hint="Проверьте даты «с» и «по».")
        if d_from:
            start = datetime(d_from.year, d_from.month, d_from.day, tzinfo=tz).astimezone(timezone.utc).isoformat()
        if d_to:
            nxt = d_to + timedelta(days=1)
            end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz).astimezone(timezone.utc).isoformat()
        return start, end

    def iter_mail_items(self, account_id: int, folders: Optional[List[str]] = None,
                        date_from: Optional[str] = None, date_to: Optional[str] = None,
                        limit: int = 0, on_skip=None) -> Iterator[MailItem]:
        """Письма ящика для экспорта — постранично по id (устойчиво к параллельной записи).

        Письмо, которое не удалось прочитать (нет файла, нет ключа шифрования),
        раньше молча пропускалось с одной строкой в журнале службы, и экспорт
        сообщал «успешно, ошибок 0». Теперь о каждом таком письме сообщается
        вызовом ``on_skip(строка_индекса, текст_ошибки)``.
        """
        since, until = self.day_bounds_utc(date_from, date_to)
        page = 2000
        count = 0
        delimiters: Dict[str, str] = {}
        targets: List[Optional[str]] = list(dict.fromkeys(f for f in (folders or []) if f)) or [None]
        for fld in targets:
            last_id = 0
            while True:
                rows = self.db.export_rows(account_id, fld, since, until, last_id, page)
                if not rows:
                    break
                for row in rows:
                    last_id = row["id"]
                    try:
                        raw = self.store.read_message(account_id, row["stored_path"])
                    except Exception as exc:  # noqa: BLE001
                        text = getattr(exc, "message", None) or f"{type(exc).__name__}: {exc}"
                        log.warning("Письмо не прочитано при экспорте (%s): %s", row["stored_path"], text)
                        if on_skip is not None:
                            on_skip(row, text)
                        continue
                    idate = row["internaldate"] or ""
                    epoch = None
                    if idate:
                        try:
                            epoch = datetime.fromisoformat(idate).timestamp()
                        except (ValueError, TypeError):
                            epoch = None
                    yield MailItem(folder=row["folder"], raw=raw,
                                   flags=[f for f in (row["flags"] or "").split(",") if f],
                                   internaldate=epoch, message_id=row["message_id"] or "",
                                   size=row["size"] or len(raw),
                                   delimiter=self._folder_delimiter(row["folder"], row["stored_path"],
                                                                    delimiters, account_id))
                    count += 1
                    if limit and count >= limit:
                        return
                if len(rows) < page:
                    break

    def _folder_delimiter(self, folder: str, stored_path: str, cache: Dict[str, str],
                          account_id: Optional[int] = None) -> str:
        """Разделитель уровней папки на сервере — по тому, как она разложена на диске.

        Письмо лежит в «<папка>/cur/<файл>», где путь папки собран разбиением
        её имени по разделителю сервера. Разделитель в базе не хранится, но
        восстанавливается однозначно: «INBOX.Отчёты» на сервере с «.» лежит в
        INBOX/Отчёты, а на сервере с «/» — в каталоге «INBOX.Отчёты».
        """
        if folder in cache:
            return cache[folder]
        found = ""
        rel = os.path.dirname(os.path.dirname(stored_path or ""))
        if rel:
            for candidate in ("/", ".", "\\", "|", ":"):
                try:
                    if self.store.folder_relpath(folder, candidate) == rel:
                        found = candidate
                        break
                except Exception:  # noqa: BLE001
                    continue
        if not found and account_id is not None:
            # папку переименовали в почтовом клиенте: файлы писем остались в каталоге прежнего имени, а
            # разделитель сервера известен из списка папок клиента
            try:
                row = self.db.query_one("SELECT delimiter FROM webmail_folders WHERE account_id=? AND name=?",
                                        (account_id, folder))
                found = (row["delimiter"] or "") if row is not None else ""
            except Exception:  # noqa: BLE001
                found = ""
        cache[folder] = found
        return found

    def count_mail_items(self, account_id: int, folders: Optional[List[str]] = None,
                         date_from: Optional[str] = None, date_to: Optional[str] = None) -> int:
        """Сколько писем попадёт в экспорт — с учётом папок И периода."""
        since, until = self.day_bounds_utc(date_from, date_to)
        targets: List[Optional[str]] = list(dict.fromkeys(f for f in (folders or []) if f)) or [None]
        return sum(self.db.count_export_rows(account_id, fld, since, until) for fld in targets)

    # -- удобные фабрики -----------------------------------------------------
    def require_account(self, account_id: int, *, need_secret: bool = False) -> Account:
        acc = self.db.get_account(account_id)
        if acc is None:
            raise ValidationError(f"Ящик с id={account_id} не найден.")
        if need_secret and acc.secret_broken:
            raise ValidationError(
                f"Пароль ящика «{acc.name}» не расшифровывается текущим ключом шифрования.",
                hint="Файл secret.key в каталоге данных заменён или утрачен. "
                     "Откройте ящик и введите пароль заново.")
        return acc

    @staticmethod
    def now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()
