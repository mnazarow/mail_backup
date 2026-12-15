"""
Загрузка и валидация конфигурации MailArchiver.

Конфигурация читается из YAML-файла и накладывается поверх значений по
умолчанию (:data:`DEFAULTS`). Часть параметров можно менять «на лету» через
веб-интерфейс — они хранятся в БД (таблица ``settings``) и переопределяют
значения из файла (см. :mod:`mailarchiver.database`).

Путь к файлу конфигурации определяется в порядке приоритета:
  1. аргумент ``--config`` / параметр функции :func:`load_config`;
  2. переменная окружения ``MAILARCHIVER_CONFIG``;
  3. ``/etc/mailarchiver/config.yaml``;
  4. ``<корень проекта>/config/config.yaml``.
"""
from __future__ import annotations

import copy
import errno
import math
import os
import re
import secrets
import shlex
from datetime import date
from typing import Any, Dict, Optional, Tuple

import yaml

from .errors import ConfigError
from .util import ensure_dir, atomic_write_text

# ---------------------------------------------------------------------------
# Значения по умолчанию — полный список настраиваемых параметров.
# Каждый параметр подробно описан в docs/ru/05-parameters-reference.md.
# ---------------------------------------------------------------------------
DEFAULTS: Dict[str, Any] = {
    "server": {
        "host": "127.0.0.1",          # адрес прослушивания веб-интерфейса
        "port": 8493,                  # порт веб-интерфейса
        "public_url": "",             # внешний URL (для ссылок), напр. https://mail.example.ru
        "workers": 1,                  # процессов uvicorn (обычно 1 из-за общего планировщика)
        "behind_proxy": False,         # доверять заголовкам X-Forwarded-* от reverse proxy
        # Адреса обратных прокси, которым можно верить (список или строка через запятую,
        # допустимы сети вида 10.0.0.0/8). Настоящий адрес клиента берётся как ПЕРВЫЙ
        # СПРАВА недоверенный хоп X-Forwarded-For. «*» отключает проверку (небезопасно).
        "trusted_proxies": "127.0.0.1, ::1",
        # Очередь заданий и планировщик — в отдельном процессе (тот же unit systemd): веб-интерфейс не
        # делит интерпретатор с копированием и не тормозит, пока идут копии. Меняется перезапуском.
        "worker_process": False,
        # Язык интерфейса по умолчанию (1.24.0): ru | en | auto (по языку браузера). Пользователь может
        # выбрать свой — на странице входа и в профиле (запоминается в браузере).
        "ui_language": "ru",
    },
    "security": {
        "dual_control": False,         # два администратора для выгрузки и опасных групповых действий
        "require_export_context": False,  # цель и получатель в заявке, без пересылки
        "download_alert": 0,            # предупредить независимо от блокировки
        "downloads_per_minute": 0,     # за 60 секунд для одного владельца, 0 без ограничения
        "auth_enabled": True,          # требовать вход в веб-интерфейс
        "session_ttl_hours": 12,       # срок жизни сессии
        "session_idle_minutes": 60,    # авто-выход при бездействии
        "min_password_length": 8,      # минимальная длина пароля пользователя
        "max_login_attempts": 5,       # блокировка после N неудачных попыток
        "lockout_minutes": 15,         # длительность блокировки
        "allow_password_login": True,
        "secure_cookie": False,        # True — только по HTTPS (ставьте за reverse proxy c TLS)
        "require_2fa": False,          # True — администраторы обязаны включить двухфакторный вход
        "mailbox_login": True,         # вход сотрудников в веб-интерфейс по email и паролю своего ящика
        "imap_ssl_verify": True,       # проверять TLS-сертификат IMAP-сервера
        # учётные записи единого входа (OIDC, SAML), не входившие через поставщика столько дней, отключаются
        # вместе с API-токенами (войдёт снова — включится); 0 — не отключать (1.25.0)
        "sso_inactive_days": 30,
    },
    "paths": {
        "data_dir": "",               # корень данных; если пусто — определяется автоматически
    },
    "database": {
        "busy_timeout_ms": 10000,      # ожидание блокировки SQLite
        "wal": True,                   # режим WAL (быстрее и надёжнее при конкурентном доступе)
        # PostgreSQL вместо SQLite (1.24.0): postgresql://пользователь:пароль@сервер:5432/база[?schema=имя].
        # Пусто — SQLite в каталоге данных. Перенос — «mailarchiver db-migrate» (docs/ru/03-installation.md).
        "url": "",
        "pool_size": 20,               # PostgreSQL: соединений в пуле
    },
    "storage": {
        "layout": "maildir",          # формат локального хранилища: maildir (по умолчанию)
        "compress": False,             # сжимать .eml на лету (gzip) — экономит место, чуть медленнее
        "fsync": True,                 # принудительный сброс на диск после записи письма
        "min_free_space_mb": 500,      # не начинать бэкап, если свободно меньше
        "verify_after_write": True,    # сверять размер/хеш после записи письма
        # Шифровать новые письма в локальной копии (AES-256-GCM). Ключ — отдельный
        # файл; без него зашифрованные письма не прочитать. Храните его копию
        # ОТДЕЛЬНО от каталога данных.
        "encrypt": False,
        "encryption_key_file": "",    # путь к ключу; пусто — <каталог данных>/storage.key
    },
    "backup": {
        "background_slots": 0,        # параллельность тяжёлых фоновых задач, 0 без отдельного лимита
        "adaptive_slots": False,       # ограничивать фон при высокой средней нагрузке CPU
        "max_concurrent_jobs": 2,      # сколько заданий выполняется одновременно
        "per_account_concurrency": 1,  # параллельных подключений к одному ящику
        "fetch_batch_size": 200,       # сколько писем запрашивать за раз (UID FETCH)
        "connect_timeout_s": 30,       # таймаут установления соединения
        "socket_timeout_s": 120,       # таймаут операций сокета
        "retry_attempts": 4,           # число повторов при временных сбоях
        "retry_initial_delay_s": 2,    # начальная задержка между повторами
        "retry_backoff": 2.0,          # множитель роста задержки
        "idle_reconnect_min": 30,      # переподключаться к IMAP не реже, чем раз в N минут
        "download_flags": True,        # сохранять флаги писем (\Seen, \Flagged и т.п.)
        "unreadable_folder_grace_runs": 3,  # после скольких прогонов подряд нечитаемая папка перестаёт считаться ошибкой
        "skip_larger_than_mb": 0,      # пропускать письма крупнее (0 — не пропускать)
        "folder_include": [],          # белый список папок (пусто — все)
        "folder_exclude": [],          # чёрный список папок (напр. ["[Gmail]/Spam", "Корзина"])
    },
    "retention": {
        # включить ежедневную очистку по ОБЩЕМУ сроку keep_days для ящиков, у
        # которых срок «как в общих настройках» (свой срок ящика действует всегда)
        "enabled": False,
        "cron": "30 4 * * *",          # когда запускать ежедневную очистку (минуты часы день месяц день_недели)
        "keep_days": 0,                # хранить письма не старше N дней (0 — бессрочно)
        "keep_last_runs": 30,          # сколько записей истории бэкапов хранить
        "delete_removed_from_server": False,  # удалять локально письма, удалённые на сервере
    },
    "export": {
        "default_engine": "auto",     # auto | aspose | native | mbox | eml
        "pst_format": "unicode",      # unicode (Outlook 2003+) | ansi (Outlook 97–2002)
        "pst_split_size_mb": 0,        # разбивать .pst на части по размеру (0 — не разбивать)
        "keep_days": 30,               # удалять готовые выгрузки старше N дней (0 — не удалять)
        "aspose_license_path": "",    # путь к файлу лицензии Aspose.Email (.lic)
        "outlook_target": "2016+",    # целевая версия Outlook (влияет на формат по умолчанию)
        "include_attachments": True,
        "tmp_dir": "",                # каталог для временных файлов экспорта
    },
    "scheduler": {
        "enabled": True,
        "timezone": "Europe/Moscow",  # часовой пояс для расписаний
        "misfire_grace_time_s": 3600,  # допуск на пропуск запуска
        "coalesce": True,              # объединять пропущенные запуски в один
    },
    "logging": {
        "level": "INFO",              # DEBUG | INFO | WARNING | ERROR
        "to_stdout": True,
    },
    "notifications": {
        "enabled": False,
        "smtp_host": "",
        "smtp_port": 587,
        "smtp_security": "starttls",  # starttls | ssl | none
        "smtp_user": "",
        "smtp_password": "",
        "mail_from": "",
        "mail_to": [],
        "on_success": False,
        "on_failure": True,
        "summary_enabled": True,       # еженедельная сводка администраторам (если уведомления включены)
        "summary_cron": "0 8 * * 1",  # когда отправлять сводку (по умолчанию понедельник 08:00)
        # Telegram и вебхук (1.20.0): то же сообщение, что уходит на почту
        "telegram_bot_token": "",      # токен бота от @BotFather (хранится зашифрованным)
        "telegram_chat_id": "",        # чат, группа или канал, куда писать (число или @имя канала)
        "telegram_api_url": "https://api.telegram.org",  # свой сервер Bot API, если нужен
        "webhook_url": "",             # адрес, на который POST-ом уходит JSON
        "webhook_format": "json",      # json (свой сервис) | slack (Slack, Mattermost, Rocket.Chat)
        "webhook_secret": "",          # подпись HMAC-SHA256 в заголовке X-MailArchiver-Signature
    },
    "search": {
        "defer_attachments": False,     # чтение вложений и OCR отдельным заданием
        "distributed_vectors": False,  # обработка поисковых векторов отдельными процессами PostgreSQL
        "semantic": False,             # отдельный локальный индекс с цитатами из разрешённых полей
        "enabled": True,               # индексировать письма для поиска (раздел «Почта» → поиск)
        "index_bodies": True,          # искать и по тексту писем (иначе — тема, адреса, вложения)
        "index_bodies_encrypted": False,  # индексировать текст, даже если копия шифруется (текст ляжет в базу открыто)
        "body_max_kb": 16,             # сколько текста письма индексировать, КБ (цитаты прошлых писем отбрасываются)
        "index_attachments": True,     # искать и по тексту вложений: PDF, Word, Excel, PowerPoint, OpenDocument, RTF (1.20.0)
        "attachment_max_kb": 10240,    # вложения крупнее (КБ) не разбираются
        "attachment_text_kb": 64,      # сколько текста вложений одного письма индексировать, КБ
        "attachment_time_s": 10,       # предел времени на разбор одного вложения, секунд (1.21.0)
        "ocr": False,                  # распознавать текст сканов и картинок (нужна программа tesseract), 1.21.0
        "ocr_lang": "rus+eng",         # языки распознавания (пакеты tesseract-ocr-rus, -eng)
        "ocr_max_pages": 5,            # страниц скана в PDF, не больше
        "ocr_time_s": 60,              # предел времени на распознавание одного вложения, секунд
    },
    "replies": {
        # Раздел «Ответы на письма» (1.16.0): связи «письмо — ответ» по заголовкам In-Reply-To и References.
        "enabled": True,               # вести индекс ответов (фоновое задание читает заголовки новых писем)
        "sla_hours": 24,               # срок ответа на входящее письмо, часов
        "sla_business": False,         # срок считать в рабочих часах (по work_days / work_hours)
        "holidays": [],                # даты без смены (ГГГГ-ММ-ДД)
        "extra_workdays": [],          # перенесённые смены в обычные выходные
        "work_days": "1-5",            # рабочие дни недели: 1 — понедельник … 7 — воскресенье
        "work_hours": "09:00-18:00",   # рабочее время (по часовому поясу планировщика)
        "internal_domains": [],        # свои домены сверх доменов ящиков архива (внутренняя переписка)
        "exclude_senders": [],         # не ждать ответа на письма этих адресов: адрес, @домен, домен или маска *
        "match_subject": True,         # ответ без In-Reply-To связывать по теме и собеседнику (в течение 14 дней)
    },
    "webmail": {
        # Почтовый клиент раздела «Почта» (1.17.0): писать письма и менять ящик на почтовом сервере.
        "enabled": True,               # выключено — «Почта» только показывает архив
        "admin_actions": True,         # администратор может писать и менять ящики сотрудников (с записью в аудит)
        "mark_read": True,             # открытое сотрудником письмо отмечать прочитанным (администратор — никогда)
        "auto_refresh_s": 120,         # проверять новую почту открытой папки раз в столько секунд (0 — не проверять)
        "max_attachments_mb": 25,      # вложения одного письма — не больше, МБ
        "save_sent": "auto",           # копия отправленного в «Отправленные»: auto | always | never
        "drafts_keep_days": 30,        # черновик, которого не касались столько дней, удаляется
        "undo_send_s": 5,              # «Отменить отправку»: столько секунд письмо ждёт перед отправкой (0 — сразу)
        "rules_interval_min": 5,       # правила и автоответ без открытого клиента: проверять «Входящие», минут (0 — нет)
        "push": True,                  # новая почта сразу (IMAP IDLE), пока клиент открыт
        "drafts_on_server": True,      # черновики клиента — и в папку «Черновики» сервера (видны на телефоне)
        "phishing_report_to": "",      # «Сообщить о фишинге»: адрес службы безопасности ('' — только в «Спам»)
        # проверки перед отправкой (1.20.0)
        "dlp_mode": "warn",            # конфиденциальные данные в письме: off | warn | block_external
        "warn_external": True,         # предупреждать, что письмо уходит за пределы организации
        "warn_recipients": 20,         # предупреждать, если в «Кому» и «Копии» больше адресатов (0 — нет)
        "smime_ca_file": "",           # доверенные центры организации для подписей S/MIME (PEM), кроме системных
        "send_limit_hour": 300,        # адресатов в час с одного ящика (0 — без предела), 1.21.0
        # уведомления о новой почте на компьютер и телефон сотрудника (Web Push), 1.22.0
        "web_push": False,             # разрешить сотрудникам включать уведомления на своих устройствах
        "web_push_preview": True,      # показывать в уведомлении отправителя и тему (иначе — «Новое письмо»)
        "web_push_poll_min": 5,        # ящик без IMAP IDLE: проверять «Входящие» раз в столько минут
        "web_push_idle_days": 90,      # подписка устройства, с которого столько дней не входили в архив, удаляется (0 — нет), 1.25.0
        "web_push_hosts": ["fcm.googleapis.com", "push.services.mozilla.com", "push.apple.com",
                           "notify.windows.com"],   # службы доставки браузеров, куда архиву можно слать
        "web_push_contact": "",        # адрес для служб доставки (mailto: или https://; '' — адрес сервера)
    },
    "audit": {
        # Аудит (1.21.0): срок хранения и копия на сервер журналов (syslog / SIEM)
        "keep_days": 365,              # записи старше удаляются (0 — хранить всегда)
        "message_views": True,         # записывать, кто из персонала открывал письма ящиков (раз в час на письмо)
        "syslog_host": "",             # сервер журналов ('' — не пересылать)
        "syslog_port": 514,
        "syslog_proto": "udp",         # udp | tcp | tls
        "syslog_tls_verify": True,     # для tls — проверять сертификат сервера
        "syslog_hostname": "",         # имя узла в сообщениях ('' — имя сервера)
    },
    "settings_backup": {
        # Ежедневная копия настроек (1.27.0): вместе со снимком базы, в каталоге settings-backups; с паролем —
        # и в копию вне сервера (читается паролем без secret.key)
        "enabled": True,
        "keep": 14,                    # сколько ежедневных копий хранить
        "password": "",               # пароль копий (секрет; пусто — шифруются ключом secret.key)
    },
    "drill": {
        # Проверка восстановления (1.21.0): случайные письма каждого ящика читаются и сверяются
        "enabled": True,
        "cron": "15 5 1 * *",          # когда (по умолчанию — 1-го числа в 05:15)
        "sample": 50,                  # писем на ящик
        "snapshot": True,              # развернуть свежий снимок базы на пробу (1.26.0)
    },
    "cases": {
        # Дела (1.21.0)
        "export_keep_days": 0,         # выгрузки дел старше удаляются (0 — хранить, пока не удалено дело)
        "sign_exports": True,          # подписывать опись выгрузки ключом Ed25519 сервера
    },
    "journal": {
        # Приём журналирования по SMTP (1.20.0): копия каждого письма организации — сразу в архив
        "enabled": False,
        "listen": "127.0.0.1",         # адрес, на котором слушать (0.0.0.0 — все)
        "port": 2525,
        "allowed_ips": ["127.0.0.1", "::1"],  # почтовые серверы, которым можно отправлять журнал
        "address": "",                 # адрес журнала (в конверте): сам он ящиком не считается
        "folder": "Журнал",            # папка архива ящика для писем из журнала
        "unwrap_exchange": True,       # разворачивать журнальные отчёты Exchange (исходное письмо — вложением)
        "tls_cert": "",                # сертификат и ключ для STARTTLS (PEM)
        "tls_key": "",
        "require_tls": False,          # не принимать письма без STARTTLS
        "auth_user": "",               # SMTP AUTH: логин почтового сервера ('' — без входа), 1.21.0
        "auth_password": "",           # и пароль (хранится зашифрованным); вход — только после STARTTLS
        "client_ca": "",               # центр, выдавший сертификаты почтовым серверам (PEM): без сертификата — отказ
        "max_size_mb": 50,
    },
    "ldap": {
        # Вход администраторов и операторов через LDAP / Active Directory (1.20.0)
        "enabled": False,
        "url": "",                    # ldaps://dc.company.local или ldap://dc.company.local (со StartTLS)
        "starttls": True,             # для ldap:// — включить шифрование StartTLS
        "verify_ssl": True,           # проверять сертификат сервера
        "bind_dn": "",                # служебная учётная запись для поиска (DN или svc@company.local)
        "bind_password": "",          # её пароль (хранится зашифрованным)
        "base_dn": "",                # где искать пользователей: DC=company,DC=local
        "user_filter": "(&(objectClass=user)(sAMAccountName={login}))",  # {login} — введённый логин
        "admin_group": "",            # DN группы администраторов архива
        "operator_group": "",         # DN группы операторов
        "nested_groups": True,        # учитывать вложенные группы (Active Directory)
        "employee_login": False,      # сотрудники входят доменным паролем в архив своих ящиков (по адресу mail)
        "sync_users": True,           # раз в час сверять пользователей из каталога: исключённых — отключать (1.21.0)
        "employee_base_dn": "",       # где искать сотрудников для справочника ('' — как base_dn), 1.21.0
        "employee_filter": "(&(objectCategory=person)(objectClass=user)(mail=*))",  # кто — сотрудник
        "timeout_s": 10,
    },
    "oidc": {
        # Единый вход через OpenID Connect (1.22.0): Keycloak, Entra ID, ADFS, Google, Authentik, Okta…
        "enabled": False,
        "issuer": "",                 # https://sso.company.ru/realms/company (адрес издателя)
        "client_id": "",
        "client_secret": "",          # секрет клиента (хранится зашифрованным); '' — публичный клиент с PKCE
        "scopes": "openid email profile",
        "username_claim": "preferred_username",   # логин в архиве (иначе — email, sub)
        "role_claim": "groups",       # утверждение с группами/ролями; путь через точку: realm_access.roles
        "admin_values": [],           # группы/роли администраторов архива
        "operator_values": [],        # группы/роли операторов
        "employee_login": False,      # остальные — сотрудники: архив своих ящиков по адресу email
        "use_userinfo": False,        # дополнять данные из userinfo (если групп нет в id_token)
        # вход сотрудника по адресу без утверждения email_verified (Entra ID, ADFS его не присылают) — только
        # если адреса у поставщика задаёт администратор, а не сам пользователь (1.25.0)
        "trust_unverified_email": False,
        "button_text": "Войти через единый вход",
        "redirect_uri": "",           # '' — <server.public_url или адрес запроса>/api/auth/oidc/callback
        "verify_ssl": True,
    },
    "saml": {
        # Единый вход через SAML 2.0 (1.23.0): ADFS, Entra ID, Keycloak, Shibboleth, Okta…
        "enabled": False,
        "idp_metadata_url": "",       # адрес описания поставщика (FederationMetadata.xml, …/protocol/saml/descriptor)
        "idp_entity_id": "",          # идентификатор поставщика ('' — из описания)
        "idp_sso_url": "",            # адрес входа (HTTP-Redirect) ('' — из описания)
        "idp_cert": "",               # сертификат подписи поставщика (PEM или base64; '' — из описания)
        "sp_entity_id": "",           # идентификатор архива ('' — <адрес интерфейса>/api/auth/saml/metadata)
        "acs_url": "",                # адрес приёма ответа ('' — <адрес интерфейса>/api/auth/saml/acs)
        "username_attribute": "",     # атрибут с логином ('' — NameID)
        "email_attribute": "",        # атрибут с адресом почты ('' — email, mail, emailaddress…)
        "role_attribute": "groups",   # атрибут с группами/ролями
        "admin_values": [],           # группы администраторов архива
        "operator_values": [],        # группы операторов
        "employee_login": False,      # остальные — сотрудники: архив своих ящиков по адресу почты
        "button_text": "Войти через SAML",
        "verify_ssl": True,           # проверять сертификат https при чтении описания поставщика
    },
    "mailadmin": {
        # Вход в ящики учётной записью администратора почты — без паролей сотрудников.
        # Работает, если почтовый сервер это умеет: Dovecot (master users), Cyrus и
        # Zimbra (SASL PLAIN с authzid). Axigen такой вход не документирует.
        "enabled": False,
        "host": "",                   # IMAP-сервер, которому можно отправлять пароль администратора
        "user": "",                   # логин администратора почты
        "password": "",               # пароль (хранится в БД зашифрованным)
        "mode": "sasl_plain",         # sasl_plain (AUTHENTICATE PLAIN с authzid) | separator (ящик*админ)
        "separator": "*",             # разделитель для режима separator (Dovecot: auth_master_user_separator)
    },
    "axigen": {
        # Работа с почтовым сервером Axigen: учётные записи, копирование ящиков без
        # паролей через службу FTP Backup, изменения на сервере по кнопке, мониторинг.
        "enabled": False,
        "host": "",                   # адрес сервера Axigen (CLI и FTP Backup)
        "cli_port": 7000,              # порт CLI (по умолчанию 7000)
        "cli_tls": "none",            # none | tls — CLI через SSL-слушатель (нужно, если сервер в другой сети)
        "admin_user": "admin",        # администратор Axigen (можно отдельного, с ограниченными правами)
        "admin_password": "",         # пароль (хранится в БД зашифрованным)
        "tls_verify": True,            # проверять сертификат сервера по цепочке доверия
        "cli_cert_sha256": "",        # отпечаток сертификата CLI, которому доверять (вместо цепочки)
        "imap_host": "",              # адрес IMAP этого сервера — как у ящиков (для сверки и новых ящиков)
        "domains": [],                 # с какими доменами работать (пусто — со всеми)
        "allow_changes": False,        # разрешить изменения на сервере (блокировка, пароли, очистка, удаление)
        "ftp_port": 21,                # порт службы FTP Backup
        "ftp_tls": "none",            # none | explicit (AUTH TLS) | implicit (SSL-слушатель)
        "ftp_cert_sha256": "",        # отпечаток сертификата FTP Backup, которому доверять
        "ftp_user": "",               # пусто — тот же администратор, что для CLI
        "ftp_password": "",           # пусто — тот же пароль (хранится в БД зашифрованным)
        "ftp_account_path": "",       # шаблон пути к ящику на FTP; пусто — найти самому
        "ftp_name_encoding": "auto",  # auto | utf7 | utf8 — как служба пишет имена папок
        "ftp_exclude_folders": ["Calendar", "Contacts", "Tasks", "Notes", "Journal",
                                "Календарь", "Контакты", "Задачи", "Заметки", "Дневник"],
        "timeout_s": 60,               # таймаут операций с сервером, секунды
        "allow_plaintext": False,      # разрешить вход без шифрования к другой машине (пароль виден в сети)
        "sync_enabled": False,         # сверять учётные записи с архивом по расписанию
        "sync_cron": "40 4 * * *",    # когда сверять (минуты часы день месяц день_недели)
        "sync_add_new": False,         # заводить в архиве ящики для новых учётных записей
        "new_mailbox_auth": "axigen_ftp",  # как копировать новые ящики: axigen_ftp | password
        "monitor_enabled": True,       # проверять сервер каждые 15 минут и сообщать о проблемах
        "alert_queue": 500,            # предупреждать, если в очереди писем не меньше (0 — нет)
        "alert_license_days": 30,      # предупреждать за N дней до конца лицензии (0 — нет)
        "alert_quota_percent": 90,     # предупреждать, если ящик заполнен на N % квоты (0 — нет)
    },
    "monitoring": {
        "metrics_enabled": False,      # отдавать метрики по адресу /metrics (Prometheus, Zabbix)
        "metrics_token": "",          # токен доступа (Authorization: Bearer …); хранится в БД зашифрованным
        "metrics_allowed_ips": ["127.0.0.1", "::1"],  # с каких адресов пускать без токена
        "per_account_metrics": True,   # метрики по каждому ящику (дата последней копии и т. п.)
    },
    # Только из файла. Через HTTP нельзя задать произвольный путь к хранилищу.
    "history": {
        "s3_lock_days": 0, "s3_lock_mode": "GOVERNANCE",
        "roots": [], "cron": "", "compression": "gzip", "heal_live": False, "verify_after": True,
        "assurance_after": False, "loss_percent": 10,
        "rpo_hours": 24, "rto_minutes": 60, "native": [], "trial_after": False, "cold_cron": "",
    },
    "replica": {
        # Копия архива ВНЕ сервера: письма и снимки базы уезжают в сетевую папку,
        # на другой сервер по SSH (rsync) или в S3-совместимое хранилище.
        "enabled": False,              # делать копию по расписанию
        "target": "dir",              # куда: dir (сетевая папка/диск) | rsync (сервер по SSH) | s3
        "cron": "0 6 * * *",          # когда (минуты часы день месяц день_недели)
        "include_db": True,            # класть в копию снимки базы
        "db_snapshot_keep": 3,         # сколько снимков базы хранить на сервере (0 — не делать)
        "mirror_deletions": True,      # удалять в копии письма, удалённые из архива (очистка по сроку)
        "max_delete_percent": 50,      # защита: не удалять за прогон больше N % файлов копии
        "parallel": 4,                 # сколько файлов отправлять одновременно (папка, S3)
        "verify_every_days": 7,        # раз в N дней сверять копию полностью (0 — не сверять)
        "heal_live": False,            # восстанавливать повреждённые EML из проверенной реплики
        "timeout_s": 120,              # таймаут сетевых операций, секунды
        "dir_path": "",               # папка: путь к смонтированной сетевой папке или диску
        "rsync_dest": "",             # SSH: пользователь@сервер:/путь
        "ssh_port": 22,                # SSH: порт
        "ssh_key_file": "",           # SSH: закрытый ключ (пусто — ключ службы replica_ssh_key)
        "bwlimit_kbps": 0,             # SSH: ограничение скорости, КБ/с (0 — без ограничения)
        "s3_endpoint": "",            # S3: адрес хранилища, напр. https://storage.yandexcloud.net
        "s3_region": "ru-central1",   # S3: регион
        "s3_bucket": "",              # S3: бакет
        "s3_prefix": "mailarchiver/",  # S3: папка (префикс) внутри бакета
        "s3_access_key": "",          # S3: идентификатор ключа доступа
        "s3_secret_key": "",          # S3: секретный ключ (хранится в БД зашифрованным)
        "s3_path_style": True,         # S3: адресация bucket в пути (нужна MinIO; Yandex понимает обе)
        "s3_storage_class": "",       # S3: класс хранилища (пусто — по умолчанию; COLD — холодное у Yandex)
        "s3_verify_ssl": True,         # S3: проверять сертификат хранилища
    },
    "employees": {
        "sync_enabled": False,         # синхронизировать справочник сотрудников по расписанию
        "source_type": "file",        # откуда берём список: file (файл на сервере) | url | ldap (каталог, 1.21.0)
        "source_file": "",            # путь к файлу CSV/XLSX на сервере (выгрузка из кадровой системы)
        "source_url": "",             # адрес выгрузки http(s):// (когда source_type = url)
        "source_url_user": "",        # логин HTTP Basic, если адрес закрыт авторизацией
        "source_url_password": "",    # пароль HTTP Basic (хранится в БД зашифрованным)
        "source_url_verify_ssl": True,  # проверять сертификат сервера-источника
        "source_url_timeout_s": 60,    # сколько ждать ответа от сервера-источника, секунды
        "source_url_format": "auto",  # чем разбирать ответ: auto | csv | xlsx
        "cron": "0 5 * * *",          # когда синхронизировать (минуты часы день месяц день_недели)
        "create_accounts": True,       # заводить почтовые ящики для новых сотрудников
        # --- шаблон настроек создаваемых ящиков ---
        # Всё, что ниже, применяется к ящику, который заводится автоматически
        # при появлении сотрудника. В шаблонах строк доступны подстановки
        # {email} {local} {domain} {full_name} {position} {department}
        # {external_id} (см. mailarchiver/employees.py: render_account_field).
        "account_host": "",           # IMAP-сервер создаваемых ящиков
        "account_port": 993,           # порт создаваемых ящиков
        "account_security": "ssl",    # шифрование создаваемых ящиков: ssl | starttls | plain
        "account_name_template": "{full_name}",  # название ящика в списке
        "account_username_template": "{email}",  # логин для входа в почту
        "account_notes_template": "Создан автоматически для сотрудника.",  # заметка в карточке ящика
        "account_enabled": False,      # включать созданный ящик сразу (без пароля копирование не пойдёт)
        "account_folder_include": [],  # какие папки копировать (пусто = все)
        "account_folder_exclude": [],  # какие папки пропускать
        "account_retention_days": -1,  # срок хранения: -1 = как в общих настройках, 0 = вечно, N = дней
        "account_schedule_enabled": False,  # заводить расписание копирования новому ящику
        "account_schedule_cron": "0 2 * * *",  # расписание копирования (минуты часы день месяц день_недели)
        "account_use_master": False,   # заводить ящики с входом через администратора почты (без паролей)
        "account_use_axigen_ftp": False,  # заводить ящики с копированием через FTP Backup Axigen (без паролей)
        # --- уволенные сотрудники ---
        "dismiss_from_file": True,     # отмечать уволенными тех, кто помечен так в выгрузке
        "dismiss_missing_days": 0,     # уволен, если не встречается в выгрузке N дней (0 — не считать)
        "dismissed_action": "final_backup_disable",  # final_backup_disable | keep
        "dismissed_keep_years": 5,     # сколько лет хранить архив уволенного (0 — бессрочно)
    },
}



