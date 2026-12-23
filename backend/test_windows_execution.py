"""Offline tests of the Windows execution-directory contract, with Win32 calls faked."""
import ctypes
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

import windows_execution as win


class AbsoluteWindowsPath(PureWindowsPath):
    def absolute(self):
        assert self.is_absolute()
        return self


@pytest.mark.parametrize("value,expected", [
    (r"C:\work\repo", r"\\?\C:\work\repo"),
    (r"\\server\share\repo", r"\\?\UNC\server\share\repo"),
    (r"\\?\C:\work\repo", r"\\?\C:\work\repo"),
])
def test_filesystem_path_preserves_windows_path_kind(monkeypatch, value, expected):
    monkeypatch.setattr(win, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(win, "Path", AbsoluteWindowsPath)
    assert str(win.filesystem_path(value)) == expected


class ApiFunction:
    def __init__(self, call):
        self.call = call

    def __call__(self, *args):
        return self.call(*args)


def fake_win32(monkeypatch, root, outcomes, conversion=True, create_real=True):
    """Model Win32's success/retry/error contract; never call native security APIs."""
    monkeypatch.setattr(win, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(win.tempfile, "gettempdir", lambda: str(root))
    errors = [0]
    trace = {"acl": [], "created": [], "freed": []}

    def convert(acl, revision, pointer, _size):
        trace["acl"].append((acl, revision))
        pointer._obj.value = 42
        errors[0] = 5
        return conversion

    def create(path, attributes):
        attrs = attributes._obj
        assert attrs.nLength == ctypes.sizeof(type(attrs))
        assert attrs.lpSecurityDescriptor == 42
        assert not attrs.bInheritHandle
        target = Path(path)
        assert target.parent == root
        trace["created"].append(target)
        outcome = outcomes.pop(0)
        if outcome == 0:
            if create_real:
                target.mkdir()
            return True
        errors[0] = outcome
        return False

    kernel = SimpleNamespace(CreateDirectoryW=ApiFunction(create),
                             LocalFree=ApiFunction(lambda descriptor: trace["freed"].append(descriptor.value)))
    advapi = SimpleNamespace(ConvertStringSecurityDescriptorToSecurityDescriptorW=ApiFunction(convert))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: {"kernel32": kernel, "advapi32": advapi}[name], raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: errors[0], raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda error: OSError(error, "simulated Win32 failure"), raising=False)
    return trace


def test_private_windows_directory_retries_collision_and_releases_descriptor(monkeypatch, tmp_path):
    root = tmp_path.resolve()
    trace = fake_win32(monkeypatch, root, [183, 0])
    created = win.private_execution_directory("nightops-")
    assert created == trace["created"][-1]
    assert created.is_dir()
    assert created.parent == root
    assert len(created.name) == len("nightops-") + 16
    assert len(trace["created"]) == 2
    assert trace["acl"] == [("D:P(A;OICI;FA;;;OW)", 1)]
    assert trace["freed"] == [42]
    assert win.validate_execution_directory(created, "nightops-") == created


@pytest.mark.parametrize("outcomes,error", [([5], OSError), ([183] * 10, FileExistsError)])
def test_private_windows_directory_fails_closed_and_frees_descriptor(monkeypatch, tmp_path, outcomes, error):
    trace = fake_win32(monkeypatch, tmp_path.resolve(), list(outcomes))
    with pytest.raises(error):
        win.private_execution_directory("nightops-")
    assert len(trace["created"]) == len(outcomes)
    assert trace["freed"] == [42]


def test_private_windows_directory_stops_when_acl_conversion_fails(monkeypatch, tmp_path):
    trace = fake_win32(monkeypatch, tmp_path.resolve(), [], conversion=False)
    with pytest.raises(OSError, match="simulated Win32 failure"):
        win.private_execution_directory("nightops-")
    assert trace["created"] == []
    assert trace["freed"] == []
    assert trace["acl"][0][0] == "D:P(A;OICI;FA;;;OW)"


def test_private_windows_directory_rejects_invalid_temp_root(monkeypatch, tmp_path):
    unavailable = tmp_path / "not-created"
    monkeypatch.setattr(win, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(win.tempfile, "gettempdir", lambda: str(unavailable))
    with pytest.raises(OSError):
        win.private_execution_directory("nightops-")
    too_long = tmp_path / ("x" * 120)
    too_long.mkdir()
    monkeypatch.setattr(win.tempfile, "gettempdir", lambda: str(too_long))
    with pytest.raises(OSError, match="unavailable or too long"):
        win.private_execution_directory("nightops-")


def test_validation_refuses_missing_misnamed_and_misplaced_directories(monkeypatch, tmp_path):
    root = tmp_path.resolve()
    monkeypatch.setattr(win.tempfile, "gettempdir", lambda: str(root))
    with pytest.raises(ValueError, match="unavailable or replaced"):
        win.validate_execution_directory(root / "missing", "nightops-")
    wrong = root / "nightops-not_hex"
    wrong.mkdir()
    with pytest.raises(ValueError, match="Invalid execution"):
        win.validate_execution_directory(wrong, "nightops-")
    elsewhere = wrong / ("nightops-" + "a" * 16)
    elsewhere.mkdir()
    with pytest.raises(ValueError, match="Invalid execution"):
        win.validate_execution_directory(elsewhere, "nightops-")
