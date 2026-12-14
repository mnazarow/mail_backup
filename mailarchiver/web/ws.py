"""
WebSocket для живого обновления дашборда: активные задания с прогрессом,
счётчики очереди и «хвост» лога. Клиент подписывается на /ws и каждые ~1.5 с
получает актуальный снимок. Есть и обычный REST-опрос (/api/state) как запасной
вариант, если WebSocket недоступен.

Снимок считается ОДИН раз на всех подписчиков (см. :class:`_LiveHub`), и только
потом фильтруется под конкретного пользователя. Раньше каждое соединение
считало снимок само: 50 открытых вкладок давали 50×N запросов к SQLite каждые
1.5 с — в ту же базу, куда в это же время пишет бэкап.
"""
from __future__ import annotations

import asyncio
import json
from typing import Dict, List, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .. import roles
from ..logging_setup import get_logger, memory_handler, visible_to
from ..version import __version__
from .api import cap_active_jobs, redact_job_for, serialize_job, visible_author
from .proxy import check_origin, host_is_trusted
from . import auth as auth_mod

log = get_logger("ws")
router = APIRouter()

# Как часто перепроверять сессию: соединение живёт долго, и без перепроверки
# поток данных продолжался бы и после выхода пользователя или конца сессии.
_RECHECK_EVERY = 20   # ~30 секунд при интервале 1.5 с

#: Интервал пересчёта общего снимка, секунды.
_INTERVAL_S = 1.5


def _ws_user(websocket: WebSocket):
    """Полноценная проверка сессии (та же, что и у REST) → пользователь или None.

    Раньше здесь проверялось только наличие строки сессии в БД: истёкшая
    сессия, отключённый пользователь или отключённый ящик всё равно получали
    данные.
    """
    services = websocket.app.state.services
    # Перепроверка сессии открытым сокетом НЕ продлевает её: иначе открытая
    # вкладка держала бы сессию живой вечно, и «Тайм-аут бездействия» не работал.
    user = auth_mod.user_from_cookies(services, websocket.cookies, touch=False)
    if user is not None and user.get("role") not in (auth_mod.ROLE_ADMIN, auth_mod.ROLE_OPERATOR,
                                                     auth_mod.ROLE_MAILBOX):
        return None          # незнакомая роль — как и в REST (require_user), ничего не отдаём
    if user is not None and auth_mod.two_factor_required(services, user):
        # администратор, которому 2FA обязательна, пока её не включил —
        # как и в REST, до этого ему недоступно ничего, кроме её настройки
        return None
    return user


