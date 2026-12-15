"""Доступ с ограничением области, согласование действий и локальный поиск по архиву."""
from __future__ import annotations

import time
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import cases, control, discovery, insights, recovery, search, semantic
from ..errors import ValidationError
from ..mailview import attachment_from_source, summarize_source
from ..models import JobType
from ..replica import history
from . import auth
from .api_common import _bounded_id
from .recovery_api import Confirmation

router = APIRouter(prefix="/api")


def _limited(request: Request):
    user = auth.require_login(request)
    if user["role"] != "limited" or user.get("via_token"):
        raise HTTPException(403, "Только для пользователей с ограниченным доступом.")
    return user


def _svc(request):
    return request.app.state.services


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: int = Field(ge=1, le=2**63-1)
    kind: Literal["manager", "analyst", "case", "mailbox", "auditor", "recovery",
                  "headers", "redacted", "attachments"]
    scope: str = Field("", max_length=250)
    hours: int = Field(24, ge=1, le=2160)


class Decision(BaseModel):
    digest: str = Field(pattern="^[0-9a-f]{64}$")
    allow: bool


@router.get("/control")
def panel(request: Request, user=Depends(auth.require_admin)):
    svc = _svc(request)
    now = int(time.time())
    return {"grants": [dict(r) for r in svc.db.query(
                "SELECT g.id,u.username,g.kind,g.scope,g.expires FROM access_grants g JOIN users u ON u.id=g.user_id "
                "WHERE g.expires>? ORDER BY g.id DESC", (now,))],
            "approvals": [dict(r) for r in svc.db.query(
                "SELECT u.username,r.actor,r.digest,r.label,r.approver,r.expires FROM action_requests r "
                "JOIN users u ON u.id=r.actor WHERE r.expires>? ORDER BY r.expires", (now,))],
            "users": [dict(r) for r in svc.db.query("SELECT id,username FROM users WHERE disabled=0 AND role='limited'")],
            "dual": bool(svc.cfg.get("security", "dual_control")),
            "limit": svc.cfg.get("security", "downloads_per_minute"),
            "accounts": [dict(r) for r in svc.db.query("SELECT id,name FROM accounts ORDER BY name")],
            "departments": [r[0] for r in svc.db.query("SELECT DISTINCT department FROM employees "
                                                       "WHERE department<>'' ORDER BY department")],
            "cases": [dict(r) for r in svc.db.query("SELECT id,name FROM cases ORDER BY name")]}


@router.post("/control/grants")
def grant(request: Request, body: Grant, user=Depends(auth.require_admin)):
    return {"id": control.grant(_svc(request), user, body.user_id, body.kind, body.scope, body.hours)}


@router.delete("/control/grants/{gid}")
def revoke(request: Request, gid: int, user=Depends(auth.require_admin)):
    svc = _svc(request)
    if not svc.db.execute("DELETE FROM access_grants WHERE id=?", (_bounded_id(gid),)).rowcount:
        raise HTTPException(404, "Разрешение не найдено.")
    svc.db.add_audit(user["username"], "access_revoke", f"#{gid}")
    return {"ok": True}


@router.post("/control/decision")
def decision(request: Request, body: Decision, user=Depends(auth.require_admin)):
    control.decide(_svc(request), user, body.digest, body.allow)
    return {"ok": True}


@router.get("/limited")
def permissions(request: Request, user=Depends(_limited)):
    svc = _svc(request)
    now = int(time.time())
    grants = []
    for r in svc.db.query("SELECT id FROM access_grants WHERE user_id=? AND expires>? ORDER BY id",
                          (user["id"], now)):
        try:
            grant = control.require(svc, user, r["id"])
        except ValidationError:
            continue
        grants.append({key: grant[key] for key in ("id", "kind", "scope", "expires")})
    return {"grants": grants, "now": now}


