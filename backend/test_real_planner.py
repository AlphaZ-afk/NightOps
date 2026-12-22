"""Offline tests for at-most-once free-tier planning; no provider calls."""
import json
import pytest

try:
    from backend.real_planner import plan_findings, PlanningUnavailable
except ModuleNotFoundError:
    from real_planner import plan_findings, PlanningUnavailable


class BudgetDouble:
    model = 'groq:test-model'
    call_tokens = 4096
    timeout = 30
    def __init__(self, response):
        self.response = response
        self.calls = 0
        self.reservations = []
        self.errors = []
    def _reserve(self, *, preserve_review=False):
        self.reservations.append(preserve_review)
        return 'day'
    def invoke(self, request):
        self.calls += 1
        assert request['role'] == 'planning'
        return self.response
    def _record(self, day, usage):
        return usage
    def note_provider_error(self, category):
        self.errors.append(category)


CANDIDATES = [{'issue_id':'issue', 'file':'backend/core.py', 'line':1,
               'base_commit':'a' * 40, 'rule':'python:S1', 'severity':'MINOR', 'message':'Review'}]


def test_planning_checkpoints_and_reuses_completed_result(tmp_path):
    budget = BudgetDouble({'raw':json.dumps({'indices':[0], 'summary':'Prioritize issue'}),
                           'usage':{'inputTokens':10, 'outputTokens':20}})
    first = plan_findings(tmp_path / 'plans.sqlite', budget, 'run', CANDIDATES)
    assert first['issue_ids'] == ['issue']
    assert budget.reservations == [True]
    assert plan_findings(tmp_path / 'plans.sqlite', budget, 'run', CANDIDATES) == first
    assert budget.calls == 1
    with pytest.raises(PlanningUnavailable):
        plan_findings(tmp_path / 'plans.sqlite', budget, 'run', [dict(CANDIDATES[0], line=2)])
    assert budget.calls == 1


def test_planning_uses_existing_free_tier_budget(tmp_path, monkeypatch):
    try:
        from backend.repair_demo import FreeTierDemoBudget
    except ModuleNotFoundError:
        from repair_demo import FreeTierDemoBudget
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    budget = FreeTierDemoBudget(tmp_path / 'shared.sqlite', max_requests=3, daily_tokens=12288,
        invoke=lambda request: {'raw':json.dumps({'indices':[0], 'summary':'Prioritize issue'}),
                                'usage':{'inputTokens':10, 'outputTokens':20}})
    result = plan_findings(tmp_path / 'plans.sqlite', budget, 'run', CANDIDATES)
    assert result['base_commit'] == 'a' * 40
    assert budget.status()['usage'][0]['requests'] == 1
    assert budget.status()['usage'][0]['reserved_tokens'] == 4096


@pytest.mark.parametrize('response', [
    {'error':'rate_limited'},
    {'raw':'not json', 'usage':{'inputTokens':1, 'outputTokens':1}},
    {'raw':'{"indices":[true],"summary":"bad"}', 'usage':{'inputTokens':1, 'outputTokens':1}},
    {'raw':'{"indices":[0],"summary":"ok"}'},
])
def test_planning_failures_are_not_replayed(tmp_path, response):
    budget = BudgetDouble(response)
    for _ in range(2):
        with pytest.raises(PlanningUnavailable):
            plan_findings(tmp_path / 'plans.sqlite', budget, 'run', CANDIDATES)
    assert budget.calls == 1
