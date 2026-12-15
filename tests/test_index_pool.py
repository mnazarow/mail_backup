import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from mailarchiver import index_pool, search, semantic
from mailarchiver.errors import ConfigError, ValidationError
from mailarchiver.models import JobType
from mailarchiver.queue.manager import _skip
from mailarchiver.service import Services
from test_quarantine import _acc, _put, _raw


def test_atomic_claim_independent_connections(services, cfg):
    db = services.db
    ids = [db.enqueue_job("test", None, {}) for _ in range(12)]
    barrier = threading.Barrier(3)

    def work(n):
        independent = Services(cfg)
        try:
            barrier.wait(timeout=20)
            chosen = []
            while (row := independent.db.claim_next_job(str(n))) is not None:
                chosen.append(row["id"])
            return chosen
        finally:
            independent.db.close_all()

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sorted(i for claimed in pool.map(work, range(3)) for i in claimed) == ids
    assert all(db.get_job(i)["attempts"] == 1 for i in ids)


def test_budget_and_pressure(services, monkeypatch):
    svc = services
    running = [{"type": JobType.SEARCH_ATTACH}]
    skipped = _skip(svc, running, 4)
    assert JobType.SEARCH_INDEX in skipped and JobType.EXPORT not in skipped
    svc.cfg.data["backup"]["background_slots"] = 1
    assert JobType.EXPORT in _skip(svc, running, 4)
    assert JobType.RESTORE not in _skip(svc, running, 4)
    svc.cfg.data["backup"].update(background_slots=0, adaptive_slots=True)
    monkeypatch.setattr("os.getloadavg", lambda: (999, 0, 0), raising=False)
    assert JobType.EXPORT in _skip(svc, running, 4)
    monkeypatch.setattr("os.getloadavg", lambda: (0, 0, 0))
    assert JobType.EXPORT not in _skip(svc, running, 4)
    assert JobType.EXPORT not in _skip(svc, [], 1)


def test_refuse_misconfiguration(cfg):
    with pytest.raises(ValidationError):
        index_pool.run(cfg, 1)
    cfg.data["search"].update(distributed_vectors=True, semantic=False)
    with pytest.raises(ConfigError, match="distributed_vectors"):
        cfg.validate()
    with pytest.raises(SystemExit):
        index_pool.main(["--config", "unused", "--seconds", "0"])


def test_multi_worker_index(cfg, monkeypatch):
    if not cfg.db_url:
        pytest.skip("нужен MA_TEST_PG")
    monkeypatch.delenv("MAILARCHIVER_INSIGHTS_MODEL", raising=False)
    cfg.data["search"].update(distributed_vectors=True, semantic=True)
    main = Services(cfg)
    other = Services(cfg)
    try:
        main.setup()
        main.setup()
        db = main.db
        assert db.scalar("SELECT count(*) FROM pg_inherits WHERE inhparent='semantic_terms'::regclass") == 8
        a = _acc(main)
        for uid in range(1, 20):
            _put(main, a, "INBOX", uid, _raw(f"message {uid}", "distributed"))
        search.index_pending(main)
        semantic.synchronize(main)
        sync = threading.Barrier(2)
        original = semantic._payload
        seen = set()

        def payload(svc, row, model):
            if svc not in seen:
                seen.add(svc)
                sync.wait(timeout=15)
            return original(svc, row, model)

        monkeypatch.setattr(semantic, "_payload", payload)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(semantic.index, svc, helper=True) for svc in (main, other)]
            counts = [f.result() for f in futures]
        assert all(counts) and sum(counts) == 19
        assert not db.scalar("SELECT COUNT(*) FROM semantic_leases")
        assert len(semantic.find(main, "distributed", hybrid=True)["items"]) == 19
        mid = db.scalar("SELECT min(message_id) FROM semantic_vectors")
        db.execute("DELETE FROM semantic_vectors WHERE message_id=?", (mid,))
        db.execute("INSERT INTO semantic_leases VALUES(?,?,?)", (mid, "lost", 1))
        with db.transaction() as conn:
            assert not index_pool.finish(conn, mid, "old")
        assert semantic.index(other, helper=True) == 1
        assert index_pool.run(cfg, 1) == 0
        db.set_meta(semantic._META, "wrong")
        with pytest.raises(ValidationError, match="ключи"):
            semantic.index(other, helper=True)
        assert db.scalar("SELECT count(*) FROM semantic_vectors") == 19
    finally:
        other.db.close_all()
        main.db.close_all()


@pytest.mark.parametrize("problem,code", [(KeyboardInterrupt(), 130), (RuntimeError("mailaddress"), 1)])
def test_helper_exit_does_not_disclose_connection(monkeypatch, capsys, problem, code):
    def fake_config(*args, **kwargs):
        raise problem
    monkeypatch.setattr(index_pool, "load_config", fake_config)
    assert index_pool.main(["--config", "test"]) == code
    assert "mailaddress" not in capsys.readouterr().err


def test_helper_watch_waits_when_empty(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace
    from unittest.mock import Mock
    service = Mock()
    monkeypatch.setattr(index_pool, "Services", lambda cfg: service)
    monkeypatch.setattr(semantic, "index", Mock(side_effect=[3, 0]))
    wait = Mock(side_effect=KeyboardInterrupt())
    monkeypatch.setattr(index_pool, "time", SimpleNamespace(sleep=wait))
    key = tmp_path / "key"
    key.touch()
    cfg = SimpleNamespace(db_url="synthetic", secret_key_path=key, get=lambda *args: True)
    with pytest.raises(KeyboardInterrupt):
        index_pool.run(cfg, 12, watch=True)
    wait.assert_called_once_with(5)
    service.db.close_all.assert_called_once()
    assert capsys.readouterr().out.splitlines() == ['{"indexed": 3}', '{"indexed": 0}']
