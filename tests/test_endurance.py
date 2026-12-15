"""Большие профили проверяются расчётом и имитаторами, реальные операции только в smoke."""
import json
from types import SimpleNamespace

import pytest

from scripts.qa import endurance as trial


def test_all_preflight_isolated_and_sequential(tmp_path, monkeypatch):
    monkeypatch.setattr(trial.shutil, "disk_usage", lambda path: SimpleNamespace(free=200 * 1024**3))
    monkeypatch.setattr(trial.os, "statvfs", lambda path: SimpleNamespace(f_files=5_000_000, f_favail=4_000_000),
                        raising=False)
    monkeypatch.setattr(trial, "_execute", lambda *args: pytest.fail("Только расчёт"))
    report = trial.run("all", tmp_path)
    assert report["ok"] and report["dry_run"] and not list(tmp_path.iterdir())
    assert [s["rows"] for s in report["stages"]] == [50_000_000, 100_000_000, 1_000_000, 10_000]
    assert report["required_bytes"] == 100_000_000 * 1024 + 1024**3
    assert report["stages"][2]["required_inodes"] == 3_001_000
    assert report["stages"][3]["duration_seconds"] == 72 * 3600
    assert report["timeout_seconds"] == (6 + 12 + 48 + 74) * 3600
    assert trial.run("index-50m", tmp_path, timeout=72 * 3600)["timeout_seconds"] == 6 * 3600


@pytest.mark.parametrize("bytes_free,nodes", [(10, 4_000_000), (200 * 1024**3, 1000)])
def test_refuse_incomplete_capacity_before_any_stage(tmp_path, monkeypatch, bytes_free, nodes):
    monkeypatch.setattr(trial.shutil, "disk_usage", lambda path: SimpleNamespace(free=bytes_free))
    monkeypatch.setattr(trial.os, "statvfs", lambda path: SimpleNamespace(f_files=4_000_000, f_favail=nodes),
                        raising=False)
    monkeypatch.setattr(trial, "_execute", lambda *args: pytest.fail("Не должно быть запуска"))
    report = trial.run("all", tmp_path, execute=True)
    assert not report["ok"] and report["error"] == "RuntimeError" and not list(tmp_path.iterdir())


def test_smoke_runs_real_subprocesses_and_validates_json(tmp_path, monkeypatch, capsys):
    # Рабочий конфиг и URL не должны попасть в дочерний процесс.
    monkeypatch.setenv("MAILARCHIVER_CONFIG", str(tmp_path / "must-not-be-created"))
    monkeypatch.setenv("MAILARCHIVER_DATABASE_URL", "invalid://unused")
    monkeypatch.setenv("MA_TEST_PG", "invalid://unused")
    path = tmp_path / "qa.json"
    args = ["--work-dir", str(tmp_path), "--profile", "smoke", "--report", str(path), "--run"]
    assert trial.main(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert output == json.loads(path.read_text("utf-8")) and output["ok"] and not output["dry_run"]
    assert all(stage["status"] == "passed" for stage in output["stages"])
    index, eml, mixed = [s["result"] for s in output["stages"]]
    assert index["rollback_ok"] and index["page_count"] == 250
    assert eml["validated_enospc"] and eml["resumed"] == 8
    assert mixed["seconds"] >= 0.4 and all(mixed[k]["operations"] for k in ("read", "write", "snapshot"))
    assert list(tmp_path.iterdir()) == [path]
    assert trial.main(args) == 1
    assert json.loads(path.read_text("utf-8")) == output


def test_timeout_interrupts_worker_and_cleans_temporary_files(tmp_path, monkeypatch):
    # Односекундный предел прерывает только наш изолированный испытательный процесс.
    monkeypatch.setattr(trial, "_CHILD", "import time; time.sleep(30)")
    report = trial.run("smoke", tmp_path, execute=True, timeout=1)
    assert not report["ok"] and report["error"] == "TimeoutError"
    first, second, _ = report["stages"]
    assert first["status"] == "failed" and "status" not in second
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("script", ["raise RuntimeError('expected')",
                                     "open('result.json','w').write('{}')",
                                     "open('result.json','w').write('broken')"])
def test_missing_or_invalid_receipt_never_passes(tmp_path, monkeypatch, script):
    monkeypatch.setattr(trial, "_CHILD", script)
    report = trial.run("smoke", tmp_path, execute=True)
    assert not report["ok"] and report["stages"][0]["status"] == "failed"
    assert "status" not in report["stages"][1] and not list(tmp_path.iterdir())


@pytest.mark.parametrize("profile,timeout", [("unknown", None), ("smoke", 0), ("mixed-72h", 266401)])
def test_invalid_parameters_do_not_launch(tmp_path, profile, timeout):
    with pytest.raises(ValueError):
        trial.run(profile, tmp_path, timeout=timeout)


def test_reject_short_mixed_and_incomplete_eml_results(tmp_path):
    with pytest.raises(RuntimeError):
        trial._validate(trial._plan(tmp_path, "mixed-72h", None),
                        {"rows": 10_000, "seconds": 20, "quick_check": "ok"})
    with pytest.raises(RuntimeError):
        trial._validate(trial._plan(tmp_path, "eml-1m", None),
                        {"rows": 1_000_000, "resumed": 100, "quick_check": "ok", "validated_enospc": True})
