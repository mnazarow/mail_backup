"""Блокировка действует при проверке, при исполнении и после длительного копирования."""
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from test_quarantine import _acc, _put, _raw
from test_server_ops import _trash_box, imap, item, preview, run_job  # noqa: F401

from mailarchiver import assurance
from mailarchiver.axigen import jobs as axigen
from mailarchiver.employees import HOLD_FOREVER
from mailarchiver.errors import ValidationError
from mailarchiver.imap.client import FolderInfo
from mailarchiver.models import AuthType
from mailarchiver.queue import jobs
from mailarchiver.serverops import axigen_ops, base, imap_ops, server_accounts


def _block(svc, aid):
    svc.db.execute("INSERT INTO assurance_gate(account_id,check_id,pending) VALUES(?,1,'')", (aid,))


@pytest.mark.parametrize("action,params", [
    ("imap_trash", {"days": 30, "folder": ""}),
    ("imap_rmdir", {"folders": "Old", "with_mail": False}),
    ("imap_rmdir", {"folders": "Old", "with_mail": True}),
])
def test_no_cleanup_even_when_automatic_check_is_off(imap, action, params):  # noqa: F811
    svc = imap.svc
    svc.cfg.data["history"]["assurance_after"] = False
    aid, old, new = _trash_box(imap)
    keys = [f"mb:{aid}"]
    _block(svc, aid)
    assert preview(svc, action, keys, **params)["results"][0]["detail"] == assurance.HELD
    result, _ = run_job(svc, action, keys, **params)
    assert item(result)["detail"] == assurance.HELD
    assert imap.world.uids("u1@test.ru", "Trash") == old + [new]


@pytest.mark.parametrize("kind", ["axigen", "server"])
def test_blocked_even_during_permanent_hold(services, kind):
    svc = services
    aid = _acc(svc)
    svc.db.set_account_hold(aid, HOLD_FOREVER, "manual")
    acc = svc.db.get_account(aid)
    ctx = base.Ctx(svc, "admin", {}, True)
    assert ctx.keeps(acc)[0]
    _block(svc, aid)
    assert ctx.keeps(acc) == (False, assurance.HELD)
    target = SimpleNamespace(mailbox=acc, kind=kind)
    for action in (axigen_ops.AxDeleteAction(), axigen_ops.AxPurgeAction()):
        assert action.target_check(ctx, target) == assurance.HELD


@pytest.mark.parametrize("late", [True, False])
def test_axigen_allow_loss_cannot_override_gate(services, monkeypatch, late):
    svc = services
    acc = svc.db.get_account(_acc(svc))
    if not late:
        _block(svc, acc.id)
    monkeypatch.setattr(axigen, "services_blocked", lambda *a, **kw: True)
    monkeypatch.setattr(axigen.actions, "get_services", lambda *_: [])
    monkeypatch.setattr(axigen, "_imap_last_copy_problem", lambda *_: "")
    remove = MagicMock()
    monkeypatch.setattr(axigen.actions, "remove_account", remove)
    session = MagicMock(side_effect=lambda *_: nullcontext(object()))
    result = axigen._do_delete(SimpleNamespace(services=svc), session, acc, {}, "user@example.test",
                               {"allow_loss": True}, "admin", MagicMock(),
                               before_remove=lambda _: _block(svc, acc.id))
    assert result == ("skip", assurance.HELD)
    assert session.call_count == (2 if late else 0)
    remove.assert_not_called()


def test_axigen_purge_checks_before_backup(services):
    svc = services
    acc = svc.db.get_account(_acc(svc))
    acc.auth_type = AuthType.AXIGEN_FTP
    _block(svc, acc.id)
    session = MagicMock()
    result = axigen._do_purge(SimpleNamespace(services=svc), session, acc, {}, "user@example.test",
                              {"days": 60}, "admin", MagicMock())
    assert result == ("skip", assurance.HELD)
    session.assert_not_called()


def test_hold_appeared_during_remote_account_verification(services, monkeypatch):
    svc = services
    acc = svc.db.get_account(_acc(svc))
    ctx = base.Ctx(svc, "admin", {}, False)
    target = SimpleNamespace(mailbox=acc, email="user@example.test")
    driver = MagicMock()
    monkeypatch.setattr(imap_ops, "fresh_copy", lambda *_: (True, ""))
    monkeypatch.setattr(server_accounts, "_imap_login_after_block", lambda *_: "")
    monkeypatch.setattr(server_accounts, "bound_problem", lambda *_: "")
    monkeypatch.setattr(server_accounts, "imap_coverage", lambda *_: (True, ""))
    monkeypatch.setattr(server_accounts, "_session", lambda *_: nullcontext(driver))
    monkeypatch.setattr(server_accounts, "_reread", lambda *_: {"login_blocked": True})
    monkeypatch.setattr(server_accounts, "imap_changed", lambda *_: _block(svc, acc.id))
    status, reason = server_accounts._delete_exec(None, ctx, target)
    assert status == "skip" and assurance.HELD in reason
    driver.delete_account.assert_not_called()
    assert svc.db.get_account(acc.id).hold_until == acc.hold_until


@pytest.mark.parametrize("with_mail", [True, False])
def test_folder_guard_after_backup_or_empty_check(services, monkeypatch, with_mail):
    svc = services
    acc = svc.db.get_account(_acc(svc))
    ctx = base.Ctx(svc, "admin", {"folders": "Old", "with_mail": with_mail}, False)
    conn = MagicMock(delimiter="/", bad_folder_names=())
    conn.list_folders.return_value = [FolderInfo("Old")]
    conn.select.return_value = {"exists": 0}
    conn.messages_now.side_effect = lambda *_: _block(svc, acc.id) or 0
    monkeypatch.setattr(imap_ops, "connect", lambda *_: conn)
    monkeypatch.setattr(imap_ops, "fresh_copy", lambda *_: (_block(svc, acc.id) or True, ""))
    status, reason = imap_ops.DeleteFolderAction().execute(ctx, SimpleNamespace(mailbox=acc))
    assert status == "skip" and assurance.HELD in reason
    conn.delete_folder.assert_not_called()


def test_missing_rebuild_keeps_last_index_entry(services):
    svc = services
    aid = _acc(svc)
    path = _put(svc, aid, "INBOX", 1, _raw("only"))
    Path(svc.store.message_path(aid, path)).unlink()
    _block(svc, aid)
    ctx = SimpleNamespace(services=svc, db=svc.db, is_cancelled=lambda: False, event=MagicMock())
    with pytest.raises(ValidationError, match="заблокирована"):
        jobs._rebuild_missing(ctx, svc.db.get_account(aid))
    assert svc.db.count_messages(aid) == 1
