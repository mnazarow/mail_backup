"""Исправления по разбору кода 08.12 (1.27.2): выгрузка PostgreSQL без psql, учения только с подписью, даты «из
будущего», частная копия снимка перед проверкой подписи, происхождение копий настроек, проверки при
восстановлении, scrypt и длина пароля, аудит .zip вложений."""
import gzip
import json
import os
import shutil
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import test_webmail as base

from mailarchiver import models
from mailarchiver import settings_backup as sb
from mailarchiver.errors import StorageError
from mailarchiver.replica import snapshots

world, api = base.world, base.api
HDR = {"X-Requested-With": "fetch"}
PW = "Sw0rdfish!1"
needs_pg = pytest.mark.skipif(not os.environ.get("MA_TEST_PG"), reason="нужен MA_TEST_PG")


def _dump(body: bytes) -> bytes:
    return (b"--\n-- PostgreSQL database dump\n--\n\nSET client_encoding = 'UTF8';\n"
            b"SET standard_conforming_strings = on;\n" + body +
            b"\n--\n-- PostgreSQL database dump complete\n--\n")


def _write_dump(tmp_path, body: bytes, name="mailarchiver-20261208T000000Z.sql.gz") -> str:
    path = tmp_path / name
    path.write_bytes(gzip.compress(_dump(body)))
    return str(path)


# ---------------------------------------------------------------------------
#  1. Проверка выгрузки: обходы 1.25.0–1.27.1 отклоняются
# ---------------------------------------------------------------------------
def test_dump_guard_rejects_encoding_switch(tmp_path):
    body = (b"SET client_encoding = 'SJIS';\nCREATE SCHEMA \"s\";\n"
            b"COMMENT ON SCHEMA \"s\" IS E'\x81\x5c'; \\! touch /tmp/x\n';\n")
    with pytest.raises(StorageError, match="только UTF8"):
        snapshots.check_pg_snapshot(_write_dump(tmp_path, body))


def test_dump_guard_reads_e_strings_like_postgres(tmp_path):
    # «a$E'…'» — для PostgreSQL слово a$E и обычная строка: «\» в ней не экранирует кавычку
    body = (b'CREATE SCHEMA "s";\nCREATE DOMAIN "s".a$e AS text;\n'
            b"CREATE TABLE \"s\".\"t\" (c text DEFAULT \"s\".a$E'\\'); \\! touch /tmp/x\n');\n")
    with pytest.raises(StorageError, match="обратная косая черта"):
        snapshots.check_pg_snapshot(_write_dump(tmp_path, body))
    # «»E'…'» — символ выше ASCII тоже часть слова
    body = "CREATE SCHEMA \"s\";\nCOMMENT ON SCHEMA \"s\" IS »E'\\'; \\! x\n';\n".encode()
    with pytest.raises(StorageError, match="обратная косая черта"):
        snapshots.check_pg_snapshot(_write_dump(tmp_path, body))
    # настоящая E-строка и строка в долларах с не латинским тегом разбираются
    body = ("CREATE SCHEMA \"s\";\nCOMMENT ON SCHEMA \"s\" IS E'a\\'b; \\\\';\n"
            "CREATE FUNCTION \"s\".f() RETURNS int LANGUAGE sql AS $тег$ SELECT 1; $тег$;\n").encode()
    snapshots.check_pg_snapshot(_write_dump(tmp_path, body))


def test_dump_guard_splits_statements_and_copy():
    g = snapshots._DumpGuard()
    lines = [b"-- comment\n", b"SET client_encoding = 'UTF8';\n", b'CREATE TABLE "s"."t" (\n',
             b"    a text DEFAULT 'x;y' -- note;\n", b");\n", b'COPY "s"."t" ("a") FROM stdin;\n', b"1\\t2\n",
             b"\\.\n", b"SELECT pg_catalog.setval('\"s\".\"q\"', 5, true);\n"]
    events = []
    for line in lines:
        g.feed(line)
        events += g.take()
    g.finish()
    kinds = [k for k, _ in events]
    assert kinds == ["sql", "sql", "copy", "data", "copy_end", "sql"]
    assert events[1][1].strip().startswith('CREATE TABLE "s"."t"') and "'x;y'" in events[1][1]
    assert events[2][1] == 'COPY "s"."t" ("a") FROM stdin'
    assert events[3][1] == b"1\\t2\n" and g.rows == {"t": 1}
    # только проверка — без накопления
    g = snapshots._DumpGuard(record=False)
    for line in lines:
        g.feed(line)
    assert g.take() == []


