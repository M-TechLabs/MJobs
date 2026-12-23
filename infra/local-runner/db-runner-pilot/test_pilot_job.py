"""Job-path tests with fake inputs: no Docker, network, registration or credentials."""
import base64
import io
import json
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'jit-runner'))
import contract  # noqa: E402
import guard  # noqa: E402
import pilot_job  # noqa: E402
import runtime  # noqa: E402

NOW = 1_000_000


def admission(**changes):
    record = {'schema_version': 1, 'kind': 'b1-pilot-job-admission',
              'repository': contract.REPOSITORY, 'workflow_path': pilot_job.WORKFLOW_PATH,
              'workflow_head_sha': 'c' * 40, 'workflow_blob_sha': 'd' * 40, 'run_id': 7,
              'run_attempt': 1, 'job_id': 9, 'generation': 'a' * 32, 'slot': 0, 'shard': 5,
              'runner_name': 'b1-pilot-' + 'a' * 32 + '-0', 'requested_sha': 'b' * 40,
              'source_ref': 'refs/heads/pilot', 'source_tree': 'e' * 40,
              'release_sha256': 'f' * 64, 'binding_sha256': '1' * 64, 'stop_at': NOW + 1500}
    return dict(record, **changes)


def job_env(record):
    return {'GITHUB_REPOSITORY': contract.REPOSITORY, 'GITHUB_EVENT_NAME': 'workflow_dispatch',
            'GITHUB_REF': 'refs/heads/main',
            'GITHUB_WORKFLOW_REF':
                f'{contract.REPOSITORY}/{pilot_job.WORKFLOW_PATH}@refs/heads/main',
            'GITHUB_WORKFLOW_SHA': record['workflow_head_sha'],
            'GITHUB_SHA': record['workflow_head_sha'], 'GITHUB_RUN_ID': '7',
            'GITHUB_RUN_ATTEMPT': '1', 'RUNNER_NAME': record['runner_name']}


def identity(**changes):
    return dict({'requested_sha': 'b' * 40, 'run_id': 7, 'run_attempt': 1, 'shard': 5,
                 'operator_release_sha256': 'f' * 64}, **changes)


@pytest.mark.parametrize('key,value', [
    ('schema_version', True), ('kind', 'other'), ('repository', 'some/fork'),
    ('workflow_path', '.github/workflows/ci.yml'), ('workflow_head_sha', 'main'),
    ('workflow_blob_sha', None), ('run_id', '7'), ('job_id', 0), ('job_id', True),
    ('generation', '../x'), ('slot', 1), ('shard', 4), ('runner_name', 'other'),
    ('requested_sha', 'HEAD'), ('source_ref', 'refs/pull/1/merge'), ('source_tree', ''),
    ('release_sha256', 'approved'), ('binding_sha256', None), ('stop_at', NOW),
    ('stop_at', NOW + 1801), ('stop_at', float(NOW + 10)), ('extra', 1),
])
def test_admission_refuses_drift(key, value):
    assert pilot_job.validate_admission(admission(), NOW)
    with pytest.raises(contract.Refusal):
        pilot_job.validate_admission(admission(**{key: value}), NOW)


def test_admission_requires_root_owned_bounded_file(tmp_path):
    path = tmp_path / 'admission.json'
    seen = []
    path.write_text(json.dumps(admission()))
    pilot_job.load_admission(lambda p, mode: seen.append((p, mode)), path, NOW)
    assert seen == [(path, 0o444)]

    def refuse(*_, **__):
        raise ValueError('untrusted hook path')

    with pytest.raises(ValueError):
        pilot_job.load_admission(refuse, path, NOW)
    for raw in ('x' * 4097, '{"kind":1,"kind":2}', json.dumps(admission())[:-1]):
        path.write_text(raw)
        with pytest.raises(ValueError):
            pilot_job.load_admission(lambda *a, **k: None, path, NOW)


@pytest.mark.parametrize('name', sorted(job_env(admission())))
def test_each_job_context_value_must_match(name):
    record = admission()
    pilot_job.check_environment(record, job_env(record))
    for env in (dict(job_env(record), **{name: 'other'}),
                {k: v for k, v in job_env(record).items() if k != name}):
        with pytest.raises(contract.Refusal):
            pilot_job.check_environment(record, env)


