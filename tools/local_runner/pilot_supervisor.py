"""Host-side sequence for one manual two-slot B1 pilot window. No live wiring.

The Docker, GitHub, journal and clock callers are interfaces only: this module
has no implementation of them, no entry point and no credential handling. It
refuses to start without a separately approved supervisor configuration that
pins these source bytes. A completed outcome means the callers' answers agreed;
it is not live proof.

Order per window: approved records, readbacks, nonce burn; per slot create,
inspect, register, read back; start each listener with its JIT config on stdin;
attribute each assigned job; write its admission record into that running
container and read it back; wait for the job and then the container to stop;
check the stopped container and artifact; remove by exact ID. No Docker writer
exists: the credential boundary (job, tests and listener share UID 1001) is not
yet reviewed, and the configuration must cite that review.

The release expiry (at most 1800 s after issue) is the absolute stop. Work ends
a teardown margin before it. Cleanup is never skipped, and finishing it after
the stop quarantines the lease. Shared networks and the proxy are only read.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from tools.local_runner import activation_receipts as core
from tools.local_runner import pilot_gates as gates
from tools.local_runner import pilot_job_receipt as job_receipt
from tools.local_runner.activation_receipts import ReceiptRefused

CONFIG = "b1-pilot-supervisor-config"
_CONFIG_KEYS = frozenset({
    "schema_version", "kind", "adapter_sha256", "binding_sha256",
    "teardown_margin_seconds", "poll_seconds", "credential_boundary_review_sha256",
})
ADMISSION_PATH = "/opt/mjobs/b1/admission/admission.json"
ADMISSION_KIND = "b1-pilot-job-admission"
ENTRYPOINT = ["/usr/local/bin/python", "-I", "/opt/mjobs/b1/runtime.py"]
STOPPED_GRACE_SECONDS = 60
_SOURCES = ("activation_receipts.py", "pilot_gates.py", "pilot_job_receipt.py",
            "pilot_supervisor.py")
CPU = 1_900_000_000
MEMORY = 4 * 1024**3


class Secret:
    """JIT configuration. Never journaled, printed or returned."""

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(<redacted>)"


class Docker(Protocol):
    def fast_lane_containers(self) -> int: ...
    def image_id(self, image_id: str) -> str: ...
    def inspect_container(self, container_id: str) -> dict: ...
    def inspect_network(self, network_id: str) -> dict: ...
    def create_runner(self, *, name: str, image_id: str, network_id: str,
                      generation: str) -> str: ...
    def start_runner(self, container_id: str, stdin: Secret) -> None:
        """Start, write stdin once and close it."""
        ...
    def container_state(self, container_id: str) -> dict:
        """Id, Running, ExitCode and OOMKilled from inspect."""
        ...
    def write_admission(self, container_id: str, path: str, content: bytes) -> None:
        """Create once, root:root 0444, in this running container only."""
        ...
    def read_admission(self, container_id: str, path: str) -> dict:
        """content, uid, gid, mode and regular, as the host finds them."""
        ...
    def observe_checkout(self, container_id: str) -> dict:
        """Host inspection of the stopped slot's checkout; never job output.

        The files are job-writable, so this is not independent of the job.
        """
        ...
    def runtime_report(self, container_id: str) -> bytes: ...
    def copy_file(self, container_id: str, path: str, max_bytes: int) -> bytes:
        """Exact bytes of one regular file; refuse links and longer files."""
        ...
    def saved_log_sha256(self, container_id: str) -> str: ...
    def remove_container(self, container_id: str) -> None:
        """Force removal, running or stopped."""
        ...
    def container_exists(self, container_id: str) -> bool: ...


class GitHub(Protocol):
    def main_sha(self) -> str: ...
    def fast_lane_runners(self) -> int: ...
    def pilot_runners(self) -> int: ...
    def run(self, run_id: int) -> dict: ...
    def file_at(self, path: str, ref: str) -> bytes: ...
    def generate_jitconfig(self, *, name: str, runner_group_id: int,
                           labels: list[str]) -> tuple[int, Secret]: ...
    def runner(self, runner_id: int) -> dict: ...
    def jobs(self, run_id: int, run_attempt: int) -> list[dict]: ...
    def artifacts(self, run_id: int, name: str) -> dict:
        """Raw list-run-artifacts response filtered by exact name."""
        ...
    def download_artifact(self, artifact_id: int, max_bytes: int) -> bytes:
        """The ZIP as served, stopping beyond max_bytes. No extraction."""
        ...
    def job_log_sha256(self, job_id: int) -> str: ...
    def delete_runner(self, runner_id: int) -> None: ...
    def runner_status(self, runner_id: int) -> int:
        """HTTP status of a GET by ID."""
        ...


class Journal(Protocol):
    def unresolved(self) -> bool:
        """True while any earlier lease lacks a 'closed' event."""
        ...
    def append(self, event: dict) -> None:
        """Durable before returning."""
        ...


class Clock(Protocol):
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


@dataclass(frozen=True)
class Documents:
    """Receipt bytes and the approvals loaded from the owner's store."""

    binding: bytes
    binding_approval: core.Approval
    ownership: bytes
    ownership_approval: core.Approval
    release: bytes
    release_approval: core.Approval
    config: bytes
    config_approval: core.Approval
    input_receipt: bytes
    input_result: dict


