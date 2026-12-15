# ruff: noqa: F811
"""Полное учение без доступа к исходному серверу."""
import json
import socket
from pathlib import Path

import pytest
from review_fixtures import cfg, services  # noqa: F401
from test_disaster import PW, prepare

from mailarchiver import disaster


@pytest.fixture
def drill(services, tmp_path):
    svc = services
    svc.set_rt("scheduler", "enabled", True)
    svc.set_rt("security", "auth_enabled", False)
    svc.set_rt("security", "mailbox_login", True)
    svc.set_rt("audit", "syslog_host", "example.test")
    package, keys, _ = prepare(svc, tmp_path)
    password = tmp_path / "password"
    password.write_text(PW)
    password.chmod(0o600)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    return ["drill", str(package), "--keys", str(keys), "--password-file", str(password), "--scratch", str(scratch)]


def test_drill_reopens_twice_without_network_or_original_data(services, drill, tmp_path, monkeypatch, capsys):
    services.db.close_all()
    original = Path(services.cfg.data_dir)
    original.rename(tmp_path / "offline")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a: pytest.fail("DNS"))
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("network"))
    report = {}
    for i in range(2):
        args = [] if not i else ["--expect-package", report["package"]]
        assert disaster.main(drill + args + ["--max-age-hours", "72", "--max-seconds", "3600"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["ok"] and report["isolated"] and report["messages"] == report["native_snapshots"] == 1
        assert not list(Path(drill[-1]).iterdir()) and not original.exists()


@pytest.mark.parametrize("mode", ["db_url", "nonempty", "secret", "damaged", "wrong_id", "unsafe", "wrong_path",
                                  "max_age", "unsafe_override", "busy", "source"])
def test_drill_failures_report_without_leaks_or_published_files(services, drill, mode, capsys, monkeypatch):
    scratch = Path(drill[-1])
    if mode == "db_url":
        monkeypatch.setenv("MAILARCHIVER_DATABASE_URL", "postgresql://example.test")
    elif mode == "nonempty":
        (scratch / "unrelated").touch()
    elif mode == "source":
        scratch = Path(services.cfg.data_dir) / "scratch"
        scratch.mkdir(mode=0o700)
        drill[-1] = str(scratch)
    elif mode == "secret":
        Path(drill[5]).write_text(PW + "x")
    elif mode == "damaged":
        Path(drill[1]).write_bytes(b"invalid")
    elif mode == "wrong_id":
        drill.extend(["--expect-package", "wrong"])
    elif mode == "max_age":
        drill.extend(["--max-age-hours", "0"])
    else:
        isolate = disaster._isolate

        def broken(db, config, dest, cipher):
            isolate(db, config, dest, cipher)
            if mode == "unsafe":
                config["scheduler"]["enabled"] = True
            elif mode == "wrong_path":
                config["paths"]["data_dir"] = services.cfg.data_dir
            elif mode == "busy":
                db.enqueue_job("backup", 1, {})
            else:
                db.set_setting("security.auth_enabled", False)

        monkeypatch.setattr(disaster, "_isolate", broken)
    assert disaster.main(drill) == 1
    output = capsys.readouterr().out
    status = json.loads(output)
    assert PW not in output and str(scratch) not in output and not status["ok"]
    assert [p.name for p in scratch.iterdir()] == (["unrelated"] if mode == "nonempty" else [])
    if mode == "wrong_id":
        assert status["violations"] == ["package"]
    if mode in {"unsafe", "wrong_path", "busy", "unsafe_override"}:
        assert status["stage"] == "reopen"
