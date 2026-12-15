"""Смена источника после сетевого запроса. Используется локальная имитация IMAP."""
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from test_imap_resync import SyncIMAP
from test_relink_retention import _account, _patch_connection, _raw, _run

from mailarchiver.errors import ValidationError
from mailarchiver.imap.backup import BackupEngine, BackupResult
from mailarchiver.models import JobType
from mailarchiver.queue.jobs import JobContext, _backup_account


def _job(svc, acc):
    job_id = svc.db.enqueue_job(JobType.BACKUP, acc.id, {}, 5, 1, "tester")
    return JobContext(svc, job_id, JobType.BACKUP, acc.id, {})


@pytest.mark.parametrize("change", ["host", "username", "policy", "hold"])
def test_changed_source_cannot_retire_uid(services, monkeypatch, change):
    db = services.db
    acc = _account(services, retention_days=7)
    fake = SyncIMAP("QRESYNC")
    fake.dates["INBOX", 1] = datetime.now() - timedelta(days=30)
    _patch_connection(monkeypatch, fake)
    fetch = fake.fetch

    def change_after_fetch(uids, fields):
        data = fetch(uids, fields)
        if list(fields) == [b"INTERNALDATE"]:
            if change == "policy":
                db.set_account_retention(acc.id, 0)
            elif change == "hold":
                db.set_account_hold(acc.id, "2099-01-01", "manual")
            else:
                db.update_account(replace(acc, **{change: "new.example.test"}))
        return data

    monkeypatch.setattr(fake, "fetch", change_after_fetch)
    with pytest.raises(ValidationError):
        _backup_account(_job(services, acc), acc)
    assert not db.count_retired(acc.id)
    assert not db.complete_backup_at(acc.id)
    assert not db.get_folder_state(acc.id, "INBOX")

    # UID, UIDVALIDITY, HIGHESTMODSEQ и число писем нового ящика совпадают со старым.
    fresh = db.get_account(acc.id)
    fake2 = SyncIMAP("QRESYNC")
    fake2.messages["INBOX"][1] = _raw(27)
    _patch_connection(monkeypatch, fake2)
    assert _backup_account(_job(services, fresh), fresh)["messages_new"] == 2
    assert db.complete_backup_at(acc.id)
    assert db.scalar("SELECT subject FROM messages WHERE uid=1") == "msg 27"


@pytest.mark.parametrize("failed", [False, True])
def test_previous_job_cannot_publish_status_for_new_account(services, monkeypatch, failed):
    db = services.db
    acc = _account(services)
    db.note_complete_backup(acc.id)
    db.set_login_status(acc.id, "ok")

    def run(self, account, **kwargs):
        db.update_account(replace(account, username="other@example.test"))
        if failed:
            raise ValidationError("Отказ предыдущего сервера.")
        return BackupResult(folders_read=1, folders_total=1)

    monkeypatch.setattr(BackupEngine, "run", run)
    with pytest.raises(ValidationError, match="Отказ предыдущего" if failed else "Источник IMAP"):
        _backup_account(_job(services, acc), acc)
    current = db.get_account(acc.id)
    assert not db.complete_backup_at(acc.id)
    assert not current.last_backup_status and not current.last_backup_at and not current.login_status
    assert db.scalar("SELECT status FROM runs WHERE account_id=?", (acc.id,)) == "failed"


def test_old_inventory_cannot_hide_fresh_mail_after_source_change(services, monkeypatch):
    db = services.db
    acc = _account(services)
    fake = SyncIMAP("QRESYNC")
    _patch_connection(monkeypatch, fake)
    assert _run(services, acc)[0].messages_new == 2
    assert db.scalar("SELECT COUNT(*) FROM meta WHERE key LIKE 'resync1:%'") == 1
    db.update_account(replace(acc, host="other.example.test"))
    assert not db.scalar("SELECT COUNT(*) FROM meta WHERE key LIKE 'resync1:%'")
    fresh = db.get_account(acc.id)
    assert _run(services, fresh)[0].messages_new == 2
    assert fake.searches.count(["ALL"]) == 2
    db.retire_uids(acc.id, "INBOX", fake.uidvalidity, [5])
    with pytest.raises(ValidationError):
        db.mark_messages_gone(acc.id, "INBOX", fake.uidvalidity, [1], source_account=acc)
    with pytest.raises(ValidationError):
        db.prune_retired_uids(acc.id, "INBOX", fake.uidvalidity, [1], source_account=acc)
    with pytest.raises(ValidationError):
        db.upsert_folder_state(acc.id, "INBOX", fake.uidvalidity, 9, 9, source_account=acc)
    assert db.count_retired(acc.id) == 1
    assert db.scalar("SELECT COUNT(*) FROM messages WHERE gone=0") == 2
    assert db.get_folder_state(acc.id, "INBOX")["last_uid"] == 2


def test_source_changed_during_resync_search(services, monkeypatch):
    db = services.db
    acc = _account(services)
    fake = SyncIMAP("QRESYNC")
    _patch_connection(monkeypatch, fake)
    search = fake.search

    def moved(criteria):
        uids = search(criteria)
        db.update_account(replace(acc, host="other.example.test"))
        return uids

    monkeypatch.setattr(fake, "search", moved)
    with pytest.raises(ValidationError, match="Источник IMAP"):
        _run(services, acc)
    assert not db.scalar("SELECT COUNT(*) FROM meta WHERE key LIKE 'resync1:%'")
    assert not db.list_folder_problems(acc.id)
    assert not db.list_folder_states(acc.id)


@pytest.mark.parametrize("params", [{"disable_after": True}, {"final": True}])
def test_previous_final_backup_cannot_disable_new_mailbox(services, monkeypatch, params):
    from mailarchiver.queue import jobs

    db = services.db
    acc = _account(services)
    db.mark_account_dismissed(acc.id, "2026-01-01")
    ctx = _job(services, acc)
    ctx.params.update(params)

    def finished(_):
        db.update_account(replace(acc, username="other@example.test"))
        return {"final_status": "success", "complete": True}

    monkeypatch.setattr(jobs, "_handle_backup", finished)
    with pytest.raises(ValidationError, match="Источник IMAP"):
        jobs.handle_backup(ctx)
    assert db.get_account(acc.id).enabled
