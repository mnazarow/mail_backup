"""Снимки и восстановление при изменениях источника между запросами."""
import base64
from xml.etree import ElementTree as ET

import pytest
from test_relink_retention import _account, _raw

from mailarchiver.errors import ValidationError
from mailarchiver.native import Archive, backup, dav, ews, sieve


@pytest.mark.parametrize("case", ["move", "moving", "rename", "version", "wrong-key", "no-key"])
def test_exchange_whole_mailbox_stability(services, monkeypatch, case):
    acc = _account(services, host="exchange.example.test")
    archive = Archive(services, acc.id, "ews")
    attempts = 0
    fetched = []
    ns = "{" + ews.NS["t"] + "}"

    def find(api, kind, parent):
        nonlocal attempts
        if kind == "Folder":
            attempts += 1
            for fid in ("A", "B"):
                folder = ET.Element(ns + "Folder")
                ET.SubElement(folder, ns + "DisplayName").text = (
                    f"B{attempts}" if case == "rename" and fid == "B" else fid)
                yield folder, fid, "v1"
        else:
            # В первый проход письмо уходит из B сразу после обхода A.
            wanted = "B" if case == "moving" and attempts % 2 else "A"
            if case == "move" and attempts == 1:
                return
            if f'Id="{wanted}"' in parent:
                version = str(attempts) if case == "version" else None if case == "no-key" else "1"
                yield None, "mail", version

    def get(api, operation, body):
        assert operation == "GetItem"
        fetched.append(attempts)
        result = ET.Element("result")
        items = ET.SubElement(result, "{" + ews.NS["m"] + "}Items")
        item = ET.SubElement(items, ns + "Message")
        ident = ET.SubElement(item, ns + "ItemId", Id="mail")
        if case != "no-key":
            ident.set("ChangeKey", str(attempts) if case == "version" else "2" if case == "wrong-key" else "1")
        ET.SubElement(item, ns + "MimeContent").text = base64.b64encode(_raw(1)).decode()
        return result

    monkeypatch.setattr(ews, "_find", find)
    monkeypatch.setattr(ews, "_call", get)
    if case in ("move", "no-key"):
        assert backup(services, acc.id, "ews")["items"] == 1
        assert archive.load()["items"]["mail"]["folder_id"] == "A"
        assert (attempts, fetched) == ((3, [2]) if case == "move" else (2, [1, 2]))
    else:
        with pytest.raises(ValidationError, match="Повторите снимок"):
            backup(services, acc.id, "ews")
        assert attempts == (1 if case == "wrong-key" else ews.MAX_PASSES)
        assert not archive.snapshots()


@pytest.mark.parametrize("provider", ["caldav", "carddav"])
def test_changed_dav_listing_does_not_advance_snapshot(services, monkeypatch, provider):
    archive = Archive(services, _account(services).id, provider)
    state = iter([[("first", '"v1"')], [("first", '"v2"')]])
    monkeypatch.setattr(dav, "_resources", lambda api, provider: next(state))
    with pytest.raises(ValidationError, match="изменились"):
        dav.backup(archive, None, {"items": {"first": {"etag": '"v1"'}}})


def test_sieve_changed_body_blocked_before_publication_and_activation(services):
    archive = Archive(services, _account(services).id, "sieve")

    class Client:
        def __init__(self):
            self.raw = iter([b"keep;", b"discard;"])

        def get(self, name):
            return next(self.raw)

        def inventory(self):
            return {"rules": False}

        def activate(self, name):
            pytest.fail("Сервер успел подменить правила")

    with pytest.raises(ValidationError, match="изменились"):
        sieve.backup(archive, Client())
    items = {"rules": archive.put(b"keep;", active=True)}
    with pytest.raises(ValidationError, match="изменились"):
        sieve.restore(archive, Client(), items, True, True)
