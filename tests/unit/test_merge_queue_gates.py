"""Offline tests for merge-queue gate aggregation and docs-only scoping."""
import json
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from tools.ci import changed_scope, sibling_gates
from tools.ci.check_repository import ROUTED_DOCKER_RUNS_ON, ROUTED_JOBS, ROUTED_RUNS_ON
from tools.ci import local_route
from tools.ci.local_route import local_available

NOW = 1_800_000_000

ROOT = Path(__file__).resolve().parents[2]


def test_docs_only_skips_heavy_jobs_only_for_pr_and_queue():
    assert not changed_scope.heavy_required('pull_request', ['docs/A.md', 'README.md'])
    assert changed_scope.heavy_required('merge_group', ['docs/x/y.json'])
    assert changed_scope.heavy_required('push', ['docs/A.md'])
    assert changed_scope.heavy_required('schedule', None)


def test_fast_gate_skips_are_limited_to_draft_or_docs_only_python_web_jobs():
    for draft, heavy, expected in ((True, True, True), (False, False, True),
                                   (False, True, False)):
        for job in ('python', 'web'):
            assert changed_scope.fast_gate_skip_allowed(job, draft=draft, heavy=heavy) is expected
        for job in ('changes', 'repository', 'required'):
            assert not changed_scope.fast_gate_skip_allowed(job, draft=draft, heavy=heavy)


def test_heavy_jobs_run_only_outside_pull_requests_and_once_in_the_merge_queue():
    cases = (
        ('pull_request', True, True, False),
        ('pull_request', False, True, False),
        ('pull_request', False, False, False),
        ('merge_group', False, True, True),
        ('merge_group', False, False, True),
        ('push', False, False, True),
        ('workflow_dispatch', False, False, True),
    )
    for event, draft, heavy, expected in cases:
        assert changed_scope.heavy_job_should_run(event, draft=draft, heavy=heavy) is expected
    assert changed_scope.heavy_required('merge_group', ['docs/policy.md'])


def test_scope_fails_safe():
    assert changed_scope.heavy_required('pull_request', None)
    assert changed_scope.heavy_required('pull_request', [])
    assert changed_scope.heavy_required('pull_request', ['tests/fixtures/a.md'])
    assert changed_scope.heavy_required('pull_request', ['docs/A.md', 'services/x.py'])
    assert changed_scope.heavy_required('pull_request', ['.github/workflows/ci.yml'])
    assert changed_scope.heavy_required('pull_request', ['tools/ci/x.md'])


def _needs(overrides=None, **results):
    values = {name: 'success' for name in sibling_gates.REQUIRED_NEED_NAMES}
    if overrides:
        values.update(overrides)
    values.update(results)
    return {name: {'result': value} for name, value in values.items()}


def test_sibling_verdicts_fail_closed_on_every_non_success():
    ok = _needs()
    for event in ('pull_request', 'merge_group', 'push', 'workflow_dispatch'):
        assert sibling_gates.evaluate(ok, event=event) == 'pass', event
    for gate in sibling_gates.SIBLING_GATE_NAMES:
        for bad in ('failure', 'cancelled', 'timed_out', 'action_required',
                    'stale', 'startup_failure', 'neutral', 'unknown', ''):
            needs = _needs({gate: bad})
            assert sibling_gates.evaluate(needs, event='pull_request') == 'fail', (gate, bad)
            assert sibling_gates.evaluate(needs, event='merge_group') == 'fail', (gate, bad)
            assert sibling_gates.errors(needs, event='pull_request')
    for gate in ('changes', 'python', 'web', 'repository'):
        assert sibling_gates.evaluate(_needs({gate: 'failure'}), event='merge_group') == 'fail'
    malformed = _needs()
    malformed['secret_scan'] = {'outputs': {}}
    assert sibling_gates.evaluate(malformed, event='pull_request') == 'fail'
    missing = _needs()
    missing.pop('integration')
    assert sibling_gates.evaluate(missing, event='pull_request') == 'fail'
    extra = _needs()
    extra['extra'] = {'result': 'success'}
    assert sibling_gates.evaluate(extra, event='pull_request') == 'fail'
    assert sibling_gates.evaluate(None, event='pull_request') == 'fail'
    assert sibling_gates.evaluate(ok, event='schedule') == 'fail'
    assert sibling_gates.evaluate(_needs(python='skipped'), event='merge_group') == 'fail'


def test_sibling_skip_semantics_preserve_draft_docs_light_pr_and_merge_queue():
    draft = _needs(python='skipped', web='skipped', integration='skipped',
                   connected_acceptance='skipped', dependency_review='skipped',
                   secret_scan='skipped')
    assert sibling_gates.evaluate(draft, event='pull_request', draft=True, heavy=True) == 'pass'
    assert sibling_gates.evaluate(draft, event='pull_request', draft=True, heavy=True,
                                  deferred=True) == 'pass'
    assert sibling_gates.evaluate(_needs(changes='skipped'), event='pull_request', draft=True) == 'fail'
    assert sibling_gates.evaluate(_needs(repository='skipped'), event='pull_request', draft=True) == 'fail'
    docs = _needs(python='skipped', web='skipped', integration='skipped',
                  connected_acceptance='skipped')
    assert sibling_gates.evaluate(docs, event='pull_request', heavy=False, deferred=True) == 'pass'
    for gate in sibling_gates.LIGHT_GATE_NAMES:
        assert sibling_gates.evaluate(_needs({gate: 'skipped'}), event='pull_request',
                                      heavy=False, deferred=True) == 'fail'
        assert sibling_gates.evaluate(_needs({gate: 'skipped'}), event='pull_request',
                                      heavy=True, deferred=True) == 'fail'
    heavy_skipped = _needs(integration='skipped', connected_acceptance='skipped')
    assert sibling_gates.evaluate(heavy_skipped, event='pull_request', deferred=True) == 'pass'
    for gate in sibling_gates.HEAVY_GATE_NAMES:
        assert sibling_gates.evaluate(_needs({gate: 'skipped'}), event='pull_request',
                                      deferred=False, heavy=True) == 'fail'
    assert sibling_gates.evaluate(heavy_skipped, event='merge_group') == 'fail'
    assert sibling_gates.evaluate(_needs(), event='merge_group', deferred=True) == 'fail'
    assert sibling_gates.evaluate(_needs(), event='merge_group') == 'pass'
    for event in ('push', 'workflow_dispatch'):
        assert sibling_gates.evaluate(_needs(integration='skipped', connected_acceptance='skipped',
                                             dependency_review='skipped', secret_scan='skipped'),
                                       event=event) == 'pass'
        assert sibling_gates.evaluate(_needs(secret_scan='failure'), event=event) == 'fail'


def test_scope_condition_is_only_accepted_on_heavy_jobs():
    from tools.ci.check_repository import (FAST_SCOPE_JOB_CONDITION, HEAVY_SCOPE_JOB_CONDITION,
                                           SCOPE_JOB_CONDITION, _enforced_job)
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


def test_required_evaluator_cli_reads_exact_env_and_fails_closed(monkeypatch, capsys):
    for name in ('RESULTS', 'EVENT_NAME', 'IS_DRAFT', 'HEAVY', 'DEFER_HEAVY'):
        monkeypatch.delenv(name, raising=False)
    assert sibling_gates.main([]) == 1
    monkeypatch.setenv('RESULTS', '{bad json')
    assert sibling_gates.main([]) == 1
    monkeypatch.setenv('RESULTS', json.dumps(_needs()))
    monkeypatch.setenv('EVENT_NAME', 'pull_request')
    monkeypatch.setenv('IS_DRAFT', 'false')
    monkeypatch.setenv('HEAVY', 'true')
    monkeypatch.setenv('DEFER_HEAVY', 'false')
    assert sibling_gates.main([]) == 0
    assert 'Every required fast and sibling gate passed' in capsys.readouterr().out
    monkeypatch.setenv('DEFER_HEAVY', 'true')
    monkeypatch.setenv('RESULTS', json.dumps(_needs(integration='skipped', connected_acceptance='skipped')))
    assert sibling_gates.main([]) == 0
    assert 'heavy validation runs only in the merge queue' in capsys.readouterr().out
    monkeypatch.setenv('EVENT_NAME', 'merge_group')
    assert sibling_gates.main([]) == 1
    monkeypatch.setenv('DEFER_HEAVY', 'false')
    monkeypatch.setenv('RESULTS', json.dumps(_needs(secret_scan='skipped')))
    assert sibling_gates.main([]) == 1
    monkeypatch.setenv('HEAVY', 'maybe')
    assert sibling_gates.main([]) == 1


