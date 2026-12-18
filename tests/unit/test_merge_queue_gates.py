"""Offline tests for merge-queue gate aggregation and docs-only scoping."""
from tools.ci import changed_scope, sibling_gates


def test_docs_only_skips_heavy_jobs_only_for_pr_and_queue():
    assert not changed_scope.heavy_required('pull_request', ['docs/A.md', 'README.md'])
    assert not changed_scope.heavy_required('merge_group', ['docs/x/y.json'])
    assert changed_scope.heavy_required('push', ['docs/A.md'])
    assert changed_scope.heavy_required('schedule', None)


def test_scope_fails_safe():
    assert changed_scope.heavy_required('pull_request', None)
    assert changed_scope.heavy_required('pull_request', [])
    assert changed_scope.heavy_required('pull_request', ['tests/fixtures/a.md'])
    assert changed_scope.heavy_required('pull_request', ['docs/A.md', 'services/x.py'])
    assert changed_scope.heavy_required('pull_request', ['.github/workflows/ci.yml'])
    assert changed_scope.heavy_required('pull_request', ['tools/ci/x.md'])


def test_sibling_verdicts():
    ok = {name: 'SUCCESS' for name in sibling_gates.SIBLING_GATES}
    assert sibling_gates.evaluate(ok) == 'pass'
    assert sibling_gates.evaluate({**ok, 'Security / secret scan': 'SKIPPED'}) == 'pass'
    assert sibling_gates.evaluate({**ok, 'Security / secret scan': 'MISSING'}) == 'wait'
    assert sibling_gates.evaluate({**ok, 'Security / secret scan': 'PENDING'}) == 'wait'
    for bad in ('FAILURE', 'CANCELLED', 'TIMED_OUT', 'NEUTRAL'):
        assert sibling_gates.evaluate({**ok, 'Security / secret scan': bad}) == 'fail'


def test_only_scope_condition_keeps_a_job_an_enforced_boundary():
    from tools.ci.check_repository import SCOPE_JOB_CONDITION, _enforced_job
    assert _enforced_job({})
    assert _enforced_job({'if': SCOPE_JOB_CONDITION, 'needs': 'changes'})
    assert _enforced_job({'if': SCOPE_JOB_CONDITION, 'needs': ['changes']})
    assert not _enforced_job({'if': SCOPE_JOB_CONDITION})
    assert not _enforced_job({'if': "github.actor == 'x'", 'needs': 'changes'})
    assert not _enforced_job({'if': 'always()', 'needs': 'changes'})
    assert not _enforced_job({'continue-on-error': 'true'})
