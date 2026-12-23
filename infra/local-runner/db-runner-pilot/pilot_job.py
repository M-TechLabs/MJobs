"""Container side of the pilot job: admission, one-use listener and public receipt.

The listener holds the runner config and never fetches or runs application code.
The host admits the authenticated job with one root-owned record, runs the shard in a
separate credential-free container, and returns a second root-owned result record.
The job step only relays it. Job input and environment can only narrow the records,
and every job path refuses without them.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import time

from contract import PROFILE, REPOSITORY, Refusal, Request, exact_hex, image_id, unique

WORKFLOW_PATH = '.github/workflows/b1-local-shard-qualification.yml'
ADMISSION = Path('/opt/mjobs/b1/admission/admission.json')
ADMISSION_WAIT = 300
MAX_ADMISSION_BYTES = 4096  # Also bounds the result.
RESULT = ADMISSION.with_name('result.json')
MAX_STOP_SECONDS = 1800  # The existing release limit; never extended here.
TEMPLATE = Path('/opt/mjobs/runner-template')
LISTENER = Path('/work/listener')
LISTENER_SECONDS = 3600
RUNNER_SCRIPTS = ('config.sh', 'env.sh', 'run.sh', 'run-helper.sh.template',
                  'run-helper.cmd.template', 'safe_sleep.sh')
CLAIM = Path('/work/job-claimed')
RECEIPT = LISTENER / '_work/_b1-receipt/b1-pilot-receipt.json'
MAX_RECEIPT_BYTES = 16384

ADMISSION_KEYS = ('schema_version', 'kind', 'repository', 'workflow_path', 'workflow_head_sha',
                  'workflow_blob_sha', 'run_id', 'run_attempt', 'job_id', 'generation', 'slot',
                  'shard', 'runner_name', 'requested_sha', 'source_ref', 'source_tree',
                  'release_sha256', 'binding_sha256', 'stop_at')
RESULT_JOB_KEYS = ('generation', 'slot', 'shard', 'run_id', 'run_attempt', 'job_id',
                   'requested_sha', 'release_sha256', 'binding_sha256')
RESULT_OBSERVED = ('source_tree', 'test_exit', 'runtime_report_sha256', 'outcomes_sha256')
RESULT_KEYS = (*RESULT_JOB_KEYS, *RESULT_OBSERVED, 'schema_version', 'kind',
               'admission_sha256', 'executor_container_id', 'executor_image_id',
               'executor_network_id', 'executor_exit', 'oom_killed', 'status')
RECEIPT_IDENTITY = ('generation', 'slot', 'shard', 'run_id', 'run_attempt', 'job_id',
                    'workflow_head_sha', 'workflow_blob_sha', 'requested_sha',
                    'release_sha256', 'binding_sha256')
STATUSES = ('EXECUTED_PENDING_COMPARISON', 'FAIL_TESTS', 'FAIL_SETUP', 'REFUSED')
REASONS = (None, 'admission', 'identity', 'replay', 'deadline', 'setup', 'tests')


def request_for(record):
    return Request(record['generation'], 'qualification', REPOSITORY, record['requested_sha'],
                   record['source_ref'], PROFILE, record['slot'], record['shard'],
                   record['run_id'], record['run_attempt'], False)


def validate_admission(record, now):
    if (not isinstance(record, dict) or set(record) != set(ADMISSION_KEYS)
            or type(record['schema_version']) is not int or record['schema_version'] != 1
            or record['kind'] != 'b1-pilot-job-admission'):
        raise Refusal('admission shape')
    if record['repository'] != REPOSITORY or record['workflow_path'] != WORKFLOW_PATH:
        raise Refusal('admission scope')
    request_for(record).validate()
    if (not all(exact_hex(record[key], 40) for key in
                ('workflow_head_sha', 'workflow_blob_sha', 'source_tree'))
            or not all(exact_hex(record[key], 64) for key in ('release_sha256', 'binding_sha256'))
            or type(record['job_id']) is not int or record['job_id'] < 1
            or record['runner_name'] != f"b1-pilot-{record['generation']}-{record['slot']}"):
        raise Refusal('admission identity')
    if type(record['stop_at']) is not int or not 0 < record['stop_at'] - now <= MAX_STOP_SECONDS:
        raise Refusal('admission expired or too long')
    return record


def read_record(verify, path):
    """verify is guard.verify_owned: root-owned, unwritable ancestors, exact mode."""
    verify(path, mode=0o444)
    with open(path, 'rb') as stream:
        raw = stream.read(MAX_ADMISSION_BYTES + 1)
    if len(raw) > MAX_ADMISSION_BYTES:
        raise Refusal('record size')
    return json.loads(raw, object_pairs_hook=unique), hashlib.sha256(raw).hexdigest()


def load_admission(verify, path=None, now=None):
    record, _ = read_record(verify, path or ADMISSION)
    return validate_admission(record, time.time() if now is None else now)


class Late(Refusal):
    pass


def wait_for_result(load, stop_at, clock=time.time, sleep=time.sleep):
    """Bounded by the admission stop; a result seen at or after it is refused."""
    while True:
        if clock() >= stop_at:
            raise Late('no result before the admission stop')
        try:
            value = load()
        except (OSError, ValueError):  # Absent or partly written.
            sleep(1)
            continue
        if clock() >= stop_at:
            raise Late('result arrived after the admission stop')
        return value


def validate_result(value, record, admission_sha256):
    """Bind the host's executor result to this exact admission and job."""
    if (not isinstance(value, dict) or set(value) != set(RESULT_KEYS)
            or type(value['schema_version']) is not int or value['schema_version'] != 1
            or value['kind'] != 'b1-pilot-executor-result'):
        raise Refusal('result shape')
    if (value['admission_sha256'] != admission_sha256
            or any(type(value[key]) is not type(record[key]) or value[key] != record[key]
                   for key in RESULT_JOB_KEYS)):
        raise Refusal('result belongs to another authorization or job')
    status, code, test_exit = value['status'], value['executor_exit'], value['test_exit']
    tree, report = value['source_tree'], value['runtime_report_sha256']
    outcomes = value['outcomes_sha256']
    if (not exact_hex(value['executor_container_id'], 64)
            or not image_id(value['executor_image_id'])
            or not exact_hex(value['executor_network_id'], 64)
            or type(value['oom_killed']) is not bool
            or any(item is not None and type(item) is not int for item in (code, test_exit))
            or tree not in (None, record['source_tree'])
            or any(item is not None and not exact_hex(item, 64) for item in (report, outcomes))):
        raise Refusal('result field')
    complete = value['oom_killed'] is False and tree is not None and report is not None
    consistent = {
        'EXECUTED_PENDING_COMPARISON':
            complete and code == 0 and test_exit == 0 and outcomes is not None,
        'FAIL_TESTS': complete and code == 1 and test_exit not in (None, 0),
        'FAIL_SETUP': True,
    }
    if not isinstance(status, str) or not consistent.get(status, False):
        raise Refusal('result status contradicts itself')
    return value