def test_required_evaluator_has_no_label_or_check_run_lookup():
    source = (ROOT / 'tools/ci/sibling_gates.py').read_text('utf-8')
    assert 'audit-go' not in source
    assert 'retrieve_checks' not in source
    assert 'GH_TOKEN' not in source
    assert 'GATE_SHA' not in source


def _workflows():
    for path in sorted((ROOT / '.github/workflows').glob('*.yml')):
        yield path.name, yaml.load(path.read_text('utf-8'), Loader=yaml.BaseLoader)


GATING_WORKFLOWS = ('ci.yml', 'integration.yml', 'connected-acceptance.yml',
                    'dependency-review.yml', 'secret-scan.yml')


def test_every_gating_workflow_runs_on_merge_group():
    docs = dict(_workflows())
    assert 'merge_group' in docs['ci.yml']['on']
    assert 'pull_request' in docs['ci.yml']['on']
    for name in GATING_WORKFLOWS[1:]:
        assert 'workflow_call' in docs[name]['on'], name
        assert 'pull_request' not in docs[name]['on'], name
        assert 'merge_group' not in docs[name]['on'], name


def test_integration_is_a_workflow_call_worker_with_schedule_and_dispatch():
    doc = dict(_workflows())["integration.yml"]
    triggers = doc["on"]
    assert set(triggers) == {"workflow_call", "workflow_dispatch", "schedule"}
    assert "pull_request" not in triggers and "merge_group" not in triggers
    assert "push" not in triggers
    assert triggers["schedule"] == [{"cron": "17 3 * * *"}]
    assert triggers["workflow_call"]["inputs"]["shards"]["default"] == "8"
    assert triggers["workflow_call"]["inputs"]["postgres_template"]["default"] == "false"
    assert triggers["workflow_dispatch"]["inputs"]["shards"]["default"] == "8"
    assert doc["jobs"]["required"]["name"] == "Integration / PostgreSQL and Redis"


def test_verification_comment_workflow_is_manual_only():
    doc = dict(_workflows())["verified-review.yml"]
    assert set(doc['on']) == {'workflow_dispatch'}
    assert "github.event_name == 'workflow_dispatch'" in doc['jobs']['review']['if']


def test_required_gate_checks_out_before_importing_repository_modules():
    ci = dict(_workflows())['ci.yml']
    steps = ci['jobs']['required']['steps']
    checkout = next(index for index, step in enumerate(steps)
                    if step.get('uses', '').startswith('actions/checkout@'))
    importing = next(index for index, step in enumerate(steps)
                     if 'tools.ci.sibling_gates' in step.get('run', ''))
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
            assert cancel == "${{ github.event_name == 'pull_request' }}"
            group = concurrency['group']
            assert "fast-pr-{0}" in group and "fast-{0}-{1}" in group
        else:
            assert cancel in {'false', "${{ github.event_name == 'pull_request' }}"}, (name, cancel)
            if cancel == "${{ github.event_name == 'pull_request' }}":
                group = str(concurrency.get('group', ''))
                triggers = doc.get('on', {})
                trigger_names = set(triggers) if isinstance(triggers, dict) else {triggers}
                if 'pull_request' in trigger_names:
                    assert 'github.event.pull_request.number' in group and 'github.ref' in group, (name, group)
                elif 'workflow_call' in trigger_names:
                    assert ('github.event.pull_request.number' in group and 'github.ref' in group
                            and 'github.run_id' in group), (name, group)
                else:
                    assert name == 'mjobs-deployment-candidate.yml'


def test_pr_ci_is_light_and_ready_for_review_reruns_without_label_events():
    docs = dict(_workflows())
    ci = docs['ci.yml']
    types = set(ci['on']['pull_request']['types'])
    assert {'opened', 'synchronize', 'reopened', 'ready_for_review'} == types
    assert 'labeled' not in types and 'unlabeled' not in types
    assert ci['jobs']['required']['if'] == 'always()'
    assert "github.event.pull_request.draft == false" in ci['jobs']['python']['if']
    assert "needs.changes.outputs.heavy == 'true'" in ci['jobs']['web']['if']
    for job_id in ('integration', 'connected_acceptance'):
        assert ' '.join(ci['jobs'][job_id]['if'].split()) == "github.event_name == 'merge_group'"
    for job_id in ('dependency_review', 'secret_scan'):
        condition = ' '.join(ci['jobs'][job_id]['if'].split())
        assert condition == (
            "(github.event_name == 'merge_group') || "
            "(github.event_name == 'pull_request' && github.event.pull_request.draft == false)"
        )
    for worker in ('integration.yml', 'connected-acceptance.yml',
                   'dependency-review.yml', 'secret-scan.yml'):
        assert 'pull_request' not in docs[worker]['on'] and 'merge_group' not in docs[worker]['on']
    assert docs['integration.yml']['jobs']['changes']['if'] == "github.event_name != 'pull_request'"
    assert docs['integration.yml']['jobs']['shard']['if'] == "github.event_name != 'pull_request'"
    assert docs['connected-acceptance.yml']['jobs']['changes']['if'] == "github.event_name != 'pull_request'"
    assert docs['connected-acceptance.yml']['jobs']['full-stack']['if'] == "github.event_name != 'pull_request'"
    assert docs['integration.yml']['jobs']['required']['if'] == 'always()'
    assert docs['connected-acceptance.yml']['jobs']['required']['if'] == 'always()'
    assert docs['dependency-review.yml']['jobs']['review']['if'] == "github.event_name != 'pull_request' || github.event.pull_request.draft == false"
    assert docs['secret-scan.yml']['jobs']['scan']['if'] == "github.event_name != 'pull_request' || github.event.pull_request.draft == false"
    integration_required = docs['integration.yml']['jobs']['required']
    post_shard = [step for step in integration_required['steps']
                  if step.get('uses', '').startswith(('actions/checkout@', 'actions/download-artifact@'))
                  or step.get('name', '').startswith('Reconcile every exact integration')]
    assert len(post_shard) == 3
    assert all('if' not in step for step in post_shard)
    script = ' '.join(integration_required['steps'][0]['run'].split())
    assert 'DRAFT' not in script and 'HEAVY' not in script


def test_merge_group_uses_separate_non_cancelling_ci_group():
    ci = dict(_workflows())['ci.yml']['concurrency']
    assert 'github.event_name == \'pull_request\'' in ci['cancel-in-progress']
    assert "format('fast-{0}-{1}', github.ref, github.run_id)" in ci['group']
    assert "format('fast-pr-{0}', github.event.pull_request.number)" in ci['group']


def _condition(expression, *, event='pull_request', labels=(), head='a' * 40,
               draft=False, heavy=True, fork=False, action='synchronize'):
    """Evaluate the narrow workflow boolean subset using GitHub string semantics.

    This is an offline scheduling oracle, not a hosted Actions engine test.
    """
    from tools.ci.check_repository import AUDIT_GO
    values = {
        AUDIT_GO: repr(('audit-go:' + head).lower() in [label.lower() for label in labels]),
        'github.event_name': repr(event),
        'github.event.action': repr(action),
        'github.event.pull_request.draft': repr(draft),
        'needs.changes.outputs.heavy': repr(str(heavy).lower()),
        'github.event.pull_request.head.repo.full_name == github.repository': repr(not fork),
        'github.event.pull_request.head.repo.fork': repr(fork),
        'github.event.pull_request.user.type': repr('User'),
        'always()': 'True',
        'false': 'False',
    }
    for token, value in values.items():
        expression = expression.replace(token, value)
    return eval(expression.replace('&&', ' and ').replace('||', ' or '), {'__builtins__': {}}, {})


MAIN_INTEGRATION_REF = 'M-TechLabs/MJobs/.github/workflows/integration.yml@refs/heads/main'


