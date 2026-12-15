"""До подтверждения update.sh доступна только проба подготовленной схемы."""
from __future__ import annotations

import asyncio
import os
import stat

from starlette.responses import JSONResponse

from ..errors import StorageError
from ..logging_setup import get_logger
from ..coordination import UPDATE_MARKER

log = get_logger("update")


class PendingUpdate:
    def __init__(self, root: str) -> None:
        self.root = root
        self.path = os.path.join(root, UPDATE_MARKER)
        self.directory = os.stat(root)
        self.marker = self._marker()
        self.stopping = asyncio.Event()
        self.failed = False

    def _marker(self):
        try:
            marker = os.lstat(self.path)
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(marker.st_mode):
            raise StorageError("Вместо каталога ожидания обновления найден файл или ссылка.")
        return marker

    def waiting(self) -> bool:
        # Пропажа тома, смена пути или отказ в доступе не означают подтверждение.
        marker = self._marker()
        if not os.path.samestat(self.directory, os.stat(self.root)):
            raise StorageError("Во время обновления сменился каталог данных.")
        if marker is None:
            return False
        if not os.path.samestat(self.marker, marker):
            raise StorageError("Изменился каталог ожидания обновления.")
        return True

    async def activate(self, app, start) -> None:
        try:
            while await asyncio.to_thread(self.waiting):
                try:
                    await asyncio.wait_for(self.stopping.wait(), timeout=0.25)
                    return
                except asyncio.TimeoutError:
                    pass
            if not self.stopping.is_set():
                log.info("Обновление подтверждено. Запускаю фоновые службы.")
                await asyncio.to_thread(start)
                app.state.pending_update = None
        except Exception:
            self.failed = True
            log.exception("Служба недоступна после подготовки обновления. Проверьте журнал запуска.")


class UpdateMiddleware:
    """Отвечаем до чтения тела, cookie и настроек из базы. HTTP не разрешает запуск."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        pending = getattr(scope["app"].state, "pending_update", None)
        if pending is None or scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1013})
            return
        prepared = False
        if (not pending.failed and scope["method"] == "GET" and scope["path"] == "/health"
                and (b"x-mailarchiver-update", b"prepare") in scope["headers"]):
            try:
                prepared = await asyncio.to_thread(pending.waiting)
            except (OSError, StorageError):
                # Подробности попадут в журнал из задачи activate.
                pass
        response = JSONResponse({"status": "prepared" if prepared else "unavailable"},
                                status_code=200 if prepared else 503, headers={"Cache-Control": "no-store"})
        await response(scope, receive, send)