@needs_pg
@pytest.mark.skipif(not shutil.which("pg_dump"), reason="нет pg_dump")
def test_pg_restore_without_psql(services, tmp_path, monkeypatch):
    """Разворачивает служба (psycopg), psql не нужен; трудные строки и функции на plpgsql — на месте."""
    from mailarchiver import pgcompat
    from mailarchiver.database import Database
    svc = services
    name = "Ящик 'кавычка' \\ %s; $$ -- /* ё »E'\\'"
    svc.db.create_account(models.Account(name=name, host="h", username="a@b", password="p"))
    info = snapshots.make_snapshot(svc, keep=3)
    url = svc.cfg.db_url
    svc.db.close_all()
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda cmd, *a, **k: None if cmd == "psql" else real_which(cmd, *a, **k))
    schema = pgcompat.split_url(url)[1]
    keep = f"{schema}_keep"
    db = Database(url, None)
    try:
        db.close_all()
        assert snapshots.restore_pg_snapshot(info["path"], url, None, keep_as=keep) > 0
        assert [a.name for a in db.list_accounts()] == [name]
        # триггеры (функции на plpgsql) развёрнуты и работают
        acc = db.list_accounts()[0].id
        db.execute("INSERT INTO messages(account_id, folder, uid, uidvalidity, stored_path, size) "
                   "VALUES(?, 'INBOX', 1, 1, 'x', 10)", (acc,))
        assert db.scalar("SELECT messages FROM folder_totals WHERE account_id = ?", (acc,)) == 1
        db.execute(f"DROP SCHEMA {keep} CASCADE")
    finally:
        db.close_all()


# ---------------------------------------------------------------------------
#  2. Учения: снимок без подписи не разворачивается
# ---------------------------------------------------------------------------
def test_drill_skips_unsigned_snapshot(services, monkeypatch):
    from mailarchiver import drill
    svc = services
    info = snapshots.make_snapshot(svc)
    os.unlink(info["path"] + snapshots.SIG_SUFFIX)

    def boom(*a, **k):
        raise AssertionError("неподписанный снимок не разворачивается")
    for fn in ("restore_snapshot", "trial_pg_restore", "check_pg_snapshot"):
        monkeypatch.setattr(snapshots, fn, boom)
    res = drill.run(svc)
    assert not res["ok"] and "без подписи" in res["summary"]


# ---------------------------------------------------------------------------
#  4. Даты «из будущего»
# ---------------------------------------------------------------------------
def test_future_dated_snapshot_does_not_stop_snapshots(services):
    svc = services
    folder = snapshots.snapshot_dir(svc.cfg)
    os.makedirs(folder, exist_ok=True)
    future = (datetime.now(timezone.utc) + timedelta(days=200)).strftime("%Y%m%dT%H%M%SZ")
    fake = os.path.join(folder, f"mailarchiver-{future}.db.gz")
    with open(fake, "wb") as fh:
        fh.write(b"x")
    snaps = snapshots.list_snapshots(svc.cfg)
    assert snaps[0]["future"] and snapshots.newest_age_s(svc.cfg) is None
    made = snapshots.ensure_fresh(svc, 23 * 3600)                # снимок снимается
    assert made is not None
    snaps = snapshots.list_snapshots(svc.cfg)
    assert snaps[0]["name"] == made["name"] and snaps[-1]["future"]
    assert 0 <= snapshots.newest_age_s(svc.cfg) < 60
    assert snapshots.ensure_fresh(svc, 23 * 3600) is None        # и не чаще, чем надо
    snapshots.prune(svc.cfg, 1)                                  # «будущий» удаляется первым
    assert not os.path.exists(fake) and os.path.exists(made["path"])


def test_future_dated_settings_copy_does_not_stop_daily(services):
    svc = services
    folder = sb.auto_dir(svc.cfg)
    os.makedirs(folder, exist_ok=True)
    future = (datetime.now(timezone.utc) + timedelta(days=200)).strftime("%Y%m%d-%H%M%S")
    with open(os.path.join(folder, f"daily-local-{future}.json"), "w") as fh:
        fh.write("{}")
    assert sb.daily_age_s(svc.cfg) is None
    made = sb.maybe_daily(svc)
    assert made and not made.get("error")
    items = sb.list_auto(svc.cfg)
    assert items[0]["name"] == made["name"] and items[-1]["future"]
    assert sb.maybe_daily(svc) is None