def check_environment(record, env):
    """Runner-provided context must agree; it is never authority by itself."""
    expected = {
        'GITHUB_REPOSITORY': REPOSITORY, 'GITHUB_EVENT_NAME': 'workflow_dispatch',
        'GITHUB_REF': 'refs/heads/main',
        'GITHUB_WORKFLOW_REF': f'{REPOSITORY}/{WORKFLOW_PATH}@refs/heads/main',
        'GITHUB_WORKFLOW_SHA': record['workflow_head_sha'],
        'GITHUB_SHA': record['workflow_head_sha'], 'GITHUB_RUN_ID': str(record['run_id']),
        'GITHUB_RUN_ATTEMPT': str(record['run_attempt']), 'RUNNER_NAME': record['runner_name']}
    if any(env.get(name) != value for name, value in expected.items()):
        raise Refusal('job context differs from admission')


def match_job(record, identity):
    """identity is runtime.job_identity() of the workflow command."""
    if (identity['operator_release_sha256'] != record['release_sha256']
            or any(identity[key] != record[key] for key in
                   ('requested_sha', 'run_id', 'run_attempt', 'shard'))):
        raise Refusal('job arguments differ from admission')


def wait_for_admission(env, load, wait, clock=time.monotonic, sleep=time.sleep):
    """The host can only write after assignment, so the pre-job hook waits, bounded."""
    deadline = clock() + wait
    while True:
        try:
            record = load()
            break
        except (OSError, ValueError):  # Absent or partly written is not yet admitted.
            if clock() >= deadline:
                raise Refusal('no verified admission') from None
            sleep(1)
    check_environment(record, env)
    return record