@dataclass
class _Slot:
    spec: dict
    container_id: str | None = None
    runner_id: int | None = None
    pending: set = field(default_factory=set)  # mutations whose result is unknown
    registration: dict | None = None
    attribution: dict | None = None
    checkout: dict | None = None
    conclusion: str | None = None
    admission_sha256: str | None = None
    stopped_since: float | None = None
    exit_code: int | None = None
    artifact_sha256: str | None = None
    job_claims: dict | None = None
    job_log_sha256: str | None = None


def adapter_sha256() -> str:
    digest = hashlib.sha256()
    for name in _SOURCES:
        data = Path(__file__).with_name(name).read_bytes().replace(b"\r\n", b"\n")
        digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def _stamp(now: float) -> str:
    return datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reason(exc: BaseException) -> str:
    # Caller exceptions may carry response bodies, so only their type is kept.
    return str(exc) if isinstance(exc, ReceiptRefused) else type(exc).__name__


def _verify_config(documents: Documents) -> tuple[dict, dict]:
    config = core.load_receipt(documents.config)
    core._approved(config, documents.config_approval, CONFIG, _CONFIG_KEYS)
    binding = core.load_receipt(documents.binding)
    core._refuse(config["adapter_sha256"] != adapter_sha256(),
                 "adapter source differs from reviewed configuration")
    core._refuse(config["binding_sha256"] != core.receipt_digest(binding),
                 "configuration approves a different binding")
    margin, poll = config["teardown_margin_seconds"], config["poll_seconds"]
    core._refuse(type(margin) is not int or not 60 <= margin <= 900
                 or type(poll) is not int or not 1 <= poll <= 30, "configuration bounds refused")
    core._refuse(not gates._final(config["credential_boundary_review_sha256"], 64),
                 "credential boundary review required")
    return config, binding


def _verify_shared(docker: Docker, ownership: dict) -> None:
    for key in ("network_id", "egress_network_id"):
        row = docker.inspect_network(ownership[key])
        core._refuse(row.get("Id") != ownership[key] or row.get("Driver") != "bridge"
                     or row.get("Internal") is not (key == "network_id")
                     or row.get("EnableIPv6") is not False, "shared network readback mismatch")
    proxy = docker.inspect_container(ownership["proxy_container_id"])
    networks = proxy.get("NetworkSettings", {}).get("Networks", {})
    core._refuse(
        proxy.get("Id") != ownership["proxy_container_id"]
        or proxy.get("Image") != gates.PROXY_IMAGE
        or {item.get("NetworkID") for item in networks.values()}
        != {ownership["network_id"], ownership["egress_network_id"]},
        "shared proxy readback mismatch")


