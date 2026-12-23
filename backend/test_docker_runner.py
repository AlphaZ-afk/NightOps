"""Offline runner tests and explicitly opt-in Docker integration tests.

PowerShell commands from the repository root (the image build needs dependencies):
    docker build -f .github/backend-test.Dockerfile -t nightops-backend-test .
    python -m pytest -q backend/test_docker_runner.py -m "not docker_integration"
    $env:NIGHTOPS_DOCKER_INTEGRATION='1'
    python -m pytest -q backend/test_docker_runner.py -m docker_integration
    Remove-Item Env:NIGHTOPS_DOCKER_INTEGRATION
No integration container starts during ordinary test runs.
"""
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import pytest

try:
    from backend import docker_runner as runner
except ModuleNotFoundError:
    import docker_runner as runner


class FakeProcess:
    def __init__(self, output=b'1 passed in 0.01s\n', code=0):
        self.stdout = io.BytesIO(output)
        self.returncode = code

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


class DockerRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'repo'
        self.root.mkdir()
        (self.root / 'backend').mkdir()
        (self.root / 'backend' / 'test_example.py').write_text('def test_ok(): pass\n', encoding='utf-8')
        self.file = 'backend/test_example.py'

    def git_and_docker(self, args, **kwargs):
        if args[0] == 'git':
            name = args[-1].removeprefix(':(literal)')
            return subprocess.CompletedProcess(args, 0, b'100644 ' + b'a' * 40 + b' 0\t' + name.encode() + b'\0')
        return subprocess.CompletedProcess(args, 0, b'', b'')

    def test_snapshot_is_explicit_tracked_and_deterministic(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            with mock.patch.object(runner.subprocess, 'run', side_effect=self.git_and_docker):
                digest = runner.build_snapshot(self.root, [self.file], first)
                self.assertEqual(digest, runner.build_snapshot(self.root, [self.file], second))
            self.assertEqual((Path(first) / self.file).read_text(), 'def test_ok(): pass\n')
            self.assertEqual(len(digest), 64)

    def test_rejects_sensitive_or_untracked_paths_and_links(self):
        for name in ('.env', 'backend/.env.local', 'backend/node_modules/a.js',
                     'backend/credentials.json', '../outside.py', 'backend/passwords.py'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as dest:
                with self.assertRaises(runner.SnapshotError):
                    runner.build_snapshot(self.root, [name], dest)
        with tempfile.TemporaryDirectory() as dest:
            with mock.patch.object(runner.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'')):
                with self.assertRaises(runner.SnapshotError):
                    runner.build_snapshot(self.root, [self.file], dest)
        link = self.root / 'backend' / 'link.py'
        try:
            link.symlink_to(self.root / self.file)
        except OSError:
            return
        with tempfile.TemporaryDirectory() as dest, mock.patch.object(runner.subprocess, 'run', side_effect=self.git_and_docker):
            with self.assertRaises(runner.SnapshotError):
                runner.build_snapshot(self.root, ['backend/link.py'], dest)

    def test_passing_run_uses_fixed_isolation_and_bounded_sanitized_output(self):
        process = FakeProcess(b'private diagnostic\n1 passed in 0.01s\n')
        with mock.patch.object(runner.subprocess, 'run', side_effect=self.git_and_docker) as calls, \
             mock.patch.object(runner.subprocess, 'Popen', return_value=process) as popen:
            result = runner.DockerTestRunner().run('backend_pytest', self.root, [self.file])
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(result['output'], '1 passed')
        self.assertNotIn('password', str(result))
        self.assertEqual(len(result['snapshot_digest']), 64)
        args = popen.call_args.args[0]
        for option in ('--network', '--cpus', '--memory', '--cap-drop', '--security-opt', '--read-only', '--tmpfs'):
            self.assertIn(option, args)
        self.assertIn('none', args)
        self.assertIn('ALL', args)
        self.assertIn('no-new-privileges', args)
        mounts = [args[index + 1] for index, arg in enumerate(args) if arg == '--mount']
        self.assertTrue(any('dst=/snapshot,readonly' in mount for mount in mounts))
        self.assertTrue(any('dst=/runner,readonly' in mount for mount in mounts))
        self.assertFalse(any('dst=/workspace' in mount for mount in mounts))
        for setting in ('PATH=/runner:/usr/local/bin:/usr/bin:/bin', 'NIGHTOPS_ROOT=/snapshot',
                        'NIGHTOPS_RUNS=/tmp/nightops-runs', 'TMPDIR=/tmp'):
            self.assertIn(setting, args)
        self.assertIn('/tmp:rw,nosuid,nodev,noexec,size=64m', args)
        self.assertTrue(any(call.args[0][:3] == ['docker', 'rm', '-f'] for call in calls.call_args_list))

    def test_failed_exit_and_unconfirmed_cleanup_fail_closed(self):
        def bad_cleanup(args, **kwargs):
            if args[0] == 'git':
                return self.git_and_docker(args, **kwargs)
            return subprocess.CompletedProcess(args, 1, b'', b'daemon unavailable')
        with mock.patch.object(runner.subprocess, 'run', side_effect=bad_cleanup), \
             mock.patch.object(runner.subprocess, 'Popen', return_value=FakeProcess(code=1)):
            result = runner.DockerTestRunner().run('backend_pytest', self.root, [self.file])
        self.assertEqual(result['exit_code'], 1)
        self.assertEqual(result['status'], 'failed')
        self.assertFalse(result['cleanup_ok'])

    def test_timeout_before_launch_does_not_create_or_remove_container(self):
        with mock.patch.object(runner.subprocess, 'run', side_effect=self.git_and_docker) as calls, \
             mock.patch.object(runner.subprocess, 'Popen') as popen, \
             mock.patch.object(runner.time, 'monotonic', side_effect=[100, 102, 102]):
            result = runner.DockerTestRunner().run('backend_pytest', self.root, [self.file], timeout=1)
        self.assertTrue(result['timed_out'])
        self.assertEqual(result['status'], 'failed')
        popen.assert_not_called()
        self.assertFalse(any(c.args[0][0] == 'docker' for c in calls.call_args_list))

    def test_timeout_after_launch_removes_container(self):
        process = FakeProcess(code=None)
        with mock.patch.object(runner.subprocess, 'run', side_effect=self.git_and_docker) as calls, \
             mock.patch.object(runner.subprocess, 'Popen', return_value=process), \
             mock.patch.object(runner.time, 'monotonic', side_effect=[100, 100, 102, 102]):
            result = runner.DockerTestRunner().run('backend_pytest', self.root, [self.file], timeout=1)
        self.assertTrue(result['timed_out'])
        self.assertFalse(result['cancelled'])
        self.assertEqual(result['status'], 'failed')
        self.assertTrue(any(c.args[0][:3] == ['docker', 'rm', '-f'] for c in calls.call_args_list))

    def test_cancellation_after_launch_removes_container(self):
        test_runner = runner.DockerTestRunner()
        process = FakeProcess(code=None)
        def poll():
            test_runner.cancel()
            return process.returncode
        process.poll = poll
        with mock.patch.object(runner.subprocess, 'run', side_effect=self.git_and_docker) as calls, \
             mock.patch.object(runner.subprocess, 'Popen', return_value=process):
            result = test_runner.run('backend_pytest', self.root, [self.file], timeout=60)
        self.assertTrue(result['cancelled'])
        self.assertFalse(result['timed_out'])
        self.assertEqual(result['status'], 'failed')
        self.assertTrue(any(c.args[0][:3] == ['docker', 'rm', '-f'] for c in calls.call_args_list))

    def test_cleanup_accepts_only_exact_already_removed_errors(self):
        def cleanup(args, **kwargs):
            if args[0] == 'git':
                return self.git_and_docker(args, **kwargs)
            if args[1:3] == ['rm', '-f']:
                return subprocess.CompletedProcess(args, 1, b'', b'')
            name = args[-1]
            return subprocess.CompletedProcess(args, 1, b'', f'Error: No such object: {name}\n'.encode())
        with mock.patch.object(runner.subprocess, 'run', side_effect=cleanup), \
             mock.patch.object(runner.subprocess, 'Popen', return_value=FakeProcess()):
            result = runner.DockerTestRunner().run('backend_pytest', self.root, [self.file])
        self.assertTrue(result['cleanup_ok'])
        self.assertEqual(result['status'], 'passed')
        for diagnostic in (b'daemon unavailable', b'Error: No such object: another-container', b'No such container'):
            with self.subTest(diagnostic=diagnostic):
                self.assertFalse(runner._container_absent(subprocess.CompletedProcess([], 1, b'', diagnostic), 'expected'))

    def test_node_launcher_has_esm_resolution_and_does_not_depend_on_node_options(self):
        with tempfile.TemporaryDirectory() as directory:
            runner._write_node_launcher(directory)
            launcher = (Path(directory) / 'node').read_text(encoding='utf-8')
            registration = (Path(directory) / 'register.mjs').read_text(encoding='utf-8')
            loader = (Path(directory) / 'loader.mjs').read_text(encoding='utf-8')
        self.assertIn("register('./loader.mjs', import.meta.url);", registration)
        self.assertIn('--import=/runner/register.mjs', launcher)
        self.assertIn('file:///workspace/backend/package.json', loader)
        self.assertIn("file:///snapshot/", loader)
        self.assertIn('nextResolve(specifier, context)', loader)

    def test_output_capture_is_bounded_and_docker_start_failure_fails_closed(self):
        process = FakeProcess(b'x' * (runner.MAX_OUTPUT_BYTES * 4) + b'\n1 passed in 1s\n')
        with mock.patch.object(runner.subprocess, 'run', side_effect=self.git_and_docker), \
             mock.patch.object(runner.subprocess, 'Popen', return_value=process):
            result = runner.DockerTestRunner().run('backend_pytest', self.root, [self.file])
        self.assertEqual(result['status'], 'passed')
        self.assertNotIn('1 passed', result['output'])
        with mock.patch.object(runner.subprocess, 'run', side_effect=self.git_and_docker), \
             mock.patch.object(runner.subprocess, 'Popen', side_effect=OSError('private path')):
            failed = runner.DockerTestRunner().run('backend_pytest', self.root, [self.file])
        self.assertEqual(failed['status'], 'failed')
        self.assertNotIn('private path', str(failed))

    def test_image_identity_is_validated_and_pinned(self):
        image = 'sha256:' + 'a' * 64
        def docker(args, **kwargs):
            if args[:3] == ['docker', 'image', 'inspect']:
                return subprocess.CompletedProcess(args, 0, (image + '\n').encode())
            return self.git_and_docker(args, **kwargs)
        test_runner = runner.DockerTestRunner()
        with mock.patch.object(runner.subprocess, 'run', side_effect=docker), \
             mock.patch.object(runner.subprocess, 'Popen', return_value=FakeProcess()) as popen:
            self.assertEqual(test_runner.image_identity(), image)
            value = test_runner.run('backend_pytest', self.root, [self.file], image_id=image)
        self.assertEqual(value['image_id'], image)
        self.assertIn(image, popen.call_args.args[0])
        with self.assertRaises(ValueError):
            test_runner.run('backend_pytest', self.root, [self.file], image_id='mutable-tag')

    def test_unknown_command_and_invalid_timeout_never_launch(self):
        test_runner = runner.DockerTestRunner()
        with mock.patch.object(runner.subprocess, 'Popen') as popen:
            with self.assertRaises(ValueError):
                test_runner.run('arbitrary', self.root, [self.file])
            with self.assertRaises(ValueError):
                test_runner.run('backend_pytest', self.root, [self.file], timeout=float('nan'))
            popen.assert_not_called()

    def test_fixture_failure_feedback_never_releases_arbitrary_output(self):
        output = (b'private credential value\n'
                  b'FAILED backend/test_core.py::test_eligible[two] - private content\n'
                  b'FAILED backend/test_core.py::test_eligible[secret] - do not reveal\n'
                  b'1 failed, 7 passed in 0.1s\n')
        self.assertEqual(runner._sanitized_output(output),
                         '1 failed, 7 passed; failed fixture cases: two')
        self.assertEqual(runner.correction_summary(runner._sanitized_output(output)),
                         '1 failed, 7 passed; failed fixture cases: two')
        self.assertEqual(runner.correction_summary('1 failed; private credential'), '')

    def test_output_only_keeps_summary_counts(self):
        self.assertEqual(runner._sanitized_output(b'secret\n2 failed, 1 passed in 1.0s\n'), '2 failed, 1 passed')
        self.assertNotIn('secret', runner._sanitized_output(b'secret'))


@pytest.mark.docker_integration
@pytest.mark.skipif(os.environ.get('NIGHTOPS_DOCKER_INTEGRATION') != '1',
                    reason='Set NIGHTOPS_DOCKER_INTEGRATION=1 to run Docker integration tests')
def test_docker_runs_real_tests_without_network(tmp_path):
    """Uses only a synthetic tracked source; no worker or external API calls."""
    repo = tmp_path / 'repo'
    (repo / 'backend').mkdir(parents=True)
    (repo / 'backend' / 'test_sample.py').write_text(
        'import os, socket, sqlite3, subprocess\n'
        'from pathlib import Path\n'
        'def test_environment():\n'
        '    assert socket.if_nametoindex("lo") > 0\n'
        '    assert len(socket.if_nameindex()) == 1\n'
        '    assert Path(os.environ["NIGHTOPS_ROOT"]).is_dir()\n'
        '    runs = Path(os.environ["NIGHTOPS_RUNS"])\n'
        '    runs.mkdir(parents=True, exist_ok=True)\n'
        '    with sqlite3.connect(runs / "probe.sqlite") as db:\n'
        '        db.execute("create table probe (id integer)")\n'
        '    env = {"PATH": os.environ["PATH"]}\n'
        '    subprocess.run(["node", str(Path(__file__).with_name("probe.mjs"))], env=env, check=True)\n',
        encoding='utf-8')
    (repo / 'backend' / 'probe.mjs').write_text(
        "import { diffLines } from 'diff';\nif (!diffLines('a', 'b').length) process.exit(1);\n", encoding='utf-8')
    subprocess.run(['git', 'init', '-q', str(repo)], check=True, timeout=30)
    subprocess.run(['git', '-C', str(repo), 'add', 'backend/test_sample.py', 'backend/probe.mjs'], check=True, timeout=30)
    result = runner.DockerTestRunner().run('backend_pytest', repo,
                                           ['backend/test_sample.py', 'backend/probe.mjs'], timeout=120)
    assert result['status'] == 'passed', result
    assert result['exit_code'] == 0
    assert '1 passed' in result['output']
    assert result['cleanup_ok']


@pytest.mark.docker_integration
@pytest.mark.skipif(os.environ.get('NIGHTOPS_DOCKER_INTEGRATION') != '1',
                    reason='Set NIGHTOPS_DOCKER_INTEGRATION=1 to run Docker integration tests')
def test_docker_runs_real_nightops_backend_snapshot():
    """Exercise the tracked backend suite and image dependencies without API calls."""
    root = Path(__file__).resolve().parent.parent
    tracked = subprocess.run(['git', '-C', str(root), 'ls-files', '-z', '--', 'backend'],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=30).stdout
    files = []
    for raw in tracked.split(b'\0'):
        if raw:
            name = raw.decode('utf-8')
            try:
                runner._safe_path(name)
            except runner.SnapshotError:
                continue
            files.append(name)
    assert 'backend/server.py' in files and 'backend/test_server.py' in files
    required = {'backend/windows_execution.py', 'backend/real_planner.py', 'backend/test_real_planner.py'}
    missing = sorted(required.difference(files))
    assert not missing, (
        'Docker snapshot is missing required files: ' + ', '.join(missing) +
        '. Add them to the Git index before running this integration test; untracked files are deliberately excluded.'
    )
    result = runner.DockerTestRunner().run('backend_pytest', root, files, timeout=600)
    assert result['status'] == 'passed', result
    assert result['exit_code'] == 0
    assert result['cleanup_ok']
    assert result['snapshot_digest']


@pytest.mark.docker_integration
@pytest.mark.skipif(os.environ.get('NIGHTOPS_DOCKER_INTEGRATION') != '1',
                    reason='Set NIGHTOPS_DOCKER_INTEGRATION=1 to run Docker integration tests')
def test_docker_reports_real_test_failure(tmp_path):
    repo = tmp_path / 'repo'
    (repo / 'backend').mkdir(parents=True)
    (repo / 'backend' / 'test_failure.py').write_text(
        'def test_failure():\n    assert False\n', encoding='utf-8')
    subprocess.run(['git', 'init', '-q', str(repo)], check=True, timeout=30)
    subprocess.run(['git', '-C', str(repo), 'add', 'backend/test_failure.py'], check=True, timeout=30)
    result = runner.DockerTestRunner().run('backend_pytest', repo, ['backend/test_failure.py'], timeout=120)
    assert result['status'] == 'failed', result
    assert result['exit_code'] == 1
    assert '1 failed' in result['output']
    assert result['cleanup_ok']

@pytest.mark.parametrize('text,expected', [
    ('abc3 passed, 1 failed in 5s', '3 passed, 1 failed'),
    ('99 skipped, 3 warnings in 4s', '99 skipped, 3 warnings'),
    ('123 passedx in 1s', 'Test output withheld; no pytest summary captured.'),
    ('2 passed in 1s\n' + '3' * 60000 + ' in 2s', '2 passed'),
    ('0 errors in 1s\n2 xfailed, 1 xpassed in 2s', '2 xfailed, 1 xpassed'),
], ids=['letter-boundary', 'skipped-warnings', 'status-boundary', 'long-decimal-run', 'xfail-xpass'])
def test_decimal_summary_boundary(text, expected):
    assert runner._sanitized_output(text.encode()) == expected
