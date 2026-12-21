"""Explicit, synthetic live Omega reviewer smoke test; never run on import."""
import json
import os
from pathlib import Path
import tempfile

from omega_reviewer import OmegaReviewer
from tirion_worker import RepairTask


class SyntheticWorkspace:
    base_commit = 'a' * 40
    patch = b'--- a/backend/example.py\n+++ b/backend/example.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n'

    def inspect_changes(self):
        return ['backend/example.py']

    def validate_patch(self, patch):
        if patch != self.patch:
            raise ValueError('Unexpected synthetic patch')

    def generate_patch(self):
        return self.patch


def main():
    if os.getenv('NIGHTOPS_REVIEW_SMOKE') != '1':
        raise SystemExit('Set NIGHTOPS_REVIEW_SMOKE=1 to permit one real provider call.')
    issue = {'key': 'synthetic-1', 'message': 'Replace the sample value', 'file': 'backend/example.py'}
    task = RepairTask('synthetic-1', ('backend/example.py',), 'Update the synthetic example.',
                      ('Run tests',), ('backend_pytest',), True, json.dumps(issue))
    workspace = SyntheticWorkspace()
    result = {'status': 'passed', 'command_id': 'backend_pytest', 'exit_code': 0}
    baseline = {'status': 'passed', 'base_commit': workspace.base_commit, 'execution_id': 'synthetic-execution',
                'image_id': 'sha256:' + 'a' * 64, 'snapshot_digest': '1' * 64, 'results': [result]}
    with tempfile.TemporaryDirectory(prefix='nightops-review-smoke-') as directory:
        reviewer = OmegaReviewer.from_environment(Path(directory) / 'budget.sqlite')
        review = reviewer(task, workspace, 'synthetic-execution', workspace.patch, baseline, result)
        print(json.dumps({'status': review['status'], 'verdict': review.get('verdict'),
                          'reason': review.get('reason'), 'usage': review.get('usage')}))
        if review['status'] not in ('passed', 'failed'):
            raise SystemExit(1)


if __name__ == '__main__':
    main()
