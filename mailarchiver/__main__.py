"""
Точка входа и командная строка MailArchiver.

Использование::

    mailarchiver serve                 # запустить веб-сервис
    mailarchiver create-admin          # создать администратора
    mailarchiver reset-2fa -u NAME     # отключить 2FA пользователя (потерян телефон)
    mailarchiver storage-key           # состояние шифрования копии (--generate ПУТЬ — новый ключ)
    mailarchiver reset-password -u имя # сбросить пароль пользователя
    mailarchiver replica-pull          # скачать копию вне сервера (после аварии)
    mailarchiver restore-snapshot F    # восстановить базу из снимка
    mailarchiver settings-backup       # резервная копия настроек в файл
    mailarchiver settings-restore F    # восстановить настройки из копии (--dry-run — только проверить)
    mailarchiver replica-ssh-key       # SSH-ключ службы для копии на сервер по rsync
    mailarchiver check-config          # проверить конфигурацию
    mailarchiver version
"""
from __future__ import annotations

import argparse
import getpass
import os
import shlex
import sys
from typing import Optional

from .config import load_config
from .errors import MailArchiverError
from .version import __version__, APP_TITLE


def _ro_rows(cfg, sql: str, params: tuple = ()) -> list:
    """Строки запроса к базе службы, не трогая её (служба может работать). Нет базы — пустой список;
    база не читается — ``sqlite3.Error`` (ошибки PostgreSQL приходят тем же классом)."""
    import sqlite3
    if cfg.db_url:
        from . import pgcompat
        engine = pgcompat.Engine(cfg.db_url, 2)
        try:
            return [tuple(r) for r in pgcompat.Session(engine).execute(sql, params).fetchall()]
        finally:
            engine.close()
    if not os.path.exists(cfg.db_path):
        return []
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True, timeout=5)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _db_exists(cfg) -> bool:
    return bool(cfg.db_url) or os.path.exists(cfg.db_path)


def _build_db(cfg):
    from .security import SecretBox
    from .database import Database
    box = SecretBox(cfg.secret_key())
    db = Database(cfg.db_target, box, busy_timeout_ms=int(cfg.get("database", "busy_timeout_ms", 10000)),
                  wal=bool(cfg.get("database", "wal", True)), pool_size=int(cfg.get("database", "pool_size", 20) or 20))
    db.init_schema()
    return db


def cmd_serve(args) -> int:
    import uvicorn
    cfg = load_config(args.config)
    if args.config:
        os.environ["MAILARCHIVER_CONFIG"] = args.config
    host = args.host or cfg.server.get("host", "127.0.0.1")
    port = args.port or int(cfg.server.get("port", 8493))
    print(f"{APP_TITLE} {__version__}")
    print(f"Запуск веб-сервиса на http://{host}:{port}  (данные: {cfg.data_dir})")
    # workers=1 обязательно: планировщик и очередь должны быть в одном процессе
    # proxy_headers=False намеренно: разбор X-Forwarded-For делает собственный
    # ProxyHeadersMiddleware (mailarchiver/web/proxy.py). uvicorn брал ЛЕВОЕ
    # значение цепочки — целиком подконтрольное клиенту, из-за чего защита от
    # подбора пароля обходилась подстановкой заголовка.
    uvicorn.run("mailarchiver.web.app:app", host=host, port=port, workers=1,
                log_level=str(cfg.logging_cfg.get("level", "info")).lower(),
                proxy_headers=False, forwarded_allow_ips=None)
    return 0


def _password_from_args(args, prompt: str) -> str:
    """Пароль из --password-file/--password-stdin/-p или интерактивно.

    Аргумент командной строки виден в ``ps`` всем пользователям машины, поэтому
    в скриптах и контейнерах пароль следует передавать файлом или через stdin.
    """
    path = getattr(args, "password_file", None)
    if path:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip("\r\n")
    if getattr(args, "password_stdin", False):
        return sys.stdin.readline().strip("\r\n")
    if getattr(args, "password", None):
        return args.password
    return getpass.getpass(prompt)


def cmd_create_admin(args) -> int:
    from .security import hash_password, check_password_policy
    cfg = load_config(args.config)
    db = _build_db(cfg)
    username = args.username or input("Имя администратора [admin]: ").strip() or "admin"
    if db.get_user_by_name(username):
        print(f"Пользователь «{username}» уже существует.", file=sys.stderr)
        return 1
    password = _password_from_args(args, "Пароль: ")
    err = check_password_policy(password, int(cfg.security.get("min_password_length", 8)))
    if err:
        print(err, file=sys.stderr)
        return 1
    uid = db.create_user(username, hash_password(password), role="admin")
    print(f"Администратор «{username}» создан (id={uid}).")
    return 0


def cmd_reset_password(args) -> int:
    from .security import hash_password, check_password_policy
    cfg = load_config(args.config)
    db = _build_db(cfg)
    user = db.get_user_by_name(args.username)
    if not user:
        print(f"Пользователь «{args.username}» не найден.", file=sys.stderr)
        return 1
    password = _password_from_args(args, "Новый пароль: ")
    err = check_password_policy(password, int(cfg.security.get("min_password_length", 8)))
    if err:
        print(err, file=sys.stderr)
        return 1
    db.set_user_password(user["id"], hash_password(password))
    print(f"Пароль пользователя «{args.username}» изменён.")
    return 0


