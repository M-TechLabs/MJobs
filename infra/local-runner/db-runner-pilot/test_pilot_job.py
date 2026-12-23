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


@pytest.fixture
def job(tmp_path, monkeypatch):
    """A fake admitted container: trusted record, matching context, fake shard run."""
    record = admission(stop_at=int(runtime.time.time()) + 1500)
    admitted = tmp_path / 'admission.json'
    admitted.write_text(json.dumps(record))
    (tmp_path / '_work').mkdir()
    (tmp_path / 'evidence').mkdir()
    monkeypatch.setattr(pilot_job, 'ADMISSION', admitted)
    monkeypatch.setattr(pilot_job, 'CLAIM', tmp_path / 'claimed')
    monkeypatch.setattr(pilot_job, 'RECEIPT', tmp_path / '_work/_b1-receipt/receipt.json')
    monkeypatch.setattr(runtime, 'verify_hooks', lambda: None)
    monkeypatch.setattr(runtime, 'verify_owned', lambda *a, **k: None)
    for name, value in job_env(record).items():
        monkeypatch.setenv(name, value)
    state = SimpleNamespace(record=record, admitted=admitted, runs=0, code=0, error=None,
                            finish_error=None, written=None)

    class Fake(runtime.Qualification):
        def __init__(self, request, **kwargs):
            super().__init__(request, work=tmp_path, evidence=tmp_path / 'evidence', **kwargs)

        def execute(self):
            state.runs += 1
            self.owns_data = True
            assert self.expected_tree == 'e' * 40 and 0 < self.limit <= 1500
            if state.error:
                raise state.error
            self.report.update(source_tree='e' * 40, test_exit=state.code,
                               status='FAIL_TESTS' if state.code else
                               'EXECUTED_PENDING_COMPARISON',
                               outcomes={'outputs/ci/x.xml': '2' * 64})

        def finish(self):
            report = json.dumps(dict(self.report, error='private'))
            if state.finish_error:
                raise state.finish_error
            if state.written is not False:
                (self.evidence / 'runtime.json').write_text(
                    report if state.written is None else state.written)

    monkeypatch.setattr(runtime, 'Qualification', Fake)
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


@pytest.mark.parametrize('code,error,status,reason,exit_code', [
    (0, None, 'EXECUTED_PENDING_COMPARISON', None, 0),
    (1, None, 'FAIL_TESTS', 'tests', 1),
    (0, RuntimeError('private detail'), 'FAIL_SETUP', 'setup', 1),
])
def test_admitted_job_runs_once_and_writes_sanitized_receipt(job, capsys, code, error, status,
                                                            reason, exit_code):
    job.code, job.error = code, error
    assert runtime.main(command()) == exit_code
    value = job.receipt()
    assert set(value) == KEYS and value['status'] == status and value['reason'] == reason
    assert value['job_id'] == 9 and len(value['runtime_report_sha256']) == 64
    raw = pilot_job.RECEIPT.read_bytes()
    assert b'private' not in raw and b'outputs/' not in raw
    assert runtime.digest(pilot_job.RECEIPT) in capsys.readouterr().out
    assert runtime.main(command()) == 2 and job.runs == 1
    assert pilot_job.RECEIPT.read_bytes() == raw  # Replay cannot replace evidence.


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
    assert runtime.main(args) == 2 and job.runs == 0
    value = job.receipt()
    assert set(value) == KEYS and value['status'] == 'REFUSED' and value['reason'] == reason
    assert all(value[key] is None for key in pilot_job.RECEIPT_IDENTITY)


@pytest.mark.parametrize('case', ['finish-oserror', 'finish-other', 'missing', 'empty',
                                  'truncated', 'other-status', 'other-request',
                                  'unwritable'])
@pytest.mark.parametrize('code', [0, 1])
def test_incomplete_runtime_report_is_fail_setup(job, tmp_path, case, code):
    job.code = code
    if case == 'finish-oserror':
        job.finish_error = OSError('private disk detail')
    elif case == 'finish-other':
        job.finish_error = TypeError('private serialization detail')
    elif case == 'unwritable':
        # A directory in the report's place; execute() here skips the freshness check.
        (tmp_path / 'evidence/runtime.json').mkdir()
    else:
        job.written = {'missing': False, 'empty': '', 'truncated': '{"status":',
                       'other-status': '{"status":"FAIL_SETUP","request":{}}',
                       'other-request': '{"status":"%s","request":{}}' % (
                           'FAIL_TESTS' if code else 'EXECUTED_PENDING_COMPARISON')}[case]
    assert runtime.main(command()) == 1
    value = job.receipt()
    assert value['status'] == 'FAIL_SETUP' and value['reason'] == 'setup'
    assert value['runtime_report_sha256'] is None
    assert b'private' not in pilot_job.RECEIPT.read_bytes()


def test_stale_report_is_never_attributed_to_a_run_without_data(job, tmp_path):
    (tmp_path / 'evidence/runtime.json').write_text('{"status":"FAIL_SETUP"}')
    qualification = runtime.Qualification(pilot_job.request_for(job.record))
    assert runtime.finished_report(qualification) is None


def test_unwritable_receipt_fails_an_otherwise_successful_job(job):
    pilot_job.RECEIPT.parent.parent.rmdir()
    assert runtime.main(command()) == 1 and job.runs == 1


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
