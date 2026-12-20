"""Offline tests; commits are confined to temporary test repositories."""
import hashlib
import os
import subprocess
from types import SimpleNamespace
import pytest

try:
    from backend import repair_workspace as repair
except ModuleNotFoundError:
    import repair_workspace as repair

RepairWorkspace = repair.RepairWorkspace
WorkspaceError = repair.WorkspaceError


def test_git_failure_diagnostics_are_sanitized(tmp_path, monkeypatch):
    private = b"private-value-that-must-not-appear"
    def fail(*args, **kwargs):
        return SimpleNamespace(returncode=128, stderr=b"fatal: Filename too long: " + private)
    monkeypatch.setattr(repair.subprocess, "run", fail)
    with pytest.raises(WorkspaceError) as error:
        repair._git(tmp_path, "worktree", "add", private.decode())
    message = str(error.value)
    assert "category=path_too_long" in message
    assert "exit=128" in message
    assert "cwd_chars=" in message and "longest_arg_chars=" in message
    assert private.decode() not in message
    assert str(tmp_path) not in message


def test_git_start_path_length_error_is_sanitized(tmp_path, monkeypatch):
    import errno
    def fail(*args, **kwargs):
        raise OSError(errno.ENAMETOOLONG, "private path")
    monkeypatch.setattr(repair.subprocess, "run", fail)
    with pytest.raises(WorkspaceError, match="Git could not start: path_too_long") as error:
        repair._git(tmp_path, "worktree", "list")
    assert "private path" not in str(error.value)


