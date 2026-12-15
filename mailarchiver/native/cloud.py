"""Exchange Online через Microsoft Graph и Google Workspace через Gmail API."""
from __future__ import annotations

from collections import deque
from typing import cast
from urllib.parse import quote

from ..mailservers import service
from ..mailservers.drivers.google import GoogleDriver
from ..mailservers.drivers.m365 import M365Driver
from .transport import Transport, decode64, require

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
IMMUTABLE = {"Prefer": 'IdType="ImmutableId"'}
MAX_PAGES = 100000
GRAPH_PASSES = 4


def connection(svc, acc, provider, *, gmail_scope=GMAIL_SCOPE):
    require(acc.server_id, "У ящика не выбрано подключение к почтовому серверу.")
    cfg = service.get(svc, acc.server_id)
    require(cfg.enabled and cfg.type == {"graph": "m365", "gmail": "google"}[provider],
            "Выберите включённое подключение соответствующего типа.")
    driver = service.driver(svc, cfg)
    if provider == "graph":
        # Делегированный общий ящик задаётся его собственным UPN.
        microsoft = cast(M365Driver, driver)
        client = Transport(microsoft.GRAPH_URL, lambda: "Bearer " + microsoft.token())
        return client, [cfg.id, cfg.settings["tenant_id"], acc.username]
    google = cast(GoogleDriver, driver)
    client = Transport(google.GMAIL_URL, lambda: "Bearer " + google.token(acc.username, gmail_scope))
    return client, [cfg.id, acc.username]


def _id(entry):
    value = entry["id"]
    require(isinstance(value, str) and value not in ("", ".", ".."))
    return value


def _page(seen, key):
    require(key not in seen and len(seen) < MAX_PAGES, "Зациклена или превышена постраничная выборка.")
    seen.add(key)


def _mime(raw):
    require(b"\n\n" in raw or b"\r\n\r\n" in raw, "В письме нет разделителя заголовков и тела.")
    return raw


def _folders(api, owner):
    queue: deque[tuple[str, list[str]]] = deque([(owner + "/mailFolders", [])])
    seen: set[str] = set()
    folders = set()
    while queue:
        path, parents = queue.popleft()
        params: dict[str, str] | None = {"includeHiddenFolders": "true",
                                         "$select": "id,displayName,childFolderCount"}
        while path:
            _page(seen, path)
            data = api.document(path, params=params)
            require(isinstance(data["value"], list))
            for entry in data["value"]:
                fid = _id(entry)
                require(fid not in folders and isinstance(entry["displayName"], str))
                folders.add(fid)
                names = [*parents, entry["displayName"]]
                if int(entry["childFolderCount"]) > 0:
                    queue.append((owner + "/mailFolders/" + quote(fid, safe="") + "/childFolders", names))
                yield fid, names
            path = data.get("@odata.nextLink")
            if path:
                api.check_link(path)
            params = None
    require(folders, "Microsoft Graph не вернул ни одной папки.")


def _delta(api, path, cursor):
    seen: set[str] = set()
    changes = {}
    url = cursor or path
    params = None if cursor else {"$select": "id,changeKey,receivedDateTime,isRead,isDraft,categories,flag"}
    while True:
        _page(seen, url)
        page = api.document(url, params=params, headers=IMMUTABLE, expect=(200, 410))
        if page is None:
            require(cursor, "Microsoft Graph отклонил начальную синхронизацию.")
            return _delta(api, path, None)
        require(isinstance(page["value"], list))
        for entry in page["value"]:
            changes[_id(entry)] = entry
        nxt, final = page.get("@odata.nextLink"), page.get("@odata.deltaLink")
        require(bool(nxt) != bool(final))
        api.check_link(nxt or final)
        if final:
            return changes, final, bool(cursor)
        url, params = nxt, None