#: Допустимые диапазоны числовых параметров: «секция.ключ» → (минимум, максимум).
#: Нужны и при старте (Config.validate), и при сохранении настроек из веб-интерфейса.
#: Без них, например, отрицательный security.session_ttl_hours выдавал cookie с
#: Max-Age в прошлом: вход «успешен», но каждая следующая страница — 401, и
#: починить это через интерфейс уже нельзя.
VALUE_RANGES: Dict[str, tuple] = {
    # server
    "server.port": (1, 65535),
    "server.workers": (1, 64),
    # security
    "security.download_alert": (0, 100000),
    "security.downloads_per_minute": (0, 100000),
    "security.session_ttl_hours": (1, 8760),
    "security.session_idle_minutes": (1, 10080),
    "security.min_password_length": (4, 128),
    "security.max_login_attempts": (1, 1000),
    "security.lockout_minutes": (1, 1440),
    "security.sso_inactive_days": (0, 3650),
    # storage
    "storage.min_free_space_mb": (0, 10_000_000),
    # backup
    "backup.background_slots": (0, 16),
    "backup.max_concurrent_jobs": (1, 16),
    "backup.per_account_concurrency": (1, 16),
    "backup.fetch_batch_size": (1, 10000),
    "backup.connect_timeout_s": (1, 3600),
    "backup.socket_timeout_s": (1, 86400),
    "backup.retry_attempts": (1, 50),
    "backup.retry_initial_delay_s": (0, 3600),
    "backup.retry_backoff": (1.0, 10.0),
    "backup.idle_reconnect_min": (1, 1440),
    "backup.unreadable_folder_grace_runs": (0, 1000),
    "backup.skip_larger_than_mb": (0, 100000),
    # retention
    "retention.keep_days": (0, 36500),
    "retention.keep_last_runs": (1, 100000),
    # export
    "export.pst_split_size_mb": (0, 1_000_000),
    "export.keep_days": (0, 3650),
    # scheduler
    "scheduler.misfire_grace_time_s": (1, 604800),
    # employees
    "employees.source_url_timeout_s": (1, 3600),
    "employees.account_port": (1, 65535),
    "employees.account_retention_days": (-1, 36500),
    "employees.dismiss_missing_days": (0, 3650),
    "employees.dismissed_keep_years": (0, 100),
    # axigen
    "axigen.cli_port": (1, 65535),
    "axigen.ftp_port": (1, 65535),
    "axigen.timeout_s": (5, 3600),
    "axigen.alert_queue": (0, 10_000_000),
    "axigen.alert_license_days": (0, 3650),
    "axigen.alert_quota_percent": (0, 100),
    # replica
    "search.body_max_kb": (1, 1024),
    "search.attachment_max_kb": (64, 512000),
    "search.attachment_text_kb": (1, 4096),
    "replies.sla_hours": (1, 8760),
    "webmail.auto_refresh_s": (0, 3600),
    "webmail.max_attachments_mb": (1, 30),
    "webmail.drafts_keep_days": (1, 365),
    "webmail.undo_send_s": (0, 30),
    "webmail.warn_recipients": (0, 1000),
    "ldap.timeout_s": (2, 120),
    "journal.port": (1, 65535),
    "journal.max_size_mb": (1, 500),
    "webmail.send_limit_hour": (0, 100000),
    "webmail.web_push_poll_min": (1, 60),
    "webmail.web_push_idle_days": (0, 3650),
    "audit.keep_days": (0, 36500),
    "audit.syslog_port": (1, 65535),
    "cases.export_keep_days": (0, 36500),
    "drill.sample": (1, 1000),
    "search.attachment_time_s": (1, 600),
    "search.ocr_max_pages": (1, 100),
    "search.ocr_time_s": (5, 1800),
    "webmail.rules_interval_min": (0, 1440),
    "replica.db_snapshot_keep": (0, 365),
    "settings_backup.keep": (1, 365),
    "history.loss_percent": (1, 100),
    "history.rpo_hours": (1, 8760),
    "history.s3_lock_days": (0, 3650),
    "history.rto_minutes": (1, 525600),
    "replica.max_delete_percent": (0, 100),
    "replica.parallel": (1, 32),
    "replica.verify_every_days": (0, 365),
    "replica.timeout_s": (5, 3600),
    "replica.ssh_port": (1, 65535),
    "replica.bwlimit_kbps": (0, 10_000_000),
    # notifications / database / logging
    "notifications.smtp_port": (1, 65535),
    "database.busy_timeout_ms": (100, 600000),
    "database.pool_size": (2, 500),
}