def claim(path=None):
    try:
        os.close(os.open(path or CLAIM, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        raise Refusal('job already executed') from None


def verify_tree(root):
    """Every runner template entry is root-owned, unwritable and stays inside it."""
    root = Path(root)
    resolved = root.resolve()
    entries = [*root.parents, root, *root.rglob('*')]
    for entry in entries:
        info = entry.lstat()
        if info.st_uid != 0:
            raise Refusal('runner template not root-owned')
        if stat.S_ISLNK(info.st_mode):
            if entry in root.parents or entry == root or not entry.resolve().is_relative_to(resolved):
                raise Refusal('runner template link escapes')
        elif info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise Refusal('runner template writable')


def prepare_listener(template, target):
    target.mkdir(mode=0o700)  # Fail on reuse.
    shutil.copytree(template / 'bin', target / 'bin', symlinks=True)
    os.symlink(template / 'externals', target / 'externals', target_is_directory=True)
    for name in RUNNER_SCRIPTS:
        if (template / name).is_file():
            shutil.copy2(template / name, target / name)


def start_listener(stream, inherited, environment, template=None, target=None,
                   popen=subprocess.Popen):
    """Run one Runner.Listener with JIT config taken only from stdin.

    The caller verifies the installed hooks and template first. The config is
    placed in the child's initial environment and nowhere else.
    """
    from jit_config import MAX_JIT_CONFIG_BYTES, normalize_jit_config

    if any(key.upper().startswith('ACTIONS_RUNNER_INPUT_') for key in inherited):
        raise Refusal('runner input is accepted only on stdin')
    if stream.isatty():
        raise Refusal('runner input is accepted only on stdin')
    config = normalize_jit_config(stream.read(MAX_JIT_CONFIG_BYTES + 1))  # Value-free errors.
    template, target = template or TEMPLATE, target or LISTENER
    prepare_listener(template, target)
    env = dict(environment, ACTIONS_RUNNER_INPUT_JITCONFIG=config)
    del config
    try:
        child = popen([str(target / 'bin/Runner.Listener'), 'run'], cwd=str(target), env=env,
                      stdin=subprocess.DEVNULL, start_new_session=True)
        env.clear()
        try:
            return child.wait(timeout=LISTENER_SECONDS)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)
            raise Refusal('listener deadline exceeded') from None
    finally:
        env.clear()
        for name in ('.credentials', '.credentials_rsaparams', '.runner'):
            (target / name).unlink(missing_ok=True)


def receipt(status, reason, record=None, result=None):
    """Whitelisted public fields only: no paths, commands, logs or error text."""
    if status not in STATUSES or reason not in REASONS:
        raise Refusal('receipt vocabulary')
    value = {'schema_version': 1, 'kind': 'b1-pilot-job-receipt', 'status': status,
             'reason': reason}
    value.update({key: record[key] if record else None for key in RECEIPT_IDENTITY})
    value.update({key: result[key] if result else None for key in RESULT_OBSERVED})
    return value


def write_receipt(value, path=None):
    """Create the fixed receipt once. Returns its digest, or None if not written."""
    path = path or RECEIPT
    raw = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
    # The work folder exists only under a real listener; never create it elsewhere.
    if len(raw) > MAX_RECEIPT_BYTES or not path.parent.parent.is_dir():
        return None
    try:
        path.parent.mkdir(exist_ok=True)
        with open(path, 'xb') as stream:
            stream.write(raw)
    except OSError:
        return None
    return hashlib.sha256(raw).hexdigest()