@pytest.mark.parametrize('key,value', [('requested_sha', 'c' * 40), ('run_id', 8),
                                       ('run_attempt', 2), ('shard', 4),
                                       ('operator_release_sha256', '0' * 64)])
def test_each_job_argument_must_match(key, value):
    pilot_job.match_job(admission(), identity())
    with pytest.raises(contract.Refusal):
        pilot_job.match_job(admission(), identity(**{key: value}))


def test_hook_waits_bounded_for_admission():
    record, ticks, calls = admission(), iter(range(100)), []

    def late():
        calls.append(1)
        if len(calls) < 3:
            raise FileNotFoundError
        return record

    assert pilot_job.wait_for_admission(job_env(record), late, 10, clock=lambda: next(ticks),
                                        sleep=lambda _: None) is record

    def never():
        raise FileNotFoundError

    with pytest.raises(contract.Refusal):
        pilot_job.wait_for_admission(job_env(record), never, 3, clock=lambda: next(ticks),
                                     sleep=lambda _: None)


def jit():
    def encode(value):
        return base64.b64encode(json.dumps(value).encode()).decode()

    return base64.b64encode(json.dumps({
        '.runner': encode({'serverUrl': 'https://example.invalid'}),
        '.credentials': encode({'scheme': 'FAKE'})}).encode())


def fake_template(tmp_path, monkeypatch):
    template = tmp_path / 'template'
    (template / 'bin').mkdir(parents=True)
    (template / 'externals').mkdir()
    # Symlink creation needs privilege on Windows; record it instead.
    monkeypatch.setattr(pilot_job.os, 'symlink', lambda *a, **k: None)
    return template


def test_listener_takes_config_from_stdin_into_child_environment_only(tmp_path, monkeypatch,
                                                                     capsys):
    template, target, seen = fake_template(tmp_path, monkeypatch), tmp_path / 'listener', {}

    def popen(args, env, **kwargs):
        seen.update(args=args, config=env['ACTIONS_RUNNER_INPUT_JITCONFIG'], kwargs=kwargs)
        (target / '.credentials').write_text('written by fake listener')
        return SimpleNamespace(wait=lambda timeout: 0, pid=1)

    assert pilot_job.start_listener(io.BytesIO(jit()), {}, {'PATH': 'x'}, template, target,
                                    popen=popen) == 0
    assert seen['args'] == [str(target / 'bin/Runner.Listener'), 'run']
    assert seen['config'] and seen['config'] not in ' '.join(seen['args'])
    assert seen['kwargs']['stdin'] == subprocess.DEVNULL
    assert not (target / '.credentials').exists()
    assert not any(seen['config'] in p.read_text(errors='replace')
                   for p in tmp_path.rglob('*') if p.is_file())
    assert capsys.readouterr() == ('', '')


@pytest.mark.parametrize('stream,env', [
    (io.BytesIO(b''), {}), (io.BytesIO(b'not-a-config'), {}), (io.BytesIO(b'A' * 70000), {}),
    (io.BytesIO(jit()), {'ACTIONS_RUNNER_INPUT_JITCONFIG': 'x'}),
    (io.BytesIO(jit()), {'actions_runner_input_token': 'x'}),
])
def test_listener_refuses_without_starting(tmp_path, stream, env):
    with pytest.raises(ValueError):
        pilot_job.start_listener(stream, env, {}, tmp_path, tmp_path / 'listener',
                                 popen=lambda *a, **k: pytest.fail('must not start'))
    assert not (tmp_path / 'listener').exists()


def test_listen_default_refuses_before_reading_stdin(monkeypatch, capsys):
    def refuse():
        raise ValueError('secret-looking detail')

    monkeypatch.setattr(runtime, 'verify_hooks', refuse)
    stream = SimpleNamespace(read=lambda *_: pytest.fail('must not read'))
    assert runtime.main(['listen'], stream) == 1
    assert capsys.readouterr().err == 'b1: listener refused or failed\n'


@pytest.mark.parametrize('uid,mode,ok', [(0, stat.S_IFREG | 0o755, True),
                                         (1001, stat.S_IFREG | 0o755, False),
                                         (0, stat.S_IFREG | 0o775, False),
                                         (0, stat.S_IFLNK | 0o777, False)])
