"""Проверки целостности копий и безопасной работы с IMAP, FTP и журналом SMTP."""

import imaplib
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from imap_fake import ImapWorld
from imapclient.exceptions import IMAPClientError
from test_cases import _raw as case_raw
from test_relink_retention import DatedIMAP, _account, _patch_connection, _raw, _run
from test_server_ops import _trash_box, imap, item, run_job  # noqa: F401
from test_server_ops import mailbox as create_mailbox

from mailarchiver import webmail
from mailarchiver.axigen.common import AxigenSettings
from mailarchiver.axigen.ftp import AxigenFTP, Entry
from mailarchiver.axigen.ftpbackup import FtpBackupEngine, mailbox_coverage, verify_folder
from mailarchiver.axigen.ftprestore import FtpRestoreEngine
from mailarchiver.errors import StorageError, ValidationError
from mailarchiver.imap import client as client_mod
from mailarchiver.imap.restore import RestoreEngine
from mailarchiver.models import AuthType, JobType
from mailarchiver.queue.jobs import JobContext, handle_backup
from mailarchiver.serverops.imap_ops import missing_in_archive


def job(svc, aid, kind, params=None):
    jid = svc.db.enqueue_job(kind, aid, params or {}, 4, 1, "admin")
    return JobContext(svc, jid, kind, aid, params or {})


def test_header_only_is_not_an_email(services, monkeypatch):
    class Short(DatedIMAP):
        def fetch(self, uids, fields):
            data = super().fetch(uids, fields)
            if b"BODY.PEEK[HEADER]" in fields:
                data[1].pop(b"BODY[TEXT]")
            return data

    s = services
    acc = _account(s)
    raw = _raw(1)
    f = Short([((), "/", "INBOX")], messages={"INBOX": {1: raw}})
    f.not_returned = {1}
    f.split_ok = {1}
    _patch_connection(monkeypatch, f)
    first, _ = _run(s, acc)
    assert first.messages_failed == 1 and not first.complete and not s.db.count_messages(acc.id)
    f.not_returned = set()
    second, _ = _run(s, acc)
    row = s.db.query_one("SELECT * FROM messages")
    assert row is not None
    saved = s.store.read_message(acc.id, row["stored_path"])
    assert saved == raw, (
        f"Сохранено {len(saved)} из {len(raw)} байт. Статус {first.status_label}, при повторе новых писем {second.messages_new}"
    )


def test_missing_verification_disconnect(services, monkeypatch):
    class Flaky(DatedIMAP):
        def search(self, criteria):
            if criteria[0] == "UID":
                raise imaplib.IMAP4.abort("socket error: EOF")
            return super().search(criteria)

    s = services
    acc = _account(s)
    f = Flaky([((), "/", "INBOX")], messages={"INBOX": {1: _raw(1)}})
    f.not_returned = {1}
    _patch_connection(monkeypatch, f)
    res, _ = _run(s, acc)
    assert res.status_label == "partial" and not res.complete and res.errors and res.reconnects >= 2, (
        f"Успех после обрыва при проверке UID. Запланировано {res.messages_total}, скопировано {res.messages_new}, ошибок {res.errors}"
    )


def test_rekey_metadata_collision(services, monkeypatch):
    s = services
    acc = _account(s)
    raw = _raw(1)
    f = DatedIMAP([((), "/", "INBOX")], messages={"INBOX": {1: raw}}, uidvalidity=10)
    _patch_connection(monkeypatch, f)
    _run(s, acc)
    f.uidvalidity = 20
    raw2 = raw.replace(b"body 1", b"body 2")
    f.messages = {"INBOX": {2: raw2}}
    second, _ = _run(s, acc)
    row = s.db.query_one("SELECT * FROM messages WHERE uid=2 AND uidvalidity=20")
    assert row and row["sha256"] == sha256(raw2).hexdigest(), (
        f"Новая версия письма с тем же Message-ID, размером и датой не сохранена. Перепривязано {second.messages_relinked}"
    )