def parse_work_days(text: str, strict: bool = False) -> frozenset:
    """Рабочие дни недели из строки «1-5», «1,2,3,4,5» или «1-4,6» (1 — понедельник … 7 — воскресенье).

    ``strict`` — неверная строка даёт ``ValueError`` (проверка при сохранении), иначе — понедельник–пятница.
    """
    days = set()
    try:
        for chunk in str(text or "").replace(" ", "").split(","):
            if not chunk:
                continue
            lo, _, hi = chunk.partition("-")
            a, b = int(lo), int(hi or lo)
            if not (1 <= a <= 7 and 1 <= b <= 7 and a <= b):
                raise ValueError(chunk)
            days.update(range(a, b + 1))
        if not days:
            raise ValueError("пусто")
    except ValueError:
        if strict:
            raise ValueError("Рабочие дни: номера дней недели от 1 (понедельник) до 7 (воскресенье) через запятую "
                             "или диапазоном, например «1-5».") from None
        return frozenset(range(1, 6))
    return frozenset(days)


def parse_work_hours(text: str, strict: bool = False) -> Tuple[int, int]:
    """Рабочее время «09:00-18:00» → (минута начала, минута конца) от полуночи.

    ``strict`` — неверная строка даёт ``ValueError``, иначе — 9:00–18:00.
    """
    try:
        lo, _, hi = str(text or "").replace(" ", "").replace("–", "-").partition("-")

        def minutes(value: str) -> int:
            h, _, m = value.partition(":")
            hh, mm = int(h), int(m or 0)
            if not (0 <= hh <= 24 and 0 <= mm < 60) or (hh == 24 and mm):
                raise ValueError(value)
            return hh * 60 + mm
        start, end = minutes(lo), minutes(hi)
        if start >= end:
            raise ValueError(text)
    except ValueError:
        if strict:
            raise ValueError("Рабочее время: начало и конец через дефис, например «09:00-18:00»; конец позже "
                             "начала.") from None
        return 9 * 60, 18 * 60
    return start, end


