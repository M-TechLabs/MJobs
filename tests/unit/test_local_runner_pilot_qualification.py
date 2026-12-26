"""Fake read-only adapters only. Nothing here is live evidence or starts a B1 window."""
from __future__ import annotations

import pytest

from tools.local_runner import activation_receipts as core
from tools.local_runner import pilot_entrypoint as entrypoint
from tools.local_runner import pilot_gates as gates
from tools.local_runner import pilot_qualification as qualification
from tools.local_runner import pilot_supervisor as supervisor

RUN_ID = 4242
IMAGE = 'sha256:' + 'a' * 64
HEAD = 'b' * 40


class ReadOnlyDocker:
    """Any call outside this read-only surface raises AttributeError."""

    def __init__(self, *, fast_lane=0, image_ok=True):
        self.fast_lane = fast_lane
        self.image_ok = image_ok
        self.calls = []

    def capacity(self):
        self.calls.append('capacity')
        return {'cpus': 12e9, 'memory': 64 * 1024**3, 'host_cpu_percent': 1,
                'free_memory': 40 * 1024**3, 'containers': []}

    def image_id(self, image):
        self.calls.append('image_id')
        return image if self.image_ok else 'sha256:' + '0' * 64

    def fast_lane_containers(self):
        self.calls.append('fast_lane_containers')
        return self.fast_lane

    def inspect_container(self, container_id):  # never reached: _verify_shared is faked
        raise AssertionError('unexpected inspect')


class ReadOnlyGitHub:
    def __init__(self, *, pilot=0, fast=0, run_id=RUN_ID, content=b'workflow'):
        self.pilot, self.fast, self.run_id, self.content = pilot, fast, run_id, content
        self.calls = []

    def pilot_runners(self):
        self.calls.append('pilot_runners')
        return self.pilot

    def fast_lane_runners(self):
        self.calls.append('fast_lane_runners')
        return self.fast

    def run(self, run_id):
        self.calls.append('run')
        return {'id': self.run_id, 'head_sha': HEAD}

    def file_at(self, path, ref):
        self.calls.append('file_at')
        assert path == gates.WORKFLOW_PATH and ref == HEAD
        return self.content

    def main_sha(self):
        self.calls.append('main_sha')
        return 'c' * 40


@pytest.fixture
def documents():
    return supervisor.Documents(
        binding=b'{}', binding_approval=core.Approval('k', 'h'), ownership=b'{}',
        ownership_approval=core.Approval('k', 'h'), release=b'{}',
        release_approval=core.Approval('k', 'h'), config=b'{}',
        config_approval=core.Approval('k', 'h'), input_receipt=b'{}', input_result={})


@pytest.fixture
def healthy(monkeypatch):
    monkeypatch.setattr(supervisor, '_verify_config',
                        lambda docs: ({}, {'runner_image_id': IMAGE}))
    monkeypatch.setattr(core, 'load_receipt', lambda raw: {
        'proxy_container_id': 'p' * 64, 'nonce': 'a' * 64})
    monkeypatch.setattr(core, '_approved', lambda *args: 'ok')
    monkeypatch.setattr(supervisor, '_verify_shared', lambda docker, ownership: None)
    monkeypatch.setattr(supervisor, '_verify_capacity', lambda observed, proxy: None)
    seen = {}

    def admission(**kwargs):
        seen.update(kwargs)
        return {}
    monkeypatch.setattr(gates, 'verify_admission', admission)
    return seen


@pytest.fixture
def consumed(tmp_path):
    return tmp_path


def test_all_checks_pass_in_fixed_order_and_nothing_else_is_called(documents, healthy, consumed):
    docker, github = ReadOnlyDocker(), ReadOnlyGitHub()
    result = qualification.check_readiness(documents, run_id=RUN_ID, docker=docker, github=github,
                                           consumed_directory=consumed, now=1000.0)
    assert result == {'status': qualification.STATUS, 'run_id': RUN_ID,
                      'checks': list(qualification.CHECKS),
                      'not_checked': list(qualification.NOT_CHECKED)}
    assert github.calls == ['pilot_runners', 'run', 'file_at', 'main_sha', 'fast_lane_runners']
    assert docker.calls == ['capacity', 'image_id', 'fast_lane_containers']
    assert healthy['now'] == 1000.0 and healthy['fast_lane_runners'] == 0
    assert healthy['run']['head_sha'] == HEAD and healthy['main_sha'] == 'c' * 40


def test_admission_checks_are_the_shared_gate_checks_and_their_refusal_propagates(
        documents, healthy, consumed, monkeypatch):
    def refuse(**kwargs):
        raise core.ReceiptRefused('pilot ownership mismatch')
    monkeypatch.setattr(gates, 'verify_admission', refuse)
    with pytest.raises(core.ReceiptRefused):
        qualification.check_readiness(documents, run_id=RUN_ID, docker=ReadOnlyDocker(),
                                      github=ReadOnlyGitHub(), consumed_directory=consumed)


