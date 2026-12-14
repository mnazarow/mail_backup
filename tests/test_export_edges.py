"""Изолированные проверки пограничных ситуаций движков экспорта."""
import os
import sys
import zipfile
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from mailarchiver.errors import ExportError, JobCancelled, PstEngineError
from mailarchiver.export import base
from mailarchiver.export.base import MailItem
from mailarchiver.export.pst_aspose import AsposePstExportEngine


def test_zip_files_success_and_failure_keep_previous_result(tmp_path):
    files = [tmp_path / f"part{i}.pst" for i in range(2)]
    for f in files:
        f.write_bytes(f.name.encode())
    output = str(tmp_path / "mail.zip")
    size = base.zip_files([str(p) for p in files], output, arc_root="parts")
    assert size == os.path.getsize(output)
    with zipfile.ZipFile(output) as z:
        assert z.namelist() == ["parts/part0.pst", "parts/part1.pst"]
        assert z.read(z.namelist()[1]) == files[1].read_bytes()
    before = Path(output).read_bytes()
    cancel = iter([False, True])
    with pytest.raises(JobCancelled):
        base.zip_files(files, output, cancel_cb=lambda: next(cancel))
    assert Path(output).read_bytes() == before and not Path(output + ".part").exists()
    files[1].unlink()
    with pytest.raises(ExportError):
        base.zip_files(files, output)
    assert Path(output).read_bytes() == before and not Path(output + ".part").exists()


def test_zip_directory_does_not_publish_missing_or_linked_files(tmp_path):
    folder = tmp_path / "export"
    out = str(tmp_path / "export.zip")
    with pytest.raises(ExportError):
        base.zip_directory(str(folder), out)
    assert not Path(out).exists()
    folder.mkdir()
    (folder / "mail.eml").write_bytes(b"Message")
    base.zip_directory(str(folder), out)
    with zipfile.ZipFile(out) as z:
        assert z.read("export/mail.eml") == b"Message"
    (folder / "link.eml").symlink_to(tmp_path / "export.zip")
    with pytest.raises(ExportError):
        base.zip_directory(str(folder), out)
    (folder / "link.eml").unlink()
    (folder / "link").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ExportError):
        base.zip_directory(str(folder), out)
    assert not Path(out + ".part").exists()


def test_zip_missing_parent_preserves_original_error(tmp_path):
    output = tmp_path / "missing" / "archive.zip"
    with pytest.raises(FileNotFoundError) as error:
        base.zip_files([], str(output))
    assert error.value.filename == str(output) + ".part"
    assert not output.exists()


def test_folder_and_path_validation(tmp_path, monkeypatch):
    assert base.ExportEngine.available() == (True, "")
    with pytest.raises(NotImplementedError):
        base.ExportEngine().export([], str(tmp_path))
    assert base.folder_to_fs("") == "INBOX"
    assert base.folder_to_fs(r"One\Two//") == os.path.join("One", "Two")
    folder = tmp_path / "mail"
    folder.mkdir()
    assert base.safe_export_path(str(folder), "A", "x.eml") == str(folder / "A" / "x.eml")
    with pytest.raises(ExportError):
        base.safe_export_path(str(folder), "..", "file")

    def different_devices(*a):
        raise ValueError("different drives")

    with monkeypatch.context() as m:
        m.setattr(base.os.path, "commonpath", different_devices)
        with pytest.raises(ExportError):
            base.safe_export_path(str(folder), "x.eml")


@pytest.fixture
def aspose(tmp_path, monkeypatch):
    """Минимальные модули Aspose. Внешняя библиотека и её лицензия не используются."""
    state = SimpleNamespace(paths=[], messages=[], calls=[], versions=[], disposed=0, stored=b"!BDN...",
                            fail_close=False, fail_create=False, licensed=False)
    modules = {}
    for name in ("aspose", "aspose.email", "aspose.email.storage", "aspose.email.storage.pst", "aspose.email.mapi"):
        modules[name] = module = ModuleType(name)
        monkeypatch.setitem(sys.modules, name, module)
        if "." in name:
            parent, child = name.rsplit(".", 1)
            setattr(modules[parent], child, module)

    class License:
        def set_license(self, path):
            if Path(path).read_bytes() != b"stub":
                raise ValueError("bad input")
            state.licensed = True

    class Folder:
        def __init__(self, name):
            self.name = name

        def add_sub_folder(self, name):
            state.calls.append(name)
            if name.startswith("existing") or name == "invalid":
                raise ValueError("folder exists")
            return Folder(name)

        def get_sub_folder(self, name):
            if name == "invalid":
                raise ValueError("folder missing")
            return Folder(name)

        def add_message(self, item):
            if item == b"broken":
                raise ValueError("unreadable message")
            state.messages.append((self.name, item))

    class Store:
        @staticmethod
        def create(path, version):
            if state.fail_create:
                raise ValueError("bad store")
            state.versions.append(version)
            result = Store()
            result.path, result.root_folder = Path(path), Folder("root")
            return result

        def dispose(self):
            state.disposed += 1
            if state.fail_close:
                raise ValueError("write failed")
            if state.stored is not None:
                self.path.write_bytes(state.stored)

    class MapiMessage:
        @staticmethod
        def load(path):
            state.paths.append(path)
            raw = Path(path).read_bytes()
            if raw == b"fallback":
                raise ValueError("old API")
            return raw

        @staticmethod
        def from_mail_message(mail):
            return b"converted " + mail

    modules["aspose.email"].MailMessage = SimpleNamespace(load=lambda p: Path(p).read_bytes())
    modules["aspose.email"].License = License
    modules["aspose.email.storage.pst"].PersonalStorage = Store
    modules["aspose.email.storage.pst"].FileFormatVersion = SimpleNamespace(ANSI=1, UNICODE=2)
    modules["aspose.email.mapi"].MapiMessage = MapiMessage
    state.opts = {"tmp_dir": str(tmp_path)}
    state.output = str(tmp_path / "out" / "mail.pst")
    state.engine = AsposePstExportEngine()
    return state