def check_value_range(full_key: str, value):
    """Проверить число по таблице :data:`VALUE_RANGES`.

    Возвращает текст ошибки или None. Не-числа и неизвестные ключи пропускает:
    тип проверяется отдельно, по значению по умолчанию.
    """
    bounds = VALUE_RANGES.get(full_key)
    if isinstance(value, float) and not math.isfinite(value):
        return f"Параметр «{full_key}» должен быть конечным числом."
    if not bounds or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    low, high = bounds
    if value < low or value > high:
        return f"Параметр «{full_key}» должен быть в диапазоне {low}\u2013{high} (получено {value})."
    return None


#: Допустимые значения параметров-перечислений. Без проверки, например,
#: scheduler.timezone «Mars/Olympus» молча превращался в UTC, и все расписания
#: съезжали на 3 часа, а неизвестный движок экспорта ронял каждый экспорт.
VALUE_CHOICES: Dict[str, tuple] = {
    "history.compression": ("gzip", "zstd"),
    "history.s3_lock_mode": ("GOVERNANCE", "COMPLIANCE"),
    "logging.level": ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
    "export.default_engine": ("auto", "aspose", "native", "mbox", "eml"),
    "export.pst_format": ("unicode", "ansi"),
    "notifications.smtp_security": ("starttls", "ssl", "none"),
    "notifications.webhook_format": ("json", "slack"),
    "webmail.save_sent": ("auto", "always", "never"),
    "server.ui_language": ("ru", "en", "auto"),
    "audit.syslog_proto": ("udp", "tcp", "tls"),
    "webmail.dlp_mode": ("off", "warn", "block_external"),
    "employees.source_type": ("file", "url", "ldap"),
    "employees.source_url_format": ("auto", "csv", "xlsx"),
    "employees.account_security": ("ssl", "starttls", "plain"),
    "replica.target": ("dir", "rsync", "s3"),
    "mailadmin.mode": ("sasl_plain", "separator"),
    "employees.dismissed_action": ("final_backup_disable", "keep"),
    "axigen.cli_tls": ("none", "tls"),
    "axigen.ftp_tls": ("none", "explicit", "implicit"),
    "axigen.ftp_name_encoding": ("auto", "utf7", "utf8"),
    "axigen.new_mailbox_auth": ("axigen_ftp", "password"),
}