def _runner_labels(runner, *, event, fork=False, variable='', until=str(NOW + 900), template=False,
                   ref='refs/heads/main', workflow_ref=MAIN_INTEGRATION_REF, shard=0):
    """Offline expression oracle for event-specific runner isolation assertions."""
    import json
    if not runner.startswith('${{'):
        return {runner}
    expression = runner[3:-2].strip()
    values = {
        '!inputs.postgres_template': repr(not template),
        'github.event.pull_request.head.repo.full_name': repr('outside/fork' if fork else 'M-TechLabs/MJobs'),
        'github.repository': repr('M-TechLabs/MJobs'),
        'github.event_name': repr(event),
        'github.ref': repr(ref),
        'github.workflow_ref': repr(workflow_ref),
        'needs.changes.outputs.local': repr('true' if local_available(variable, until, NOW) else 'false'),
        'matrix.shard': repr(shard),
    }
    for token, value in values.items():
        expression = expression.replace(token, value)
    labels = eval(expression.replace('&&', ' and ').replace('||', ' or '),
                  {'__builtins__': {}, 'fromJSON': json.loads,
                   'format': lambda text, *args: text.format(*args)}, {})
    return {labels} if isinstance(labels, str) else set(labels)


LOCAL_LABELS = {'self-hosted', 'linux', 'x64', 'mtl-local'}


def _routed_jobs():
    return [(name, job_id, job) for name, doc in _workflows() for job_id, job in doc['jobs'].items()
            if isinstance(job.get('runs-on'), str)
            and ('needs.' in job['runs-on'] or 'vars.' in job['runs-on'])]


def test_only_light_ci_jobs_and_integration_shards_are_routed():
    jobs = _routed_jobs()
    found = {(name, job_id): job for name, job_id, job in jobs}
    assert set(found) == set(ROUTED_JOBS) == {
        ('ci.yml', 'python'), ('ci.yml', 'web'), ('ci.yml', 'repository'), ('integration.yml', 'shard')}
    for key, job in found.items():
        assert job['runs-on'] == ROUTED_JOBS[key]
        assert 'changes' in job['needs']


def test_integration_changes_job_uses_its_own_switch_and_heartbeat():
    job = dict(_workflows())['integration.yml']['jobs']['changes']
    assert job['runs-on'] == 'ubuntu-24.04'
    assert job['outputs']['local'] == '${{ steps.route.outputs.local }}'
    step = next(step for step in job['steps'] if step.get('id') == 'route')
    assert step['env'] == {'MJOBS_LOCAL_SWITCH': '${{ vars.MJOBS_INTEGRATION_RUNS_ON }}',
                           'MJOBS_LOCAL_UNTIL': '${{ vars.MJOBS_LOCAL_DOCKER_UNTIL }}',
                           'GH_TOKEN': '${{ github.token }}'}
    assert job['permissions'] == {'actions': 'read', 'contents': 'read', 'pull-requests': 'read'}


@pytest.mark.parametrize('event,fork,template,local', [
    ('pull_request', False, False, False), ('pull_request', True, False, False),
    ('workflow_dispatch', False, False, True), ('workflow_dispatch', False, True, False),
    ('schedule', False, False, False),
])
def test_integration_shard_routing(event, fork, template, local):
    labels = _runner_labels(ROUTED_DOCKER_RUNS_ON, event=event, fork=fork, template=template,
                            variable='mtl-local')
    assert labels == ({'self-hosted', 'linux', 'x64', 'mtl-local-large'} if local else {'ubuntu-24.04'})
    assert _runner_labels(ROUTED_DOCKER_RUNS_ON, event=event, fork=fork, template=template) == {'ubuntu-24.04'}


@pytest.mark.parametrize('shard', range(8))
def test_eligible_merge_group_routes_all_eight_shards_to_the_large_pool(shard):
    local = _runner_labels(ROUTED_DOCKER_RUNS_ON, event='merge_group', variable='mtl-local', shard=shard)
    assert local == {'self-hosted', 'linux', 'x64', 'mtl-local-large'}
    # The heartbeat or queue answer falling back keeps every merge-group shard hosted.
    assert _runner_labels(ROUTED_DOCKER_RUNS_ON, event='merge_group', shard=shard) == {'ubuntu-24.04'}
    assert _runner_labels(ROUTED_DOCKER_RUNS_ON, event='merge_group', variable='mtl-local',
                          until=str(NOW - 1), shard=shard) == {'ubuntu-24.04'}


@pytest.mark.parametrize('ref,workflow_ref', [
    (ref, f'M-TechLabs/MJobs/.github/workflows/integration.yml@{ref}')
    for ref in ('refs/heads/feature', 'refs/heads/main-copy', 'refs/tags/main', 'refs/tags/v1.0.0', 'refs/pull/1/merge')
] + [
    ('refs/heads/main', 'M-TechLabs/MJobs/.github/workflows/integration.yml@refs/heads/feature'),
    ('refs/heads/main', 'M-TechLabs/MJobs/.github/workflows/other.yml@refs/heads/main'),
    ('refs/heads/main', 'outside/fork/.github/workflows/integration.yml@refs/heads/main'),
    ('refs/heads/feature', MAIN_INTEGRATION_REF),
])
def test_manual_dispatch_outside_main_stays_hosted(ref, workflow_ref):
    assert _runner_labels(ROUTED_DOCKER_RUNS_ON, event='workflow_dispatch', variable='mtl-local',
                          ref=ref, workflow_ref=workflow_ref) == {'ubuntu-24.04'}


def test_changes_job_publishes_the_availability_answer():
    job = dict(_workflows())['ci.yml']['jobs']['changes']
    assert job['runs-on'] == 'ubuntu-24.04'
    assert job['outputs']['local'] == '${{ steps.route.outputs.local }}'
    step = next(step for step in job['steps'] if step.get('id') == 'route')
    assert step['run'] == 'python -m tools.ci.local_route'
    assert step['env'] == {'MJOBS_LOCAL_SWITCH': '${{ vars.MJOBS_PYTHON_RUNS_ON }}',
                           'MJOBS_LOCAL_UNTIL': '${{ vars.MJOBS_LOCAL_UNTIL }}'}


@pytest.mark.parametrize('until', ['', '0', 'soon', '-1', ' 1', str(NOW), str(NOW - 1), str(NOW + 3601), '²'])
def test_missing_expired_or_implausible_heartbeat_stays_hosted(until):
    assert _runner_labels(ROUTED_RUNS_ON, event='pull_request', variable='mtl-local', until=until) == {'ubuntu-24.04'}


def _clear_route_environment(monkeypatch):
    """Drop ambient GitHub runner variables so route tests decide their own event."""
    for name in ('GITHUB_EVENT_NAME', 'GITHUB_REF', 'GITHUB_SHA', 'GITHUB_RUN_ID',
                 'GITHUB_REPOSITORY', 'GH_TOKEN', 'GITHUB_OUTPUT'):
        monkeypatch.delenv(name, raising=False)


def test_route_writes_the_job_output(tmp_path, monkeypatch):
    _clear_route_environment(monkeypatch)
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'pull_request')
    output = tmp_path / 'out'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    monkeypatch.setenv('MJOBS_LOCAL_SWITCH', 'mtl-local')
    monkeypatch.setenv('MJOBS_LOCAL_UNTIL', str(int(time.time()) + 900))
    assert local_route.main() == 0
    monkeypatch.delenv('MJOBS_LOCAL_UNTIL')
    assert local_route.main() == 0
    assert output.read_text(encoding='utf-8') == 'local=true\nlocal=false\n'


def test_configured_variable_selects_local_runners_for_same_repository_pull_requests():
    assert _runner_labels(ROUTED_RUNS_ON, event='pull_request', variable='mtl-local') == LOCAL_LABELS


def test_fork_pull_requests_never_reach_local_runners():
    assert _runner_labels(ROUTED_RUNS_ON, event='pull_request', fork=True, variable='mtl-local') == {'ubuntu-24.04'}


@pytest.mark.parametrize('event', ['merge_group', 'push', 'schedule', 'workflow_dispatch'])
def test_other_events_stay_hosted(event):
    assert _runner_labels(ROUTED_RUNS_ON, event=event, variable='mtl-local') == {'ubuntu-24.04'}


@pytest.mark.parametrize('variable', [
    '', 'hosted', 'ubuntu-24.04', '"ubuntu-24.04"', '123', 'junk', ' mtl-local', 'self-hosted',
    '["self-hosted","linux","x64","mtl-local"]',
])
def test_unset_or_unknown_variable_stays_hosted(variable):
    for event in ('pull_request', 'merge_group'):
        assert _runner_labels(ROUTED_RUNS_ON, event=event, variable=variable) == {'ubuntu-24.04'}


