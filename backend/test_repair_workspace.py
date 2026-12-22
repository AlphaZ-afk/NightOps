"""Offline tests; commits are confined to temporary test repositories."""
import hashlib
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
import pytest

try:
    from backend import repair_workspace as repair
except ModuleNotFoundError:
    import repair_workspace as repair

RepairWorkspace = repair.RepairWorkspace
WorkspaceError = repair.WorkspaceError


@pytest.mark.parametrize('winerror,retries', [(32, 3), (33, 3), (5, 1), (None, 1)])
def test_atomic_replace_retries_only_confirmed_windows_lock_errors(tmp_path, monkeypatch, winerror, retries):
    calls = []
    def locked(*args):
        calls.append(args)
        error = PermissionError(13, 'private filesystem information')
        if winerror is not None:
            error.winerror = winerror
        raise error
    monkeypatch.setattr(repair.os, 'replace', locked)
    monkeypatch.setattr(repair.time, 'sleep', lambda delay: None)
    with pytest.raises(OSError):
        repair._replace_with_retry(tmp_path / 'source', tmp_path / 'target')
    assert len(calls) == retries


@pytest.mark.parametrize('stage', ['worktree_modification', 'patch_generation', 'patch_validation', 'checkpoint_persistence'])
def test_stage_errors_are_classified_without_private_exception_text(stage):
    @repair._stage(stage)
    def fail():
        raise PermissionError(13, 'private path and credential')
    with pytest.raises(WorkspaceError) as captured:
        fail()
    assert captured.value.stage == stage and captured.value.category == 'permission_denied'
    assert 'private' not in str(captured.value)


def test_git_stage_retains_operation_and_validation_context():
    @repair._stage('patch_validation')
    def fail():
        raise WorkspaceError('Git failed', stage='git_operation', category='other', operation='apply')
    with pytest.raises(WorkspaceError) as captured:
        fail()
    assert captured.value.stage == 'git_operation' and captured.value.operation == 'apply'
    assert captured.value.context_stage == 'patch_validation'


def test_checkpoint_detects_concurrent_change_before_retry(repository, tmp_path, monkeypatch):
    repo, base = repository
    workspace = RepairWorkspace(repo, base, ['src/main.py'], parent=tmp_path)
    workspace.create_workspace()
    state = workspace.directory / 'state.json'
    original = state.read_bytes()
    events = list(workspace.events)
    replace = repair.os.replace
    attempts = []
    def conflict(source, destination):
        attempts.append(1)
        state.write_bytes(b'concurrent change')
        error = PermissionError(13, 'private')
        error.winerror = 32
        raise error
    monkeypatch.setattr(repair.os, 'replace', conflict)
    monkeypatch.setattr(repair.time, 'sleep', lambda delay: None)
    try:
        with pytest.raises(WorkspaceError) as captured:
            workspace._save('example')
        assert captured.value.stage == 'checkpoint_persistence'
        assert captured.value.category == 'validation_failed'
        assert len(attempts) == 1 and state.read_bytes() == b'concurrent change'
        assert workspace.events == events
    finally:
        monkeypatch.setattr(repair.os, 'replace', replace)
        state.write_bytes(original)
        workspace.cleanup_workspace()


def test_git_does_not_inherit_provider_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv('GROQ_API_KEY', 'example-provider-secret')
    monkeypatch.setenv('SONAR_TOKEN', 'example-sonar-secret')
    def inspect(*args, **kwargs):
        assert 'GROQ_API_KEY' not in kwargs['env']
        assert 'SONAR_TOKEN' not in kwargs['env']
        return SimpleNamespace(returncode=0, stdout=b'ok', stderr=b'')
    monkeypatch.setattr(repair.subprocess, 'run', inspect)
    assert repair._git(tmp_path, 'rev-parse') == b'ok'


def test_git_enables_long_paths_without_inheriting_configuration(tmp_path, monkeypatch):
    def inspect(args, **kwargs):
        assert args[:7] == ['git', '-c', 'core.hooksPath=' + os.devnull,
                           '-c', 'core.fsmonitor=false', '-c', 'core.longpaths=true']
        assert kwargs['env']['GIT_CONFIG_GLOBAL'] == os.devnull
        assert kwargs['env']['GIT_NO_LAZY_FETCH'] == '1'
        return SimpleNamespace(returncode=0, stdout=b'ok', stderr=b'')
    monkeypatch.setattr(repair.subprocess, 'run', inspect)
    assert repair._git(tmp_path, 'worktree', 'list') == b'ok'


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


