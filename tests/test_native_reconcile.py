"""Сверка на реальном индексе с имитатором IMAP. Ни один тест не открывает сеть."""
import json
from pathlib import Path

import pytest
from imapclient.exceptions import IMAPClientError
from test_imap_folders import FakeIMAP, _patch_connection
from test_quarantine import _acc, _put, _raw

from mailarchiver.errors import ValidationError
from mailarchiver.native import acl
from mailarchiver.native.__main__ import main
from mailarchiver.native.reconcile import reconcile


@pytest.fixture
def live(services, monkeypatch):
    svc = services
    aid = _acc(svc, folder_exclude=["Junk"])
    data = {uid: _raw(f"Письмо {uid}") for uid in range(1, 6)}
    for uid, raw in data.items():
        _put(svc, aid, "INBOX", uid, raw)
    svc.db.upsert_folder_state(aid, "INBOX", 100, 5, 5)
    fake = FakeIMAP([((), "/", "INBOX"), ((), "/", "Junk")], {"INBOX": data, "Junk": {2: b"skip"}}, uidvalidity=100)
    saved = fake.select_folder

    def readonly(folder, readonly=False):
        assert readonly and folder != "Junk"
        return saved(folder)

    fake.select_folder = readonly
    monkeypatch.setattr(acl, "ImapConnection", _patch_connection(monkeypatch, fake))
    return svc, aid, fake, data


def test_full_comparison_never_authorizes_cleanup(live):
    svc, aid, fake, data = live
    result = reconcile(svc, aid, verify_server=True)
    assert result["ok"] and not result["alerts"] and result["verify_files"]
    assert result["totals"]["server"] == result["totals"]["indexed"] == 5
    assert result["excluded"] == ["Junk"] and not svc.db.get_meta(f"imap-reconcile-v1:{aid}")
    data[6] = _raw("новое")
    data[7] = _raw("старое")
    data[1] = _raw("другой сервер")
    svc.db.retire_uids(aid, "INBOX", 100, [7])
    stored = svc.db.query_one("SELECT stored_path FROM messages WHERE account_id=? AND uid=2", (aid,))
    Path(svc.store.message_path(aid, stored["stored_path"])).unlink()
    result = reconcile(svc, aid, verify_server=True, save_baseline=True)
    assert not result["ok"] and not result["complete"] and not result["baseline_saved"]
    detail = result["folders"][0]
    assert detail["retired"] == 1 and detail["missing_sample"] == [6]
    assert detail["different_sample"] == [1] and detail["corrupt_sample"] == [2]
    assert not svc.db.get_meta(f"backup_complete_v2_at:{aid}")
    assert svc.db.count_messages(aid) == 5


def test_signed_baseline_detects_mass_changes_even_after_fresh_backup(live):
    svc, aid, fake, data = live
    before = reconcile(svc, aid, threshold=40, save_baseline=True)
    assert before["ok"] and before["baseline_saved"]
    data.pop(5)
    svc.db.execute("UPDATE messages SET gone=1 WHERE account_id=? AND uid=5", (aid,))
    first = reconcile(svc, aid)
    assert first["threshold_percent"] == 40 and first["ok"] and first["totals"]["removed"] == 1
    data.pop(4)
    svc.db.execute("UPDATE messages SET gone=1 WHERE account_id=? AND uid=4", (aid,))
    actual = reconcile(svc, aid)
    assert actual["mass_change"] and actual["alerts"] == ["INBOX"] and actual["complete"] and not actual["ok"]
    assert actual["totals"]["before"] == 5 and actual["totals"]["removed"] == 2
    assert actual["totals"]["archive_only"] == 0
    assert reconcile(svc, aid, save_baseline=True)["baseline_saved"]
    assert reconcile(svc, aid)["ok"]
    key = f"imap-reconcile-v1:{aid}"
    saved = json.loads(svc.db.get_meta(key))
    saved["data"]["threshold"] = 100
    svc.db.set_meta(key, json.dumps(saved))
    with pytest.raises(ValidationError, match="подпись"):
        reconcile(svc, aid)


def test_uidvalidity_never_treats_old_copy_as_matching(live):
    svc, aid, fake, data = live
    reconcile(svc, aid, save_baseline=True)
    fake.uidvalidity = 200
    reset = reconcile(svc, aid, save_baseline=True)
    assert reset["folders"][0]["reset"] and not reset["complete"] and not reset["baseline_saved"]
    assert reset["totals"]["missing"] == reset["totals"]["archive_only"] == 5
    svc.db.execute("UPDATE messages SET uidvalidity=200 WHERE account_id=?", (aid,))
    svc.db.upsert_folder_state(aid, "INBOX", 200, 5, 5)
    new = reconcile(svc, aid, save_baseline=True)
    assert new["folders"][0]["reset"] and new["complete"] and new["baseline_saved"]
    assert reconcile(svc, aid)["ok"]


def test_empty_missing_and_unreadable_folders(live):
    svc, aid, fake, data = live
    fake.folders.append(((), "/", "Archive"))
    assert reconcile(svc, aid, save_baseline=True)["ok"]
    fake.folders.pop()
    absent = reconcile(svc, aid)
    assert absent["alerts"] == ["Archive"] and absent["folders"][0]["absent"]
    fake.select_errors = {"INBOX": [IMAPClientError("private server message")]}
    failed = reconcile(svc, aid, save_baseline=True)
    assert not failed["complete"] and not failed["baseline_saved"]
    assert failed["unreadable"] == [{"folder": "INBOX", "error": "IMAPClientError"}]
    assert "private" not in str(failed)
    fake.search = lambda *args: [1, 2, 3, 4, 4]
    assert not reconcile(svc, aid)["complete"]


def test_abort_on_account_change_and_bad_threshold(live):
    svc, aid, fake, data = live
    with pytest.raises(ValidationError):
        reconcile(svc, aid, threshold=0)
    old = fake.search

    def switch(criteria):
        svc.db.execute("UPDATE accounts SET username='other' WHERE id=?", (aid,))
        return old(criteria)

    fake.search = switch
    with pytest.raises(ValidationError, match="Источник"):
        reconcile(svc, aid, save_baseline=True)
    assert not svc.db.get_meta(f"imap-reconcile-v1:{aid}")


def test_reconcile_cli_alert_exit_code(live, capsys):
    svc, aid, fake, data = live
    args = ["--account", str(aid), "reconcile", "imap", "--verify-server"]
    assert main(args + ["--save-baseline", "--threshold", "20"]) == 0
    assert json.loads(capsys.readouterr().out)["baseline_saved"]
    data.pop(1)
    assert main(args) == 2
    row = json.loads(capsys.readouterr().out)
    assert row["mass_change"] and row["account"] == aid
