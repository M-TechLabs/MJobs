"""Fake clients only. Nothing here is evidence that any B1 gate has passed."""
from __future__ import annotations

import hashlib
import io
import json
import zipfile

import pytest

from tests.unit import test_local_runner_pilot_gates as fixtures
from tools.local_runner import activation_receipts as core
from tools.local_runner import pilot_gates as gates
from tools.local_runner import pilot_job_receipt as job_receipt
from tools.local_runner import pilot_supervisor as supervisor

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
    """Both fake clients. faults maps a method name to a replacement or exception."""

    def __init__(self, values):
        self.values = values
        self.clock = FakeClock()
        self.ownership = values["ownership"]
        self.containers, self.runners, self.started = {}, {}, []
        self.admissions, self.removed_running = {}, []
        self.calls, self.faults = [], {}
        self.job_seconds = 600
        self.lease_release = core.receipt_digest(values["release"])
        self.lease_binding = core.receipt_digest(values["binding"])

    def running(self, container_id):
        for ident, _, at in self.started:
            if ident == container_id:
                return self.clock.now() - at < self.job_seconds
        return False

    def outcomes(self):
        return {"outputs/ci/synthetic.xml": fake("junit")}

    def report_bytes(self, slot):
        return json.dumps({
            "app_sha": fixtures.APP, "source_tree": fake("source", 40),
            "outcomes": self.outcomes(),
            "request": {"source_sha": fixtures.APP, "source_ref": "refs/heads/main",
                        "shard": gates.SHARDS[slot]}}).encode()

    def receipt(self, slot, **changes):
        return {
            "schema_version": 1, "kind": job_receipt.KIND,
            "status": "EXECUTED_PENDING_COMPARISON", "reason": None,
            "generation": fake("generation", 32), "slot": slot, "shard": gates.SHARDS[slot],
            "run_id": 10, "run_attempt": 1, "job_id": 20 + slot,
            "workflow_head_sha": fixtures.MAIN,
            "workflow_blob_sha": gates.git_blob_sha(fixtures.WORKFLOW),
            "requested_sha": fixtures.APP, "source_tree": fake("source", 40),
            "release_sha256": self.lease_release, "binding_sha256": self.lease_binding,
            "test_exit": 0,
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
            "create_runner", "start_runner", "remove_container", "generate_jitconfig",
            "delete_runner")]


