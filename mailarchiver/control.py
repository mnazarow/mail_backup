"""Короткоживущие права и согласование опасных действий в веб-интерфейсе."""
from __future__ import annotations

import hashlib
import hmac
import json
import time

from . import cases
from .errors import ValidationError

_ROLES = {"analyst", "auditor", "manager", "recovery", "mailbox", "case"}


def ensure_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS access_grants (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            author INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, kind TEXT NOT NULL, scope TEXT NOT NULL,
            expires INTEGER NOT NULL, signature TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS action_requests (
            digest TEXT PRIMARY KEY, actor INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            label TEXT NOT NULL, expires INTEGER NOT NULL, approver INTEGER REFERENCES users(id) ON DELETE CASCADE,
            signature TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS download_budgets (
            principal TEXT PRIMARY KEY, since INTEGER NOT NULL, used INTEGER NOT NULL);
    """)


def invalidate(conn, uid):
    conn.execute("DELETE FROM access_grants WHERE user_id=? OR author=?", (uid, uid))
    conn.execute("DELETE FROM action_requests WHERE actor=? OR approver=?", (uid, uid))


def _sign(svc, *args):
    raw = json.dumps(args, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(svc.db.secret.derive("access-grants-v1"), raw, hashlib.sha256).hexdigest()


def _identity(svc, aid):
    acc = svc.require_account(aid)
    return svc.db._imap_key(acc.host, acc.port, acc.username, acc.server_id)


def _case(svc, cid):
    row = cases.get_case(svc, cid)
    ids = sorted(cases.custodian_ids(svc, cid))
    return [dict(row), [(i, _identity(svc, i)) for i in ids]]


def _grant_sign(svc, uid, author, kind, scope, expires):
    if kind in ("mailbox", "recovery", "analyst"):
        binding = _identity(svc, int(scope))
    elif kind == "case":
        binding = _case(svc, int(scope))
    else:
        binding = scope
    return _sign(svc, "grant", uid, author, kind, scope, expires, binding)


def _active_admin(db, uid):
    return bool(uid and db.scalar("SELECT 1 FROM users WHERE id=? AND disabled=0 AND role='admin'", (uid,)))


def grant(svc, actor, uid, kind, scope, hours):
    author = actor.get("id")
    user = svc.db.get_user_by_id(uid)
    if not _active_admin(svc.db, author) or actor.get("via_token"):
        raise ValidationError("Назначать права может администратор через личный вход.")
    if not user or user["disabled"] or user["role"] != "limited":
        raise ValidationError("Выберите действующего пользователя с ограниченным доступом.")
    if kind not in _ROLES or not 1 <= hours <= 24 * 90:
        raise ValidationError("Укажите тип доступа и срок действия от часа до 90 дней.")
    scope = scope.strip()
    if kind == "auditor":
        scope = ""
    elif kind == "manager":
        if not scope or not svc.db.scalar("SELECT 1 FROM employees WHERE department=? LIMIT 1", (scope,)):
            raise ValidationError("Отдел не найден.")
    elif not scope.isascii() or not scope.isdigit() or not 0 < int(scope) < 2**63:
        raise ValidationError("Нужен номер ящика или дела.")
    expires = int(time.time()) + hours * 3600
    signature = _grant_sign(svc, uid, author, kind, scope, expires)
    cur = svc.db.execute("INSERT INTO access_grants(user_id,author,kind,scope,expires,signature) VALUES(?,?,?,?,?,?)",
                         (uid, author, kind, scope, expires, signature))
    svc.db.add_audit(actor["username"], "access_grant", f"#{cur.lastrowid} {uid} {kind} до {expires}")
    return int(cur.lastrowid)


def require(svc, user, gid, kinds=None):
    row = svc.db.query_one("SELECT * FROM access_grants WHERE id=? AND user_id=? AND expires>?",
                           (gid, user["id"], int(time.time())))
    if not row or user.get("role") != "limited" or (kinds and row["kind"] not in kinds):
        raise ValidationError("Разрешение отсутствует или истекло.")
    if not _active_admin(svc.db, row["author"]):
        raise ValidationError("Администратор, выдавший разрешение, недоступен.")
    signature = _grant_sign(svc, row["user_id"], row["author"], row["kind"], row["scope"], row["expires"])
    if not hmac.compare_digest(row["signature"], signature):
        raise ValidationError("Состав доступа изменился. Запросите разрешение заново.")
    return row


def approval(svc, user, action, *, accounts=(), options=None, case_id=None):
    """При первом вызове создаёт запрос. Повтор с неизменными данными поглощает одно согласование."""
    if not svc.cfg.get("security", "dual_control"):
        return
    actor = user.get("id")
    if not actor or user.get("via_token") or not _active_admin(svc.db, actor) or user["role"] != "admin":
        raise ValidationError("Операция требует личного входа и согласования двух администраторов.")
    ids = sorted(set(accounts))
    if any(type(i) is not int or not 0 < i < 2**63 for i in ids):
        raise ValidationError("Проверьте номера ящиков.")
    targets = [(i, _identity(svc, i)) for i in ids]
    case = _case(svc, case_id) if case_id else None
    label = f"{action} · " + (f"дело №{case_id}" if case_id else f"ящиков {len(ids)} · " + ", ".join(map(str, ids)))
    # В заявке показываем только явно разрешённые параметры, в подпись входят все.
    allowed = ("format", "engine", "folders", "date_from", "date_to", "limit", "job", "what", "days", "name")
    visible = (options or {}).get("params", options or {})
    if isinstance(visible, str):
        try:
            visible = json.loads(visible)
        except ValueError:
            visible = {}
    if isinstance(visible, dict):
        fields = {k: visible[k] for k in allowed if visible.get(k) is not None}
        if fields:
            label += " · " + json.dumps(fields, ensure_ascii=False, sort_keys=True)[:1000]
    digest = _sign(svc, "request", actor, action, targets, case, options)
    now = int(time.time())
    with svc.db.transaction() as conn:
        conn.execute("DELETE FROM action_requests WHERE expires<=?", (now,))
        old = conn.execute("SELECT * FROM action_requests WHERE digest=?", (digest,)).fetchone()
        approved = False
        created = 0
        if not old:
            signature = _sign(svc, "pending", digest, actor, label, now+1800)
            created = conn.execute("INSERT INTO action_requests(digest,actor,label,expires,signature) "
                                   "VALUES(?,?,?,?,?) ON CONFLICT(digest) DO NOTHING",
                                   (digest, actor, label, now+1800, signature)).rowcount
        elif old["approver"] and old["approver"] != actor and _active_admin(svc.db, old["approver"]):
            if hmac.compare_digest(old["signature"], _sign(svc, "decision", digest, actor, old["approver"],
                                                          old["label"], old["expires"])):
                approved = bool(conn.execute("DELETE FROM action_requests WHERE digest=? AND expires>?",
                                             (digest, now)).rowcount)
    if created:
        svc.db.add_audit(user["username"], "approval_request", f"{digest[:12]} {label}"[:500])
    if not approved:
        raise ValidationError(f"Нужно согласование второго администратора. Заявка {digest[:12]}.",
                              hint="После согласования в разделе «Доступ» повторите то же действие в течение 30 минут.")
    svc.db.add_audit(user["username"], "approval_consumed", f"{digest[:12]} {label}"[:500])


def decide(svc, user, digest, allow):
    uid = user.get("id")
    if not _active_admin(svc.db, uid) or user.get("via_token") or user.get("role") != "admin":
        raise ValidationError("Подтверждение требует личного входа администратора.")
    now = int(time.time())
    with svc.db.transaction() as conn:
        row = conn.execute("SELECT * FROM action_requests WHERE digest=? AND approver IS NULL AND expires>?",
                           (digest, now)).fetchone()
        if not row or row["actor"] == uid:
            raise ValidationError("Заявка недоступна или создана вами.")
        if allow:
            expected = _sign(svc, "pending", digest, row["actor"], row["label"], row["expires"])
            if not hmac.compare_digest(expected, row["signature"]):
                raise ValidationError("Заявка изменилась. Создайте её заново.")
            signature = _sign(svc, "decision", digest, row["actor"], uid, row["label"], row["expires"])
            cur = conn.execute("UPDATE action_requests SET approver=?,signature=? WHERE digest=? "
                               "AND approver IS NULL AND signature=?", (uid, signature, digest, expected))
        else:
            cur = conn.execute("DELETE FROM action_requests WHERE digest=? AND approver IS NULL", (digest,))
        if not cur.rowcount:
            raise ValidationError("Решение по этой заявке уже принято.")
    svc.db.add_audit(user["username"], "approval_allow" if allow else "approval_deny", digest[:12])


def download(svc, user):
    limit = int(svc.cfg.get("security", "downloads_per_minute", 0))
    if not limit:
        return
    now = int(time.time())
    principal = f"box:{user['account_id']}" if user["role"] == "mailbox" else f"user:{user['id']}"
    with svc.db.transaction() as conn:
        conn.execute("INSERT INTO download_budgets(principal,since,used) VALUES(?,?,1) "
                     "ON CONFLICT(principal) DO UPDATE SET "
                     "used=CASE WHEN excluded.since>=download_budgets.since+60 THEN 1 ELSE download_budgets.used+1 END,"
                     "since=CASE WHEN excluded.since>=download_budgets.since+60 THEN excluded.since "
                     "ELSE download_budgets.since END", (principal, now))
        n = conn.execute("SELECT used FROM download_budgets WHERE principal=?", (principal,)).fetchone()[0]
    if n > limit:
        if n == limit + 1:
            svc.db.add_audit(user["username"], "mass_download_blocked", f"limit={limit}")
        raise ValidationError("Исчерпан лимит скачиваний. Повторите через минуту.")
