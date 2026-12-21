"""Offline tests for merge-queue gate aggregation and docs-only scoping."""
import subprocess
from pathlib import Path

import yaml

from tools.ci import changed_scope, sibling_gates

ROOT = Path(__file__).resolve().parents[2]


def test_docs_only_skips_heavy_jobs_only_for_pr_and_queue():
    assert not changed_scope.heavy_required('pull_request', ['docs/A.md', 'README.md'])
    assert changed_scope.heavy_required('merge_group', ['docs/x/y.json'])
    assert changed_scope.heavy_required('push', ['docs/A.md'])
    assert changed_scope.heavy_required('schedule', None)


def test_fast_gate_skips_are_limited_to_draft_or_docs_only_python_web_jobs():
    for draft, heavy, expected in ((True, True, False), (False, False, True),
                                   (False, True, False)):
        for job in ('python', 'web'):
            assert changed_scope.fast_gate_skip_allowed(job, draft=draft, heavy=heavy) is expected
        for job in ('changes', 'repository', 'required'):
            assert not changed_scope.fast_gate_skip_allowed(job, draft=draft, heavy=heavy)


def test_audit_gate_matrix():
    for event in ('pull_request', 'merge_group', 'push', 'schedule', 'workflow_dispatch'):
        for draft in (True, False):
            for heavy in (True, False):
                for go in (True, False):
                    assert changed_scope.heavy_job_should_run(
                        event, draft=draft, heavy=heavy, audit_go=go
                    ) == (event != 'pull_request' or (go and heavy))


def test_audit_attestation_requires_exact_full_head_not_comment_or_generic_label():
    sha = 'a' * 40
    payload = {'pull_request': {'head': {'sha': sha}, 'labels': []}}
    pr = payload['pull_request']
    for label in ('audit-go', 'audit-go:' + 'b' * 40, 'audit-go:' + sha[:8]):
        pr['labels'] = [{'name': label}]
        assert not changed_scope.audit_go_present('pull_request', payload)
    pr['labels'] = [{'name': 'audit-go:' + sha}]
    assert changed_scope.audit_go_present('pull_request', payload)
    pr['head']['sha'] = 'b' * 40
    assert not changed_scope.audit_go_present('pull_request', payload)
    assert changed_scope.audit_go_present('merge_group', {})
    assert not changed_scope.audit_go_present('pull_request', {})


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
    from tools.ci.check_repository import (
        FAST_SCOPE_JOB_CONDITION,
        HEAVY_SCOPE_JOB_CONDITION,
        SCOPE_JOB_CONDITION,
        _enforced_job,
    )
    job = {'if': SCOPE_JOB_CONDITION, 'needs': 'changes'}
    assert _enforced_job(job, 'shard') and _enforced_job(job, 'full-stack')
    assert not _enforced_job(job, 'python') and not _enforced_job(job)
    assert _enforced_job({'if': FAST_SCOPE_JOB_CONDITION, 'needs': 'changes'}, 'python')
    assert _enforced_job({'if': FAST_SCOPE_JOB_CONDITION, 'needs': 'changes'}, 'web')
    assert not _enforced_job({'if': FAST_SCOPE_JOB_CONDITION, 'needs': 'changes'}, 'repository')
    assert _enforced_job({'if': HEAVY_SCOPE_JOB_CONDITION, 'needs': 'changes'}, 'shard')
    assert _enforced_job({'if': HEAVY_SCOPE_JOB_CONDITION, 'needs': ['changes']}, 'full-stack')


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
    assert trigger["workflows"] == ["CI - fast"]
    assert trigger["types"] == ["completed"]
    condition = " ".join(doc["jobs"]["review"]["if"].split())
    assert "github.event.workflow_run.conclusion == 'success'" in condition
    assert "github.event.workflow_run.pull_requests[0].number != null" in condition
    assert ".user.login" not in condition
    assert ".head.repo.full_name" not in condition
    assert 'pull_requests[0].number' in doc['concurrency']['group']
    assert str(doc['concurrency']['cancel-in-progress']).lower() == 'false'


def test_required_gate_checks_out_before_importing_repository_modules():
    ci = dict(_workflows())['ci.yml']
    steps = ci['jobs']['required']['steps']
    checkout = next(index for index, step in enumerate(steps)
                    if step.get('uses', '').startswith('actions/checkout@'))
    importing = next(index for index, step in enumerate(steps)
                     if 'from tools.ci.changed_scope import' in step.get('run', ''))
    assert checkout < importing


def test_deployment_and_release_exact_head_gates_remain_intact():
    from tools.ci import release_gate
    from tools.deploy.wait_for_checks import MAIN_GATES

    assert MAIN_GATES == ('CI / required', 'Security / secret scan')
    deploy = dict(_workflows())['mjobs-deployment-candidate.yml']
    runs = '\n'.join(str(step.get('run', '')) for job in deploy['jobs'].values()
                     for step in job.get('steps', []))
    assert 'tools.deploy.wait_for_checks' in runs
    assert 'CI / required' in MAIN_GATES and 'Security / secret scan' in MAIN_GATES
    assert 'integration.yml' in release_gate.WORKFLOWS
    source = (ROOT / 'tools/ci/release_gate.py').read_text('utf-8')
    assert "run['head_sha'] == sha" in source
    assert "run['event'] in {'push', 'workflow_dispatch', 'schedule'}" in source