def test_required_gate_is_hosted_and_evaluates_results_without_polling():
    job = dict(_workflows())['ci.yml']['jobs']['required']
    assert job['name'] == 'CI / required'
    assert job['runs-on'] == 'ubuntu-24.04'
    assert job['timeout-minutes'] == '10'
    assert set(job['needs']) == set(sibling_gates.REQUIRED_NEED_NAMES)
    assert job['permissions'] == {'contents': 'read'}
    assert job['env']['RESULTS'] == '${{ toJSON(needs) }}'
    assert job['env']['DEFER_HEAVY'] == "${{ github.event_name == 'pull_request' }}"
    assert 'GH_TOKEN' not in job['env'] and 'GATE_SHA' not in job['env']
    assert job['steps'][-1]['run'] == 'python -m tools.ci.sibling_gates'
    assert '--timeout-seconds' not in job['steps'][-1]['run']


def test_pr_audit_labels_never_schedule_heavy_ci_and_check_names_remain():
    docs = dict(_workflows())
    exact = ('audit-go:' + 'a' * 40,)
    assert {
        name for name, doc in docs.items() if 'pull_request' in doc['on']
    } == {'ci.yml', 'deepseek-pr-review.yml'}
    for name in docs:
        source = (ROOT / '.github/workflows' / name).read_text('utf-8')
        if name == 'deepseek-pr-review.yml':
            continue
        assert 'audit-go' not in source, name
    # Heavy specialized suites run from merge groups and non-PR schedules/dispatch.
    for name in ('scoring-acceptance.yml', 'ai-task-settings-acceptance.yml',
                 'codespaces.yml', 'fleet-control.yml'):
        triggers = set(docs[name]['on'])
        assert 'merge_group' in triggers and 'pull_request' not in triggers, name
        for job in docs[name]['jobs'].values():
            assert _condition(job.get('if', 'True'), event='pull_request', labels=exact)
            assert _condition(job.get('if', 'True'), event='merge_group', labels=exact)
    ci_jobs = docs['ci.yml']['jobs']
    for job_id in ('integration', 'connected_acceptance'):
        expr = ci_jobs[job_id]['if']
        assert not _condition(expr, event='pull_request', labels=())
        assert not _condition(expr, event='pull_request', labels=exact)
        assert not _condition(expr, event='pull_request', labels=exact, draft=False)
        assert _condition(expr, event='merge_group', heavy=False)
        assert _condition(expr, event='merge_group', labels=exact)
    for job_id in ('dependency_review', 'secret_scan'):
        expr = ci_jobs[job_id]['if']
        assert _condition(expr, event='pull_request', labels=())
        assert _condition(expr, event='pull_request', labels=exact)
        assert _condition(expr, event='pull_request', labels=exact, action='labeled')
        assert not _condition(expr, draft=True)
        assert _condition(expr, event='merge_group', heavy=False)
        assert not _condition(expr, event='push')
        assert not _condition(expr, event='workflow_dispatch')
    for name, heavy_job in (('integration.yml', 'shard'),
                            ('connected-acceptance.yml', 'full-stack')):
        for job_id in ('changes', heavy_job):
            expr = docs[name]['jobs'][job_id]['if']
            assert not _condition(expr, event='pull_request', labels=exact)
            assert not _condition(expr, event='pull_request', labels=())
            assert _condition(expr, event='merge_group', labels=exact)
            assert _condition(expr, event='schedule', labels=())
            assert _condition(expr, event='workflow_dispatch', labels=())
        assert docs[name]['jobs']['required']['if'] == 'always()'
    # The comment-only first-pass review remains fork-guarded and exact-head label gated.
    review = docs['deepseek-pr-review.yml']['jobs']['review']['if']
    assert _condition(review, labels=exact)
    assert not _condition(review, labels=())
    assert not _condition(review, labels=exact, fork=True)
    # Preserve stable caller/job names used by required checks and downstream tooling.
    assert ci_jobs['required']['name'] == 'CI / required'
    assert ci_jobs['integration']['name'] == 'Integration worker'
    assert ci_jobs['connected_acceptance']['name'] == 'Connected acceptance worker'
    assert docs['integration.yml']['jobs']['required']['name'] == 'Integration / PostgreSQL and Redis'
    assert docs['connected-acceptance.yml']['jobs']['required']['name'] == 'Disposable Compose / mock end-to-end'
    assert docs['dependency-review.yml']['jobs']['review']['name'] == 'Dependencies / introduced vulnerabilities'
    assert docs['secret-scan.yml']['jobs']['scan']['name'] == 'Security / secret scan'
    for name, doc in docs.items():
        if not isinstance(doc.get('on'), dict) or 'merge_group' not in doc['on']:
            continue
        for job_id, job in doc['jobs'].items():
            # The scope job must emit true even for a documentation-only merge group.
            queue_heavy = changed_scope.heavy_required('merge_group', ['docs/policy.md'])
            assert queue_heavy
            assert _condition(job.get('if', 'True'), event='merge_group', heavy=queue_heavy if name == 'ci.yml' and job_id in {'python', 'web'} else False), name
            if 'uses' in job:
                assert 'runs-on' not in job
                continue
            assert _runner_labels(job['runs-on'], event='merge_group') <= {'ubuntu-24.04', 'windows-latest'}
            assert _runner_labels(job['runs-on'], event='pull_request', fork=True) <= {'ubuntu-24.04', 'windows-latest'}
        assert 'github.run_id' in doc['concurrency']['group']
        cancel = doc['concurrency']['cancel-in-progress']
        if cancel.startswith('${{'):
            assert not _condition(cancel[3:-2], event='merge_group')
        else:
            assert cancel == 'false', name


def test_audit_policy_rejects_missing_gate_extra_job_and_missing_queue(tmp_path):
    from tools.ci.check_repository import check_pr_audit_contract
    folder = tmp_path / '.github/workflows'
    folder.mkdir(parents=True)
    for name, _ in _workflows():
        (folder / name).write_text((ROOT / '.github/workflows' / name).read_text('utf-8'), encoding='utf-8')
    assert check_pr_audit_contract(tmp_path) == []
    target = folder / 'integration.yml'
    original = target.read_text('utf-8')
    for mutated in (original.replace('  workflow_call:\n', '  pull_request:\n    branches: [main]\n', 1),
                    original.replace("  schedule:\n    - cron: '17 3 * * *'\n", ''),
                    original.replace('jobs:\n', 'jobs:\n  surprise:\n    runs-on: ubuntu-24.04\n'),
                    original.replace('cancel-in-progress: ${{', 'cancel-in-progress: true # ${{'),
                    original.replace('if: github.event_name != \'pull_request\'\n    name: Scope',
                                     'if: github.event_name != \'pull_request\' || contains(github.event.pull_request.labels.*.name, \'audit-go\')\n    name: Scope')):
        target.write_text(mutated, encoding='utf-8')
        assert check_pr_audit_contract(tmp_path)
    target.write_text(original, encoding='utf-8')
    ci_target = folder / 'ci.yml'
    ci_original = ci_target.read_text('utf-8')
    for mutated in (
            ci_original.replace('types: [opened, synchronize, reopened, ready_for_review]',
                                'types: [opened, synchronize, reopened, ready_for_review, labeled]'),
            ci_original.replace("    if: github.event_name == 'merge_group'\n    uses: ./.github/workflows/integration.yml",
                                "    if: github.event_name == 'merge_group' || contains(github.event.pull_request.labels.*.name, 'audit-go')\n    uses: ./.github/workflows/integration.yml", 1),
            ci_original.replace('    uses: ./.github/workflows/secret-scan.yml\n',
                                '    uses: ./.github/workflows/secret-scan.yml\n    secrets: inherit\n'),
            ci_original.replace('      contents: read\n      pull-requests: read', '      contents: write'),
    ):
        ci_target.write_text(mutated, encoding='utf-8')
        assert check_pr_audit_contract(tmp_path)
    ci_target.write_text(ci_original, encoding='utf-8')