def cmd_push_reset_key(args) -> int:
    """Создать ключ уведомлений (VAPID) заново: старый не расшифровывается — сменился ключ базы (1.25.0)."""
    import types

    from . import webpush
    cfg = load_config(args.config)
    db = _build_db(cfg)
    removed = webpush.reset_key(types.SimpleNamespace(db=db))
    db.add_audit("cli", "webpush_reset_key", f"ключ уведомлений создан заново; подписок удалено: {removed}")
    print(f"Ключ уведомлений создан заново. Подписок удалено: {removed} — сотрудникам нужно снова включить "
          f"уведомления в «Почта → ⚙ → 🔔 Уведомления».")
    return 0


def cmd_reset_2fa(args) -> int:
    """Отключить двухфакторный вход пользователя (потерян телефон)."""
    cfg = load_config(args.config)
    db = _build_db(cfg)
    user = db.get_user_by_name(args.username)
    if not user:
        print(f"Пользователь «{args.username}» не найден.", file=sys.stderr)
        return 1
    if not user["totp_enabled"]:
        # Ничего не меняем и сеансы не трогаем: 2FA и так выключена
        # (частая ошибка — опечатка в имени соседней учётной записи).
        db.disable_totp(user["id"])  # сбросить недонастроенный секрет, если был
        print(f"У пользователя «{user['username']}» двухфакторный вход не был включён — "
              f"для входа хватает пароля.")
        return 0
    db.disable_totp(user["id"])
    db.delete_user_sessions(user["id"])
    db.add_audit("cli", "2fa_reset", user["username"])
    print(f"Двухфакторный вход пользователя «{user['username']}» отключён, его сеансы завершены.")
    print("При следующем входе хватит пароля; включите 2FA заново в профиле.")
    return 0


def cmd_storage_key(args) -> int:
    """Ключ шифрования локальной копии: создать или показать состояние.

    Просмотр состояния ТОЛЬКО читает: ни ключ, ни каталоги, ни файлы базы не
    создаются (раньше команда, запущенная через sudo, создавала ключ
    root:root 0600, который служба потом не могла прочитать).
    """
    from .storage import crypto
    cfg = load_config(args.config)
    if args.generate:
        path = os.path.abspath(args.generate)
        parent = os.path.dirname(path)
        parent_existed = os.path.isdir(parent)
        try:
            key = crypto.generate_key_file(path)
        except Exception as exc:  # noqa: BLE001
            print(f"Не удалось создать ключ: {exc}", file=sys.stderr)
            return 1
        print(f"Ключ создан: {path} (отпечаток {crypto.key_id_of(key).hex()}).")
        print("Дальше:")
        if not parent_existed:
            print(f"  1) chown root:mailarchiver {parent} {path} && chmod 750 {parent} && chmod 640 {path}")
        else:
            print(f"  1) chown root:mailarchiver {path} && chmod 640 {path}")
        print(f"  2) в config.yaml: storage.encryption_key_file: \"{path}\" и storage.encrypt: true")
        print("  3) СКОПИРУЙТЕ ключ в надёжное место отдельно от каталога данных.")
        return 0
    import json
    import sqlite3
    settings, meta, counts = {}, {}, {"total": 0, "encrypted": 0}
    if _db_exists(cfg):
        try:
            for key, value in _ro_rows(cfg, "SELECT key, value FROM settings WHERE key LIKE 'storage.%'"):
                try:
                    settings[key] = json.loads(value)
                except (TypeError, ValueError):
                    settings[key] = value
            for key, value in _ro_rows(cfg, "SELECT key, value FROM meta"):
                meta[key] = value
            rows = _ro_rows(cfg, "SELECT COUNT(*), COALESCE(SUM(CASE WHEN stored_path LIKE '%.enc' "
                                 "THEN 1 ELSE 0 END), 0) FROM messages")
            if rows:
                counts = {"total": int(rows[0][0] or 0), "encrypted": int(rows[0][1] or 0)}
        except sqlite3.Error as exc:
            print(f"База данных не читается ({exc}) — показываю только файл ключа.", file=sys.stderr)

    def opt(key: str):
        return settings.get(f"storage.{key}", cfg.get("storage", key))

    raw_path = str(opt("encryption_key_file") or "").strip()
    path = os.path.abspath(raw_path) if raw_path else os.path.join(cfg.data_dir, "storage.key")
    inside = path.startswith(os.path.abspath(cfg.data_dir) + os.sep)
    key_id, error = None, None
    if os.path.exists(path):
        try:
            key_id = crypto.key_id_of(crypto.load_key_file(path)).hex()
        except Exception as exc:  # noqa: BLE001
            error = f"Файл ключа не читается: {getattr(exc, 'message', exc)}"
    elif bool(opt("encrypt")) or meta.get("storage_key_id"):
        error = f"Файл ключа не найден: {path}"
    recorded = meta.get("storage_key_id")
    if key_id and recorded and key_id != recorded:
        error = f"Ключ {path} не тот, которым шифровался архив (ожидался отпечаток {recorded})."
    print(f"Файл ключа:          {path}" + ("  (внутри каталога данных!)" if inside else ""))
    print(f"Отпечаток ключа:     {key_id or '—'}")
    print(f"Ожидаемый отпечаток: {recorded or '— (архив ещё не шифровался)'}")
    print(f"Шифрование новых:    {'включено' if opt('encrypt') else 'выключено'} (в настройках)")
    print(f"Писем зашифровано:   {counts['encrypted']} из {counts['total']}")
    for warning in crypto.key_file_warnings(path):
        print(f"ВНИМАНИЕ: {warning}", file=sys.stderr)
    if error:
        print(f"ОШИБКА: {error}", file=sys.stderr)
        return 1
    return 0


