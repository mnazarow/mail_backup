"""Перемещение письма в обе стороны между двумя запросами delta."""
import pytest

from mailarchiver.errors import ValidationError
from mailarchiver.native import Archive, backup
from mailarchiver.native.transport import Transport
from test_native import cloud_account, response
from test_relink_retention import _raw


@pytest.mark.parametrize("move", ["to-earlier", "to-later", "delayed", "duplicate", "churn", "renamed"])
def test_graph_move(services, monkeypatch, move):
    acc = cloud_account(services, "m365")
    archive = Archive(services, acc.id, "graph")
    owner = "/users/shared%40example.test"
    root = owner + "/mailFolders"
    base = "https://graph.microsoft.com/v1.0/"
    phase = "initial"
    early = move in ("to-earlier", "delayed", "churn", "renamed")
    checks = []

    def query(self, path, **params):
        if path == root:
            label = "new" if move == "renamed" and phase == "move" and checks else "B"
            return {"value": [{"id": f, "childFolderCount": 0, "displayName": name}
                              for f, name in (("a", "A"), ("b", label))]}
        assert params["headers"]["Prefer"] == 'IdType="ImmutableId"'
        if path == owner + "/messages/m":
            assert move == "delayed"
            return {"id": "m"}
        values = []
        if path.startswith(root):
            fid = path.removeprefix(root + "/").split("/")[0]
            if (fid == "b") == early:
                values = [{"id": "m"}]
        else:
            fid = path.removeprefix(base)
            if phase == "move":
                checks.append(fid)
                if not early and fid == "b" and checks.count(fid) == 1:
                    values = [{"id": "m"}]
                if move == "to-later" and fid == "a" and checks.count(fid) == 2:
                    values = [{"id": "m", "@removed": {}}]
                if early and fid == "b" and checks.count(fid) == 1:
                    values = [{"id": "m", "@removed": {}}]
                if move == "to-earlier" and fid == "a" and checks.count(fid) == 2:
                    values = [{"id": "m"}]
                if move == "churn" and fid == "a":
                    values = [{"id": "m", "changeKey": str(len(checks))}]
        return {"value": values, "@odata.deltaLink": base + fid}

    def mime(self, path, **params):
        assert path == owner + "/messages/m/$value"
        return response(_raw(1))

    monkeypatch.setattr(Transport, "document", query)
    monkeypatch.setattr(Transport, "request", mime)
    old = backup(services, acc.id, "graph")
    phase = "move"
    if move.startswith("to-"):
        assert backup(services, acc.id, "graph")["items"] == 1
        assert archive.load()["items"]["m"]["folder_id"] == ("a" if early else "b")
        assert archive.load(old["snapshot"])["items"]["m"]["folder_id"] == ("b" if early else "a")
    else:
        with pytest.raises(ValidationError, match="Повторите снимок"):
            backup(services, acc.id, "graph")
        assert archive.snapshots() == [old["snapshot"]]