def _verify_container(row: dict, *, container_id: str, image_id: str, network_id: str,
                      name: str) -> None:
    host, config = row["HostConfig"], row["Config"]
    networks = row["NetworkSettings"]["Networks"]
    core._refuse(
        row["Id"] != container_id or row["Image"] != image_id or row["Name"] != "/" + name
        or config["User"] != "1001:1001" or host["Privileged"] is not False
        or config["Entrypoint"] != ENTRYPOINT or config["Cmd"] != ["listen"]
        or config["OpenStdin"] is not True
        or host["CapDrop"] != ["ALL"] or bool(host.get("CapAdd"))
        or "no-new-privileges:true" not in host["SecurityOpt"]
        or host["NanoCpus"] != CPU or not host["Memory"] == host["MemorySwap"] == MEMORY
        or host["PidsLimit"] != 512 or host["RestartPolicy"]["Name"] != "no"
        or bool(row["Mounts"]) or any(host.get(key) for key in (
            "Binds", "Tmpfs", "PortBindings", "Devices", "DeviceRequests", "VolumesFrom",
            "ExtraHosts", "PidMode"))
        or host.get("IpcMode") not in ("private", "")
        or len(networks) != 1
        or any(item["NetworkID"] != network_id for item in networks.values()),
        "container isolation mismatch")


def admission_record(lease: dict, registration: dict, attribution: dict,
                     stop_at: int) -> dict:
    """The image's root-owned record, built only from approved and attributed values."""
    return {
        "schema_version": 1, "kind": ADMISSION_KIND, "repository": core.REPOSITORY,
        "workflow_path": gates.WORKFLOW_PATH,
        "workflow_head_sha": lease["workflow_head_sha"],
        "workflow_blob_sha": lease["workflow_blob_sha"], "run_id": lease["run_id"],
        "run_attempt": lease["run_attempt"], "job_id": attribution["job_id"],
        "generation": lease["generation"], "slot": attribution["slot"],
        "shard": attribution["shard"], "runner_name": registration["runner_name"],
        "requested_sha": lease["requested_sha"], "source_ref": lease["source_ref"],
        "source_tree": lease["source_tree"], "release_sha256": lease["release_sha256"],
        "binding_sha256": lease["binding_sha256"], "stop_at": stop_at}


def run_window(documents: Documents, *, run_id: int, docker: Docker, github: GitHub,
               journal: Journal, clock: Clock, consumed_directory: Path) -> dict:
    """Run one window. Refusals before the nonce burn raise and mutate nothing."""
    config, binding = _verify_config(documents)
    ownership = core.load_receipt(documents.ownership)
    release = core.load_receipt(documents.release)
    input_receipt = core.load_receipt(documents.input_receipt)
    core._refuse(journal.unresolved() is not False, "earlier pilot lease is unresolved")
    # Approve every record before using any identity in it for a readback.
    core._approved(binding, documents.binding_approval, gates.BINDING, gates._BINDING_KEYS)
    core._approved(ownership, documents.ownership_approval, gates.OWNERSHIP,
                   gates._OWNERSHIP_KEYS)
    core._refuse(github.pilot_runners() != 0, "pilot runners already registered")
    _verify_shared(docker, ownership)
    image = binding["runner_image_id"]
    core._refuse(docker.image_id(image) != image, "pilot image is not present")
    run = github.run(run_id)
    core._refuse(not isinstance(run, dict) or run.get("id") != run_id, "run readback mismatch")
    content = github.file_at(gates.WORKFLOW_PATH, run.get("head_sha"))
    lease = gates.admit(
        binding=binding, binding_approval=documents.binding_approval,
        ownership=ownership, ownership_approval=documents.ownership_approval,
        release=release, release_approval=documents.release_approval,
        input_receipt=input_receipt, input_result=documents.input_result,
        main_sha=github.main_sha(), run=run, workflow_content=content,
        workflow_ref_sha=run.get("head_sha"), fast_lane_runners=github.fast_lane_runners(),
        fast_lane_containers=docker.fast_lane_containers(),
        consumed_directory=consumed_directory, now=clock.now())
    return _Window(lease, ownership, config, docker, github, journal, clock).execute()