class _LiveHub:
    """Единый источник снимков состояния для всех подключённых клиентов.

    Пока есть хотя бы один подписчик, фоновая задача раз в :data:`_INTERVAL_S`
    считает общий снимок (один поход в БД на всех) и будит ожидающие
    соединения. Каждое соединение рассылает подписчику уже готовый снимок,
    применив к нему только персональную фильтрацию по роли/ящику.
    """

    def __init__(self) -> None:
        self._subscribers = 0
        self._task: Optional[asyncio.Task] = None
        self._services = None
        self._version = 0
        self._snapshot: Dict = {}
        self._waiters: List[asyncio.Future] = []

    # -- подписка ----------------------------------------------------------
    def subscribe(self, services) -> None:
        self._subscribers += 1
        # services меняется, если приложение пересоздали в том же процессе
        if self._services is not services:
            self._cancel_task()
            self._services = services
            self._version = 0
            self._snapshot = {}
        self._ensure_task()

    def unsubscribe(self) -> None:
        self._subscribers = max(0, self._subscribers - 1)
        if self._subscribers == 0:
            # некому слушать — перестаём опрашивать БД
            self._cancel_task()
            self._services = None

    async def next_snapshot(self, seen_version: int):
        """Дождаться снимка, которого подписчик ещё не видел → (версия, снимок)."""
        self._ensure_task()
        if self._snapshot and self._version != seen_version:
            return self._version, self._snapshot
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            await waiter
        finally:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
        return self._version, self._snapshot

    # -- внутреннее --------------------------------------------------------
    def _ensure_task(self) -> None:
        if self._services is None or self._subscribers <= 0:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._produce(self._services))

    def _cancel_task(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None

    def _publish(self) -> None:
        waiters, self._waiters = self._waiters, []
        for w in waiters:
            if not w.done():
                w.set_result(None)

    async def _produce(self, services) -> None:
        try:
            while True:
                try:
                    self._snapshot = await asyncio.to_thread(_collect_snapshot, services)
                    self._version += 1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.debug("Не удалось собрать снимок состояния: %s", exc)
                self._publish()
                await asyncio.sleep(_INTERVAL_S)
        finally:
            # разбудить ожидающих, иначе после отмены задачи они повисли бы
            self._publish()


@router.websocket("/ws")
async def ws_live(websocket: WebSocket):
    # Проверка источника ДО accept(): иначе страница чужого сайта открывала
    # соединение с cookie пользователя и читала весь поток состояния.
    services = websocket.app.state.services
    try:
        # как и у REST (SecurityHeadersMiddleware): значение из интерфейса тоже
        # учитывается, а не только из config.yaml — иначе POST проходил, а
        # WebSocket с тем же Origin получал отказ
        public_url = str(services.rt("server", "public_url") or "")
    except Exception:  # noqa: BLE001
        public_url = ""
    if not check_origin(websocket.scope, public_url):
        await websocket.close(code=4403)
        return
    if not bool(services.rt("security", "auth_enabled")):
        # без входа поток состояния открыт всем, кто дотянулся до порта —
        # тогда хотя бы имя сервера должно быть «своим» (DNS rebinding)
        host = websocket.headers.get("host", "")
        if not host_is_trusted(host, public_url):
            await websocket.close(code=4403)
            return
    await websocket.accept()
    user = await asyncio.to_thread(_ws_user, websocket)
    if user is None:
        await websocket.send_text(json.dumps({"type": "error", "message": "unauthorized"}))
        await websocket.close(code=4401)
        return
    # Разные экземпляры приложения могут работать в одном процессе. Не разделяем между
    # ними снимки, ожидающие соединения и фоновые задачи.
    hub = getattr(websocket.app.state, "live_hub", None)
    if hub is None:
        hub = websocket.app.state.live_hub = _LiveHub()
    hub.subscribe(services)
    tick = 0
    version = 0
    try:
        while True:
            tick += 1
            if tick % _RECHECK_EVERY == 0:
                user = await asyncio.to_thread(_ws_user, websocket)
                if user is None:
                    await websocket.send_text(json.dumps({"type": "error", "message": "unauthorized"}))
                    await websocket.close(code=4401)
                    return
            elif user.get("role") == auth_mod.ROLE_MAILBOX and user.get("account_id") is not None:
                # Ящики сотрудника — на каждом снимке, как и в REST: отвязанный ящик или увольнение закрывают
                # их сразу, а не к следующей полной перепроверке сеанса (~30 с). Запрос — по индексу.
                ids, logins = await asyncio.to_thread(services.db.mailbox_scope, int(user["account_id"]))
                user = dict(user, account_ids=ids, logins=logins)
            version, snapshot = await hub.next_snapshot(version)
            await websocket.send_text(json.dumps(_personal_snapshot(snapshot, user), ensure_ascii=False))
    except WebSocketDisconnect:
        return
    except Exception as exc:  # noqa: BLE001
        log.debug("WebSocket закрыт: %s", exc)
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass
    finally:
        hub.unsubscribe()


def _collect_snapshot(services) -> dict:
    """Общий снимок состояния — считается один раз на всех подписчиков."""
    names = services.db.account_names()          # один раз на снимок, а не на каждое задание
    return {
        "type": "live",
        "active_jobs": [serialize_job(j, names) for j in services.db.active_jobs()],
        "job_counts": services.db.count_jobs_by_status(active_only=True),
        "scheduler_running": services.scheduler.running(),
        "logs": memory_handler.tail(limit=40),
        # версия службы: открытая до обновления вкладка видит, что её интерфейс устарел (1.27.1)
        "version": __version__,
    }


def collect_live(services, user: dict) -> dict:
    """Снимок для одного пользователя — для запасного REST-опроса (/api/live)."""
    return _personal_snapshot(_collect_snapshot(services), user)


def _personal_snapshot(snapshot: dict, user: dict) -> dict:
    """Персональный вид готового снимка: фильтрация по роли и ящику."""
    out = dict(snapshot)
    if user.get("role") == "mailbox":  # сотрудник — только задания своих ящиков
        # как и в /api/state: пользователь-ящик видит только свои задания
        aids = set(auth_mod.mailbox_ids(user))
        own = [dict(j, created_by=visible_author(j.get("created_by", ""), user))
               for j in snapshot.get("active_jobs", [])
               if j["account_id"] in aids and int(j.get("target_account_id") or j["account_id"]) in aids]
        out["active_jobs"] = own
        out["queued_hidden"] = 0
        # Счётчики очереди — тоже общесистемные данные: пользователь-ящик
        # видит количество только своих активных заданий.
        out["job_counts"] = {"running": sum(1 for j in own if j["status"] == "running"),
                             "queued": sum(1 for j in own if j["status"] == "queued")}
    else:
        # ждущих — первые LIVE_QUEUED_LIMIT: весь список очереди каждой вкладке каждые 1,5 с не нужен
        out["active_jobs"], out["queued_hidden"] = cap_active_jobs(snapshot.get("active_jobs", []))
    if user.get("role") == auth_mod.ROLE_OPERATOR:
        # ход и ошибки выгрузок, восстановления и т. п. — без подробностей (как в /api/jobs)
        out["active_jobs"] = [redact_job_for(user, j) for j in out.get("active_jobs", [])]
        if "logs" in out:               # и в журнале — без записей таких заданий (как в /api/logs)
            out["logs"] = visible_to(out["logs"], roles.OPERATOR_JOB_TYPES)
    if user.get("role") not in auth_mod.STAFF_ROLES:
        # Общий лог сервиса (имена и хосты чужих ящиков, ошибки чужих заданий)
        # отдаём только администратору и оператору — как и /api/logs.
        out.pop("logs", None)
    return out
