"""Чтение почтовых папок локального Exchange через EWS с HTTPS и Basic."""
from __future__ import annotations

from xml.sax.saxutils import escape, quoteattr

from .cloud import _mime
from .transport import Transport, basic, decode64, require, required, xml

NS = {"s": "http://schemas.xmlsoap.org/soap/envelope/",
      "m": "http://schemas.microsoft.com/exchange/services/2006/messages",
      "t": "http://schemas.microsoft.com/exchange/services/2006/types"}
ENDPOINT = "/EWS/Exchange.asmx"
MAX_PASSES = 4


def connection(acc):
    require(acc.host and all(ch.isalnum() or ch in ".-" for ch in acc.host),
            "Укажите имя узла EWS в поле сервера ящика.")
    return Transport("https://" + acc.host, lambda: basic(acc)), [acc.host, acc.username]


def _call(api, operation, body, traversal=""):
    attr = f' Traversal="{traversal}"' if traversal else ""
    data = (f'<s:Envelope xmlns:s="{NS["s"]}" xmlns:m="{NS["m"]}" xmlns:t="{NS["t"]}">'
            '<s:Header><t:RequestServerVersion Version="Exchange2013"/></s:Header>'
            f'<s:Body><m:{operation}{attr}>{body}</m:{operation}></s:Body></s:Envelope>').encode()
    response = api.request(ENDPOINT, method="POST", data=data, idempotent=True,
                           headers={"Content-Type": "text/xml; charset=utf-8", "Accept": "text/xml",
                                    "SOAPAction": f'"{NS["m"]}/{operation}"'})
    messages = xml(response.body).findall(f"s:Body/m:{operation}Response/m:ResponseMessages/*", NS)
    require(len(messages) == 1 and messages[0].get("ResponseClass") == "Success"
            and messages[0].findtext("m:ResponseCode", namespaces=NS) == "NoError",
            f"Exchange не выполнил {operation}. Снимок не сохранён.")
    return messages[0]


def _find(api, kind, parent):
    offset, observed = 0, set()
    shape = "Default" if kind == "Folder" else "IdOnly"
    for _ in range(100000):
        response = _call(api, "Find" + kind, (
            f"<m:{kind}Shape><t:BaseShape>{shape}</t:BaseShape></m:{kind}Shape>"
            f'<m:IndexedPage{kind}View MaxEntriesReturned="500" Offset="{offset}" BasePoint="Beginning"/>'
            f"<m:ParentFolderIds>{parent}</m:ParentFolderIds>"),
            "Deep" if kind == "Folder" else "Shallow")
        root = response.find("m:RootFolder", NS)
        require(root is not None)
        for node in root.findall(f"t:{kind}s/*", NS):
            ident = node.find(f"t:{kind}Id", NS)
            require(ident is not None and ident.get("Id") and ident.get("Id") not in observed,
                    "Во время чтения Exchange изменилась страница. Повторите снимок.")
            observed.add(ident.get("Id"))
            yield node, ident.get("Id"), ident.get("ChangeKey")
        if root.get("IncludesLastItemInRange") in ("true", "1"):
            require(len(observed) == int(root.attrib["TotalItemsInView"]), "Неполная выборка Exchange.")
            return
        next_offset = int(root.attrib["IndexedPagingOffset"])
        require(next_offset > offset)
        offset = next_offset
    require(False, "Слишком много страниц Exchange.")


def _scan(archive, api, parent, previous):
    folders = {}
    for node, fid, key in _find(api, "Folder", parent):
        if node.tag != "{" + NS["t"] + "}Folder":
            continue
        folder_class = node.findtext("t:FolderClass", default="", namespaces=NS)
        if not folder_class or folder_class.lower().startswith("ipf.note"):
            owner = node.find("t:ParentFolderId", NS)
            folders[fid] = (node.findtext("t:DisplayName", default="", namespaces=NS),
                            owner.get("Id") if owner is not None else None, key)
    require(folders, "Exchange не вернул почтовых папок.")
    items = {}
    for fid, (name, _, _) in folders.items():
        for _, mid, version in _find(api, "Item", f"<t:FolderId Id={quoteattr(fid)}/>"):
            require(mid not in items)
            prior = previous.get(mid)
            if version and prior and prior["change_key"] == version:
                items[mid] = dict(prior, folder_id=fid, folder=name)
                continue
            response = _call(api, "GetItem",
                             "<m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>"
                             "<t:IncludeMimeContent>true</t:IncludeMimeContent></m:ItemShape>"
                             f"<m:ItemIds><t:ItemId Id={quoteattr(mid)}/></m:ItemIds>")
            node = required(response.find("m:Items/*", NS))
            ident = required(node.find("t:ItemId", NS))
            require(ident.get("Id") == mid and (not version or version == ident.get("ChangeKey")),
                    "Письмо Exchange изменилось при получении. Повторите снимок.")
            raw = _mime(decode64(node.findtext("t:MimeContent", namespaces=NS)))
            items[mid] = archive.put(raw, folder_id=fid, folder=name, change_key=ident.get("ChangeKey"))
    return folders, items


def backup(archive, api, acc, previous):
    parent = ('<t:DistinguishedFolderId Id="msgfolderroot"><t:Mailbox><t:EmailAddress>'
              + escape(acc.username) + '</t:EmailAddress></t:Mailbox></t:DistinguishedFolderId>')
    # Счётчики FindItem могут быть правильны в каждой папке, хотя письмо успели
    # перенести из ещё не прочитанной папки в уже пройденную. Сравниваем весь
    # ящик между двумя проходами этого запуска, включая пустые папки.
    prior_folders, prior = None, previous["items"]
    for _ in range(MAX_PASSES):
        folders, items = _scan(archive, api, parent, prior)
        if folders == prior_folders and items == prior:
            return items, {}
        prior_folders, prior = folders, items
    require(False, "Изменения Exchange не удалось согласовать. Повторите снимок.")