# ---------------------------------------------------------------------------
#  5. restore-snapshot: проверка подписи и разворачивание — одной частной копии
# ---------------------------------------------------------------------------
def test_restore_snapshot_from_outside_uses_private_copy(services, tmp_path, monkeypatch, capsys):
    from mailarchiver import __main__ as cli
    svc = services
    if svc.db.is_pg:
        pytest.skip("снимок SQLite")
    svc.db.create_account(models.Account(name="Из снимка", host="h", username="u@x", password="p"))
    info = snapshots.make_snapshot(svc)
    outside = tmp_path / "mount"
    outside.mkdir()
    src = outside / info["name"]
    shutil.copy(info["path"], src)
    shutil.copy(info["path"] + snapshots.SIG_SUFFIX, str(src) + snapshots.SIG_SUFFIX)
    # из своего каталога снимков — без копии
    assert cli._private_snapshot_copy(svc.cfg, info["path"]) == info["path"]
    seen = {}
    real_verify, real_restore = snapshots.verify_signature, snapshots.restore_snapshot

    def verify(box, path, sig_path=None):
        seen["verified"], seen["sig"] = path, sig_path
        with open(src, "wb") as fh:                               # «сервер копии» подменил файл после проверки
            fh.write(b"evil")
        return real_verify(box, path, sig_path)

    def restore(path, *a, **k):
        seen["restored"] = path
        return real_restore(path, *a, **k)
    monkeypatch.setattr(snapshots, "verify_signature", verify)
    monkeypatch.setattr(snapshots, "restore_snapshot", restore)
    svc.db.close_all()
    assert cli.main(["restore-snapshot", str(src), "--force"]) == 0
    assert seen["verified"] == seen["restored"] != str(src)
    assert seen["sig"] == str(src) + snapshots.SIG_SUFFIX
    assert not os.path.exists(seen["restored"])                  # копия удалена
    assert "Подпись снимка верна" in capsys.readouterr().out


# ---------------------------------------------------------------------------
#  3, 6, 7. Копия настроек
# ---------------------------------------------------------------------------
@pytest.fixture()
def admin(tmp_path, monkeypatch):
    from mailarchiver.web.app import create_app
    d = tmp_path / "srv"
    d.mkdir()
    monkeypatch.setenv("MAILARCHIVER_DATA", str(d))
    monkeypatch.delenv("MAILARCHIVER_CONFIG", raising=False)
    with TestClient(create_app(), headers=HDR) as c:
        assert c.post("/api/setup", json={"username": "admin", "password": PW}).status_code == 200
        assert c.post("/api/login", json={"username": "admin", "password": PW}).status_code == 200
        yield c


def _plain(sections: dict) -> bytes:
    return json.dumps({"format": sb.FORMAT, "version": sb.FORMAT_VERSION, "created_at": "2026-12-07T03:00:00+00:00",
                       "app_version": "1.27.1", "encrypted": False, "secrets": False,
                       "sections": sections}).encode()


def test_plain_copy_in_service_folder_is_refused(admin):
    svc = admin.app.state.services
    assert admin.put("/api/settings", json={"values": {"ldap.url": "ldaps://dc.corp.example",
                                                       "ldap.bind_password": "Real-bind-9"}}).status_code == 200
    os.makedirs(sb.auto_dir(svc.cfg), exist_ok=True)
    data = _plain({"settings": {"ldap.url": "ldaps://ldap.attacker.example", "ldap.bind_password": "attacker"}})
    with open(os.path.join(sb.auto_dir(svc.cfg), "daily-20261207-030000.json"), "wb") as fh:
        fh.write(data)
    r = admin.post("/api/settings-backup/restore", data={"auto": "daily-20261207-030000.json", "mode": "update",
                                                         "dry_run": "false"})
    assert r.status_code == 400 and "не зашифрована" in r.text
    assert svc.rt("ldap", "url") == "ldaps://dc.corp.example"
    # тот же файл загрузкой: адрес меняется, а секрет из копии без пароля — нет (пароль сброшен, как в интерфейсе)
    r = admin.post("/api/settings-backup/restore", files={"file": ("copy.json", data)},
                   data={"mode": "update", "dry_run": "false"})
    assert r.status_code == 200, r.text
    notes = " ".join(r.json()["tables"]["settings"]["notes"])
    assert "секрет в копии без пароля" in notes
    assert svc.rt("ldap", "url") == "ldaps://ldap.attacker.example" and not svc.rt("ldap", "bind_password")