def test_aspose_without_runtime(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "aspose", None)
    monkeypatch.setitem(sys.modules, "aspose.email", None)
    assert AsposePstExportEngine.available()[0] is False
    with pytest.raises(PstEngineError):
        AsposePstExportEngine().export([], str(tmp_path / "mail.pst"))


def test_aspose_reports_only_written_messages_and_cleans_up(aspose):
    assert aspose.engine.available()[0] is True
    progress, written = [], []
    items = [MailItem("existing/x", b"test"), MailItem("existing/x", b"broken"),
             MailItem("existing/y", b"fallback")] + [MailItem("existing/x", b"ok")] * 18
    opts = dict(aspose.opts, item_written=lambda i, part: written.append((i, part)))
    result = aspose.engine.export(items, aspose.output, options=opts, progress_cb=lambda *p: progress.append(p),
                                  total_hint=len(items))
    assert aspose.versions == [2] and result.warning
    assert aspose.calls == ["existing", "x", "y"]
    assert result.count == len(aspose.messages) == 20 and result.errors == 1
    assert written == [(i, 1) for i in range(len(items)) if i != 1]
    assert result.bytes_written == len(aspose.stored)
    assert "unreadable" in result.error_details[0] and len(progress) == 2
    assert aspose.messages[1] == ("y", b"converted fallback")
    assert aspose.disposed == 1 and len(set(aspose.paths)) == len(items)
    assert not any(os.path.exists(path) for path in aspose.paths)


def test_aspose_license_errors_and_cancellation(aspose, tmp_path):
    path = tmp_path / "fixture.txt"
    aspose.opts.update(pst_format="ansi", aspose_license_path=str(path))
    for content in (None, b"bad"):
        if content:
            path.write_bytes(content)
        with pytest.raises(PstEngineError):
            aspose.engine.export([], aspose.output, options=aspose.opts)
    path.write_bytes(b"stub")
    result = aspose.engine.export([MailItem("test", b"x")], aspose.output, options=aspose.opts,
                                  cancel_cb=lambda: True)
    assert aspose.licensed and not result.warning and aspose.versions == [1]
    assert result.count == 0 and not aspose.messages and aspose.disposed == 1


@pytest.mark.parametrize("failure", ["empty", "missing", "write", "folder", "create"])
def test_aspose_unfinished_file_is_not_success(aspose, failure):
    if failure == "empty":
        aspose.stored = b""
    if failure == "missing":
        aspose.stored = None
    aspose.fail_close = failure == "write"
    aspose.fail_create = failure == "create"
    item = MailItem("invalid" if failure == "folder" else "Inbox", b"content")
    with pytest.raises(PstEngineError):
        aspose.engine.export([item], aspose.output, options=aspose.opts)
    assert aspose.disposed == int(failure != "create")
    assert not any(os.path.exists(path) for path in aspose.paths)


@pytest.mark.parametrize("already_removed", [True, False])
def test_aspose_stops_if_temporary_mail_cannot_be_removed(aspose, monkeypatch, already_removed):
    unlink = os.unlink

    def cleanup(path, *args, **kwargs):
        if path in aspose.paths:
            if not already_removed:
                raise PermissionError("read-only")
            unlink(path)
        return unlink(path, *args, **kwargs)

    items = [MailItem("Inbox", b"one"), MailItem("Inbox", b"two")]
    with monkeypatch.context() as m:
        m.setattr(os, "unlink", cleanup)
        if already_removed:
            result = aspose.engine.export(items, aspose.output, options=aspose.opts)
            assert result.count == 2 and not any(os.path.exists(p) for p in aspose.paths)
        else:
            with pytest.raises(PstEngineError, match="временный файл"):
                aspose.engine.export(items, aspose.output, options=aspose.opts)
            assert len(aspose.paths) == 1
    if not already_removed:
        assert Path(aspose.paths[0]).read_bytes() == b"one"
        unlink(aspose.paths[0])
    assert aspose.disposed == 1