def test_change_server_with_equal_uids(services, monkeypatch):
    from mailarchiver.bulk import SetServerAction

    s = services
    acc = _account(s)
    f = DatedIMAP([((), "/", "INBOX")], messages={"INBOX": {1: _raw(1)}}, uidvalidity=1000)
    _patch_connection(monkeypatch, f)
    _run(s, acc)
    action = SetServerAction()
    context = SimpleNamespace(
        db=s.db, data={"host": "next.example.org", "port": 993, "security": acc.security}
    )
    action.apply(context, acc)
    acc = s.db.get_account(acc.id)
    assert acc.host == "next.example.org"
    other = DatedIMAP([((), "/", "INBOX")], messages={"INBOX": {1: _raw(2)}}, uidvalidity=1000)
    _patch_connection(monkeypatch, other)
    result, _ = _run(s, acc)
    digests = {row["sha256"] for row in s.db.query("SELECT sha256 FROM messages")}
    assert result.complete and digests == {sha256(_raw(i)).hexdigest() for i in (1, 2)}, (
        "Новый сервер выдал совпадающие UIDVALIDITY и UID. Новое письмо пропущено при успешном статусе"
    )


def test_known_unreadable_folder_does_not_count_as_complete(services, monkeypatch):
    s = services
    acc = _account(s)
    f = DatedIMAP(
        [((), "/", "INBOX"), ((), "/", "Broken")],
        messages={"INBOX": {1: _raw(1)}, "Broken": {1: _raw(2)}},
        select_errors={"Broken": [IMAPClientError("NO")] * 40},
        status_messages={"Broken": 1},
    )
    _patch_connection(monkeypatch, f)
    statuses = []
    for _ in range(4):
        # Счётчик поломок увеличивается не чаще одного раза за 20 часов.
        s.db.execute("UPDATE folder_problems SET counted_at='2000-01-01T00:00:00+00:00'")
        statuses.append(handle_backup(job(s, acc.id, JobType.BACKUP))["final_status"])
    assert not s.db.complete_backup_at(acc.id), (
        f"Папка с письмом не открывалась ни разу, но копия признана полной. Статусы {statuses}"
    )


def test_incomplete_last_backup_must_not_disable(services, monkeypatch):
    s = services
    acc = _account(s)
    f = DatedIMAP([((), "/", "INBOX")], messages={"INBOX": {1: _raw(1)}})
    f.fetch_fail = {1}
    _patch_connection(monkeypatch, f)
    result = handle_backup(job(s, acc.id, JobType.BACKUP, {"disable_after": True}))
    assert s.db.get_account(acc.id).enabled, (
        f"После провала FETCH единственного письма копирование выключено. Статус {result['final_status']}"
    )


@pytest.fixture()
def mailbox(services, monkeypatch):
    s = services
    acc = _account(s)
    w = ImapWorld()
    w.mailbox(acc.username, "p")
    monkeypatch.setattr(client_mod, "IMAPClient", w.client_class())
    try:
        yield s, acc, w
    finally:
        webmail.shutdown(s)


def corrupted_mailbox(mailbox):
    s, acc, w = mailbox
    raw = _raw(1)
    w.add(acc.username, "INBOX", raw)
    _run(s, acc)
    row = s.db.query_one("SELECT * FROM messages")
    file = Path(s.store.message_path(acc.id, row["stored_path"]))
    assert file.read_bytes() == raw
    file.write_bytes(raw.replace(b"body 1", b"body 2"))
    return row


def test_restore_rejects_corruption(mailbox):
    s, acc, w = mailbox
    corrupted_mailbox(mailbox)
    w.boxes[acc.username]["INBOX"].messages.clear()
    engine = RestoreEngine(s.db, s.store, s.connect_options())
    dry = engine.run(acc, dry_run=True)
    live = engine.run(acc)
    assert dry.errors and live.errors and not w.uids(acc.username, "INBOX"), (
        f"Подмена одного байта EML не выявлена. Проверка {dry.status_label}, восстановление {live.status_label}, "
        f"писем на сервере {len(w.uids(acc.username, 'INBOX'))}"
    )


def test_imap_purge_guard_rejects_corruption(mailbox):
    s, acc, _ = mailbox
    row = corrupted_mailbox(mailbox)
    context = SimpleNamespace(svc=s, db=s.db)
    missing = missing_in_archive(context, acc, row["folder"], row["uidvalidity"], [row["uid"]])
    assert missing, "Проверка перед удалением с IMAP нашла файл, но не обнаружила порчу его содержимого"


