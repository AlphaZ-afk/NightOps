"""Standalone, opt-in Docker test runner; not an approval or review service.

The caller must supply a trusted repository and an explicit file list. This module
is not wired into worker execution and is not a sandbox for hostile Docker daemons.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile
import threading
import time
import uuid


# Commands, image, and resource settings are server-owned, never task text.
COMMANDS = {
    'backend_pytest': ('python', '-m', 'pytest', '-q', '-p', 'no:cacheprovider', 'backend'),
}
IMAGE = 'nightops-backend-test'
MAX_OUTPUT_BYTES = 16384
MAX_FILES = 5000
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024
_ALLOWED_SUFFIXES = {'.py', '.js', '.mjs', '.cjs', '.json', '.html', '.css', '.txt', '.toml', '.ini', '.cfg'}
_FORBIDDEN = {'node_modules', '.git', '.env', 'credentials', 'credential', 'secrets', 'secret', '__pycache__'}
_STATUS = re.compile(r' (passed|failed|error|errors|skipped|xfailed|xpassed|warning|warnings)\b')


def _summary_counts(line):
    # Inspect each decimal run once, including counts preceded by a letter.
    for match in _STATUS.finditer(line):
        end = start = match.start()
        while start and line[start - 1].isdecimal():
            start -= 1
        if start != end:
            yield line[start:end], match[1]

_FIXTURE_CASES = ('bool_true', 'bool_false', 'none', 'zero', 'one', 'two', 'empty_string', 'nonempty_string')
_SAFE_SUMMARY = re.compile(r'\d+ (?:passed|failed|error|errors|skipped|xfailed|xpassed|warning|warnings)(?:, \d+ (?:passed|failed|error|errors|skipped|xfailed|xpassed|warning|warnings))*(?:; failed fixture cases: (?:bool_true|bool_false|none|zero|one|two|empty_string|nonempty_string)(?:, (?:bool_true|bool_false|none|zero|one|two|empty_string|nonempty_string))*)?')


class SnapshotError(ValueError):
    """A requested source snapshot could not be built safely."""


def _safe_path(name):
    if not isinstance(name, str) or not name or '\\' in name or '\x00' in name:
        raise SnapshotError('Invalid source path')
    path = PurePosixPath(name)
    if path.is_absolute() or str(path) != name or any(
        p in ('', '.', '..') or p.startswith('.') or ':' in p or p.lower() in _FORBIDDEN
        or any(word in p.lower() for word in ('credential', 'secret', 'password', 'token'))
        for p in path.parts
    ) or path.suffix.lower() not in _ALLOWED_SUFFIXES:
        raise SnapshotError('Source path is not permitted')
    return path


def build_snapshot(repository, files, destination):
    """Copy only explicitly selected, tracked regular files and return a digest.

    Git's index is used only for membership and mode checks; working-tree contents
    are copied, so the caller can snapshot either a baseline or a proposed edit.
    The destination must be an empty private directory outside the repository.
    """
    root = Path(repository).resolve(strict=True)
    dest = Path(destination).resolve(strict=True)
    if not root.is_dir() or not dest.is_dir() or dest == root or dest.is_relative_to(root) or any(dest.iterdir()):
        raise SnapshotError('Invalid snapshot destination')
    if not isinstance(files, (list, tuple)) or not files or len(files) > MAX_FILES:
        raise SnapshotError('A bounded explicit file list is required')
    names = sorted(files) if all(isinstance(x, str) for x in files) else []
    if len(names) != len(files) or len(set(names)) != len(names):
        raise SnapshotError('Invalid or duplicate source paths')
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')
    digest = hashlib.sha256()
    total = 0
    for name in names:
        relative = _safe_path(name)
        try:
            result = subprocess.run(
                ['git', '-c', 'core.fsmonitor=false', '-C', str(root), 'ls-files',
                 '--stage', '-z', '--', ':(literal)' + name],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=False, env=env,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise SnapshotError('Unable to inspect tracked files') from None
        expected = name.encode('utf-8')
        records = result.stdout.split(b'\0')
        if result.returncode or len(records) != 2 or records[-1] or b'\t' not in records[0]:
            raise SnapshotError('Source is not a tracked regular file')
        metadata, recorded_name = records[0].split(b'\t', 1)
        fields = metadata.split()
        if len(fields) != 3 or fields[0] not in (b'100644', b'100755') or fields[2] != b'0' or recorded_name != expected:
            raise SnapshotError('Source is not a tracked regular file')
        current = root
        for component in relative.parts:
            current = current / component
            try:
                info = current.lstat()
            except OSError:
                raise SnapshotError('Source is unavailable') from None
            if stat.S_ISLNK(info.st_mode):
                raise SnapshotError('Symlinks are not permitted')
        if not stat.S_ISREG(info.st_mode) or not current.resolve().is_relative_to(root):
            raise SnapshotError('Source is not a regular file')
        total += info.st_size
        if total > MAX_SNAPSHOT_BYTES:
            raise SnapshotError('Snapshot size limit exceeded')
        try:
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
            fd = os.open(current, flags)
            with os.fdopen(fd, 'rb') as source:
                opened = os.fstat(source.fileno())
                if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise SnapshotError('Source changed while snapshotting')
                content = source.read(info.st_size + 1)
            if len(content) != info.st_size:
                raise SnapshotError('Source changed while snapshotting')
            target = dest.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        except OSError:
            raise SnapshotError('Unable to copy source') from None
        encoded = name.encode('utf-8')
        digest.update(len(encoded).to_bytes(8, 'big'))
        digest.update(encoded)
        digest.update(len(content).to_bytes(8, 'big'))
        digest.update(content)
    return digest.hexdigest()


def _sanitized_output(data):
    """Keep only numeric pytest summary counts, never arbitrary test output."""
    text = data.decode('utf-8', errors='replace')
    for line in reversed(text.splitlines()):
        if ' in ' in line:
            counts = list(_summary_counts(line))
            if counts:
                break
    else:
        return 'Test output withheld; no pytest summary captured.'
    summary = ', '.join(f'{number} {kind}' for number, kind in counts) or 'Test output withheld.'
    # Only server-owned fixture case names are released; all arbitrary pytest
    # messages, values, paths and source snippets remain withheld.
    failed = set(re.findall(r'(?m)^FAILED backend/test_core\.py::test_eligible\[([a-z_]+)\](?:\s|$)', text))
    cases = [case for case in _FIXTURE_CASES if case in failed]
    return summary + ('; failed fixture cases: ' + ', '.join(cases) if cases else '')


def correction_summary(value):
    """Accept only the runner's bounded, non-secret summary vocabulary."""
    return value if isinstance(value, str) and len(value) <= 1024 and _SAFE_SUMMARY.fullmatch(value) else ''


