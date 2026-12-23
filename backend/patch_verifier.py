"""Fail-closed repair verification contracts and opt-in Docker test evidence.

A worktree is not a sandbox. Docker tests are not an independent review and do
not enable the coding worker. The caller supplies the authorized snapshot files.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime, timezone

try:
    from .docker_runner import DockerTestRunner
except ImportError:
    from docker_runner import DockerTestRunner

# Only these server-owned identifiers can ever map to commands; task text is
# never interpreted as a command or passed through a shell.
COMMANDS = {
    'python_tests': (('python', '-m', 'unittest', 'discover', '-s', 'backend'), 120, 16384),
}
MAX_OUTPUT_BYTES = 16384


def checks(task):
    # Legacy non-Sonar tasks retain their original verifier contract.
    return task.executable_checks or (() if task.require_sonar_reanalysis else task.verification_criteria)


class DisabledVerifier:
    """No production execution is safe until isolation is established."""

    def baseline(self, task, workspace, execution_id):
        return {'status': 'not_executed', 'base_commit': workspace.base_commit,
                'execution_id': execution_id, 'criteria': list(checks(task)),
                'results': [{'criterion': criterion, 'status': 'not_executed'}
                            for criterion in checks(task)],
                'reason': 'isolated verification is unavailable'}

    def verify(self, task, workspace, execution_id, patch, baseline):
        return evidence(task, workspace.base_commit, execution_id, patch, baseline,
                        [{'criterion': criterion, 'status': 'not_executed'}
                         for criterion in checks(task)],
                        {'status': 'not_executed', 'base_commit': workspace.base_commit,
                         'execution_id': execution_id, 'patch_digest': hashlib.sha256(patch).hexdigest(),
                         'reason': 'reviewer unavailable'}, status='not_executed')


def _passed_count(result):
    output = result.get('output') if isinstance(result, dict) else None
    if not isinstance(output, str):
        return None
    match = re.search(r'(?:^|, )(\d+) passed(?:,|$)', output)
    return int(match.group(1)) if match else None


def _docker_passed(result, image_id):
    return (isinstance(result, dict) and result.get('status') == 'passed'
            and type(result.get('exit_code')) is int and result['exit_code'] == 0
            and result.get('timed_out') is False and result.get('cancelled') is False
            and result.get('cleanup_ok') is True and result.get('command_id') == 'backend_pytest'
            and result.get('image_id') == image_id
            and isinstance(result.get('snapshot_digest'), str)
            and re.fullmatch(r'[0-9a-f]{64}', result['snapshot_digest']) is not None
            and type(result.get('duration_seconds')) in (int, float)
            and 0 <= result['duration_seconds'] < float('inf')
            and isinstance(result.get('output'), str) and _passed_count(result) is not None
            and _passed_count(result) > 0)


def baseline_satisfied(baseline, task, base, execution_id):
    if not isinstance(baseline, dict):
        return False
    rows = baseline.get('results')
    if (baseline.get('status') != 'passed' or baseline.get('base_commit') != base
            or baseline.get('execution_id') != execution_id
            or baseline.get('criteria') != list(checks(task))
            or not isinstance(rows, list) or len(rows) != len(checks(task))
            or any(not isinstance(row, dict) or row.get('criterion') != criterion or row.get('status') != 'passed'
                   for row, criterion in zip(rows, checks(task)))):
        return False
    if tuple(checks(task)) == ('backend_pytest',) or baseline.get('provider') == 'docker':
        image = baseline.get('image_id')
        return (baseline.get('provider') == 'docker' and isinstance(image, str)
                and re.fullmatch(r'sha256:[0-9a-f]{64}', image) is not None
                and len(rows) == 1 and _docker_passed(rows[0], image)
                and baseline.get('snapshot_digest') == rows[0].get('snapshot_digest'))
    return True


class DockerPatchVerifier:
    """Explicitly injected verifier; only the server-owned backend_pytest criterion.

    A separate reviewer callback may provide review evidence; without one, review
    remains unavailable and neither approval nor delivery can succeed.
    """
    def __init__(self, files, *, runner=None, reviewer=None, reanalyzer=None, timeout=600):
        if not isinstance(files, (list, tuple)) or not files or any(not isinstance(f, str) for f in files):
            raise ValueError('An explicit server-owned source file list is required')
        self.files = tuple(files)
        self.runner = runner if runner is not None else DockerTestRunner()
        self.reviewer = reviewer
        self.reanalyzer = reanalyzer
        self.timeout = timeout
        self._lock = threading.Lock()
        self._active = None
        self._cancelled = set()

    def _admitted_paths(self, task, workspace, *, candidate=False):
        if all(name.startswith('backend/') and name.endswith('.py') for name in task.permitted_paths):
            return True
        target = 'backend/shift.html'
        contract = 'backend/test_shift_html_contract.py'
        if (task.permitted_paths != (target,) or target not in self.files or contract not in self.files
                or not task.require_sonar_reanalysis or task.issue_id != 'AaKJr6N0mly3cZBwKoJb'):
            return False
        finding = json.loads(task.sonar_issue_json)
        if (not isinstance(finding, dict) or finding.get('key') != task.issue_id or
                finding.get('rule') != 'css:S4649' or finding.get('file') != target or finding.get('line') != 4):
            return False
        original, _ = workspace.baseline_source(target)
        current, _ = workspace.proposal_source(target)
        declaration = 'em{font-family:Georgia;color:#bcdbff}'
        if original.count(declaration) != 1:
            return False
        if not candidate:
            return current == original
        return current in (
            original.replace(declaration, 'em{font-family:Georgia, serif;color:#bcdbff}', 1),
            original.replace(declaration, 'em{font-family:Georgia,serif;color:#bcdbff}', 1),
        )

    def cancel(self, execution_id):
        with self._lock:
            self._cancelled.add(execution_id)
            if self._active is not None and self._active[0] == execution_id:
                self._active[1].set()
                self.runner.cancel()

    def _run(self, workspace, execution_id, image):
        cancelled = threading.Event()
        with self._lock:
            if self._active is not None:
                raise RuntimeError('Verifier already active')
            if execution_id in self._cancelled:
                self._cancelled.discard(execution_id)
                cancelled.set()
            self._active = (execution_id, cancelled)
        try:
            return self.runner.run('backend_pytest', workspace.path, self.files,
                                   timeout=self.timeout, image_id=image, cancellation_event=cancelled)
        finally:
            with self._lock:
                self._active = None

    def baseline(self, task, workspace, execution_id):
        value = {'status': 'failed', 'base_commit': workspace.base_commit, 'execution_id': execution_id,
                 'criteria': list(checks(task)), 'results': [], 'provider': 'docker',
                 'reason': 'Baseline verification unavailable or unsuccessful'}
        try:
            if (tuple(checks(task)) != ('backend_pytest',)
                    or not self._admitted_paths(task, workspace)
                    or workspace.inspect_changes()):
                return value
            image = self.runner.image_identity()
            if not isinstance(image, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
                return value
            result = self._run(workspace, execution_id, image)
            value.update(image_id=image, results=[{'criterion': 'backend_pytest', **result}])
            # Recheck that no edit occurred during baseline snapshot and execution.
            if _docker_passed(result, image) and not workspace.inspect_changes():
                value.update(status='passed', reason=None, snapshot_digest=result['snapshot_digest'])
        except Exception:
            value['reason'] = 'Baseline verification could not be completed'
        return value

    def verify(self, task, workspace, execution_id, patch, baseline):
        digest = hashlib.sha256(patch).hexdigest()
        review = {'status': 'not_executed', 'base_commit': workspace.base_commit,
                  'execution_id': execution_id, 'patch_digest': digest, 'reason': 'reviewer unavailable'}
        results = []
        status = 'failed'
        try:
            image = baseline.get('image_id') if isinstance(baseline, dict) else None
            base_rows = baseline.get('results') if isinstance(baseline, dict) else None
            valid_base = (isinstance(image, str) and re.fullmatch(r'sha256:[0-9a-f]{64}', image)
                          and baseline.get('status') == 'passed' and baseline.get('provider') == 'docker'
                          and baseline.get('base_commit') == workspace.base_commit
                          and baseline.get('execution_id') == execution_id
                          and baseline.get('criteria') == ['backend_pytest']
                          and isinstance(base_rows, list) and len(base_rows) == 1
                          and _docker_passed(base_rows[0], image)
                          and baseline.get('snapshot_digest') == base_rows[0]['snapshot_digest'])
            changes = workspace.inspect_changes()
            if (not valid_base or tuple(checks(task)) != ('backend_pytest',)
                    or not self._admitted_paths(task, workspace, candidate=True)
                    or not changes or any(name not in self.files or name not in task.permitted_paths for name in changes)
                    or any(name.rsplit('/', 1)[-1].startswith('test_')
                           or name.rsplit('/', 1)[-1].endswith('_test.py')
                           or name.rsplit('/', 1)[-1] == 'conftest.py'
                           or 'tests' in name.split('/') for name in changes)):
                raise ValueError('Invalid baseline or proposed snapshot')
            workspace.validate_patch(patch)
            result = self._run(workspace, execution_id, image)
            results = [{'criterion': 'backend_pytest', **result}]
            workspace.validate_patch(patch)
            if (_docker_passed(result, image) and result['snapshot_digest'] != baseline['snapshot_digest']
                    and _passed_count(result) >= _passed_count(base_rows[0])):
                status = 'passed'
                if self.reviewer is not None:
                    candidate = self.reviewer(task, workspace, execution_id, patch, baseline, result)
                    if isinstance(candidate, dict):
                        review = candidate
        except Exception:
            status = 'failed'
        value = evidence(task, workspace.base_commit, execution_id, patch, baseline, results, review, status=status)
        value['provider'] = 'docker'
        return value

    def validate_review_inputs(self, task, workspace, execution_id, patch, previous):
        """Revalidate every Docker input without executing a test or reviewer."""
        if not isinstance(previous, dict) or not baseline_satisfied(previous.get('baseline'), task, workspace.base_commit, execution_id):
            raise ValueError('Invalid baseline evidence')
        baseline = previous['baseline']
        rows = previous.get('results')
        image = baseline.get('image_id')
        digest = hashlib.sha256(patch).hexdigest()
        changes = workspace.inspect_changes()
        if (previous.get('provider') != 'docker' or previous.get('status') != 'passed'
                or previous.get('base_commit') != workspace.base_commit
                or previous.get('execution_id') != execution_id or previous.get('patch_digest') != digest
                or previous.get('criteria') != list(checks(task)) or tuple(checks(task)) != ('backend_pytest',)
                or not self._admitted_paths(task, workspace, candidate=True)
                or not isinstance(rows, list) or len(rows) != 1 or rows[0].get('criterion') != 'backend_pytest'
                or not _docker_passed(rows[0], image)
                or rows[0]['snapshot_digest'] == baseline['snapshot_digest']
                or _passed_count(rows[0]) < _passed_count(baseline['results'][0])
                or not changes or any(name not in task.permitted_paths or name not in self.files for name in changes)):
            raise ValueError('Invalid post-repair evidence')
        workspace.validate_patch(patch)
        if (self.runner.image_identity() != image
                or self.runner.snapshot_digest(workspace.path, self.files) != rows[0]['snapshot_digest']):
            raise ValueError('Verification inputs changed')

    def resume_review(self, task, workspace, execution_id, patch, previous):
        """Collect only the missing independent review, never tests or reanalysis."""
        if self.reviewer is None:
            return {}
        return {'review': self.reviewer(task, workspace, execution_id, patch,
                                        previous['baseline'], previous['results'][0])}

    def resume(self, task, workspace, execution_id, patch, previous):
        """Collect only missing external evidence; never run tests or coding work."""
        updates = {}
        review = previous.get('review')
        if (not isinstance(review, dict) or review.get('status') in (None, 'pending', 'not_executed')) and self.reviewer:
            updates['review'] = self.reviewer(task, workspace, execution_id, patch,
                                              previous['baseline'], previous['results'][0])
        sonar = previous.get('sonar_reanalysis')
        if (task.require_sonar_reanalysis and self.reanalyzer
                and (not isinstance(sonar, dict) or sonar.get('status') in (None, 'pending', 'not_executed'))):
            updates['sonar_reanalysis'] = self.reanalyzer(task, workspace, execution_id, patch, previous)
        return updates


def evidence(task, base_commit, execution_id, patch, baseline, results, review, *, status='not_executed'):
    """Record the producer's explicit overall status without inferring success."""
    value = {'status': status, 'base_commit': base_commit, 'execution_id': execution_id,
             'patch_digest': hashlib.sha256(patch).hexdigest(),
             'verified_at': datetime.now(timezone.utc).isoformat(),
             'criteria': list(checks(task)), 'baseline': baseline,
             'results': results, 'review': review}
    if task.require_sonar_reanalysis:
        value['sonar_reanalysis'] = {'status': 'not_executed', 'reason': 'reanalysis unavailable'}
    return value


