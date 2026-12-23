"""Lightweight contract tests: no Docker, network, registration or credentials."""
from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import stat
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import contract  # noqa: E402
import guard  # noqa: E402
import qualification  # noqa: E402
import runtime  # noqa: E402


@pytest.fixture
def request_value():
    return contract.Request('a' * 32, 'qualification', contract.REPOSITORY, 'b' * 40,
                            'refs/heads/pilot', contract.PROFILE, 0, 5, 51207269833, 1, False)


def test_request_roundtrip(request_value):
    assert contract.Request.parse(json.dumps(request_value.__dict__).encode()) == request_value


@pytest.mark.parametrize('field,value', [
    ('mode', 'live'), ('repository', 'some/fork'), ('source_sha', 'HEAD'),
    ('source_sha', 'B' * 40), ('source_ref', 'refs/pull/1/merge'),
    ('source_ref', 'refs/heads/../../main'), ('source_ref', 'refs/heads/main.lock'),
    ('profile_sha256', 'a' * 64), ('slot', 2), ('slot', True), ('shard', 8),
    ('shard', -1), ('run_id', 0), ('run_attempt', True), ('postgres_template', True),
    ('postgres_template', 0), ('request_id', '../old'),
])
def test_untrusted_request_is_refused(request_value, field, value):
    with pytest.raises(contract.Refusal):
        replace(request_value, **{field: value}).validate()


@pytest.mark.parametrize('raw', [b'', b'{' * 8193, b'[]', b'{"mode":"qualification","mode":"live"}'])
def test_bad_json_refuses(raw):
    with pytest.raises(contract.Refusal):
        contract.Request.parse(raw)


def test_unknown_fields_refused(request_value):
    with pytest.raises(contract.Refusal):
        contract.Request.parse(json.dumps(dict(request_value.__dict__, command='sh')).encode())


def test_pair_requires_same_source_and_distinct_slots(request_value):
    other = replace(request_value, slot=1, shard=4)
    qualification.validate_pair([request_value, other])
    for bad in (request_value, replace(other, source_sha='c' * 40), replace(other, shard=5),
                replace(other, run_attempt=2), replace(other, request_id='c' * 32)):
        with pytest.raises(contract.Refusal):
            qualification.validate_pair([request_value, bad])


def test_creation_has_no_mounts_ports_or_tokens(request_value):
    args = contract.create_command(request_value, contract.TOOLS_IMAGE, 'c' * 64)
    assert args[-1] == 'qualify'
    assert '--cap-drop=ALL' in args and '--security-opt=no-new-privileges:true' in args
    assert args[args.index('--memory') + 1] == args[args.index('--memory-swap') + 1] == '4294967296'
    assert not any(x in args for x in ('-v', '--mount', '--publish', '--privileged', '--env'))
    with pytest.raises(contract.Refusal):
        contract.create_command(request_value, 'mutable:latest', 'c' * 64)


def inventory(ident='d' * 64, cpu=1_000_000_000, memory=1024**3):
    return {'Id': ident, 'Image': contract.PROXY_IMAGE,
            'HostConfig': {'NanoCpus': cpu, 'Memory': memory}}


def test_capacity_reserve_and_existing_proxy_exact_id():
    proxy = inventory('e' * 64, 500_000_000, 256 * 1024**2)
    absent = contract.capacity([inventory()], 12, 42_061_246_464, 50, 12 * 1024**3)
    present = contract.capacity([inventory(), proxy], 12, 42_061_246_464, 50, 12 * 1024**3,
                                proxy_id=proxy['Id'])
    assert absent == present
    assert present == {'cpu_with_reserve': 6.8, 'memory_with_reserve': 13 * 1024**3 + 256 * 1024**2}
    with pytest.raises(contract.Refusal):
        contract.capacity([inventory()], 12, 42_061_246_464, 50, 12 * 1024**3, proxy_id=proxy['Id'])


@pytest.mark.parametrize('rows,cpus,memory,cpu,free', [
    ([inventory(cpu=0)], 12, 42_061_246_464, 1, 12 * 1024**3),
    ([inventory(), inventory()], 12, 42_061_246_464, 1, 12 * 1024**3),
    ([], 5, 42_061_246_464, 1, 12 * 1024**3),
    ([], 12, 10 * 1024**3, 1, 12 * 1024**3),
    ([], 12, 42_061_246_464, 70, 12 * 1024**3),
    ([], 12, 42_061_246_464, 1, 12 * 1024**3 - 1),
    ([], float('nan'), 42_061_246_464, 1, 12 * 1024**3),
])
def test_capacity_refuses(rows, cpus, memory, cpu, free):
    with pytest.raises(contract.Refusal):
        contract.capacity(rows, cpus, memory, cpu, free)