@router.get("/limited/{gid}")
def inspect(request: Request, gid: int, offset: int = Query(0, ge=0, le=100000000),
            user=Depends(_limited)):
    svc = _svc(request)
    row = control.require(svc, user, _bounded_id(gid))
    kind, scope = row["kind"], row["scope"]
    svc.db.add_audit(user["username"], "limited_read", f"#{gid} {kind}")
    if kind == "case":
        return cases.list_messages(svc, int(scope), offset=offset, limit=50)
    if kind in ("mailbox", "headers", "redacted", "attachments"):
        fields = "id,internaldate AS date"
        if kind in ("mailbox", "headers"):
            fields += ",subject,folder,from_addr AS sender"
        condition = " AND has_attach=1" if kind == "attachments" else ""
        selected = svc.db.query(f"SELECT {fields} FROM messages WHERE account_id=?{condition} "
                                "ORDER BY id DESC LIMIT 51 OFFSET ?", (int(scope), offset))
        control.require(svc, user, gid, (kind,))
        return {"results": [dict(r) for r in selected[:50]], "more": len(selected) > 50, "kind": kind}
    if kind == "auditor":
        rows = svc.db.query("SELECT id,ts,user,action FROM audit ORDER BY id DESC LIMIT 51 OFFSET ?", (offset,))
        return {"audit": [dict(r) for r in rows[:50]], "more": len(rows) > 50}
    if kind == "recovery":
        versions = []
        for key, root in recovery.roots(svc).items():
            for point in history.list_points(svc, root, int(scope)):
                if not point.get("damaged") and point["source"] == recovery._source(svc, int(scope)):
                    versions.append({"store": key, **{k: point[k] for k in ("point", "messages", "created_at")}})
        control.require(svc, user, gid, ("recovery",))
        return {"versions": versions}
    if kind == "manager":
        accounts = svc.db.query("SELECT a.id,a.name FROM accounts a JOIN employees e ON e.id=a.employee_id "
                                "WHERE e.department=? ORDER BY a.id", (scope,))
    elif kind == "analyst":
        accounts = svc.db.query("SELECT id,name FROM accounts WHERE id=?", (int(scope),))
    else:
        raise HTTPException(403)
    now = int(time.time())
    totals = []
    for item in accounts:
        result = insights.report(svc, since=now-30*86400, until=now+1, account_id=item["id"],
                                 department=scope if kind == "manager" else "", group_by="state", now=now)
        totals.append({"name": item["name"], "values": result["summary"], "complete": result["complete"]})
    control.require(svc, user, gid, ("manager", "analyst"))
    return {"totals": totals}


def _message(svc, user, gid, mid, kinds):
    grant = control.require(svc, user, _bounded_id(gid), kinds)
    scope = int(grant["scope"])
    mid = _bounded_id(mid)
    if grant["kind"] == "case":
        rule = cases.get_case(svc, scope)
        ids = cases.custodian_ids(svc, scope)
        if not ids or not cases._select(svc, rule, ids, "m.id", "AND m.id=?", (mid,)):
            raise HTTPException(404, "Письмо не найдено.")
    row = svc.db.get_message(mid)
    if row is None or (grant["kind"] != "case" and row["account_id"] != scope):
        raise HTTPException(404, "Письмо не найдено.")
    return grant["kind"], row


@router.get("/limited/{gid}/messages/{mid}")
def text(request: Request, gid: int, mid: int, user=Depends(_limited)):
    svc = _svc(request)
    kind, row = _message(svc, user, gid, mid, ("mailbox", "case", "redacted", "attachments"))
    control.download(svc, user)
    aid, path = row["account_id"], row["stored_path"]
    data = summarize_source(lambda: svc.store.open_message(aid, path), svc.store.message_size(aid, path))
    _message(svc, user, gid, mid, (kind,))
    svc.db.add_audit(user["username"], "limited_message", f"#{gid} {kind} message={mid}")
    if kind == "attachments":
        return {"attachments": [{k: item[k] for k in ("index", "filename", "size")} for item in data["attachments"]]}
    body = data["text"] or search.html_to_text(data["html"] or "")
    if kind == "redacted":
        return {"text": control.redacted_text(body)}
    return {"text": body, "subject": row["subject"]}