def test_runner_template_tree_must_be_root_owned(tmp_path, monkeypatch, uid, mode, ok):
    monkeypatch.setattr(Path, 'lstat', lambda _: SimpleNamespace(st_uid=uid, st_mode=mode))
    if ok:
        pilot_job.verify_tree(tmp_path)
    else:
        with pytest.raises(contract.Refusal):
            pilot_job.verify_tree(tmp_path)


def test_hooks_cover_job_and_jit_modules(monkeypatch):
    checked = []
    monkeypatch.setattr(guard, 'verify_owned', lambda path, mode=0o755: checked.append(Path(path).name))
    monkeypatch.setattr(guard.os, 'getuid', lambda: 1001, raising=False)
    guard.verify_hooks()
    assert {'pilot_job.py', 'jit_config.py', 'guard.py', 'runtime.py'} <= set(checked)


def result(record, digest, **changes):
    value = {key: record[key] for key in pilot_job.RESULT_JOB_KEYS}
    value.update(schema_version=1, kind='b1-pilot-executor-result',
                 admission_sha256=digest, executor_container_id='3' * 64,
                 executor_image_id='sha256:' + '4' * 64, executor_network_id='5' * 64,
                 executor_exit=0, oom_killed=False, status='EXECUTED_PENDING_COMPARISON',
                 test_exit=0, source_tree='e' * 40, runtime_report_sha256='6' * 64,
                 outcomes_sha256='7' * 64)
    return dict(value, **changes)


@pytest.fixture
def job(tmp_path, monkeypatch):
    """A fake listener: trusted records, matching context and no executor or Docker."""
    record = admission(stop_at=int(runtime.time.time()) + 1500)
    admitted = tmp_path / 'admission.json'
    admitted.write_text(json.dumps(record))
    (tmp_path / '_work').mkdir()
    monkeypatch.setattr(pilot_job, 'ADMISSION', admitted)
    monkeypatch.setattr(pilot_job, 'RESULT', tmp_path / 'result.json')
    monkeypatch.setattr(pilot_job, 'CLAIM', tmp_path / 'claimed')
    monkeypatch.setattr(pilot_job, 'RECEIPT', tmp_path / '_work/_b1-receipt/receipt.json')
    monkeypatch.setattr(runtime, 'verify_hooks', lambda: None)
    monkeypatch.setattr(runtime, 'verify_owned', lambda *a, **k: None)
    for name, value in job_env(record).items():
        monkeypatch.setenv(name, value)
    for name in ('run', 'Popen'):
        monkeypatch.setattr(runtime.subprocess, name,
                            lambda *a, **k: pytest.fail('listener must not run a command'))
    monkeypatch.setattr(runtime, 'Qualification',
                        lambda *a, **k: pytest.fail('listener must not run the app'))
    state = SimpleNamespace(record=record, admitted=admitted,
                            sha=runtime.digest(admitted), result=tmp_path / 'result.json')
    state.deliver = lambda **changes: state.result.write_text(
        json.dumps(result(record, state.sha, **changes)))
    state.receipt = lambda: json.loads(pilot_job.RECEIPT.read_text())
    return state


def command(**changes):
    value = identity(**changes)
    args = ['job']
    for key, item in value.items():
        args += ['--' + key.replace('_', '-'), str(item)]
    return args


KEYS = {'schema_version', 'kind', 'status', 'reason', 'source_tree', 'test_exit',
        'runtime_report_sha256', 'outcomes_sha256', *pilot_job.RECEIPT_IDENTITY}


FAILED = {'status': 'FAIL_TESTS', 'executor_exit': 1, 'test_exit': 1}
BROKEN = {'status': 'FAIL_SETUP', 'executor_exit': 137, 'oom_killed': True, 'test_exit': None,
          'source_tree': None, 'runtime_report_sha256': None, 'outcomes_sha256': None}


