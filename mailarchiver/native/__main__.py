"""python -m mailarchiver.native --help"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..config import load_config
from ..errors import MailArchiverError, ValidationError
from ..mailservers.base import ServerError
from ..service import Services
from . import backup, restore
from .archive import EXTENSIONS, Archive


def parser():
    args = argparse.ArgumentParser(description="Нативные снимки ящика. Результат в JSON.")
    args.add_argument("--config", help="Путь к конфигурации существующего архива")
    args.add_argument("--account", required=True, type=int, help="Номер ящика в архиве")
    commands = args.add_subparsers(dest="action", required=True)
    check = commands.add_parser("reconcile", help="Независимая сверка IMAP с архивом")
    check.add_argument("provider", choices=("imap",))
    check.add_argument("--threshold", type=int, help="Доля изменений для предупреждения, от 1 до 100 процентов")
    check.add_argument("--save-baseline", action="store_true", help="Принять перечень UID и порог этого ящика")
    check.add_argument("--verify-files", action="store_true", help="Проверить сохранённые письма по SHA-256")
    check.add_argument("--verify-server", action="store_true", help="Также сравнить письма с оригиналами по SHA-256")
    for name in ("backup", "list", "verify", "export", "restore"):
        command = commands.add_parser(name)
        choices = ("gmail", "graph", "caldav", "carddav", "sieve") if name == "restore" else EXTENSIONS
        command.add_argument("provider", choices=choices)
        if name == "backup":
            command.add_argument("--full", action="store_true", help="Повторно прочитать весь источник")
        if name in ("verify", "restore", "export"):
            command.add_argument("--snapshot", help="Идентификатор снимка, по умолчанию последний")
        if name == "export":
            command.add_argument("--to", required=True, help="Новый каталог для незашифрованных объектов")
        if name == "restore":
            command.add_argument("--apply", action="store_true", help="Создать недостающие объекты")
            command.add_argument("--activate", action="store_true", help="Активировать сохранённый сценарий Sieve")
            command.add_argument("--confirm", default="", help="Подтверждение возврата почты из расчёта")
            command.add_argument("--item", default="", help="Ключ одного объекта из manifest.json")
            command.add_argument("--structure", action="store_true", help="Воссоздать дерево меток Gmail или папок Graph")
            command.add_argument("--retry-uncertain", action="store_true", help="Повторить после ручной проверки")
    return args


def execute(svc, args):
    if args.action == "reconcile":
        from .reconcile import reconcile
        if args.verify_files or args.verify_server:
            svc._apply_encryption(strict=False, allow_generate=False)
        return reconcile(svc, args.account, threshold=args.threshold, save_baseline=args.save_baseline,
                         verify_files=args.verify_files, verify_server=args.verify_server)
    archive = Archive(svc, args.account, args.provider)
    if args.action == "backup":
        return backup(svc, args.account, args.provider, full=args.full)
    if args.action == "list":
        return {"snapshots": archive.snapshots()}
    if args.action == "restore":
        return restore(svc, args.account, args.provider, snapshot=args.snapshot,
                       apply=args.apply, activate=args.activate, confirm=args.confirm, item_id=args.item,
                       retry_uncertain=args.retry_uncertain, structure=args.structure)
    return archive.verify(args.snapshot, to=getattr(args, "to", None))


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        cfg = load_config(args.config, create_dirs=False)
        if not Path(cfg.secret_key_path).is_file():
            raise ValidationError("Не найден secret.key существующего архива.")
        # Не запускаем планировщик и миграции. Выгрузка доступна без рабочей БД.
        svc = Services(cfg)
        try:
            result = execute(svc, args)
        finally:
            svc.db.close_all()
        print(json.dumps(result, ensure_ascii=False))
        return 2 if result.get("conflicts") or result.get("ok") is False or result.get("uncertain") else 0
    except Exception as exc:  # noqa: BLE001 — не выводить секреты из исключения провайдера
        # Ответы провайдеров могут содержать секретные ссылки и содержимое писем.
        message = (exc.message if isinstance(exc, MailArchiverError) and not isinstance(exc, ServerError)
                   else type(exc).__name__)
        print(json.dumps({"error": message}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