def test_windows_git_dir_too_big_is_classified_without_leaking_paths(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        return SimpleNamespace(returncode=128, stderr=b"fatal: '$GIT_DIR' too big: private path")
    monkeypatch.setattr(repair.subprocess, 'run', fail)
    with pytest.raises(WorkspaceError) as error:
        repair._git(tmp_path, 'worktree', 'add')
    assert error.value.category == 'path_too_long'
    assert error.value.operation == 'worktree'
    assert 'private path' not in str(error.value)


def test_windows_subprocess_denial_diagnostic_does_not_claim_sandbox_cause(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        return SimpleNamespace(returncode=128, stderr=b'sh.exe: fatal error - NtCreateDirectoryObject 0xC0000022 private path')
    monkeypatch.setattr(repair.subprocess, 'run', fail)
    with pytest.raises(WorkspaceError) as error:
        repair._git(tmp_path, 'clone', '--local')
    assert error.value.category == 'process_isolation_denied'
    assert error.value.operation == 'clone'
    assert 'private path' not in str(error.value)
    try:
        from backend.worker_orchestrator import failure_diagnostic
    except ModuleNotFoundError:
        from worker_orchestrator import failure_diagnostic
    assert failure_diagnostic(error.value) == {'stage': 'git_operation', 'category': 'process_isolation_denied', 'operation': 'clone'}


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


def test_local_clone_is_independent_and_pinned(repository, tmp_path, monkeypatch):
    source, base = repository
    destination = tmp_path / 'private-clone'
    original_git = repair._git
    calls = []
    def capture(directory, *args, **kwargs):
        calls.append(args)
        return original_git(directory, *args, **kwargs)
    monkeypatch.setattr(repair, '_git', capture)
    repair._clone_private_repository(source, destination, base)
    clone = next(args for args in calls if args[0] == 'clone')
    assert '--local' in clone and '--no-hardlinks' in clone and '--no-local' not in clone
    assert git(destination, 'rev-parse', '--verify', base + '^{commit}') == base
    source_objects = source / '.git' / 'objects'
    destination_objects = destination / '.git' / 'objects'
    copied = [p for p in source_objects.rglob('*') if p.is_file() and (destination_objects / p.relative_to(source_objects)).is_file()]
    assert copied
    assert all(not os.path.samefile(p, destination_objects / p.relative_to(source_objects)) for p in copied)
    repair._validate_local_object_store(destination, private=True)


def test_local_clone_failure_does_not_fallback(repository, tmp_path, monkeypatch):
    source, base = repository
    attempts = []
    def fail(directory, *args, **kwargs):
        attempts.append(args)
        raise WorkspaceError('Git unavailable', stage='git_operation', category='process_isolation_denied', operation='clone')
    monkeypatch.setattr(repair, '_git', fail)
    with pytest.raises(WorkspaceError) as error:
        repair._clone_private_repository(source, tmp_path / 'clone', base)
    assert error.value.category == 'process_isolation_denied'
    assert len(attempts) == 1 and attempts[0][:4] == ('clone', '--local', '--no-hardlinks', '--no-checkout')


def test_local_object_store_rejects_alternates_and_common_redirect(repository, tmp_path):
    source, _ = repository
    info = source / '.git' / 'objects' / 'info'
    info.mkdir(exist_ok=True)
    alternate = info / 'alternates'
    alternate.write_text(str(tmp_path), encoding='utf-8')
    with pytest.raises(WorkspaceError, match='alternates'):
        repair._validate_local_object_store(source)
    alternate.unlink()
    common = source / '.git' / 'commondir'
    common.write_text(str(tmp_path), encoding='utf-8')
    with pytest.raises(WorkspaceError, match='common directory'):
        repair._validate_local_object_store(source)


@pytest.fixture
def single_object_store(tmp_path):
    repo = tmp_path / 'object-store'
    objects = repo / '.git' / 'objects'
    objects.mkdir(parents=True)
    item = objects / 'object'
    item.write_bytes(b'independent object')
    return repo, item


def test_private_store_uses_fresh_stat_when_direntry_link_count_is_zero(single_object_store, monkeypatch):
    repo, item = single_object_store
    actual_scandir, actual_stat = os.scandir, os.stat
    calls = []
    class Entries:
        def __init__(self, path):
            self.inner = actual_scandir(path)
        def __enter__(self):
            self.inner.__enter__()
            return self
        def __exit__(self, *args):
            return self.inner.__exit__(*args)
        def __iter__(self):
            for entry in self.inner:
                info = entry.stat(follow_symlinks=False)
                # Reproduce Windows' DirEntry metadata without changing real os.stat.
                fake = SimpleNamespace(st_mode=info.st_mode, st_nlink=0,
                                       st_file_attributes=getattr(info, 'st_file_attributes', 0))
                yield SimpleNamespace(path=entry.path, stat=lambda **kwargs: fake)
    def fresh(path, *args, **kwargs):
        if Path(path) == item and kwargs.get('follow_symlinks') is False:
            calls.append(path)
        return actual_stat(path, *args, **kwargs)
    monkeypatch.setattr(repair.os, 'scandir', Entries)
    monkeypatch.setattr(repair.os, 'stat', fresh)
    repair._validate_local_object_store(repo, private=True)
    assert calls


@pytest.mark.parametrize('link_count', [0, None, 2])
def test_private_store_rejects_unknown_or_multiple_fresh_link_counts(single_object_store, monkeypatch, link_count):
    repo, item = single_object_store
    actual_stat = os.stat
    def fresh(path, *args, **kwargs):
        result = actual_stat(path, *args, **kwargs)
        if Path(path) == item and kwargs.get('follow_symlinks') is False:
            return SimpleNamespace(st_mode=result.st_mode, st_nlink=link_count,
                                   st_file_attributes=getattr(result, 'st_file_attributes', 0))
        return result
    monkeypatch.setattr(repair.os, 'stat', fresh)
    with pytest.raises(WorkspaceError, match='not independent'):
        repair._validate_local_object_store(repo, private=True)


@pytest.fixture
def writable_hardlink_store(tmp_path):
    source = tmp_path / 'writable-repo'
    objects = source / '.git' / 'objects'
    objects.mkdir(parents=True)
    loose = objects / 'object'
    loose.write_bytes(b'writable hardlink fixture')
    link = objects / 'hardlinked-object'
    try:
        os.link(loose, link)
    except OSError as exc:
        pytest.fail(f'Cannot create a hardlink in the dedicated writable fixture: {exc}')
    assert os.stat(loose, follow_symlinks=False).st_nlink == 2
    return source


def test_local_object_store_rejects_hardlinked_private_objects(writable_hardlink_store):
    with pytest.raises(WorkspaceError, match='not independent'):
        repair._validate_local_object_store(writable_hardlink_store, private=True)


def test_local_object_store_rejects_linked_objects(repository, tmp_path):
    source, _ = repository
    loose = next(p for p in (source / '.git' / 'objects').rglob('*') if p.is_file())
    link = source / '.git' / 'objects' / 'linked-object'
    try:
        link.symlink_to(loose)
    except OSError as exc:
        if os.name == 'nt' and getattr(exc, 'winerror', None) == 1314:
            pytest.skip('Windows symbolic-link privilege unavailable (WinError 1314)')
        raise
    with pytest.raises(WorkspaceError, match='Unsafe repository'):
        repair._validate_local_object_store(source)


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


@pytest.mark.skipif(os.name != 'nt', reason='Windows private execution mapping')
def test_windows_execution_mapping_recovers_and_rejects_repository_replacement(repository, tmp_path):
    workspace = make_workspace(repository, tmp_path)
    path = workspace.create_workspace()
    assert workspace.mirrored
    assert workspace.git_repo == workspace.directory / 'repo'
    assert workspace.directory.parent == repair.Path(repair.tempfile.gettempdir()).resolve()
    (path / 'src' / 'main.py').write_text('value = 3\n', encoding='utf-8')
    patch = workspace.generate_patch()
    recovered = RepairWorkspace.recover(workspace.directory, repository[0])
    assert recovered.repo == repository[0].resolve()
    assert recovered.parent == tmp_path.resolve()
    assert recovered.git_repo == workspace.git_repo
    assert recovered.validate_patch(patch) == hashlib.sha256(patch).hexdigest()
    alternates = recovered.git_repo / '.git' / 'objects' / 'info' / 'alternates'
    alternates.parent.mkdir(exist_ok=True)
    alternates.write_text(str(repository[0]), encoding='utf-8')
    with pytest.raises(WorkspaceError, match='alternates'):
        recovered._assert_workspace()
    alternates.unlink()
    recovered.git_repo = repository[0].resolve()
    with pytest.raises(WorkspaceError, match='repository unavailable or replaced'):
        recovered._assert_workspace()
    recovered.git_repo = workspace.git_repo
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
    try:
        changed.symlink_to(repository[0] / "outside.py")
    except OSError as exc:
        if os.name == 'nt' and getattr(exc, 'winerror', None) == 1314:
            workspace.cleanup_workspace()
            pytest.skip('Windows symbolic-link privilege unavailable (WinError 1314)')
        raise
    with pytest.raises(WorkspaceError):
        workspace.generate_patch()
    workspace.cleanup_workspace()
    assert (repository[0] / "outside.py").read_text(encoding="utf-8") == "outside = 1\n"