def _replica_values(cfg, args) -> dict:
    """Настройки копии для командной строки: config.yaml → база (если есть) → ключи команды."""
    import json
    import sqlite3
    from .config import DEFAULTS
    values = {key: cfg.get("replica", key) for key in DEFAULTS["replica"]}
    if _db_exists(cfg):
        try:
            for key, value in _ro_rows(cfg, "SELECT key, value FROM settings WHERE key LIKE 'replica.%'"):
                try:
                    values[key.split(".", 1)[1]] = json.loads(value)
                except (TypeError, ValueError):
                    values[key.split(".", 1)[1]] = value
        except sqlite3.Error:
            pass
        secret = values.get("s3_secret_key")
        if secret and os.path.exists(cfg.secret_key_path):
            from .security import SecretBox
            try:
                values["s3_secret_key"] = SecretBox(cfg.secret_key()).decrypt(secret)
            except Exception:  # noqa: BLE001 - значение могло быть сохранено открытым текстом
                pass
    if getattr(args, "dir", None):
        values.update(target="dir", dir_path=args.dir)
    if getattr(args, "s3_endpoint", None):
        values.update(target="s3", s3_endpoint=args.s3_endpoint)
    for name in ("s3_bucket", "s3_prefix", "s3_region", "s3_access_key"):
        if getattr(args, name, None) is not None:
            values[name] = getattr(args, name)
    if getattr(args, "s3_secret_key_file", None):
        with open(args.s3_secret_key_file, "r", encoding="utf-8") as fh:
            values["s3_secret_key"] = fh.read().strip()
    if getattr(args, "s3_virtual_host", False):
        values["s3_path_style"] = False
    return values


def _data_dir_must_be_usable(cfg) -> None:
    """Команды восстановления пишут в каталог данных сами (каталогов они не создавали).

    Ссылка в никуда — диск с данными не подключён — давала здесь «File exists» без
    объяснений; отвечаем тем же, чем запуск службы. Отказ в правах не трогаем: его
    назовёт сама операция, а совет про пользователя службы тут не к месту.
    """
    from .errors import ConfigError
    problem = cfg.dir_problem(cfg.data_dir, "Каталог данных")
    if problem and problem.kind != "denied":
        hint = ("Если данные лежат на отдельном диске — проверьте, что он подключён (lsblk -f, findmnt; пул ZFS — zpool import), "
                "и повторите команду." if problem.kind == "dangling" else cfg.dir_hint(problem.kind, cfg.data_dir))
        raise ConfigError(problem + ".", hint=hint)


def cmd_replica_pull(args) -> int:
    """Скачать копию вне сервера в каталог данных (восстановление после аварии)."""
    from types import SimpleNamespace
    from .replica.runner import build_target, pull
    cfg = load_config(args.config, create_dirs=False)
    values = _replica_values(cfg, args)
    dest = os.path.abspath(args.to or cfg.data_dir)
    if dest == cfg.data_dir:
        _data_dir_must_be_usable(cfg)
    target = build_target(SimpleNamespace(cfg=cfg), values)
    print(f"Копия: {target.describe()}")
    print(f"Куда:  {dest}" + (" (только снимки базы и копии настроек)" if args.only_db else ""))
    try:
        res = pull(target, dest, include_mail=not args.only_db)
    finally:
        target.close()
    from .util import human_size
    print(f"Готово: скачано файлов {res['files']} ({human_size(res['bytes'])}), уже были на месте {res['skipped']}.")
    marker = res.get("marker") or {}
    if marker.get("host"):
        print(f"Копия сделана на сервере {marker.get('host')}.")
    print("Дальше: верните в каталог данных secret.key (им подписаны снимки и зашифрованы пароли ящиков) и ключ "
          "шифрования писем, затем sudo mailarchiver restore-snapshot <самый свежий файл из snapshots/> и запустите "
          "службу.")
    return 0


def cmd_restore_snapshot(args) -> int:
    """Развернуть снимок базы в каталог данных."""
    from .replica import snapshots
    cfg = load_config(args.config, create_dirs=False)
    _data_dir_must_be_usable(cfg)
    path = args.snapshot
    if os.path.sep not in path and not os.path.exists(path):
        candidate = os.path.join(snapshots.snapshot_dir(cfg), path)
        if os.path.exists(candidate):
            path = candidate
    path = os.path.abspath(path)
    # Снимок не из каталога снимков службы (смонтированная копия вне сервера, флешка) — сначала во временную
    # копию в каталоге данных: подпись проверяется и снимок разворачивается из одного и того же файла, а не
    # из двух прочтений, между которыми сервер копии мог подменить содержимое (1.27.2).
    work = _private_snapshot_copy(cfg, path)
    try:
        return _restore_snapshot_file(cfg, args, path, work)
    finally:
        if work != path:
            try:
                os.unlink(work)
            except OSError:
                pass


