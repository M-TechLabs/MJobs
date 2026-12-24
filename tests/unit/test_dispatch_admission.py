"""Dispatch admission and composition safety contracts; no live API writes."""
import copy
import json
from pathlib import Path

import pytest
import yaml

from tools.ci.dispatch_admission import main, validate

HEAD = 'a' * 40
BASE = 'b' * 40
ROOT = Path(__file__).resolve().parents[2]


def pr_fixture():
    repo = {'full_name': 'M-TechLabs/MJobs', 'fork': False}
    return {'number': 17, 'state': 'open', 'head': {'sha': HEAD, 'repo': repo},
            'base': {'sha': BASE, 'ref': 'main', 'repo': copy.deepcopy(repo)},
            'labels': [{'name': 'audit-go:' + HEAD}]}


def admit(pr, **overrides):
    args = {'repository': 'M-TechLabs/MJobs', 'number': '17', 'head': HEAD, 'base': BASE, 'run_sha': HEAD}
    return validate(pr, **(args | overrides))


def test_valid_dispatch_binds_original_base_and_exact_go():
    assert admit(pr_fixture()) == {'trusted_base_sha': BASE, 'audit_go': 'true'}


def test_fallback_source_is_bound_to_authoritative_merge_tree():
    pr = pr_fixture() | {'merge_commit_sha': 'c' * 40}
    assert admit(pr, source_sha='c' * 40)['audit_go'] == 'true'
    for source in ('main', HEAD, 'd' * 40):
        with pytest.raises(ValueError, match='merge tree'):
            admit(pr, source_sha=source)


@pytest.mark.parametrize('field,value', [('number', ''), ('number', '0'), ('head', ''),
    ('head', 'a' * 39), ('head', 'G' * 40), ('base', ''), ('base', 'main'),
    ('base', 'c' * 40), ('head', 'c' * 40), ('run_sha', 'c' * 40)])
def test_missing_malformed_or_moved_dispatch_refuses(field, value):
    with pytest.raises(ValueError):
        admit(pr_fixture(), **{field: value})


@pytest.mark.parametrize('labels', [[], [{'name': 'audit-go'}], [{'name': 'audit-go:' + 'c' * 40}],
    [{'name': 'audit-go:' + HEAD[:8]}], [{'name': 'audit-go:' + HEAD.upper()}],
    [{'name': 'not-audit-go:' + HEAD}], ['audit-go:' + HEAD]])
def test_removed_stale_generic_or_malformed_label_refuses(labels):
    pr = pr_fixture()
    pr['labels'] = labels
    pr['body'] = 'audit-go:' + HEAD
    with pytest.raises(ValueError, match='audit GO required'):
        admit(pr)


@pytest.mark.parametrize('side', ['head', 'base'])
@pytest.mark.parametrize('change', [{'fork': True}, {'fork': None}, {'full_name': 'someone/fork'}])
def test_fork_and_unknown_repository_refuse(side, change):
    pr = pr_fixture()
    pr[side]['repo'].update(change)
    with pytest.raises(ValueError, match='non-fork'):
        admit(pr)


def test_closed_or_wrong_pr_refuses():
    for mutation in ({'state': 'closed'}, {'number': 18}):
        with pytest.raises(ValueError):
            admit(pr_fixture() | mutation)


def test_dispatch_cli_reads_authoritative_pr_before_emitting_base(tmp_path, monkeypatch):
    from tools.ci import dispatch_admission
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, size):
            return json.dumps(pr_fixture()).encode()
    calls = []
    def get(request, timeout):
        calls.append((request.full_url, timeout))
        return Response()
    monkeypatch.setattr(dispatch_admission, 'urlopen', get)
    output = tmp_path / 'outputs'
    for key, value in {'GITHUB_REPOSITORY': 'M-TechLabs/MJobs', 'DISPATCH_PR_NUMBER': '17',
                       'DISPATCH_BASE_SHA': BASE, 'DISPATCH_GO_HEAD': HEAD,
                       'GITHUB_SHA': HEAD, 'GH_TOKEN': 'synthetic', 'GITHUB_OUTPUT': str(output)}.items():
        monkeypatch.setenv(key, value)
    main()
    assert calls == [('https://api.github.com/repos/M-TechLabs/MJobs/pulls/17', 20)]
    assert output.read_text() == f'trusted_base_sha={BASE}\naudit_go=true\n'


def test_integration_inline_reconcile_checks_policy_and_candidate_inventory(tmp_path, monkeypatch):
    from tools.ci import shard_evidence
    doc = yaml.load((ROOT / '.github/workflows/integration.yml').read_text('utf-8'), Loader=yaml.BaseLoader)
    step = next(step for step in doc['jobs']['required']['steps']
                if step.get('name', '').startswith('Reconcile every exact integration'))
    assert step['working-directory'] == 'trusted-policy'
    script = step['run'].split("python - <<'PY'\n", 1)[1].rsplit('PY', 1)[0]
    trusted = tmp_path / 'trusted-policy'
    candidate = tmp_path / 'candidate'
    policy = Path('tools/ci/hosted_skip_contract.json')
    (trusted / policy).parent.mkdir(parents=True)
    (candidate / policy).parent.mkdir(parents=True)
    (trusted / policy).write_text('{}')
    monkeypatch.chdir(trusted)
    monkeypatch.setenv('SHARD_COUNT', '8')
    monkeypatch.setenv('POSTGRES_TEMPLATE', '0')
    called = []
    def reconcile(directory, suite, count, **kwargs):
        called.append((directory, suite, count, kwargs))
        return 1
    monkeypatch.setattr(shard_evidence, 'reconcile', reconcile)
    with pytest.raises(FileNotFoundError):
        exec(script, {})  # noqa: S102 - checked-in workflow is the behavioral oracle
    (candidate / policy).write_text('{"changed":true}')
    with pytest.raises(SystemExit, match='separate trusted-policy qualification'):
        exec(script, {})  # noqa: S102
    assert not called
    (candidate / policy).write_text('{}')
    exec(script, {})  # noqa: S102
    assert called == [(Path('../outputs/ci/matrix'), 'integration', 8,
                       {'postgres_template': False, 'hosted': True, 'root': Path('../candidate')})]


def test_current_workflows_cannot_activate_mixed_local_fallback():
    routed = {
        ('ci.yml', 'python'), ('ci.yml', 'web'), ('ci.yml', 'repository'),
        ('integration.yml', 'shard'),
    }
    for name in ('ci.yml', 'integration.yml', 'connected-acceptance.yml'):
        doc = yaml.load((ROOT / '.github/workflows' / name).read_text('utf-8'), Loader=yaml.BaseLoader)
        for job_id, job in doc['jobs'].items():
            if (name, job_id) in routed:
                assert 'needs.changes.outputs.local' in job['runs-on']
            else:
                assert job['runs-on'] == 'ubuntu-24.04'
        assert {'trusted_base_sha', 'audit_go_head_sha', 'pr_number'} <= doc['on']['workflow_dispatch']['inputs'].keys()
        assert not any('pr_fallback_watch' in step.get('run', '')
                       for job in doc['jobs'].values() for step in job.get('steps', []))