def test_pr_heavy_deferral_is_pr_only_and_still_requires_light_checks(monkeypatch, capsys):
    for name in ('RESULTS', 'EVENT_NAME', 'IS_DRAFT', 'HEAVY', 'DEFER_HEAVY'):
        monkeypatch.delenv(name, raising=False)
    needs = _needs(integration='skipped', connected_acceptance='skipped')
    monkeypatch.setenv('RESULTS', json.dumps(needs))
    monkeypatch.setenv('EVENT_NAME', 'pull_request')
    monkeypatch.setenv('IS_DRAFT', 'false')
    monkeypatch.setenv('HEAVY', 'true')
    monkeypatch.setenv('DEFER_HEAVY', 'true')
    assert sibling_gates.main([]) == 0
    assert 'heavy validation runs only in the merge queue' in capsys.readouterr().out
    monkeypatch.setenv('RESULTS', json.dumps(_needs(integration='skipped',
                                                     connected_acceptance='skipped',
                                                     secret_scan='failure')))
    assert sibling_gates.main([]) == 1
    monkeypatch.setenv('RESULTS', json.dumps(_needs(integration='skipped',
                                                     connected_acceptance='skipped',
                                                     secret_scan='skipped')))
    assert sibling_gates.main([]) == 1
    monkeypatch.setenv('EVENT_NAME', 'merge_group')
    assert sibling_gates.main([]) == 1
    # Queue cannot accept heavy SKIPPED statuses even with deferral off.
    monkeypatch.setenv('DEFER_HEAVY', 'false')
    assert sibling_gates.main([]) == 1


def test_heavy_aggregate_shell_requires_success_without_pr_scope_exception():
    import os
    import shutil
    bash = shutil.which('bash') if os.name != 'nt' else r'C:\Program Files\Git\bin\bash.exe'
    docs = dict(_workflows())
    for name in ('integration.yml', 'connected-acceptance.yml'):
        script = docs[name]['jobs']['required']['steps'][0]['run']
        for result, expected in (
                ('success', 0), ('failure', 1), ('cancelled', 1), ('skipped', 1)):
            env = dict(os.environ, RESULT=result)
            run = subprocess.run([bash, '-c', script], env=env, capture_output=True, text=True, check=False)
            assert run.returncode == expected, (name, result, run.stdout)


def test_web_caps_vitest_workers_only_on_the_local_runner():
    steps = dict(_workflows())['ci.yml']['jobs']['web']['steps']
    cap = next(i for i, step in enumerate(steps) if 'VITEST_MAX_WORKERS=2' in step.get('run', ''))
    assert steps[cap]['if'] == "runner.environment == 'self-hosted'"
    assert cap < next(i for i, step in enumerate(steps) if step.get('run') == 'npm test --prefix apps/web')


BASE = '0' * 40
H1 = '1' * 40
H2 = '2' * 40
RUN = '4' * 40
STALE = '5' * 40


def _entry(number, *, head=None, base=None, fork=False, head_repository=True,
           enqueued_at='2026-12-24T00:00:00Z'):
    pull = {'number': number, 'isCrossRepository': fork}
    if head_repository:
        pull['headRepository'] = {'isFork': fork}
    return {
        'pullRequest': pull,
        'headCommit': {'oid': head} if head is not None else None,
        'baseCommit': {'oid': base} if base is not None else None,
        'enqueuedAt': enqueued_at,
    }


def _queue(*nodes, more=False):
    return {'data': {'repository': {'mergeQueue': {'entries': {
        'pageInfo': {'hasNextPage': more}, 'nodes': list(nodes)}}}}}


def _group_ref(number):
    return f'refs/heads/gh-readonly-queue/main/pr-{number}-' + 'a' * 40


def _group_branch(number, base=BASE):
    return f'gh-readonly-queue/main/pr-{number}-{base}'


def _run(run_id, status, *, pr=100, branch=None, event='merge_group'):
    run = {'id': run_id, 'event': event, 'status': status}
    if branch is None:
        branch = _group_branch(pr)
    if branch is not False:
        run['head_branch'] = branch
    return run


def _runs(*runs):
    return {'total_count': len(runs), 'workflow_runs': list(runs)}


def _job(name, labels, *, status='completed'):
    return {'name': name, 'labels': labels, 'status': status}


def _jobs(*jobs):
    return {'total_count': len(jobs), 'jobs': list(jobs)}


def _hosted_jobs():
    return _jobs(_job('Scope / heavy jobs needed', ['ubuntu-24.04']),
                 *(_job(f'Integration / shard {shard}', ['ubuntu-24.04']) for shard in range(8)))


def _local_jobs(shard=0):
    return _jobs(_job('Scope / heavy jobs needed', ['ubuntu-24.04']),
                 _job(f'Integration / shard {shard}',
                      ['self-hosted', 'linux', 'x64', 'mtl-local-large']))


def _on_base(oid):
    return oid == BASE


@pytest.mark.parametrize('ref,expected', [
    (_group_ref(1993), 1993),
    ('refs/heads/gh-readonly-queue/release/main/pr-7-' + 'b' * 40, 7),
    ('refs/heads/main', None),
    ('refs/pull/1993/merge', None),
    ('refs/heads/gh-readonly-queue/main/pr-0-' + 'a' * 40, None),
    ('refs/heads/gh-readonly-queue/main/pr-1993-' + 'A' * 40, None),
    ('refs/heads/gh-readonly-queue/main/pr-1993-' + 'a' * 39, None),
    ('', None),
    (None, None),
])
def test_only_merge_group_refs_name_a_group_pr(ref, expected):
    assert local_route.group_pr_number(ref) == expected


@pytest.mark.parametrize('branch,expected', [
    (_group_branch(2033), 2033),
    (_group_branch(7, base='b' * 40), 7),
    ('gh-readonly-queue/release/main/pr-7-' + 'b' * 40, 7),
    ('refs/heads/gh-readonly-queue/main/pr-2033-' + 'a' * 40, None),
    ('refs/heads/main', None),
    ('gh-readonly-queue/main/pr-0-' + 'a' * 40, None),
    ('gh-readonly-queue/main/pr-2033-' + 'A' * 40, None),
    ('gh-readonly-queue/main/pr-2033-' + 'a' * 39, None),
    ('', None),
    (None, None),
])
def test_only_merge_group_head_branches_name_a_queue_pr(branch, expected):
    assert local_route.branch_pr_number(branch) == expected


OK_QUEUE = _queue(_entry(100, head=RUN, base=BASE))


@pytest.mark.parametrize('reply,group,sha,on_main,allowed', [
    (OK_QUEUE, 100, RUN, _on_base, True),
    (OK_QUEUE, 999, RUN, _on_base, False),
    (OK_QUEUE, 100, H1, _on_base, False),  # entry headCommit must equal this run SHA
    (_queue(_entry(100, head=RUN, base=BASE), _entry(101)), 100, RUN, _on_base, True),
    (_queue(_entry(100, head=RUN, base=BASE), _entry(101, head=None, base=BASE)), 100, RUN, _on_base, True),
    (_queue(_entry(100), _entry(200, head=RUN, base=BASE)), 200, RUN, _on_base, True),
    (_queue(_entry(100, head=RUN, base=BASE, fork=True)), 100, RUN, _on_base, False),
    (_queue(_entry(100, head=RUN, base=BASE, head_repository=False)), 100, RUN, _on_base, False),
    (_queue(_entry(100, head=RUN, base=None)), 100, RUN, _on_base, False),
    (_queue(_entry(100, head=RUN, base=RUN)), 100, RUN, _on_base, False),
    (_queue(_entry(100, head=RUN, base=RUN), _entry(101, head=RUN, base=BASE)), 100, RUN, _on_base, False),
    (_queue(_entry(100, head=RUN, base=BASE), more=True), 100, RUN, _on_base, False),
    (_queue(), 100, RUN, _on_base, False),
    (None, 100, RUN, _on_base, False),
    ({**OK_QUEUE, 'errors': [{'message': 'partial'}]}, 100, RUN, _on_base, False),
    ({'data': {'repository': {'mergeQueue': None}}}, 100, RUN, _on_base, False),
    ({'data': None}, 100, RUN, _on_base, False),
    (OK_QUEUE, 100, 'a' * 39, _on_base, False),
])
def test_queue_entry_binds_the_run_merge_commit(reply, group, sha, on_main, allowed):
    assert local_route.queue_run_is_fork_free(reply, group, sha, on_main) is allowed


def test_commit_range_walks_every_included_queue_entry_to_main():
    reply = _queue(
        _entry(100, head=H1, base=BASE),
        _entry(200, head=RUN, base=H1),
    )
    seen = []

    def on_main(oid):
        seen.append(oid)
        return oid == BASE

    assert local_route.queue_run_is_fork_free(reply, 200, RUN, on_main) is True
    assert seen == [BASE]
    assert local_route.queue_run_is_fork_free(reply, 200, RUN, lambda oid: False) is False