def test_cancel_in_progress_is_never_unconditional_for_push_or_queue_runs():
    for name, doc in _workflows():
        concurrency = doc.get('concurrency')
        if not isinstance(concurrency, dict):
            continue
        cancel = str(concurrency.get('cancel-in-progress', '')).strip()
        if name == 'ci.yml':
            assert cancel == "${{ github.event_name == 'pull_request' && github.event.action == 'synchronize' }}"
            group = concurrency['group']
            assert "fast-pr-{0}" in group and "fast-{0}" in group
        else:
            assert cancel in {"${{ github.event_name == 'pull_request' && github.event.action == 'synchronize' }}", 'false', "${{ github.event_name == 'pull_request' }}"}, (name, cancel)
            if cancel == "${{ github.event_name == 'pull_request' }}":
                group = str(concurrency.get('group', ''))
                triggers = doc.get('on', {})
                trigger_names = set(triggers) if isinstance(triggers, dict) else {triggers}
                if 'pull_request' in trigger_names:
                    assert 'github.event.pull_request.number' in group and 'github.ref' in group, (name, group)
                else:
                    assert name == 'mjobs-deployment-candidate.yml'


def test_ci_and_sibling_workflows_rerun_on_ready_for_review():
    docs = dict(_workflows())
    for name in ('ci.yml', 'integration.yml', 'connected-acceptance.yml',
                 'dependency-review.yml', 'secret-scan.yml'):
        assert 'ready_for_review' in docs[name]['on']['pull_request']['types'], name
    ci = docs['ci.yml']
    assert ci['jobs']['required']['if'] == 'always()'
    assert "needs.changes.outputs.audit_go == 'true'" in ci['jobs']['python']['if']
    assert "needs.changes.outputs.heavy == 'true'" in ci['jobs']['web']['if']
    assert "needs.changes.outputs.audit_go == 'true'" in docs['integration.yml']['jobs']['shard']['if']
    assert "needs.changes.outputs.audit_go == 'true'" in docs['connected-acceptance.yml']['jobs']['full-stack']['if']
    assert 'github.event.pull_request.draft == false' in docs['dependency-review.yml']['jobs']['review']['if']
    assert 'github.event.pull_request.draft == false' in docs['secret-scan.yml']['jobs']['scan']['if']
    integration_required = docs['integration.yml']['jobs']['required']
    post_shard = [step for step in integration_required['steps']
                  if step.get('uses', '').startswith(('actions/checkout@', 'actions/download-artifact@'))
                  or step.get('name', '').startswith('Reconcile every exact integration')]
    assert len(post_shard) == 3
    assert all("env.AUDIT_GO == 'true'" in step.get('if', '') for step in post_shard)


def test_merge_group_uses_separate_non_cancelling_ci_group():
    ci = dict(_workflows())['ci.yml']['concurrency']
    assert 'github.event_name == \'pull_request\'' in ci['cancel-in-progress']
    assert "format('fast-{0}', github.ref)" in ci['group']
    assert "format('fast-pr-{0}', github.event.pull_request.number)" in ci['group']


def test_audit_gate_workflows_keep_hosted_readonly_and_required_fail_closed():
    docs = dict(_workflows())
    for name in ('ci.yml', 'integration.yml', 'connected-acceptance.yml'):
        doc = docs[name]
        assert {'labeled', 'unlabeled'} <= set(doc['on']['pull_request']['types'])
        assert 'pull_request_target' not in doc['on']
        assert doc['permissions'] == {'contents': 'read'}
        for job in doc['jobs'].values():
            assert job['runs-on'] == 'ubuntu-24.04'
        required = doc['jobs']['required']
        assert required['if'] == 'always()'
        script = '\n'.join(step.get('run', '') for step in required['steps'])
        assert 'Independent exact-head audit GO required' in script
        assert required['env']['AUDIT_GO'] == '${{ needs.changes.outputs.audit_go }}'


def test_required_script_rejects_unaudited_and_skipped_heavy_heads(monkeypatch):
    import json

    import pytest
    steps = dict(_workflows())['ci.yml']['jobs']['required']['steps']
    script = next(step['run'] for step in steps if 'fast_gate_skip_allowed' in step.get('run', ''))
    script = script.split("python - <<'PY'\n", 1)[1].rsplit('PY', 1)[0]
    results = {name: {'result': 'success'} for name in ('changes', 'python', 'web', 'repository')}
    monkeypatch.setenv('RESULTS', json.dumps(results))
    monkeypatch.setenv('IS_DRAFT', 'true')
    monkeypatch.setenv('HEAVY', 'true')
    monkeypatch.setenv('AUDIT_GO', 'false')
    with pytest.raises(SystemExit, match='audit GO required'):
        exec(script, {})  # noqa: S102 - execute the checked-in aggregate as the behavioral oracle
    monkeypatch.setenv('AUDIT_GO', 'true')
    exec(script, {})  # noqa: S102 - execute the checked-in aggregate as the behavioral oracle
    results['python']['result'] = 'skipped'
    monkeypatch.setenv('RESULTS', json.dumps(results))
    with pytest.raises(SystemExit, match='failed, skipped or cancelled'):
        exec(script, {})  # noqa: S102 - execute the checked-in aggregate as the behavioral oracle


def test_scope_cli_outputs_head_bound_attestation(tmp_path, monkeypatch):
    import json
    event = tmp_path / 'event.json'
    output = tmp_path / 'output'
    sha = 'a' * 40
    event.write_text(json.dumps({'pull_request': {'head': {'sha': sha},
                     'labels': [{'name': 'audit-go:' + sha}]}}))
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'pull_request')
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event))
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    monkeypatch.setattr(changed_scope, 'changed_paths', lambda: ['services/test.py'])
    assert changed_scope.main() == 0
    assert output.read_text() == 'audit_go=true\nheavy=true\n'