def container(request_value):
    return {'Image': contract.TOOLS_IMAGE, 'Mounts': [], 'Config': {
        'User': '1001:1001', 'OpenStdin': True,
        'Entrypoint': ['/usr/local/bin/python', '-I', '/opt/mjobs/b1/runtime.py'],
        'Cmd': ['qualify'], 'Labels': {contract.OWNER_LABEL: request_value.request_id}},
        'HostConfig': {'NanoCpus': contract.CPU, 'Memory': contract.MEMORY,
                       'MemorySwap': contract.MEMORY, 'PidsLimit': 512, 'CapDrop': ['ALL'],
                       'SecurityOpt': ['no-new-privileges:true'], 'Privileged': False,
                       'RestartPolicy': {'Name': 'no'}, 'IpcMode': 'private'},
        'NetworkSettings': {'Networks': {'internal': {'NetworkID': 'c' * 64}}}}


@pytest.mark.parametrize('key,value', [('NanoCpus', 2_000_000_000), ('MemorySwap', -1),
                                     ('CapAdd', ['SYS_ADMIN']), ('Binds', ['/host:/work']),
                                     ('Privileged', True), ('DeviceRequests', [{}]),
                                     ('PortBindings', {'5432': [{}]}), ('PidMode', 'host'),
                                     ('SecurityOpt', []), ('ExtraHosts', ['host:1.2.3.4'])])
def test_inspection_rejects_isolation_drift(request_value, key, value):
    row = container(request_value)
    contract.verify_container(row, request_value, contract.TOOLS_IMAGE, 'c' * 64)
    row['HostConfig'][key] = value
    with pytest.raises(contract.Refusal):
        contract.verify_container(row, request_value, contract.TOOLS_IMAGE, 'c' * 64)


def test_network_requires_owned_internal_identity():
    row = {'Id': 'a' * 64, 'Driver': 'bridge', 'Internal': True,
           'Labels': {contract.OWNER_LABEL: 'b' * 32}}
    contract.verify_network(row, 'a' * 64, 'b' * 32)
    row['Internal'] = False
    with pytest.raises(contract.Refusal):
        contract.verify_network(row, 'a' * 64, 'b' * 32)


def test_dedicated_labels_are_exact_and_case_normalized():
    assert contract.verify_labels(list(contract.PILOT_LABELS)) == contract.PILOT_LABELS
    assert contract.verify_labels([value.upper() for value in contract.PILOT_LABELS]) == contract.PILOT_LABELS
    for bad in (list(contract.PILOT_LABELS[:-1]), list(contract.PILOT_LABELS) + ['extra'],
                ['self-hosted'] * 6, list(contract.PILOT_LABELS[:-1]) + ['mjobs-b1-pilot '],
                [None] * 6, list(contract.PILOT_LABELS[:-1]) + ['mjobs-b1-pіlot']):
        with pytest.raises(contract.Refusal):
            contract.verify_labels(bad)


def test_dependency_files_and_installed_versions_fail_closed(tmp_path):
    source = tmp_path / 'requirements.txt'
    source.write_text('sample==1\n')
    binding = {'tools_image': contract.TOOLS_IMAGE,
               'input_hashes': {'requirements.txt': runtime.digest(source)},
               'installed_pins': {'sample': '1'}}
    runtime.validate_inputs(tmp_path, binding, version=lambda _: '1')
    with pytest.raises(contract.Refusal, match='installed Python'):
        runtime.validate_inputs(tmp_path, binding, version=lambda _: '2')
    source.write_text('sample==2\n')
    with pytest.raises(contract.Refusal, match='input drift'):
        runtime.validate_inputs(tmp_path, binding, version=lambda _: '1')


def test_no_inherited_secrets_or_proxy(monkeypatch):
    monkeypatch.setenv('GITHUB_TOKEN', 'do-not-inherit')
    monkeypatch.setenv('HTTPS_PROXY', 'do-not-inherit')
    monkeypatch.setenv('PYTHONPATH', 'do-not-inherit')
    assert not any('do-not-inherit' in value for value in runtime.base_environment().values())


def test_hosted_environment_disables_template_without_proxy(tmp_path, request_value):
    target = tmp_path / '.github/workflows'
    target.mkdir(parents=True)
    workflow = target / 'integration.yml'
    workflow.write_text('jobs:\n  shard:\n    env:\n      PGPASSWORD: synthetic-test-only\n')
    env = runtime.shard_environment(tmp_path, request_value)
    assert env['MJOBS_CI_POSTGRES_TEMPLATE'] == '0' and env['MJOBS_CI_POSTGRES_DUMP_CONTAINER'] == ''
    workflow.write_text('jobs:\n  shard:\n    env:\n      HTTPS_PROXY: bad\n')
    with pytest.raises(contract.Refusal):
        runtime.shard_environment(tmp_path, request_value)


def test_runtime_default_and_live_never_start_work(monkeypatch):
    monkeypatch.setattr(runtime, 'Qualification', lambda _: pytest.fail('must not construct runtime'))
    assert runtime.main([], io.BytesIO()) == 2
    assert runtime.main(['live'], io.BytesIO()) == 2
    assert runtime.main(['qualify'], io.BytesIO(b'{}')) == 1