def test_git_error_category_does_not_guess_path_length(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        return SimpleNamespace(returncode=1, stderr=b"some unrelated error")
    monkeypatch.setattr(repair.subprocess, "run", fail)
    with pytest.raises(WorkspaceError, match="category=other"):
        repair._git(tmp_path, "worktree", "list")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30).stdout.decode().strip()


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "repository"
    repo.mkdir()
    git(repo, "init")
    (repo / "src").mkdir()
    (repo / "src" / "main.py").write_text("value = 1\n", encoding="utf-8")
    (repo / "src" / "config.py").write_text("value = 1\n", encoding="utf-8")
    (repo / "outside.py").write_text("outside = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "initial")
    return repo, git(repo, "rev-parse", "HEAD")


def make_workspace(repository, tmp_path, **kwargs):
    return RepairWorkspace(repository[0], repository[1], ["src"], parent=tmp_path, **kwargs)


def test_patch_generation_cleanup_and_original_unchanged(repository, tmp_path):
    repo, base = repository
    original = repo / "src" / "main.py"
    original.write_text("local = 99\n", encoding="utf-8")
    workspace = make_workspace(repository, tmp_path)
    path = workspace.create_workspace()
    assert git(path, "rev-parse", "HEAD") == base
    detached = subprocess.run(["git", "-C", str(path), "symbolic-ref", "-q", "HEAD"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    assert detached.returncode == 1
    (path / "src" / "main.py").write_text("value = 2\n", encoding="utf-8")
    assert workspace.inspect_changes() == ["src/main.py"]
    patch = workspace.generate_patch()
    assert b"-value = 1" in patch and b"+value = 2" in patch
    assert workspace.validate_patch(patch) == hashlib.sha256(patch).hexdigest()
    with pytest.raises(WorkspaceError):
        workspace.validate_patch(patch + b"tampered")
    workspace.cleanup_workspace()
    assert not path.exists()
    assert original.read_text(encoding="utf-8") == "local = 99\n"
    assert (workspace.directory / "state.json").is_file()
    assert workspace.events[-1]["event"] == "removed"


@pytest.mark.parametrize("representation", ["native", "forward"])
def test_registration_path_formats_and_spaces(repository, tmp_path, monkeypatch, representation):
    parent = tmp_path / "workspace parent with spaces"
    parent.mkdir()
    workspace = make_workspace(repository, parent)
    path = workspace.create_workspace()
    actual_git = repair._git
    registered_path = str(path) if representation == "native" else path.as_posix()

    def git_with_registration(directory, *args, **kwargs):
        if args == ("worktree", "list", "--porcelain", "-z"):
            return b"worktree " + os.fsencode(registered_path) + b"\0HEAD " + repository[1].encode() + b"\0detached\0\0"
        return actual_git(directory, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(repair, "_git", git_with_registration)
        workspace._assert_workspace()
    workspace.cleanup_workspace()


def test_wrong_worktree_registration_is_rejected(repository, tmp_path, monkeypatch):
    workspace = make_workspace(repository, tmp_path)
    workspace.create_workspace()
    other = tmp_path / "other registered worktree"
    other.mkdir()
    actual_git = repair._git

    def git_with_wrong_registration(directory, *args, **kwargs):
        if args == ("worktree", "list", "--porcelain", "-z"):
            return b"worktree " + os.fsencode(str(other)) + b"\0detached\0\0"
        return actual_git(directory, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(repair, "_git", git_with_wrong_registration)
        with pytest.raises(WorkspaceError, match="not registered"):
            workspace._assert_workspace()
    workspace.cleanup_workspace()


def test_recovery_preserves_identity_and_changes(repository, tmp_path):
    workspace = make_workspace(repository, tmp_path)
    path = workspace.create_workspace()
    (path / "src" / "main.py").write_text("value = 3\n", encoding="utf-8")
    patch = workspace.generate_patch()
    recovered = RepairWorkspace.recover(workspace.directory, repository[0])
    assert recovered.identity == workspace.identity
    assert recovered.base_commit == repository[1]
    assert recovered.patch_digest == hashlib.sha256(patch).hexdigest()
    assert recovered.validate_patch(patch) == workspace.patch_digest
    assert recovered.events[-1]["event"] == "patch_validated"
    recovered.cleanup_workspace()


def test_reject_invalid_base_allowlist_and_parent(repository, tmp_path):
    repo, base = repository
    with pytest.raises(WorkspaceError):
        RepairWorkspace(repo, "HEAD", ["src"], parent=tmp_path)
    for name in ("../src", "/src", "src/../outside.py", ".git", "src\\main.py"):
        with pytest.raises(WorkspaceError):
            RepairWorkspace(repo, base, [name], parent=tmp_path)
    with pytest.raises(WorkspaceError):
        RepairWorkspace(repo, base, ["src"], parent=repo)


@pytest.mark.parametrize("name,content", [
    ("outside.py", "outside = 2\n"),
    ("src/config.py", "value = 2\n"),
])
def test_reject_forbidden_changes(repository, tmp_path, name, content):
    workspace = make_workspace(repository, tmp_path)
    path = workspace.create_workspace()
    (path / name).write_text(content, encoding="utf-8")
    with pytest.raises(WorkspaceError):
        workspace.generate_patch()
    workspace.cleanup_workspace()


def test_reject_secret(repository, tmp_path):
    workspace = make_workspace(repository, tmp_path)
    path = workspace.create_workspace()
    key = "pass" + "word"
    value = chr(39).join(["", "".join(map(chr, range(65, 81))), ""]) #  + "x" * 16 + chr(39)
    (path / "src" / "main.py").write_text(key + " = " + value, encoding="utf-8")
    with pytest.raises(WorkspaceError):
        workspace.generate_patch()
    workspace.cleanup_workspace()


def test_reject_untracked_binary_and_oversized(repository, tmp_path):
    workspace = make_workspace(repository, tmp_path, max_patch_bytes=128)
    path = workspace.create_workspace()
    extra = path / "src" / "extra.py"
    extra.write_text("new = 1\n", encoding="utf-8")
    with pytest.raises(WorkspaceError):
        workspace.generate_patch()
    extra.unlink()
    changed = path / "src" / "main.py"
    changed.write_bytes(b"\x00binary")
    with pytest.raises(WorkspaceError):
        workspace.generate_patch()
    changed.write_text("x" * 129, encoding="utf-8")
    with pytest.raises(WorkspaceError):
        workspace.generate_patch()
    workspace.cleanup_workspace()


def test_reject_symlink_escape(repository, tmp_path):
    workspace = make_workspace(repository, tmp_path)
    path = workspace.create_workspace()
    changed = path / "src" / "main.py"
    changed.unlink()
    changed.symlink_to(repository[0] / "outside.py")
    with pytest.raises(WorkspaceError):
        workspace.generate_patch()
    workspace.cleanup_workspace()
    assert (repository[0] / "outside.py").read_text(encoding="utf-8") == "outside = 1\n"
