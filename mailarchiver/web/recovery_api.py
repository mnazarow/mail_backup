"""Административные маршруты. Путь хранилища и получатель в плане не принимаются на доверии."""
from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .. import assurance, reports, recovery
from ..errors import ValidationError
from ..replica import history, runner
from .auth import require_admin
from .api_common import svc_dep, _bounded_id

router = APIRouter(prefix="/api", dependencies=[Depends(require_admin)])
_MAX = 2**63-1


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Filters(Input):
    account_id: Optional[int] = Field(None, gt=0, le=_MAX)
    department: str = Field("", max_length=250)
    group_by: str = Field("department", max_length=40)
    metrics: Optional[list[str]] = Field(None, max_length=50)
    state: str = Field("", max_length=30)
    priority: str = Field("", max_length=30)
    owner: str = Field("", max_length=150)
    mask: bool = False
    watermark: str = Field("", max_length=80)
    period_end: bool = False
    formula: str = Field("", max_length=256)


class Subscription(Input):
    name: str = Field(min_length=1, max_length=120)
    days: int = Field(7, ge=1, le=3650)
    cadence: Literal["daily", "weekly"] = "weekly"
    hour: int = Field(8, ge=0, le=23)
    minute: int = Field(0, ge=0, le=59)
    recipients: str = Field(max_length=4096)
    format: Literal["pdf", "xlsx", "both"] = "both"
    filters: Filters = Field(default_factory=lambda: Filters.model_validate({}))


@router.get("/reports/schedules")
def schedules(request: Request):
    return {"items": reports.schedules(svc_dep(request))}


@router.post("/reports/schedules")
def subscribe(request: Request, data: Subscription, user=Depends(require_admin)):
    return reports.create(svc_dep(request), data.model_dump(), user["username"])


@router.delete("/reports/schedules/{sid}")
def unsubscribe(request: Request, sid: int, user=Depends(require_admin)):
    db = svc_dep(request).db
    if not db.execute("DELETE FROM report_schedules WHERE id=?", (_bounded_id(sid),)).rowcount:
        raise HTTPException(404, "Расписание отчёта не найдено.")
    db.add_audit(user["username"], "report_schedule_delete", f"#{sid}")
    return {"ok": True}


@router.get("/recovery/health")
def health(request: Request):
    return recovery.health(svc_dep(request))


@router.get("/recovery/savings")
def savings(request: Request):
    return recovery.savings(svc_dep(request))


@router.get("/recovery/deletions")
def deletions(request: Request):
    return runner.preview_deletions(svc_dep(request))


@router.get("/recovery/{aid}/points")
def points(request: Request, aid: int, store: str):
    svc = svc_dep(request)
    svc.require_account(_bounded_id(aid))
    root, _ = recovery.select(svc, store)
    return recovery.catalog(svc, root, aid, store)


@router.get("/recovery/{aid}/browse")
def browse(request: Request, aid: int, store: str, point: str, folder: str = "", offset: int = 0,
           limit: int = 100, user=Depends(require_admin)):
    svc = svc_dep(request)
    svc.require_account(_bounded_id(aid))
    root, _ = recovery.select(svc, store)
    result = history.browse(svc, root, aid, point, folder=folder or None, offset=offset, limit=limit)
    svc.db.add_audit(user["username"], "history_browse", f"#{aid} {result['point']}")
    return result


@router.get("/recovery/{aid}/compare")
def compare(request: Request, aid: int, store: str, point: str, other: str = "", user=Depends(require_admin)):
    svc = svc_dep(request)
    svc.require_account(_bounded_id(aid))
    root, _ = recovery.select(svc, store)
    result = history.compare(svc, root, aid, point, other or None)
    svc.db.add_audit(user["username"], "history_compare", f"#{aid} {result['point']}")
    return result


class RestoreSelection(Input):
    store: str = Field(min_length=1, max_length=64)
    point: str = Field(min_length=1, max_length=128)
    target_id: Optional[int] = Field(None, gt=0, le=_MAX)
    prefix: str = Field("", max_length=255)
    mid: Optional[int] = Field(None, gt=0, le=_MAX)
    folder: Optional[str] = Field(None, max_length=1024)


class Planned(RestoreSelection):
    target_id: int = Field(gt=0, le=_MAX)
    plan_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    planned: int = Field(ge=0, le=_MAX)
    start: int = Field(gt=0, le=_MAX)


class Confirmation(Input):
    selection: Planned
    token: str = Field(pattern=r"^[a-f0-9]{64}$")


@router.post("/recovery/{aid}/preview")
def preview(request: Request, aid: int, data: RestoreSelection, user=Depends(require_admin)):
    svc = svc_dep(request)
    result = recovery.preview(svc, _bounded_id(aid), **data.model_dump())
    svc.db.add_audit(user["username"], "history_preview", f"#{aid} {result['point']}")
    return result


@router.post("/recovery/{aid}/restore")
def restore(request: Request, aid: int, data: Confirmation, user=Depends(require_admin)):
    jid = recovery.enqueue(svc_dep(request), _bounded_id(aid), "restore", data.model_dump(), user["username"])
    return {"job_id": jid}


@router.get("/recovery/{aid}/checks")
def checks(request: Request, aid: int, before: Optional[int] = None):
    return assurance.history(svc_dep(request), _bounded_id(aid), _bounded_id(before) if before is not None else None)


class Release(Input):
    check: int = Field(gt=0, le=_MAX)
    confirm: Literal[True]


@router.post("/recovery/{aid}/release")
def release(request: Request, aid: int, data: Release, user=Depends(require_admin)):
    assurance.release(svc_dep(request), _bounded_id(aid), data.check, user)
    return {"ok": True}


class Action(Input):
    operation: Literal["capture", "verify", "heal", "trial", "native", "assurance"]
    strong: bool = False
    point: str = Field("", max_length=128)
    store: str = Field("", max_length=64)
    provider: str = Field("", max_length=20)
    full: bool = False
    confirm: bool = False


@router.post("/recovery/{aid}/run")
def run(request: Request, aid: int, data: Action, user=Depends(require_admin)):
    svc = svc_dep(request)
    acc = svc.require_account(_bounded_id(aid))
    params: dict
    if data.operation == "assurance":
        from ..native.reconcile import _source
        from ..models import AuthType
        if not acc.enabled or acc.auth_type == AuthType.AXIGEN_FTP:
            raise ValidationError("Нужен включённый ящик IMAP.")
        _source(svc, acc)
        params = {"strong": data.strong}
    elif data.operation == "native":
        if data.provider not in recovery.PROVIDERS or not acc.enabled:
            raise ValidationError("Проверьте источник и включите ящик.")
        params = {"provider": data.provider, "full": data.full}
    elif data.operation == "capture":
        options = recovery.roots(svc)
        if not options or (data.store and data.store not in options):
            raise ValidationError("Укажите настроенное хранилище версий.")
        params = {"stores": [data.store] if data.store else list(options)}
    else:
        root, _ = recovery.select(svc, data.store)
        if data.operation == "heal" and not data.confirm:
            raise ValidationError("Подтвердите исправление повреждённых файлов.")
        params = {"store": data.store, "point": history._select(svc, root, aid, data.point)["point"]}
    return {"job_id": recovery.enqueue(svc, aid, data.operation, params, user["username"])}