@pytest.mark.parametrize('changes,status,reason,exit_code', [
    ({}, 'EXECUTED_PENDING_COMPARISON', None, 0),
    (FAILED, 'FAIL_TESTS', 'tests', 1),
    (BROKEN, 'FAIL_SETUP', 'setup', 1),
])
def test_job_relays_host_result_into_sanitized_receipt(job, capsys, changes, status, reason,
                                                      exit_code):
    job.deliver(**changes)
    assert runtime.main(command()) == exit_code
    value = job.receipt()
    assert set(value) == KEYS and value['status'] == status and value['reason'] == reason
    assert value['job_id'] == 9
    assert value['runtime_report_sha256'] == (None if changes is BROKEN else '6' * 64)
    raw = pilot_job.RECEIPT.read_bytes()
    assert b'executor' not in raw.lower().replace(b'executed', b'')
    assert runtime.digest(pilot_job.RECEIPT) in capsys.readouterr().out
    assert runtime.main(command()) == 2
    assert pilot_job.RECEIPT.read_bytes() == raw  # Replay cannot replace evidence.


@pytest.mark.parametrize('changes', [
    {'schema_version': True}, {'kind': 'other'}, {'extra': 1}, {'job_id': 10},
    {'slot': False}, {'generation': 'b' * 32}, {'requested_sha': 'c' * 40},
    {'release_sha256': '0' * 64}, {'binding_sha256': '0' * 64},
    {'admission_sha256': '0' * 64}, {'executor_container_id': 'short'},
    {'executor_image_id': 'latest'}, {'executor_network_id': None}, {'oom_killed': 0},
    {'oom_killed': True}, {'executor_exit': 1}, {'executor_exit': None}, {'test_exit': 1},
    {'test_exit': False}, {'source_tree': 'f' * 40}, {'source_tree': None},
    {'runtime_report_sha256': None}, {'outcomes_sha256': None}, {'status': 'REFUSED'},
    {'status': ['FAIL_SETUP']}, dict(FAILED, test_exit=0), dict(FAILED, executor_exit=137),
])
def test_bad_result_is_fail_setup_without_claims(job, changes):
    job.deliver(**changes)
    assert runtime.main(command()) == 1
    value = job.receipt()
    assert value['status'] == 'FAIL_SETUP' and value['reason'] == 'setup'
    assert all(value[key] is None for key in pilot_job.RESULT_OBSERVED)


@pytest.mark.parametrize('present', [False, True])
def test_missing_or_late_result_is_fail_setup_deadline(job, monkeypatch, present):
    if present:
        job.deliver()
    real = pilot_job.wait_for_result
    ticks = iter([0, job.record['stop_at']])
    monkeypatch.setattr(pilot_job, 'wait_for_result', lambda load, stop: real(
        load, stop, clock=lambda: next(ticks), sleep=lambda _: None))
    assert runtime.main(command()) == 1
    value = job.receipt()
    assert value['status'] == 'FAIL_SETUP' and value['reason'] == 'deadline'
    assert value['test_exit'] is None


def test_partly_written_result_is_retried_until_complete():
    values = iter([ValueError(), FileNotFoundError(), {'ok': 1}])

    def load():
        item = next(values)
        if isinstance(item, Exception):
            raise item
        return item

    assert pilot_job.wait_for_result(load, 10, clock=lambda: 0, sleep=lambda _: None) == {'ok': 1}


@pytest.mark.parametrize('state', ['listener', 'admission', 'ACTIONS_RUNNER_INPUT_JITCONFIG',
                                   'ACTIONS_RUNTIME_TOKEN', 'GITHUB_TOKEN'])
def test_executor_refuses_listener_state_and_credentials(tmp_path, monkeypatch, state):
    monkeypatch.setattr(pilot_job, 'LISTENER', tmp_path / 'listener')
    monkeypatch.setattr(pilot_job, 'ADMISSION', tmp_path / 'admission.json')
    runtime.refuse_listener_state({'PATH': 'x', 'ACTIONS_RUNNER_HOOK_JOB_STARTED': 'x'})
    env = {}
    if state == 'listener':
        pilot_job.LISTENER.mkdir()
    elif state == 'admission':
        pilot_job.ADMISSION.write_text('{}')
    else:
        env = {state: 'x'}
    with pytest.raises(contract.Refusal):
        runtime.refuse_listener_state(env)


