"""Полные коллекции CalDAV и CardDAV. Содержимое из GET сохраняется без преобразований."""
from __future__ import annotations

from urllib.parse import unquote, urljoin, urlsplit
from xml.etree.ElementTree import Element

from .. import webmail_dav
from .transport import Transport, basic, require, required, xml

NS = webmail_dav.NS
PROPS = (b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/><d:getetag/></d:prop></d:propfind>')
TYPES = {"caldav": ("calendar", "c:calendar", b"VCALENDAR", "text/calendar"),
         "carddav": ("addressbook", "a:addressbook", b"VCARD", "text/vcard")}


class Collection(Transport):
    collection: str


def connection(svc, acc, provider):
    settings = webmail_dav.settings(svc, acc)
    source = settings.get("url", "")
    href = settings.get(TYPES[provider][0], "")
    require(source and href, "Сначала выберите календарь или адресную книгу в разделе «Почта».")
    if "://" not in source:
        source = "https://" + source
    url = urlsplit(href)
    require(webmail_dav._origin(source) == webmail_dav._origin(href) and url.scheme == "https"
            and not url.query and not url.fragment and not url.username and not url.password,
            "Адрес коллекции не совпадает с настроенным источником HTTPS.")
    username = settings.get("username") or acc.username
    api = Collection("https://" + url.netloc, lambda: basic(acc, username))
    api.collection = href.rstrip("/") + "/"
    return api, [api.collection, username, acc.username]


def _path(api, href):
    require(href and "\\" not in href and not any(ord(c) < 32 for c in href))
    url = urljoin(api.collection, href)
    api.check_link(url)
    parts = urlsplit(url)
    require(not parts.query and not parts.fragment)
    base = urlsplit(api.collection).path
    if parts.path.rstrip("/") == base.rstrip("/"):
        return ""
    require(parts.path.startswith(base), "Путь вне коллекции DAV.")
    name = parts.path[len(base):]
    decoded = unquote(name)
    require(decoded not in ("", ".", "..") and "/" not in decoded and "\\" not in decoded
            and not any(ord(c) < 32 for c in decoded), "Недопустимое имя объекта DAV.")
    return url


def _resources(api, provider):
    response = api.request(api.collection, method="PROPFIND", data=PROPS, expect=(207,), idempotent=True,
                           headers={"Depth": "1", "Content-Type": "application/xml", "Accept": "application/xml"})
    root = xml(response.body)
    require(root.tag == "{DAV:}multistatus")
    found = False
    seen = set()
    for record in root.findall("d:response", NS):
        url = _path(api, record.findtext("d:href", namespaces=NS))
        require(url not in seen and record.find("d:status", NS) is None)
        seen.add(url)
        props: dict[str, Element] = {}
        for prop in record.findall("d:propstat", NS):
            code = prop.findtext("d:status", default="", namespaces=NS).split()
            require(len(code) >= 2 and code[1] in ("200", "404"), "Часть коллекции DAV недоступна.")
            if code[1] == "200":
                props.update((child.tag, child) for child in prop.findall("d:prop/*", NS))
        resource_type = required(props.get("{DAV:}resourcetype"))
        if not url:
            require(resource_type.find(TYPES[provider][1], NS) is not None, "Проверьте тип коллекции DAV.")
            found = True
            continue
        require(resource_type.find("d:collection", NS) is None, "Вложенная коллекция DAV не поддерживается.")
        etag = props.get("{DAV:}getetag")
        yield url, (etag.text or "").strip() if etag is not None else ""
    require(found, "В ответе нет самой коллекции DAV.")


def backup(archive, api, previous):
    items = {}
    marker = TYPES[archive.provider][2]
    resources = dict(_resources(api, archive.provider))
    for url, etag in resources.items():
        prior = previous["items"].get(url)
        strong = etag.startswith('"') and etag.endswith('"')
        if strong and prior and etag == prior["etag"]:
            items[url] = prior
            continue
        response = api.request(url, headers={"If-Match": etag} if strong else {})
        body = response.body.strip().upper()
        require(body.startswith(b"BEGIN:" + marker) and body.endswith(b"END:" + marker),
                "Коллекция DAV вернула неполный объект.")
        require(not strong or response.headers.get("etag", etag) == etag)
        items[url] = archive.put(response.body, etag=etag)
    require(resources == dict(_resources(api, archive.provider)),
            "Состав или версии объектов DAV изменились. Повторите снимок.")
    return items, {}


def restore(archive, api, items, apply):
    # Только создание. If-None-Match защищает и при изменении коллекции после проверки.
    missing, conflicts = [], 0
    for key, item in items.items():
        url = _path(api, key)
        require(url and url == key)
        current = api.request(url, expect=(200, 404))
        if current.status == 404:
            missing.append(url)
        elif current.body != archive.read(item):
            conflicts += 1
    written = 0
    if apply:
        for url in missing:
            raw = archive.read(items[url])
            api.request(url, method="PUT", data=raw, expect=(200, 201, 204),
                        headers={"If-None-Match": "*", "Content-Type": TYPES[archive.provider][3] + "; charset=utf-8"})
            require(api.request(url).body == raw, "Сервер изменил объект DAV при записи. Проверьте его содержимое.")
            written += 1
    return {"missing": len(missing), "written": written, "conflicts": conflicts}
