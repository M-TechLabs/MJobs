"""Fake clients only. Nothing here is evidence that any B1 gate has passed."""
from __future__ import annotations

import hashlib
import io
import inspect
import os
import json
import zipfile
from pathlib import Path

import pytest

from tests.unit import test_local_runner_pilot_gates as fixtures
from tools.local_runner import activation_receipts as core
from tools.local_runner import pilot_gates as gates
from tools.local_runner import pilot_job_receipt as job_receipt
from tools.local_runner import pilot_supervisor as supervisor
from tools.local_runner import pilot_entrypoint as entrypoint

fake = fixtures.fake
Refused = core.ReceiptRefused
START = fixtures.NOW
STOP = core._timestamp("2030-01-01T00:30:00Z")
JIT = "synthetic-jit-value"
REPOSITORY_ID = 42


def zipped(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            # Fixed time: the fake rebuilds the archive and its digest must not move.
            info = zipfile.ZipInfo(name, date_time=(2030, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return buffer.getvalue()


def artifact_record(name, data, **changes):
    return {"id": 500 + int(name[-1]), "name": name, "size_in_bytes": len(data),
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(), "expired": False,
            "created_at": "2030-01-01T00:12:00Z", "updated_at": "2030-01-01T00:12:00Z",
            "expires_at": "2030-04-01T00:00:00Z", "workflow_run": {
                "id": 10, "repository_id": REPOSITORY_ID,
                "head_repository_id": REPOSITORY_ID, "head_branch": "main",
                "head_sha": fixtures.MAIN}, **changes}


class FakeClock:
    def __init__(self):
        self.time = START

    def now(self):
        return self.time

    def sleep(self, seconds):
        self.time += seconds


class FakeApprovalLoader:
    """Test-only model of the trusted loader contract; not a security proof."""
    def __init__(self, receipt, approval):
        self.receipt, self.approval = receipt, approval
        self.consumed = False

    def consume(self, **_scope):
        if self.consumed:
            raise Refused("replayed test approval")
        self.consumed = True
        return self.receipt, self.approval


class FakeJournal:
    def __init__(self):
        self.events = []
        self.open = False

    def unresolved(self):
        return self.open

    def append(self, event):
        json.dumps(event)
        self.events.append(event)
        if event["event"] == "opened":
            self.open = True
        if event["event"] == "closed":
            self.open = False


class World:
    """All fake clients. faults maps a method name to a replacement or exception."""

    def __init__(self, values):
        self.values = values
        self.clock = FakeClock()
        self.ownership = values["ownership"]
        self.containers, self.runners, self.started = {}, {}, {}
        self.files, self.requests, self.jit_targets = {}, {}, []
        self.labels = {}
        self.calls, self.faults, self.removed = [], {}, []
        self.removed_running = []
        self.job_seconds = 600
        self.test_exit = 0
        self.lease_release = core.receipt_digest(values["release"])
        self.lease_binding = core.receipt_digest(values["binding"])

    def role(self, container_id):
        return "executor" if self.containers[container_id].endswith("-exec") else "listener"

    def slot(self, container_id):
        return int(self.containers[container_id].removesuffix("-exec")[-1])

    def running(self, container_id):
        if container_id not in self.started:
            return False
        if self.role(container_id) == "executor":
            return self.clock.now() - self.started[container_id] < self.job_seconds
        # The listener's job ends once it has the host's result.
        return (container_id, supervisor.RESULT_PATH) not in self.files

    def outputs(self):
        return {"outputs/ci/synthetic.xml": b"<testsuite/>"}

    def outcomes(self):
        return {path: hashlib.sha256(data).hexdigest()
                for path, data in self.outputs().items()}

    def status(self):
        return "FAIL_TESTS" if self.test_exit else "EXECUTED_PENDING_COMPARISON"

    def report(self, slot):
        return {
            "app_sha": fixtures.APP, "source_tree": fake("source", 40),
            "status": self.status(), "test_exit": self.test_exit, "outcomes": self.outcomes(),
            "request": {
                "request_id": fake("generation", 32), "mode": "qualification",
                "repository": core.REPOSITORY, "source_sha": fixtures.APP,
                "source_ref": "refs/heads/main", "profile_sha256": gates.PROFILE,
                "slot": slot, "shard": gates.SHARDS[slot], "run_id": 10, "run_attempt": 1,
                "postgres_template": False}}

    def report_bytes(self, slot):
        return json.dumps(self.report(slot)).encode()

    def receipt(self, slot, **changes):
        return {
            "schema_version": 1, "kind": job_receipt.KIND, "status": self.status(),
            "reason": "tests" if self.test_exit else None,
            "generation": fake("generation", 32), "slot": slot, "shard": gates.SHARDS[slot],
            "run_id": 10, "run_attempt": 1, "job_id": 20 + slot,
            "workflow_head_sha": fixtures.MAIN,
            "workflow_blob_sha": gates.git_blob_sha(fixtures.WORKFLOW),
            "requested_sha": fixtures.APP, "source_tree": fake("source", 40),
            "release_sha256": self.lease_release, "binding_sha256": self.lease_binding,
            "test_exit": self.test_exit,
            "runtime_report_sha256": hashlib.sha256(self.report_bytes(slot)).hexdigest(),
            "outcomes_sha256": core.receipt_digest(self.outcomes()), **changes}

    def receipt_bytes(self, slot):
        return json.dumps(self.receipt(slot)).encode()

    def archive(self, slot):
        return zipped([(job_receipt.FILE_NAME, self.receipt_bytes(slot))])

    def call(self, name, default, *args):
        self.calls.append(name)
        fault = self.faults.get(name)
        if isinstance(fault, BaseException):
            raise fault
        return default() if fault is None else fault(default, *args)

    def mutations(self):
        return [name for name in self.calls if name in (
            "create_container", "start_listener", "start_executor", "write",
            "remove_container", "generate_jitconfig", "delete_runner")]


class FakeWriter:
    def __init__(self, world):
        self.w = world

    def create(self, file):
        key = (file.container_id, file.path)
        assert self.w.running(file.container_id) and self.w.role(file.container_id) == "listener"
        assert key not in self.w.files
        self.w.call("write", lambda: self.w.files.update({key: file}), file)

    def read(self, container_id, path):
        return self.w.call("read", lambda: self.w.files[(container_id, path)], container_id)


class FakeDocker:
    def __init__(self, world):
        self.w = world

    def fast_lane_containers(self):
        return self.w.call("fast_lane_containers", lambda: 0)

    def capacity(self):
        proxy = {"Id": self.w.ownership["proxy_container_id"], "HostConfig": {
            "NanoCpus": 500_000_000, "Memory": 256 * 1024**2}}
        return self.w.call("capacity", lambda: {
            "containers": [proxy], "cpus": 12, "memory": 40 * 1024**3,
            "host_cpu_percent": 10, "free_memory": 30 * 1024**3})

    def image_id(self, image_id):
        return self.w.call("image_id", lambda: image_id)

    def inspect_network(self, network_id):
        own = self.w.ownership
        members = {own["proxy_container_id"]: {}}
        for container_id in self.w.containers:
            role = self.w.role(container_id)
            if own[role + "_network_id"] == network_id:
                members[container_id] = {}
        return self.w.call("inspect_network", lambda: {
            "Id": network_id, "Driver": "bridge",
            "Internal": network_id != own["egress_network_id"], "EnableIPv6": False,
            "Containers": members,
            "Labels": {supervisor.OWNER_LABEL: own["generation"]}}, network_id)

    def inspect_container(self, container_id):
        return self.w.call("inspect_container", lambda: self._row(container_id), container_id)

    def _row(self, container_id):
        own = self.w.ownership
        if container_id == own["proxy_container_id"]:
            return {"Id": container_id, "Image": gates.PROXY_IMAGE, "NetworkSettings": {
                "Networks": {key: {"NetworkID": own[key],
                                   "Aliases": [supervisor.PROXY_ALIAS]} for key in (
                    "listener_network_id", "executor_network_id", "egress_network_id")}}}
        role = self.w.role(container_id)
        command, cpu, memory = supervisor.ROLES[role]
        return {
            "Id": container_id, "Image": fixtures.RUNNER,
            "Name": "/" + self.w.containers[container_id], "Mounts": [],
            "Config": {"User": "1001:1001", "Entrypoint": list(supervisor.ENTRYPOINT),
                       "Cmd": [command], "OpenStdin": True, "Env": ["PATH=/usr/bin"],
                       "Labels": dict(self.w.labels[container_id])},
            "NetworkSettings": {"Networks": {"a": {"NetworkID": own[role + "_network_id"]}}},
            "HostConfig": {
                "Privileged": False, "CapDrop": ["ALL"], "CapAdd": None,
                "SecurityOpt": ["no-new-privileges:true"], "NanoCpus": cpu, "Memory": memory,
                "MemorySwap": memory, "PidsLimit": 512, "RestartPolicy": {"Name": "no"},
                "IpcMode": "private"}}

    def create_container(self, *, role, name, image_id, network_id, labels):
        def create():
            ident = fake("container-" + name)
            self.w.containers[ident] = name
            self.w.labels[ident] = labels
            return ident
        assert network_id == self.w.ownership[role + "_network_id"]
        return self.w.call("create_container", create, role)

    def find_container_candidates(self, *, name, labels):
        def find():
            return [ident for ident, actual in self.w.containers.items()
                    if actual == name and self.w.labels[ident] == labels]
        return self.w.call("find_container_candidates", find, name, labels)

    def start_listener(self, container_id, stdin):
        def start():
            self.w.jit_targets.append((self.w.role(container_id), stdin.reveal()))
            self.w.started[container_id] = self.w.clock.now()
        self.w.call("start_listener", start, container_id)

    def start_executor(self, container_id, stdin):
        def start():
            self.w.requests[container_id] = stdin
            self.w.started[container_id] = self.w.clock.now()
        self.w.call("start_executor", start, container_id)

    def container_state(self, container_id):
        code = self.w.test_exit and int(self.w.role(container_id) == "executor")
        return self.w.call("container_state", lambda: {
            "Id": container_id, "Running": self.w.running(container_id), "ExitCode": code,
            "OOMKilled": False}, container_id)

    def observe_checkout(self, container_id):
        assert self.w.role(container_id) == "executor" and not self.w.running(container_id)
        return self.w.call("observe_checkout", lambda: {
            "container_id": container_id, "head_sha": fixtures.APP,
            "source_tree": fake("source", 40), "clean": True,
            "observed_at": "2030-01-01T00:15:00Z"}, container_id)

    def copy_file(self, container_id, path, max_bytes):
        assert not self.w.running(container_id)
        slot = self.w.slot(container_id)
        if path == supervisor.RUNTIME_REPORT_PATH:
            return self.w.call("runtime_report", lambda: self.w.report_bytes(slot), path)
        if path == job_receipt.CONTAINER_PATH:
            assert self.w.role(container_id) == "listener"
            return self.w.call("copy_receipt", lambda: self.w.receipt_bytes(slot), path)
        prefix = f"/work/{fake('generation', 32)}/source/"
        return self.w.call("copy_output", lambda: self.w.outputs()[path.removeprefix(prefix)],
                           path)

    def saved_log_sha256(self, container_id):
        return self.w.call("saved_log_sha256", lambda: fake("log-" + container_id),
                           container_id)

    def remove_container(self, container_id):
        def remove():
            self.w.removed.append(container_id)
            self.w.containers.pop(container_id)
        if container_id in self.w.containers and self.w.running(container_id):
            self.w.removed_running.append(container_id)
        self.w.call("remove_container", remove, container_id)

    def container_exists(self, container_id):
        return self.w.call("container_exists", lambda: container_id in self.w.containers,
                           container_id)


class FakeGitHub:
    def __init__(self, world):
        self.w = world

    def main_sha(self):
        return self.w.call("main_sha", lambda: fixtures.MAIN)

    def fast_lane_runners(self):
        return self.w.call("fast_lane_runners", lambda: 0)

    def pilot_runners(self):
        return self.w.call("pilot_runners", lambda: len(self.w.runners))

    def run(self, run_id):
        repo = {**self.w.values["run"]["repository"], "id": REPOSITORY_ID}
        return self.w.call("run", lambda: {
            **self.w.values["run"], "repository": repo, "head_repository": repo})

    def file_at(self, path, ref):
        return self.w.call("file_at", lambda: fixtures.WORKFLOW)

    def generate_jitconfig(self, *, name, runner_group_id, labels):
        def generate():
            ident = 30 + int(name[-1])
            self.w.runners[ident] = {
                "id": ident, "name": name, "runner_group_id": runner_group_id,
                "labels": [{"name": label} for label in labels]}
            return ident, supervisor.Secret(JIT)
        return self.w.call("generate_jitconfig", generate, name)

    def runners_named(self, name):
        return self.w.call("runners_named", lambda: [row for row in self.w.runners.values()
                                                      if row["name"] == name], name)

    def runner(self, runner_id):
        return self.w.call("runner", lambda: dict(self.w.runners[runner_id]), runner_id)

    def jobs(self, run_id, run_attempt):
        def jobs():
            listeners = {self.w.slot(i): i for i in self.w.started
                         if i in self.w.containers and self.w.role(i) == "listener"}
            if len(listeners) < 2:
                return []
            done = {slot: not self.w.running(i) for slot, i in listeners.items()}
            failed = "failure" if self.w.test_exit else "success"
            return [{
                "id": 20 + slot, "run_id": 10, "run_attempt": 1, "head_sha": fixtures.MAIN,
                "status": "completed" if done[slot] else "in_progress",
                "conclusion": failed if done[slot] else None,
                "name": f"B1 qualification / shard {gates.SHARDS[slot]}",
                "runner_id": 30 + slot, "runner_name": self.w.runners[30 + slot]["name"],
                "runner_group_id": 1, "labels": sorted(gates.slot_labels(slot))}
                for slot in gates.SHARDS]
        return self.w.call("jobs", jobs)

    def artifacts(self, run_id, name):
        data = self.w.archive(list(gates.SHARDS.values()).index(int(name[-1])))
        return self.w.call("artifacts", lambda: {
            "total_count": 1, "artifacts": [artifact_record(name, data)]}, name)

    def download_artifact(self, artifact_id, max_bytes):
        assert max_bytes == 32768
        shard = artifact_id - 500
        return self.w.call("download_artifact", lambda: self.w.archive(
            list(gates.SHARDS.values()).index(shard)), artifact_id)

    def job_log_sha256(self, job_id):
        return self.w.call("job_log_sha256", lambda: fake(f"joblog-{job_id}"), job_id)

    def delete_runner(self, runner_id):
        self.w.call("delete_runner", lambda: self.w.runners.pop(runner_id), runner_id)

    def runner_status(self, runner_id):
        return self.w.call("runner_status", lambda: 200 if runner_id in self.w.runners else 404,
                           runner_id)


class Harness:
    def __init__(self, tmp_path, **config_changes):
        values = fixtures.bundle(tmp_path)
        config = {"schema_version": 1, "kind": supervisor.CONFIG,
                  "adapter_sha256": supervisor.adapter_sha256(),
                  "binding_sha256": core.receipt_digest(values["binding"]),
                  "teardown_margin_seconds": 300, "poll_seconds": 30,
                  "credential_boundary_review_sha256": fake("review"), **config_changes}
        raw = {key: json.dumps(values[key]).encode()
               for key in ("binding", "ownership", "release", "input_receipt")}
        self.documents = supervisor.Documents(
            **raw, binding_approval=values["binding_approval"],
            ownership_approval=values["ownership_approval"],
            release_approval=values["release_approval"],
            config=json.dumps(config).encode(), config_approval=fixtures.approve(config),
            input_result=values["input_result"])
        self.consumed = tmp_path
        self.world = World(values)
        self.journal = FakeJournal()
        self.window_approval_receipt = {
            "schema_version": 1, "kind": supervisor.WINDOW_APPROVAL,
            "owner": "Dylan", "head_sha": fixtures.MAIN, "run_id": 10,
            "issued_at": "2030-01-01T00:00:00Z", "expires_at": "2030-01-01T00:30:00Z",
            "documents_sha256": supervisor.documents_sha256(self.documents),
            "source_sha256": supervisor.adapter_sha256(),
        }
        self.window_approval = fixtures.approve(self.window_approval_receipt)
        self.factory_calls = []
        self.window_loader = FakeApprovalLoader(
            json.dumps(self.window_approval_receipt).encode(), self.window_approval)

    def run(self):
        def factory(_auth_config, _journal_path):
            self.factory_calls.append(True)
            return (FakeDocker(self.world), FakeWriter(self.world), FakeGitHub(self.world),
                    self.journal, self.world.clock)
        return self.run_entry(self.window_loader, factory=factory)

    def run_entry(self, loader, *, factory=None):
        return entrypoint._run_approved_window(
            documents=self.documents, run_id=10, approval_loader=loader,
            consumed_directory=self.consumed,
            auth_config=Path("unused"), journal_path=Path("unused-journal"),
            adapter_factory=factory, head_provider=lambda: fixtures.MAIN,
            clock=self.world.clock, elevated_check=lambda: True)


@pytest.fixture
def harness(tmp_path):
    return Harness(tmp_path)


def assert_quarantined_and_removed(harness, result):
    assert result["status"] == "QUARANTINED" and result["problems"]
    assert not result["residue"]
    assert not harness.world.containers and not harness.world.runners
    assert harness.journal.open


def lid(slot):
    return fake("container-" + gates.runner_name(fake("generation", 32), slot))


def eid(slot):
    return fake("container-" + gates.executor_name(fake("generation", 32), slot))


ADMISSION_KEYS = {
    "schema_version", "kind", "repository", "workflow_path", "workflow_head_sha",
    "workflow_blob_sha", "run_id", "run_attempt", "job_id", "generation", "slot", "shard",
    "runner_name", "requested_sha", "source_ref", "source_tree", "release_sha256",
    "binding_sha256", "stop_at"}
RESULT_KEYS = {
    "schema_version", "kind", "generation", "slot", "shard", "run_id", "run_attempt",
    "job_id", "requested_sha", "source_tree", "release_sha256", "binding_sha256",
    "executor_container_id", "executor_exit", "status", "test_exit",
    "admission_sha256", "executor_image_id", "executor_network_id", "oom_killed",
    "runtime_report_sha256", "outcomes_sha256"}


def record(world, slot, path):
    return json.loads(world.files[(lid(slot), path)].content)


def test_full_sequence_completes_without_claiming_proof(harness):
    result = harness.run()
    world = harness.world
    assert result["status"] == "COMPLETED_UNPROVEN", result["problems"]
    assert result["live_proof"] == "NOT_ESTABLISHED"
    assert harness.factory_calls == [True]
    assert result["cleanup"]["removed"][0]["executor_container_id"] == eid(0)
    assert sorted(world.removed) == sorted([lid(0), lid(1), eid(0), eid(1)])
    assert not world.containers and not world.runners and not harness.journal.open
    assert len(list(harness.consumed.glob("*.consumed"))) == 1
    assert world.jit_targets == [("listener", JIT)] * 2
    assert JIT.encode() not in b"".join(world.requests.values())
    assert JIT not in json.dumps(result) + json.dumps(harness.journal.events)
    names = [event["event"] for event in harness.journal.events]
    assert names.index("create-intent") < names.index("created")


@pytest.mark.parametrize("changes", [
    {"kind": "other"}, {"schema_version": True}, {"owner": ""},
    {"head_sha": fixtures.APP}, {"run_id": 11},
    {"issued_at": "2030-01-01T00:06:00Z"},
    {"issued_at": "not-a-time"}, {"expires_at": "2030-01-01T00:05:00Z"},
    {"expires_at": "2029-12-31T23:59:59Z"},
    {"expires_at": "2030-01-01T00:31:00Z"},
    {"documents_sha256": "0" * 64}, {"source_sha256": "0" * 64},
])
def test_invalid_window_approval_refuses_before_adapter_construction(harness, changes):
    receipt = {**harness.window_approval_receipt, **changes}
    loader = FakeApprovalLoader(json.dumps(receipt).encode(), fixtures.approve(receipt))
    with pytest.raises(Refused):
        harness.run_entry(loader, factory=lambda *_: pytest.fail(
            "adapter construction crossed approval gate"))
    assert not harness.world.calls and not harness.factory_calls


@pytest.mark.parametrize("mutation", ["missing-field", "extra-field"])
def test_window_approval_schema_refuses_before_adapter_construction(harness, mutation):
    receipt = dict(harness.window_approval_receipt)
    if mutation == "missing-field":
        del receipt["owner"]
    else:
        receipt["extra"] = "refuse"
    with pytest.raises(Refused):
        harness.run_entry(FakeApprovalLoader(json.dumps(receipt).encode(),
                                             fixtures.approve(receipt)),
                          factory=lambda *_: pytest.fail("adapter construction crossed gate"))
    assert not harness.world.calls and not harness.factory_calls


def test_missing_or_unapproved_window_receipt_refuses_before_adapter_construction(harness):
    for loader in (None, FakeApprovalLoader(b"", harness.window_approval),
                   FakeApprovalLoader(json.dumps(harness.window_approval_receipt).encode(),
                                      core.Approval(supervisor.WINDOW_APPROVAL, "0" * 64))):
        with pytest.raises(Refused):
            harness.run_entry(loader, factory=lambda *_: pytest.fail(
                "adapter construction crossed gate"))
    assert not harness.world.calls and not harness.factory_calls


def test_supervisor_rechecks_elevation_before_consuming_or_constructing_adapters(harness):
    class ForbiddenLoader:
        def consume(self, **_kwargs):
            pytest.fail("approval consumption crossed elevation gate")

    with pytest.raises(Refused, match="elevated administrator"):
        supervisor.run_window(
            harness.documents, run_id=10, approval_loader=ForbiddenLoader(),
            current_head=fixtures.MAIN,
            adapter_factory=lambda: pytest.fail("adapter construction crossed gate"),
            clock=harness.world.clock, consumed_directory=harness.consumed,
            elevated_check=lambda: False)
    assert not harness.world.calls


def test_windows_approval_loader_refuses_on_non_windows_without_touching_store():
    loader = entrypoint.WindowsAdminApprovalLoader()
    if __import__("os").name != "nt":
        with pytest.raises(Refused, match="Windows owner approval store"):
            loader.consume(current_head=fixtures.MAIN, run_id=10,
                           documents_sha256="0" * 64, now=START)


def test_production_entrypoint_has_no_loader_elevation_or_factory_parameters():
    assert tuple(inspect.signature(entrypoint.run_approved_window).parameters) == (
        "documents", "run_id")


def test_production_entrypoint_refuses_before_tool_or_adapter_loading_when_not_elevated(harness, monkeypatch):
    monkeypatch.setattr(supervisor, "process_is_elevated", lambda: False)
    with pytest.raises(Refused, match="elevated administrator"):
        entrypoint.run_approved_window(harness.documents, 10)


def test_protected_file_reader_consumes_same_opened_bytes_through_eof(tmp_path):
    path = tmp_path / "snapshot.json"
    path.write_bytes(b'{"approved":true}  ')
    fd = os.open(path, os.O_RDONLY)
    try:
        assert entrypoint._read_bounded(fd, 64) == b'{"approved":true}  '
    finally:
        os.close(fd)
    oversized = tmp_path / "oversized"
    oversized.write_bytes(b"x" * 17)
    fd = os.open(oversized, os.O_RDONLY)
    try:
        with pytest.raises(Refused, match="size refused"):
            entrypoint._read_bounded(fd, 16)
    finally:
        os.close(fd)


def test_self_hashed_forged_approval_cannot_configure_trust_loader(harness):
    forged = dict(harness.window_approval_receipt)
    forged["owner"] = "agent-forge"
    caller_built_approval = fixtures.approve(forged)
    assert caller_built_approval.receipt_sha256 == core.receipt_digest(forged)
    with pytest.raises(Refused, match="store is not configured"):
        harness.run_entry(None, factory=lambda *_: pytest.fail("forged approval ran adapters"))
    with pytest.raises(TypeError):
        entrypoint.run_approved_window(
            documents=harness.documents, approval_receipt=json.dumps(forged).encode(),
            owner_approval=caller_built_approval, run_id=10,
            consumed_directory=harness.consumed, auth_config=Path("unused"),
            journal_path=Path("unused"))
    assert not harness.world.calls


def test_each_slot_gets_its_own_records_request_and_order(harness):
    harness.run()
    world = harness.world
    for slot in gates.SHARDS:
        admission = record(world, slot, supervisor.ADMISSION_PATH)
        assert set(admission) == ADMISSION_KEYS
        assert (admission["slot"], admission["shard"]) == (slot, gates.SHARDS[slot])
        assert admission["stop_at"] == STOP - 300 and admission["stop_at"] - START <= 1800
        request = json.loads(world.requests[eid(slot)])
        assert request == world.report(slot)["request"]
        assert len(world.requests[eid(slot)]) <= 8192
        outcome = record(world, slot, supervisor.RESULT_PATH)
        assert set(outcome) == RESULT_KEYS
        assert outcome["executor_container_id"] == eid(slot)
        raw = world.files[(lid(slot), supervisor.ADMISSION_PATH)].content
        assert outcome["admission_sha256"] == hashlib.sha256(raw).hexdigest()
        assert outcome["executor_image_id"] == fixtures.RUNNER
        assert outcome["executor_network_id"] == world.ownership["executor_network_id"]
        assert outcome["oom_killed"] is False
        assert world.labels[eid(slot)] == supervisor.container_labels(
            fake("generation", 32), "executor", slot)
        assert (outcome["status"], outcome["test_exit"]) == ("EXECUTED_PENDING_COMPARISON", 0)
    calls = world.calls
    first = [calls.index(name) for name in (
        "start_listener", "jobs", "write", "start_executor", "runtime_report",
        "observe_checkout", "copy_output", "copy_receipt")]
    assert first == sorted(first)
    assert not world.removed_running


def test_failed_tests_complete_as_failure_not_pass(harness):
    harness.world.test_exit = 1
    result = harness.run()
    assert result["status"] == "COMPLETED_UNPROVEN", result["problems"]
    assert [job["result"]["status"] for job in result["jobs"]] == ["FAIL_TESTS"] * 2
    assert [job["conclusion"] for job in result["jobs"]] == ["failure"] * 2
    assert sorted(harness.world.removed) == sorted([lid(0), lid(1), eid(0), eid(1)])


def test_second_window_cannot_replay_the_release(harness):
    harness.run()
    before = len(harness.world.mutations())
    with pytest.raises(Refused, match="approval unavailable"):
        harness.run()
    assert harness.window_loader.consumed is True
    assert len(harness.world.mutations()) == before


def test_unresolved_lease_blocks_admission(harness):
    harness.journal.open = True
    with pytest.raises(Refused, match="unresolved"):
        harness.run()
    assert not harness.world.calls


@pytest.mark.parametrize("changes", [
    {"adapter_sha256": "1" * 64}, {"binding_sha256": fake("binding")},
    {"teardown_margin_seconds": 0}, {"teardown_margin_seconds": 901},
    {"poll_seconds": True}, {"kind": "other"},
    {"credential_boundary_review_sha256": None},
    {"credential_boundary_review_sha256": "0" * 64},
])
def test_unreviewed_configuration_touches_nothing(tmp_path, changes):
    harness = Harness(tmp_path, **changes)
    with pytest.raises(Refused):
        harness.run()
    assert not harness.world.calls and not list(tmp_path.iterdir())


@pytest.mark.parametrize(("name", "answer"), [
    ("pilot_runners", 1), ("fast_lane_runners", 1), ("fast_lane_containers", 1),
    ("image_id", "sha256:" + "1" * 64), ("main_sha", fixtures.APP), ("file_at", b"changed"),
    ("inspect_network", {}), ("inspect_container", {}), ("capacity", {}),
])
def test_failed_preflight_neither_burns_the_nonce_nor_mutates(harness, name, answer):
    harness.world.faults[name] = lambda default, *args: answer
    with pytest.raises(Refused):
        harness.run()
    assert not harness.world.mutations()
    assert not list(harness.consumed.iterdir()) and not harness.journal.events


@pytest.mark.parametrize("change", [
    {"cpus": 6}, {"memory": 13 * 1024**3}, {"host_cpu_percent": 70},
    {"free_memory": 11 * 1024**3}, {"containers": []},
])
def test_capacity_counts_all_four_containers_and_the_reserve(harness, change):
    harness.world.faults["capacity"] = lambda default: {**default(), **change}
    with pytest.raises(Refused):
        harness.run()
    assert not harness.world.mutations()


def test_foreign_member_on_an_internal_network_is_refused(harness):
    harness.world.faults["inspect_network"] = lambda default, ident: {
        **default(), "Containers": {fake("stranger"): {}}}
    with pytest.raises(Refused, match="shared network"):
        harness.run()


@pytest.mark.parametrize(("field", "value"), [
    ("Driver", "overlay"), ("Internal", False), ("EnableIPv6", True),
])
def test_owned_network_topology_readback_is_exact(harness, field, value):
    calls = 0
    def alter(default, ident):
        nonlocal calls
        calls += 1
        row = default()
        if calls > 3 and ident == harness.world.ownership["listener_network_id"]:
            row[field] = value
        return row
    harness.world.faults["inspect_network"] = alter
    result = harness.run()
    assert "owned network topology mismatch" in result["problems"]
    assert_quarantined_and_removed(harness, result)


def test_extra_role_attachment_after_creation_quarantines(harness):
    calls = 0
    def alter(default, ident):
        nonlocal calls
        calls += 1
        row = default()
        if calls > 3 and ident == harness.world.ownership["executor_network_id"]:
            row["Containers"][fake("unexpected-role-container")] = {}
        return row
    harness.world.faults["inspect_network"] = alter
    result = harness.run()
    assert "owned network topology mismatch" in result["problems"]
    assert_quarantined_and_removed(harness, result)


@pytest.mark.parametrize("field", ["Image", "network"])
def test_executor_result_uses_stable_host_observed_identity(harness, field):
    calls = {}
    def alter(default, ident):
        row = default()
        if ident in harness.world.containers and harness.world.role(ident) == "executor":
            calls[ident] = calls.get(ident, 0) + 1
            if calls[ident] > 2:
                if field == "Image":
                    row["Image"] = fake("different-image")
                else:
                    row["NetworkSettings"]["Networks"]["a"]["NetworkID"] = fake("other-network")
        return row
    harness.world.faults["inspect_container"] = alter
    result = harness.run()
    assert result["status"] == "QUARANTINED"
    assert any("executor host identity" in problem or "container isolation" in problem
               for problem in result["problems"])
    written = [job["result"] for job in result["jobs"] if job["result"]]
    assert all(item["status"] == "FAIL_SETUP" for item in written)
    assert_quarantined_and_removed(harness, result)


@pytest.mark.parametrize("change", [
    {"runner_group_id": None}, {"runner_group_id": 2}, {"name": "other"}, {"id": 99},
    {"labels": []}, "missing-group",
])
def test_bad_registration_readback_never_starts_anything(harness, change):
    def alter(default, *args):
        row = default()
        if change == "missing-group":
            del row["runner_group_id"]
            return row
        return {**row, **change}
    harness.world.faults["runner"] = alter
    result = harness.run()
    assert not harness.world.started
    assert_quarantined_and_removed(harness, result)


@pytest.mark.parametrize(("role", "section", "key", "value"), [
    ("listener", "HostConfig", "Privileged", True),
    ("listener", "HostConfig", "NanoCpus", 1_900_000_000),
    ("listener", "HostConfig", "Binds", ["/:/host"]),
    ("listener", "Config", "Cmd", ["qualify"]),
    ("executor", "HostConfig", "Memory", 8 * 1024**3),
    ("executor", "HostConfig", "Links", ["listener"]),
    ("executor", "Config", "Env", ["GITHUB_TOKEN=x"]),
    ("executor", "Config", "Env", ["ACTIONS_RUNTIME_TOKEN=x"]),
    ("executor", "Config", "Labels", {}),
    ("executor", "Config", "Cmd", ["listen"]),
    ("executor", "NetworkSettings", "Networks", {"a": {"NetworkID": fake("network")}}),
    ("executor", "NetworkSettings", "Networks", {}),
])
def test_unsafe_container_is_never_started(harness, role, section, key, value):
    def alter(default, ident):
        row = default()
        if ident in harness.world.containers and harness.world.role(ident) == role:
            row[section][key] = value
        return row
    harness.world.faults["inspect_container"] = alter
    result = harness.run()
    assert f"start_{role}" not in harness.world.calls
    assert_quarantined_and_removed(harness, result)


@pytest.mark.parametrize("change", [
    {"name": "B1 qualification / shard 4"}, {"runner_group_id": None},
    {"labels": sorted(gates.LABELS)}, {"head_sha": fixtures.APP},
])
def test_mismatched_job_readback_admits_nothing_for_it(harness, change):
    def alter(default):
        jobs = default()
        return [{**jobs[0], **change}, jobs[1]] if jobs else jobs
    harness.world.faults["jobs"] = alter
    assert_quarantined_and_removed(harness, harness.run())
    assert not harness.world.files and not harness.world.requests


def test_no_executor_without_assignment(harness):
    harness.world.faults["jobs"] = lambda default: []
    result = harness.run()
    assert not harness.world.files and not harness.world.requests
    assert harness.world.clock.now() == STOP - 300
    assert_quarantined_and_removed(harness, result)


@pytest.mark.parametrize("change", [
    {"content": b"{}"}, {"mode": 0o644}, None,
])
def test_admission_readback_mismatch_blocks_the_executor(harness, change):
    def alter(default, *args):
        file = default()
        if change is None:
            return None
        bad = object.__new__(supervisor.RootFile)
        bad.__dict__.update({**file.__dict__, **change})
        return bad
    harness.world.faults["read"] = alter
    result = harness.run()
    assert "admission.json readback mismatch" in result["problems"]
    assert not harness.world.requests
    assert_quarantined_and_removed(harness, result)


@pytest.mark.parametrize(("path", "content", "extra"), [
    ("/etc/passwd", b"x", {}), (supervisor.ADMISSION_PATH, b"", {}),
    (supervisor.ADMISSION_PATH, b"x" * 4097, {}), (supervisor.RESULT_PATH, b"x", {"uid": 1001}),
    (supervisor.RESULT_PATH, b"x", {"mode": 0o644}),
    (supervisor.RESULT_PATH, b"x", {"regular": False}),
])
def test_writer_contract_is_exact(path, content, extra):
    with pytest.raises(Refused):
        supervisor.RootFile(fake("container"), path, content, **extra)


def report_fault(change):
    def alter(default, path):
        value = json.loads(default())
        change(value)
        return json.dumps(value).encode()
    return alter


@pytest.mark.parametrize(("name", "fault"), [
    ("runtime_report", lambda default, path: b"{}"),
    ("runtime_report", report_fault(lambda v: v["request"].update(run_id=9))),
    ("runtime_report", report_fault(lambda v: v.update(outcomes={}))),
    ("runtime_report", report_fault(lambda v: v.update(test_exit=None))),
    ("runtime_report", report_fault(lambda v: v.update(status="FAIL_SETUP"))),
    ("runtime_report", report_fault(lambda v: v.update(app_sha=fixtures.MAIN))),
    ("runtime_report", report_fault(lambda v: v.update(outcomes={"../x": fake("x")}))),
    ("copy_output", lambda default, path: b"changed"),
    ("observe_checkout", lambda default, ident: {**default(), "clean": False}),
])
def test_stale_or_partial_executor_evidence_is_relayed_as_setup_failure(harness, name, fault):
    harness.world.faults[name] = fault
    result = harness.run()
    assert any(item.startswith("executor evidence") for item in result["problems"])
    written = [json.loads(file.content) for (_, path), file in harness.world.files.items()
               if path == supervisor.RESULT_PATH]
    assert written and all(item["status"] == "FAIL_SETUP" and item["test_exit"] is None
                           and item["runtime_report_sha256"] is None for item in written)
    assert result["cleanup"] is None
    assert not harness.world.containers and not harness.world.runners and harness.journal.open


@pytest.mark.parametrize(("name", "answer"), [
    ("artifacts", {}), ("download_artifact", b""), ("copy_receipt", b""),
    ("job_log_sha256", ""), ("saved_log_sha256", ""),
])
def test_missing_listener_evidence_quarantines_but_still_removes(harness, name, answer):
    harness.world.faults[name] = lambda default, *args: answer
    assert_quarantined_and_removed(harness, harness.run())


@pytest.mark.parametrize("name", [
    "start_listener", "start_executor", "jobs", "container_state", "write", "read",
    "runtime_report", "copy_output", "observe_checkout", "copy_receipt",
    "download_artifact",
])
def test_client_timeout_quarantines_and_removes(harness, name):
    harness.world.faults[name] = TimeoutError("body " + JIT)
    result = harness.run()
    assert "TimeoutError" in result["problems"]
    assert JIT not in json.dumps(result)
    assert_quarantined_and_removed(harness, result)


def test_executor_that_never_finishes_is_removed_before_the_stop(harness):
    harness.world.job_seconds = 10_000
    result = harness.run()
    assert "work deadline reached" in result["problems"]
    assert harness.world.clock.now() == STOP - 300
    assert len(harness.world.removed_running) == 4
    assert sorted(harness.world.removed) == sorted([lid(0), lid(1), eid(0), eid(1)])
    assert_quarantined_and_removed(harness, result)


def test_job_that_completes_without_a_host_result_quarantines(harness):
    def early(default):
        return [{**job, "status": "completed", "conclusion": "success"} for job in default()]
    harness.world.faults["jobs"] = early
    result = harness.run()
    assert "job completed without a host result" in result["problems"]
    assert_quarantined_and_removed(harness, result)


def test_listener_that_stops_without_a_job_is_not_waited_out(harness):
    harness.world.faults["jobs"] = lambda default: []
    harness.world.faults["container_state"] = lambda default, ident: {
        **default(), "Running": False}
    result = harness.run()
    assert "listener stopped before its job completed" in result["problems"]
    assert harness.world.clock.now() == START + supervisor.STOPPED_GRACE_SECONDS
    assert_quarantined_and_removed(harness, result)


def test_slow_creation_stops_before_registration(harness):
    def slow(default, role):
        harness.world.clock.time = STOP - 300
        return default()
    harness.world.faults["create_container"] = slow
    result = harness.run()
    assert "generate_jitconfig" not in harness.world.calls
    assert_quarantined_and_removed(harness, result)


def test_cleanup_past_the_absolute_stop_is_not_reported_complete(harness):
    def slow(default, container_id):
        harness.world.clock.time = STOP + 1
        return default()
    harness.world.faults["remove_container"] = slow
    result = harness.run()
    assert "teardown finished after the absolute stop" in result["problems"]
    assert_quarantined_and_removed(harness, result)


@pytest.mark.parametrize(("name", "kinds"), [
    ("remove_container", ["executor", "listener"]),
    ("container_exists", ["executor", "listener"]), ("runner_status", ["runner"]),
])
def test_unproven_removal_leaves_exact_residue(harness, name, kinds):
    harness.world.faults[name] = OSError("response body with " + JIT)
    result = harness.run()
    assert result["status"] == "QUARANTINED" and result["cleanup"] is None
    assert [item["kind"] for item in result["residue"]] == kinds * 2
    assert all(item["id"] for item in result["residue"])
    assert JIT not in json.dumps(result) + json.dumps(harness.journal.events)
    assert harness.journal.open


def test_already_removed_ephemeral_runner_is_accepted_on_readback(harness):
    def gone(default, runner_id):
        default()
        raise LookupError("404")
    harness.world.faults["delete_runner"] = gone
    assert harness.run()["status"] == "COMPLETED_UNPROVEN"


@pytest.mark.parametrize(("method", "role"), [
    ("create_container", "listener"), ("create_container", "executor"),
])
def test_lost_container_create_response_is_reconciled_by_exact_run_identity(
        harness, method, role):
    def lost(default, argument):
        value = default()
        if role == argument:
            raise TimeoutError
        return value
    harness.world.faults[method] = lost
    result = harness.run()
    assert result["status"] == "COMPLETED_UNPROVEN", result["problems"]
    assert sorted(harness.world.removed) == sorted([lid(0), lid(1), eid(0), eid(1)])
    assert "find_container_candidates" in harness.world.calls


def test_lost_jit_response_reconciles_runner_id_but_quarantines_without_secret(harness):
    def lost(default, name):
        default()
        raise TimeoutError
    harness.world.faults["generate_jitconfig"] = lost
    result = harness.run()
    assert result["status"] == "QUARANTINED"
    assert "runners_named" in harness.world.calls
    assert not harness.world.runners
    assert harness.world.removed == [lid(0)]
    assert not harness.world.started


def test_unresolved_lost_container_response_quarantines_with_unknown_id(harness):
    def lost(default, role):
        default()
        raise TimeoutError
    harness.world.faults["create_container"] = lost
    harness.world.faults["find_container_candidates"] = []
    result = harness.run()
    assert result["status"] == "QUARANTINED"
    assert [(item["kind"], item["id"]) for item in result["residue"]] == [("listener", None)]
    assert len(harness.world.containers) == 1


def test_interrupt_cleans_up_then_propagates(harness):
    harness.world.faults["jobs"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        harness.run()
    assert not harness.world.containers and not harness.world.runners
    assert harness.journal.open


def test_shared_pair_is_never_removed(harness):
    harness.run()
    assert harness.world.ownership["proxy_container_id"] not in harness.world.removed


def test_oom_executor_is_reported_as_setup_failure(harness):
    def alter(default, ident):
        state = default()
        if harness.world.role(ident) == "executor" and not state["Running"]:
            return {**state, "OOMKilled": True}
        return state
    harness.world.faults["container_state"] = alter
    result = harness.run()
    written = [job["result"] for job in result["jobs"] if job["result"]]
    assert written and all(item["status"] == "FAIL_SETUP" and item["oom_killed"] is True
                           for item in written)
    assert result["status"] == "QUARANTINED" and not harness.world.containers


@pytest.mark.parametrize("change", ["Labels", "Aliases"])
def test_network_label_and_proxy_alias_are_required(harness, change):
    def network(default, ident):
        return {**default(), "Labels": {}}

    def proxy(default, ident):
        row = default()
        for item in row["NetworkSettings"]["Networks"].values():
            item["Aliases"] = []
        return row
    name, fault = (("inspect_network", network) if change == "Labels"
                   else ("inspect_container", proxy))
    harness.world.faults[name] = fault
    with pytest.raises(Refused):
        harness.run()
    assert not harness.world.mutations()
