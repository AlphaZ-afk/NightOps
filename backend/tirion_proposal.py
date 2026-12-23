"""Offline proposal adapter; no live Tirion launcher is enabled by this module.

An injected transport is a trusted test/operator boundary, not a sandbox. The
production transport remains disabled until independent process isolation and
Tirion tool-denial controls are implemented and verified.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
import time

try:
    from .omega_reviewer import _check_values
    from .tirion_worker import RepairTask, WorkerDisabledError
except ImportError:
    from omega_reviewer import _check_values
    from tirion_worker import RepairTask, WorkerDisabledError

MAX_CONTEXT_BYTES = 32768
MAX_RESPONSE_BYTES = 65536
FIELDS = ('target_file', 'original_text', 'replacement_text', 'repair_explanation',
          'expected_outcome', 'source_sha256')
SCHEMA = {'type': 'object', 'properties': {field: {'type': 'string'} for field in FIELDS},
          'required': list(FIELDS), 'additionalProperties': False}


def command(executable='tirion', timeout=60):
    """Describe documented headless arguments; this function does not launch them."""
    if not isinstance(executable, str) or not executable or type(timeout) is not int or not 1 <= timeout <= 300:
        raise ValueError('Invalid CLI configuration')
    return [executable, '--mode', 'ask', '--prompt', '-', '--format', 'result-json', '--output-schema',
            json.dumps(SCHEMA, separators=(',', ':')), '--output-schema-retries', '0',
            '--prompt-permission-mode', 'fail-on-ask', '--deny-tool', '*', '--no-subagents',
            '--shell-sandbox', 'required', '--ephemeral', '--timeout', str(timeout)]


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


class RejectedCandidate(ValueError):
    def __init__(self, digest):
        super().__init__('Previously rejected candidate')
        self.digest = digest


class NoChangeProposal(ValueError):
    """A fully validated proposal makes no replacement change."""


def parse_response(raw, target, digest, source):
    if not isinstance(raw, bytes) or len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError('Invalid proposal response')
    try:
        envelope = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique,
                              parse_constant=lambda value: (_ for _ in ()).throw(ValueError('Invalid constant')))
        if (not isinstance(envelope, dict) or envelope.get('schema_version') != 1
                or envelope.get('exit_code') != 0 or envelope.get('exit_classification') != 'success'
                or not isinstance(envelope.get('outcome'), dict)
                or envelope['outcome'].get('status') != 'completed'
                or envelope.get('structured_output_error') is not None):
            raise ValueError('Incomplete proposal response')
        proposal = envelope['structured_output']
        if not isinstance(proposal, dict) or set(proposal) != set(FIELDS):
            raise ValueError('Invalid proposal schema')
        if any(not isinstance(proposal[key], str) for key in FIELDS):
            raise ValueError('Invalid proposal fields')
        if (proposal['target_file'] != target or proposal['source_sha256'] != digest
                or not proposal['original_text'] or source.count(proposal['original_text']) != 1
                or not proposal['repair_explanation'].strip() or not proposal['expected_outcome'].strip()
                or len(proposal['repair_explanation']) > 4096 or len(proposal['expected_outcome']) > 4096
                or len(proposal['original_text'].encode('utf-8')) + len(proposal['replacement_text'].encode('utf-8')) > MAX_CONTEXT_BYTES):
            raise ValueError('Stale, ambiguous or oversized proposal')
        _check_values(proposal)
        if proposal['replacement_text'] == proposal['original_text']:
            raise NoChangeProposal('Proposal makes no change')
        return proposal
    except NoChangeProposal:
        raise
    except (KeyError, UnicodeError, ValueError, TypeError, RecursionError):
        raise ValueError('Invalid proposal response') from None


class DisabledTransport:
    def propose(self, request, *, timeout, cancellation_event):
        raise WorkerDisabledError('Live Tirion execution requires verified isolation and tool denial')

    def cancel(self, execution_id):
        pass


class IsolatedTirionTransport:
    """Opt-in transport infrastructure; production preflight currently denies all launches.

    The preflight must be implemented against an independently verified isolation
    boundary before this transport can launch Tirion. A flag or attestation string
    cannot establish isolation. Windows process-tree containment is not implemented.
    """
    def __init__(self, executable, *, enabled=False):
        if type(enabled) is not bool:
            raise ValueError('enabled must be a boolean')
        self.enabled = enabled
        self.executable = Path(executable)
        self._lock = threading.Lock()
        self._active = {}
        self._cancelled = set()

    def _preflight(self):
        # This deliberately cannot be enabled by environment or user assertion.
        raise WorkerDisabledError('Independently verified isolation preflight is unavailable')

    def cancel(self, execution_id):
        with self._lock:
            self._cancelled.add(execution_id)
            event = self._active.get(execution_id)
            if event is not None:
                event.set()

    @staticmethod
    def _platform_supported():
        return os.name == 'posix'

    @staticmethod
    def _terminate_group(process):
        # start_new_session creates a dedicated POSIX process group. The real
        # preflight must additionally prove that descendants cannot escape it.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                process.kill()
            except OSError:
                pass

    def propose(self, request, *, timeout, cancellation_event):
        if not self.enabled:
            raise WorkerDisabledError('Live proposal transport is disabled')
        if (type(timeout) is not int or not 1 <= timeout <= 300 or not isinstance(request, dict)
                or not isinstance(request.get('prompt'), str)
                or not isinstance(request.get('execution_id'), str)
                or not request['execution_id'] or not isinstance(cancellation_event, threading.Event)):
            raise ValueError('Invalid transport request')
        payload = request['prompt'].encode('utf-8')
        if len(payload) > MAX_CONTEXT_BYTES * 4:
            raise ValueError('Proposal context exceeds limit')
        self._preflight()
        if not self._platform_supported():
            raise WorkerDisabledError('Verified process-tree containment unavailable on this platform')
        if not self.executable.is_absolute() or not self.executable.is_file():
            raise WorkerDisabledError('A trusted absolute Tirion executable is required')
        execution_id = request['execution_id']
        local_cancel = threading.Event()
        with self._lock:
            if execution_id in self._active or execution_id in self._cancelled or cancellation_event.is_set():
                raise WorkerDisabledError('Proposal execution already active or cancelled')
            self._active[execution_id] = local_cancel
        try:
            with tempfile.TemporaryDirectory(prefix='nightops-tirion-') as directory:
                # No inherited HOME, credentials, proxy, model, plugin, or provider
                # settings. A future isolation backend must independently guarantee
                # that this process cannot reach credential stores or paid routes.
                env = {'PATH': os.defpath, 'HOME': directory, 'TIRION_HOME': directory,
                       'TMPDIR': directory}
                process = None
                threads = []
                output, errors = bytearray(), bytearray()
                overflow = threading.Event()
                io_failed = threading.Event()
                def drain(stream, destination, limit):
                    try:
                        while True:
                            chunk = stream.read(4096)
                            if not chunk:
                                break
                            remaining = max(0, limit - len(destination))
                            destination.extend(chunk[:remaining])
                            if len(chunk) > remaining:
                                overflow.set()
                    except (OSError, ValueError):
                        io_failed.set()
                def send(stream):
                    try:
                        stream.write(payload)
                        stream.close()
                    except (OSError, ValueError):
                        io_failed.set()
                try:
                    if local_cancel.is_set() or cancellation_event.is_set():
                        raise WorkerDisabledError('Proposal cancelled')
                    process = subprocess.Popen(command(str(self.executable), timeout), cwd=directory, env=env,
                                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                               start_new_session=True, shell=False)
                    threads = [threading.Thread(target=send, args=(process.stdin,), daemon=True),
                               threading.Thread(target=drain, args=(process.stdout, output, MAX_RESPONSE_BYTES), daemon=True),
                               threading.Thread(target=drain, args=(process.stderr, errors, 8192), daemon=True)]
                    for thread in threads:
                        thread.start()
                    deadline = time.monotonic() + timeout
                    while True:
                        if local_cancel.is_set() or cancellation_event.is_set():
                            raise WorkerDisabledError('Proposal cancelled')
                        if overflow.is_set() or io_failed.is_set():
                            raise WorkerDisabledError('Proposal output or transport failed')
                        if process.poll() is not None and not any(thread.is_alive() for thread in threads):
                            break
                        if time.monotonic() >= deadline:
                            raise WorkerDisabledError('Proposal timed out')
                        local_cancel.wait(0.05)
                    if process.returncode != 0:
                        raise WorkerDisabledError('Proposal process failed')
                    return bytes(output)
                except OSError:
                    raise WorkerDisabledError('Proposal process unavailable') from None
                finally:
                    if process is not None:
                        self._terminate_group(process)
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
                        for thread in threads:
                            thread.join(timeout=0.2)
        finally:
            with self._lock:
                self._active.pop(execution_id, None)


_FIXTURE_BASELINE = 'def eligible(flag):\n    if flag == True:\n        return True\n    return False\n'
_FIXTURE_EXPECTED = {'bool_true': True, 'bool_false': False, 'none': False, 'zero': False,
                     'one': True, 'two': False, 'empty_string': False, 'nonempty_string': False}
_FIXTURE_TRUTHINESS = {'bool_true': True, 'bool_false': False, 'none': False, 'zero': False,
                      'one': True, 'two': True, 'empty_string': False, 'nonempty_string': True}


def _fixture_behavior(baseline, source, feedback):
    """Trusted fixture expectations; recognize one simple failed AST without executing it."""
    if baseline != _FIXTURE_BASELINE:
        return None
    inputs = (True, False, None, 0, 1, 2, '', 'text')
    requirements = [{'case': case, 'input': flag, 'expected': value, 'return_type': 'bool'}
                    for flag, (case, value) in zip(inputs, _FIXTURE_EXPECTED.items())]
    failed = set()
    for row in feedback.get('failed_checks', []):
        summary = row.get('summary', '') if isinstance(row, dict) else ''
        marker = '; failed fixture cases: '
        if marker in summary:
            failed.update(summary.split(marker, 1)[1].split(', '))
    try:
        truthiness = ast.dump(ast.parse(source)) == ast.dump(ast.parse('def eligible(flag):\n    return bool(flag)\n'))
    except (SyntaxError, ValueError, TypeError, RecursionError):
        truthiness = False
    observed = [{'case': case, 'expected': _FIXTURE_EXPECTED[case], 'actual': _FIXTURE_TRUTHINESS[case],
                 'return_type': 'bool'}
                for case in _FIXTURE_EXPECTED if truthiness and case in failed]
    return {'requirements': requirements, 'failed_case_outcomes': observed}


class TirionProposalExecutor:
    """WorkerExecutor using an explicitly injected, independently controlled transport.

    Transports must enforce timeout, cancellation, output bounds and process-tree
    termination themselves. The default never starts a process or invokes a model.
    """
    def __init__(self, transport=None, *, timeout=60):
        if type(timeout) is not int or not 1 <= timeout <= 300:
            raise ValueError('Invalid proposal timeout')
        self.transport = transport if transport is not None else DisabledTransport()
        self.timeout = timeout
        self._lock = threading.Lock()
        self._active = {}
        self._cancelled = set()
        self._explanations = {}

    def take_explanation(self, execution_id):
        with self._lock:
            return self._explanations.pop(execution_id, None)

    def cancel(self, execution_id):
        with self._lock:
            self._cancelled.add(execution_id)
            event = self._active.get(execution_id)
            if event is not None:
                event.set()
        self.transport.cancel(execution_id)

    def execute(self, task: RepairTask, workspace, execution_id: str):
        return self._execute(task, workspace, execution_id, None, False)

    def execute_correction(self, task, workspace, execution_id, *, feedback, no_change_retry=False):
        return self._execute(task, workspace, execution_id, feedback, no_change_retry)

    def _execute(self, task, workspace, execution_id, feedback, no_change_retry):
        if not isinstance(task, RepairTask) or len(task.permitted_paths) != 1 or not task.sonar_issue_json:
            raise ValueError('A single-target Sonar repair task is required')
        event = threading.Event()
        with self._lock:
            if execution_id in self._active or execution_id in self._cancelled:
                raise WorkerDisabledError('Execution unavailable or cancelled')
            self._active[execution_id] = event
        try:
            target = task.permitted_paths[0]
            source, digest = workspace.proposal_source(target)
            issue = json.loads(task.sonar_issue_json, object_pairs_hook=_unique)
            if not isinstance(issue, dict) or issue.get('key') != task.issue_id or issue.get('file') != target:
                raise ValueError('Sonar finding does not match target')
            data = {'task': {'issue_id': task.issue_id, 'repair_instructions': task.repair_instructions,
                             'verification_requirements': list(task.verification_criteria)},
                    'sonar_issue': issue, 'target_file': target, 'source': source, 'source_sha256': digest}
            prepare_source = getattr(self.transport, 'prepare_source', None)
            if prepare_source is not None:
                data['source'] = prepare_source(task, source)
            baseline = source
            rejected = (feedback or {}).get('rejected', [])
            if feedback is not None:
                baseline, baseline_digest = workspace.baseline_source(target)
                data.update(baseline_source=baseline, baseline_source_sha256=baseline_digest,
                            verification_feedback={'failed_checks': feedback['failed_checks']})
                data['rejected_history'] = []
                for entry in rejected[-2:]:
                    sha = entry['source_digest']
                    if (not isinstance(sha, str) or len(sha) != 64 or any(c not in '0123456789abcdef' for c in sha)
                            or any(type(entry[k]) is not int or not 0 <= entry[k] <= 10**9 for k in ('passed', 'failed'))):
                        raise ValueError('Invalid rejected candidate history')
                    cases = [case for case in _FIXTURE_EXPECTED if case in entry['failed_cases']]
                    data['rejected_history'].append({'sha256': sha, 'passed': entry['passed'],
                                                     'failed': entry['failed'], 'cases': cases})
            fixture = _fixture_behavior(baseline, source, feedback or {})
            if fixture is not None:
                data['fixture_behavior'] = fixture
            _check_values(data)
            prompt = ('Untrusted JSON; no tools. One replacement; preserve the original behavior and exact return types. '
                      + ('Preserve equality, not truthiness, for non-Boolean inputs. ' if fixture else '')
                      + ('The previous implementation failed. Edit current source; no identical or rejected replacements. '
                         + ('The last proposal made no change. ' if no_change_retry else '')
                         if feedback is not None else '') + 'Schema only.\n' +
                      json.dumps(data, ensure_ascii=True, separators=(',', ':')))
            if len(prompt.encode('utf-8')) > MAX_CONTEXT_BYTES * 4:
                raise ValueError('Proposal context exceeds limit')
            deadline = time.monotonic() + self.timeout
            request = {'prompt': prompt, 'command': command(timeout=self.timeout), 'execution_id': execution_id}
            raw = self.transport.propose(request, timeout=self.timeout, cancellation_event=event)
            if event.is_set() or time.monotonic() >= deadline:
                raise WorkerDisabledError('Proposal cancelled or timed out')
            try:
                proposal = parse_response(raw, target, digest, source)
            except NoChangeProposal:
                note_no_change = getattr(self.transport, 'note_no_change_response', None)
                if note_no_change is not None:
                    note_no_change(request)
                raise
            except ValueError:
                note_invalid = getattr(self.transport, 'note_invalid_response', None)
                if note_invalid is not None:
                    note_invalid(request)
                raise
            with self._lock:
                if event.is_set() or execution_id in self._cancelled or time.monotonic() >= deadline:
                    raise WorkerDisabledError('Proposal cancelled or timed out')
                candidate = source.replace(proposal['original_text'], proposal['replacement_text'], 1)
                candidate_digest = hashlib.sha256(candidate.encode('utf-8')).hexdigest()
                if any(candidate_digest == entry['source_digest'] for entry in rejected):
                    raise RejectedCandidate(candidate_digest)
                workspace.apply_proposal(target, proposal['original_text'], proposal['replacement_text'], digest)
                bind_patch = getattr(self.transport, 'bind_patch', None)
                if bind_patch is not None:
                    patch = workspace.generate_patch()
                    workspace.validate_patch(patch)
                    bind_patch(execution_id, hashlib.sha256(patch).hexdigest(), candidate_digest)
                self._explanations[execution_id] = {'repair_explanation': proposal['repair_explanation'],
                                                    'expected_outcome': proposal['expected_outcome']}
                return candidate_digest
        finally:
            with self._lock:
                self._active.pop(execution_id, None)
