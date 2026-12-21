"""Shared window/B1 qualification comparison, with real immutable Git trees."""
import json
import os
from pathlib import Path
import subprocess

import pytest

from tools.local_runner.qualification_inputs import (
    OPERATOR_FILES, PINS, WORKFLOWS, QualificationApproval, receipt_digest,
    compare_qualification as check_qualification, snapshot,
)

APPROVALS = {}


def approve(repo, receipt):
    # Represents separate owner-held state established at qualification time.
    APPROVALS[repo] = QualificationApproval(receipt['qualified_main_sha'], receipt_digest(receipt))


def compare_qualification(receipt, repo, sha, operator):
    return check_qualification(receipt, repo, sha, operator, approval=APPROVALS[repo])


def git(root, *args):
    return subprocess.check_output(
        ['git', '-c', 'core.hooksPath=' + os.devnull, '-C', str(root), *args],
        env={**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull,
             'GIT_CONFIG_SYSTEM': os.devnull}, text=True).strip()


def commit(root):
    git(root, 'add', '.')
    git(root, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
        '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture')
    return git(root, 'rev-parse', 'HEAD')


@pytest.fixture
def inputs(tmp_path):
    repo, operator = tmp_path / 'repo', tmp_path / 'operator'
    repo.mkdir()
    git(repo, 'init', '-q')
    git(repo, 'config', 'core.autocrlf', 'false')
    for name in WORKFLOWS:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'workflow\n')
    for name in OPERATOR_FILES:
        path = operator / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'fixture\n')
    (operator / 'MainIntegrationPolicy.json').write_text(json.dumps({
        'image_pins': {name: 'sha256:' + 'a' * 64 for name in PINS}}))
    sha = commit(repo)
    receipt = dict(snapshot(repo, sha, operator), status='PASS')
    approve(repo, receipt)
    return repo, operator, sha, receipt


def test_shared_window_and_b1_rule_allows_new_main(inputs):
    repo, operator, sha, receipt = inputs
    (repo / 'application.py').write_text('changed application')
    new_sha = commit(repo)
    assert new_sha != sha
    # Both consumers import this function; it deliberately grants no admission.
    for consumer in ('window', 'B1'):
        result = compare_qualification(receipt, repo, new_sha, operator)
        assert result['status'] == 'INPUTS_MATCH', consumer
        assert result['activation'] == 'NOT_AUTHORIZED'


@pytest.mark.parametrize('name', ['infra/local-runner/jit-runner/Dockerfile', *WORKFLOWS])
def test_changed_git_inputs_require_qualification(inputs, name):
    repo, operator, _, receipt = inputs
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'changed\n')
    with pytest.raises(ValueError, match='requalify'):
        compare_qualification(receipt, repo, commit(repo), operator)


@pytest.mark.parametrize('name', OPERATOR_FILES)
def test_changed_operator_inputs_require_qualification(inputs, name):
    repo, operator, sha, receipt = inputs
    with (operator / name).open('ab') as stream:
        stream.write(b' ')
    with pytest.raises(ValueError):
        compare_qualification(receipt, repo, sha, operator)


@pytest.mark.parametrize('pin', PINS)
def test_changed_image_pins_require_qualification(inputs, pin):
    repo, operator, sha, receipt = inputs
    path = operator / 'MainIntegrationPolicy.json'
    policy = json.loads(path.read_text())
    policy['image_pins'][pin] = 'sha256:' + 'b' * 64
    path.write_text(json.dumps(policy))
    with pytest.raises(ValueError):
        compare_qualification(receipt, repo, sha, operator)


@pytest.mark.parametrize('field', ['qualified_input_tree_hash', 'qualified_main_sha',
                                  'components', 'schema_version', 'status'])
def test_missing_receipt_fields_fail(inputs, field):
    repo, operator, sha, receipt = inputs
    del receipt[field]
    with pytest.raises(ValueError):
        compare_qualification(receipt, repo, sha, operator)


@pytest.mark.parametrize('receipt', [None, [], {}, {'status': 'FAIL'}, {'status': 'PASS'}])
def test_invalid_receipts_fail(inputs, receipt):
    repo, operator, sha, _ = inputs
    with pytest.raises(ValueError):
        compare_qualification(receipt, repo, sha, operator)


def test_absent_infra_is_explicit_and_checkout_is_ignored(inputs):
    repo, operator, sha, receipt = inputs
    assert receipt['components']['repository']['infra/local-runner/'] == {'state': 'ABSENT'}
    (repo / WORKFLOWS[0]).write_bytes(b'local dirty checkout\r\n')
    assert snapshot(repo, sha, operator) == {k: v for k, v in receipt.items() if k != 'status'}


def test_missing_required_inputs_fail(inputs):
    repo, operator, sha, receipt = inputs
    (operator / OPERATOR_FILES[-1]).unlink()
    with pytest.raises(ValueError, match='missing'):
        compare_qualification(receipt, repo, sha, operator)