def test_commit_range_rejects_a_cycle_or_unverifiable_stale_base():
    cycle = _queue(_entry(100, head=H1, base=H2), _entry(200, head=H2, base=H1))
    assert local_route.queue_run_is_fork_free(cycle, 200, H2, lambda oid: True) is False
    stale = _queue(_entry(100, head=RUN, base=STALE))
    assert local_route.queue_run_is_fork_free(stale, 100, RUN, lambda oid: oid == STALE) is True
    assert local_route.queue_run_is_fork_free(stale, 100, RUN, lambda oid: False) is False


LIVE_QUEUE = _queue(_entry(100, head=RUN, base=BASE), _entry(101, head=H2, base=RUN))


def _wave(queue, *runs, current=42, jobs=None):
    calls = []

    def lookup(run_id):
        calls.append(run_id)
        if callable(jobs):
            return jobs(run_id)
        if isinstance(jobs, dict):
            return jobs.get(run_id)
        return jobs

    allowed = local_route.local_wave_available(queue, _runs(*runs), current, lookup)
    return allowed, calls


def test_run_routing_reads_job_labels_and_requires_a_decided_shard_routing():
    assert local_route.run_routed_local(_hosted_jobs()) is False
    assert local_route.run_routed_local(_local_jobs(0)) is True
    assert local_route.run_routed_local(_local_jobs(1)) is True
    assert local_route.run_routed_local(_jobs(
        _job('Scope / heavy jobs needed', ['self-hosted']),
        _job('Integration / shard 0', ['ubuntu-24.04']))) is True
    assert local_route.run_routed_local(_jobs(
        _job('Scope / heavy jobs needed', ['ubuntu-24.04']),
        _job('Integration / shard 0', ['windows-latest']))) is False


def test_prefixed_reusable_workflow_shard_jobs_are_recognised_for_routing():
    local = _jobs(_job('Scope / heavy jobs needed', ['ubuntu-24.04']),
                  _job('Integration worker / Integration / shard 0',
                       ['self-hosted', 'linux', 'x64', 'mtl-local-large']))
    hosted = _jobs(_job('Scope / heavy jobs needed', ['ubuntu-24.04']),
                   _job('Integration worker / Integration / shard 0', ['ubuntu-24.04']))
    assert local_route.run_routed_local(local) is True
    assert local_route.run_routed_local(hosted) is False


@pytest.mark.parametrize('reply', [
    None,
    {'errors': [{'message': 'partial'}]},
    {},
    {'total_count': 0, 'jobs': []},
    {'total_count': 2, 'jobs': [_job('Scope / heavy jobs needed', ['ubuntu-24.04'])]},
    _jobs(_job('Scope / heavy jobs needed', ['ubuntu-24.04'])),
    _jobs(_job('Scope / heavy jobs needed', [])),
    _jobs(_job('Integration / shard 0', [])),
    _jobs(_job('Integration / shard 0', ['private-pool'])),
    _jobs(_job('Integration / shard 0', [1])),
    _jobs(_job('', ['ubuntu-24.04'])),
    _jobs({'name': 'Integration / shard 0'}),
    _jobs('not-a-job'),
    _jobs(_local_jobs()['jobs'][1], 'not-a-job'),
])
def test_ambiguous_or_malformed_jobs_never_prove_local_or_hosted_routing(reply):
    assert local_route.run_routed_local(reply) is None


def test_a_single_active_merge_group_run_may_take_local_shards():
    assert _wave(OK_QUEUE, _run(42, 'in_progress', pr=100)) == (True, [])
    assert _wave(OK_QUEUE, _run(42, 'queued', pr=100)) == (True, [])


def test_live_older_hosted_run_does_not_block_a_merge_group_local_wave():
    allowed, calls = _wave(
        LIVE_QUEUE,
        _run(41, 'in_progress', pr=101),
        _run(42, 'queued', pr=100),
        jobs={41: _hosted_jobs()},
    )
    assert allowed is True and calls == [41]


@pytest.mark.parametrize('shard', [0, 1])
def test_live_older_local_run_blocks_a_merge_group_local_wave(shard):
    allowed, calls = _wave(
        LIVE_QUEUE,
        _run(41, 'in_progress', pr=101),
        _run(42, 'queued', pr=100),
        jobs={41: _local_jobs(shard)},
    )
    assert allowed is False and calls == [41]


@pytest.mark.parametrize('status', sorted(local_route.ACTIVE_STATUSES))
def test_every_active_status_is_checked_for_an_older_live_run(status):
    allowed, calls = _wave(
        LIVE_QUEUE,
        _run(41, status, pr=101),
        _run(42, 'queued', pr=100),
        jobs={41: _local_jobs(0)},
    )
    assert allowed is False and calls == [41]


def test_action_required_is_an_active_status():
    assert 'action_required' in local_route.ACTIVE_STATUSES


def test_dead_older_local_run_does_not_block_a_merge_group_local_wave():
    allowed, calls = _wave(
        OK_QUEUE,
        _run(41, 'in_progress', pr=999),
        _run(42, 'queued', pr=100),
        jobs={41: _local_jobs(0)},
    )
    assert allowed is True and calls == []


def test_completed_local_run_does_not_block_a_merge_group_local_wave():
    allowed, calls = _wave(
        LIVE_QUEUE,
        _run(41, 'completed', pr=101),
        _run(42, 'in_progress', pr=100),
        jobs={41: _local_jobs(0)},
    )
    assert allowed is True and calls == []


def test_only_live_routed_local_older_runs_block_among_many_runs():
    allowed, calls = _wave(
        LIVE_QUEUE,
        _run(40, 'in_progress', pr=999),
        _run(41, 'in_progress', pr=101),
        _run(42, 'queued', pr=100),
        jobs={40: _local_jobs(0), 41: _hosted_jobs()},
    )
    assert allowed is True and calls == [41]
    allowed, calls = _wave(
        LIVE_QUEUE,
        _run(40, 'in_progress', pr=999),
        _run(41, 'in_progress', pr=101),
        _run(42, 'queued', pr=100),
        jobs={40: _local_jobs(0), 41: _local_jobs(1)},
    )
    assert allowed is False and calls == [41]


def test_three_live_merge_groups_only_block_behind_a_live_local_wave():
    queue = _queue(
        _entry(101, head=H1, base=BASE),
        _entry(102, head=H2, base=H1),
        _entry(100, head=RUN, base=H2),
    )
    runs = (
        _run(41, 'in_progress', pr=101),
        _run(42, 'in_progress', pr=102),
        _run(43, 'queued', pr=100),
    )
    allowed, calls = _wave(
        queue, *runs, current=43,
        jobs={41: _hosted_jobs(), 42: _hosted_jobs()},
    )
    assert allowed is True and calls == [41, 42]
    allowed, calls = _wave(
        queue, *runs, current=43,
        jobs={41: _hosted_jobs(), 42: _local_jobs(0)},
    )
    assert allowed is False and calls == [41, 42]
    allowed, calls = _wave(
        queue, *runs, current=43,
        jobs={41: _local_jobs(1), 42: _hosted_jobs()},
    )
    assert allowed is False and calls == [41]


@pytest.mark.parametrize('jobs_reply', [
    None,
    {},
    _jobs(),
    _jobs(_job('Scope / heavy jobs needed', ['ubuntu-24.04'])),
    _jobs(_job('Integration / shard 0', [])),
])
def test_live_older_run_with_undecided_or_failed_jobs_lookup_stays_hosted(jobs_reply):
    allowed, calls = _wave(
        LIVE_QUEUE,
        _run(41, 'in_progress', pr=101),
        _run(42, 'queued', pr=100),
        jobs={41: jobs_reply},
    )
    assert allowed is False and calls == [41]


@pytest.mark.parametrize('queue_reply', [
    None,
    {'errors': [{'message': 'partial'}]},
    _queue(),
    _queue(_entry(100, head=RUN, base=BASE), _entry(100, head=H2, base=RUN)),
    {'data': {'repository': {'mergeQueue': None}}},
])
def test_malformed_or_ambiguous_queue_reply_stays_hosted(queue_reply):
    allowed, calls = _wave(queue_reply, _run(42, 'in_progress', pr=100))
    assert allowed is False and calls == []


def test_oldest_live_enqueue_time_normalizes_and_rejects_bad_timestamps():
    queue = _queue(
        _entry(100, head=RUN, base=BASE, enqueued_at='2026-12-24T03:00:00+02:00'),
        _entry(101, head=H2, base=RUN, enqueued_at='2026-12-24T01:30:00Z'),
    )
    assert local_route.oldest_live_enqueue_time(queue) == '2026-12-24T01:00:00Z'
    for bad in ('', 'soon', '2026-12-24T00:00:00', None, 123):
        reply = _queue(_entry(100, head=RUN, base=BASE, enqueued_at=bad))
        assert local_route.oldest_live_enqueue_time(reply) is None