def test_restore_mid_collision(mailbox):
    s, acc, w = mailbox
    raw = _raw(1)
    w.add(acc.username, "INBOX", raw)
    w.add(acc.username, "INBOX", raw.replace(b"body 1", b"different body"))
    _run(s, acc)
    w.boxes[acc.username]["INBOX"].messages.clear()
    engine = RestoreEngine(s.db, s.store, s.connect_options())
    dry = engine.run(acc, dry_run=True)
    live = engine.run(acc)
    assert live.restored == dry.restored == 2 and live.skipped == dry.skipped == 0, (
        f"Из двух разных писем с одним Message-ID восстановлено {live.restored}, пропущено {live.skipped}. Прогноз {dry.restored}"
    )
    for preview in (True, False):
        again = engine.run(acc, dry_run=preview)
        assert again.restored == 0 and again.skipped == 2 and not again.errors
    assert len(w.uids(acc.username, "INBOX")) == 2


def test_no_uidplus_selective_delete(mailbox):
    s, acc, w = mailbox
    w.capabilities.discard("UIDPLUS")
    target = w.add(acc.username, "INBOX", _raw(1))
    _run(s, acc)
    # Второй UID появился после копирования и уже помечен другим клиентом.
    other = w.add(acc.username, "INBOX", _raw(2), flags=[b"\\Deleted"])
    mid = s.db.scalar("SELECT id FROM messages WHERE uid=?", (target,))
    with pytest.raises(ValidationError, match="UIDPLUS"):
        webmail.delete(s, acc, [mid], permanent=True)
    assert w.uids(acc.username, "INBOX") == [target, other]
    assert not w.boxes[acc.username]["INBOX"].messages[target].flags
    assert not s.db.get_message(mid)["gone"]


def test_ambiguous_mid_cannot_choose_wrong_uid(mailbox):
    s, acc, w = mailbox
    w.add(acc.username, "INBOX", _raw(1))
    _run(s, acc)
    mid = s.db.scalar("SELECT id FROM messages")
    folder = w.boxes[acc.username]["INBOX"]
    folder.uidvalidity += 1
    folder.messages.clear()
    other = w.add(acc.username, "INBOX", _raw(1).replace(b"body 1", b"not the requested email"))
    w.add(acc.username, "INBOX", _raw(1))
    result = webmail.delete(s, acc, [mid], permanent=True)
    assert result["deleted"] == 1 and w.uids(acc.username, "INBOX") == [other], (
        f"После смены UIDVALIDITY сервер удалил постороннее письмо с тем же Message-ID. {result}"
    )


class MemoryFTP:
    """Одно письмо в одной папке. Все данные существуют только в памяти."""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def close(self):
        pass

    def find_account_dir(self, username, hint):
        return "/box"

    def shown(self, path):
        return path

    def listdir(self, path):
        if path == "/box":
            return [Entry("INBOX", "INBOX", True)]
        assert path == "/box/INBOX"
        return [Entry("1.eml", "1.eml", False, len(_raw(1)))]

    def retr(self, path, limit=0):
        assert path == "/box/INBOX/1.eml"
        return _raw(1)

    def hash_file(self, path):
        return sha256(self.retr(path)).hexdigest()


def test_ftp_purge_guard_rejects_missing_file(services, monkeypatch):
    s = services
    acc = _account(s, auth_type=AuthType.AXIGEN_FTP)
    st = AxigenSettings(host="synthetic.invalid")
    monkeypatch.setattr(AxigenFTP, "open", staticmethod(lambda _st: MemoryFTP()))
    engine = FtpBackupEngine(s.db, s.store, st)
    assert engine.run(acc).messages_new == 1
    row = s.db.query_one("SELECT * FROM messages")
    path = Path(s.store.message_path(acc.id, row["stored_path"]))
    path.rename(path.with_suffix(".offline"))
    result = engine.run(acc)
    ok, _, _ = verify_folder(s, st, acc, "INBOX")
    cov = mailbox_coverage(s, st, acc)
    assert result.messages_new or (not ok and not cov["ok"]), (
        f"Файла в архиве больше нет. Новых писем {result.messages_new}, проверка папки {ok}, полнота ящика {cov['ok']}"
    )


