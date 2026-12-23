"""Fake-input tests for the B1 JIT job-started guard. No Docker, GitHub or runner."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
JIT_DIR = ROOT / 'infra' / 'local-runner' / 'jit-runner'
SPEC = importlib.util.spec_from_file_location('mjobs_job_started', JIT_DIR / 'job_started.py')
assert SPEC is not None and SPEC.loader is not None
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)

REPO = 'M-TechLabs/MJobs'
SECRET = 'SYNTHETIC_JIT_MARKER_DO_NOT_LEAK_job_started'


def pull_event(head_repo, base_repo=REPO):
    def repo(name):
        return None if name is None else {'full_name': name}
    return {'pull_request': {'head': {'repo': repo(head_repo)}, 'base': {'repo': repo(base_repo)}}}


def reader_for(event):
    def read(path):
        if path is None:
            raise guard.Refused('event payload missing')
        return event
    return read


def env(name, **extra):
    base = {'GITHUB_EVENT_NAME': name, 'GITHUB_REPOSITORY': REPO}
    base.update(extra)
    return base


@pytest.mark.parametrize('name', ['merge_group', 'pull_request_target', 'issues', '', None])
def test_refuses_merge_group_and_unknown_or_target_events(name):
    with pytest.raises(guard.Refused):
        guard.admit({'GITHUB_EVENT_NAME': name} if name is not None else {},
                    reader_for({}))


@pytest.mark.parametrize('name', ['workflow_dispatch', 'push', 'schedule'])
def test_admits_non_pull_request_events_without_reading_payload(name):
    def never(path):
        raise AssertionError('payload must not be read')
    guard.admit(env(name), never)


def test_admits_same_repository_pull_request():
    guard.admit(env('pull_request', GITHUB_EVENT_PATH='/x'),
                reader_for(pull_event(REPO)))


def test_refuses_fork_pull_request():
    with pytest.raises(guard.Refused):
        guard.admit(env('pull_request'), reader_for(pull_event('attacker/MJobs')))


def test_refuses_deleted_fork_with_null_head_repository():
    with pytest.raises(guard.Refused):
        guard.admit(env('pull_request'), reader_for(pull_event(None)))


def test_refuses_pull_request_missing_payload_sections():
    with pytest.raises(guard.Refused):
        guard.admit(env('pull_request'), reader_for({'number': 1}))
    with pytest.raises(guard.Refused):
        guard.admit(env('pull_request'), reader_for({'pull_request': {'head': None}}))


def test_refuses_repository_mismatch_even_for_same_name_pull_request():
    with pytest.raises(guard.Refused):
        guard.admit(env('pull_request', GITHUB_REPOSITORY='Someone/Else'),
                    reader_for(pull_event(REPO)))


def test_main_returns_nonzero_and_generic_message_without_payload_text(capsys, tmp_path):
    event = pull_event('attacker/MJobs')
    event['pull_request']['head']['repo']['full_name'] = 'attacker/' + SECRET
    path = tmp_path / 'event.json'
    path.write_text(json.dumps(event))
    code = guard.main(env('pull_request', GITHUB_EVENT_PATH=str(path)),
                      verify=lambda: None, event_reader=guard.read_event)
    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ''
    assert SECRET not in captured.err
    assert captured.err.strip() == guard.REFUSED_MESSAGE


def test_main_admits_and_returns_zero_for_workflow_dispatch():
    assert guard.main(env('workflow_dispatch'), verify=lambda: None) == 0


def test_main_fails_closed_when_hook_verification_fails():
    def untrusted():
        raise guard.Refused('untrusted hook path')
    assert guard.main(env('workflow_dispatch'), verify=untrusted) == 1


def test_read_event_is_bounded_and_rejects_non_object(tmp_path):
    big = tmp_path / 'big.json'
    big.write_bytes(b'{' + b' ' * guard.MAX_EVENT_BYTES + b'}')
    with pytest.raises(guard.Refused):
        guard.read_event(str(big))
    listy = tmp_path / 'list.json'
    listy.write_text('[1]')
    with pytest.raises(guard.Refused):
        guard.read_event(str(listy))
    with pytest.raises(guard.Refused):
        guard.read_event(None)


def test_hook_wrapper_execs_root_owned_python_with_isolation():
    wrapper = (JIT_DIR / 'job-started.sh').read_text(encoding='utf-8')
    assert wrapper.splitlines()[0] == '#!/bin/sh'
    assert 'exec /usr/bin/python3.12 -I -B /opt/mjobs/jit/job_started.py' in wrapper
    assert 'set -x' not in wrapper


def test_dockerfile_bakes_guard_and_hook_env():
    dockerfile = (JIT_DIR / 'Dockerfile').read_text(encoding='utf-8')
    instructions = '\n'.join(line for line in dockerfile.splitlines()
                             if not line.lstrip().startswith('#'))
    assert 'COPY job_started.py /opt/mjobs/jit/job_started.py' in instructions
    assert 'COPY job-started.sh /opt/mjobs/jit/job-started.sh' in instructions
    assert 'ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/mjobs/jit/job-started.sh' in instructions
    assert '/opt/mjobs/jit/job_started.py /opt/mjobs/jit/job-started.sh' in instructions
    assert 'ACTIONS_RUNNER_INPUT' not in instructions
    assert 'chmod 0555 /opt/mjobs/jit/entrypoint.py /opt/mjobs/jit/job_started.py' in instructions