@pytest.mark.parametrize('runs_reply,current', [
    (None, 42),
    ({'errors': [{'message': 'partial'}]}, 42),
    (_runs(), 42),
    (_runs(_run(42, 'completed', pr=100)), 42),
    (_runs(_run(41, 'in_progress', pr=100)), 42),
    (_runs(_run(42, 'weird', pr=100)), 42),
    (_runs(_run(42, 'in_progress', pr=100, event='pull_request')), 42),
    (_runs(_run(42, 'in_progress', pr=100), _run(42, 'queued', pr=100)), 42),
    (_runs(_run(42, 'in_progress', branch=False)), 42),
    (_runs(_run(42, 'in_progress', branch='bad')), 42),
    (_runs(_run(42, 'in_progress', pr=100)), None),
    (_runs(_run(42, 'in_progress', pr=100)), True),
])
def test_malformed_or_duplicate_active_runs_stay_hosted(runs_reply, current):
    calls = []

    def lookup(run_id):
        calls.append(run_id)
        return _hosted_jobs()

    assert local_route.local_wave_available(OK_QUEUE, runs_reply, current, lookup) is False
    assert calls == []


def _route_env(monkeypatch, *, number=100, sha=RUN, run_id='42'):
    _clear_route_environment(monkeypatch)
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'merge_group')
    monkeypatch.setenv('GITHUB_REF', _group_ref(number))
    monkeypatch.setenv('GITHUB_SHA', sha)
    monkeypatch.setenv('GITHUB_RUN_ID', run_id)
    monkeypatch.setenv('MJOBS_LOCAL_SWITCH', 'mtl-local')
    monkeypatch.setenv('MJOBS_LOCAL_UNTIL', str(int(time.time()) + 900))


def _route(monkeypatch, capsys, *, queue_reply, runs_reply, jobs=None, on_main=True):
    requested = []
    _route_env(monkeypatch)
    monkeypatch.setattr(local_route, 'fetch_queue', lambda: queue_reply)

    def fetch_active(created_after):
        requested.append(created_after)
        return runs_reply

    monkeypatch.setattr(local_route, 'fetch_active_merge_group_runs', fetch_active)
    monkeypatch.setattr(local_route, 'commit_on_main', lambda oid: on_main and oid == BASE)
    calls = []

    def lookup(run_id):
        calls.append(run_id)
        if callable(jobs):
            return jobs(run_id)
        if isinstance(jobs, dict):
            return jobs.get(run_id)
        return jobs

    monkeypatch.setattr(local_route, 'fetch_run_jobs', lookup)
    assert local_route.main() == 0
    return capsys.readouterr().out.strip(), calls, requested


def test_route_allows_a_group_when_older_live_run_is_hosted_or_dead_local(monkeypatch, capsys):
    output, calls, _ = _route(
        monkeypatch, capsys, queue_reply=LIVE_QUEUE,
        runs_reply=_runs(_run(41, 'in_progress', pr=101), _run(42, 'queued', pr=100)),
        jobs={41: _hosted_jobs()})
    assert output == 'local=true' and calls == [41]
    output, calls, _ = _route(
        monkeypatch, capsys, queue_reply=OK_QUEUE,
        runs_reply=_runs(_run(41, 'in_progress', pr=999), _run(42, 'queued', pr=100)),
        jobs={41: _local_jobs(0)})
    assert output == 'local=true' and calls == []


@pytest.mark.parametrize('queue_reply,runs_reply,jobs,on_main,expected', [
    (LIVE_QUEUE, _runs(_run(41, 'in_progress', pr=101), _run(42, 'queued', pr=100)),
     {41: _local_jobs(0)}, True, 'local=false'),
    (LIVE_QUEUE, _runs(_run(41, 'in_progress', pr=101), _run(42, 'queued', pr=100)),
     {41: _jobs(_job('Scope / heavy jobs needed', ['ubuntu-24.04']))}, True, 'local=false'),
    (LIVE_QUEUE, _runs(_run(41, 'in_progress', pr=101), _run(42, 'queued', pr=100)),
     None, True, 'local=false'),
    (LIVE_QUEUE, _runs(_run(41, 'completed', pr=101), _run(42, 'in_progress', pr=100)),
     {41: _local_jobs(0)}, True, 'local=true'),
    (OK_QUEUE, _runs(_run(42, 'in_progress', pr=100)), None, True, 'local=true'),
    (OK_QUEUE, None, None, True, 'local=false'),
    (None, _runs(_run(42, 'in_progress', pr=100)), None, True, 'local=false'),
    (OK_QUEUE, _runs(_run(42, 'in_progress', pr=100)), None, False, 'local=false'),
    (_queue(_entry(100, head=RUN, base=BASE, fork=True)),
     _runs(_run(42, 'in_progress', pr=100)), None, True, 'local=false'),
])
def test_route_checks_queue_live_older_routing_for_merge_groups(
        monkeypatch, capsys, queue_reply, runs_reply, jobs, on_main, expected):
    output, _, _ = _route(monkeypatch, capsys, queue_reply=queue_reply, runs_reply=runs_reply,
                          jobs=jobs, on_main=on_main)
    assert output == expected


def test_route_uses_oldest_live_enqueue_time_for_the_run_listing(monkeypatch, capsys):
    queue = _queue(
        _entry(100, head=RUN, base=BASE, enqueued_at='2026-12-24T03:00:00+02:00'),
        _entry(101, head=H2, base=RUN, enqueued_at='2026-12-24T01:30:00Z'),
    )
    output, _, requested = _route(
        monkeypatch, capsys, queue_reply=queue,
        runs_reply=_runs(_run(42, 'in_progress', pr=100)))
    assert output == 'local=true'
    assert requested == ['2026-12-24T01:00:00Z']


def test_route_skips_all_lookups_for_pull_requests(monkeypatch, capsys):
    _clear_route_environment(monkeypatch)
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'pull_request')
    monkeypatch.setenv('GITHUB_REF', 'refs/pull/123/merge')
    monkeypatch.setenv('MJOBS_LOCAL_SWITCH', 'mtl-local')
    monkeypatch.setenv('MJOBS_LOCAL_UNTIL', str(int(time.time()) + 900))

    def fail():
        raise AssertionError('pull requests must not read the merge queue')

    monkeypatch.setattr(local_route, 'fetch_queue', fail)
    monkeypatch.setattr(local_route, 'fetch_active_merge_group_runs', fail)
    monkeypatch.setattr(local_route, 'fetch_run_jobs', fail)
    assert local_route.main() == 0
    assert capsys.readouterr().out.strip() == 'local=true'


def test_route_keeps_a_malformed_merge_group_ref_hosted(monkeypatch, capsys):
    _route_env(monkeypatch)
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    calls = []
    monkeypatch.setattr(local_route, 'fetch_queue', lambda: calls.append(1))
    monkeypatch.setattr(local_route, 'fetch_active_merge_group_runs', lambda: calls.append(1))
    monkeypatch.setattr(local_route, 'fetch_run_jobs', lambda run_id: calls.append(1))
    assert local_route.main() == 0
    assert capsys.readouterr().out.strip() == 'local=false'
    assert calls == []


def test_route_keeps_a_missing_run_id_hosted(monkeypatch, capsys):
    _route_env(monkeypatch)
    monkeypatch.setenv('GITHUB_RUN_ID', '')
    monkeypatch.setattr(local_route, 'fetch_queue', lambda: OK_QUEUE)
    monkeypatch.setattr(local_route, 'commit_on_main', _on_base)
    calls = []
    monkeypatch.setattr(local_route, 'fetch_active_merge_group_runs', lambda: calls.append(1))
    monkeypatch.setattr(local_route, 'fetch_run_jobs', lambda run_id: calls.append(1))
    assert local_route.main() == 0
    assert capsys.readouterr().out.strip() == 'local=false'
    assert calls == []


def test_fetch_queue_requires_token_and_repository(monkeypatch):
    monkeypatch.delenv('GH_TOKEN', raising=False)
    monkeypatch.setenv('GITHUB_REPOSITORY', 'M-TechLabs/MJobs')
    assert local_route.fetch_queue() is None
    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setenv('GITHUB_REPOSITORY', '')
    assert local_route.fetch_queue() is None