@pytest.mark.parametrize('report,code', [(b'{}', 0), (None, 1)])
def test_executor_exit_is_nonzero_without_a_complete_report(monkeypatch, report, code):
    class Fake:
        report = {'test_exit': 0}

        def __init__(self, request):
            pass

        def execute(self):
            pass

    monkeypatch.setattr(runtime, 'Qualification', Fake)
    monkeypatch.setattr(runtime, 'finished_report', lambda _: report)
    raw = json.dumps(pilot_job.request_for(admission()).__dict__).encode()
    assert runtime.main(['qualify'], io.BytesIO(raw)) == code


def test_listener_bounds(tmp_path):
    for name, value in {'memory.max': '1073741824', 'memory.swap.max': '0', 'pids.max': '512',
                        'cpu.max': '50000 100000'}.items():
        (tmp_path / name).write_text(value)
    proc = tmp_path / 'status'
    proc.write_text('CapInh:\t0\nCapPrm:\t0\nCapEff:\t0\nCapBnd:\t0\nCapAmb:\t0\nNoNewPrivs:\t1\n')
    runtime.check_cgroup(tmp_path, proc, role='listener')
    with pytest.raises(contract.Refusal):
        runtime.check_cgroup(tmp_path, proc)


@pytest.mark.parametrize('case,reason', [('absent', 'admission'), ('invalid', 'admission'),
                                         ('expired', 'admission'), ('context', 'identity'),
                                         ('argument', 'identity')])
def test_refused_job_executes_nothing(job, monkeypatch, case, reason):
    args = command()
    if case == 'absent':
        job.admitted.unlink()
    elif case == 'invalid':
        job.admitted.write_text('{}')
    elif case == 'expired':
        job.admitted.write_text(json.dumps(dict(job.record, stop_at=1)))
    elif case == 'context':
        monkeypatch.setenv('GITHUB_RUN_ID', '8')
    else:
        args = command(requested_sha='c' * 40)
    assert runtime.main(args) == 2
    value = job.receipt()
    assert set(value) == KEYS and value['status'] == 'REFUSED' and value['reason'] == reason
    assert all(value[key] is None for key in pilot_job.RECEIPT_IDENTITY)


@pytest.mark.parametrize('case', ['ok', 'finish-oserror', 'finish-other', 'no-data', 'missing',
                                  'empty', 'truncated', 'other-status', 'other-request'])
def test_only_this_runs_complete_report_is_returned(tmp_path, case):
    qualification = runtime.Qualification(pilot_job.request_for(admission()),
                                          work=tmp_path, evidence=tmp_path)
    qualification.owns_data = case != 'no-data'
    good = json.dumps(qualification.report).encode()
    written = {'missing': None, 'empty': b'', 'truncated': good[:-2],
               'other-status': good.replace(b'FAIL_SETUP', b'FAIL_TESTS'),
               'other-request': b'{"status":"FAIL_SETUP","request":{}}'}.get(case, good)
    errors = {'finish-oserror': OSError('x'), 'finish-other': TypeError('x')}

    def finish():
        if case in errors:
            raise errors[case]
        if written is not None:
            (tmp_path / 'runtime.json').write_bytes(written)

    qualification.finish = finish
    assert runtime.finished_report(qualification) == (good if case == 'ok' else None)


def test_unwritable_receipt_fails_an_otherwise_successful_job(job):
    job.deliver()
    pilot_job.RECEIPT.parent.parent.rmdir()
    assert runtime.main(command()) == 1


def test_hook_admits_matching_job_and_receipts_refusal(job, monkeypatch):
    monkeypatch.setattr(guard, 'verify_hooks', lambda: None)
    monkeypatch.setattr(guard, 'verify_owned', lambda *a, **k: None)
    monkeypatch.setattr(pilot_job, 'ADMISSION_WAIT', 0)
    assert guard.main() == 0 and not pilot_job.RECEIPT.exists()
    monkeypatch.setenv('RUNNER_NAME', 'other')
    assert guard.main() == 1 and job.receipt()['status'] == 'REFUSED'


def test_listener_environment_has_no_inherited_secret(monkeypatch):
    monkeypatch.setenv('GITHUB_TOKEN', 'do-not-inherit')
    env = runtime.listener_environment()
    assert 'do-not-inherit' not in env.values()
    assert env['ACTIONS_RUNNER_HOOK_JOB_STARTED'] == '/opt/mjobs/b1/job-started.sh'
    assert not any(key.startswith('ACTIONS_RUNNER_INPUT_') for key in env)
