"""Shared window/B1 qualification comparison, with real immutable Git trees."""
import json
from pathlib import Path
import subprocess

import pytest

from tools.local_runner.qualification_inputs import (
    OPERATOR_FILES, PINS, WORKFLOWS, compare_qualification, snapshot,
)


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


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
    path.write_bytes(b'changed')
    with pytest.raises(ValueError, match='requalify'):
        compare_qualification(receipt, repo, commit(repo), operator)