def _write_node_launcher(directory):
    """Provide image-backed ESM resolution even when callers filter NODE_OPTIONS.

    Node resolves bare imports normally first. Only missing bare imports originating
    in the mounted snapshot are retried relative to the image's backend package.
    The launcher is server-owned and mounted read-only, not copied from the task.
    """
    directory = Path(directory)
    launcher = directory / 'node'
    # Explicit LF is essential when the host creates this Linux script on Windows.
    launcher.write_text('#!/bin/sh\nexec /usr/local/bin/node --import=/runner/register.mjs "$@"\n',
                        encoding='utf-8', newline='\n')
    launcher.chmod(0o755)
    (directory / 'register.mjs').write_text(
        "import { register } from 'node:module';\nregister('./loader.mjs', import.meta.url);\n", encoding='utf-8')
    (directory / 'loader.mjs').write_text(
        "export async function resolve(specifier, context, nextResolve) {\n"
        "  try { return await nextResolve(specifier, context); }\n"
        "  catch (error) {\n"
        "    if (error.code !== 'ERR_MODULE_NOT_FOUND' ||\n"
        "        !context.parentURL?.startsWith('file:///snapshot/') ||\n"
        "        specifier.startsWith('.') || specifier.startsWith('/') ||\n"
        "        /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(specifier) || specifier.startsWith('#')) throw error;\n"
        "    return nextResolve(specifier, {...context, parentURL: 'file:///workspace/backend/package.json'});\n"
        "  }\n"
        "}\n", encoding='utf-8')


def _container_absent(result, name):
    """Recognize Docker's exact not-found diagnostics, not daemon failures."""
    if result.returncode == 0:
        return False
    stderr = result.stderr.decode('utf-8', errors='replace').strip()
    return stderr in (f'Error: No such object: {name}',
                      f'Error: No such container: {name}',
                      f'Error response from daemon: No such container: {name}')