class PackagedMail(MemoryFTP):
    def listdir(self, path):
        if path == "/box":
            return [Entry("INBOX", "INBOX", True)]
        assert path == "/box/INBOX"
        return [Entry("messages.tar", "messages.tar", False, 10240, 1700000000)]

    def iter_tar(self, path, limit):
        assert path == "/box/INBOX/messages.tar"
        yield "1.eml", _raw(1), len(_raw(1)), 1700000000


def storage(s):
    acc = _account(s, auth_type=AuthType.AXIGEN_FTP)
    st = AxigenSettings(host="synthetic.invalid")
    engine = FtpBackupEngine(s.db, s.store, st, client_factory=lambda _: PackagedMail())
    return acc, engine


def test_rebuild_from_unchanged_tar(services):
    s = services
    acc, engine = storage(s)
    assert engine.run(acc).messages_new == 1
    s.store.quarantine_account_files(acc.id)
    s.db.purge_account_index(acc.id)
    res = engine.run(acc)
    assert s.db.count_messages(acc.id) == 1, (
        f"При пересборке прежняя копия помещена в карантин, новая осталась пустой. Статус {res.status_label}"
    )


def test_retry_failed_store_from_unchanged_tar(services, monkeypatch):
    s = services
    acc, engine = storage(s)

    def temporary_error(*args, **kwargs):
        raise OSError("Временная ошибка записи")

    with monkeypatch.context() as m:
        m.setattr(s.store, "store_message", temporary_error)
        first = engine.run(acc)
        assert first.errors == 1
    second = engine.run(acc)
    assert s.db.count_messages(acc.id) == 1, (
        f"Пакет был отмечен обработанным несмотря на ошибку сохранения. Повторный запуск {second.status_label}, сохранено {second.messages_new}"
    )


@pytest.mark.parametrize("empty", [True, False], ids=["empty-eml", "same-size-corruption"])
def test_imap_cleanup_requires_restorable_archive(imap, empty):  # noqa: F811
    """Штатные копия и очистка с IMAP в памяти. Внешних подключений нет."""
    svc = imap.svc
    aid, old, new = _trash_box(imap)
    assert handle_backup(job(svc, aid, JobType.BACKUP))["final_status"] == "success"
    rel = svc.db.scalar("SELECT stored_path FROM messages WHERE account_id=? AND folder='Trash' AND uid=?",
                        (aid, old[0]))
    path = Path(svc.store.message_path(aid, rel))
    original = path.read_bytes()
    path.write_bytes(b"" if empty else original[:-1] + bytes([original[-1] ^ 1]))
    result, _ = run_job(svc, "imap_trash", [f"mb:{aid}"], days=30, folder="")
    left = imap.world.uids("u1@test.ru", "Trash")
    assert old[0] in left or path.read_bytes() == original, (item(result), left, path.stat().st_size)


def test_journal_does_not_merge_different_payloads(services):
    from mailarchiver import journal

    aid = create_mailbox(services, "one@example.test")
    first = case_raw("same-mid", "Hello", to="one@example.test")
    second = case_raw("same-mid", "World", to="one@example.test")
    assert journal.store(services, first)["stored"] == 1
    assert journal.store(services, first)["duplicates"] == 1
    assert services.db.scalar("SELECT COUNT(*) FROM journal_redeliveries") == 1
    result = journal.store(services, second)
    assert services.db.count_messages(aid) == 2, result


@pytest.mark.parametrize("recover", [True, False])
def test_reject_truncated_full_fetch_even_if_second_response_omits_size(services, monkeypatch, recover):
    class Truncated(DatedIMAP):
        attempts = 0

        def fetch(self, uids, fields):
            data = super().fetch(uids, fields)
            if b"BODY.PEEK[]" in fields:
                self.attempts += 1
                if not recover or self.attempts == 1:
                    data[1][b"BODY[]"] = data[1][b"BODY[]"][:-1]
                    data[1].pop(b"RFC822.SIZE")
            return data

    acc = _account(services)
    server = Truncated([((), "/", "INBOX")], messages={"INBOX": {1: _raw(1)}})
    _patch_connection(monkeypatch, server)
    res, _ = _run(services, acc)
    assert server.attempts == 2 and res.complete == recover
    if recover:
        row = services.db.query_one("SELECT * FROM messages")
        assert services.store.read_verified(acc.id, row) == _raw(1)
    else:
        assert res.messages_failed == 1 and not services.db.count_messages(acc.id)