class FakeDocker:
    def __init__(self, world):
        self.w = world

    def fast_lane_containers(self):
        return self.w.call("fast_lane_containers", lambda: 0)

    def image_id(self, image_id):
        return self.w.call("image_id", lambda: image_id)

    def inspect_network(self, network_id):
        internal = network_id == self.w.ownership["network_id"]
        return self.w.call("inspect_network", lambda: {
            "Id": network_id, "Driver": "bridge", "Internal": internal, "EnableIPv6": False},
            network_id)

    def inspect_container(self, container_id):
        return self.w.call("inspect_container", lambda: self._row(container_id), container_id)

    def _row(self, container_id):
        own = self.w.ownership
        if container_id == own["proxy_container_id"]:
            return {"Id": container_id, "Image": gates.PROXY_IMAGE, "NetworkSettings": {
                "Networks": {"a": {"NetworkID": own["network_id"]},
                             "b": {"NetworkID": own["egress_network_id"]}}}}
        name = self.w.containers[container_id]
        return {
            "Id": container_id, "Image": fixtures.RUNNER, "Name": "/" + name, "Mounts": [],
            "Config": {"User": "1001:1001", "Entrypoint": list(supervisor.ENTRYPOINT),
                       "Cmd": ["listen"], "OpenStdin": True},
            "NetworkSettings": {"Networks": {"a": {"NetworkID": own["network_id"]}}},
            "HostConfig": {
                "Privileged": False, "CapDrop": ["ALL"], "CapAdd": None,
                "SecurityOpt": ["no-new-privileges:true"], "NanoCpus": supervisor.CPU,
                "Memory": supervisor.MEMORY, "MemorySwap": supervisor.MEMORY, "PidsLimit": 512,
                "RestartPolicy": {"Name": "no"}, "IpcMode": "private"}}

    def create_runner(self, *, name, image_id, network_id, generation):
        def create():
            ident = fake("container-" + name)
            self.w.containers[ident] = name
            return ident
        return self.w.call("create_runner", create, name)

    def start_runner(self, container_id, stdin):
        self.w.call("start_runner", lambda: self.w.started.append(
            (container_id, stdin.reveal(), self.w.clock.now())), container_id)

    def container_state(self, container_id):
        return self.w.call("container_state", lambda: {
            "Id": container_id, "Running": self.w.running(container_id), "ExitCode": 0,
            "OOMKilled": False}, container_id)

    def write_admission(self, container_id, path, content):
        assert path == supervisor.ADMISSION_PATH and self.w.running(container_id)
        self.w.call("write_admission", lambda: self.w.admissions.setdefault(
            container_id, content), container_id)

    def read_admission(self, container_id, path):
        return self.w.call("read_admission", lambda: {
            "content": self.w.admissions[container_id], "uid": 0, "gid": 0, "mode": 0o444,
            "regular": True}, container_id)

    def _slot(self, container_id):
        return int(self.w.containers[container_id][-1])

    def observe_checkout(self, container_id):
        return self.w.call("observe_checkout", lambda: {
            "container_id": container_id, "head_sha": fixtures.APP,
            "source_tree": fake("source", 40), "clean": True,
            "observed_at": "2030-01-01T00:15:00Z"}, container_id)

    def runtime_report(self, container_id):
        return self.w.call("runtime_report", lambda: self.w.report_bytes(
            self._slot(container_id)), container_id)

    def copy_file(self, container_id, path, max_bytes):
        assert (path, max_bytes) == (job_receipt.CONTAINER_PATH, 16384)
        return self.w.call("copy_file", lambda: self.w.receipt_bytes(
            self._slot(container_id)), container_id)

    def saved_log_sha256(self, container_id):
        return self.w.call("saved_log_sha256", lambda: fake("log-" + container_id),
                           container_id)

    def remove_container(self, container_id):
        if self.w.running(container_id):
            self.w.removed_running.append(container_id)
        self.w.call("remove_container", lambda: self.w.containers.pop(container_id),
                    container_id)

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

    def runner(self, runner_id):
        return self.w.call("runner", lambda: dict(self.w.runners[runner_id]), runner_id)

    def jobs(self, run_id, run_attempt):
        def jobs():
            if len(self.w.started) < 2:
                return []
            done = self.w.clock.now() - self.w.started[0][2] >= self.w.job_seconds
            return [{
                "id": 20 + slot, "run_id": 10, "run_attempt": 1, "head_sha": fixtures.MAIN,
                "status": "completed" if done else "in_progress",
                "conclusion": "success" if done else None,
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

    def run(self):
        return supervisor.run_window(
            self.documents, run_id=10, docker=FakeDocker(self.world),
            github=FakeGitHub(self.world), journal=self.journal, clock=self.world.clock,
            consumed_directory=self.consumed)


@pytest.fixture
def harness(tmp_path):
    return Harness(tmp_path)


def assert_quarantined_and_removed(harness, result):
    assert result["status"] == "QUARANTINED" and result["problems"]
    assert not result["residue"]
    assert not harness.world.containers and not harness.world.runners
    assert harness.journal.open


def test_full_sequence_completes_without_claiming_proof(harness):
    result = harness.run()
    world = harness.world
    assert result["status"] == "COMPLETED_UNPROVEN", result["problems"]
    assert result["live_proof"] == "NOT_ESTABLISHED"
    assert [item["slot"] for item in result["cleanup"]["removed"]] == [0, 1]
    assert [job["attribution"]["shard"] for job in result["jobs"]] == [5, 4]
    assert [job["checkout"]["app_sha"] for job in result["jobs"]] == [fixtures.APP] * 2
    assert result["lease"]["workflow_head_sha"] == fixtures.MAIN != fixtures.APP
    assert not world.containers and not world.runners and not harness.journal.open
    assert len(list(harness.consumed.glob("*.consumed"))) == 1
    assert JIT not in json.dumps(result) + json.dumps(harness.journal.events)
    assert JIT not in repr(supervisor.Secret(JIT))
    names = [event["event"] for event in harness.journal.events]
    assert names.index("create-intent") < names.index("created")
    assert names.index("register-intent") < names.index("registered")


def test_second_window_cannot_replay_the_release(harness):
    harness.run()
    before = len(harness.world.mutations())
    with pytest.raises(Refused, match="already consumed"):
        harness.run()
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
    ("inspect_network", {}), ("inspect_container", {}),
])
def test_failed_preflight_neither_burns_the_nonce_nor_mutates(harness, name, answer):
    harness.world.faults[name] = lambda default, *args: answer
    with pytest.raises(Refused):
        harness.run()
    assert not harness.world.mutations()
    assert not list(harness.consumed.iterdir()) and not harness.journal.events