def test_consumed_release_marker_refuses_without_creating_anything(documents, healthy, consumed):
    (consumed / ('a' * 64 + '.consumed')).write_text('x')
    with pytest.raises(core.ReceiptRefused):
        qualification.check_readiness(documents, run_id=RUN_ID, docker=ReadOnlyDocker(),
                                      github=ReadOnlyGitHub(), consumed_directory=consumed)
    assert sorted(p.name for p in consumed.iterdir()) == ['a' * 64 + '.consumed']


def test_readiness_never_creates_a_consumption_marker(documents, healthy, consumed):
    qualification.check_readiness(documents, run_id=RUN_ID, docker=ReadOnlyDocker(),
                                  github=ReadOnlyGitHub(), consumed_directory=consumed)
    assert list(consumed.iterdir()) == []


def test_pilot_runner_present_refuses(documents, healthy, consumed):
    with pytest.raises(core.ReceiptRefused):
        qualification.check_readiness(documents, run_id=RUN_ID, docker=ReadOnlyDocker(),
                                      github=ReadOnlyGitHub(pilot=1), consumed_directory=consumed)


def test_fast_lane_not_drained_refuses_in_shared_admission_check(documents, consumed, monkeypatch,
                                                                 healthy):
    def refuse_fast_lane(**kwargs):
        if kwargs['fast_lane_runners'] or kwargs['fast_lane_containers']:
            raise core.ReceiptRefused('fast lane must be drained and torn down')
    monkeypatch.setattr(gates, 'verify_admission', refuse_fast_lane)
    with pytest.raises(core.ReceiptRefused):
        qualification.check_readiness(documents, run_id=RUN_ID, docker=ReadOnlyDocker(),
                                      github=ReadOnlyGitHub(fast=1), consumed_directory=consumed)
    with pytest.raises(core.ReceiptRefused):
        qualification.check_readiness(documents, run_id=RUN_ID,
                                      docker=ReadOnlyDocker(fast_lane=1),
                                      github=ReadOnlyGitHub(), consumed_directory=consumed)


def test_missing_image_refuses(documents, healthy, consumed):
    with pytest.raises(core.ReceiptRefused):
        qualification.check_readiness(documents, run_id=RUN_ID,
                                      docker=ReadOnlyDocker(image_ok=False),
                                      github=ReadOnlyGitHub(), consumed_directory=consumed)


def test_run_readback_mismatch_and_empty_workflow_refuse(documents, healthy, consumed):
    with pytest.raises(core.ReceiptRefused):
        qualification.check_readiness(documents, run_id=RUN_ID, docker=ReadOnlyDocker(),
                                      github=ReadOnlyGitHub(run_id=RUN_ID + 1),
                                      consumed_directory=consumed)
    with pytest.raises(core.ReceiptRefused):
        qualification.check_readiness(documents, run_id=RUN_ID, docker=ReadOnlyDocker(),
                                      github=ReadOnlyGitHub(content=b''),
                                      consumed_directory=consumed)


@pytest.mark.parametrize('bad', [0, -1, True, '1'])
def test_run_id_is_validated_before_any_readback(documents, consumed, bad):
    docker, github = ReadOnlyDocker(), ReadOnlyGitHub()
    with pytest.raises(core.ReceiptRefused):
        qualification.check_readiness(documents, run_id=bad, docker=docker, github=github,
                                      consumed_directory=consumed)
    assert docker.calls == [] and github.calls == []


def test_run_readiness_refuses_without_elevation(documents, monkeypatch):
    monkeypatch.setattr(supervisor, 'process_is_elevated', lambda: False)
    with pytest.raises(core.ReceiptRefused):
        entrypoint.run_readiness(documents, RUN_ID)


def test_readiness_only_flag_routes_to_read_only_check_and_never_to_window(
        documents, monkeypatch, capsys):
    monkeypatch.setattr(entrypoint, '_load_installed_documents', lambda: documents)
    monkeypatch.setattr(entrypoint, 'run_readiness',
                        lambda docs, run_id: {'status': qualification.STATUS, 'run_id': run_id})

    def window_must_not_run(*args, **kwargs):
        raise AssertionError('approved window must not start from readiness-only')
    monkeypatch.setattr(entrypoint, 'run_approved_window', window_must_not_run)
    assert entrypoint.main(['--run-id', str(RUN_ID), '--readiness-only']) == 0
    assert qualification.STATUS in capsys.readouterr().out


def test_readiness_failure_exit_code_is_nonzero(documents, monkeypatch):
    monkeypatch.setattr(entrypoint, '_load_installed_documents', lambda: documents)
    monkeypatch.setattr(entrypoint, 'run_readiness',
                        lambda docs, run_id: {'status': 'NOT_READY'})
    assert entrypoint.main(['--run-id', str(RUN_ID), '--readiness-only']) == 1
