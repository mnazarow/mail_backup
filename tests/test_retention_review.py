# ruff: noqa: F811 -- фикстуры изолированного окружения
"""Сверка индекса, удержание и восстановление настроек при сбоях."""
import errno
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from mailarchiver import cases, search, settings_backup as sb
from mailarchiver.axigen.jobs import archive_keeps_everything
from mailarchiver.config import load_config
from mailarchiver.errors import MailArchiverError
from mailarchiver.models import JobType
from mailarchiver.queue import jobs
from mailarchiver.queue.jobs import JobContext, handle_retention, purge_retention_days
from mailarchiver.service import Services
from review_fixtures import cfg, services  # noqa: F401
from test_cases import Box, _raw
from test_relink_retention import _account
from test_replica_review import archive  # noqa: F401
from test_server_ops import mailbox


def job(svc, aid, kind, params=None):
    jid = svc.db.enqueue_job(kind, aid, params or {}, 4, 1, "admin")
    return JobContext(svc, jid, kind, aid, params or {})


def old_message(svc):
    aid = _account(svc, retention_days=1).id
    mid = Box(svc).add(aid, _raw("update", "bodytag"), ts=time.time() - 10 * 86400, subject="update")
    path = Path(svc.store.message_path(aid, svc.db.get_message(mid)["stored_path"]))
    return aid, mid, path


def read_error(*args, **kwargs):
    raise OSError("Смоделирован временный отказ чтения")


def test_failed_index_must_not_release_hold(services, monkeypatch):
    """Отказ чтения тела при индексации не должен приводить к потере письма."""
    s = services
    aid, mid, path = old_message(s)
    cases.create_case(s, "admin", name="Action", query="bodytag", hold_scope="matching", account_ids=[aid])
    assert search.bodies_enabled(s) and search.fts_available(s.db)
    with monkeypatch.context() as m:
        m.setattr(s.store, "open_message", read_error)
        search.index_pending(s)
    assert b"bodytag" in path.read_bytes()
    search.index_pending(s)
    res = handle_retention(job(s, aid, JobType.RETENTION))
    assert path.exists() and s.db.get_message(mid) is not None, (
        f"Письмо с искомым словом в теле удалено после временной ошибки индексации. {res}"
    )


def test_new_hold_before_first_page(services, monkeypatch):
    """Дело создано после планирования, но до первой проверки срока хранения."""
    s = services
    aid, mid, path = old_message(s)
    assert search.index_pending(s)["errors"] == 0
    task = job(s, aid, JobType.RETENTION)
    created = []

    def change(*args):
        if created:
            return
        cid = cases.create_case(
            s, "admin", name="Action", query="bodytag", hold_scope="matching", account_ids=[aid]
        )
        assert cases.list_messages(s, cid)["results"][0]["id"] == mid
        created.append(cid)

    monkeypatch.setattr(task, "progress", change)
    res = handle_retention(task)
    assert created
    assert path.exists() and s.db.get_message(mid) is not None, (
        f"Письмо, уже найденное в новом открытом деле, было удалено. {res}"
    )


def test_matching_hold_does_not_guarantee_permanent_storage(services):
    s = services
    aid, mid, _ = old_message(s)
    search.index_pending(s)
    cases.create_case(s, "admin", name="Action", query="otherword", hold_scope="matching", account_ids=[aid])
    acc = s.db.get_account(aid)
    days, scopes = purge_retention_days(s, acc)
    assert days == 1 and mid not in cases.protected_ids(s, scopes, aid, [mid])
    allowed, _ = archive_keeps_everything(s, acc)
    assert not allowed, (
        "Проверка перед очисткой сервера считает весь ящик бессрочным, хотя его письмо подпадает под очистку через сутки"
    )