@pytest.mark.parametrize("change", [
    {"runner_group_id": None}, {"runner_group_id": 2}, {"name": "other"}, {"id": 99},
    {"labels": []}, "missing-group",
])
def test_bad_registration_readback_never_starts_a_runner(harness, change):
    def alter(default, *args):
        row = default()
        if change == "missing-group":
            del row["runner_group_id"]
            return row
        return {**row, **change}
    harness.world.faults["runner"] = alter
    result = harness.run()
    assert "start_runner" not in harness.world.calls
    assert_quarantined_and_removed(harness, result)


@pytest.mark.parametrize("key", ["Privileged", "PidsLimit", "Binds"])
def test_unsafe_container_is_removed_before_registration(harness, key):
    def alter(default, container_id):
        row = default()
        if "HostConfig" in row:
            row["HostConfig"][key] = {"Privileged": True, "PidsLimit": 0,
                                      "Binds": ["/:/host"]}[key]
        return row
    harness.world.faults["inspect_container"] = alter
    result = harness.run()
    assert "generate_jitconfig" not in harness.world.calls
    assert_quarantined_and_removed(harness, result)


@pytest.mark.parametrize("change", [
    {"name": "B1 qualification / shard 4"}, {"runner_group_id": None},
    {"labels": sorted(gates.LABELS)}, {"head_sha": fixtures.APP},
])
def test_mismatched_job_readback_quarantines(harness, change):
    def alter(default):
        jobs = default()
        return [{**jobs[0], **change}, jobs[1]] if jobs else jobs
    harness.world.faults["jobs"] = alter
    assert_quarantined_and_removed(harness, harness.run())


@pytest.mark.parametrize(("name", "answer"), [
    ("observe_checkout", None), ("runtime_report", b"{}"), ("artifacts", {}),
    ("download_artifact", b""), ("copy_file", b""),
    ("job_log_sha256", ""), ("saved_log_sha256", ""),
])
def test_missing_evidence_quarantines_but_still_removes(harness, name, answer):
    harness.world.faults[name] = lambda default, *args: answer
    assert_quarantined_and_removed(harness, harness.run())


def test_jobs_not_finished_by_the_work_deadline_are_torn_down_in_time(harness):
    harness.world.job_seconds = 10_000
    result = harness.run()
    assert "work deadline reached" in result["problems"]
    assert harness.world.clock.now() == STOP - 300
    assert_quarantined_and_removed(harness, result)


def test_slow_creation_stops_before_registration(harness):
    def slow(default, name):
        harness.world.clock.time = STOP - 300
        return default()
    harness.world.faults["create_runner"] = slow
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


@pytest.mark.parametrize(("name", "kind"), [
    ("remove_container", "container"), ("container_exists", "container"),
    ("runner_status", "runner"),
])
def test_unproven_removal_leaves_exact_residue(harness, name, kind):
    harness.world.faults[name] = OSError("response body with " + JIT)
    result = harness.run()
    assert result["status"] == "QUARANTINED" and result["cleanup"] is None
    assert [item["kind"] for item in result["residue"]] == [kind] * 2
    assert all(item["id"] for item in result["residue"])
    assert JIT not in json.dumps(result) + json.dumps(harness.journal.events)
    assert harness.journal.open


def test_already_removed_ephemeral_runner_is_accepted_on_readback(harness):
    def gone(default, runner_id):
        default()
        raise LookupError("404")
    harness.world.faults["delete_runner"] = gone
    assert harness.run()["status"] == "COMPLETED_UNPROVEN"


@pytest.mark.parametrize(("name", "kind"), [
    ("create_runner", "container"), ("generate_jitconfig", "runner"),
])
def test_lost_mutation_response_is_residue_and_never_removed_by_name(harness, name, kind):
    def lost(default, *args):
        default()
        raise TimeoutError
    harness.world.faults[name] = lost
    result = harness.run()
    assert result["status"] == "QUARANTINED"
    assert result["residue"] == [{"slot": 0, "kind": kind, "id": None,
                                  "name": gates.runner_name(fake("generation", 32), 0)}]
    # The unknown resource is left for the operator.
    assert len(harness.world.containers if kind == "container" else harness.world.runners) == 1