def test_transport_failures_are_hosted(monkeypatch):
    from http.client import IncompleteRead

    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'M-TechLabs/MJobs')

    def fail(*args, **kwargs):
        raise IncompleteRead(b'')

    monkeypatch.setattr(local_route.urllib.request, 'urlopen', fail)
    assert local_route.fetch_queue() is None
    assert local_route.commit_on_main(BASE) is False
    assert local_route.fetch_active_merge_group_runs('2026-12-24T00:00:00Z') is None
    assert local_route.fetch_run_jobs(42) is None


class _Reply:
    def __init__(self, payload):
        import json
        self.body = json.dumps(payload).encode('utf-8')

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


def test_fetch_queue_posts_the_queue_query_with_the_workflow_token(monkeypatch):
    import json

    captured = {}

    def fake_urlopen(request, timeout):
        captured['url'] = request.full_url
        captured['auth'] = request.get_header('Authorization')
        captured['body'] = json.loads(request.data.decode('utf-8'))
        captured['timeout'] = timeout
        return _Reply(OK_QUEUE)

    monkeypatch.setattr(local_route.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'M-TechLabs/MJobs')
    monkeypatch.setenv('GITHUB_GRAPHQL_URL', 'https://api.github.example/graphql')
    reply = local_route.fetch_queue()
    assert reply == OK_QUEUE
    assert captured == {
        'url': 'https://api.github.example/graphql',
        'auth': 'Bearer synthetic-token',
        'body': {'query': local_route.QUEUE_QUERY,
                 'variables': {'owner': 'M-TechLabs', 'name': 'MJobs'}},
        'timeout': 20,
    }
    assert 'headCommit{oid}' in local_route.QUEUE_QUERY
    assert 'baseCommit{oid}' in local_route.QUEUE_QUERY
    assert 'enqueuedAt' in local_route.QUEUE_QUERY


@pytest.mark.parametrize('payload,allowed', [
    ({'status': 'identical', 'behind_by': 0}, True),
    ({'status': 'ahead', 'behind_by': 0, 'ahead_by': 2}, True),
    ({'status': 'behind', 'behind_by': 2}, False),
    ({'status': 'diverged', 'behind_by': 0}, False),
    ({'status': 'ahead', 'behind_by': 1}, False),
    (None, False),
])
def test_commit_on_main_requires_verified_main_ancestry(monkeypatch, payload, allowed):
    captured = {}

    def fake_urlopen(request, timeout):
        captured['url'] = request.full_url
        captured['auth'] = request.get_header('Authorization')
        return _Reply(payload)

    monkeypatch.setattr(local_route.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'M-TechLabs/MJobs')
    monkeypatch.setenv('GITHUB_API_URL', 'https://api.github.example')
    assert local_route.commit_on_main(BASE) is allowed
    assert captured == {
        'url': f'https://api.github.example/repos/M-TechLabs/MJobs/compare/{BASE}...main',
        'auth': 'Bearer synthetic-token',
    }


def test_fetch_active_merge_group_runs_paginates_unfiltered_listing(monkeypatch):
    import urllib.parse

    captured = []
    pages = {
        1: {'total_count': 101, 'workflow_runs': [
            _run(1000 + index, 'completed') for index in range(99)
        ] + [_run(42, 'in_progress', pr=100)]},
        2: {'total_count': 101, 'workflow_runs': [_run(41, 'queued', pr=101)]},
    }

    def fake_urlopen(request, timeout):
        captured.append((request.full_url, request.get_header('Authorization')))
        page = int(request.full_url.rsplit('page=', 1)[1])
        return _Reply(pages[page])

    monkeypatch.setattr(local_route.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'M-TechLabs/MJobs')
    monkeypatch.setenv('GITHUB_API_URL', 'https://api.github.example')
    reply = local_route.fetch_active_merge_group_runs('2026-12-24T00:00:00Z')
    assert len(reply['workflow_runs']) == 101
    assert {42, 41} <= {run['id'] for run in reply['workflow_runs']}
    assert all('status=' not in url for url, _ in captured)
    assert captured == [
        ('https://api.github.example/repos/M-TechLabs/MJobs/actions/workflows/'
         'ci.yml/runs?' + urllib.parse.urlencode({
             'event': 'merge_group',
             'created': '>=2026-12-24T00:00:00Z',
             'per_page': '100',
             'page': str(page),
         }),
         'Bearer synthetic-token')
        for page in (1, 2)]


@pytest.mark.parametrize('payload', [
    None,
    {'errors': [{'message': 'partial'}]},
    {'workflow_runs': [], 'total_count': 1},
    {'workflow_runs': {}, 'total_count': 0},
    {'workflow_runs': [], 'total_count': True},
    {'workflow_runs': []},
    {'workflow_runs': [_run(1000 + index, 'completed') for index in range(101)],
     'total_count': 101},
])
def test_fetch_active_merge_group_runs_rejects_incomplete_or_bad_pages(monkeypatch, payload):
    def fake_urlopen(request, timeout):
        return _Reply(payload)

    monkeypatch.setattr(local_route.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'M-TechLabs/MJobs')
    assert local_route.fetch_active_merge_group_runs('2026-12-24T00:00:00Z') is None


@pytest.mark.parametrize('created_after', ['', 'soon', '2026-12-24T00:00:00', None, 123])
def test_fetch_active_merge_group_runs_rejects_bad_created_bound(monkeypatch, created_after):
    def fail(*args, **kwargs):
        raise AssertionError('invalid created bound must not call the API')

    monkeypatch.setattr(local_route.urllib.request, 'urlopen', fail)
    assert local_route.fetch_active_merge_group_runs(created_after) is None


@pytest.mark.parametrize('older_jobs,expected', [
    (_local_jobs(0), 'local=false'),
    (_hosted_jobs(), 'local=true'),
])
def test_status_change_between_run_page_requests_cannot_skip_older_live_run(
        monkeypatch, capsys, older_jobs, expected):
    from urllib.parse import parse_qs, urlparse

    _route_env(monkeypatch)
    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'M-TechLabs/MJobs')
    monkeypatch.setenv('GITHUB_API_URL', 'https://api.github.example')
    monkeypatch.setattr(local_route, 'fetch_queue', lambda: LIVE_QUEUE)
    monkeypatch.setattr(local_route, 'commit_on_main', _on_base)
    fetched = []

    def jobs(run_id):
        fetched.append(run_id)
        return older_jobs if run_id == 41 else None

    monkeypatch.setattr(local_route, 'fetch_run_jobs', jobs)
    older_status = {'value': 'queued'}
    requests = []

    def fake_urlopen(request, timeout):
        queries = parse_qs(urlparse(request.full_url).query)
        requests.append(queries)
        page = int(queries['page'][0])
        if page == 1:
            older_status['value'] = 'in_progress'
            newer = [{'id': 1000 + index, 'event': 'merge_group', 'status': 'completed'}
                     for index in range(99)]
            return _Reply({'total_count': 101, 'workflow_runs': newer + [
                _run(42, 'queued', pr=100)]})
        return _Reply({'total_count': 101, 'workflow_runs': [
            _run(41, older_status['value'], pr=101)]})

    monkeypatch.setattr(local_route.urllib.request, 'urlopen', fake_urlopen)
    assert local_route.main() == 0
    assert capsys.readouterr().out.strip() == expected
    assert len(requests) == 2
    assert all('status' not in query for query in requests)
    assert fetched == [41]


def test_fetch_run_jobs_uses_the_latest_jobs_endpoint(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured['url'] = request.full_url
        captured['auth'] = request.get_header('Authorization')
        return _Reply(_hosted_jobs())

    monkeypatch.setattr(local_route.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'M-TechLabs/MJobs')
    monkeypatch.setenv('GITHUB_API_URL', 'https://api.github.example')
    assert local_route.fetch_run_jobs(42) == _hosted_jobs()
    assert captured == {
        'url': 'https://api.github.example/repos/M-TechLabs/MJobs/actions/runs/42/'
               'jobs?filter=latest&per_page=100',
        'auth': 'Bearer synthetic-token',
    }


@pytest.mark.parametrize('run_id', [None, True, False, 0, -1, '42'])
def test_fetch_run_jobs_rejects_invalid_run_ids(monkeypatch, run_id):
    def fail(*args, **kwargs):
        raise AssertionError('invalid run id must not call the API')

    monkeypatch.setattr(local_route.urllib.request, 'urlopen', fail)
    assert local_route.fetch_run_jobs(run_id) is None