#: Параметры, которые задаются ТОЛЬКО в config.yaml: они нужны до запуска
#: веб-сервера (адрес, порт, вывод журнала) или касаются самого хранилища.
#: Из интерфейса их не меняем: неверный порт, сохранённый через веб, сделал бы
#: интерфейс недоступным после перезапуска, а исправить это из него же нельзя.
FILE_ONLY_SETTINGS = frozenset({
    *("history." + key for key in DEFAULTS["history"]),
    "backup.background_slots", "backup.adaptive_slots", "search.distributed_vectors", "search.defer_attachments",
    "security.require_export_context", "security.download_alert",
    "search.semantic", "security.dual_control", "security.downloads_per_minute",
    "replies.holidays", "replies.extra_workdays",
    "server.host", "server.port", "server.workers", "logging.to_stdout",
    "paths.data_dir", "database.busy_timeout_ms", "database.wal", "database.url", "database.pool_size",
    "export.tmp_dir", "server.worker_process",
})

#: Параметры, которые больше ничего не делают (оставлены в DEFAULTS, чтобы
#: старые config.yaml не давали ошибок). Через интерфейс не сохраняются.
UNSUPPORTED_SETTINGS = frozenset({
    "security.allow_password_login", "storage.layout", "backup.idle_reconnect_min",
    "backup.per_account_concurrency",
    "export.outlook_target", "export.include_attachments",
    "retention.delete_removed_from_server",
})

_TRUE_WORDS = {"true", "1", "yes", "on", "да", "вкл"}
_FALSE_WORDS = {"false", "0", "no", "off", "нет", "выкл", ""}


