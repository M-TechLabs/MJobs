from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

from tools.ci.check_repository import LOCAL_RUNNER_WORKFLOW_HASHES, check_workflows

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = ROOT / '.github/workflows/b1-local-shard-qualification.yml'
WORKFLOW_NAME = 'b1-local-shard-qualification.yml'
EXPECTED_WORKFLOW_REF = (
    'M-TechLabs/MJobs/.github/workflows/'
    'b1-local-shard-qualification.yml@refs/heads/main'
)
RUNNER_LABELS = [
    'self-hosted',
    'linux',
    'x64',
    'mjobs-local-pr',
    'mjobs-local-pool',
    'mjobs-b1-pilot',
]
SHARD_RUNNER_LABELS = {
    '5': 'mjobs-b1-shard-5',
    '4': 'mjobs-b1-shard-4',
}


def workflow() -> dict:
    return yaml.load(WORKFLOW_PATH.read_text('utf-8'), Loader=yaml.BaseLoader)


def admission_script() -> str:
    doc = workflow()
    return doc['jobs']['admission']['steps'][0]['run'].split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]


def run_admission(
    tmp_path: Path, **overrides: str | None
) -> subprocess.CompletedProcess[str]:
    values = {
        'PILOT_ENABLED': 'true',
        'REQUESTED_SHA': 'a' * 40,
        'OPERATOR_RELEASE_SHA256': 'b' * 64,
        'EVENT_NAME': 'workflow_dispatch',
        'REPOSITORY': 'M-TechLabs/MJobs',
        'REF': 'refs/heads/main',
        'WORKFLOW_REF': EXPECTED_WORKFLOW_REF,
        'RUN_ID': '1234',
        'RUN_ATTEMPT': '1',
        'GITHUB_OUTPUT': str(tmp_path / 'outputs.txt'),
    }
    environment = os.environ.copy()
    environment.update(values)
    for key, value in overrides.items():
        if value is None:
            environment.pop(key, None)
        else:
            environment[key] = value
    return subprocess.run(
        [sys.executable, '-I', '-'],
        input=admission_script(),
        text=True,
        capture_output=True,
        check=False,
        env=environment,
    )


def test_candidate_is_exact_pinned_dispatch_only_workflow():
    doc = workflow()
    assert set(doc['on']) == {'workflow_dispatch'}
    assert doc['permissions'] == {}
    assert set(doc['jobs']) == {'admission', 'shard'}
    assert LOCAL_RUNNER_WORKFLOW_HASHES[WORKFLOW_NAME] == hashlib.sha256(
        WORKFLOW_PATH.read_bytes()
    ).hexdigest()
    assert check_workflows(ROOT) == []


def test_policy_rejects_changed_candidate_bytes(tmp_path: Path):
    copied = tmp_path / '.github/workflows'
    copied.mkdir(parents=True)
    source = WORKFLOW_PATH.read_text('utf-8')
    (copied / WORKFLOW_NAME).write_text(source + '# modified\n', encoding='utf-8')
    errors = check_workflows(tmp_path)
    assert any(f'{WORKFLOW_NAME}: local runner workflow differs from the reviewed workflow' in error
               for error in errors)


def test_policy_rejects_identical_candidate_under_an_unapproved_path(tmp_path: Path):
    copied = tmp_path / '.github/workflows'
    copied.mkdir(parents=True)
    (copied / 'unreviewed-b1-copy.yml').write_bytes(WORKFLOW_PATH.read_bytes())
    errors = check_workflows(tmp_path)
    assert any('unreviewed-b1-copy.yml/shard: public CI must not use a personal runner' in error
               for error in errors)


def test_required_integration_routes_default_to_hosted_and_names_are_unchanged():
    doc = yaml.load(
        (ROOT / '.github/workflows/integration.yml').read_text('utf-8'),
        Loader=yaml.BaseLoader,
    )
    # Owner decision 2026-12-23: shards may use the local Docker pool on guarded events only;
    # test_merge_queue_gates pins the exact expression. MJOBS_LINUX_RUNS_ON plays no part.
    route = doc['jobs']['shard']['runs-on']
    assert route.endswith("|| 'ubuntu-24.04' }}") and 'mtl-local-large' in route
    assert 'needs.changes.outputs.local' in route
    assert "github.event_name == 'merge_group'" in route
    assert 'matrix.shard == 0' not in route and 'matrix.shard == 1' not in route
    assert 'MJOBS_LINUX_RUNS_ON' not in route
    assert doc['jobs']['shard']['name'] == 'Integration / shard ${{ matrix.shard }}'
    assert doc['jobs']['required']['name'] == 'Integration / PostgreSQL and Redis'


def test_local_candidate_is_disabled_and_limited_to_fixed_shards():
    doc = workflow()
    inputs = doc['on']['workflow_dispatch']['inputs']
    assert inputs['pilot_enabled']['type'] == 'boolean'
    assert inputs['pilot_enabled']['default'] == 'false'
    assert set(inputs) == {'pilot_enabled', 'requested_sha', 'operator_release_sha256'}
    assert 'postgres_template' not in inputs
    matrix = doc['jobs']['shard']['strategy']['matrix']
    assert matrix['include'] == [
        {'shard': '5', 'runner_label': SHARD_RUNNER_LABELS['5']},
        {'shard': '4', 'runner_label': SHARD_RUNNER_LABELS['4']},
    ]
    assert doc['jobs']['shard']['strategy']['max-parallel'] == '2'
    assert doc['jobs']['shard']['runs-on'] == RUNNER_LABELS + [
        '${{ matrix.runner_label }}'
    ]
    assert 'inputs.' not in doc['jobs']['shard']['runs-on'][-1]
    assert doc['jobs']['shard']['name'] == 'B1 qualification / shard ${{ matrix.shard }}'
    assert doc['jobs']['shard']['env']['MJOBS_CI_POSTGRES_TEMPLATE'] == '0'
    assert "needs.admission.outputs.enabled == 'true'" in doc['jobs']['shard']['if']
    assert all(job['name'] != 'Integration / PostgreSQL and Redis'
               for job in doc['jobs'].values())


