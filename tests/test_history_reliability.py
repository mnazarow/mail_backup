"""Изоляция подписей, ротация и аварийное возобновление настоящих файлов."""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mailarchiver import cases, recovery
from mailarchiver.errors import StorageError, ValidationError
from mailarchiver.replica import history, history_gfs, history_restore
from test_history import RAW, _multipart, account, mail, remove
from test_recovery_center import job, sample
from test_replies import _admin


def _corrupt(root, point):
    path = next(root.rglob(point + ".json"))
    path.chmod(0o600)
    path.write_text('{"info":{}}')


def _gfs(svc, root, aid, plan):
    return history_gfs.prune(svc, root, aid, dry_run=False, expected_plan=plan["plan_hash"])


def test_damaged_receipt_keeps_others_available(client, tmp_path):
    svc = client.app.state.services
    roots, aid, key, _ = sample(svc, tmp_path)
    root = roots[0]
    first, bad, latest = (history.capture(svc, root, aid) for _ in range(3))
    _corrupt(root, bad["point"])
    assert history.list_points(svc, root, aid) == [latest, {"point": bad["point"], "damaged": True}, first]
    assert history.browse(svc, root, aid, first["created_at"])["point"] == first["point"]
    assert history.browse(svc, root, aid, latest["created_at"])["point"] == latest["point"]
    with pytest.raises(StorageError):
        history.browse(svc, root, aid, bad["created_at"])
    with pytest.raises(StorageError):
        history.browse(svc, root, aid, bad["point"])
    with pytest.raises(StorageError):
        history_gfs.prune(svc, root, aid)
    _admin(client)
    url = f"/api/recovery/{aid}"
    catalog = client.get(url + "/points", params={"store": key}).json()
    assert catalog["damaged"] == [bad["point"]]
    assert [i["point"] for i in catalog["items"]] == [latest["point"], first["point"]]
    assert all(i["current_source"] for i in catalog["items"])
    assert client.post(url+"/preview", json={"store": key, "point": bad["point"]}).status_code == 400
    _corrupt(root, latest["point"])
    svc.cfg.data["history"]["heal_live"] = True
    # В TestClient запущена настоящая очередь. У задания должен быть ровно один исполнитель.
    jid = recovery.enqueue(svc, aid, "capture", {"stores": [key]}, "adm")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        result = client.get(f"/api/jobs/{jid}").json()
        if result["status"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    assert result["status"] == "partial" and len(result["result"]["points"]) == 1


def test_trial_evidence_changes_with_source(services, tmp_path):
    svc = services
    _, aid, key, _ = sample(svc, tmp_path)

    def evidence():
        return recovery.health(svc)["accounts"][0]["versions"][key]

    svc.cfg.data["history"]["trial_after"] = True
    first = recovery.run_job(job(svc, aid, "capture", stores=[key]))["points"][0]["point"]
    assert evidence()["trial"]["point"] == first
    svc.db.execute("UPDATE accounts SET host='other.invalid' WHERE id=?", (aid,))
    assert evidence()["trial"] is None and not evidence()["last_capture"]
    # Старое учение всё ещё можно воспроизвести, но оно не доказывает исправность нового ящика.
    recovery.run_job(job(svc, aid, "trial", store=key, point=first))
    assert not evidence()["trial"]
    svc.db.set_meta(f"history_trial_{key}_{aid}", "null")
    svc.db.set_meta(f"history_capture_{key}_{aid}", "2026-01-01T00:00:00Z")
    assert not evidence()["trial"] and not evidence()["last_capture"]


def test_gfs_periods_group_by_source_utc():
    times = ["2024-01-01T11:59", "2024-01-01T01:00", "2023-12-30T12:00", "2023-12-29T12:00",
             "2023-11-01T11:00", "2022-12-31T12:00"]
    rows = [{"point": i, "source": "one", "created_at": stamp + ":00+00:00"} for i, stamp in enumerate(times)]
    rows.append(dict(rows[-1], source="old", point=6))
    assert history_gfs._expire(rows, (1, 0, 0, 0)) == [1, 2, 3, 4, 5]
    assert history_gfs._expire(rows, (3, 0, 0, 0)) == [1, 4, 5]
    assert history_gfs._expire(rows, (0, 2, 3, 3)) == [1, 3]
    with pytest.raises(StorageError):
        history_gfs._expire([dict(rows[0], created_at="2999-01-01T00:00:00+00:00")], (1, 2, 3, 4))


def test_gfs_reclaims_only_unreferenced_objects_across_mailboxes(services, tmp_path):
    svc = services
    roots, aid, _, _ = sample(svc, tmp_path)
    root = roots[0]
    other = account(svc, "second")
    body = base64.encodebytes(bytes(range(256))*64).rstrip(b"\n")
    old = mail(svc, aid, 1, _multipart(b"first", body, b"\n"))
    shared = mail(svc, aid, 2, RAW)
    mail(svc, other, 1, _multipart(b"other", body, b"\n"))
    mail(svc, other, 2, RAW)
    old_point = history.capture(svc, root, aid)
    other_point = history.capture(svc, root, other)
    remove(svc, old)
    remove(svc, shared)
    kept = history.capture(svc, root, aid)
    original = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    preview = history_gfs.prune(svc, root, aid)
    assert preview["expired"] == [old_point["point"]] and preview["objects"] > 1
    assert preview["dry_run"] and preview["deleted"] == 0
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == original
    for plan in ("", "not a digest", "я"):
        with pytest.raises(ValidationError):
            _gfs(svc, root, aid, {"plan_hash": plan})
    with history.store_lock(root), pytest.raises(StorageError):
        _gfs(svc, root, aid, preview)
    assert _gfs(svc, root, aid, preview)["deleted"] == 1
    assert history.list_points(svc, root, aid) == [kept]
    assert history.verify(svc, root, other, other_point["point"])["ok"]
    assert history.verify(svc, root, aid, kept["point"])["ok"]
    assert sum(not path.exists() for path in original) == preview["objects"] + 2
    assert history_gfs.prune(svc, root, aid)["expired"] == []


@pytest.mark.parametrize("mode", ["manual", "case", "late", "signature", "file", "new"])
def test_gfs_abstains_if_hold_or_state_changes(services, tmp_path, mode, monkeypatch):
    svc = services
    roots, aid, _, _ = sample(svc, tmp_path)
    root = roots[0]
    first, second = (history.capture(svc, root, aid) for _ in range(2))
    preview = history_gfs.prune(svc, root, aid)
    if mode == "manual":
        svc.db.set_account_hold(aid, "9999-12-31")
    elif mode == "case":
        cases.create_case(svc, "admin", name="Дело", hold_scope="matching", account_ids=[aid])
    elif mode == "late":
        original = history_gfs._confirm

        def place_hold(*args):
            original(*args)
            svc.db.set_account_hold(aid, "9999-12-31")

        monkeypatch.setattr(history_gfs, "_confirm", place_hold)
    elif mode == "signature":
        _corrupt(root, first["point"])
    elif mode == "file":
        file = next(root.rglob("*.gz.enc"))
        file.chmod(0o600)
        file.write_bytes(b"bad")
    else:
        history.capture(svc, root, aid)
    with pytest.raises((ValidationError, StorageError)):
        _gfs(svc, root, aid, preview)
    assert all(next(root.rglob(p["point"] + ".json")).is_file() for p in (first, second))


def test_gfs_cli(svc_local, tmp_path, capsys):
    svc = svc_local
    roots, aid, _, _ = sample(svc, tmp_path)
    history.capture(svc, roots[0], aid)
    history.capture(svc, roots[0], aid)
    parser = argparse.ArgumentParser()
    parser.set_defaults(config=str(tmp_path / "isolated.yaml"))
    history.add_cli(parser.add_subparsers(dest="command"))

    def invoke(*opts):
        args = parser.parse_args(["history", "prune", "--account", str(aid), "--root", str(roots[0]), *opts])
        assert args.func(args) == 0
        return json.loads(capsys.readouterr().out)

    with pytest.raises(ValidationError):
        invoke("--monthly", "-1")
    preview = invoke()
    assert len(preview["expired"]) == 1
    assert invoke("--apply", "--expected-plan", preview["plan_hash"])["deleted"] == 1


@pytest.fixture
def svc_local(monkeypatch, tmp_path):
    # Дочерний процесс читает ту же локальную базу, без доступа к фактическим настройкам.
    from mailarchiver.config import load_config
    from mailarchiver.service import Services
    for key in ("MA_TEST_PG", "MAILARCHIVER_DATABASE_URL", "MAILARCHIVER_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path/"data"
    root.mkdir()
    monkeypatch.setenv("MAILARCHIVER_DATA", str(root))
    config = tmp_path/"isolated.yaml"
    config.write_text("{}\n", encoding="utf-8")
    svc = Services(load_config(str(config)))
    svc.setup()
    try:
        yield svc
    finally:
        svc.db.close_all()


_CRASH = r"""
import os,sys
from mailarchiver.config import load_config
from mailarchiver.service import Services
from mailarchiver.replica import history, history_restore
cfg,src,target,root,point,mode=sys.argv[1:]
svc=Services(load_config(cfg))
svc.setup()
publish=history_restore._Staging.publish
def halt(self, *args):
    if mode=='staged':
        os._exit(75)
    publish(self, *args)
    os._exit(75)
def cancel():
    if mode=='linked' and list(svc.store.iter_messages(int(target))):
        os._exit(75)
    return False
history_restore._Staging.publish=halt
history.restore(svc, root, int(src), point, target_id=int(target), dry_run=False, cancelled=cancel)
"""


@pytest.mark.parametrize("phase", ["staged", "linked", "committed"])
def test_restore_survives_sudden_process_loss(svc_local, tmp_path, phase):
    svc = svc_local
    roots, aid, _, _ = sample(svc, tmp_path)
    target = account(svc, "recipient")
    mail(svc, aid, 1, RAW)
    point = history.capture(svc, roots[0], aid)["point"]
    svc.db.close_all()
    args = [sys.executable, "-B", "-c", _CRASH, str(tmp_path/"isolated.yaml"), str(aid), str(target),
            str(roots[0]), point, phase]
    assert subprocess.run(args, timeout=60, cwd=Path(__file__).resolve().parents[1]).returncode == 75
    assert svc.db.count_messages(target) == (2 if phase == "committed" else 0)
    journal = next(Path(svc.store.mail_root).rglob("journal.sqlite"))
    assert b"Sensitive subject" not in journal.read_bytes()
    result = history.restore(svc, roots[0], aid, point, target_id=target, dry_run=False)
    if phase == "committed":
        assert result["skipped"] == 2
    else:
        assert result["resumed"] == result["restored"] == 2
    assert not journal.exists()
    assert len(list(svc.store.iter_messages(target))) == svc.db.count_messages(target) == 2
    for row in svc.db.messages_after_id(target):
        svc.store.verify_message(target, row)


def test_no_links_on_late_write_error(services, tmp_path, monkeypatch):
    svc = services
    roots, aid, _, _ = sample(svc, tmp_path)
    target = account(svc, "destination")
    point = history.capture(svc, roots[0], aid)["point"]
    monkeypatch.setattr(history_restore, "_INSERT", history_restore._INSERT.replace("INTO messages", "INTO no_such_table"))
    with pytest.raises(Exception, match="no_such_table"):
        history.restore(svc, roots[0], aid, point, target_id=target, dry_run=False)
    assert not list(svc.store.iter_messages(target))
    assert not svc.db.count_messages(target)


def test_restore_never_follows_work_area_symlink(services, tmp_path):
    svc = services
    roots, aid, _, _ = sample(svc, tmp_path)
    point = history.capture(svc, roots[0], aid)["point"]
    os.symlink(roots[1], Path(svc.store.mail_root)/".history-restore")
    with pytest.raises(StorageError, match="ссыл"):
        history.restore(svc, roots[0], aid, point, dry_run=False)
    assert not list(roots[1].iterdir())


def test_trials_are_bound_to_the_exact_point_and_signed(services, tmp_path):
    svc = services
    roots, aid, key, _ = sample(svc, tmp_path)
    first = recovery.run_job(job(svc, aid, "capture", stores=[key]))["points"][0]["point"]
    recovery.run_job(job(svc, aid, "trial", point=first, store=key))
    second = recovery.run_job(job(svc, aid, "capture", stores=[key]))["points"][0]["point"]
    assert recovery.health(svc)["accounts"][0]["versions"][key]["trial"] is None

    def catalog():
        return recovery.catalog(svc, roots[0], aid, key)["items"]

    latest, older = catalog()
    assert latest["trial"] is None and older["trial"]["point"] == first
    proof = f"history_proof:{key}:{aid}:"
    svc.db.set_meta(proof + second, svc.db.get_meta(proof + first))
    assert catalog()[0]["trial"] is None
    recovery.run_job(job(svc, aid, "trial", point=second, store=key))
    assert [entry["trial"]["point"] for entry in catalog()] == [second, first]
    record = json.loads(svc.db.get_meta(proof + second))
    record["test"]["verified"] += 1
    svc.db.set_meta(proof + second, json.dumps(record))
    assert not catalog()[0]["trial"]
    plan = history_gfs.prune(svc, roots[0], aid)
    assert _gfs(svc, roots[0], aid, plan)["deleted"] == 1
    assert not svc.db.get_meta(proof + first)


def test_cold_scheduler_without_local_history(services, tmp_path):
    from mailarchiver.models import JobStatus, JobType
    from mailarchiver.native import Archive
    from mailarchiver.queue.jobs import JobContext
    from mailarchiver.replica import cold, runner
    from test_replica import _use_dir

    svc = services
    dest = tmp_path / "offsite"
    dest.mkdir()
    _use_dir(svc, str(dest), enabled=True)
    runner.prepare_target(svc)
    svc.cfg.data["history"].update(roots=[], cold_cron="0 6 * * 0")
    assert not recovery.schedule_cold(svc)
    aid = account(svc, "gmail")
    archive = Archive(svc, aid, "gmail")
    snapshot = archive.publish("mailbox", {"letter": archive.put(RAW)}, {}, None)
    jid = recovery.schedule_cold(svc)
    args = json.loads(svc.db.get_job(jid)["params"])
    assert args["stores"] == ["native"]
    result = recovery.run_cold(JobContext(svc, jid, JobType.COLD, None, args))
    assert result["final_status"] == JobStatus.SUCCESS and cold.snapshots(svc, "native")
    evidence = json.loads(svc.db.get_meta("history_cold_native"))
    assert evidence["accounts"][f"{aid}:gmail"]["point"] == snapshot["snapshot"]
    svc.db.finish_job(jid, JobStatus.SUCCESS)
    (Path(svc.cfg.data_dir) / "native").rename(tmp_path / "offline")
    jid = recovery.schedule_cold(svc)
    args = json.loads(svc.db.get_job(jid)["params"])
    with pytest.raises(StorageError, match="Не удалось"):
        recovery.run_cold(JobContext(svc, jid, JobType.COLD, None, args))
    assert json.loads(svc.db.get_meta("history_cold_native")) == evidence


def test_restore_enospc_and_retry(services, tmp_path, monkeypatch):
    from mailarchiver.errors import DiskSpaceError
    from mailarchiver.storage.maildir_store import MaildirStore

    svc = services
    roots, aid, _, _ = sample(svc, tmp_path)
    mail(svc, aid, 1)
    target = account(svc, "recipient")
    point = history.capture(svc, roots[0], aid)["point"]
    calls = 0

    def no_space(_):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise DiskSpaceError("Недостаточно места")

    with monkeypatch.context() as m:
        m.setattr(MaildirStore, "_check_space", no_space)
        with pytest.raises(DiskSpaceError):
            history.restore(svc, roots[0], aid, point, target_id=target, dry_run=False)
    assert not list(svc.store.iter_messages(target)) and not svc.db.count_messages(target)
    assert not list(Path(svc.store.mail_root).rglob("journal.sqlite"))
    assert history.restore(svc, roots[0], aid, point, target_id=target, dry_run=False)["restored"] == 2


def test_index_load_size_guard(tmp_path, monkeypatch):
    from scripts.qa import archive_load
    from types import SimpleNamespace

    count = 100_000_000
    minimum = 1024**3 + count * 1024
    monkeypatch.setattr(archive_load.shutil, "disk_usage", lambda _: SimpleNamespace(free=minimum - 1))
    assert archive_load.space_check(tmp_path, count)["enough"] is False
    assert archive_load.space_check(tmp_path, count // 2)["enough"] is True
    with pytest.raises(RuntimeError, match="байт"):
        archive_load.benchmark(tmp_path, count, 0)
    assert not list(tmp_path.iterdir())


def test_restore_does_not_clear_unknown_working_directory(services, tmp_path):
    svc = services
    roots, aid, _, _ = sample(svc, tmp_path)
    target = account(svc, "target")
    point = history.capture(svc, roots[0], aid)["point"]
    path = Path(svc.store.mail_root) / ".history-restore" / str(target) / "pending"
    path.mkdir(parents=True)
    private = path / "other"
    private.write_text("preserve")
    with pytest.raises(StorageError, match="метка"):
        history.restore(svc, roots[0], aid, point, target_id=target, dry_run=False)
    assert private.read_text() == "preserve" and not svc.db.count_messages(target)


def test_resume_rejects_corrupted_journal(svc_local, tmp_path):
    import sqlite3
    from contextlib import closing

    svc = svc_local
    roots, aid, _, _ = sample(svc, tmp_path)
    target = account(svc, "recipient")
    point = history.capture(svc, roots[0], aid)["point"]
    svc.db.close_all()
    args = [sys.executable, "-B", "-c", _CRASH, str(tmp_path/"isolated.yaml"), str(aid), str(target),
            str(roots[0]), point, "staged"]
    assert subprocess.run(args, timeout=60, cwd=Path(__file__).resolve().parents[1]).returncode == 75
    journal = next(Path(svc.store.mail_root).rglob("journal.sqlite"))
    with closing(sqlite3.connect(journal)) as db:
        db.execute("UPDATE buffer SET item=?", (b"tampered",))
        db.commit()
    with pytest.raises(StorageError, match="журнала"):
        history.restore(svc, roots[0], aid, point, target_id=target, dry_run=False)
    assert not list(svc.store.iter_messages(target)) and not svc.db.count_messages(target)
    assert history.restore(svc, roots[0], aid, point, target_id=target, dry_run=False)["restored"] == 1


def test_gfs_rejects_hardlink_before_deleting_receipts(services, tmp_path):
    svc = services
    roots, aid, _, _ = sample(svc, tmp_path)
    root = roots[0]
    old, latest = (history.capture(svc, root, aid) for _ in range(2))
    os.link(next(root.rglob(old["point"] + ".idx")), tmp_path / "shared-index")
    plan = history_gfs.prune(svc, root, aid)
    with pytest.raises(StorageError, match="ссыл"):
        _gfs(svc, root, aid, plan)
    assert [latest, old] == history.list_points(svc, root, aid)
