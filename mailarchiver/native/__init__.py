"""Нативные снимки почты, коллекций DAV и сценариев Sieve."""
from __future__ import annotations

from ..errors import ValidationError
from . import acl, cloud, dav, ews, sieve
from .archive import Archive, digest, encode
from .transport import require


def _connect(svc, account, provider):
    if provider in ("gmail", "graph"):
        return cloud.connection(svc, account, provider)
    if provider == "ews":
        return ews.connection(account)
    if provider == "sieve":
        return sieve.connection(svc, account)
    if provider == "acl":
        return acl.connection(svc, account)
    return dav.connection(svc, account, provider)


def backup(svc, account_id, provider, *, full=False, cancelled=None):
    """Снять отдельную версию. Не влияет на готовность к очистке оригиналов."""
    archive = Archive(svc, account_id, provider, cancelled=cancelled)
    archive.check_cancel()
    acc = svc.require_account(archive.account, need_secret=True)
    api, identity = _connect(svc, acc, provider)
    if provider not in ("sieve", "acl"):
        api.check_cancel = archive.check_cancel
    source = digest(encode(identity))
    ids = archive.snapshots()
    last = ids[-1] if ids else None
    previous: dict[str, dict] = {"items": {}, "state": {}}
    if last and not full:
        doc = archive.load(last)
        if doc["source"] == source:
            previous = doc
    if provider == "graph":
        items, state = cloud.graph(archive, api, acc, previous)
    elif provider == "gmail":
        items, state = cloud.gmail(archive, api, previous)
    elif provider == "ews":
        items, state = ews.backup(archive, api, acc, previous)
    elif provider == "sieve":
        with sieve.session(acc, api) as client:
            items, state = sieve.backup(archive, client)
    elif provider == "acl":
        items, state = acl.backup(archive, api)
    else:
        items, state = dav.backup(archive, api, previous)
    fresh = svc.require_account(archive.account, need_secret=True)
    require(_connect(svc, fresh, provider)[1] == identity, "Источник изменился при копировании.")
    result = archive.publish(source, items, state, last)
    svc.db.add_audit("system", "native_backup", f"{provider} #{account_id} {result['snapshot']} {len(items)}")
    return result


def restore(svc, account_id, provider, *, snapshot=None, apply=False, activate=False,
            confirm="", item_id="", retry_uncertain=False, structure=False):
    """Сверить с источником. Записывать только отсутствующие объекты и только с apply."""
    if provider in ("gmail", "graph"):
        from .mail_restore import restore_mail
        require(not activate, "Активация применима только к Sieve.")
        return restore_mail(svc, Archive(svc, account_id, provider), snapshot, apply=apply,
                            confirm=confirm, item_id=item_id, retry_uncertain=retry_uncertain, structure=structure)
    if (provider not in ("caldav", "carddav", "sieve") or (activate and provider != "sieve")
            or confirm or structure or retry_uncertain):
        raise ValidationError("Проверьте источник и параметры восстановления.")
    archive = Archive(svc, account_id, provider)
    doc = archive.load(snapshot)
    items = doc["items"]
    if item_id:
        require(item_id in items, "В снимке нет объекта с указанным идентификатором.")
        items = {item_id: items[item_id]}
    acc = svc.require_account(archive.account, need_secret=True)
    api, identity = _connect(svc, acc, provider)
    require(doc["source"] == digest(encode(identity)), "Ящик или источник изменился. Восстановление остановлено.")
    for item in items.values():
        archive.read(item)
    if apply:
        svc.db.add_audit("system", "native_restore_start",
                         f"{provider} #{account_id} {doc['snapshot']} activate={activate}")
    if provider == "sieve":
        with sieve.session(acc, api) as client:
            result = sieve.restore(archive, client, items, apply, activate)
    else:
        result = dav.restore(archive, api, items, apply)
    if apply:
        svc.db.add_audit("system", "native_restore_done",
                         f"{provider} #{account_id} {doc['snapshot']} {result['written']}")
    return {**archive.summary(doc), **result, "selected": len(items), "dry_run": not apply}