def graph(archive, api, account, previous):
    owner = "/users/" + quote(account.username, safe="")
    prior: dict[str, dict[str, dict]] = {}
    for key, item in previous["items"].items():
        prior.setdefault(item["folder_id"], {})[key] = item
    folders = dict(_folders(api, owner))
    observed = set(previous["items"])
    state = {fid: url for fid, url in previous["state"].items() if fid in folders}
    # Дельта относится к конкретной папке. Если письмо переместили в уже пройденную
    # папку, UID может временно не быть ни в одной из них. Не публикуем эту стадию.
    for attempt in range(GRAPH_PASSES):
        changed = False
        for fid in folders:
            path = owner + "/mailFolders/" + quote(fid, safe="") + "/messages/delta"
            changes, state[fid], incremental = _delta(api, path, state.get(fid))
            if not incremental:
                prior[fid] = {}
                changed = True
            folder = prior.setdefault(fid, {})
            observed.update(changes)
            for mid, entry in changes.items():
                if "@removed" in entry:
                    if folder.pop(mid, None) is not None:
                        changed = True
                    continue
                if mid in folder and folder[mid]["metadata"] == entry:
                    continue
                raw = api.request(owner + "/messages/" + quote(mid, safe="") + "/$value",
                                  headers={**IMMUTABLE, "Accept": "*/*"}).body
                folder[mid] = archive.put(_mime(raw), metadata=entry, folder_id=fid)
                changed = True
        require(dict(_folders(api, owner)) == folders, "Дерево папок изменилось. Повторите снимок.")
        if attempt and not changed:
            break
    else:
        require(False, "Изменения Microsoft Graph не удалось согласовать. Повторите снимок.")
    items = {}
    for fid, names in folders.items():
        for mid, item in prior[fid].items():
            require(mid not in items, "Письмо оказалось в двух папках. Повторите снимок.")
            items[mid] = dict(item, folders=names)
    # Для удалённых из папки записей проверяем постоянный ID на уровне ящика.
    # Если сообщение ещё доступно, дельта целевой папки могла задержаться.
    for mid in sorted(observed.difference(items)):
        url = owner + "/messages/" + quote(mid, safe="")
        found = api.document(url, params={"$select": "id"}, headers=IMMUTABLE, expect=(200, 404))
        require(found is None, "Письмо переместили при копировании. Повторите снимок.")
    archive.layout = sorted(folders.values())
    return items, state


def _gmail_raw(api, archive, mid):
    data = api.document("/users/me/messages/" + quote(mid, safe=""), params={"format": "raw"})
    require(_id(data) == mid)
    raw = _mime(decode64(data.pop("raw"), url=True))
    return archive.put(raw, metadata=data)


def _gmail_list(api, archive):
    # Курсор берём ДО обхода. Все последующие изменения переиграются
    # в следующем запуске независимо от длительности первичного чтения.
    profile = api.document("/users/me/profile")
    cursor = profile["historyId"]
    require(str(cursor).isdigit())
    items = {}
    seen: set[str | None] = set()
    token = None
    while True:
        _page(seen, token)
        page = api.document("/users/me/messages", params={"includeSpamTrash": "true",
                            "maxResults": 500, "pageToken": token})
        for entry in page.get("messages", []):
            mid = _id(entry)
            items[mid] = _gmail_raw(api, archive, mid)
        token = page.get("nextPageToken")
        if not token:
            require(len(items) >= int(profile.get("messagesTotal", 0)), "Gmail вернул неполный список писем.")
            return items, {"historyId": cursor}


def _gmail_changes(archive, api, previous):
    cursor = previous["state"].get("historyId")
    if not cursor:
        return _gmail_list(api, archive)
    items = previous["items"].copy()
    seen: set[str | None] = set()
    changes = {}
    token = None
    while True:
        _page(seen, token)
        page = api.document("/users/me/history", params={"startHistoryId": cursor, "pageToken": token,
                            "maxResults": 500}, expect=(200, 404))
        if page is None:
            return _gmail_list(api, archive)
        for history in page.get("history", []):
            for message in history.get("messages", []):
                changes[_id(message)] = True
            for kind in ("messagesAdded", "labelsAdded", "labelsRemoved", "messagesDeleted"):
                for event in history.get(kind, []):
                    changes[_id(event["message"])] = kind != "messagesDeleted"
        token = page.get("nextPageToken")
        if not token:
            break
    final = page["historyId"]
    require(str(final).isdigit() and int(final) >= int(cursor))
    for mid, current in changes.items():
        if current:
            items[mid] = _gmail_raw(api, archive, mid)
        else:
            items.pop(mid, None)
    return items, {"historyId": final}


def gmail(archive, api, previous):
    items, state = _gmail_changes(archive, api, previous)
    listed = api.document("/users/me/labels")["labels"]
    labels = {_id(label): label["name"] for label in listed}
    require(len(labels) == len(listed), "Повтор идентификатора метки Gmail.")
    archive.layout = sorted(label["name"].split("/") for label in listed if label.get("type") == "user")
    for item in items.values():
        item["labels"] = [labels.get(key, key) for key in item["metadata"].get("labelIds", [])]
    return items, state
