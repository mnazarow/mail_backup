# ruff: noqa: F811
"""Целые потерянные снимки и неразрешимые ссылки, включая старые базы."""
import json
from email.message import EmailMessage
from pathlib import Path

import pytest
from review_fixtures import cfg, services  # noqa: F401
from test_disaster import PW
from test_quarantine import _acc, _put

from mailarchiver import disaster, key_backup, webmail
from mailarchiver.errors import StorageError
from mailarchiver.native.archive import Archive, CHECKPOINT_PREFIX


@pytest.mark.parametrize("mode", ["directory", "source", "first", "changed", "legacy", "audit", "scheduled",
                                  "configured", "signature", "invalid_coverage", "legacy_receipt"])
def test_lost_snapshot_before_recovery_package(services, tmp_path, mode):
    svc = services
    arc = Archive(svc, _acc(svc), "gmail")
    old = arc.publish("mail", {"a": arc.put(b"old")}, {}, None)["snapshot"]
    arc.publish("mail", {"b": arc.put(b"new")}, {}, old)
    other = Archive(svc, 2, "sieve")
    other.publish("rules", {}, {}, None)
    original = arc.root / f"{old}.snapshot"
    if mode in {"legacy", "audit", "scheduled", "configured"}:
        svc.db.execute("DELETE FROM meta WHERE key LIKE ?", (CHECKPOINT_PREFIX + "%",))
        if mode == "legacy":
            assert disaster.create(svc, tmp_path / "legacy")["native_snapshots"] == 3
        if mode == "audit":
            svc.db.add_audit("system", "native_backup", f"gmail #1 {old} 1")
        if mode == "scheduled":
            svc.db.set_meta("history_cold_native", json.dumps({"accounts": {"1:gmail": {"point": old}}}))
        if mode == "configured":
            svc.cfg.data["history"]["native"] = ["1:gmail"]
    if mode == "legacy_receipt":
        svc.db.execute("DELETE FROM meta WHERE key LIKE ?", (CHECKPOINT_PREFIX + "%",))
        svc.db.set_meta("history_cold_native_v1", "{}")
    if mode in {"directory", "legacy_receipt"}:
        (Path(svc.cfg.data_dir) / "native").rename(tmp_path / "lost")
    elif mode in {"source", "configured"}:
        arc.root.rename(tmp_path / "lost")
    elif mode == "changed":
        doc = dict(arc.load(old), state={"new": True})
        original.write_bytes(arc.manifests.encrypt(json.dumps(doc).encode()))
    elif mode == "signature":
        svc.db.set_meta(CHECKPOINT_PREFIX + f"1:gmail:{old}", "0" * 64)
    elif mode == "invalid_coverage":
        svc.db.set_meta("history_cold_native", "null")
    else:
        original.rename(tmp_path / "lost")
    with pytest.raises(StorageError, match="источник"):
        disaster.create(svc, tmp_path / "bundle")
    assert not (tmp_path / "bundle").exists()


def _links(svc):
    aid = _acc(svc)
    webmail.create_draft(svc, svc.require_account(aid), "admin", {"subject": "Test"})
    message = EmailMessage()
    message.set_content("example")
    message.add_attachment(b"example", maintype="application", subtype="octet-stream", filename="test.txt")
    _put(svc, aid, "INBOX", 42, message.as_bytes())
    mid = svc.db.scalar("SELECT id FROM messages")
    items = [{"eml": {"id": mid}}, {"from": {"id": mid, "index": 0}}]
    svc.db.execute("UPDATE webmail_drafts SET attachments=?", (json.dumps(items),))
    return items


@pytest.mark.parametrize("mode", ["absent", "wrong_owner", "bad_index", "eml", "missing_index", "duplicate",
                                  "bad_id", "huge_id", "bool"])
def test_unresolvable_link(services, tmp_path, mode):
    svc = services
    eml, mime = _links(svc)
    if mode == "wrong_owner":
        svc.db.execute("UPDATE webmail_drafts SET account_id=?", (_acc(svc, "Other"),))
    elif mode == "absent":
        mime["from"]["id"] += 1
    elif mode == "bad_index":
        mime["from"]["index"] = 1
    elif mode == "missing_index":
        del mime["from"]["index"]
    elif mode == "eml":
        eml["eml"]["id"] = 99
    elif mode == "duplicate":
        eml.update(mime)
    else:
        mime["from"]["id"] = {"bool": True, "bad_id": "1", "huge_id": 2**100}[mode]
    svc.db.execute("UPDATE webmail_drafts SET attachments=?", (json.dumps([eml, mime]),))
    with pytest.raises(StorageError, match="черновика"):
        disaster.create(svc, tmp_path / "bundle")
    assert not (tmp_path / "bundle").exists()


def test_verified_links_survive_reopen_and_wrong_digest_is_rejected(services, tmp_path, monkeypatch):
    svc = services
    svc.set_rt("storage", "encrypt", True)
    svc.apply_runtime_settings(generate_key=True, strict=True)
    _links(svc)
    bundle, keys, dest = (tmp_path / name for name in ("bundle", "keys", "restore"))
    key_backup.export(svc.cfg, keys, PW)
    expected = disaster.create(svc, bundle)
    assert expected["draft_references"] == 2
    recovered = disaster.recover(bundle, keys, PW, dest)
    assert recovered["draft_reference_sha256"] == expected["draft_reference_sha256"]
    unpack = disaster._unpack
    monkeypatch.setattr(disaster, "_unpack", lambda *a: dict(unpack(*a), draft_reference_sha256="0" * 64))
    with pytest.raises(StorageError, match="описи"):
        disaster.recover(bundle, keys, PW, dest, apply=True)
    assert not dest.exists()


def test_snapshot_lost_after_checks_before_publication(services, tmp_path, monkeypatch):
    arc = Archive(services, _acc(services), "sieve")
    arc.publish("source", {}, {}, None)
    snapshot = disaster.snapshots.make_snapshot

    def changed(*args, **kwargs):
        value = snapshot(*args, **kwargs)
        arc.root.rename(tmp_path / "gone")
        return value

    monkeypatch.setattr(disaster.snapshots, "make_snapshot", changed)
    with pytest.raises(StorageError, match="изменился при упаковке"):
        disaster.create(services, tmp_path / "package")
    assert not (tmp_path / "package").exists()