def _private_snapshot_copy(cfg, path: str) -> str:
    """Путь, из которого разворачивать: сам ``path``, если он в каталоге снимков службы, иначе — его копия
    (0600) во временном каталоге службы. Имя копии кончается так же (``….sql.gz.enc``)."""
    import shutil
    import uuid
    from .replica import snapshots
    if not os.path.isfile(path):
        raise MailArchiverError(f"Файл снимка не найден: {path}")
    own = os.path.realpath(snapshots.snapshot_dir(cfg))
    if os.path.dirname(os.path.realpath(path)) == own:
        return path
    os.makedirs(cfg.tmp_dir, exist_ok=True)
    work = os.path.join(cfg.tmp_dir, f"restore-{uuid.uuid4().hex[:8]}-{os.path.basename(path)}")
    print(f"Снимок копируется в {work} — проверяется и разворачивается эта копия.")
    try:
        fd = os.open(work, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with open(path, "rb") as src, os.fdopen(fd, "wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
    except OSError as exc:
        try:
            os.unlink(work)
        except OSError:
            pass
        raise MailArchiverError(f"Снимок не скопирован в {cfg.tmp_dir}: {exc}",
                                hint="Нужно свободное место размером со снимок; или положите снимок в каталог "
                                     "snapshots каталога данных.") from None
    return work


def _snapshot_key_path(cfg, explicit):
    """После rekey путь из БД имеет тот же приоритет, что и при запуске службы."""
    if explicit:
        return explicit
    import json
    import sqlite3
    raw = cfg.get("storage", "encryption_key_file")
    if _db_exists(cfg):
        try:
            rows = _ro_rows(cfg, "SELECT value FROM settings WHERE key=?", ("storage.encryption_key_file",))
            if rows:
                override = json.loads(rows[0][0])
                if isinstance(override, str):
                    raw = override
        except (sqlite3.Error, TypeError, ValueError):
            # При потере БД остаются файл конфигурации и явный --key.
            pass
    path = str(raw or "").strip()
    return os.path.abspath(path) if path else os.path.join(cfg.data_dir, "storage.key")


def _restore_snapshot_file(cfg, args, path: str, work: str) -> int:
    """Проверить подпись и развернуть снимок ``work`` (``path`` — исходный файл: рядом с ним подпись)."""
    import time as _time
    from .replica import snapshots
    from .storage import crypto
    _check_snapshot_signature(cfg, args, work, sig_path=path + snapshots.SIG_SUFFIX)
    cipher = None
    if work.endswith(".enc"):
        key_path = _snapshot_key_path(cfg, args.key)
        cipher = crypto.load_cipher(key_path)
        print(f"Снимок зашифрован; ключ: {key_path} (отпечаток {cipher.key_id_hex}).")
    is_sql = ".sql.gz" in os.path.basename(work)
    if cfg.db_url or is_sql:
        return _restore_pg(cfg, args, work, cipher, is_sql, shown=path)
    dest = cfg.db_path
    keep_as = None
    if os.path.exists(dest):
        if not args.force:
            print(f"База уже есть: {dest}. Остановите службу (sudo systemctl stop mailarchiver) и повторите "
                  f"с --force — текущая база будет сохранена рядом.", file=sys.stderr)
            return 1
        keep_as = f"{dest}.before-restore-{_time.strftime('%Y%m%d-%H%M%S')}"
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    # прежняя база откладывается только после того, как снимок распакован и проверен (1.25.0)
    size = snapshots.restore_snapshot(work, dest, cipher, keep_as=keep_as)
    from .util import human_size
    if keep_as:
        print(f"Прежняя база сохранена как {keep_as}")
    print(f"База восстановлена из {os.path.basename(path)}: {dest} ({human_size(size)}).")
    print("Проверьте, что на месте secret.key (пароли ящиков) и ключ шифрования писем, затем запустите службу.")
    return 0


def _check_snapshot_signature(cfg, args, path: str, sig_path: Optional[str] = None) -> None:
    """Подпись снимка (1.26.0) — до разворачивания. Ключ — secret.key (не создаётся, если его нет). ``sig_path`` —
    подпись, если ``path`` — копия снимка (1.27.2)."""
    from .replica import snapshots
    from .security import SecretBox
    if not os.path.isfile(path):
        raise MailArchiverError(f"Файл снимка не найден: {path}")
    key_path = os.path.abspath(args.secret_key) if args.secret_key else cfg.secret_key_path
    box = None
    if os.path.isfile(key_path):
        with open(key_path, "rb") as fh:
            raw = fh.read().strip()
        if len(raw) >= 32:
            box = SecretBox(raw)
    elif args.secret_key:
        raise MailArchiverError(f"Файл ключа не найден: {key_path}")
    res = snapshots.verify_signature(box, path, sig_path)
    status = res["status"]
    if status == "ok":
        print(f"Подпись снимка верна (ключ {key_path}).")
        return
    if status == "missing" and path.endswith(".enc"):
        print("Подписи у снимка нет, но он зашифрован: подмену без ключа шифрования выдаст расшифровка.")
        return
    if args.allow_unsigned:
        print(f"ВНИМАНИЕ: {res['message']} Продолжаю без проверки (--allow-unsigned).", file=sys.stderr)
        return
    hints = {
        "missing": "Снимки до 1.26.0 не подписаны. Разворачивание выполняет содержимое снимка, поэтому без подписи — "
                   "только если файл точно ваш (снят этим сервером и не покидал его; не из копии вне сервера): "
                   "тогда повторите с --allow-unsigned.",
        "no_key": f"Верните secret.key в каталог данных ({cfg.secret_key_path}) — он нужен и для паролей ящиков — "
                  f"или укажите его: --secret-key ФАЙЛ. Без проверки — --allow-unsigned.",
        "other_key": "Укажите ключ того сервера, где снят снимок: --secret-key ФАЙЛ. Без проверки — --allow-unsigned.",
        "bad": "Не восстанавливайте этот файл: возьмите другой снимок. Если подпись повреждена, а снимок точно ваш "
               "— --allow-unsigned.",
    }
    raise MailArchiverError(res["message"] + " База не изменена.", hint=hints.get(status))


def _restore_pg(cfg, args, path: str, cipher, is_sql: bool, shown: str = "") -> int:
    """Снимок PostgreSQL (``….sql.gz``) — в схему службы; текущая схема переименовывается и остаётся. ``shown`` —
    исходный файл, если ``path`` — его копия."""
    import time as _time
    from . import pgcompat
    from .replica import snapshots
    if not cfg.db_url:
        print("Это снимок базы PostgreSQL, а служба настроена на SQLite: укажите адрес базы (database.url в "
              "config.yaml или MAILARCHIVER_DATABASE_URL) и повторите.", file=sys.stderr)
        return 1
    if not is_sql:
        print("Это снимок файла SQLite, а служба настроена на PostgreSQL. Разверните его без database.url "
              "(в файл), затем перенесите командой mailarchiver db-migrate.", file=sys.stderr)
        return 1
    _, schema = pgcompat.split_url(cfg.db_url)
    engine = pgcompat.Engine(cfg.db_url, 2)
    try:
        session = pgcompat.Session(engine)
        tables = int(session.execute("SELECT COUNT(*) FROM pg_tables WHERE schemaname = ?", (schema,))
                     .fetchone()[0] or 0)
    finally:
        engine.close()
    backup = None
    if tables:
        if not args.force:
            print(f"В схеме «{schema}» уже есть база службы. Остановите службу (sudo systemctl stop "
                  f"mailarchiver) и повторите с --force — текущая схема будет сохранена под другим именем.",
                  file=sys.stderr)
            return 1
        backup = f"{schema}_before_{_time.strftime('%Y%m%d_%H%M%S')}"[:63]
    # переименование прежней схемы и разворачивание снимка — одна транзакция: при ошибке всё как было (1.25.0)
    size = snapshots.restore_pg_snapshot(path, cfg.db_url, cipher, keep_as=backup)
    from .util import human_size
    if backup:
        print(f"Прежняя схема сохранена как {backup} (удалить: DROP SCHEMA {backup} CASCADE).")
    print(f"База восстановлена из {os.path.basename(shown or path)} в схему «{schema}» ({human_size(size)} "
          f"выгрузки).")
    print("Проверьте, что на месте secret.key (пароли ящиков) и ключ шифрования писем, затем запустите службу.")
    return 0


def _backup_password(args, *, confirm: bool) -> str:
    """Пароль копии настроек: из файла (--password-file) или с клавиатуры."""
    if getattr(args, "password_file", None):
        with open(args.password_file, "r", encoding="utf-8") as fh:
            return fh.readline().rstrip("\r\n")
    if not sys.stdin.isatty():
        raise MailArchiverError("Нужен пароль копии.", hint="Укажите --password-file ФАЙЛ (первая строка — пароль)"
                                + (" или --no-password." if confirm else "."))
    first = getpass.getpass("Пароль копии: ")
    if confirm and getpass.getpass("Ещё раз: ") != first:
        raise MailArchiverError("Пароли не совпадают.")
    return first


def _cli_services(cfg):
    from types import SimpleNamespace
    return SimpleNamespace(db=_build_db(cfg), cfg=cfg)


def cmd_settings_backup(args) -> int:
    """Резервная копия настроек в файл (1.26.0)."""
    from . import settings_backup as sb
    from .util import atomic_write_bytes, human_size
    cfg = load_config(args.config)
    svc = _cli_services(cfg)
    password = "" if args.no_password else _backup_password(args, confirm=True)
    sections = [p for p in (args.sections or "").split(",") if p.strip()] or None
    data, summary = sb.build(svc, password=password, sections=sections)
    out = os.path.abspath(args.output or summary["filename"])
    if os.path.isdir(out):
        out = os.path.join(out, summary["filename"])
    if os.path.exists(out) and not args.force:
        raise MailArchiverError(f"Файл уже есть: {out}", hint="Укажите другое имя (-o) или --force.")
    atomic_write_bytes(out, data, mode=0o600)
    parts = ", ".join(f"{k} {v}" for k, v in summary["counts"].items() if v)
    svc.db.add_audit("cli", "settings_backup",
                     f"{'с паролем' if summary['encrypted'] else 'без пароля (без секретов)'}: {parts}"[:1000])
    print(f"Копия настроек: {out} ({human_size(len(data))}, {'с паролем' if password else 'без пароля'}).")
    print(f"В копии: {parts or 'пусто'}.")
    for note in summary["notes"]:
        print(f"  ! {note}")
    if password:
        print("Запишите пароль отдельно от копии: без него её не прочитать.")
    return 0


def cmd_settings_restore(args) -> int:
    """Восстановить настройки из копии (1.26.0)."""
    from . import settings_backup as sb
    cfg = load_config(args.config)
    with open(args.file, "rb") as fh:
        data = fh.read(sb.MAX_FILE_BYTES + 1)
    info = sb.describe(data)
    password = _backup_password(args, confirm=False) if info["needs_password"] else ""
    svc = _cli_services(cfg)
    opened = sb.open_backup(data, password=password, box=svc.db.secret)
    source = opened.get("source") or {}
    print(f"Копия от {info['created_at'][:19].replace('T', ' ')} UTC, версия {info['app_version']}"
          + (f", сервер {source.get('host')}" if source.get("host") else "")
          + (", с паролем (с секретами)" if opened.get("secrets") else ", без пароля (без секретов)") + ".")
    if args.extract_config:
        conf = (opened.get("sections") or {}).get("config")
        if not isinstance(conf, dict) or not conf.get("text"):
            raise MailArchiverError("В копии нет файла config.yaml.",
                                    hint="Он сохраняется только в копии с паролем.")
        out = os.path.abspath(args.extract_config)
        if os.path.exists(out):
            raise MailArchiverError(f"Файл уже есть: {out}", hint="Укажите другое имя: файл не перезаписывается.")
        from .util import atomic_write_text
        atomic_write_text(out, str(conf["text"]), mode=0o600)
        print(f"config.yaml из копии записан в {out} (был {conf.get('path') or 'config.yaml'}). Сравните с "
              f"действующим и перенесите нужное вручную.")
        return 0
    sections = [p for p in (args.sections or "").split(",") if p.strip()] or None
    report = sb.restore(svc, opened, mode="update" if args.update else "add", sections=sections,
                        dry_run=args.dry_run, actor="cli")
    print(("Проверка (ничего не изменено):" if args.dry_run else "Восстановлено:")
          + f" режим «{'добавить и обновить' if args.update else 'только недостающее'}».")
    print(sb.report_text(report))
    totals = report["totals"]
    print(f"Итого: добавить {totals['added']}, изменить {totals['updated']}, без изменений {totals['same']}"
          + (f", оставлено как есть {totals['kept']}" if totals["kept"] else "")
          + (f", пропущено {totals['skipped']}" if totals["skipped"] else "") + ".")
    if args.dry_run:
        print("Чтобы выполнить, повторите без --dry-run.")
    else:
        if report.get("auto_backup"):
            print(f"Прежние настройки сохранены: {os.path.join(sb.auto_dir(cfg), report['auto_backup'])} "
                  f"(вернуть: mailarchiver settings-restore этот_файл --update).")
        print("Перезапустите службу (sudo systemctl restart mailarchiver), чтобы применились расписания и "
              "параметры хранилища.")
    if report.get("has_config"):
        print("В копии есть config.yaml — он не применяется; извлечь: --extract-config ФАЙЛ.")
    return 0


def cmd_db_migrate(args) -> int:
    """Перенести базу службы из файла SQLite в PostgreSQL."""
    from . import dbmigrate, pgcompat
    cfg = load_config(args.config, create_dirs=False)
    url = (args.to or cfg.db_url or "").strip()
    if not url:
        print("Укажите адрес PostgreSQL: --to postgresql://пользователь:пароль@сервер:5432/база", file=sys.stderr)
        return 1
    print(f"Из:  {cfg.db_path}")
    print(f"В:   {pgcompat.redact(url)}")
    print("Служба на время переноса должна быть остановлена (sudo systemctl stop mailarchiver): то, что она "
          "запишет после переноса, в PostgreSQL не попадёт.")
    report = dbmigrate.migrate(cfg.db_path, url, force=args.force, say=print)
    from .util import human_duration
    rows = sum(int(v) for v in report["tables"].values())
    print(f"Перенесено таблиц: {len(report['tables'])}, строк: {rows}, за {human_duration(report['seconds'])}.")
    if report["skipped"]:
        print(f"Не перенесены (их нет в текущей схеме): {', '.join(report['skipped'])}")
    if report["fixed"]:
        print(f"Значений, которые не подошли по типу и стали пустыми: {report['fixed']}")
    if report["verify"]:
        for problem in report["verify"]:
            print(f"ОШИБКА проверки: {problem}", file=sys.stderr)
        return 1
    print("Проверка: число строк всех таблиц совпало.")
    if not cfg.db_url or args.to:
        print(f"Дальше: в config.yaml — database.url: \"{pgcompat.redact(url)}\" (с паролем) или переменная "
              f"MAILARCHIVER_DATABASE_URL, затем sudo systemctl start mailarchiver. Файл {cfg.db_path} не изменён "
              f"(кроме обновления схемы) — вернуться можно, убрав адрес базы.")
    return 0


def cmd_replica_ssh_key(args) -> int:
    """Показать (и при необходимости создать) SSH-ключ службы для копии по rsync."""
    from types import SimpleNamespace
    from .replica.runner import generate_ssh_key
    cfg = load_config(args.config)
    key = generate_ssh_key(SimpleNamespace(cfg=cfg))
    print(key)
    print("Добавьте эту строку в ~/.ssh/authorized_keys пользователя на сервере-получателе.", file=sys.stderr)
    return 0


def cmd_check_config(args) -> int:
    try:
        # create_dirs=False: проверка ничего не создаёт и не меняет права каталогов
        cfg = load_config(args.config, create_dirs=False)
    except Exception as exc:  # noqa: BLE001
        print(f"ОШИБКА конфигурации: {getattr(exc, 'message', exc)}", file=sys.stderr)
        hint = getattr(exc, "hint", None)
        if hint:
            print(f"Подсказка: {hint}", file=sys.stderr)
        return 1
    print(f"{APP_TITLE} {__version__}")
    print(f"Файл конфигурации : {cfg.source_path or '(значения по умолчанию)'}")
    print(f"Каталог данных    : {cfg.data_dir}")
    if cfg.db_url:
        from .pgcompat import redact
        print(f"База данных        : PostgreSQL {redact(cfg.db_url)}")
    else:
        print(f"База данных        : {cfg.db_path}")
    print(f"Каталог копий      : {cfg.mail_root}")
    print(f"Веб-интерфейс      : http://{cfg.server['host']}:{cfg.server['port']}")
    for warning in cfg.warnings:
        print(f"Предупреждение: {warning}")
    # Каталоги не создаём, но смотрим: со ссылкой в никуда (диск с данными не
    # подключён) служба не запустится, как бы верна ни была сама конфигурация.
    problems = cfg.dir_problems()
    # Отказ в правах — не ошибка конфигурации: каталог данных закрыт для всех, кроме
    # службы, а проверку часто запускает другой пользователь. Раньше он получал
    # несколько «нет прав», совет подключить диск и код 1 при исправной службе.
    denied = [p for p in problems if getattr(p, "kind", "") == "denied"]
    errors = [p for p in problems if getattr(p, "kind", "") != "denied"]
    if denied:
        print(f"Предупреждение: {_denied_note(cfg, denied, args.config)}")
    if errors:
        for problem in errors:
            print(f"ОШИБКА: {problem}.", file=sys.stderr)
        for hint in dict.fromkeys(cfg.dir_hint(getattr(p, "kind", "")) for p in errors):
            print(f"Подсказка: {hint}", file=sys.stderr)
        return 1
    if not denied and not os.path.exists(cfg.data_dir):
        # Не «будет создан при запуске»: служба, установленная скриптом, без этого каталога не
        # запустится вовсе (он указан в ReadWritePaths unit-файла — status=226/NAMESPACE), а
        # каталог, которого нет, чаще всего означает неподключённый диск с данными.
        print(f"Замечание: каталога данных {cfg.data_dir} нет. Новую установку его создаёт install.sh; "
              f"служба, уже установленная скриптом, без него не запустится. Если данные лежат на "
              f"отдельном диске — проверьте, что он подключён (lsblk -f, findmnt; пул ZFS — zpool import).")
    newer = _db_newer_version(cfg) if not denied else ""
    if newer:
        print(f"Предупреждение: базу уже открывала более новая версия MailArchiver ({newer}), а эта — {__version__}. "
              f"Обновите программу или верните базу из копии, сделанной до обновления.")
    print("Конфигурация корректна ✓" + (" (есть предупреждения)" if cfg.warnings or denied or newer else ""))
    return 0


def _db_newer_version(cfg) -> str:
    """Версия программы новее этой, которая уже открывала базу (1.27.0). Только файл SQLite и только чтение:
    check-config не ходит по сети (PostgreSQL — предупреждение в журнале и на дашборде службы)."""
    from .database import version_tuple
    try:
        if cfg.db_url or not os.path.exists(cfg.db_path):
            return ""
        rows = _ro_rows(cfg, "SELECT value FROM meta WHERE key='app_version_max'")
    except Exception:  # noqa: BLE001 - нет базы, нет таблицы, нет доступа
        return ""
    seen = str(rows[0][0]) if rows else ""
    return seen if version_tuple(seen) > version_tuple(__version__) else ""


def _denied_note(cfg, denied: list, config_arg) -> str:
    """Одной строкой: каталог закрыт тому, кто запустил проверку, — и что это значит для службы."""
    from .config import current_user
    user = current_user()
    owner = ""
    try:
        import pwd
        owner = pwd.getpwuid(os.stat(cfg.data_dir).st_uid).pw_name
    except (ImportError, KeyError, OSError, ValueError):
        pass
    text = str(denied[0])
    if len(denied) > 1:
        text += f" (и ещё каталогов: {len(denied) - 1})"
    text += f". Проверку запустил пользователь «{user}»: каталоги проверены с его правами, а запуску важны права службы. "
    if owner and owner == user:
        text += (f"Этот пользователь — владелец каталога данных: если служба работает от его имени, с закрытым "
                 f"каталогом она не запустится (вернуть: sudo chown -R {user}: {shlex.quote(cfg.data_dir)}).")
    else:
        command = "mailarchiver" + (f" -c {shlex.quote(config_arg)}" if config_arg else "") + " check-config"
        text += ("Если она работает от другого пользователя, это не ошибка; проверить от её имени: "
                 f"sudo -u {owner or 'ПОЛЬЗОВАТЕЛЬ_СЛУЖБЫ'} {command}"
                 + (f" (каталог данных принадлежит пользователю «{owner}»)." if owner else "."))
    return text


def cmd_version(args) -> int:
    print(f"{APP_TITLE} {__version__}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="mailarchiver", description=APP_TITLE)
    parser.add_argument("--config", "-c", help="путь к config.yaml")
    sub = parser.add_subparsers(dest="command")
    from .replica import history
    history.add_cli(sub)

    p = sub.add_parser("serve", help="запустить веб-сервис")
    p.add_argument("--host"); p.add_argument("--port", type=int)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("create-admin", help="создать администратора")
    p.add_argument("-u", "--username"); p.add_argument("-p", "--password")
    p.add_argument("--password-file", help="файл с паролем (безопаснее, чем -p: аргументы видны в ps)")
    p.add_argument("--password-stdin", action="store_true", help="прочитать пароль из стандартного ввода")
    p.set_defaults(func=cmd_create_admin)

    p = sub.add_parser("reset-password", help="сбросить пароль пользователя")
    p.add_argument("-u", "--username", required=True); p.add_argument("-p", "--password")
    p.add_argument("--password-file", help="файл с паролем")
    p.add_argument("--password-stdin", action="store_true", help="прочитать пароль из стандартного ввода")
    p.set_defaults(func=cmd_reset_password)

    p = sub.add_parser("reset-2fa", help="отключить двухфакторный вход пользователя (потерян телефон)")
    p.add_argument("-u", "--username", required=True)
    p.set_defaults(func=cmd_reset_2fa)

    p = sub.add_parser("push-reset-key", help="создать ключ уведомлений Web Push заново (старый не расшифровывается)")
    p.set_defaults(func=cmd_push_reset_key)

    p = sub.add_parser("storage-key", help="ключ шифрования локальной копии: состояние или создание")
    p.add_argument("--generate", metavar="ПУТЬ", help="создать новый ключ в указанном файле (не перезаписывает)")
    p.set_defaults(func=cmd_storage_key)

    p = sub.add_parser("replica-pull", help="скачать копию вне сервера (восстановление после аварии)")
    p.add_argument("--to", metavar="КАТАЛОГ", help="куда скачать (по умолчанию — каталог данных)")
    p.add_argument("--only-db", action="store_true", help="только снимки базы и копии настроек")
    p.add_argument("--dir", metavar="ПАПКА", help="копия в сетевой папке (если настроек нет в базе)")
    p.add_argument("--s3-endpoint", metavar="URL", help="копия в S3: адрес хранилища")
    p.add_argument("--s3-bucket"); p.add_argument("--s3-prefix"); p.add_argument("--s3-region")
    p.add_argument("--s3-access-key")
    p.add_argument("--s3-secret-key-file", metavar="ФАЙЛ", help="файл с секретным ключом S3")
    p.add_argument("--s3-virtual-host", action="store_true", help="адресация бакета в имени сервера (AWS)")
    p.set_defaults(func=cmd_replica_pull)

    p = sub.add_parser("restore-snapshot", help="восстановить базу из снимка")
    p.add_argument("snapshot", metavar="СНИМОК", help="файл снимка (mailarchiver-….db.gz[.enc] или ….sql.gz[.enc])")
    p.add_argument("--key", metavar="ФАЙЛ", help="ключ шифрования (для зашифрованного снимка)")
    p.add_argument("--force", action="store_true", help="заменить существующую базу (она сохранится рядом)")
    p.add_argument("--secret-key", metavar="ФАЙЛ", help="ключ secret.key для проверки подписи снимка "
                                                        "(по умолчанию — из каталога данных)")
    p.add_argument("--allow-unsigned", action="store_true",
                   help="развернуть снимок без подписи или с неверной подписью (снимки до 1.26.0); только для "
                        "файла, который точно не менялся: разворачивание выполняет его содержимое")
    p.set_defaults(func=cmd_restore_snapshot)

    p = sub.add_parser("settings-backup", help="резервная копия настроек в файл")
    p.add_argument("-o", "--output", metavar="ФАЙЛ", help="куда записать (по умолчанию — "
                                                          "mailarchiver-settings-ДАТА.json в текущем каталоге)")
    p.add_argument("--password-file", metavar="ФАЙЛ", help="пароль копии — первая строка файла")
    p.add_argument("--no-password", action="store_true",
                   help="без пароля: без секретов, пользователей и config.yaml")
    p.add_argument("--sections", metavar="РАЗДЕЛЫ", help="через запятую: settings, mail_servers, employees, "
                                                         "accounts, users, webmail, config (по умолчанию — все)")
    p.add_argument("--force", action="store_true", help="перезаписать файл, если он есть")
    p.set_defaults(func=cmd_settings_backup)

    p = sub.add_parser("settings-restore", help="восстановить настройки из копии")
    p.add_argument("file", metavar="ФАЙЛ", help="файл копии (mailarchiver-settings-….json)")
    p.add_argument("--password-file", metavar="ФАЙЛ", help="пароль копии — первая строка файла")
    p.add_argument("--update", action="store_true",
                   help="обновить и существующее значениями из копии (по умолчанию — только добавить недостающее)")
    p.add_argument("--sections", metavar="РАЗДЕЛЫ", help="через запятую (по умолчанию — все, что есть в копии)")
    p.add_argument("--dry-run", action="store_true", help="только показать, что изменится")
    p.add_argument("--extract-config", metavar="ФАЙЛ", help="записать config.yaml из копии в файл и выйти")
    p.set_defaults(func=cmd_settings_restore)

    p = sub.add_parser("db-migrate", help="перенести базу службы из SQLite в PostgreSQL")
    p.add_argument("--to", metavar="АДРЕС", help="адрес PostgreSQL (по умолчанию — database.url)")
    p.add_argument("--force", action="store_true", help="заменить существующие данные только в выделенной схеме MailArchiver")
    p.set_defaults(func=cmd_db_migrate)

    p = sub.add_parser("replica-ssh-key", help="SSH-ключ службы для копии по rsync (создаётся при первом вызове)")
    p.set_defaults(func=cmd_replica_ssh_key)

    p = sub.add_parser("check-config", help="проверить конфигурацию")
    p.set_defaults(func=cmd_check_config)

    p = sub.add_parser("version", help="показать версию")
    p.set_defaults(func=cmd_version)

    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        args.func = cmd_serve
        args.host = None
        args.port = None
    try:
        # Эти команды обращаются к БД или меняют файлы в обход веб-службы.
        if args.func not in (cmd_serve, cmd_version, cmd_check_config):
            from .coordination import require_update_complete
            require_update_complete(load_config(args.config, create_dirs=False).data_dir)
        return args.func(args)
    except MailArchiverError as exc:
        # понятное сообщение вместо трассировки (неверный путь, конфиг и т. п.)
        print(f"ОШИБКА: {exc.message}", file=sys.stderr)
        if exc.hint:
            print(f"Подсказка: {exc.hint}", file=sys.stderr)
        return 1
    except OSError as exc:
        from .config import os_error_text
        print(f"ОШИБКА: {os_error_text(exc)}: {exc.filename or ''}".rstrip(": "), file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nПрервано.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