def test_manual_workflow_contract_is_reserved_and_closed(monkeypatch):
    args = ['--requested-sha', 'a' * 40, '--run-id', '51207269833', '--run-attempt', '1',
            '--shard', '5', '--operator-release-sha256', 'b' * 64]
    assert runtime.job_identity(args) == {'requested_sha': 'a' * 40, 'run_id': 51207269833,
                                        'run_attempt': 1, 'shard': 5,
                                        'operator_release_sha256': 'b' * 64}
    monkeypatch.setattr(runtime, 'Qualification', lambda _: pytest.fail('live must stay closed'))
    assert runtime.main(['job', *args]) == 2
    for flag, value in (('--shard', '0'), ('--requested-sha', 'main'), ('--run-id', '01'),
                        ('--run-attempt', '-1'), ('--operator-release-sha256', 'approved')):
        bad = list(args)
        bad[bad.index(flag) + 1] = value
        with pytest.raises(contract.Refusal):
            runtime.job_identity(bad)


def test_cgroup_bounds_and_capabilities(tmp_path):
    data = {'memory.max': '4294967296', 'memory.swap.max': '0', 'pids.max': '512',
            'cpu.max': '190000 100000'}
    for name, value in data.items():
        (tmp_path / name).write_text(value)
    proc = tmp_path / 'status'
    proc.write_text('CapInh:\t0\nCapPrm:\t0\nCapEff:\t0\nCapBnd:\t0\nCapAmb:\t0\nNoNewPrivs:\t1\n')
    runtime.check_cgroup(tmp_path, proc)
    for name, bad in (('memory.max', 'max'), ('memory.swap.max', '1'),
                      ('pids.max', 'max'), ('cpu.max', '200000 100000')):
        (tmp_path / name).write_text(bad)
        with pytest.raises(contract.Refusal):
            runtime.check_cgroup(tmp_path, proc)
        (tmp_path / name).write_text(data[name])
    proc.write_text(proc.read_text().replace('CapEff:\t0', 'CapEff:\t1'))
    with pytest.raises(contract.Refusal):
        runtime.check_cgroup(tmp_path, proc)


def test_refused_initialization_cannot_touch_old_data(tmp_path, request_value, monkeypatch):
    prior = tmp_path / 'runtime.json'
    prior.write_text('previous evidence')
    job = runtime.Qualification(request_value, work=tmp_path, evidence=tmp_path)
    monkeypatch.setattr(runtime.subprocess, 'run', lambda *a, **k: pytest.fail('must not stop prior service'))
    job.finish()
    assert prior.read_text() == 'previous evidence'


def test_guard_cannot_accept_environment_as_approval(monkeypatch):
    monkeypatch.setattr(guard, 'verify_hooks', lambda: None)
    monkeypatch.setenv('GITHUB_REPOSITORY', contract.REPOSITORY)
    monkeypatch.setenv('B1_APPROVED', 'true')
    assert guard.main() == 1


@pytest.mark.parametrize('uid,mode', [(1001, stat.S_IFREG | 0o755),
                                    (0, stat.S_IFREG | 0o777), (0, stat.S_IFLNK | 0o755)])
def test_hook_rejects_writable_or_nonroot_path(monkeypatch, uid, mode):
    monkeypatch.setattr(Path, 'lstat', lambda _: SimpleNamespace(st_uid=uid, st_mode=mode))
    with pytest.raises(ValueError):
        guard.verify_owned('/opt/mjobs/b1/job-started.sh')


def test_full_collection_and_skip_reasons_must_match():
    manifest = {'selected': ['a', 'b'], 'excluded': ['c']}
    xml = b'<testsuite><testcase classname="a" name="b"><skipped message="reason"/></testcase></testsuite>'
    result = qualification.compare_outcomes(manifest, manifest, xml, xml)
    assert result['status'] == 'PASS_OUTCOME_COMPARISON_ONLY'
    with pytest.raises(contract.Refusal):
        qualification.compare_outcomes(manifest, {'selected': ['b', 'a'], 'excluded': ['c']}, xml, xml)
    with pytest.raises(contract.Refusal):
        qualification.compare_outcomes(manifest, manifest, xml, xml.replace(b'reason', b'different'))


@pytest.mark.parametrize('xml', [b'<testsuite/>',
    b'<testsuite><testcase classname="a" name="b"><failure/></testcase></testsuite>',
    b'<testsuite><testcase classname="a" name="b"/><testcase classname="a" name="b"/></testsuite>'])
def test_empty_duplicate_or_failed_results_are_not_pass(xml):
    with pytest.raises(contract.Refusal):
        qualification.junit_outcomes(xml)


def test_fresh_plan_never_fabricates_image_or_receipts():
    result = qualification.plan()
    assert result['status'] == 'NOT_RUN' and result['activation'] == 'HOLD'
    assert result['runner_image'] is None
    assert result['proxy']['fresh_validation'] == 'NOT_RUN'
    hook = Path(__file__).with_name('job-started.sh').read_bytes()
    assert hook.startswith(b'#!/bin/sh\n') and b'\r' not in hook
    assert result['recipe_inputs']['job-started.sh'] == hashlib.sha256(hook).hexdigest()