@router.get("/limited/{gid}/messages/{mid}/attachments/{index}")
def attachment(request: Request, gid: int, mid: int, index: int, user=Depends(_limited)):
    from .api_accounts import _attachment_disposition

    svc = _svc(request)
    _, row = _message(svc, user, gid, mid, ("attachments",))
    index = _bounded_id(index)
    control.download(svc, user)
    aid, path = row["account_id"], row["stored_path"]
    found = attachment_from_source(lambda: svc.store.open_message(aid, path), svc.store.message_size(aid, path), index)
    if found is None:
        raise HTTPException(404, "Вложение не найдено.")
    name, _, chunks, length = found
    _message(svc, user, gid, mid, ("attachments",))
    svc.db.add_audit(user["username"], "limited_attachment", f"#{gid} message={mid} index={index}")

    def stream():
        checked_at = None
        try:
            for chunk in chunks:
                now = int(time.time())
                if checked_at != now:
                    try:
                        _message(svc, user, gid, mid, ("attachments",))
                    except (ValidationError, HTTPException):
                        return
                    checked_at = now
                yield chunk
        finally:
            if hasattr(chunks, "close"):
                chunks.close()

    name = str(name or "attachment").replace("/", "_").replace("\\", "_")[:250]
    headers = {"Content-Disposition": _attachment_disposition(name), "Cache-Control": "private, no-store",
               "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"}
    if length is not None:
        headers["Content-Length"] = str(length)
    return StreamingResponse(stream(), media_type="application/octet-stream", headers=headers)


class Point(BaseModel):
    store: str = Field(pattern="^[0-9a-f]{20}$")
    point: str = Field(min_length=1, max_length=100)
    operation: Literal["trial", "preview"]


@router.post("/limited/{gid}/point")
def plan(request: Request, gid: int, body: Point, user=Depends(_limited)):
    svc = _svc(request)
    aid = int(control.require(svc, user, _bounded_id(gid), ("recovery",))["scope"])
    root, _ = recovery.select(svc, body.store)
    info = history._select(svc, root, aid, body.point)
    if info["source"] != recovery._source(svc, aid):
        raise ValidationError("Версия создана для другого источника.")
    if body.operation == "trial":
        args = {"store": body.store, "point": info["point"], "grant_id": gid, "grantee": user["id"]}
        return {"job_id": recovery.enqueue(svc, aid, "trial", args, user["username"])}
    return recovery.preview(svc, aid, body.store, info["point"], prefix=f"Recovered-{gid}")


@router.post("/limited/{gid}/restore")
def restore(request: Request, gid: int, body: Confirmation, user=Depends(_limited)):
    svc = _svc(request)
    aid = int(control.require(svc, user, _bounded_id(gid), ("recovery",))["scope"])
    if body.selection.target_id != aid or body.selection.prefix != f"Recovered-{gid}":
        raise ValidationError("Восстановление разрешено только в выделенную папку своего ящика.")
    args = dict(body.model_dump(), grant_id=gid, grantee=user["id"])
    return {"job_id": recovery.enqueue(svc, aid, "restore", args, user["username"])}


class Question(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    account_id: Optional[int] = Field(None, ge=1, le=2**63-1)
    after: int = Field(0, ge=0, le=2**63-1)
    hybrid: bool = False


class Rating(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    message_id: int = Field(ge=1, le=2**63-1)
    useful: bool


@router.post("/semantic/feedback")
def rate(request: Request, body: Rating, user=Depends(auth.require_admin)):
    svc = _svc(request)
    if not semantic.enabled(svc):
        raise ValidationError("Включите search.semantic в конфигурации.")
    discovery.feedback(svc, user["username"], body.query, body.message_id, body.useful, semantic._policy(svc)[0])
    return {"ok": True}


@router.get("/semantic")
def status(request: Request, user=Depends(auth.require_admin)):
    svc = _svc(request)
    return {**semantic.status(svc), "accounts": [dict(r) for r in svc.db.query("SELECT id,name FROM accounts ORDER BY name")]}


@router.post("/semantic/index")
def build(request: Request, user=Depends(auth.require_admin)):
    svc = _svc(request)
    if not semantic.enabled(svc):
        raise ValidationError("Включите search.semantic в конфигурации.")
    if any(j["type"] == JobType.SEARCH_INDEX for j in svc.db.active_jobs()):
        raise ValidationError("Индексирование уже выполняется.")
    jid = svc.queue.enqueue(JobType.SEARCH_INDEX, None, {}, priority=8, created_by=user["username"])
    svc.db.add_audit(user["username"], "semantic_index", f"#{jid}")
    return {"job_id": jid}


@router.post("/semantic/find")
def find(request: Request, body: Question, user=Depends(auth.require_admin)):
    svc = _svc(request)
    if body.after == 0:
        svc.db.add_audit(user["username"], "semantic_search", str(body.account_id or "all"))
    return semantic.find(svc, body.query, account_id=body.account_id, after=body.after, hybrid=body.hybrid)
