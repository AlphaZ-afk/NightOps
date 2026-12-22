"""Shared persisted-evidence morning report formatting."""


def _repair_lifecycle(item, history):
    """Describe persisted observations; missing history never implies a correction."""
    evidence = item.get('verification_evidence')
    evidence = evidence if isinstance(evidence, dict) else {}
    digest = item.get('patch_digest')
    bound = (isinstance(digest, str) and bool(digest)
             and evidence.get('patch_digest') == digest
             and evidence.get('execution_id') == item.get('execution_id')
             and evidence.get('base_commit') == item.get('base_commit'))
    checkpoints = []
    for event in history or []:
        details = event.get('details', {})
        if (event.get('event') == 'verification_checkpoint' and isinstance(details, dict)
                and details.get('execution_id') == item.get('execution_id')
                and isinstance(details.get('evidence'), dict)):
            checkpoints.append(details['evidence'])
    rejected = sum(entry.get('status') == 'failed' for entry in checkpoints)
    correction_attempted = any(entry.get('status') == 'failed' for entry in checkpoints[:-1])
    review = evidence.get('review') if bound else None
    review_status = review.get('status') if isinstance(review, dict) else None
    reviewed = (review_status in ('passed', 'failed') and review.get('patch_digest') == digest
                and review.get('execution_id') == item.get('execution_id')
                and review.get('base_commit') == item.get('base_commit'))
    verified = bound and evidence.get('status') == 'passed'
    return {'job_id': item['id'], 'state': item.get('state'),
            'generated': True if isinstance(digest, str) and digest else None,
            'history_available': history is not None, 'rejected_attempts': rejected if history is not None else None,
            'correction_attempted': correction_attempted if history is not None else None,
            'corrected_and_verified': bool(correction_attempted and verified) if history is not None else None,
            'verified': bool(verified), 'reviewed': bool(reviewed),
            'review_status': review_status if reviewed else None,
            'review_rejected': bool(reviewed and review_status == 'failed'),
            'approval_pending': item.get('state') == 'awaiting_approval'}


def render_morning_report(job, repair_jobs, *, repair_events=None):
    return {
        'run_id': job['id'], 'phase': job['phase'], 'source': job.get('source', 'compiler'),
        'findings': job.get('scan', {}).get('candidates', []),
        'proposed_fixes': job.get('tasks', []),
        'verification': job.get('verification'), 'quality_gate': job.get('quality_gate'),
        'repair_verification': repair_jobs,
        'repair_lifecycle': [_repair_lifecycle(item, repair_events.get(item['id']) if repair_events is not None else None)
                             for item in repair_jobs],
        'pending_repair_checks': [{'job_id': item['id'], 'state': item['state']} for item in repair_jobs
                                  if item.get('state') in ('awaiting_review', 'awaiting_reanalysis')],
        'repair_failures': [{'job_id': item['id'], 'state': item['state']} for item in repair_jobs
                            if item.get('state') == 'failed'],
        'failures': [event for event in job.get('events', []) if event.get('type') == 'error'],
        'costs': {'reserved_usd': job.get('cost_reserved_usd', 0), 'usage': job.get('usage', {})},
        'pending_approvals': ([{'digest': job.get('digest'), 'kind': 'patch'}]
                              if job['phase'] == 'approval' and job.get('diff') else []),
        'events': job.get('events', []),
        'execution': 'Live repository repair disabled: sandbox isolation and Tirion CLI capabilities have not been verified.',
    }