def test_interrupt_cleans_up_then_propagates(harness):
    harness.world.faults["jobs"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        harness.run()
    assert not harness.world.containers and not harness.world.runners
    assert harness.journal.open


def test_shared_pair_is_never_removed(harness):
    removed = []
    harness.world.faults["remove_container"] = lambda default, ident: (
        removed.append(ident), default())
    harness.run()
    assert len(removed) == 2
    assert harness.world.ownership["proxy_container_id"] not in removed


RECORD_KEYS = {
    "schema_version", "kind", "repository", "workflow_path", "workflow_head_sha",
    "workflow_blob_sha", "run_id", "run_attempt", "job_id", "generation", "slot", "shard",
    "runner_name", "requested_sha", "source_ref", "source_tree", "release_sha256",
    "binding_sha256", "stop_at"}


def test_each_owned_container_gets_only_its_own_admission(harness):
    result = harness.run()
    records = {ident: json.loads(raw) for ident, raw in harness.world.admissions.items()}
    assert len(records) == 2
    for job in result["jobs"]:
        ident = fake("container-" + job["runner_name"])
        record = records[ident]
        assert set(record) == RECORD_KEYS
        assert (record["slot"], record["shard"]) == (job["slot"], job["shard"])
        assert record["job_id"] == job["attribution"]["job_id"]
        assert record["runner_name"] == job["runner_name"]
        assert (record["requested_sha"], record["source_ref"]) == (
            fixtures.APP, "refs/heads/main")
        assert record["workflow_head_sha"] == fixtures.MAIN
        assert record["stop_at"] == STOP - 300 and 0 < record["stop_at"] - START <= 1800
    calls = harness.world.calls
    assert calls.index("start_runner") < calls.index("jobs") < calls.index("write_admission")
    assert calls.index("write_admission") < calls.index("observe_checkout")
    assert not harness.world.removed_running


@pytest.mark.parametrize("change", [
    {"content": b"{}"}, {"uid": 1001}, {"gid": 1001}, {"mode": 0o644}, {"regular": False},
    {"extra": 1},
])
def test_admission_readback_mismatch_quarantines(harness, change):
    harness.world.faults["read_admission"] = lambda default, *args: {**default(), **change}
    result = harness.run()
    assert "admission readback mismatch" in result["problems"]
    assert_quarantined_and_removed(harness, result)
    assert harness.world.removed_running


@pytest.mark.parametrize("name", [
    "start_runner", "jobs", "container_state", "write_admission", "read_admission",
    "observe_checkout", "copy_file", "download_artifact",
])
def test_client_timeout_quarantines_and_removes(harness, name):
    harness.world.faults[name] = TimeoutError("body " + JIT)
    result = harness.run()
    assert "TimeoutError" in result["problems"]
    assert JIT not in json.dumps(result)
    assert_quarantined_and_removed(harness, result)


def test_no_admission_without_an_assigned_job(harness):
    harness.world.faults["jobs"] = lambda default: []
    harness.world.job_seconds = 10_000
    result = harness.run()
    assert "write_admission" not in harness.world.calls
    assert harness.world.clock.now() == STOP - 300
    assert_quarantined_and_removed(harness, result)


def test_container_that_stops_without_a_job_is_not_waited_out(harness):
    harness.world.faults["jobs"] = lambda default: []
    harness.world.job_seconds = 0
    result = harness.run()
    assert "listener stopped before its job completed" in result["problems"]
    assert harness.world.clock.now() == START + supervisor.STOPPED_GRACE_SECONDS
    assert_quarantined_and_removed(harness, result)


def test_job_finished_before_admission_quarantines(harness):
    harness.world.job_seconds = 0
    result = harness.run()
    assert "job completed without an admission record" in result["problems"]
    assert "write_admission" not in harness.world.calls
    assert_quarantined_and_removed(harness, result)


@pytest.mark.parametrize("change", [
    {"ExitCode": 1}, {"ExitCode": None}, {"OOMKilled": True}, {"Id": "other"}, {"Running": None},
])
def test_bad_stopped_state_is_not_inspected(harness, change):
    def alter(default, container_id):
        state = default()
        return state if state["Running"] else {**state, **change}
    harness.world.faults["container_state"] = alter
    result = harness.run()
    assert "observe_checkout" not in harness.world.calls
    assert_quarantined_and_removed(harness, result)


def test_container_still_running_after_its_job_hits_the_deadline(harness):
    harness.world.faults["container_state"] = lambda default, ident: {
        **default(), "Running": True}
    result = harness.run()
    assert "work deadline reached" in result["problems"]
    assert "observe_checkout" not in harness.world.calls
    assert harness.world.clock.now() == STOP - 300
    assert_quarantined_and_removed(harness, result)


def test_image_without_the_listen_command_is_removed_before_registration(harness):
    def alter(default, container_id):
        row = default()
        if "Config" in row:
            row["Config"]["Cmd"] = ["qualify"]
        return row
    harness.world.faults["inspect_container"] = alter
    result = harness.run()
    assert "generate_jitconfig" not in harness.world.calls
    assert_quarantined_and_removed(harness, result)
