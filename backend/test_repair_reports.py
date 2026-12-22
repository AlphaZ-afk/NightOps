"""Offline report classification tests based only on persisted evidence."""
try:
    from backend.repair_reports import render_morning_report
except ModuleNotFoundError:
    from repair_reports import render_morning_report


def test_report_distinguishes_rejected_corrected_verified_reviewed_and_pending():
    binding = {'base_commit': 'base', 'execution_id': 'exec', 'patch_digest': 'digest'}
    evidence = {**binding, 'status': 'passed', 'review': {**binding, 'status': 'passed'}}
    job = {'id': 'repair', 'state': 'awaiting_approval', 'verification_evidence': evidence, **binding}
    events = [
        {'event': 'verification_checkpoint', 'details': {'execution_id': 'exec', 'evidence': {'status': 'failed'}}},
        {'event': 'verification_checkpoint', 'details': {'execution_id': 'exec', 'evidence': {'status': 'passed'}}},
    ]
    report = render_morning_report({'id': 'run', 'phase': 'complete'}, [job], repair_events={'repair': events})
    lifecycle = report['repair_lifecycle'][0]
    assert lifecycle['generated'] is True
    assert lifecycle['rejected_attempts'] == 1
    assert lifecycle['correction_attempted'] is True
    assert lifecycle['corrected_and_verified'] is True
    assert lifecycle['verified'] is True and lifecycle['reviewed'] is True
    assert lifecycle['review_status'] == 'passed' and lifecycle['review_rejected'] is False
    assert lifecycle['approval_pending'] is True


def test_report_does_not_infer_correction_or_review_from_pending_or_stale_evidence():
    binding = {'base_commit': 'base', 'execution_id': 'exec', 'patch_digest': 'digest'}
    evidence = {**binding, 'status': 'passed', 'review': {**binding, 'status': 'not_executed'}}
    job = {'id': 'repair', 'state': 'awaiting_review', 'verification_evidence': evidence, **binding}
    lifecycle = render_morning_report({'id': 'run', 'phase': 'complete'}, [job])['repair_lifecycle'][0]
    assert lifecycle['generated'] is True and lifecycle['verified'] is True
    assert lifecycle['history_available'] is False and lifecycle['corrected_and_verified'] is None
    assert lifecycle['reviewed'] is False and lifecycle['approval_pending'] is False
    evidence['patch_digest'] = 'stale'
    lifecycle = render_morning_report({'id': 'run', 'phase': 'complete'}, [job])['repair_lifecycle'][0]
    assert lifecycle['verified'] is False and lifecycle['reviewed'] is False


def test_report_marks_review_rejection_without_claiming_approval_pending():
    binding = {'base_commit': 'base', 'execution_id': 'exec', 'patch_digest': 'digest'}
    job = {'id': 'repair', 'state': 'failed', **binding,
           'verification_evidence': {**binding, 'status': 'passed', 'review': {**binding, 'status': 'failed'}}}
    lifecycle = render_morning_report({'id': 'run', 'phase': 'complete'}, [job],
                                      repair_events={'repair': []})['repair_lifecycle'][0]
    assert lifecycle['reviewed'] and lifecycle['review_rejected']
    assert lifecycle['review_status'] == 'failed' and not lifecycle['approval_pending']
    assert lifecycle['rejected_attempts'] == 0 and not lifecycle['corrected_and_verified']