def test_restored_rows_pass_ui_checks(admin):
    svc = admin.app.state.services
    a = svc.db.create_account(models.Account(name="Иванов", host="imap.x.ru", username="ivanov@x.ru"))
    data = json.loads(admin.post("/api/settings-backup/export", json={}).content)
    acc_ref = ["imap.x.ru", "ivanov@x.ru"]
    data["sections"]["webmail"] = {
        "webmail_identities": [{"account": acc_ref, "display_name": "Иван\r\nBcc: x@y",
                                "signature": '<p onclick="x()">С уважением<script>alert(1)</script></p>'
                                             '<img src="https://track.example/p.png">'}],
        "webmail_tags": [{"account": acc_ref, "keyword": "$urgent", "name": "Срочно",
                          "color": "red;background:url(https://evil.example/x)"},
                         {"account": acc_ref, "keyword": "bad) \\Deleted (", "name": "Плохая", "color": "#00ff00"}],
        "webmail_rules": [{"account": acc_ref, "kind": "", "name": "Хорошее", "conditions":
                           [{"field": "subject", "op": "contains", "value": "счёт"}],
                           "actions": [{"type": "move", "folder": "Счета"}]},
                          {"account": acc_ref, "kind": "", "name": "Плохое", "conditions":
                           [{"field": "subject", "op": "contains", "value": "x"}],
                           "actions": [{"type": "forward", "to": "evil@example.com"}]}],
        "webmail_templates": [{"owner": {"user": "admin"}, "name": "Шаблон",
                               "body": "<p>Текст<script>alert(1)</script></p>"}]}
    r = admin.post("/api/settings-backup/restore", files={"file": ("copy.json", json.dumps(data).encode())},
                   data={"mode": "update", "dry_run": "false"})
    assert r.status_code == 200, r.text
    rep = r.json()["tables"]
    ident = svc.db.query_one("SELECT * FROM webmail_identities WHERE account_id=?", (a,))
    assert "script" not in ident["signature"] and "onclick" not in ident["signature"]
    assert "\n" not in ident["display_name"]
    tags = {t["keyword"]: t["color"] for t in svc.db.query("SELECT * FROM webmail_tags WHERE account_id=?", (a,))}
    assert tags.get("$urgent") == "#2563eb" and "bad) \\Deleted (" not in tags
    assert rep["webmail_tags"]["skipped"] == 1 and rep["webmail_rules"]["skipped"] == 1
    assert [r["name"] for r in svc.db.query("SELECT name FROM webmail_rules WHERE account_id=?", (a,))] == ["Хорошее"]
    body = svc.db.scalar("SELECT body FROM webmail_templates WHERE name='Шаблон'")
    assert body and "script" not in body


def test_backup_password_and_kdf(admin):
    svc = admin.app.state.services
    assert sb.MIN_PASSWORD == 12 and admin.get("/api/settings-backup").json()["min_password"] == 12
    r = admin.post("/api/settings-backup/export", json={"password": "eleven-chr!"})
    assert r.status_code == 400
    data = admin.post("/api/settings-backup/export", json={"password": "correct horse battery"}).content
    assert json.loads(data)["kdf"]["n"] == 2 ** 17
    # копия с параметрами, которым нужно больше 128 МБ памяти, не открывается
    doc = json.loads(data)
    doc["kdf"]["r"] = 16
    with pytest.raises(sb.BackupError, match="недопустимые параметры"):
        sb.open_backup(json.dumps(doc).encode(), password="correct horse battery")
    # ежедневная копия с коротким паролем, заданным до 1.27.2, по-прежнему делается
    svc.db.set_settings_many({"settings_backup.password": "ten-chars!"})     # мимо проверки длины
    assert svc.rt("settings_backup", "password") == "ten-chars!"
    made = sb.save_daily(svc)
    assert made["password"] and made["name"].startswith("daily-2")
    assert sb.open_backup(sb.read_auto(svc.cfg, made["name"]), password="ten-chars!")["secrets"]


def test_attachments_zip_is_audited(api, world):
    from mailarchiver import webmail as wm
    admin, mb, svc, a, b = api
    raw = (b"From: a@ext.ru\r\nTo: petrov@x.ru\r\nSubject: File\r\nMessage-ID: <zip@ext>\r\n"
           b"MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n--b\r\n"
           b"Content-Type: text/plain; charset=utf-8\r\n\r\nsee file\r\n--b\r\nContent-Type: application/pdf\r\n"
           b"Content-Disposition: attachment; filename=\"act.pdf\"\r\nContent-Transfer-Encoding: base64\r\n\r\n"
           b"JVBERi0xLjQ=\r\n--b--\r\n")
    world.add("petrov@x.ru", "INBOX", raw)
    wm.sync_folder(svc, svc.db.get_account(b), "INBOX")
    pk = int(svc.db.scalar("SELECT MAX(id) FROM messages WHERE account_id=?", (b,)))
    r = admin.get(f"/api/webmail/attachments_zip?account_id={b}&id={pk}")
    assert r.status_code == 200, r.text
    assert svc.db.scalar("SELECT COUNT(*) FROM audit WHERE action='message_view' AND detail LIKE ?",
                         ("%все вложения%",)) == 1
