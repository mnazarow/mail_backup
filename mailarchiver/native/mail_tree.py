"""Безопасные пути копий внутри одного изолированного дерева восстановления."""
from __future__ import annotations

import unicodedata

from .transport import require

GMAIL_FLAGS = ("UNREAD", "STARRED")


class Tree:
    def __init__(self, root, doc, structure, item_id, delimiter):
        self.root = root
        self.delimiter = delimiter
        self.gmail = doc["provider"] == "gmail"
        self.all = {root}
        self.selected = {root}
        self.routes: dict[str, list[str]] = {}
        if structure:
            require(len(delimiter) == 1 and delimiter not in root, "Не подходит разделитель дерева IMAP.")
            layout = doc.get("layout", [])
            require(len({tuple(path) for path in layout}) == len(layout),
                    "В снимке встречаются папки с одинаковым путём.")
            for path in layout:
                self._path(path, not item_id)
        for key, item in doc["items"].items():
            selected = not item_id or item_id == key
            paths = [root]
            if self.gmail:
                ids = item.get("metadata", {}).get("labelIds", [])
                if structure:
                    labels = item.get("labels", [])
                    require(len(ids) == len(labels), "Нет названий меток Gmail. Создайте новый снимок.")
                    paths.extend(self._path(name.split("/"), selected)
                                 for lid, name in zip(ids, labels) if lid not in GMAIL_FLAGS)
                require(len(set(paths)) == len(paths) and len(paths) + len(set(GMAIL_FLAGS) & set(ids)) <= 100,
                        "Повтор или слишком много меток для одного письма Gmail.")
            elif structure:
                paths = [self._path(item.get("folders"), selected)]
            self.routes[key] = paths
        require(len({unicodedata.normalize("NFC", p).casefold() for p in self.all}) == len(self.all),
                "В снимке есть неразличимые имена папок или меток.")

    def _path(self, parts, selected):
        require(isinstance(parts, list) and parts, "В снимке не указан путь папки.")
        path = self.root
        for part in parts:
            require(isinstance(part, str) and part.strip() == part and part not in ("", ".", "..")
                    and not any(ord(ch) < 32 or ord(ch) == 127 for ch in part)
                    and self.delimiter not in part and (self.gmail or not set(part) & {"%", "*"}),
                    "Имя папки или метки нельзя безопасно перенести. Попробуйте без --structure.")
            path += self.delimiter + part
            self.all.add(path)
            if selected:
                self.selected.add(path)
        return path

    def missing(self, existing):
        return sorted(self.selected.difference(existing), key=lambda s: (s.count(self.delimiter), s))