def is_approved(value, task, base, execution_id, digest):
    """Validate all evidence on both approval and delivery; unknown data fails closed."""
    if not isinstance(value, dict) or not isinstance(value.get('baseline'), dict):
        return False
    if (value.get('status') != 'passed' or value.get('base_commit') != base or value.get('execution_id') != execution_id
            or value.get('patch_digest') != digest or value.get('criteria') != list(checks(task))):
        return False
    if task.require_sonar_reanalysis:
        sonar = value.get('sonar_reanalysis')
        if (not isinstance(sonar, dict) or sonar.get('status') != 'passed'
                or sonar.get('issue_id') != task.issue_id or sonar.get('base_commit') != base
                or sonar.get('execution_id') != execution_id or sonar.get('patch_digest') != digest):
            return False
    baseline = value['baseline']
    results = value.get('results')
    review = value.get('review')
    if (baseline.get('status') != 'passed' or baseline.get('base_commit') != base or baseline.get('execution_id') != execution_id
            or baseline.get('criteria') != list(checks(task))
            or not isinstance(baseline.get('results'), list) or not isinstance(results, list)
            or not isinstance(review, dict) or review.get('status') != 'passed'
            or review.get('base_commit') != base or review.get('execution_id') != execution_id
            or review.get('patch_digest') != digest):
        return False
    def valid(rows):
        return (len(rows) == len(checks(task))
                and all(isinstance(row, dict) and row.get('criterion') == criterion
                        and row.get('status') == 'passed'
                        for row, criterion in zip(rows, checks(task))))
    if not (valid(baseline['results']) and valid(results)):
        return False
    if (value.get('provider') == 'docker' or baseline.get('provider') == 'docker'
            or tuple(checks(task)) == ('backend_pytest',)):
        image = baseline.get('image_id')
        return (value.get('provider') == 'docker' and baseline.get('provider') == 'docker' and isinstance(image, str)
                and re.fullmatch(r'sha256:[0-9a-f]{64}', image) is not None
                and len(results) == 1 and len(baseline['results']) == 1
                and _docker_passed(baseline['results'][0], image) and _docker_passed(results[0], image)
                and _passed_count(results[0]) >= _passed_count(baseline['results'][0])
                and results[0].get('snapshot_digest') != baseline.get('snapshot_digest')
                and baseline.get('snapshot_digest') == baseline['results'][0].get('snapshot_digest'))
    return True
