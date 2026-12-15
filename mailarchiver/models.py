"""
Модели предметной области: перечисления статусов, типов заданий, режимов
подключения и т.п. Используются строковые константы для удобной сериализации
в JSON и хранения в SQLite.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional


class JobType:
    BACKUP = "backup"          # резервное копирование ящика по IMAP
    RESTORE = "restore"        # восстановление копии обратно на IMAP
    EXPORT = "export"          # экспорт локальной копии (mbox/eml/msg/pst)
    IMPORT_PST = "import_pst"  # импорт .pst на сервер или в локальную копию
    TEST = "test"              # проверка подключения к ящику
    RETENTION = "retention"    # очистка по политике хранения
    VERIFY = "verify"          # проверка целостности локальной копии
    ANALYZE = "analyze"        # глубокий анализ содержимого писем (аналитика)
    SYNC_EMPLOYEES = "sync_employees"  # синхронизация справочника сотрудников с файлом
    STORAGE_CONVERT = "storage_convert"  # зашифровать/расшифровать уже сохранённые письма
    CHECK_LOGINS = "check_logins"        # проверить пароли (вход) сразу многих ящиков
    REPLICATE = "replicate"              # копия архива вне сервера (папка, rsync, S3)
    DB_SNAPSHOT = "db_snapshot"          # снимок базы данных
    SEARCH_INDEX = "search_index"        # индексация писем для поиска
    DEDUP_REPORT = "dedup_report"        # отчёт: сколько места займут одинаковые вложения, если хранить их один раз
    CLEANUP = "cleanup"                  # удаление архивов ящиков и прежних копий (групповые действия)
    BACKUP_ALL = "backup_all"            # копирование всех (или выбранных) ящиков по очереди, по одному
    QUARANTINE_CHECK = "quarantine_check"    # сравнить прежнюю копию ящика (карантин) с новой
    QUARANTINE_RESCUE = "quarantine_rescue"  # вернуть в архив письма, которые есть только в прежней копии
    FOLDERS_CHECK = "folders_check"      # проверить папки на сервере у многих ящиков
    SEARCH_REINDEX = "search_reindex"    # переиндексировать поиск по письмам выбранных ящиков
    AXIGEN_SYNC = "axigen_sync"          # сверка учётных записей сервера Axigen с архивом
    AXIGEN_ACTION = "axigen_action"      # изменения на сервере Axigen для выбранных ящиков
    SERVER_ACTION = "server_action"      # групповые действия с ящиками на почтовом сервере (Axigen и IMAP)
    SERVER_SYNC = "server_sync"          # сверка учётных записей подключённого почтового сервера
    REPLY_INDEX = "reply_index"          # индекс ответов на письма (раздел «Ответы на письма»)
    CASE_EXPORT = "case_export"          # выгрузка писем дела (раздел «Дела», 1.20.0)
    SEARCH_ATTACH = "search_attach"      # дочитать текст вложений уже проиндексированных писем (1.21.0)
    HISTORY = "history"
    COLD = "cold"
    NATIVE = "native"
    RESTORE_DRILL = "restore_drill"      # проверка восстановления: письма из архива и копии вне сервера (1.21.0)

    ALL = [BACKUP, RESTORE, EXPORT, IMPORT_PST, TEST, RETENTION, VERIFY, ANALYZE, SYNC_EMPLOYEES,
           STORAGE_CONVERT, CHECK_LOGINS, REPLICATE, DB_SNAPSHOT, SEARCH_INDEX, DEDUP_REPORT, CLEANUP,
           BACKUP_ALL, QUARANTINE_CHECK, QUARANTINE_RESCUE, FOLDERS_CHECK, SEARCH_REINDEX, AXIGEN_SYNC,
           AXIGEN_ACTION, SERVER_ACTION, SERVER_SYNC, REPLY_INDEX, CASE_EXPORT, SEARCH_ATTACH, RESTORE_DRILL,
           HISTORY, NATIVE, COLD]
    LABELS = {
        BACKUP: "Резервное копирование",
        RESTORE: "Восстановление",
        EXPORT: "Экспорт",
        IMPORT_PST: "Импорт PST",
        TEST: "Проверка подключения",
        RETENTION: "Очистка (ретеншн)",
        VERIFY: "Проверка целостности",
        ANALYZE: "Глубокий анализ писем",
        SYNC_EMPLOYEES: "Синхронизация сотрудников",
        STORAGE_CONVERT: "Шифрование копии",
        CHECK_LOGINS: "Проверка паролей",
        REPLICATE: "Копия вне сервера",
        DB_SNAPSHOT: "Снимок базы",
        SEARCH_INDEX: "Индексация поиска",
        DEDUP_REPORT: "Отчёт об одинаковых вложениях",
        CLEANUP: "Удаление архивов и прежних копий",
        BACKUP_ALL: "Копирование всех ящиков по очереди",
        QUARANTINE_CHECK: "Сравнение прежней копии с новой",
        QUARANTINE_RESCUE: "Возврат писем из прежней копии",
        FOLDERS_CHECK: "Проверка папок на сервере",
        SEARCH_REINDEX: "Переиндексация поиска",
        AXIGEN_SYNC: "Сверка с сервером Axigen",
        AXIGEN_ACTION: "Действия на сервере Axigen",
        SERVER_ACTION: "Действия с ящиками на сервере",
        SERVER_SYNC: "Сверка с почтовым сервером",
        REPLY_INDEX: "Индекс ответов на письма",
        CASE_EXPORT: "Выгрузка дела",
        SEARCH_ATTACH: "Чтение текста вложений",
        HISTORY: "Версии архива",
        COLD: "Внешняя копия версий",
        NATIVE: "Копирование через API",
        RESTORE_DRILL: "Проверка восстановления",
    }
    #: Задания, которые после перезапуска службы не продолжаются сами: они меняют
    #: почтовый сервер по кнопке администратора, а за время простоя состояние могли
    #: поменять вручную (например, открыть вход в WebAdmin) — повторять вслепую нельзя.
    NOT_RESUMABLE = frozenset({AXIGEN_ACTION, SERVER_ACTION})
    NOT_RESUMED_TEXT = ("Задание прервано перезапуском службы и само не продолжается: оно меняет почтовый сервер. "
                        "Что успело выполниться — в событиях задания; для остальных ящиков запустите действие "
                        "заново.")
    #: «Повторить» у таких заданий нет: повтор вслепую изменил бы ещё раз и уже изменённые ящики
    #: (например, выдал бы новые пароли тем, кому их уже раздали) — без проверки и подтверждения.
    NO_RETRY_TEXT = ("Задание меняло почтовый сервер — кнопкой «Повторить» оно не запускается: часть ящиков уже "
                     "изменена, и повтор сделал бы это ещё раз без проверки. Запустите действие заново из раздела "
                     "(«Ящики на сервере» или «Сервер Axigen») — проверка покажет, что осталось сделать.")


class JobStatus:
    QUEUED = "queued"          # ждёт в очереди
    RUNNING = "running"        # выполняется
    SUCCESS = "success"        # успешно завершено
    FAILED = "failed"          # завершено с ошибкой
    CANCELLED = "cancelled"    # отменено пользователем
    PARTIAL = "partial"        # завершено, но с частичными ошибками

    ACTIVE = [QUEUED, RUNNING]
    TERMINAL = [SUCCESS, FAILED, CANCELLED, PARTIAL]
    LABELS = {
        QUEUED: "В очереди",
        RUNNING: "Выполняется",
        SUCCESS: "Успешно",
        FAILED: "Ошибка",
        CANCELLED: "Отменено",
        PARTIAL: "Частично",
    }


class AuthType:
    PASSWORD = "password"      # логин/пароль (LOGIN/PLAIN)
    OAUTH2 = "oauth2"          # XOAUTH2 (Gmail, Microsoft 365)
    MASTER = "master"          # вход учётной записью администратора почты (пароль ящика не нужен)
    #: копирование через службу FTP Backup сервера Axigen (входит администратор Axigen);
    #: пароль ящика, если задан, нужен только операциям по IMAP (восстановление на сервер)
    AXIGEN_FTP = "axigen_ftp"
    #: вход через подключение к почтовому серверу (раздел «Почтовые серверы»): токен приложения
    #: (Microsoft 365, Google, Яндекс 360) или вход администратора сервера — пароль ящика не нужен
    SERVER = "server"

    ALL = [PASSWORD, OAUTH2, MASTER, AXIGEN_FTP, SERVER]
    LABELS = {PASSWORD: "логин и пароль", OAUTH2: "OAuth2", MASTER: "через администратора почты",
              AXIGEN_FTP: "через FTP Backup Axigen", SERVER: "через подключение к почтовому серверу"}


def account_has_credentials(acc) -> bool:
    """Есть ли у ящика чем войти на сервер (пароль, токен OAuth2 или вход администратора)."""
    if acc.auth_type == AuthType.OAUTH2:
        return bool(acc.oauth_refresh_token)
    if acc.auth_type in (AuthType.MASTER, AuthType.AXIGEN_FTP):
        return True
    if acc.auth_type == AuthType.SERVER:
        return bool(getattr(acc, "server_id", None))
    return bool(acc.password)


def imap_login_possible(acc) -> bool:
    """Можно ли войти в ящик по IMAP (восстановление, проверка папок и пароля).

    У ящика, который копируется через FTP Backup Axigen, вход по IMAP возможен,
    только если ему задан пароль.
    """
    if acc.auth_type == AuthType.AXIGEN_FTP:
        return bool(acc.password)
    return account_has_credentials(acc)


class Security:
    SSL = "ssl"                # неявный TLS (обычно порт 993)
    STARTTLS = "starttls"      # явный TLS (обычно порт 143)
    PLAIN = "plain"            # без шифрования (НЕ рекомендуется)

    ALL = [SSL, STARTTLS, PLAIN]
    LABELS = {
        SSL: "SSL/TLS (порт 993)",
        STARTTLS: "STARTTLS (порт 143)",
        PLAIN: "Без шифрования",
    }


class ExportFormat:
    PST = "pst"
    MBOX = "mbox"
    EML = "eml"
    MSG = "msg"

    ALL = [PST, MBOX, EML, MSG]


class ScheduleKind:
    CRON = "cron"
    INTERVAL = "interval"
    MANUAL = "manual"


@dataclass
class Account:
    """Представление почтового ящика (для передачи между слоями)."""

    id: Optional[int] = None
    name: str = ""
    host: str = ""
    port: int = 993
    username: str = ""
    password: str = ""            # расшифрованный (в БД хранится зашифрованным)
    auth_type: str = AuthType.PASSWORD
    security: str = Security.SSL
    enabled: bool = True
    folder_include: List[str] = field(default_factory=list)
    folder_exclude: List[str] = field(default_factory=list)
    # OAuth2
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    oauth_refresh_token: str = ""
    oauth_token_url: str = ""
    notes: str = ""
    retention_days: int = -1   # -1 = глобальная настройка; 0 = хранить всё; N = N дней
    #: True, если сохранённый секрет не расшифровывается текущим secret.key
    #: (ключ потерян или БД восстановлена из бэкапа без него). Ящик при этом
    #: остаётся видимым и редактируемым — нужно лишь ввести пароль заново.
    secret_broken: bool = False
    #: итог последней попытки входа: ok | auth_error | conn_error | no_password | secret_broken
    login_status: str = ""
    login_checked_at: str = ""
    login_error: str = ""
    #: даты резервных копий: первой и последней удачной (ISO, UTC)
    first_backup_at: str = ""
    last_backup_at: str = ""
    last_backup_status: str = ""
    #: удержание архива: до этой даты (ГГГГ-ММ-ДД) письма ящика не удаляются
    #: очисткой по сроку хранения; 9999-12-31 — бессрочно
    hold_until: str = ""
    #: почему удерживается: dismissed (сотрудник уволен) | manual (решение администратора)
    hold_reason: str = ""
    #: когда сотрудник уволен (ISO) — для ящиков уволенных сотрудников
    dismissed_at: str = ""
    #: копирование выключено автоматически при увольнении (вернётся при повторном приёме)
    auto_disabled: bool = False
    #: подключение к почтовому серверу, через которое копируется ящик (``auth_type = server``)
    server_id: Optional[int] = None
    #: сотрудник, которому принадлежит ящик (у сотрудника их может быть несколько). Только для чтения:
    #: create_account/update_account его не меняют — привязка идёт через Database.link_employee_account.
    employee_id: Optional[int] = None

    def on_hold(self, today: Optional[str] = None) -> bool:
        """Удерживается ли архив ящика (очистка по сроку не действует)."""
        if not self.hold_until:
            return False
        from datetime import date
        return self.hold_until >= (today or date.today().isoformat())

    def redacted(self) -> dict:
        """Словарь без секретов (для отдачи в API/логи)."""
        return {
            "id": self.id,
            "name": self.name,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "auth_type": self.auth_type,
            "server_id": self.server_id,
            "security": self.security,
            "enabled": self.enabled,
            "folder_include": self.folder_include,
            "folder_exclude": self.folder_exclude,
            "has_password": account_has_credentials(self),
            # можно ли войти в ящик по IMAP (у ящика FTP Backup Axigen — только если задан пароль)
            "imap_login": imap_login_possible(self),
            # Не секреты: без них форма ящика OAuth2 отправляла пустые значения,
            # и любое сохранение молча ломало копирование Gmail/M365.
            "oauth_client_id": self.oauth_client_id,
            "oauth_token_url": self.oauth_token_url,
            "has_oauth_secret": bool(self.oauth_client_secret),
            "notes": self.notes,
            "retention_days": self.retention_days,
            "secret_broken": self.secret_broken,
            "login_status": self.login_status,
            "login_checked_at": self.login_checked_at,
            "login_error": self.login_error,
            "first_backup_at": self.first_backup_at,
            "last_backup_at": self.last_backup_at,
            "last_backup_status": self.last_backup_status,
            "hold_until": self.hold_until,
            "hold_reason": self.hold_reason,
            "on_hold": self.on_hold(),
            "hold_expired": bool(self.hold_until) and not self.on_hold(),
            "dismissed_at": self.dismissed_at,
            "auto_disabled": self.auto_disabled,
        }
