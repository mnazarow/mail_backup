"""Потеря каталога SQLite и восстановление с повторным копированием через API.

По умолчанию IMAP в памяти. MA_IT=1 использует отдельную папку в Dovecot стенда.
"""
import imaplib
import os
import tempfile
import time
import uuid
from email import policy
from email.message import EmailMessage
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from mailarchiver import disaster, key_backup
from mailarchiver.web.app import create_app
from mailarchiver.worker import WORKER_ENV

LOGIN = "ivanov@corp.test"
ADMIN = {"username": "admin", "password": "Test-archive42!"}
PASS_PHRASE = "temporary test recovery passphrase"
HEADERS = {"X-Requested-With": "fetch"}
FILES = {"счёт.txt": "Тестовый счёт".encode(), "data.bin": bytes(range(256)) * 44}


@pytest.fixture()
def mailbox(monkeypatch):
    folder = "Recovery" + uuid.uuid4().hex
    account = {"name": "Проверка переноса", "username": LOGIN, "security": "plain", "folder_include": [folder]}
    if os.environ.get("MA_IT") != "1":
        from imap_fake import ImapWorld
        world = ImapWorld()
        world.mailbox(LOGIN, folders={folder: []})
        monkeypatch.setattr("mailarchiver.imap.client.IMAPClient", world.client_class())
        yield dict(account, host="imap.example.test", port=143, password="pw"), lambda raw: world.add(LOGIN, folder, raw)
        return

    path = Path(os.environ.get("MA_STAND_DIR", "/tmp/ma-stand")) / "env"
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    env = dict(line.split("=", 1) for line in lines if line.startswith("MA_IT_") and "=" in line)
    env.update({k: v for k, v in os.environ.items() if k.startswith("MA_IT_")})
    host, _, port = env["MA_IT_IMAP"].partition(":")
    account.update(host=host, port=int(port or 1143), password=env["MA_IT_PASS"])
    with imaplib.IMAP4(host, account["port"], timeout=15) as server:
        server.login(LOGIN, account["password"])
        assert server.create(folder)[0] == "OK"

        def append(raw):
            assert server.append(folder, None, None, raw)[0] == "OK"

        try:
            yield account, append
        finally:
            assert server.delete(folder)[0] == "OK"


def _message(subject):
    msg = EmailMessage(policy=policy.SMTP)
    msg["Subject"], msg["To"], msg["From"] = subject, LOGIN, "sender@example.test"
    msg["Message-ID"] = f"<{uuid.uuid4().hex}@example.test>"
    msg.set_content("Текст письма " + subject)
    for name, data in FILES.items():
        msg.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return msg.as_bytes()


def _copy(client, aid):
    job = client.post(f"/api/accounts/{aid}/backup", json={}).raise_for_status().json()
    end = time.monotonic() + 30
    while True:
        status = client.get(f"/api/jobs/{job['job_id']}").raise_for_status().json()
        if status["status"] not in ("queued", "running") or time.monotonic() >= end:
            break
        time.sleep(0.1)
    assert status["status"] == "success", status
    assert status["result"]["messages_new"] == 1
    result = client.get(f"/api/accounts/{aid}/messages").raise_for_status().json()
    assert len(result["messages"]) == result["total"]
    return {row["subject"]: row["id"] for row in result["messages"]}


def _read(client, aid, pk, subject, raw):
    base = f"/api/accounts/{aid}/messages/{pk}"
    view = client.get(base).raise_for_status().json()
    assert view["text"].strip() == "Текст письма " + subject
    assert [file["filename"] for file in view["attachments"]] == list(FILES)
    for idx, expected in enumerate(FILES.values()):
        assert client.get(f"{base}/attachment/{idx}").raise_for_status().content == expected
    assert client.get(f"{base}/raw").raise_for_status().content == raw


def test_recovered_api_continues_backup(tmp_path, monkeypatch, mailbox):
    account, append = mailbox
    # Проверка SQLite изолирована от рабочих и тестовых адресов PostgreSQL.
    for key in ("MA_TEST_PG", "MAILARCHIVER_DATABASE_URL", "MAILARCHIVER_DATA"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(WORKER_ENV, "0")
    package, keys, dest = (tmp_path / name for name in ("package", "keys", "restored"))
    first = _message("Первое")
    append(first)
    with tempfile.TemporaryDirectory(dir=tmp_path) as original:
        config = Path(original) / "config.yaml"
        config.write_text(yaml.safe_dump({"paths": {"data_dir": original}, "storage": {"encrypt": True},
                                          "scheduler": {"enabled": False}, "backup": {"retry_attempts": 1}}),
                          encoding="utf-8")
        monkeypatch.setenv("MAILARCHIVER_CONFIG", str(config))
        with TestClient(create_app(), headers=HEADERS) as client:
            client.post("/api/setup", json=ADMIN).raise_for_status()
            client.post("/api/login", json=ADMIN).raise_for_status()
            old_cookies = dict(client.cookies)
            assert old_cookies
            aid = client.post("/api/accounts", json=account).raise_for_status().json()["id"]
            previous = _copy(client, aid)
            pk = previous["Первое"]
            _read(client, aid, pk, "Первое", first)
            assert client.get("/api/storage/encryption").json()["encrypted"] == 1
            source = client.app.state.services
        # Сервер и очередь уже остановлены. Снимок не содержит работающих заданий.
        try:
            key_backup.export(source.cfg, keys, PASS_PHRASE)
            info = disaster.create(source, package)
            assert info["messages"] == 1
        finally:
            source.db.close_all()

    assert not Path(original).exists()
    monkeypatch.delenv("MAILARCHIVER_CONFIG")
    result = disaster.recover(package, keys, PASS_PHRASE, dest, apply=True)
    assert result["restored"] and result["package"] == info["package"]
    monkeypatch.setenv("MAILARCHIVER_CONFIG", str(dest / "config.yaml"))
    with TestClient(create_app(), headers=HEADERS) as client:
        recovered = client.app.state.services
        assert recovered is not source and Path(recovered.cfg.data_dir) == dest
        assert client.get("/health").json()["status"] == "ok"
        client.cookies.update(old_cookies)
        assert client.get("/api/state").status_code == 401
        client.post("/api/login", json=ADMIN).raise_for_status()
        _read(client, aid, pk, "Первое", first)
        second = _message("Второе")
        append(second)
        current = _copy(client, aid)
        assert current == {"Первое": pk, "Второе": current["Второе"]}
        assert client.get("/api/storage/encryption").json()["encrypted"] == 2
        _read(client, aid, pk, "Первое", first)
        _read(client, aid, current["Второе"], "Второе", second)
    assert not Path(original).exists()
