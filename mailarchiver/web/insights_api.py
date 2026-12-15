"""Командная переписка и документы отчётов доступны только администратору."""
from __future__ import annotations

import os
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .. import insight_text, insights, reports
from ..errors import ValidationError
from . import auth
from .api_common import _bounded_id
from .replies_api import _period

router = APIRouter(prefix="/api/insights")
_MAX_ID = 2**63 - 1


class Update(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    owner: str = Field(default="", max_length=100)
    priority: str = Field(default="", max_length=12)
    state: str = Field(default="", max_length=15)
    due_at: Optional[int] = None
    sla_hours: float = Field(default=24, ge=0.25, le=8760)
    escalate: bool = False


class LocalAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=500)
    card_id: Optional[int] = Field(default=None, ge=1, le=_MAX_ID)
    account_id: Optional[int] = Field(default=None, ge=1, le=_MAX_ID)
    department: str = Field(default="", max_length=256)
    only: str = Field(default="", max_length=20)
    days: int = Field(default=30, ge=0, le=3660)
    limit: int = Field(default=50, ge=1, le=300)


def _svc(request):
    return request.app.state.services


@router.get("/meta")
def meta(request: Request, user: dict = Depends(auth.require_admin)):
    svc = _svc(request)
    depts = [r[0] for r in svc.db.query(
        "SELECT DISTINCT department FROM insight_cards WHERE active=1 ORDER BY department")]
    owners = [r[0] for r in svc.db.query(
        "SELECT DISTINCT owner FROM insight_cards WHERE active=1 AND owner<>'' ORDER BY owner LIMIT 300")]
    return {"states": insights.STATES, "priorities": insights.PRIORITIES, "departments": depts,
            "owners": owners, "metrics": insights.METRICS, "groups": insights.GROUPS,
            "defaults": insights.DEFAULT_METRICS,
            "accounts": [dict(r) for r in svc.db.query("SELECT id,name FROM accounts ORDER BY name")],
            "timezone": str(svc.local_tz()), "replies_enabled": bool(svc.rt("replies", "enabled")),
            "model": "ONNX" if os.getenv("MAILARCHIVER_INSIGHTS_MODEL") else "TF-IDF"}


@router.post("/refresh")
def refresh(request: Request, user: dict = Depends(auth.require_admin)):
    svc = _svc(request)
    result = insights.refresh(svc)
    svc.db.add_audit(user["username"], "insight_refresh", str(result["processed"]))
    return result


@router.get("/board")
def board(request: Request, days: int = 0, account_id: Optional[int] = Query(None, ge=1, le=_MAX_ID), department: str = "",
          state: str = "", owner: str = "", priority: str = "", focus: str = "",
          offset: int = Query(0, ge=0, le=50000), limit: int = Query(100, ge=1, le=300),
          user: dict = Depends(auth.require_admin)):
    svc = _svc(request)
    since, until = _period(svc, days, "", "")
    return insights.board(svc, since=since, until=until, account_id=account_id, department=department,
                          state=state, owner=owner, priority=priority, focus=focus, offset=offset, limit=limit)


@router.get("/cards/{card_id}")
def card(request: Request, card_id: int, user: dict = Depends(auth.require_admin)):
    return insights.detail(_svc(request), _bounded_id(card_id))


@router.patch("/cards/{card_id}")
def update(request: Request, card_id: int, body: Update, user: dict = Depends(auth.require_admin)):
    svc = _svc(request)
    card_id = _bounded_id(card_id)
    changes = body.model_dump(exclude_unset=True, exclude={"revision"})
    insights.edit(svc, card_id, user["username"], changes, revision=body.revision)
    return insights.detail(svc, card_id)


@router.post("/analysis")
def analyze(request: Request, body: LocalAnalysis, user: dict = Depends(auth.require_admin)):
    svc = _svc(request)
    start, end = _period(svc, body.days, "", "")
    result = insight_text.analyze(svc, since=start, until=end, **body.model_dump(exclude={"days"}))
    # Не копировать вопрос, цитаты и реквизиты в журнал доступа.
    svc.db.add_audit(user["username"], "insight_local", f"{result['method']} {result['examined']}")
    return result


@router.get("/report")
def report(request: Request, days: int = 30, date_from: str = "", date_to: str = "",
           account_id: Optional[int] = Query(None, ge=1, le=_MAX_ID), department: str = "", state: str = "",
           owner: str = "", priority: str = "", group_by: str = "department", metrics: str = "",
           format: str = "json", user: dict = Depends(auth.require_admin)):
    svc = _svc(request)
    since, until = _period(svc, days, date_from, date_to)
    if since is None:
        raise ValidationError("Выберите начало периода.")
    result = insights.report(svc, since=since, until=until, account_id=account_id, department=department,
                             group_by=group_by, metrics=[k.strip() for k in metrics.split(",") if k.strip()],
                             owner=owner, priority=priority, state=state)
    if format == "json":
        return result
    if format == "pdf":
        content, mime = reports.pdf(result), "application/pdf"
    elif format == "xlsx":
        content, mime = insights.excel(result), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif format == "csv":
        content, mime = insights.csv_bytes(result), "text/csv; charset=utf-8"
    else:
        raise HTTPException(400, "Неизвестный формат отчёта.")
    svc.db.add_audit(user["username"], "insight_report", f"{format} {group_by} {since} {until}")
    return Response(content, media_type=mime, headers={
        "Content-Disposition": f'attachment; filename="report-{since}-{until}.{format}"',
        "Cache-Control": "no-store",
    })