class DockerTestRunner:
    """One concurrent invocation per instance; cancellation is best-effort.

    Docker Desktop must use Linux containers. Never use with an untrusted daemon
    or Docker configuration. The caller must separately authorize the source set.
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._active = False
        self._cancel = threading.Event()

    def cancel(self):
        """Request cancellation of the active run, if any."""
        with self._lock:
            if self._active:
                self._cancel.set()

    def image_identity(self):
        """Resolve the configured local image tag to an immutable image ID."""
        try:
            result = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', IMAGE],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        identity = result.stdout.decode('ascii', errors='replace').strip()
        return identity if result.returncode == 0 and re.fullmatch(r'sha256:[0-9a-f]{64}', identity) else None

    def snapshot_digest(self, repository, files):
        """Recompute the exact trusted input snapshot without running tests."""
        with tempfile.TemporaryDirectory(prefix='nightops-resume-snapshot-') as directory:
            return build_snapshot(repository, files, directory)

    def run(self, command_id, repository, files, *, timeout=120, image_id=None, cancellation_event=None):
        if image_id is not None and (not isinstance(image_id, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id)):
            raise ValueError('Invalid image identity')
        if command_id not in COMMANDS:
            raise ValueError('Unknown verification command')
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 600:
            raise ValueError('Timeout must be between 0 and 600 seconds')
        with self._lock:
            if self._active:
                raise RuntimeError('Runner is already active')
            self._active = True
            self._cancel.clear()
        started = time.monotonic()
        name = 'nightops-verify-' + uuid.uuid4().hex
        process = None
        reader = None
        output = bytearray()
        exit_code = None
        timed_out = False
        cancelled = False
        cleanup_ok = True
        snapshot_digest = None
        error = None
        try:
            with tempfile.TemporaryDirectory(prefix='nightops-snapshot-') as directory, \
                    tempfile.TemporaryDirectory(prefix='nightops-node-launcher-') as launcher:
                snapshot_digest = build_snapshot(repository, files, directory)
                _write_node_launcher(launcher)
                if ',' in directory or ',' in launcher:
                    raise SnapshotError('Snapshot path cannot be mounted safely')
                # Both source and launcher are read-only; image dependencies remain visible.
                args = ['docker', 'run', '--name', name, '--rm', '--pull', 'never',
                        '--network', 'none', '--cpus', '1', '--memory', '1g', '--pids-limit', '256',
                        '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--read-only',
                        '--log-driver', 'none', '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=64m',
                        '--tmpfs', '/reports:rw,nosuid,nodev,noexec,size=16m',
                        '--mount', f'type=bind,src={directory},dst=/snapshot,readonly',
                        '--mount', f'type=bind,src={launcher},dst=/runner,readonly',
                        '--workdir', '/snapshot', '--env', 'PYTHONDONTWRITEBYTECODE=1',
                        '--env', 'PYTHONPATH=/snapshot/backend',
                        '--env', 'PATH=/runner:/usr/local/bin:/usr/bin:/bin',
                        '--env', 'NIGHTOPS_ROOT=/snapshot', '--env', 'NIGHTOPS_RUNS=/tmp/nightops-runs',
                        '--env', 'TMPDIR=/tmp', image_id or IMAGE, *COMMANDS[command_id]]
                if self._cancel.is_set() or (cancellation_event is not None and cancellation_event.is_set()) or time.monotonic() - started >= timeout:
                    cancelled = self._cancel.is_set() or (cancellation_event is not None and cancellation_event.is_set())
                    timed_out = not cancelled
                else:
                    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                               stdin=subprocess.DEVNULL)
                    def drain():
                        while True:
                            chunk = process.stdout.read(4096)
                            if not chunk:
                                break
                            remaining = MAX_OUTPUT_BYTES - len(output)
                            if remaining > 0:
                                output.extend(chunk[:remaining])
                    reader = threading.Thread(target=drain, daemon=True)
                    reader.start()
                    while process.poll() is None:
                        if self._cancel.wait(0.05) or (cancellation_event is not None and cancellation_event.is_set()):
                            cancelled = True
                            break
                        if time.monotonic() - started >= timeout:
                            timed_out = True
                            break
                    if not cancelled and not timed_out:
                        exit_code = process.returncode
                # Remove before deleting the snapshot, even when docker run failed.
                if process is not None:
                    try:
                        result = subprocess.run(['docker', 'rm', '-f', name], stdout=subprocess.DEVNULL,
                                                stderr=subprocess.DEVNULL, timeout=10, check=False)
                        # --rm removes normally exited containers; inspect distinguishes
                        # an already removed container from a daemon/cleanup failure.
                        if result.returncode:
                            inspect = subprocess.run(['docker', 'container', 'inspect', name],
                                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                     timeout=10, check=False)
                            cleanup_ok = _container_absent(inspect, name)
                    except (OSError, subprocess.TimeoutExpired):
                        cleanup_ok = False
                    if process.poll() is None:
                        process.kill()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        cleanup_ok = False
                    if reader is not None:
                        reader.join(timeout=2)
                        if reader.is_alive():
                            cleanup_ok = False
        except (OSError, SnapshotError):
            error = 'Snapshot or Docker execution unavailable.'
        finally:
            with self._lock:
                self._active = False
        duration = round(time.monotonic() - started, 3)
        passed = exit_code == 0 and not timed_out and not cancelled and cleanup_ok and error is None
        return {'command_id': command_id, 'exit_code': exit_code, 'duration_seconds': duration,
                'output': _sanitized_output(bytes(output)), 'timed_out': timed_out,
                'cancelled': cancelled, 'cleanup_ok': cleanup_ok,
                'status': 'passed' if passed else 'failed', 'snapshot_digest': snapshot_digest,
                'image_id': image_id,
                'diagnostic': error if error else (None if cleanup_ok else 'Container cleanup could not be confirmed.')}