def test_missing_workflow_fails(inputs):
    repo, operator, _, receipt = inputs
    (repo / WORKFLOWS[0]).unlink()
    with pytest.raises(ValueError, match='workflow missing'):
        compare_qualification(receipt, repo, commit(repo), operator)


def test_modified_existing_infra_file_fails(inputs):
    repo, operator, _, _ = inputs
    path = repo / 'infra/local-runner/contract.json'
    path.parent.mkdir(parents=True)
    path.write_bytes(b'original')
    receipt = dict(snapshot(repo, commit(repo), operator), status='PASS')
    approve(repo, receipt)
    path.write_bytes(b'changed')
    with pytest.raises(ValueError, match='requalify'):
        compare_qualification(receipt, repo, commit(repo), operator)


@pytest.mark.parametrize('sha', ['abc', 'g' * 40, '0' * 40])
def test_invalid_commit_fails(inputs, sha):
    repo, operator, _, _ = inputs
    with pytest.raises(ValueError):
        snapshot(repo, sha, operator)


def test_tree_object_is_not_commit(inputs):
    repo, operator, sha, _ = inputs
    with pytest.raises(ValueError, match='commit'):
        snapshot(repo, git(repo, 'rev-parse', sha + '^{tree}'), operator)


def test_malformed_components_fail(inputs):
    repo, operator, sha, receipt = inputs
    receipt['components'] = {'not_json': object()}
    with pytest.raises(ValueError, match='malformed'):
        compare_qualification(receipt, repo, sha, operator)


@pytest.mark.parametrize('pins', [{}, {'proxy_image_sha256': 'latest'}, None])
def test_bad_policy_pins_fail(inputs, pins):
    repo, operator, sha, _ = inputs
    (operator / 'MainIntegrationPolicy.json').write_text(json.dumps({'image_pins': pins}))
    with pytest.raises(ValueError):
        snapshot(repo, sha, operator)


def test_unselected_workflow_does_not_change_contract(inputs):
    repo, operator, _, receipt = inputs
    (repo / '.github/workflows/unselected.yml').write_text('not routed to windows')
    assert compare_qualification(receipt, repo, commit(repo), operator)['status'] == 'INPUTS_MATCH'


def test_git_symlink_refused_without_host_symlink(inputs):
    repo, operator, _, _ = inputs
    name = WORKFLOWS[0]
    oid = git(repo, 'rev-parse', 'HEAD:' + name)
    git(repo, 'update-index', '--cacheinfo', '120000,' + oid + ',' + name)
    git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
        '-c', 'commit.gpgsign=false', 'commit', '-qm', 'symlink fixture')
    with pytest.raises(ValueError, match='regular Git files'):
        snapshot(repo, git(repo, 'rev-parse', 'HEAD'), operator)


def test_operator_root_alias_allowed_but_internal_link_refused(inputs, tmp_path):
    repo, operator, sha, receipt = inputs
    alias = tmp_path / 'alias'
    try:
        alias.symlink_to(operator, target_is_directory=True)
    except OSError:
        pytest.skip('host does not permit symlink creation')
    assert compare_qualification(receipt, repo, sha, alias)['status'] == 'INPUTS_MATCH'
    path = operator / OPERATOR_FILES[-1]
    path.unlink()
    path.symlink_to(operator / OPERATOR_FILES[1])
    with pytest.raises(ValueError, match='symlink'):
        snapshot(repo, sha, operator)


def test_receipt_without_independent_approval_fails(inputs):
    repo, operator, sha, receipt = inputs
    with pytest.raises(ValueError, match='independent qualification approval'):
        check_qualification(receipt, repo, sha, operator)


def test_fake_qualified_sha_cannot_reuse_approval(inputs):
    repo, operator, sha, receipt = inputs
    receipt['qualified_main_sha'] = 'f' * 40
    with pytest.raises(ValueError, match='approved qualification identity'):
        compare_qualification(receipt, repo, sha, operator)


def test_even_approved_nonexistent_commit_is_refused(inputs):
    repo, operator, sha, receipt = inputs
    receipt['qualified_main_sha'] = 'f' * 40
    approve(repo, receipt)
    with pytest.raises(ValueError, match='Git qualification input read failed'):
        compare_qualification(receipt, repo, sha, operator)


def test_existing_but_unapproved_qualified_sha_is_refused(inputs):
    repo, operator, sha, receipt = inputs
    (repo / 'application.py').write_text('new main')
    receipt['qualified_main_sha'] = commit(repo)
    with pytest.raises(ValueError, match='approved qualification identity'):
        compare_qualification(receipt, repo, sha, operator)


