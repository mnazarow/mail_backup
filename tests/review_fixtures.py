"""Изолированный стенд с временными файлами без рабочего конфига."""
from pathlib import Path

import pytest
from mailarchiver.config import load_config
from mailarchiver.service import Services


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """Явно исключить рабочие настройки и подключение к внешней БД."""
    for key in ("MA_TEST_PG", "MAILARCHIVER_DATABASE_URL", "MAILARCHIVER_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("MAILARCHIVER_DATA", str(root))
    config = tmp_path / "isolated.yaml"
    config.write_text("{}\n", encoding="utf-8")
    result = load_config(str(config))
    assert Path(result.data_dir) == root and not result.db_url
    return result


@pytest.fixture
def services(cfg):
    svc = Services(cfg)
    svc.setup()
    try:
        yield svc
    finally:
        svc.db.close_all()
