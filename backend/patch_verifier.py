"""Fail-closed verification contracts for isolated repair execution.

A worktree is not a sandbox. This module deliberately contains no process
launcher or remote reviewer: production verification remains unavailable until
an independently enforced isolation boundary and reviewer are implemented.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone

# Only these server-owned identifiers can ever map to commands; task text is
# never interpreted as a command or passed through a shell.
COMMANDS = {
    'python_tests': (('python', '-m', 'unittest', 'discover', '-s', 'backend'), 120, 16384),
}
MAX_OUTPUT_BYTES = 16384


class DisabledVerifier:
    """No production execution is safe until isolation is established."""

    def baseline(self, task, workspace, execution_id):
        return {'status': 'not_executed', 'base_commit': workspace.base_commit,
                'execution_id': execution_id, 'criteria': list(task.verification_criteria),
                'results': [{'criterion': criterion, 'status': 'not_executed'}
                            for criterion in task.verification_criteria],
                'reason': 'isolated verification is unavailable'}

    def verify(self, task, workspace, execution_id, patch, baseline):
        return evidence(task, workspace.base_commit, execution_id, patch, baseline,
                        [{'criterion': criterion, 'status': 'not_executed'}
                         for criterion in task.verification_criteria],
                        {'status': 'not_executed', 'base_commit': workspace.base_commit,
                         'execution_id': execution_id, 'patch_digest': hashlib.sha256(patch).hexdigest(),
                         'reason': 'reviewer unavailable'}, status='not_executed')


def evidence(task, base_commit, execution_id, patch, baseline, results, review, *, status='not_executed'):
    """Record the producer's explicit overall status without inferring success."""
    return {'status': status, 'base_commit': base_commit, 'execution_id': execution_id,
            'patch_digest': hashlib.sha256(patch).hexdigest(),
            'verified_at': datetime.now(timezone.utc).isoformat(),
            'criteria': list(task.verification_criteria), 'baseline': baseline,
            'results': results, 'review': review}


def is_approved(value, task, base, execution_id, digest):
    """Validate all evidence on both approval and delivery; unknown data fails closed."""
    if not isinstance(value, dict) or not isinstance(value.get('baseline'), dict):
        return False
    if (value.get('status') != 'passed' or value.get('base_commit') != base or value.get('execution_id') != execution_id
            or value.get('patch_digest') != digest or value.get('criteria') != list(task.verification_criteria)):
        return False
    baseline = value['baseline']
    results = value.get('results')
    review = value.get('review')
    if (baseline.get('status') != 'passed' or baseline.get('base_commit') != base or baseline.get('execution_id') != execution_id
            or baseline.get('criteria') != list(task.verification_criteria)
            or not isinstance(baseline.get('results'), list) or not isinstance(results, list)
            or not isinstance(review, dict) or review.get('status') != 'passed'
            or review.get('base_commit') != base or review.get('execution_id') != execution_id
            or review.get('patch_digest') != digest):
        return False
    def valid(rows):
        return (len(rows) == len(task.verification_criteria)
                and all(isinstance(row, dict) and row.get('criterion') == criterion
                        and row.get('status') == 'passed'
                        for row, criterion in zip(rows, task.verification_criteria)))
    return valid(baseline['results']) and valid(results)
