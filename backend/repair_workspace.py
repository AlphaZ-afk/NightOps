"""Detached repair worktrees for trusted repositories; this is not a sandbox.

Never run untrusted code or a coding agent with this module as its only isolation.
Only already-tracked, explicitly allowed text source files may be changed.
Secret detection is heuristic and is not a substitute for a dedicated secret scanner.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from functools import wraps
from datetime import datetime, timezone

try:
    from .windows_execution import private_execution_directory, validate_execution_directory
except ImportError:
    from windows_execution import private_execution_directory, validate_execution_directory


class WorkspaceError(RuntimeError):
    """Sanitized failure; messages never contain raw OS or Git output."""
    def __init__(self, message, *, stage='workspace', category='validation_failed', operation=None):
        super().__init__(message)
        self.stage, self.category, self.operation, self.context_stage = stage, category, operation, None


def _os_category(exc):
    if getattr(exc, 'winerror', None) in (32, 33):
        return 'sharing_violation'
    if getattr(exc, 'winerror', None) == 206 or exc.errno == errno.ENAMETOOLONG:
        return 'path_too_long'
    if exc.errno in (errno.EACCES, errno.EPERM):
        return 'permission_denied'
    if exc.errno == errno.ENOSPC:
        return 'disk_full'
    return 'filesystem_error'


def _stage(stage):
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except WorkspaceError as exc:
                if exc.stage == 'workspace':
                    exc.stage = stage
                elif exc.context_stage is None and exc.stage != stage:
                    exc.context_stage = stage
                raise
            except OSError as exc:
                raise WorkspaceError('Workspace filesystem operation failed', stage=stage,
                                     category=_os_category(exc)) from None
        return wrapped
    return decorate


def _replace_with_retry(source, destination, *, before_retry=None):
    """Retry only explicit Windows sharing/lock violations, never generic access denied."""
    for attempt in range(3):
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            if getattr(exc, 'winerror', None) not in (32, 33) or attempt == 2:
                raise
            time.sleep(0.05 * (attempt + 1))
            if before_retry is not None:
                before_retry()


SOURCE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".css", ".html", ".md"}
FORBIDDEN_NAMES = {"dockerfile", "makefile", "justfile", "credentials", "secrets",
                   "config.py", "settings.py", "config.js", "config.ts"}
SECRET_PATTERN = re.compile(
    rb"-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY|OPENSSH PRIVATE KEY)-----"
    rb"|\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b"
    rb"|(?i:\b(?:api[_-]?key|secret|password|token)\b\s*[:=]\s*['\"][^'\"\r\n]{8,}['\"])"
)


def _git_failure_category(stderr: bytes) -> str:
    """Classify known failures without exposing Git output, paths or credentials."""
    text = stderr.lower()
    if any(marker in text for marker in (b"filename too long", b"file name too long",
                                         b"path too long", b"path name too long", b"'$git_dir' too big")):
        return "path_too_long"
    if b'ntcreatedirectoryobject' in text and b'0xc0000022' in text:
        return 'process_isolation_denied'
    if b'sharing violation' in text or b'being used by another process' in text:
        return 'reported_sharing_violation'
    if b"permission denied" in text or b"access is denied" in text:
        return "permission_denied"
    return "other"


def _git(directory: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    env = os.environ.copy()
    for name in list(env):
        if name.upper().startswith("GIT_") or re.search(r"(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)", name, re.I):
            env.pop(name)
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_NO_LAZY_FETCH="1")
    try:
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
             "-c", "core.longpaths=true",
             "-C", str(directory), *args], input=input_bytes, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=60, check=False, env=env,
        )
    except subprocess.TimeoutExpired:
        raise WorkspaceError("Git operation timed out", stage='git_operation', category='timeout', operation=args[0] if args else None) from None
    except OSError as exc:
        category = "path_too_long" if getattr(exc, "winerror", None) == 206 or exc.errno == errno.ENAMETOOLONG else "os_error"
        raise WorkspaceError("Git could not start: " + category, stage='git_operation', category=category, operation=args[0] if args else None) from None
    if result.returncode:
        # Do not include stderr or argument values: either can contain secrets.
        operation = args[0] if args and args[0] in {"clone", "worktree", "rev-parse", "diff", "ls-files", "ls-tree", "apply"} else "other"
        longest_arg = max((len(arg) for arg in args), default=0)
        raise WorkspaceError(
            f"Git {operation} failed (exit={result.returncode}, category={_git_failure_category(result.stderr)}, "
            f"cwd_chars={len(str(directory))}, longest_arg_chars={longest_arg})",
            stage='git_operation', category=_git_failure_category(result.stderr), operation=operation
        )
    return result.stdout


def _validate_local_object_store(repo: Path, *, private=False) -> None:
    """Reject redirects, alternates, and non-independent local clone objects."""
    def checked(path, directory):
        info = path.lstat()
        reparse = getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
        if reparse or stat.S_ISLNK(info.st_mode) or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
            raise WorkspaceError('Unsafe repository object storage')
        return info
    try:
        checked(repo, True)
        git_dir = repo / '.git'
        checked(git_dir, True)  # Gitfiles and redirected common directories are not supported.
        common = git_dir / 'commondir'
        if common.exists() or common.is_symlink():
            raise WorkspaceError('Repository common directory redirects are not permitted')
        objects = git_dir / 'objects'
        checked(objects, True)
        if objects.resolve(strict=True) != objects or git_dir.resolve(strict=True) != git_dir:
            raise WorkspaceError('Unsafe repository object storage')
        pending = [objects]
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    info = entry.stat(follow_symlinks=False)
                    if (stat.S_ISLNK(info.st_mode) or
                            getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
                        raise WorkspaceError('Unsafe repository object storage')
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(path)
                    elif not stat.S_ISREG(info.st_mode):
                        raise WorkspaceError('Unsafe repository object storage')
                    elif (path.parent.name == 'info' and path.name in ('alternates', 'http-alternates')) or path.suffix == '.promisor':
                        raise WorkspaceError('Repository object alternates are not permitted')
                    elif private:
                        # Windows DirEntry.stat may report an unavailable link count
                        # (zero); request fresh filesystem metadata instead.
                        current = os.stat(path, follow_symlinks=False)
                        if (not stat.S_ISREG(current.st_mode) or
                                getattr(current, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
                            raise WorkspaceError('Unsafe repository object storage')
                        if getattr(current, 'st_nlink', None) != 1:
                            raise WorkspaceError('Execution repository object is not independent')
    except OSError as exc:
        raise WorkspaceError('Repository object storage unavailable', stage='workspace_preparation',
                             category=_os_category(exc)) from None


def _clone_private_repository(source: Path, destination: Path, base_commit: str) -> None:
    _validate_local_object_store(source)
    _git(source, 'clone', '--local', '--no-hardlinks', '--no-checkout', '--', str(source), str(destination))
    _validate_local_object_store(source)
    _validate_local_object_store(destination, private=True)
    if _git(destination, 'rev-parse', '--verify', base_commit + '^{commit}').strip().decode('ascii') != base_commit:
        raise WorkspaceError('Base commit unavailable in execution repository')


def _relative_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise WorkspaceError("Invalid relative path")
    path = PurePosixPath(value)
    if (path.is_absolute() or str(path) != value or any(
        part in {"", ".", ".."} or part.startswith(".") or ":" in part for part in path.parts
    )):
        raise WorkspaceError("Unsafe relative path")
    return value


class RepairWorkspace:
    """Manage one recoverable, detached worktree under an operator-owned directory."""

    def __init__(self, repository: str | Path, base_commit: str, allowed_paths: list[str],
                 *, parent: str | Path | None = None, max_patch_bytes: int = 262144):
        supplied_repo = Path(repository)
        if os.name == 'nt':
            info = supplied_repo.lstat()
            if (stat.S_ISLNK(info.st_mode) or
                    getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
                raise WorkspaceError('Repository mapping cannot be a link')
        repo = supplied_repo.resolve(strict=True)
        if not repo.is_dir() or Path(os.fsdecode(_git(repo, "rev-parse", "--show-toplevel").rstrip(b"\r\n"))).resolve() != repo:
            raise WorkspaceError("Repository must be a Git working-tree root")
        if not isinstance(base_commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base_commit):
            raise WorkspaceError("Base commit must be a full lowercase object ID")
        if _git(repo, "rev-parse", "--verify", base_commit + "^{commit}").strip().decode("ascii") != base_commit:
            raise WorkspaceError("Base must identify a commit")
        if not allowed_paths:
            raise WorkspaceError("At least one allowed source path is required")
        self.allowed_paths = tuple(_relative_path(p) for p in allowed_paths)
        if type(max_patch_bytes) is not int or not 0 < max_patch_bytes <= 10_000_000:
            raise WorkspaceError("Invalid patch size limit")
        self.repo, self.base_commit = repo, base_commit
        self.git_repo = repo
        self.mirrored = False
        self.max_patch_bytes = max_patch_bytes
        self.parent = Path(parent or tempfile.gettempdir()).resolve(strict=True)
        if not self.parent.is_dir() or self.parent == repo or self.parent.is_relative_to(repo):
            raise WorkspaceError("Workspaces must be outside the repository")
        self.directory: Path | None = None
        self.path: Path | None = None
        self.identity = uuid.uuid4().hex
        self.events: list[dict] = []
        self.patch_digest: str | None = None

    @_stage('checkpoint_persistence')
    def _save(self, event: str) -> None:
        events = [*self.events, {"at": datetime.now(timezone.utc).isoformat(), "event": event}]
        state = {"version": 1, "id": self.identity, "repository": str(self.repo),
                 "base_commit": self.base_commit, "allowed_paths": list(self.allowed_paths),
                 "max_patch_bytes": self.max_patch_bytes, "patch_digest": self.patch_digest,
                 "requested_parent": str(self.parent), "mirrored": self.mirrored,
                 "events": events}
        destination = self.directory / 'state.json'
        tmp = self.directory / ('state-' + uuid.uuid4().hex + '.tmp')
        if tmp.is_symlink() or destination.is_symlink():
            raise WorkspaceError('Workspace state path was replaced')
        previous = destination.read_bytes() if destination.exists() else None
        payload = json.dumps(state).encode('utf-8')
        try:
            with tmp.open('xb') as stream:
                stream.write(payload)
            def recheck():
                if (tmp.is_symlink() or destination.is_symlink() or not tmp.is_file()
                        or tmp.read_bytes() != payload
                        or (destination.read_bytes() if destination.exists() else None) != previous):
                    raise WorkspaceError('Workspace state changed concurrently')
            recheck()
            _replace_with_retry(tmp, destination, before_retry=recheck)
            self.events = events
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def create_workspace(self) -> Path:
        if self.directory is not None:
            raise WorkspaceError("Workspace already initialized")
        if os.name == 'nt':
            # Git for Windows can reject a long $GIT_DIR even with core.longpaths.
            # A private local clone keeps both the Git directory and worktree short;
            # the original checkout remains the authoritative repository identity.
            self.directory = private_execution_directory('nightops-repair-')
            self.git_repo = self.directory / 'repo'
            self.mirrored = True
            self._save('creating')
            _clone_private_repository(self.repo, self.git_repo, self.base_commit)
        else:
            self.directory = Path(tempfile.mkdtemp(prefix="nightops-repair-", dir=self.parent)).resolve()
            self._save('creating')
        self.path = self.directory / "worktree"
        _git(self.git_repo, "worktree", "add", "--detach", "--", str(self.path), self.base_commit)
        self._assert_workspace()
        self._save("created")
        return self.path

    def _assert_workspace(self) -> None:
        if self.directory is None or self.path is None or self.directory.is_symlink() or self.path.is_symlink():
            raise WorkspaceError("Workspace unavailable or replaced")
        if self.directory.resolve() != self.directory or self.path.resolve() != self.path:
            raise WorkspaceError("Workspace path changed")
        if not self.path.is_dir():
            raise WorkspaceError("Workspace missing")
        if self.mirrored:
            try:
                validate_execution_directory(self.directory, 'nightops-repair-')
            except (ValueError, OSError) as exc:
                raise WorkspaceError('Execution directory mapping invalid') from exc
            if (self.git_repo != self.directory / 'repo' or self.git_repo.is_symlink()
                    or (self.git_repo / '.git').is_symlink()
                    or not (self.git_repo / '.git').is_dir()
                    or self.git_repo.resolve(strict=True) != self.git_repo):
                raise WorkspaceError('Execution repository unavailable or replaced')
            _validate_local_object_store(self.git_repo, private=True)
            if _git(self.git_repo, 'rev-parse', '--verify', self.base_commit + '^{commit}').strip().decode('ascii') != self.base_commit:
                raise WorkspaceError('Execution repository base changed')
        if _git(self.path, "rev-parse", "--verify", "HEAD").strip().decode("ascii") != self.base_commit:
            raise WorkspaceError("Workspace HEAD changed")
        registered = _git(self.git_repo, "worktree", "list", "--porcelain", "-z").split(b"\0")
        expected = self.path.resolve(strict=True)
        matches = False
        for field in registered:
            if not field.startswith(b"worktree "):
                continue
            try:
                candidate = Path(os.fsdecode(field[len(b"worktree "):]))
                if candidate.is_absolute() and candidate.resolve(strict=True) == expected:
                    matches = True
                    break
            except (OSError, RuntimeError, ValueError):
                # A stale or malformed registration must not authorize this workspace.
                continue
        if not matches:
            raise WorkspaceError("Workspace is not registered with the repository")

    @classmethod
    def recover(cls, directory: str | Path, repository: str | Path) -> "RepairWorkspace":
        supplied = Path(directory)
        if supplied.is_symlink():
            raise WorkspaceError("Recovery directory cannot be a symlink")
        directory = supplied.resolve(strict=True)
        if not directory.name.startswith("nightops-repair-") or not directory.is_dir():
            raise WorkspaceError("Invalid recovery directory")
        state_file = directory / "state.json"
        if state_file.is_symlink() or not state_file.is_file() or state_file.stat().st_size > 1_000_000:
            raise WorkspaceError("Invalid recovery state")
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            if state["version"] != 1 or Path(state["repository"]).resolve() != Path(repository).resolve(strict=True):
                raise ValueError("repository mismatch")
            mirrored = state.get('mirrored', False)
            if type(mirrored) is not bool:
                raise ValueError('invalid execution mapping')
            if mirrored:
                validate_execution_directory(directory, 'nightops-repair-')
            parent = state.get('requested_parent', str(directory.parent))
            obj = cls(repository, state["base_commit"], state["allowed_paths"],
                      parent=parent, max_patch_bytes=state["max_patch_bytes"])
            obj.mirrored = mirrored
            obj.git_repo = directory / 'repo' if mirrored else obj.repo
            if not re.fullmatch(r"[0-9a-f]{32}", state["id"]) or not isinstance(state["events"], list):
                raise ValueError("invalid state")
            obj.identity, obj.events = state["id"], state["events"]
            obj.patch_digest = state["patch_digest"]
        except (KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise WorkspaceError("Invalid recovery state") from exc
        obj.directory, obj.path = directory, directory / "worktree"
        obj._assert_workspace()
        obj._save("recovered")
        return obj

    def proposal_source(self, name: str) -> tuple[str, str]:
        """Read an exact authorized tracked file from the registered worktree."""
        self._assert_workspace()
        name = _relative_path(name)
        if name not in self.allowed_paths:
            raise WorkspaceError('Proposal target is not explicitly authorized')
        relative = PurePosixPath(name)
        if (relative.suffix.lower() not in SOURCE_SUFFIXES
                or any(part.lower() in FORBIDDEN_NAMES for part in relative.parts)
                or any(word in relative.name.lower() for word in ('secret', 'credential', 'password', '.config.'))):
            raise WorkspaceError('Proposal target is forbidden')
        target = self.path
        for part in relative.parts:
            target = target / part
            if target.is_symlink():
                raise WorkspaceError('Symlinks are not permitted')
        if not target.is_file() or not target.resolve(strict=True).is_relative_to(self.path):
            raise WorkspaceError('Proposal target unavailable')
        tracked = _git(self.path, 'ls-tree', '-z', self.base_commit, '--', name)
        if not (tracked.startswith(b'100644 blob ') or tracked.startswith(b'100755 blob ')):
            raise WorkspaceError('Proposal target is not a tracked regular file')
        content = target.read_bytes()
        if len(content) > min(self.max_patch_bytes, 32768) or b'\0' in content or SECRET_PATTERN.search(content):
            raise WorkspaceError('Proposal source is unsafe or too large')
        try:
            text = content.decode('utf-8')
        except UnicodeDecodeError:
            raise WorkspaceError('Proposal source must be UTF-8') from None
        return text, hashlib.sha256(content).hexdigest()

    def baseline_source(self, name: str) -> tuple[str, str]:
        """Read bounded, authorized source from the immutable base commit."""
        self.proposal_source(name)  # Revalidate workspace, path, and tracked regular file.
        name = _relative_path(name)
        spec = self.base_commit + ':' + name
        try:
            size = int(_git(self.path, 'cat-file', '-s', spec).strip())
        except ValueError:
            raise WorkspaceError('Invalid baseline source size') from None
        if size < 0 or size > min(self.max_patch_bytes, 32768):
            raise WorkspaceError('Baseline source is too large')
        content = _git(self.path, 'cat-file', 'blob', spec)
        if len(content) != size or b'\0' in content or SECRET_PATTERN.search(content):
            raise WorkspaceError('Baseline source is unsafe')
        try:
            return content.decode('utf-8'), hashlib.sha256(content).hexdigest()
        except UnicodeDecodeError:
            raise WorkspaceError('Baseline source must be UTF-8') from None

    @_stage('worktree_modification')
    def apply_proposal(self, name: str, original: str, replacement: str, source_digest: str) -> str:
        """Apply one validated exact replacement without writing the original checkout."""
        if (not isinstance(original, str) or not original or not isinstance(replacement, str)
                or not isinstance(source_digest, str) or not re.fullmatch(r'[0-9a-f]{64}', source_digest)
                or original == replacement):
            raise WorkspaceError('Invalid proposal')
        text, digest = self.proposal_source(name)
        if digest != source_digest or text.count(original) != 1:
            raise WorkspaceError('Stale or ambiguous proposal')
        updated = text.replace(original, replacement, 1).encode('utf-8')
        if (len(updated) > self.max_patch_bytes or len(original.encode('utf-8')) + len(replacement.encode('utf-8')) > self.max_patch_bytes
                or b'\0' in updated or SECRET_PATTERN.search(updated)):
            raise WorkspaceError('Replacement is unsafe or too large')
        target = self.path.joinpath(*PurePosixPath(name).parts)
        mode = target.stat().st_mode
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.nightops-', delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(updated)
            os.chmod(temporary, mode & 0o777)
            # Revalidate after writing the temporary file, before replacing the target.
            _, current_digest = self.proposal_source(name)
            if current_digest != source_digest:
                raise WorkspaceError('Proposal source changed')
            def recheck():
                if temporary.is_symlink() or not temporary.is_file() or temporary.read_bytes() != updated:
                    raise WorkspaceError('Replacement temporary file changed')
                if self.proposal_source(name)[1] != source_digest:
                    raise WorkspaceError('Proposal source changed')
            recheck()
            _replace_with_retry(temporary, target, before_retry=recheck)
            temporary = None
            return self.validate_patch(self.generate_patch())
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def inspect_changes(self) -> list[str]:
        self._assert_workspace()
        # Include ignored files: an untracked file must never disappear from review.
        if _git(self.path, "ls-files", "--others", "-z"):
            raise WorkspaceError("Untracked files are not permitted")
        raw = _git(self.path, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                   "--name-only", "-z", self.base_commit, "--")
        try:
            paths = [item.decode("utf-8") for item in raw.split(b"\0") if item]
        except UnicodeDecodeError as exc:
            raise WorkspaceError("Non-UTF-8 path") from exc
        if _git(self.path, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                "--summary", self.base_commit, "--"):
            raise WorkspaceError("File creation, deletion, and mode changes are not permitted")
        for name in paths:
            _relative_path(name)
            p = PurePosixPath(name)
            if (not any(name == a or name.startswith(a + "/") for a in self.allowed_paths)
                    or p.suffix.lower() not in SOURCE_SUFFIXES
                    or any(part.lower() in FORBIDDEN_NAMES for part in p.parts)
                    or any(word in p.name.lower() for word in ("secret", "credential", "password", ".config."))):
                raise WorkspaceError("Change outside allowed source paths")
            current = self.path
            for part in p.parts:
                current = current / part
                if current.is_symlink():
                    raise WorkspaceError("Symlinks are not permitted in changed paths")
            if not current.is_file() or not current.resolve().is_relative_to(self.path):
                raise WorkspaceError("Changed file is missing or outside the workspace")
            baseline = _git(self.path, "ls-tree", "-z", self.base_commit, "--", name)
            if not (baseline.startswith(b"100644 blob ") or baseline.startswith(b"100755 blob ")):
                raise WorkspaceError("Only tracked regular source files may be changed")
            if current.stat().st_size > self.max_patch_bytes:
                raise WorkspaceError("Changed file is too large")
            content = current.read_bytes()
            try:
                content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise WorkspaceError("Binary or non-UTF-8 file") from exc
            if b"\0" in content or SECRET_PATTERN.search(content):
                raise WorkspaceError("Binary or potential secret in changed file")
        self._save("changes_inspected")
        return paths

    @_stage('patch_generation')
    def generate_patch(self) -> bytes:
        self.inspect_changes()
        patch = _git(self.path, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                     "--binary", self.base_commit, "--")
        if not patch or len(patch) > self.max_patch_bytes or b"GIT binary patch" in patch:
            raise WorkspaceError("Empty, binary, or oversized patch")
        if SECRET_PATTERN.search(patch):
            raise WorkspaceError("Potential secret in patch")
        self.patch_digest = hashlib.sha256(patch).hexdigest()
        self._save("patch_generated")
        return patch

    @_stage('patch_validation')
    def validate_patch(self, patch: bytes) -> str:
        if not isinstance(patch, bytes) or not patch or len(patch) > self.max_patch_bytes:
            raise WorkspaceError("Invalid patch")
        current = self.generate_patch()
        if patch != current:
            raise WorkspaceError("Patch does not match current workspace")
        _git(self.path, "apply", "--check", "--reverse", "-", input_bytes=patch)
        self._save("patch_validated")
        return self.patch_digest

    def cleanup_workspace(self) -> None:
        self._assert_workspace()
        self._save("cleanup_started")
        _git(self.git_repo, "worktree", "remove", "--force", "--", str(self.path))
        self._save("removed")
        # Keep the small state record as durable lifecycle evidence.
        self.path = None