def test_io_failure_must_not_drop_held_message(services, monkeypatch):
    svc = services
    aid = mailbox(svc, "one@example.test")
    svc.db.set_account_hold(aid, "9999-12-31", "manual")
    acc = svc.db.get_account(aid)
    assert acc.on_hold()
    mid = Box(svc).add(aid, _raw("retained"))
    path = svc.store.message_path(aid, svc.db.get_message(mid)["stored_path"])
    real = os.stat

    def stat(p, *args, **kwargs):
        if str(p) == str(path):
            raise OSError(errno.EIO, "I/O error")
        return real(p, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", stat)
        try:
            jobs._rebuild_missing(job(svc, aid, JobType.BACKUP, {"rebuild": "missing"}), acc)
        except (OSError, jobs.MailArchiverError):
            pass
    assert Path(path).exists() and svc.db.get_message(mid) is not None, "Потеряна запись индекса"


def test_old_settings_cannot_release_an_open_case(archive):
    """Копия аккаунта сделана до создания дела. Дело при восстановлении остаётся открытым."""
    svc, _, message = archive
    account = svc.db.list_accounts()[0].id
    svc.db.set_account_retention(account, 1)
    data, _ = sb.build(svc, sections=["accounts"], password="synthetic-password")
    old = sb.open_backup(data, password="synthetic-password")
    cases.create_case(svc, "test", name="Synthetic", hold=True, hold_scope="all", account_ids=[account])
    assert svc.db.get_account(account).on_hold()
    sb.restore(svc, old, sections=["accounts"], mode="update", actor="test")
    cases.sync_holds(svc)
    assert cases.purge_protection(svc, account) == (True, [])
    ctx = SimpleNamespace(
        services=svc, account_id=account, progress=lambda *_: None,
        event=lambda *_: None, is_cancelled=lambda: False,
    )
    result = handle_retention(ctx)
    assert result["removed"] == 0 and message.exists(), "После восстановления настроек удалено письмо открытого дела"
    assert svc.db.get_account(account).on_hold()


def test_wrong_secret_key_must_not_rotate_good_settings(archive):
    """При отказе расшифровки пароля последняя проверенная переносимая копия должна остаться."""
    svc, _, _ = archive
    password = "synthetic-password"
    svc.set_rt("settings_backup", "password", password)
    svc.set_rt("settings_backup", "keep", 1)
    first = sb.save_daily(svc)
    path = Path(sb.auto_dir(svc.cfg)) / first["name"]
    assert sb.open_backup(path.read_bytes(), password=password)["secrets"]
    key = Path(svc.cfg.secret_key_path)
    key.rename(key.with_suffix(".offline"))
    try:
        restarted = Services(load_config(svc.cfg.source_path))
        restarted.setup()
        result = sb.save_daily(restarted)
    except MailArchiverError:
        result = None
    assert path.exists(), "Смена secret.key вытеснила копию, доступную по исходному паролю"
    if result:
        data = sb.read_auto(restarted.cfg, result["name"])
        opened = sb.open_backup(data, password=password)
        assert opened["sections"]["accounts"]["accounts"][0].get("password") == "dummy"


def test_persisted_hold_repaired_without_losing_previous_hold(services):
    svc = services
    aid, mid, path = old_message(svc)
    svc.db.set_account_hold(aid, "9999-01-01", "manual")
    cid = cases.create_case(svc, "admin", name="Обязательство", account_ids=[aid])
    svc.db.execute("UPDATE accounts SET hold_until='',hold_reason='' WHERE id=?", (aid,))
    assert handle_retention(job(svc, aid, JobType.RETENTION))["removed"] == 0
    assert path.exists() and svc.db.get_message(mid)
    cases.sync_holds(svc)
    assert svc.db.get_account(aid).hold_reason == "case"
    cases.close_case(svc, "admin", cid)
    assert svc.db.get_account(aid).hold_until == "9999-01-01"


def test_retention_rollback_restores_renamed_files(services, monkeypatch):
    svc = services
    aid, mid, path = old_message(svc)
    raw = path.read_bytes()
    original = svc.db.retire_message_indexes

    def fail(*args, **kwargs):
        assert original(*args, **kwargs) == 1
        assert not path.exists()
        raise OSError("Сбой записи после перемещения")

    with monkeypatch.context() as patch:
        patch.setattr(svc.db, "retire_message_indexes", fail)
        with pytest.raises(OSError, match="Сбой записи"):
            handle_retention(job(svc, aid, JobType.RETENTION))
    assert path.read_bytes() == raw
    assert svc.db.get_message(mid) and svc.db.count_retired(aid) == 0
    assert svc.db.scalar("SELECT COUNT(*) FROM retention_batches") == 0
    assert handle_retention(job(svc, aid, JobType.RETENTION))["removed"] == 1
    assert not path.exists() and svc.db.count_retired(aid) == 1


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_cleanup_recovers_once(services, committed):
    import json
    from mailarchiver.queue import retention
    svc = services
    aid, mid, path = old_message(svc)
    rel = svc.db.get_message(mid)["stored_path"]
    token = "a" * 32
    svc.db.execute("INSERT INTO retention_batches(token,account_id,paths,committed) VALUES(?,?,?,?)",
                   (token, aid, json.dumps([[mid, rel]]), int(committed)))
    _, staged = retention._paths(svc, aid, token, mid, rel)
    path.rename(staged)
    if committed:
        svc.db.retire_message_indexes([mid])
    retention.recover(svc)
    retention.recover(svc)
    assert path.exists() == (not committed) == bool(svc.db.get_message(mid))
    assert not Path(staged).exists() and svc.db.scalar("SELECT COUNT(*) FROM retention_batches") == 0


def test_new_matching_case_between_pages(services, monkeypatch):
    from mailarchiver.queue import retention
    svc = services
    aid, first, _ = old_message(svc)
    second = Box(svc).add(aid, _raw("Keep", "bodytag"), ts=time.time() - 10 * 86400)
    search.index_pending(svc)
    task = job(svc, aid, JobType.RETENTION)
    monkeypatch.setattr(retention, "PAGE_SIZE", 1)
    created = []

    def protect_after_page(done, *_):
        if done == 1 and not created:
            created.append(cases.create_case(svc, "admin", name="Новые условия", account_ids=[aid],
                                             query="bodytag", hold_scope="matching"))

    monkeypatch.setattr(task, "progress", protect_after_page)
    assert handle_retention(task)["removed"] == 1
    assert created and svc.db.get_message(second) and not svc.db.get_message(first)


def test_retention_cancel_mid_page_rolls_back(services, monkeypatch):
    from mailarchiver.errors import JobCancelled
    aid, mid, path = old_message(services)
    Box(services).add(aid, _raw("Keep"), ts=time.time() - 10 * 86400)
    task = job(services, aid, JobType.RETENTION)
    monkeypatch.setattr(task, "is_cancelled", lambda: not path.exists())
    with pytest.raises(JobCancelled):
        handle_retention(task)
    assert path.exists() and services.db.get_message(mid)
    assert services.db.count_messages(aid) == 2


def test_unreadable_index_blocks_purge_even_before_retry(services, monkeypatch):
    aid, mid, path = old_message(services)
    cases.create_case(services, "admin", name="Сбой", query="bodytag", hold_scope="matching", account_ids=[aid])
    monkeypatch.setattr(services.store, "open_message", read_error)
    search.index_pending(services)
    assert handle_retention(job(services, aid, JobType.RETENTION))["removed"] == 0
    assert path.exists() and services.db.get_message(mid)


def test_corrupted_daily_file_never_replaces_last_good_copy(archive, monkeypatch):
    svc, _, _ = archive
    svc.set_rt("settings_backup", "keep", 1)
    name = sb.save_daily(svc)["name"]
    valid = sb.read_auto(svc.cfg, name)
    monkeypatch.setattr(sb, "atomic_write_bytes", lambda path, *a, **kw: Path(path).write_bytes(b"{}"))
    with pytest.raises(MailArchiverError):
        sb.save_daily(svc)
    assert [a["name"] for a in sb.list_auto(svc.cfg)] == [name]
    assert sb.read_auto(svc.cfg, name) == valid


def test_unreadable_account_password_blocks_local_rotation(archive):
    svc, _, _ = archive
    svc.set_rt("settings_backup", "keep", 1)
    name = sb.save_daily(svc)["name"]
    svc.db.execute("UPDATE accounts SET password_enc='broken'")
    with pytest.raises(sb.BackupError):
        sb.save_daily(svc)
    assert [a["name"] for a in sb.list_auto(svc.cfg)] == [name]


def test_settings_export_does_not_persist_derived_case_hold(archive):
    svc, _, _ = archive
    aid = svc.db.list_accounts()[0].id
    svc.db.set_account_hold(aid, "9999-01-01", "manual")
    cases.create_case(svc, "admin", name="Архив", account_ids=[aid])
    exported = sb.collect(svc, sections=["accounts"], protected=True)["sections"]["accounts"]["accounts"][0]
    assert (exported["hold_reason"], exported["hold_until"]) == ("manual", "9999-01-01")


@pytest.mark.parametrize("damage", ["missing", "folder", "empty_path", "invalid_path"])
def test_retention_keeps_unavailable_files_in_index(services, damage):
    svc = services
    aid, mid, path = old_message(svc)
    if damage == "missing":
        path.unlink()
    elif damage == "folder":
        path.parent.rename(path.parent.with_name("disconnected"))
    else:
        svc.db.set_message_path(mid, "" if damage == "empty_path" else "../bad")
    result = handle_retention(job(svc, aid, JobType.RETENTION))
    assert result["removed"] == 0 and result["failed"] == 1 and result["final_status"] == "partial"
    assert svc.db.get_message(mid) and svc.db.count_retired(aid) == 0
    assert not svc.db.scalar("SELECT COUNT(*) FROM retention_batches")


def test_rebuild_missing_never_forgets_unmounted_folder(services):
    svc = services
    aid, mid, path = old_message(svc)
    path.parent.rename(path.parent.with_name("offline"))
    with pytest.raises(MailArchiverError):
        jobs._rebuild_missing(job(svc, aid, JobType.BACKUP), svc.db.get_account(aid))
    assert svc.db.get_message(mid)


@pytest.mark.parametrize("field,value", [("sha256", ""), ("size", 0), ("stored_path", "")])
def test_drill_counts_incomplete_message_metadata(services, field, value):
    from mailarchiver import drill
    _, mid, _ = old_message(services)
    services.db.execute(f"UPDATE messages SET {field}=? WHERE id=?", (value, mid))
    result = drill.run(services)
    assert result["checked"] == 1 and result["bad"] == 1 and not result["ok"]


def test_import_cannot_release_manual_hold_under_matching_case(archive):
    svc, _, path = archive
    aid = svc.db.list_accounts()[0].id
    svc.db.set_account_retention(aid, 1)
    data = sb.collect(svc, sections=["accounts"])
    svc.db.set_account_hold(aid, "9999-12-31", "manual")
    cid = cases.create_case(svc, "admin", name="Вопрос", query="nomatch", hold_scope="matching", account_ids=[aid])
    for preview in (True, False):
        sb.restore(svc, data, sections=["accounts"], mode="update", actor="admin", dry_run=preview)
        assert purge_retention_days(svc, svc.db.get_account(aid))[0] == 0
    cases.close_case(svc, "admin", cid)
    acc = svc.db.get_account(aid)
    assert acc.hold_reason == "manual" and acc.hold_until == "9999-12-31"
    assert handle_retention(job(svc, aid, JobType.RETENTION))["removed"] == 0 and path.exists()


def test_legacy_import_of_new_account_does_not_create_phantom_case(archive):
    svc, _, _ = archive
    data = sb.collect(svc, sections=["accounts"])
    row = data["sections"]["accounts"]["accounts"][0]
    row.update(username="other@example.test", hold_until="9999-12-31", hold_reason="case")
    sb.restore(svc, data, sections=["accounts"], mode="add", actor="admin")
    acc = svc.db.get_account_by_username("other@example.test")
    assert acc.hold_reason == "manual" and acc.on_hold()
    assert cases.purge_protection(svc, acc.id) == (False, [])


def test_recovery_keeps_journal_when_both_files_are_missing(services):
    import json
    from mailarchiver.queue import retention
    svc = services
    aid, mid, path = old_message(svc)
    rel = svc.db.get_message(mid)["stored_path"]
    token = "1" * 32
    svc.db.execute("INSERT INTO retention_batches(token,account_id,paths) VALUES(?,?,?)",
                   (token, aid, json.dumps([[mid, rel]])))
    data = path.read_bytes()
    path.unlink()
    with pytest.raises(FileNotFoundError):
        retention.recover(svc)
    assert svc.db.scalar("SELECT COUNT(*) FROM retention_batches") == 1
    path.write_bytes(data)
    retention.recover(svc)
    assert not svc.db.scalar("SELECT COUNT(*) FROM retention_batches")


@pytest.mark.parametrize("startup", [False, True])
def test_recovery_between_prepare_and_retire(services, monkeypatch, startup):
    """Другой ящик не забирает порцию. После общего recovery задача требует повтора."""
    from mailarchiver.errors import StorageError
    from mailarchiver.queue import retention
    svc = services
    aid, mid, path = old_message(svc)
    other = mailbox(svc, "other@example.test", retention_days=1)
    task = job(svc, aid, JobType.RETENTION)
    second = job(svc, other, JobType.RETENTION)
    execute = svc.db.execute
    overlaps = []

    def interleave(sql, params=()):
        result = execute(sql, params)
        if sql.startswith("INSERT INTO retention_batches") and params[1] == aid:
            overlaps.append(params[0])
            if startup:
                retention.recover(svc)
            else:
                handle_retention(second)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(svc.db, "execute", interleave)
        if startup:
            with pytest.raises(StorageError) as failure:
                handle_retention(task)
            assert failure.value.retryable and path.exists() and svc.db.get_message(mid)
        else:
            assert handle_retention(task)["removed"] == 1
    assert len(overlaps) == 1
    if startup:
        assert handle_retention(task)["removed"] == 1
    assert not path.exists() and not svc.db.get_message(mid)
    assert not svc.db.scalar("SELECT COUNT(*) FROM retention_batches")


@pytest.mark.parametrize("mode", ["missing", "full"])
def test_rebuild_recovers_retention_before_touching_index_or_files(services, monkeypatch, mode):
    import json

    from mailarchiver.queue import retention
    svc = services
    aid, mid, path = old_message(svc)
    acc = svc.db.get_account(aid)
    rel = svc.db.get_message(mid)["stored_path"]
    data = path.read_bytes()
    token = "2" * 32
    svc.db.execute("INSERT INTO retention_batches(token,account_id,paths) VALUES(?,?,?)",
                   (token, aid, json.dumps([[mid, rel]])))
    _, staged = retention._paths(svc, aid, token, mid, rel)
    path.rename(staged)
    task = job(svc, aid, JobType.BACKUP)
    monkeypatch.setattr(jobs, "probe_any", lambda *_: {"ok": True})
    rebuild = jobs._rebuild_missing if mode == "missing" else jobs._rebuild_full
    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", read_error)
        with pytest.raises(OSError, match="Смоделирован"):
            rebuild(task, acc)
    assert Path(staged).read_bytes() == data and svc.db.get_message(mid)
    assert svc.db.scalar("SELECT COUNT(*) FROM retention_batches") == 1
    result = rebuild(task, acc)
    if mode == "missing":
        assert result == 0 and path.read_bytes() == data and svc.db.get_message(mid)
    else:
        assert (Path(result["quarantine"]) / rel).read_bytes() == data
    assert not svc.db.scalar("SELECT COUNT(*) FROM retention_batches")
