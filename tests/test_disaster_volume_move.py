# ruff: noqa: F811
"""Переключение на отдельный каталог, защита от ошибок и на подготовке, и после неё."""
import json
import os
from pathlib import Path

import pytest
import yaml
from review_fixtures import cfg, services  # noqa: F401
from test_quarantine import _acc, _put, _raw

from mailarchiver import volume_move as move
from mailarchiver.config import load_config
from mailarchiver.errors import StorageError, ValidationError
from mailarchiver.native.archive import Archive
from mailarchiver.service import Services


@pytest.fixture
def paths(services, tmp_path):
    src = Path(services.cfg.data_dir)
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump({"paths": {"data_dir": str(src)}, "server": {"port": 8494}}))
    dest = tmp_path / "fresh"
    return path, src, dest, tmp_path / f".{dest.name}.mailarchiver-move"


@pytest.mark.parametrize("cipher", [True, False])
def test_cli_move_and_reopen(services, paths, capsys, cipher):
    svc = services
    path, src, dest, stage = paths
    original = path.read_bytes()
    if cipher:
        svc.set_rt("storage", "encrypt", True)
        svc.apply_runtime_settings(generate_key=True, strict=True)
    aid = _acc(svc)
    _put(svc, aid, "INBOX", 1, _raw("before"))
    arc = Archive(svc, aid, "sieve")
    arc.publish("assumed", {"a": arc.put(b"rule")}, {}, None)
    (src / "deleted").write_bytes(b"old")
    export = src / "exports" / "file"
    export.write_bytes(b"abcd")
    svc.db.execute("INSERT INTO exports(account_id,path) VALUES(?,?)", (aid, str(export)))
    args = ["--config", str(path), "--to", str(dest)]
    assert move.main(["prepare", *args]) == 0
    planned = json.loads(capsys.readouterr().out)
    assert not planned["switched"] and planned["verified_messages"] == 1
    assert not dest.exists() and path.read_bytes() == original
    _put(svc, aid, "INBOX", 2, _raw("after"))
    (src / "empty").mkdir()
    (src / "deleted").unlink()
    stamp = export.stat()
    export.write_bytes(b"efgh")
    os.utime(export, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    svc.db.close_all()
    extra = ["--verify-all"] if cipher else []
    assert move.main(["switch", *args, "--confirm", planned["confirm"], "--stopped", *extra]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["switched"] and result["reused_messages"] == 1 and result["verify_all"] is cipher
    assert result["messages"] == 2 and result["copied"] >= 2 and result["native_snapshots"] == 1
    assert Path(result["backup"]).read_bytes() == original
    assert export.read_bytes() == (dest / "exports" / "file").read_bytes() == b"efgh"
    assert (dest / "empty").is_dir() and not (dest / "deleted").exists()
    assert not (stage / "tree" / "secret.key").exists()
    src.rename(src.with_name("old"))
    new_cfg = load_config(str(path))
    assert new_cfg.data_dir == str(dest) and new_cfg.server["port"] == 8494
    moved = Services(new_cfg)
    try:
        moved.setup()
        assert moved.db.scalar("SELECT path FROM exports") == str(dest / "exports" / "file")
        assert moved.store.read_verified(aid, moved.db.get_message(1)) == _raw("before")
        assert moved.store.read_verified(aid, moved.db.get_message(2)) == _raw("after")
        assert Archive(moved, aid, "sieve").verify()["items"] == 1
    finally:
        moved.db.close_all()


@pytest.mark.parametrize("mode", ["occupied", "inside", "cfg_inside", "symlink", "source_link", "special",
                                  "external", "wrong_db", "ambiguous", "postgres", "replica", "bad_hash"])
def test_reject_bad_setup(services, paths, mode, monkeypatch):
    path, src, dest, _ = paths
    if mode == "occupied":
        dest.mkdir()
    elif mode == "inside":
        dest = src / "inside"
    elif mode == "cfg_inside":
        path = path.rename(src / "config.yaml")
    elif mode == "symlink":
        dest.symlink_to(src)
    elif mode == "source_link":
        (src / "extra").symlink_to(path)
    elif mode == "special":
        os.mkfifo(src / "fifo")
    elif mode == "external":
        services.set_rt("export", "tmp_dir", str(src / "tmp"))
    elif mode == "wrong_db":
        path.write_text(yaml.safe_dump({"paths": {"data_dir": str(src / "missing")}}))
    elif mode == "ambiguous":
        path.write_text("{}")
    elif mode == "postgres":
        monkeypatch.setenv("MAILARCHIVER_DATABASE_URL", "postgresql://unsafe.example")
    elif mode == "replica":
        services.set_rt("replica", "dir_path", str(dest))
    elif mode == "bad_hash":
        monkeypatch.setattr(move, "_digest", lambda *_: "0" * 64)
    raw = path.read_bytes()
    with pytest.raises((ValidationError, StorageError)):
        move.prepare(path, dest)
    assert path.read_bytes() == raw


@pytest.mark.parametrize("mode", ["wrong_token", "no_stop", "active", "new_cfg", "changed_manifest", "staged_file",
                                  "occupied", "after_copy", "bad_index", "lost_native", "broken_config_swap"])
def test_switch_never_repoints_on_partial_transfer(services, paths, monkeypatch, mode):
    svc = services
    path, src, dest, stage = paths
    aid = _acc(svc)
    _put(svc, aid, "INBOX", 1, _raw("sample"))
    arc = Archive(svc, aid, "sieve")
    arc.publish("source", {}, {}, None)
    plan = move.prepare(path, dest)
    token = plan["confirm"]
    if mode == "wrong_token":
        token += "0"
    elif mode == "active":
        svc.db.enqueue_job("backup", aid, {})
    elif mode == "new_cfg":
        path.write_bytes(path.read_bytes() + b"\n# changed\n")
    elif mode == "changed_manifest":
        (stage / "manifest.db").write_bytes(b"x")
    elif mode == "staged_file":
        (stage / "tree/secret.key").write_bytes(b"x")
    elif mode == "occupied":
        dest.mkdir()
    elif mode == "bad_index":
        svc.db.execute("UPDATE messages SET sha256=?", ("e" * 64,))
    elif mode == "lost_native":
        (src / "native").rename(src.parent / "lost")
    elif mode == "after_copy":
        original = move._database

        def changed(*args):
            result = original(*args)
            (src / "late").touch()
            return result

        monkeypatch.setattr(move, "_database", changed)
    elif mode == "broken_config_swap":
        replace = os.replace

        def fail(source, target):
            if target == path:
                raise OSError("readonly")
            return replace(source, target)

        monkeypatch.setattr(os, "replace", fail)
    raw = path.read_bytes()
    svc.db.close_all()
    with pytest.raises((StorageError, ValidationError, OSError)):
        move.switch(path, dest, confirm=token, stopped=(mode != "no_stop"))
    assert path.read_bytes() == raw
    assert (src / "secret.key").is_file() and load_config(str(path)).data_dir == str(src)
    if mode == "broken_config_swap":
        assert (dest / "mailarchiver.db").exists()