def test_empty_body_is_valid_when_explicit(services, monkeypatch):
    raw = b"From: a@example.org\r\nSubject: Empty\r\n\r\n"
    acc = _account(services)
    server = DatedIMAP([((), "/", "INBOX")], messages={"INBOX": {1: raw}})
    server.not_returned = server.split_ok = {1}
    _patch_connection(monkeypatch, server)
    res, _ = _run(services, acc)
    assert res.complete and res.messages_new == 1
    assert services.store.read_verified(acc.id, services.db.query_one("SELECT * FROM messages")) == raw


@pytest.mark.parametrize("change", ["api", "import"])
def test_source_change_clears_retired_uids_preserves_history_and_blocks_stale_batch(services, monkeypatch, change):
    db = services.db
    acc = _account(services)
    server = DatedIMAP([((), "/", "INBOX")], messages={"INBOX": {1: _raw(1)}}, uidvalidity=100)
    _patch_connection(monkeypatch, server)
    assert _run(services, acc)[0].complete
    db.note_complete_backup(acc.id)
    db.retire_uids(acc.id, "INBOX", 100, [2])
    if change == "api":
        other = db.get_account(acc.id)
        other.port = 999
        db.update_account(other)
    else:
        db.execute("UPDATE accounts SET host='other.example.org' WHERE id=?", (acc.id,))
    server.messages = {"INBOX": {1: _raw(2), 2: _raw(3)}}
    new = db.get_account(acc.id)
    assert _run(services, new)[0].messages_new == 2
    assert not db.complete_backup_at(acc.id)  # запуск напрямую, без отметки задания
    assert not db.count_retired(acc.id)
    old = db.query_one("SELECT * FROM messages WHERE uidvalidity < 0")
    assert old["gone"] and -old["uidvalidity"] % 2**32 == 100
    assert services.store.read_verified(acc.id, old) == _raw(1)
    with pytest.raises(ValidationError):
        db.add_message_index_batch([(acc.id, "INBOX", 100, 3, "", 1, "", "", "old", "bad", "", "", 0)],
                                   source_account=acc)
    assert db.existing_uids(acc.id, "INBOX", 100) == {1, 2}


def test_size_skip_is_incomplete_and_cannot_disable_mailbox(services, monkeypatch):
    acc = _account(services)
    services.set_rt("backup", "skip_larger_than_mb", 1)
    server = DatedIMAP([((), "/", "INBOX")], messages={"INBOX": {1: _raw(1) + bytes(1024 * 1024)}})
    _patch_connection(monkeypatch, server)
    res = handle_backup(job(services, acc.id, JobType.BACKUP, {"disable_after": True}))
    assert res["messages_skipped"] == 1 and not res["complete"] and res["folders_read"] == 1
    assert services.db.get_account(acc.id).enabled and not services.db.complete_backup_at(acc.id)


def test_webmail_rejects_multiple_exact_copies_after_uid_change(mailbox):
    svc, acc, world = mailbox
    world.add(acc.username, "INBOX", _raw(1))
    _run(svc, acc)
    mid = svc.db.scalar("SELECT id FROM messages")
    folder = world.boxes[acc.username]["INBOX"]
    folder.uidvalidity += 1
    world.add(acc.username, "INBOX", _raw(1))
    with pytest.raises(ValidationError, match="несколько"):
        webmail.delete(svc, acc, [mid], permanent=True)
    assert len(folder.messages) == 2 and not any(m.flags for m in folder.messages.values())
    assert not svc.db.get_message(mid)["gone"]


def test_purge_rechecks_source_bytes_even_if_uid_is_reused(imap):  # noqa: F811
    svc = imap.svc
    aid, old, new = _trash_box(imap)
    assert handle_backup(job(svc, aid, JobType.BACKUP))["complete"]
    server = imap.world.boxes["u1@test.ru"]["Trash"].messages
    server[old[0]].raw = server[old[0]].raw[:-1] + b"X"
    result, _ = run_job(svc, "imap_trash", [f"mb:{aid}"], days=30, folder="")
    assert item(result)["status"] == "skipped" and sorted(server) == old + [new]


