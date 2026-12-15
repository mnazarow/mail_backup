"""Защита версии от ошибочного удаления и откат незавершённой публикации."""
import os

import pytest

from mailarchiver import cases
from mailarchiver.errors import StorageError, ValidationError
from mailarchiver.replica import cold, history, history_gfs, history_restore
from test_history import RAW, account
from test_recovery_center import sample


@pytest.fixture
def archive(services, tmp_path):
    roots, aid, _, _ = sample(services, tmp_path)
    first = history.capture(services, roots[0], aid)
    return services, roots[0], aid, first


def test_gfs_empty_plan_unknown_store_and_holds(archive, tmp_path):
    svc, root, aid, first = archive
    other = tmp_path / "unknown"
    other.mkdir()
    with pytest.raises(StorageError, match="подтверждённом"):
        history_gfs.prune(svc, other, aid)
    with pytest.raises(ValidationError, match="нет версий"):
        history_gfs.prune(svc, root, account(svc, "another"))
    plan = history_gfs.prune(svc, root, aid)
    assert not plan["expired"]
    result = history_gfs.prune(svc, root, aid, dry_run=False, expected_plan=plan["plan_hash"])
    assert result["deleted"] == 0 and not result["dry_run"]

    svc.db.execute("UPDATE accounts SET hold_until='bad-date' WHERE id=?", (aid,))
    with pytest.raises(ValidationError, match="наложено удержание"):
        history_gfs.prune(svc, root, aid)
    svc.db.execute("UPDATE accounts SET hold_until='' WHERE id=?", (aid,))
    cases.create_case(svc, "admin", name="Дело", query="nomatch", hold_scope="matching", account_ids=[aid])
    # Сбой записи срока в карточке ящика не отменяет самостоятельное удержание дела.
    svc.db.execute("UPDATE accounts SET hold_until='' WHERE id=?", (aid,))
    with pytest.raises(ValidationError, match="Открыто дело"):
        history_gfs.prune(svc, root, aid)
    assert history.list_points(svc, root, aid) == [first]


@pytest.mark.parametrize(("change", "reason"), [
    ("vault", "каталог хранилища"),
    ("file", "состав файлов"),
    ("source", "Источник или хранилище"),
    ("link", "Файл изменился"),
    ("inventory", "точный состав"),
])
def test_gfs_rechecks_before_deleting(archive, tmp_path, monkeypatch, change, reason):
    svc, root, aid, first = archive
    last = history.capture(svc, root, aid)
    preview = history_gfs.prune(svc, root, aid)
    assert preview["expired"] == [first["point"]]
    receipt = next(root.rglob(first["point"] + ".json"))
    if change == "inventory":
        inventory = cold._inventory

        def omit_kept(*args, **kwargs):
            result = inventory(*args, **kwargs)
            if kwargs.get("exclude"):
                result[1].pop(f"points/{aid}/{last['point']}.json")
            return result

        monkeypatch.setattr(cold, "_inventory", omit_kept)
    elif change in ("vault", "file"):
        confirm = history_gfs._confirm

        def change_before_confirmation(service, store, vault, files):
            if change == "vault":
                vault = tmp_path / "replaced"
            else:
                stamp = receipt.stat().st_mtime_ns
                os.utime(receipt, ns=(stamp, stamp - 1_000_000_000))
            confirm(service, store, vault, files)

        monkeypatch.setattr(history_gfs, "_confirm", change_before_confirmation)
    else:
        audit = svc.db.add_audit

        def change_after_confirmation(actor, action, detail):
            audit(actor, action, detail)
            if action == "history_prune_start":
                if change == "source":
                    svc.db.execute("UPDATE accounts SET host='other.invalid' WHERE id=?", (aid,))
                else:
                    os.link(receipt, tmp_path / "late-link")

        monkeypatch.setattr(svc.db, "add_audit", change_after_confirmation)
    with pytest.raises(StorageError, match=reason):
        history_gfs.prune(svc, root, aid, dry_run=False, expected_plan=preview["plan_hash"])
    assert history.list_points(svc, root, aid) == [last, first]
    assert history.verify(svc, root, aid, first["point"])["ok"]


def _add(session):
    rel, digest, size = session.write("Recovery", 7, RAW, [])
    session.add(7, (session.target, "Recovery", 1, 7, "", size, "", "", rel, digest, "", "", 0, "", 0))
    return session._paths(rel)


@pytest.mark.parametrize("suffix", ["", "-journal", "-wal", "-shm"])
def test_staging_rejects_linked_journal_files(archive, tmp_path, monkeypatch, suffix):
    svc, _, aid, _ = archive
    foreign = tmp_path / "foreign"
    foreign.write_bytes(b"must not be opened as SQLite")
    publish = history._publish

    def plant_link(stamp, identity):
        publish(stamp, identity)
        (stamp.parent / ("journal.sqlite" + suffix)).symlink_to(foreign)

    monkeypatch.setattr(history, "_publish", plant_link)
    with pytest.raises(StorageError, match="Ссылка вместо журнала"):
        with history_restore.staging(svc, aid, "test"):
            pytest.fail("Открыт подменённый журнал")
    assert foreign.read_bytes() == b"must not be opened as SQLite"


def test_resume_validates_staged_files_and_selection(archive):
    svc, _, aid, _ = archive
    with history_restore.staging(svc, aid, "first") as stage:
        stage.checked_folders.update(str(i) for i in range(1000))
        src, dst = _add(stage)
        assert stage.checked_folders == {"Recovery"}
        src.unlink()
        assert not stage.resume({"mid": 7})
        stage.add(8, (aid + 1,) * 15)
        with pytest.raises(StorageError, match="Недопустимая запись"):
            stage.resume({"mid": 8})
        with pytest.raises(StorageError, match="Недопустимый путь"):
            stage._paths("Recovery/new/message.eml")
        other = history_restore._Staging(svc, stage.db, aid, stage.workspace, "different")
        assert not other.resume({"mid": 8})
        assert not other.db.execute("SELECT 1 FROM buffer").fetchone()
        assert not dst.exists()


@pytest.mark.parametrize(("change", "reason"), [
    ("missing", "неполный набор"),
    ("cipher", "режим шифрования"),
    ("occupied", "опубликовать письмо"),
    ("source", "Ящик или ключ"),
])
def test_publication_rolls_back_only_own_files(archive, monkeypatch, change, reason):
    svc, _, aid, _ = archive
    before = svc.db.count_messages()
    monkeypatch.setattr(history_restore, "_BATCH", 1)
    with pytest.raises(StorageError, match=reason):
        with history_restore.staging(svc, aid, "test") as stage:
            src, dst = _add(stage)
            source = history._source(svc, aid)
            if change == "occupied":
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(b"foreign")
            elif change == "cipher":
                monkeypatch.setattr(history_restore.snapshots, "snapshot_cipher", lambda _: object())
            elif change == "source":
                source = "other"
            stage.publish(2 if change == "missing" else 1, source, None)
    assert svc.db.count_messages() == before
    assert not src.exists()
    if change == "occupied":
        assert dst.read_bytes() == b"foreign"
    else:
        assert not dst.exists()