def test_disabled_request_skips_runner_selection_without_validating_optional_values(tmp_path: Path):
    result = run_admission(
        tmp_path,
        PILOT_ENABLED='false',
        REQUESTED_SHA='',
        OPERATOR_RELEASE_SHA256='',
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / 'outputs.txt').read_text('utf-8') == 'enabled=false\n'


def test_admission_outputs_validated_sha_and_opaque_release_digest_unchanged(tmp_path: Path):
    result = run_admission(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / 'outputs.txt').read_text('utf-8') == (
        'enabled=true\n'
        f'requested_sha={"a" * 40}\n'
        f'operator_release_sha256={"b" * 64}\n'
    )
    shard_step = workflow()['jobs']['shard']['steps'][0]['run']
    assert '/usr/local/bin/python -I /opt/mjobs/b1/runtime.py job' in shard_step
    assert '--requested-sha "$B1_REQUESTED_SHA"' in shard_step
    assert '--run-id "$GITHUB_RUN_ID"' in shard_step
    assert '--run-attempt "$GITHUB_RUN_ATTEMPT"' in shard_step
    assert '--shard "$B1_SHARD"' in shard_step
    assert '--operator-release-sha256 "$B1_OPERATOR_RELEASE_SHA256"' in shard_step
    assert '${{ inputs.' not in shard_step


@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('EVENT_NAME', 'pull_request'),
        ('REPOSITORY', 'fork/MJobs'),
        ('REF', 'refs/pull/12/merge'),
        ('WORKFLOW_REF', EXPECTED_WORKFLOW_REF.replace('refs/heads/main', 'refs/heads/attacker')),
        ('RUN_ID', '0'),
        ('RUN_ID', None),
        ('RUN_ID', '12x'),
        ('RUN_ATTEMPT', None),
        ('RUN_ATTEMPT', '0'),
        ('RUN_ATTEMPT', 'not-a-number'),
        ('PILOT_ENABLED', None),
        ('REQUESTED_SHA', None),
        ('REQUESTED_SHA', ''),
        ('REQUESTED_SHA', 'A' * 40),
        ('REQUESTED_SHA', 'a' * 39),
        ('OPERATOR_RELEASE_SHA256', None),
        ('OPERATOR_RELEASE_SHA256', ''),
        ('OPERATOR_RELEASE_SHA256', 'B' * 64),
        ('OPERATOR_RELEASE_SHA256', 'g' * 64),
        ('OPERATOR_RELEASE_SHA256', 'b' * 63),
    ],
)
def test_admission_rejects_unsafe_or_malformed_dispatch_values(
    tmp_path: Path, field: str, value: str | None
):
    result = run_admission(tmp_path, **{field: value})
    assert result.returncode != 0
    assert not (tmp_path / 'outputs.txt').exists()


def test_release_digest_is_only_passed_to_root_runtime_not_treated_as_approval():
    doc = workflow()
    admission = doc['jobs']['admission']['steps'][0]['run']
    shard = doc['jobs']['shard']
    assert 'only an opaque public identifier here' in admission
    assert 'root-owned' in admission
    assert shard['env']['B1_OPERATOR_RELEASE_SHA256'] == (
        '${{ needs.admission.outputs.operator_release_sha256 }}'
    )
    assert '--operator-release-sha256 "$B1_OPERATOR_RELEASE_SHA256"' in shard['steps'][0]['run']
    # External release resolution and refusal are root-hook behavior, not mocked
    # here; the candidate remains disabled and the runtime currently fails closed.


def test_each_allowed_shard_has_its_own_fixed_runner_selector():
    matrix = workflow()['jobs']['shard']['strategy']['matrix']['include']
    assert {row['shard']: row['runner_label'] for row in matrix} == SHARD_RUNNER_LABELS
    assert len({row['runner_label'] for row in matrix}) == 2


def test_job_receipt_upload_is_exact_bounded_and_bound_to_run_attempt_and_shard():
    steps = workflow()['jobs']['shard']['steps']
    uploads = [step for step in steps if 'uses' in step]
    assert uploads == [{
        'name': 'Upload the bounded sanitized B1 job receipt',
        'if': 'always()',
        'uses': 'actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02',
        'with': {
            'name': (
                'b1-pilot-receipt-${{ github.run_id }}-${{ github.run_attempt }}-'
                'shard-${{ matrix.shard }}'
            ),
            'path': '/work/listener/_work/_b1-receipt/b1-pilot-receipt.json',
            'if-no-files-found': 'error',
        },
    }]
    assert '*' not in uploads[0]['with']['path']
    assert 'GITHUB_TOKEN' not in str(uploads[0])


def test_candidate_has_no_extra_github_write_or_persistent_credential_path():
    source = WORKFLOW_PATH.read_text('utf-8')
    assert not re.search(r'\bsecrets\.', source)
    assert 'actions: write' not in source
    assert 'id-token: write' not in source
    assert 'pull-requests: write' not in source
    assert 'workflow_dispatch' in source
    assert 'inputs.command' not in source