def coerce_setting(full_key: str, value):
    """Привести значение параметра к типу его значения по умолчанию — СТРОГО.

    Возвращает приведённое значение или бросает ``ValueError`` с понятным
    текстом. Раньше ``bool("false")`` давал True (строка «false» ВКЛЮЧАЛА
    шифрование), NaN проходил проверку диапазона и ломал раздел «Настройки»,
    а строка вместо списка папок превращалась в список отдельных букв.
    """
    section, _, key = full_key.partition(".")
    if key not in DEFAULTS.get(section, {}):
        raise ValueError(f"Неизвестный параметр «{full_key}».")
    default = DEFAULTS[section][key]
    out: Any
    if isinstance(default, bool):
        if isinstance(value, bool):
            out = value
        elif isinstance(value, int) and value in (0, 1):
            out = bool(value)
        elif isinstance(value, str) and value.strip().lower() in _TRUE_WORDS | _FALSE_WORDS:
            out = value.strip().lower() in _TRUE_WORDS
        else:
            raise ValueError(f"Параметр «{full_key}» должен быть «да» или «нет» (true/false).")
    elif isinstance(default, int):
        if isinstance(value, bool):
            raise ValueError(f"Параметр «{full_key}» должен быть целым числом.")
        if isinstance(value, float) and math.isfinite(value) and value.is_integer():
            value = int(value)
        if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
            value = int(value.strip())
        if not isinstance(value, int):
            raise ValueError(f"Параметр «{full_key}» должен быть целым числом.")
        out = value
    elif isinstance(default, float):
        if isinstance(value, bool):
            raise ValueError(f"Параметр «{full_key}» должен быть числом.")
        try:
            out = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"Параметр «{full_key}» должен быть числом.") from None
        if not math.isfinite(out):
            raise ValueError(f"Параметр «{full_key}» должен быть конечным числом.")
    elif isinstance(default, list):
        if isinstance(value, str):
            items = [part for chunk in value.splitlines() for part in chunk.split(",")]
        elif isinstance(value, (list, tuple)):
            items = list(value)
        else:
            raise ValueError(f"Параметр «{full_key}» должен быть списком.")
        out = []
        for item in items:
            if full_key in ("replies.holidays", "replies.extra_workdays") and isinstance(item, date):
                item = item.isoformat()
            if isinstance(item, bool) or not isinstance(item, (str, int, float)):
                raise ValueError(f"Параметр «{full_key}»: элементы списка должны быть строками.")
            text = str(item).strip()
            if text and text not in out:
                out.append(text)
    else:
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValueError(f"Параметр «{full_key}» должен быть строкой.")
        out = value.strip()
        if len(out) > 4096:
            raise ValueError(f"Параметр «{full_key}» слишком длинный.")
    choices = VALUE_CHOICES.get(full_key)
    if choices:
        match = next((c for c in choices if c.lower() == str(out).lower()), None)
        if match is None:
            raise ValueError(f"Параметр «{full_key}»: допустимые значения — {', '.join(choices)}.")
        out = match
    if full_key == "scheduler.timezone":
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(out)
        except Exception:  # noqa: BLE001
            raise ValueError(f"Неизвестный часовой пояс «{out}». Пример: Europe/Moscow.") from None
    if full_key in ("replies.holidays", "replies.extra_workdays"):
        for stamp in out:
            try:
                if date.fromisoformat(stamp).isoformat() != stamp:
                    raise ValueError
            except ValueError:
                raise ValueError(f"Параметр «{full_key}» должен содержать даты ГГГГ-ММ-ДД.") from None
    if full_key == "replies.work_days":
        parse_work_days(out, strict=True)
    if full_key == "replies.work_hours":
        parse_work_hours(out, strict=True)
    if full_key == "storage.encryption_key_file" and out and not os.path.isabs(out):
        raise ValueError("Путь к файлу ключа должен быть абсолютным (например /etc/mailarchiver/storage.key).")
    if full_key == "settings_backup.password" and out and len(out) < 12:
        raise ValueError("Пароль копий настроек — не короче 12 символов.")
    if full_key == "server.public_url" and out and not out.lower().startswith(("http://", "https://")):
        raise ValueError("Внешний URL должен начинаться с http:// или https://.")
    if full_key in ("replica.dir_path", "replica.ssh_key_file") and out and not os.path.isabs(out):
        raise ValueError(f"Параметр «{full_key}»: нужен абсолютный путь (начинается с «/»).")
    if full_key == "replica.s3_endpoint" and out and not out.lower().startswith(("http://", "https://")):
        raise ValueError("Адрес хранилища S3 должен начинаться с https:// (или http://).")
    if full_key == "replica.rsync_dest" and out and not re.match(
            r"^(?:[A-Za-z0-9._-]+@)?(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\]):/", out):
        raise ValueError("Адрес для rsync: пользователь@сервер:/путь, например backup@nas.local:/srv/mailarchiver.")
    if full_key == "replica.s3_storage_class" and out and not re.match(r"^[A-Z0-9_]{1,40}$", out):
        raise ValueError("Класс хранилища S3 пишется заглавными буквами, например COLD или STANDARD_IA.")
    if full_key == "replica.s3_prefix" and (".." in out.split("/") or out.startswith("/")):
        raise ValueError("Префикс S3 не должен начинаться с «/» или содержать «..».")
    if full_key == "mailadmin.separator" and (not out or len(out) > 4 or any(c.isspace() for c in out)):
        raise ValueError("Разделитель — 1–4 символа без пробелов, например «*».")
    if full_key in ("axigen.host", "axigen.imap_host") and out:
        if "://" in out or "/" in out or any(c.isspace() for c in out) or not re.match(r"^[A-Za-z0-9.\-:\[\]]+$", out):
            raise ValueError(f"Параметр «{full_key}»: нужен адрес сервера без «https://» и пути, например "
                             f"mx.company.ru или 10.0.0.5.")
    if full_key in ("axigen.cli_cert_sha256", "axigen.ftp_cert_sha256") and out:
        digits = re.sub(r"[^0-9a-f]", "", out.lower())
        if len(digits) != 64:
            raise ValueError("Отпечаток сертификата — 64 шестнадцатеричных знака SHA-256 (двоеточия можно).")
        out = ":".join(digits[i:i + 2] for i in range(0, 64, 2)).upper()
    if full_key == "axigen.domains":
        bad = [d for d in out if not re.match(r"^[A-Za-z0-9.-]+\.[A-Za-z]{2,}$", d)]
        if bad:
            raise ValueError(f"Не похоже на домен: {', '.join(bad[:3])}.")
        out = [d.lower() for d in out]
    if full_key == "axigen.ftp_account_path" and out:
        if ".." in out.split("/") or not ("{local}" in out or "{email}" in out or "{name}" in out):
            raise ValueError("Шаблон пути к ящику — например domains/{domain}/{local}: нужен {local} (или {email}), "
                             "без «..».")
        try:
            out.format(domain="d", local="l", email="e", name="n")
        except (KeyError, IndexError, ValueError):
            raise ValueError("В шаблоне пути можно использовать только {domain}, {local}, {email}.") from None
    if full_key == "axigen.ftp_exclude_folders":
        out = [x for x in out if x]
    if full_key == "monitoring.metrics_allowed_ips":
        import ipaddress
        for item in out:
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError:
                raise ValueError(f"«{item}» — не IP-адрес и не сеть (пример: 10.0.0.5 или 10.0.0.0/24).") from None
    if full_key == "monitoring.metrics_token" and out and len(out) < 16:
        raise ValueError("Токен метрик — не короче 16 символов (нажмите «Создать токен»).")
    if full_key == "notifications.mail_to":
        bad = [addr for addr in out if "@" not in addr]
        if bad:
            raise ValueError(f"Не похоже на адрес почты: {', '.join(bad[:3])}.")
    err = check_value_range(full_key, out)
    if err:
        raise ValueError(err)
    return out


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Рекурсивно слить override поверх base (не мутируя base)."""
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        elif value is None and isinstance(result.get(key), dict):
            # Пустая секция в YAML («storage:» без тела) даёт None — не затираем
            # ею словарь значений по умолчанию, иначе запуск падает с AttributeError.
            continue
        elif isinstance(result.get(key), dict) and not isinstance(value, dict):
            # Скаляр на месте секции («server: 5» вместо вложенных ключей) —
            # обычно потерянный перенос строки или отступ. Раньше это давало
            # голый AttributeError: 'int' object has no attribute 'get'.
            raise ConfigError(
                f"Секция «{key}» должна содержать набор «ключ: значение», "
                f"а не одиночное значение ({value!r}).",
                hint="Проверьте отступы в config.yaml: вложенные параметры пишутся с отступом под именем секции.")
        else:
            result[key] = value
    return result


def _default_data_dir() -> str:
    """Определить каталог данных по умолчанию."""
    for candidate in (
        os.environ.get("MAILARCHIVER_DATA"),
        "/var/lib/mailarchiver",
    ):
        if candidate:
            parent = os.path.dirname(candidate.rstrip("/"))
            if os.path.isdir(candidate) or (parent and os.access(parent, os.W_OK)):
                return candidate
    # запасной вариант — рядом с проектом
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "data")


def _candidate_config_paths() -> list[str]:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [
        os.environ.get("MAILARCHIVER_CONFIG", ""),
        "/etc/mailarchiver/config.yaml",
        os.path.join(root, "config", "config.yaml"),
    ]


#: Причины отказа файловой системы — по-русски. Иначе в русское сообщение попадал
#: английский хвост вроде «Not a directory» или «Too many levels of symbolic links».
_ERRNO_TEXT = {
    errno.ENOENT: "нет такого файла или каталога",
    errno.ENOTDIR: "на пути к нему лежит файл, а не каталог",
    errno.ELOOP: "ссылки указывают друг на друга (слишком много переходов по ссылкам)",
    errno.EACCES: "нет прав",
    errno.EPERM: "операция не разрешена",
    errno.EROFS: "файловая система доступна только для чтения",
    errno.ENOSPC: "на диске нет места",
}


def os_error_text(exc: BaseException) -> str:
    """Причина ошибки ОС по-русски; для редких кодов — текст самой системы."""
    return (_ERRNO_TEXT.get(getattr(exc, "errno", None))
            or getattr(exc, "strerror", None) or str(exc) or type(exc).__name__)


def current_user() -> str:
    """Кто выполняет команду — чтобы сказать, чьи права на каталог проверены."""
    try:
        import pwd
        return pwd.getpwuid(os.geteuid()).pw_name
    except (ImportError, AttributeError, KeyError, OSError):
        return str(os.geteuid()) if hasattr(os, "geteuid") else "?"


class DirProblem(str):
    """Почему каталог не годится: текст для человека и вид причины в ``kind``.

    Вид нужен, чтобы подсказка подходила к причине: «подключите диск» — только
    ссылке в никуда, а отказ в правах при ``check-config`` — не ошибка (см.
    :func:`mailarchiver.__main__.cmd_check_config`). Виды: ``dangling`` — ссылка
    в никуда, ``denied`` — нет прав, ``not_dir`` — на месте каталога файл,
    ``loop`` — ссылки по кругу, ``readonly``, ``full``, ``error`` — прочее.
    """

    kind: str = "error"

    def __new__(cls, text: str, kind: str = "error") -> "DirProblem":
        obj = super().__new__(cls, text)
        obj.kind = kind
        return obj


class Config:
    """Объект конфигурации с доступом к секциям и производным путям."""

    def __init__(self, data: Dict[str, Any], source_path: Optional[str] = None,
                 file_data: Optional[Dict[str, Any]] = None) -> None:
        self.data = data
        self.source_path = source_path
        #: то, что задано именно в файле (для проверки ключей и типов)
        self.file_data = file_data or {}
        #: замечания к файлу конфигурации (неизвестные параметры и т. п.)
        self.warnings: list = []

        data_dir = data["paths"].get("data_dir") or _default_data_dir()
        self.data_dir = os.path.abspath(data_dir)

        self.db_path = os.path.join(self.data_dir, "mailarchiver.db")
        self.log_dir = os.path.join(self.data_dir, "logs")
        self.secret_key_path = os.path.join(self.data_dir, "secret.key")
        self.mail_root = os.path.join(self.data_dir, "mailboxes")
        self.exports_dir = os.path.join(self.data_dir, "exports")
        #: каталог импорта: сюда администратор сам кладёт файлы .pst/.ost, которые
        #: слишком велики для загрузки через интерфейс; служба их только читает
        self.import_dir = os.path.join(self.data_dir, "import")
        self.tmp_dir = data["export"].get("tmp_dir") or os.path.join(self.data_dir, "tmp")

        self._secret_key: Optional[bytes] = None

    @property
    def db_url(self) -> str:
        """Адрес PostgreSQL (1.24.0) или '' — SQLite в каталоге данных.

        Источник: переменная ``MAILARCHIVER_DATABASE_URL`` (удобно не хранить пароль в config.yaml), затем
        ``database.url``. ``MA_TEST_PG`` — только для прогона тестов на PostgreSQL: своя схема на каждый
        каталог данных."""
        url = (os.environ.get("MAILARCHIVER_DATABASE_URL") or str((self.data.get("database") or {}).get("url")
                                                                   or "")).strip()
        if not url and os.environ.get("MA_TEST_PG"):
            import hashlib
            base = os.environ["MA_TEST_PG"]
            schema = "t_" + hashlib.sha1(self.data_dir.encode("utf-8")).hexdigest()[:16]
            url = base + ("&" if "?" in base else "?") + "schema=" + schema
        return url

    @property
    def db_target(self) -> str:
        """Что открывать: адрес PostgreSQL или путь к файлу SQLite."""
        return self.db_url or self.db_path

    # -- доступ к секциям ----------------------------------------------------
    def section(self, name: str) -> Dict[str, Any]:
        return self.data.get(name, {})

    def get(self, section: str, key: str, default: Any = None) -> Any:
        return self.data.get(section, {}).get(key, default)

    @property
    def server(self) -> Dict[str, Any]:
        return self.data["server"]

    @property
    def security(self) -> Dict[str, Any]:
        return self.data["security"]

    @property
    def storage(self) -> Dict[str, Any]:
        return self.data["storage"]

    @property
    def backup(self) -> Dict[str, Any]:
        return self.data["backup"]

    @property
    def retention(self) -> Dict[str, Any]:
        return self.data["retention"]

    @property
    def export(self) -> Dict[str, Any]:
        return self.data["export"]

    @property
    def scheduler(self) -> Dict[str, Any]:
        return self.data["scheduler"]

    @property
    def logging_cfg(self) -> Dict[str, Any]:
        return self.data["logging"]

    @property
    def notifications(self) -> Dict[str, Any]:
        return self.data["notifications"]

    # -- инициализация каталогов и секрета -----------------------------------
    @staticmethod
    def _dangling_link(path: str) -> tuple:
        """Ссылка в никуда на пути к ``path``: (ссылка, куда ведёт) или ("", "").

        Смотрим от самого пути вверх до первого существующего предка: каталог
        данных ``/data/mailarchiver`` при ``/data -> /mnt/disk`` и неподключённом
        диске выглядел как «ещё нет — будет создан», а служба на нём падала.
        """
        current = path
        while True:
            if os.path.islink(current) and not os.path.exists(current):
                try:
                    return current, os.readlink(current)
                except OSError:
                    return current, "другой каталог"
            parent = os.path.dirname(current)
            if os.path.lexists(current) or parent == current:
                return "", ""               # дошли до существующего предка — ссылок в никуда нет
            current = parent

    @staticmethod
    def _file_on_the_way(path: str) -> str:
        """Ближайший предок ``path``, который существует, но не каталог ("" — не нашли)."""
        current = os.path.dirname(path)
        while current and current != os.path.dirname(current):
            if os.path.lexists(current):
                return "" if os.path.isdir(current) else current
            current = os.path.dirname(current)
        return ""

    @staticmethod
    def dir_problem(path: str, what: str) -> Optional[DirProblem]:
        """Почему ``path`` не годится как каталог; None — годится или его ещё нет.

        Главный случай — ссылка в никуда: так выглядит каталог данных, вынесенный
        на другой диск, когда диск не подключён. Раньше служба падала на нём с
        «FileExistsError: File exists», а ``check-config`` писал «Конфигурация
        корректна ✓», хотя запуститься с таким каталогом нельзя.

        Ответ — строка с видом причины (:class:`DirProblem`). Ничего не создаёт.
        """
        try:
            is_dir = os.path.isdir(path)
            os.stat(path)
        except FileNotFoundError:
            link, target = Config._dangling_link(path)
            if link == path:
                return DirProblem(f"{what} {path} — ссылка на {target}, а такого каталога сейчас нет", "dangling")
            if link:
                return DirProblem(f"{what} {path} лежит за ссылкой {link} → {target}, а такого каталога "
                                  f"сейчас нет", "dangling")
            return None                     # каталога ещё нет — он будет создан
        except PermissionError:
            return DirProblem(f"{what} {path} недоступен: нет прав войти в один из каталогов на пути к нему",
                              "denied")
        except NotADirectoryError:
            blocker = Config._file_on_the_way(path)
            return DirProblem(f"{what} {path} недоступен: "
                              + (f"{blocker} — файл, а не каталог" if blocker else _ERRNO_TEXT[errno.ENOTDIR]),
                              "not_dir")
        except OSError as exc:
            return DirProblem(f"{what} {path} недоступен: {os_error_text(exc)}",
                              "loop" if exc.errno == errno.ELOOP else "error")
        except ValueError:
            return DirProblem(f"{what} {path!r} задан неверно: в пути есть недопустимые знаки", "error")
        if not is_dir:
            return DirProblem(f"{what} {path} — не каталог", "not_dir")
        return None

    def dir_problems(self) -> list:
        """Каталоги, с которыми служба не запустится (ничего не создаёт и не меняет)."""
        found = []
        for path, what in ((self.data_dir, "Каталог данных"), (self.log_dir, "Каталог журналов"),
                           (self.mail_root, "Каталог копий"), (self.exports_dir, "Каталог выгрузок"),
                           (self.tmp_dir, "Каталог временных файлов")):
            problem = self.dir_problem(path, what)
            if problem:
                found.append(problem)
                if path == self.data_dir:
                    break                   # остальные лежат в нём — причина одна
        return found

    #: что делать, если каталог оказался ссылкой в никуда (диск не подключён)
    DIR_HINT = ("Если данные лежат на отдельном диске — проверьте, что он подключён (findmnt, lsblk, mount -a), "
                "и запустите службу снова. Если каталог данных переносили — найдите его (find / -name "
                "mailarchiver.db) и направьте ссылку туда: sudo ln -sfn НАСТОЯЩИЙ_КАТАЛОГ ПУТЬ_ИЗ_НАСТРОЕК. "
                "Каталог по ссылке не создавайте: служба начала бы работу с пустой базой.")

    @classmethod
    def dir_hint(cls, kind: str, path: str = "") -> str:
        """Что делать с каталогом — по виду причины (:class:`DirProblem`).

        Про неподключённый диск — только ссылке в никуда: остальным причинам этот
        совет не помогал и уводил в сторону. Сверх видов причины есть ``create`` —
        каталога нет, и создать его служба не вправе (см. :meth:`_ensure`).
        """
        if kind == "dangling":
            return cls.DIR_HINT
        if kind == "denied":
            where = shlex.quote(path) if path else "КАТАЛОГ"
            return (f"Каталог и весь путь к нему должны быть открыты пользователю, от имени которого работает "
                    f"служба ({current_user()}). Права по всему пути покажет: namei -l {where}; отдать каталог "
                    f"службе: sudo chown -R {current_user()}: {where}")
        if kind == "not_dir":
            return ("На месте каталога лежит файл: уберите или переименуйте его либо укажите другой каталог "
                    "в config.yaml (paths.data_dir, export.tmp_dir).")
        if kind == "loop":
            return ("Пересоздайте ссылку так, чтобы она вела на настоящий каталог: куда ведёт каждая, "
                    "покажет ls -l.")
        if kind == "create":
            # каталога нет, а создать его служба не вправе: chown несуществующего каталога не сработал бы
            where = shlex.quote(path) if path else "КАТАЛОГ"
            return (f"Создайте каталог от имени администратора и отдайте его пользователю, от имени которого "
                    f"работает служба ({current_user()}): sudo mkdir -p {where} && sudo chown {current_user()}: "
                    f"{where}. Права по всему пути покажет: namei -l {where}")
        if kind == "readonly":
            return ("Диск доступен только для чтения — так бывает после ошибок файловой системы: посмотрите "
                    "dmesg и findmnt, проверьте диск и подключите его на запись.")
        if kind == "full":
            return "Освободите место на диске с каталогом данных (df -h) и запустите службу снова."
        return "Проверьте путь к каталогу в config.yaml (paths.data_dir, export.tmp_dir) и права на него."

    def _ensure(self, path: str, what: str) -> None:
        try:
            ensure_dir(path, 0o700)
        except OSError as exc:
            problem = self.dir_problem(path, what)
            # Совет про права — о каталоге данных целиком, если не создаётся каталог внутри него:
            # службе отдают его весь, а «chown» каталога, которого ещё нет, не сработал бы.
            inside = path.startswith(self.data_dir.rstrip(os.sep) + os.sep)
            where = self.data_dir if inside else path
            hint_kind = problem.kind if problem is not None else ""
            if problem is None:
                kind = {errno.EACCES: "denied", errno.EPERM: "denied", errno.EROFS: "readonly",
                        errno.ENOSPC: "full"}.get(exc.errno, "error")
                problem = DirProblem(f"Не удалось создать {what.lower()} {path}: {os_error_text(exc)}", kind)
                hint_kind = "create" if kind == "denied" and not os.path.lexists(where) else kind
            raise ConfigError(problem + ".", hint=self.dir_hint(hint_kind, where)) from exc

    def ensure_dirs(self) -> None:
        self._ensure(self.data_dir, "Каталог данных")
        self._ensure(self.log_dir, "Каталог журналов")
        self._ensure(self.mail_root, "Каталог копий")
        self._ensure(self.exports_dir, "Каталог выгрузок")
        try:
            ensure_dir(self.import_dir, 0o700)
        except OSError:
            # Каталог импорта службе не обязателен, а ссылкой на другой диск его делают
            # нарочно: отключённый диск не должен мешать запуску и копированию почты.
            pass
        self._ensure(self.tmp_dir, "Каталог временных файлов")

    def import_overlap(self) -> Optional[tuple]:
        """Каталог импорта совпал с каталогом временных файлов или содержит его.

        Ответ — настоящие пути (каталог импорта, каталог временных файлов) или None.
        Так выходит, когда каталог импорта сделали ссылкой на диск, где лежат и
        данные службы (``import -> /mnt/big`` при данных в ``/mnt/big/mailarchiver``),
        или направили ``export.tmp_dir`` в каталог импорта. Временные файлы служба
        удаляет сама, а в каталоге импорта не трогает ничего — вместе это не живёт,
        поэтому импорт с сервера в таком случае отключается (и только он).
        """
        try:
            tmp_real = os.path.realpath(str(self.tmp_dir))
            import_real = os.path.realpath(self.import_dir)
        except (OSError, ValueError):
            return None
        if tmp_real == import_real or tmp_real.startswith(import_real.rstrip(os.sep) + os.sep):
            return import_real, tmp_real
        return None

    def import_overlap_text(self) -> str:
        """То же словами — для предупреждения и для окна импорта ("" — всё в порядке)."""
        overlap = self.import_overlap()
        if not overlap:
            return ""
        import_real, tmp_real = overlap
        where = self.import_dir if import_real == self.import_dir else f"{self.import_dir} (ведёт в {import_real})"
        relation = "совпадает с каталогом" if import_real == tmp_real else "содержит каталог"
        return f"Каталог импорта {where} {relation} временных файлов службы {tmp_real}"

    def secret_key(self) -> bytes:
        """Загрузить или сгенерировать секретный ключ (для подписи cookie и шифрования)."""
        if self._secret_key is not None:
            return self._secret_key
        if os.path.exists(self.secret_key_path):
            with open(self.secret_key_path, "rb") as fh:
                key = fh.read().strip()
            if len(key) < 32:
                raise ConfigError(
                    "Файл секретного ключа повреждён (слишком короткий).",
                    hint=f"Удалите {self.secret_key_path}, чтобы сгенерировать новый (это разлогинит пользователей).",
                )
            # Права файла. Ключ, приехавший из бэкапа с 0644, читает любой
            # пользователь машины — а это подпись cookie и расшифровка всех
            # паролей ящиков. Чиним молча, если можем, и предупреждаем, если нет.
            try:
                mode = os.stat(self.secret_key_path).st_mode & 0o777
                if mode & 0o077:
                    os.chmod(self.secret_key_path, 0o600)
                    _log_secret_perm_fixed(self.secret_key_path, mode)
            except OSError as exc:
                # Чаще всего файл принадлежит другому пользователю (перенос
                # каталога данных, восстановление из бэкапа). Молчать нельзя:
                # ключом подписываются cookie и шифруются пароли всех ящиков.
                _log_secret_perm_failed(self.secret_key_path, exc)
        else:
            key = secrets.token_bytes(48)
            ensure_dir(self.data_dir, 0o700)
            atomic_write_text(self.secret_key_path, key.hex(), mode=0o600)
            key = key.hex().encode()
        self._secret_key = key
        return key

    def validate(self) -> None:
        # Сначала привести и проверить то, что задано в файле: иначе проверки
        # ниже видели сырые строки — «max_concurrent_jobs: abc» давал английское
        # «invalid literal for int()» без имени параметра, а «port: "8493"» или
        # «pst_format: Unicode» отвергались, хотя это допустимые значения.
        self._check_file_values()
        from .cronutil import crontab_trigger
        from pathlib import Path
        if self.get("search", "distributed_vectors") and (not self.db_url or not self.get("search", "semantic")):
            raise ConfigError("Для search.distributed_vectors нужны PostgreSQL и search.semantic.")
        history = self.section("history")
        for key in ("cron", "cold_cron"):
            if history.get(key):
                try:
                    crontab_trigger(history[key])
                except (ValueError, TypeError, OverflowError) as exc:
                    raise ConfigError(f"history.{key}: {exc}") from None
        for rule in history.get("native", []):
            if not isinstance(rule, str) or not re.fullmatch(r"[1-9][0-9]{0,17}:(gmail|graph|ews|caldav|carddav|sieve|acl)", rule):
                raise ConfigError(f"Недопустимое значение history.native: {rule}")
        checked: list[Path] = []
        # Ошибки рабочего каталога с подробной подсказкой разбирает dir_problem().
        data = Path(os.path.realpath(self.data_dir))
        for name in history.get("roots", []):
            dest = Path(name)
            if not dest.is_absolute() or dest.is_symlink() or ".." in dest.parts:
                raise ConfigError("В history.roots нужны абсолютные пути без ссылок и переходов наверх.")
            problem = self.dir_problem(name, "history.roots")
            if problem and problem.kind == "loop":
                raise ConfigError(str(problem))
            dest = Path(os.path.realpath(dest))
            if any(dest.is_relative_to(p) or p.is_relative_to(dest) for p in [data, *checked]):
                raise ConfigError("Пути history.roots не должны пересекаться друг с другом и с данными.")
            checked.append(dest)
        if set(self.get("replies", "holidays", [])) & set(self.get("replies", "extra_workdays", [])):
            raise ConfigError("Одна дата указана и как выходной, и как рабочий день.")
        port = self.server.get("port")
        if not isinstance(port, int) or not (1 <= port <= 65535):
            raise ConfigError(f"Некорректный порт сервера: {port!r}", hint="Укажите число 1–65535 в server.port")
        level = str(self.logging_cfg.get("level", "INFO")).upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ConfigError(f"Некорректный уровень логирования: {level}")
        if self.export.get("pst_format") not in {"unicode", "ansi"}:
            raise ConfigError("export.pst_format должен быть 'unicode' или 'ansi'")
        if int(self.backup.get("max_concurrent_jobs", 1)) < 1:
            raise ConfigError("backup.max_concurrent_jobs должен быть >= 1")
        # Каталог временных файлов служба чистит сама, а в каталоге импорта лежат файлы
        # администратора, которые она не трогает никогда. Пересеклись — отключается импорт
        # с сервера, а не вся служба: каталог импорта (часто ссылка на другой диск) не
        # должен мешать запуску и копированию почты. Раньше здесь была ошибка, и она
        # винила export.tmp_dir, даже когда он не задан, а дело в ссылке.
        overlap = self.import_overlap_text()
        if overlap:
            fix = ("задайте в export.tmp_dir другой каталог или уберите этот параметр"
                   if self.export.get("tmp_dir") else
                   "сделайте каталогом импорта отдельный каталог, в котором лежат только файлы .pst и .ost")
            self.warnings.append(f"{overlap} — импорт файлов с сервера («Взять с сервера») отключён, остальное "
                                 f"работает. Чтобы включить: {fix}.")
        trusted, _any = _check_trusted_proxies(self.server.get("trusted_proxies", ""))
        if not trusted and not _any and self.server.get("behind_proxy"):
            raise ConfigError("server.behind_proxy включён, но server.trusted_proxies пуст.",
                              hint="Укажите адрес(а) обратного прокси, например «127.0.0.1» или «10.0.0.0/8».")
        for full_key in VALUE_RANGES:
            section, key = full_key.split(".", 1)
            if key not in self.data.get(section, {}):
                continue
            err = check_value_range(full_key, self.data[section][key])
            if err:
                raise ConfigError(err, hint="Исправьте значение в config.yaml или в разделе «Настройки».")

    #: Параметры, которые в файле законно бывают разного вида (строка или список).
    _LENIENT_FILE_KEYS = frozenset({"server.trusted_proxies"})

    def _check_file_values(self) -> None:
        """Проверить значения, заданные в самом файле.

        Раньше опечатка в имени параметра молча игнорировалась, строка вместо
        числа роняла службу сырым ValueError уже при работе, а неизвестный
        часовой пояс незаметно превращался в UTC (расписания съезжали на 3 часа).
        Неверные типы, перечисления и часовой пояс — ошибка; неизвестные
        параметры и прочие сомнительные значения — предупреждение.
        """
        hint = f"Исправьте значение в {self.source_path or 'config.yaml'}."
        for section, values in (self.file_data or {}).items():
            if section not in DEFAULTS:
                self.warnings.append(f"Неизвестный раздел «{section}» — он ни на что не влияет (опечатка?).")
                continue
            if not isinstance(values, dict):
                raise ConfigError(f"Раздел «{section}» должен быть набором «параметр: значение».", hint=hint)
            for key, value in values.items():
                full_key = f"{section}.{key}"
                if key not in DEFAULTS[section]:
                    self.warnings.append(f"Неизвестный параметр «{full_key}» — он ни на что не влияет (опечатка?).")
                    continue
                if full_key in self._LENIENT_FILE_KEYS or full_key in UNSUPPORTED_SETTINGS:
                    continue
                try:
                    coerced = coerce_setting(full_key, value)
                except ValueError as exc:
                    default = DEFAULTS[section][key]
                    strict = (section == "history" or isinstance(default, (bool, int, float)) or full_key in VALUE_CHOICES
                              or full_key in ("scheduler.timezone", "replies.holidays", "replies.extra_workdays"))
                    if strict:
                        raise ConfigError(str(exc), hint=hint) from None
                    self.warnings.append(str(exc))
                    continue
                self.data[section][key] = coerced




def _log_secret_perm_fixed(path: str, mode: int) -> None:
    """Сообщить, что права на secret.key были слишком открытыми и исправлены."""
    try:
        from .logging_setup import get_logger
        get_logger("config").warning(
            "Права на %s были %o (файл читался посторонними) — исправлены на 0600. "
            "Если ключ мог утечь, смените его и введите пароли ящиков заново.", path, mode)
    except Exception:  # noqa: BLE001
        pass


def _log_secret_perm_failed(path: str, exc) -> None:
    """Сообщить, что права на secret.key исправить не удалось."""
    try:
        from .logging_setup import get_logger
        get_logger("config").warning(
            "Права на %s слишком открыты, и исправить их не удалось (%s). "
            "Файл читается посторонними — им подписываются cookie и шифруются пароли ящиков. "
            "Выполните: chown mailarchiver %s && chmod 600 %s", path, exc, path, path)
    except Exception:  # noqa: BLE001
        pass


def _check_trusted_proxies(value):
    """Разобрать server.trusted_proxies → (список сетей, «доверять всем»)."""
    from .web.proxy import parse_trusted
    try:
        return parse_trusted(value)
    except Exception:  # noqa: BLE001
        return [], False


def load_config(path: Optional[str] = None, *, create_dirs: bool = True) -> Config:
    """Загрузить конфигурацию из файла (или значения по умолчанию)."""
    source = None
    file_data: Dict[str, Any] = {}
    if path and not os.path.isfile(path):
        # Явно указанный файл обязан существовать: раньше опечатка в пути
        # молча давала значения по умолчанию и «Конфигурация корректна ✓».
        raise ConfigError(f"Файл конфигурации не найден: {path}",
                          hint="Проверьте путь в параметре -c / --config или в MAILARCHIVER_CONFIG.")
    candidates = [path] if path else []
    candidates += _candidate_config_paths()
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            source = candidate
            try:
                with open(candidate, "r", encoding="utf-8") as fh:
                    loaded = yaml.safe_load(fh) or {}
                if not isinstance(loaded, dict):
                    raise ConfigError(f"Файл конфигурации {candidate} должен содержать YAML-объект (ключ: значение).")
                file_data = loaded
            except yaml.YAMLError as exc:
                raise ConfigError(
                    f"Ошибка синтаксиса YAML в {candidate}: {exc}",
                    hint="Проверьте отступы и двоеточия. Можно сверить синтаксис на yamllint.com",
                ) from exc
            break

    merged = _deep_merge(DEFAULTS, file_data)
    cfg = Config(merged, source_path=source, file_data=file_data)
    cfg.validate()
    if create_dirs:
        cfg.ensure_dirs()
    return cfg


