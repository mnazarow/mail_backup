"""Закрытый HTTP-клиент. Не накапливает журнал тел, URL, токенов синхронизации."""
from __future__ import annotations

import base64
import json
from typing import TypeVar
from urllib.parse import urlsplit
from xml.etree import ElementTree

from ..errors import MailArchiverError, ValidationError
from ..mailservers.http import ApiLog, HttpClient
from ..models import AuthType


class Quiet(ApiLog):
    def add(self, call):
        pass


_T = TypeVar("_T")
_INCOMPLETE = "Некорректный или неполный ответ источника."


def require(ok, message=_INCOMPLETE):
    if not ok:
        raise ValidationError(message)


def required(value: _T | None) -> _T:
    if value is None:
        raise ValidationError(_INCOMPLETE)
    return value


def decode64(value: str, *, url=False) -> bytes:
    require(isinstance(value, str) and value)
    if not url:
        value = "".join(value.split())
    try:
        return base64.b64decode(value + ("=" * (-len(value) % 4)), altchars=b"-_" if url else None, validate=True)
    except ValueError as exc:
        raise ValidationError("Повреждено тело письма в base64.") from exc


def xml(data):
    require(b"<!DOCTYPE" not in data.upper() and b"<!ENTITY" not in data.upper() and b"\x00" not in data)
    return ElementTree.fromstring(data)


def basic(account, username=""):
    require(account.auth_type == AuthType.PASSWORD and account.password,
            "Для этого источника нужен ящик с паролем.")
    return "Basic " + base64.b64encode(f"{username or account.username}:{account.password}".encode()).decode()


class Transport:
    def __init__(self, base, authorization):
        p = urlsplit(base)
        require(p.scheme == "https" and p.hostname and not p.username and not p.password
                and not p.fragment and not p.query, "Для копирования нужен адрес HTTPS.")
        self.client = HttpClient(base, api=Quiet(), timeout=90)
        self.base = p
        self.auth = authorization
        self.check_cancel = None

    def check_link(self, path):
        parts = urlsplit(path)
        require(parts.scheme == self.base.scheme and parts.netloc == self.base.netloc
                and not parts.fragment and parts.path.startswith(self.base.path.rstrip("/") + "/"),
                "Ссылка продолжения выходит за пределы сервера API.")

    def request(self, path, *, method="GET", headers=None, expect=(200,), **kw):
        if self.check_cancel:
            self.check_cancel()
        if not path.startswith("/"):
            self.check_link(path)
        auth = self.auth()
        result = self.client.request(method, path, headers={**(headers or {}), "Authorization": auth},
                                     expect=range(100, 600), log_body=False, log_url="[native]", **kw)
        if result.status not in expect:
            raise MailArchiverError(f"Источник ответил HTTP {result.status}.",
                                    retryable=result.status in (429, 502, 503, 504))
        length = result.headers.get("content-length")
        if length is not None:
            require(int(length) == len(result.body), "Источник вернул не все байты объекта.")
        return result

    def document(self, path, **kw):
        response = self.request(path, **kw)
        if response.status in (404, 410):
            return None
        data = json.loads(response.body)
        require(isinstance(data, dict))
        return data
