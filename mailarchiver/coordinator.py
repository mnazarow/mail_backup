"""Запуск единственного координатора очереди для существующего архива PostgreSQL."""
from __future__ import annotations

import argparse
import sys

from . import coordination
from .config import load_config
from .errors import MailArchiverError


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--standby", action="store_true", help="ожидать блокировку до запуска службы")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    args = parser.parse_args(argv)
    guard = None
    try:
        cfg = load_config(args.config, create_dirs=False)
        guard = coordination.Coordinator(cfg)
        if args.standby:
            print("Ожидание блокировки PostgreSQL и подтверждения владения.", file=sys.stderr, flush=True)
        guard.activate(standby=args.standby)
        coordination.check_service(load_config(args.config, create_dirs=False))
    except (Exception, KeyboardInterrupt) as exc:
        if guard is not None:
            guard.close()
        print(exc.message if isinstance(exc, MailArchiverError) else
              f"Не удалось подтвердить блокировку PostgreSQL ({type(exc).__name__}).", file=sys.stderr)
        return 130 if isinstance(exc, KeyboardInterrupt) else 1
    # После старта до закрытия процесса блокировку держит coordination._active.
    from .__main__ import cmd_serve
    return cmd_serve(args)


if __name__ == "__main__":
    raise SystemExit(main())