def test_purge_rechecks_retention_after_integrity_check(imap, monkeypatch):  # noqa: F811
    svc = imap.svc
    aid, old, new = _trash_box(imap)
    verify = svc.store.verify_message

    def shorten_retention(account_id, row):
        verify(account_id, row)
        svc.db.set_account_retention(account_id, 3)

    monkeypatch.setattr(svc.store, "verify_message", shorten_retention)
    result, _ = run_job(svc, "imap_purge", [f"mb:{aid}"], days=30, folders="Trash")
    assert item(result)["status"] == "skipped"
    assert imap.world.uids("u1@test.ru", "Trash") == old + [new]


def test_tar_partial_rebuild_and_size_skips_are_retried(services, monkeypatch):
    acc, engine = storage(services)
    actual = PackagedMail.iter_tar
    with monkeypatch.context() as m:
        m.setattr(PackagedMail, "iter_tar", lambda *a: [("1.eml", None, 10, 1700000000)])
        assert engine.run(acc).messages_skipped == 1
    assert PackagedMail.iter_tar is actual and engine.run(acc).messages_new == 1
    services.db.execute("DELETE FROM messages WHERE account_id=?", (acc.id,))
    assert engine.run(acc).messages_new == 1
    assert engine.run(acc).messages_new == 0


def test_ftp_purge_and_restore_compare_bytes_even_for_same_name_and_size(services, monkeypatch):
    acc = _account(services, auth_type=AuthType.AXIGEN_FTP)
    st = AxigenSettings(host="synthetic.invalid")

    class Mutable(MemoryFTP):
        def __init__(self):
            self.files = {"1.eml": _raw(1)}

        def listdir(self, path):
            if path == "/box":
                return super().listdir(path)
            return [Entry(n, n, False, len(raw)) for n, raw in self.files.items()]

        def retr(self, path, limit=0):
            return self.files[Path(path).name]

        def stor(self, path, raw):
            self.files[Path(path).name] = raw

    ftp = Mutable()
    monkeypatch.setattr(AxigenFTP, "open", staticmethod(lambda _: ftp))
    engine = FtpBackupEngine(services.db, services.store, st)
    assert engine.run(acc).messages_new == 1
    assert verify_folder(services, st, acc, "INBOX")[0]
    ftp.files["1.eml"] = _raw(1).replace(b"body 1", b"body 2")
    assert not verify_folder(services, st, acc, "INBOX")[0]
    assert not mailbox_coverage(services, st, acc)["ok"]
    restore = FtpRestoreEngine(services.db, services.store, st)
    assert restore.run(acc, target_mode="original", dry_run=True).restored == 1
    assert len(ftp.files) == 1
    assert restore.run(acc, target_mode="original").restored == 1
    assert len(ftp.files) == 2 and _raw(1) in ftp.files.values()
    again = restore.run(acc, target_mode="original")
    assert again.skipped == 1 and not again.errors
    row = services.db.query_one("SELECT * FROM messages")
    Path(services.store.message_path(acc.id, row["stored_path"])).write_bytes(ftp.files["1.eml"])
    for dry_run in (True, False):
        assert restore.run(acc, target_mode="original", dry_run=dry_run).errors == 1
    assert len(ftp.files) == 2


def test_verified_reader_checks_decrypted_plaintext_and_rejects_invalid_metadata(services):
    from mailarchiver.storage.crypto import StorageCipher

    acc = _account(services)
    services.store.cipher = StorageCipher(bytes(range(32)))
    services.store.compress = services.store.encrypt = True
    path, digest, size = services.store.store_message(acc.id, "INBOX", "/", 1, _raw(1))
    row = {"stored_path": path, "sha256": digest, "size": size}
    assert path.endswith(".gz.enc")
    assert services.store.read_verified(acc.id, row) == _raw(1)
    services.store.verify_message(acc.id, row)
    for invalid in ({"sha256": ""}, {"size": None}, {"sha256": "b" * 64}, {"size": size + 1}):
        for verify in (services.store.verify_message, services.store.read_verified):
            with pytest.raises(StorageError):
                verify(acc.id, {**row, **invalid})
