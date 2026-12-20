"""Offline tests for merge-queue gate aggregation and docs-only scoping."""
import subprocess
from pathlib import Path

import yaml

from tools.ci import changed_scope, sibling_gates

ROOT = Path(__file__).resolve().parents[2]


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
    heavy = 'Integration / PostgreSQL and Redis'
    # A skip is legitimate only for heavy gates on a documentation-only exact head.
    assert sibling_gates.evaluate({**ok, heavy: 'SKIPPED'}, docs_only=True) == 'pass'
    assert sibling_gates.evaluate({**ok, heavy: 'SKIPPED'}, docs_only=False) == 'fail'
    assert sibling_gates.evaluate({**ok, heavy: 'SKIPPED'}) == 'fail'
    for gate in ('Security / secret scan', 'Dependencies / introduced vulnerabilities'):
        assert sibling_gates.evaluate({**ok, gate: 'SKIPPED'}, docs_only=True) == 'fail'
    assert sibling_gates.evaluate({**ok, 'Security / secret scan': 'MISSING'}) == 'wait'
    assert sibling_gates.evaluate({**ok, 'Security / secret scan': 'PENDING'}) == 'wait'
    for bad in ('FAILURE', 'CANCELLED', 'TIMED_OUT', 'NEUTRAL'):
        assert sibling_gates.evaluate({**ok, 'Security / secret scan': bad}) == 'fail'


def test_scope_condition_is_only_accepted_on_heavy_jobs():
    from tools.ci.check_repository import SCOPE_JOB_CONDITION, _enforced_job
    job = {'if': SCOPE_JOB_CONDITION, 'needs': 'changes'}
    assert _enforced_job(job, 'shard') and _enforced_job(job, 'full-stack')
    assert not _enforced_job(job, 'python') and not _enforced_job(job)


def test_only_scope_condition_keeps_a_job_an_enforced_boundary():
    from tools.ci.check_repository import SCOPE_JOB_CONDITION, _enforced_job
    assert _enforced_job({})
    assert _enforced_job({'if': SCOPE_JOB_CONDITION, 'needs': 'changes'}, 'shard')
    assert _enforced_job({'if': SCOPE_JOB_CONDITION, 'needs': ['changes']}, 'shard')
    assert not _enforced_job({'if': SCOPE_JOB_CONDITION})
    assert not _enforced_job({'if': "github.actor == 'x'", 'needs': 'changes'})
    assert not _enforced_job({'if': 'always()', 'needs': 'changes'})
    assert not _enforced_job({'continue-on-error': 'true'})


def _git(cwd, *args):
    subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True)


def test_rename_into_docs_still_requires_heavy_jobs(tmp_path, monkeypatch):
    _git(tmp_path, 'init', '-q')
    _git(tmp_path, 'config', 'user.email', 't@example.invalid')
    _git(tmp_path, 'config', 'user.name', 't')
    _git(tmp_path, 'config', 'commit.gpgsign', 'false')
    (tmp_path / '.github').mkdir()
    (tmp_path / 'docs').mkdir()
    body = ''.join(f'line {i}\n' for i in range(40))
    (tmp_path / '.github' / 'gate.yml').write_text(body)
    _git(tmp_path, 'add', '-A')
    _git(tmp_path, 'commit', '-q', '-m', 'base')
    _git(tmp_path, 'mv', '.github/gate.yml', 'docs/gate.md')
    _git(tmp_path, 'commit', '-q', '-m', 'rename into docs')
    monkeypatch.chdir(tmp_path)
    paths = changed_scope.changed_paths()
    assert '.github/gate.yml' in paths and 'docs/gate.md' in paths
    assert changed_scope.heavy_required('pull_request', paths)


def test_sibling_lookup_errors(monkeypatch):
    from http.client import IncompleteRead
    from urllib.error import HTTPError
    sha = 'a' * 40
    calls = []

    def boom(error):
        def lookup(*args, **kwargs):
            calls.append(1)
            raise error
        return lookup
    monkeypatch.setattr(sibling_gates.time, 'sleep', lambda seconds: None)
    forbidden = HTTPError('https://api.github.com', 403, 'forbidden', {}, None)
    monkeypatch.setattr(sibling_gates, 'retrieve_checks', boom(forbidden))
    assert sibling_gates.main(['--sha', sha, '--heavy', 'true']) == 1 and len(calls) == 1
    calls.clear()
    monkeypatch.setattr(sibling_gates, 'retrieve_checks', boom(IncompleteRead(b'')))
    assert sibling_gates.main(['--sha', sha, '--heavy', 'true']) == 1
    assert len(calls) == sibling_gates.MAX_TRANSIENT_RETRIES + 1


def _workflows():
    for path in sorted((ROOT / '.github/workflows').glob('*.yml')):
        yield path.name, yaml.load(path.read_text('utf-8'), Loader=yaml.BaseLoader)


GATING_WORKFLOWS = ('ci.yml', 'integration.yml', 'connected-acceptance.yml',
                    'dependency-review.yml', 'secret-scan.yml')


def test_every_gating_workflow_runs_on_merge_group():
    docs = dict(_workflows())
    for name in GATING_WORKFLOWS:
        assert 'merge_group' in docs[name]['on'], name


def test_integration_runs_for_pr_queue_manual_and_nightly_only():
    doc = dict(_workflows())["integration.yml"]
    triggers = doc["on"]
    assert {"pull_request", "merge_group", "workflow_dispatch", "schedule"} <= set(triggers)
    assert "push" not in triggers
    assert triggers["schedule"] == [{"cron": "17 3 * * *"}]
    assert doc["jobs"]["required"]["name"] == "Integration / PostgreSQL and Redis"


def test_verification_comment_workflow_is_pr_success_only_and_runner_skips_pushes():
    doc = dict(_workflows())["verified-review.yml"]
    trigger = doc["on"]["workflow_run"]
    assert trigger["workflows"] == [
        "CI - fast", "Integration - PostgreSQL and Redis", "Connected acceptance — synthetic",
        "Dependency review", "Secret scan - reviewed history",
    ]
    assert trigger["types"] == ["completed"]
    condition = " ".join(doc["jobs"]["review"]["if"].split())
    assert "github.event.workflow_run.conclusion == 'success'" in condition
    assert "github.event.workflow_run.pull_requests[0].number != null" in condition
    assert ".user.login" not in condition
    assert ".head.repo.full_name" not in condition


def test_cancel_in_progress_is_never_unconditional_for_push_or_queue_runs():
    for name, doc in _workflows():
        concurrency = doc.get('concurrency')
        if not isinstance(concurrency, dict):
            continue
        cancel = str(concurrency.get('cancel-in-progress', '')).strip()
        assert cancel in {'false', "${{ github.event_name == 'pull_request' }}"}, (name, cancel)