class _Window:
    def __init__(self, lease, ownership, config, docker, github, journal, clock):
        self.lease, self.ownership = lease, ownership
        self.docker, self.github, self.journal, self.clock = docker, github, journal, clock
        self.stop = lease["expires_at"]
        self.work_stop = self.stop - config["teardown_margin_seconds"]
        self.poll = config["poll_seconds"]
        self.slots = [_Slot(spec) for spec in lease["slots"]]
        self.problems: list[str] = []
        self.proxy_log_sha256 = None
        self.repository_id = None
        self.secrets: dict[int, Secret] = {}

    def note(self, event: str, **values) -> None:
        self.journal.append({"event": event, "generation": self.lease["generation"],
                             "at": _stamp(self.clock.now()), **values})

    def in_time(self) -> None:
        core._refuse(not self.clock.now() < self.work_stop, "work deadline reached")

    def execute(self) -> dict:
        interrupted = None
        try:
            self.note("opened", release_sha256=self.lease["release_sha256"], stop=self.stop)
            for slot in self.slots:
                self.register(slot)
            for slot in self.slots:
                self.start(slot)
            self.follow_jobs()
            for slot in self.slots:
                self.await_stopped(slot)
                self.collect(slot)
        except BaseException as exc:  # noqa: BLE001 - cleanup must also follow an interrupt
            self.problems.append(_reason(exc))
            interrupted = None if isinstance(exc, Exception) else exc
        result = self.teardown()
        if interrupted is not None:
            raise interrupted
        return result

    def register(self, slot: _Slot) -> None:
        name, number = slot.spec["runner_name"], slot.spec["slot"]
        network = self.ownership["network_id"]
        self.in_time()
        self.note("create-intent", slot=number, name=name)
        slot.pending.add("container")
        container_id = self.docker.create_runner(
            name=name, image_id=self.lease["runner_image_id"], network_id=network,
            generation=self.lease["generation"])
        core._refuse(not gates._final(container_id, 64), "exact container ID required")
        slot.container_id = container_id
        slot.pending.discard("container")
        self.note("created", slot=number, container_id=container_id)
        _verify_container(self.docker.inspect_container(container_id),
                          container_id=container_id, image_id=self.lease["runner_image_id"],
                          network_id=network, name=name)
        self.in_time()
        self.note("register-intent", slot=number, name=name)
        slot.pending.add("runner")
        runner_id, slot_secret = self.github.generate_jitconfig(
            name=name, runner_group_id=self.lease["runner_group_id"],
            labels=list(slot.spec["labels"]))
        core._refuse(not gates._positive(runner_id), "exact runner ID required")
        slot.runner_id = runner_id
        slot.pending.discard("runner")
        self.note("registered", slot=number, runner_id=runner_id)
        readback = self.github.runner(runner_id)
        core._refuse(not isinstance(readback, dict) or readback.get("id") != runner_id,
                     "registration identity mismatch")
        slot.registration = gates.verify_registration(
            self.lease, slot=number, container_id=container_id, runner=readback,
            now=self.clock.now())
        self.secrets[number] = slot_secret

    def start(self, slot: _Slot) -> None:
        self.in_time()
        self.note("start-intent", slot=slot.spec["slot"])
        self.docker.start_runner(slot.container_id, self.secrets.pop(slot.spec["slot"]))

    def state(self, slot: _Slot) -> dict:
        state = self.docker.container_state(slot.container_id)
        core._refuse(not isinstance(state, dict) or state.get("Id") != slot.container_id
                     or type(state.get("Running")) is not bool, "container state unreadable")
        return state

    def pause(self) -> None:
        self.clock.sleep(min(self.poll, max(0, self.work_stop - self.clock.now())))

    def deliver_admission(self, slot: _Slot) -> None:
        self.in_time()
        core._refuse(not self.state(slot)["Running"], "container stopped before admission")
        _verify_container(self.docker.inspect_container(slot.container_id),
                          container_id=slot.container_id,
                          image_id=self.lease["runner_image_id"],
                          network_id=self.ownership["network_id"],
                          name=slot.spec["runner_name"])
        # Whole seconds, never past the work stop, so within the release window.
        stop_at = int(self.work_stop)
        core._refuse(not self.clock.now() < stop_at, "work deadline reached")
        record = admission_record(self.lease, slot.registration, slot.attribution, stop_at)
        content = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("ascii")
        digest = hashlib.sha256(content).hexdigest()
        self.note("admission-intent", slot=slot.spec["slot"], sha256=digest)
        self.docker.write_admission(slot.container_id, ADMISSION_PATH, content)
        found = self.docker.read_admission(slot.container_id, ADMISSION_PATH)
        core._refuse(found != {"content": content, "uid": 0, "gid": 0, "mode": 0o444,
                               "regular": True}, "admission readback mismatch")
        slot.admission_sha256 = digest
        self.note("admitted", slot=slot.spec["slot"], sha256=digest)

    def await_stopped(self, slot: _Slot) -> None:
        """The listener runs one job; inspect files only after the container stops."""
        state = self.state(slot)
        while state["Running"]:
            self.in_time()
            self.pause()
            state = self.state(slot)
        slot.exit_code = state.get("ExitCode")
        core._refuse(type(slot.exit_code) is not int or slot.exit_code != 0
                     or state.get("OOMKilled") is not False, "listener did not exit cleanly")

    def follow_jobs(self) -> None:
        """Attribute each job as soon as assigned and wait for both to finish."""
        run_id, attempt = self.lease["run_id"], self.lease["run_attempt"]
        while any(slot.conclusion is None for slot in self.slots):
            self.in_time()
            run = self.github.run(run_id)
            jobs = self.github.jobs(run_id, attempt)
            for slot in self.slots:
                mine = [job for job in jobs if job.get("runner_id") == slot.runner_id]
                core._refuse(len(mine) > 1, "runner accepted more than one job")
                if not mine:
                    core._refuse(slot.attribution is not None, "assigned job disappeared")
                    continue
                record = gates.attribute_assignment(
                    self.lease, slot.registration, run=run, job=mine[0])
                core._refuse(slot.attribution is not None
                             and slot.attribution["job_id"] != record["job_id"],
                             "runner changed jobs")
                slot.attribution = record
                self.repository_id = run["repository"].get("id")
                if mine[0]["status"] == "in_progress" and slot.admission_sha256 is None:
                    self.deliver_admission(slot)
                if mine[0]["status"] == "completed":
                    core._refuse(slot.admission_sha256 is None,
                                 "job completed without an admission record")
                    conclusion = mine[0].get("conclusion")
                    core._refuse(not isinstance(conclusion, str) or not conclusion,
                                 "job conclusion missing")
                    slot.conclusion = conclusion
            for slot in self.slots:
                if slot.conclusion is None and not self.state(slot)["Running"]:
                    # Allow the job record to lag behind the listener's exit.
                    if slot.stopped_since is None:
                        slot.stopped_since = self.clock.now()
                    core._refuse(
                        self.clock.now() - slot.stopped_since >= STOPPED_GRACE_SECONDS,
                        "listener stopped before its job completed")
            if any(slot.conclusion is None for slot in self.slots):
                self.pause()

    def collect(self, slot: _Slot) -> None:
        self.in_time()
        runtime_bytes = self.docker.runtime_report(slot.container_id)
        slot.checkout = gates.verify_checkout(
            self.lease, slot.registration,
            observed=self.docker.observe_checkout(slot.container_id),
            runtime_report=job_receipt.runtime_report(runtime_bytes))
        job_id, run_id = slot.attribution["job_id"], self.lease["run_id"]
        name = job_receipt.artifact_name(run_id, self.lease["run_attempt"], slot.spec["shard"])
        record = job_receipt.select_artifact(
            self.github.artifacts(run_id, name), name=name, run_id=run_id,
            head_sha=self.lease["workflow_head_sha"], repository_id=self.repository_id,
            now=self.clock.now())
        archive = self.github.download_artifact(record["id"], job_receipt.MAX_ZIP_BYTES)
        slot.job_claims = job_receipt.match(
            artifact_bytes=job_receipt.read_archive(archive, record),
            container_bytes=self.docker.copy_file(
                slot.container_id, job_receipt.CONTAINER_PATH, job_receipt.MAX_JSON_BYTES),
            runtime_bytes=runtime_bytes, lease=self.lease, attribution=slot.attribution,
            checkout=slot.checkout, conclusion=slot.conclusion)
        slot.artifact_sha256 = record["digest"][7:]
        slot.job_log_sha256 = self.github.job_log_sha256(job_id)

    def attempt(self, what: str, action):
        try:
            return action()
        except Exception as exc:  # noqa: BLE001 - one failed step must not stop cleanup
            self.problems.append(f"{what}: {_reason(exc)}")
            return None

    def teardown(self) -> dict:
        """Act only on IDs this window received. Never search or delete by name."""
        observations, residue = [], []
        self.secrets = {}
        self.proxy_log_sha256 = self.attempt(
            "proxy log", lambda: self.docker.saved_log_sha256(
                self.ownership["proxy_container_id"]))
        for slot in self.slots:
            number = slot.spec["slot"]
            residue += [{"slot": number, "kind": kind, "id": None,
                         "name": slot.spec["runner_name"]} for kind in sorted(slot.pending)]
            present, status = None, None
            if slot.container_id is not None:
                self.attempt("container log",
                             lambda s=slot: self.docker.saved_log_sha256(s.container_id))
                self.attempt("container removal",
                             lambda s=slot: self.docker.remove_container(s.container_id))
                present = self.attempt(
                    "container readback",
                    lambda s=slot: self.docker.container_exists(s.container_id))
                if present is not False:
                    residue.append({"slot": number, "kind": "container",
                                    "id": slot.container_id})
            if slot.runner_id is not None:
                # An ephemeral runner may already be gone; only the readback counts.
                with contextlib.suppress(Exception):
                    self.github.delete_runner(slot.runner_id)
                status = self.attempt("runner readback",
                                      lambda s=slot: self.github.runner_status(s.runner_id))
                if status != 404:
                    residue.append({"slot": number, "kind": "runner",
                                    "id": str(slot.runner_id)})
            observations.append({
                "slot": number, "runner_id": str(slot.runner_id),
                "container_id": slot.container_id, "container_present": present,
                "runner_http_status": status, "artifact_sha256": slot.artifact_sha256,
                "job_log_sha256": slot.job_log_sha256, "observed_at": _stamp(self.clock.now())})
        self.attempt("shared pair", lambda: _verify_shared(self.docker, self.ownership))
        cleanup = None
        if not self.problems:
            cleanup = self.attempt("cleanup", lambda: gates.verify_cleanup(
                self.lease, registrations=[s.registration for s in self.slots],
                attributions=[s.attribution for s in self.slots],
                checkouts=[s.checkout for s in self.slots], observations=observations))
        if not gates._final(self.proxy_log_sha256, 64):
            self.problems.append("proxy log not saved")
        if not self.clock.now() <= self.stop:
            self.problems.append("teardown finished after the absolute stop")
        status = "QUARANTINED" if self.problems or residue else "COMPLETED_UNPROVEN"
        # A quarantined lease stays unresolved until an operator clears it.
        event = "closed" if status == "COMPLETED_UNPROVEN" else "quarantined"
        self.attempt("journal", lambda: self.note(event, residue=residue,
                                                  problems=list(self.problems)))
        if self.problems:
            status = "QUARANTINED"
        return {"status": status, "problems": self.problems, "residue": residue,
                "lease": self.lease, "cleanup": cleanup,
                "jobs": [{**slot.spec, "attribution": slot.attribution,
                          "conclusion": slot.conclusion, "checkout": slot.checkout,
                          "job_claims": slot.job_claims, "exit_code": slot.exit_code,
                          "admission_sha256": slot.admission_sha256}
                         for slot in self.slots],
                "proxy_log_sha256": self.proxy_log_sha256, "live_proof": gates.NOT_PROVEN}