def test_approved_receipt_must_bind_real_qualified_inputs(inputs):
    repo, operator, sha, receipt = inputs
    (repo / WORKFLOWS[0]).write_text('changed qualification input')
    changed = commit(repo)
    receipt['qualified_main_sha'] = changed
    approve(repo, receipt)
    with pytest.raises(ValueError, match='qualified source inputs'):
        compare_qualification(receipt, repo, sha, operator)


def test_evidence_tampering_invalidates_approval(inputs):
    repo, operator, sha, receipt = inputs
    receipt['qualification_run_id'] = 'unapproved replacement run'
    with pytest.raises(ValueError, match='approved qualification identity'):
        compare_qualification(receipt, repo, sha, operator)


def test_ambient_git_environment_is_ignored(inputs, monkeypatch, tmp_path):
    repo, operator, sha, receipt = inputs
    for key, value in {
        'GIT_DIR': str(tmp_path / 'wrong'), 'GIT_WORK_TREE': str(tmp_path),
        'GIT_COMMON_DIR': str(tmp_path), 'GIT_OBJECT_DIRECTORY': str(tmp_path),
        'GIT_ALTERNATE_OBJECT_DIRECTORIES': str(tmp_path),
        'GIT_CONFIG_GLOBAL': str(tmp_path / 'missing'), 'GIT_CONFIG_SYSTEM': str(tmp_path),
        'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.repositoryformatversion',
        'GIT_CONFIG_VALUE_0': '999', 'GIT_REPLACE_REF_BASE': 'refs/hostile/',
        'GIT_CONFIG_PARAMETERS': 'malformed', 'GIT_EXEC_PATH': str(tmp_path),
        'GIT_NO_REPLACE_OBJECTS': '0', 'GIT_NO_LAZY_FETCH': '0',
        'GIT_ALLOW_PROTOCOL': 'all', 'GIT_TRACE': str(tmp_path / 'trace'),
    }.items():
        monkeypatch.setenv(key, value)
    assert compare_qualification(receipt, repo, sha, operator)['status'] == 'INPUTS_MATCH'
    assert not (tmp_path / 'trace').exists()


def test_commit_and_blob_replacements_do_not_change_inputs(inputs):
    repo, operator, sha, receipt = inputs
    old_blob = git(repo, 'rev-parse', sha + ':' + WORKFLOWS[0])
    (repo / WORKFLOWS[0]).write_text('replacement')
    changed = commit(repo)
    new_blob = git(repo, 'rev-parse', changed + ':' + WORKFLOWS[0])
    git(repo, 'replace', old_blob, new_blob)
    git(repo, 'replace', sha, changed)
    (repo / '.git/info/grafts').write_text(sha + '\n')
    assert compare_qualification(receipt, repo, sha, operator)['status'] == 'INPUTS_MATCH'
    with pytest.raises(ValueError, match='requalify'):
        compare_qualification(receipt, repo, changed, operator)


def test_repo_config_and_missing_promisor_object_never_fetch(inputs, monkeypatch, tmp_path):
    repo, operator, sha, receipt = inputs
    git(repo, 'config', 'remote.origin.promisor', 'true')
    git(repo, 'config', 'remote.origin.url', 'forbidden-helper::qualification-test')
    git(repo, 'config', 'extensions.partialClone', 'origin')
    git(repo, 'config', 'protocol.allow', 'always')
    git(repo, 'config', 'include.path', str(tmp_path / 'absent-config'))
    # Capture subprocess boundaries; every command must remain local/read-only.
    original = subprocess.run
    calls = []

    def guarded(command, **kwargs):
        calls.append(command)
        assert kwargs['env']['GIT_ALLOW_PROTOCOL'] == ''
        assert kwargs['env']['GIT_NO_LAZY_FETCH'] == '1'
        assert '--no-replace-objects' in command
        assert str(repo) not in command
        assert 'fetch' not in command and 'show' not in command
        return original(command, **kwargs)

    monkeypatch.setattr(subprocess, 'run', guarded)
    assert compare_qualification(receipt, repo, sha, operator)['status'] == 'INPUTS_MATCH'
    # All workflow fixtures share this blob; locate its loose object from commit tree.
    blob = original(['git', '-C', str(repo), 'rev-parse', sha + ':' + WORKFLOWS[0]],
                    capture_output=True, text=True, check=True).stdout.strip()
    blob_path = repo / '.git/objects' / blob[:2] / blob[2:]
    blob_path.chmod(0o600)  # Git loose objects are read-only on Windows.
    blob_path.unlink()
    with pytest.raises(ValueError, match='Git qualification input read failed'):
        snapshot(repo, sha, operator)
    assert calls


def test_alternate_object_store_is_refused(inputs, tmp_path):
    repo, operator, sha, _ = inputs
    (repo / '.git/objects/info/alternates').write_text(str(tmp_path))
    with pytest.raises(ValueError, match='alternate object stores'):
        snapshot(repo, sha, operator)
