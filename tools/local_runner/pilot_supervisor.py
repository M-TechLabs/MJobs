"""Host-side sequence for one manual two-slot B1 pilot window. No live wiring.

Per slot a listener holds the runner registration and never runs candidate code;
a credential-free executor runs the shard. They share no mount, socket or
network, and the host is the only relay. The Docker, root writer, GitHub,
journal and clock callers are interfaces only: no implementation, entry point or
credential handling exists here.

Order: approved records, readbacks and capacity, nonce burn; create, register and
start both listeners (JIT on stdin); attribute each assigned job; write the
root-owned admission into that listener; only then create and start its executor
with one bounded request; read the stopped executor; write the result record into
the listener; wait for the job and listener to finish; check the receipt and
artifact; remove all four containers and both runners by exact ID.

The release expiry (at most 1800 s after issue) is the absolute stop. Work ends a
teardown margin before it. Cleanup is never skipped, and finishing it after the
stop quarantines the lease. Shared networks and the proxy are only read. A
completed outcome means the answers agreed; it is not live proof. Executor output
shares a UID with the tests, so it can be forged by test code.
"""
from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import math
import os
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
WINDOW_APPROVAL = "b1-pilot-window-approval"
_WINDOW_APPROVAL_KEYS = frozenset({
    "schema_version", "kind", "owner", "head_sha", "run_id", "issued_at",
    "expires_at", "documents_sha256", "source_sha256",
})
ADMISSION_PATH = "/opt/mjobs/b1/admission/admission.json"
ADMISSION_KIND = "b1-pilot-job-admission"
RESULT_PATH = "/opt/mjobs/b1/admission/result.json"
RESULT_KIND = "b1-pilot-executor-result"
RUNTIME_REPORT_PATH = "/evidence/runtime.json"
MAX_RECORD_BYTES = 4096
MAX_REQUEST_BYTES = 8192
MAX_OUTCOME_FILES = 20
MAX_OUTCOME_BYTES = 16 * 1024**2
ENTRYPOINT = ["/usr/local/bin/python", "-I", "/opt/mjobs/b1/runtime.py"]
STOPPED_GRACE_SECONDS = 60
_SOURCES = ("activation_receipts.py", "pilot_gates.py", "pilot_job_receipt.py",
            "pilot_supervisor.py", "pilot_adapters.py", "pilot_entrypoint.py",
            "pilot_qualification.py")
# (command, NanoCpus, memory bytes) per role.
ROLES = {"listener": ("listen", 500_000_000, 1024**3),
         "executor": ("qualify", 1_900_000_000, 4 * 1024**3)}
PROXY_CPU, PROXY_MEMORY = 500_000_000, 256 * 1024**2
RESERVE_CPU, RESERVE_MEMORY = 1_500_000_000, 4 * 1024**3
MIN_FREE_MEMORY = 12 * 1024**3
OWNER_LABEL = "io.mjobs.b1-db-pilot"
PROXY_ALIAS = "b1-pilot-proxy"
CREDENTIAL_ENV = ("ACTIONS_RUNNER_INPUT_", "ACTIONS_RUNTIME_", "ACTIONS_ID_TOKEN_",
                  "GITHUB_", "GH_")


class Secret:
    """JIT configuration. Never journaled, printed or returned."""

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(<redacted>)"


@dataclass(frozen=True)
class RootFile:
    """The only two files the host ever places in a container."""

    container_id: str
    path: str
    content: bytes
    uid: int = 0
    gid: int = 0
    mode: int = 0o444
    regular: bool = True

    def __post_init__(self):
        core._refuse(not gates._final(self.container_id, 64)
                     or self.path not in (ADMISSION_PATH, RESULT_PATH)
                     or not isinstance(self.content, bytes)
                     or not 0 < len(self.content) <= MAX_RECORD_BYTES
                     or (self.uid, self.gid, self.mode, self.regular) != (0, 0, 0o444, True),
                     "root file contract refused")


class RootWriter(Protocol):
    def create(self, file: RootFile) -> None:
        """Atomically create in that running listener; fail if the path exists."""
        ...
    def read(self, container_id: str, path: str) -> RootFile:
        """What the host finds there, without following links."""
        ...


class Docker(Protocol):
    def fast_lane_containers(self) -> int: ...
    def capacity(self) -> dict:
        """containers (running inspect rows), cpus, memory, host_cpu_percent, free_memory."""
        ...
    def image_id(self, image_id: str) -> str: ...
    def inspect_container(self, container_id: str) -> dict: ...
    def inspect_network(self, network_id: str) -> dict: ...
    def create_container(self, *, role: str, name: str, image_id: str, network_id: str,
                         labels: dict) -> str:
        """Create only, with the role's fixed command, limits and these labels."""
        ...
    def find_container_candidates(self, *, name: str, labels: dict) -> list[str]:
        """List exact-name/label candidates after an ambiguous create result."""
        ...
    def start_listener(self, container_id: str, stdin: Secret) -> None:
        """Start, write stdin once and close it."""
        ...
    def start_executor(self, container_id: str, stdin: bytes) -> None:
        """Start, write the one request and close stdin."""
        ...
    def container_state(self, container_id: str) -> dict:
        """Id, Running, ExitCode and OOMKilled from inspect."""
        ...
    def observe_checkout(self, container_id: str) -> dict:
        """Host inspection of the stopped executor's checkout; never job output.

        The files are job-writable, so this is not independent of the tests.
        """
        ...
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
    def runners_named(self, name: str) -> list[dict]:
        """Read runner rows with this exact name after an ambiguous JIT result."""
        ...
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


class WindowApprovalLoader(Protocol):
    """Trusted external boundary for owner verification and atomic replay burn.

    A real implementation must verify an admin-owned store ACL or an owner
    signature, then persist single-use consumption before returning.
    """
    def consume(self, *, current_head: str, run_id: int, documents_sha256: str,
                now: float) -> tuple[bytes, core.Approval]: ...

def process_is_elevated() -> bool:
    """Check the effective Windows token; non-Windows hosts always refuse."""
    if os.name != "nt":
        return False
    from ctypes import wintypes
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        return False
    try:
        elevation = wintypes.DWORD()
        size = wintypes.DWORD()
        ok = advapi.GetTokenInformation(token, 20, ctypes.byref(elevation),
                                        ctypes.sizeof(elevation), ctypes.byref(size))
        return bool(ok and elevation.value == 1)
    finally:
        kernel.CloseHandle(token)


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
    containers: dict = field(default_factory=dict)  # role -> exact ID
    runner_id: int | None = None
    pending: set = field(default_factory=set)  # mutations whose result is unknown
    registration: dict | None = None
    attribution: dict | None = None
    request: dict | None = None
    checkout: dict | None = None
    result: dict | None = None
    conclusion: str | None = None
    stopped_since: float | None = None
    exit_code: int | None = None
    artifact_sha256: str | None = None
    job_claims: dict | None = None
    job_log_sha256: str | None = None
    admission_sha256: str | None = None
    observed_executor: dict | None = None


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


def documents_sha256(documents: Documents) -> str:
    """Bind the local window approval to every input and independent receipt digest."""
    digest = hashlib.sha256()
    for name in ("binding", "ownership", "release", "config", "input_receipt"):
        raw = getattr(documents, name)
        core._refuse(not isinstance(raw, bytes), "pilot documents malformed")
        digest.update(name.encode("ascii") + b"\0" + hashlib.sha256(raw).digest())
    for name in ("binding_approval", "ownership_approval", "release_approval",
                 "config_approval"):
        approval = getattr(documents, name)
        core._refuse(not isinstance(approval, core.Approval)
                     or not isinstance(approval.kind, str)
                     or not core._hex(approval.receipt_sha256, 64),
                     "pilot documents malformed")
        digest.update(name.encode("ascii") + b"\0" + approval.kind.encode("utf-8") + b"\0"
                      + approval.receipt_sha256.encode("ascii"))
    try:
        result = json.dumps(documents.input_result, sort_keys=True, separators=(",", ":"),
                            ensure_ascii=True, allow_nan=False).encode("ascii")
    except (TypeError, ValueError, RecursionError):
        raise ReceiptRefused("pilot documents malformed") from None
    digest.update(b"input_result\0" + hashlib.sha256(result).digest())
    return digest.hexdigest()


def verify_window_approval(raw: bytes, approval: core.Approval, documents: Documents, *,
                           current_head: str, run_id: int, now: float) -> dict:
    """Verify a separately loaded owner approval before any host/provider adapter exists.

    The Approval must come from the external owner-controlled approval store. This
    verifier only checks that the supplied approval matches the exact receipt.
    """
    receipt = core.load_receipt(raw)
    core._approved(receipt, approval, WINDOW_APPROVAL, _WINDOW_APPROVAL_KEYS)
    core._refuse(not gates._final(current_head, 40) or receipt["head_sha"] != current_head,
                 "window approval exact-head mismatch")
    core._refuse(not isinstance(receipt["owner"], str)
                 or not core._match(receipt["owner"], r"[A-Za-z0-9][A-Za-z0-9._@-]{2,63}"),
                 "window approval owner required")
    core._refuse(type(receipt["run_id"]) is not int or receipt["run_id"] != run_id
                 or type(run_id) is not int or run_id <= 0, "window approval run mismatch")
    issued, expires = core._timestamp(receipt["issued_at"]), core._timestamp(receipt["expires_at"])
    core._refuse(type(now) not in (int, float) or not issued <= now < expires
                 or expires - issued > core.MAX_RELEASE_SECONDS,
                 "window approval expired or outside its bounded interval")
    core._refuse(receipt["documents_sha256"] != documents_sha256(documents)
                 or receipt["source_sha256"] != adapter_sha256(),
                 "window approval binding mismatch")
    return receipt


def _verify_shared(docker: Docker, ownership: dict) -> None:
    """Both internal networks must hold the proxy and nothing else right now."""
    proxy_id = ownership["proxy_container_id"]
    keys = ("listener_network_id", "executor_network_id", "egress_network_id")
    for key in keys:
        row = docker.inspect_network(ownership[key])
        internal = key != "egress_network_id"
        core._refuse(row.get("Id") != ownership[key] or row.get("Driver") != "bridge"
                     or row.get("Internal") is not internal
                     or row.get("EnableIPv6") is not False
                     or (internal and (set(row.get("Containers", {})) != {proxy_id}
                         or row.get("Labels", {}).get(OWNER_LABEL) != ownership["generation"])),
                     "shared network readback mismatch")
    proxy = docker.inspect_container(proxy_id)
    networks = proxy.get("NetworkSettings", {}).get("Networks", {})
    core._refuse(
        proxy.get("Id") != proxy_id or proxy.get("Image") != gates.PROXY_IMAGE
        or {item.get("NetworkID") for item in networks.values()}
        != {ownership[key] for key in keys}
        or any(PROXY_ALIAS not in (item.get("Aliases") or [])
               for item in networks.values()
               if item.get("NetworkID") != ownership["egress_network_id"]),
        "shared proxy readback mismatch")


def _verify_topology(docker: Docker, ownership: dict, slots: list[_Slot],
                     image_id: str) -> None:
    """Compare every owned network membership with host-observed owned containers."""
    proxy_id = ownership["proxy_container_id"]
    expected = {
        "listener_network_id": {proxy_id},
        "executor_network_id": {proxy_id},
        "egress_network_id": {proxy_id},
    }
    for slot in slots:
        for role, container_id in slot.containers.items():
            expected[role + "_network_id"].add(container_id)
    for key, members in expected.items():
        row = docker.inspect_network(ownership[key])
        internal = key != "egress_network_id"
        core._refuse(
            not isinstance(row, dict) or row.get("Id") != ownership[key]
            or row.get("Driver") != "bridge" or row.get("Internal") is not internal
            or row.get("EnableIPv6") is not False
            or not isinstance(row.get("Containers"), dict)
            or set(row["Containers"]) != members
            or (internal and (not isinstance(row.get("Labels"), dict)
                              or row["Labels"].get(OWNER_LABEL) != ownership["generation"])),
            "owned network topology mismatch")
    proxy = docker.inspect_container(proxy_id)
    proxy_networks = proxy.get("NetworkSettings", {}).get("Networks", {})
    core._refuse(
        proxy.get("Id") != proxy_id or proxy.get("Image") != gates.PROXY_IMAGE
        or len(proxy_networks) != 3
        or {item.get("NetworkID") for item in proxy_networks.values()}
        != {ownership[key] for key in expected}
        or any(PROXY_ALIAS not in (item.get("Aliases") or [])
               for item in proxy_networks.values()
               if item.get("NetworkID") != ownership["egress_network_id"]),
        "shared proxy readback mismatch")
    for slot in slots:
        for role, container_id in slot.containers.items():
            observed = _verify_container(
                docker.inspect_container(container_id), role=role, container_id=container_id,
                image_id=image_id, network_id=ownership[role + "_network_id"],
                name=slot.spec["runner_name"] if role == "listener" else
                gates.executor_name(ownership["generation"], slot.spec["slot"]),
                labels=container_labels(ownership["generation"], role, slot.spec["slot"]))
            if role == "executor":
                core._refuse(observed != slot.observed_executor,
                             "executor host identity changed")


def _verify_capacity(observed: dict, proxy_id: str) -> None:
    """Room for both listeners and executors plus the host reserve."""
    values = [observed.get(key) for key in
              ("cpus", "memory", "host_cpu_percent", "free_memory")]
    core._refuse(any(type(v) not in (int, float) or not math.isfinite(v) for v in values),
                 "invalid capacity observations")
    cpus, memory, host_cpu, free = values
    used_cpu, used_memory, seen = 0, 0, set()
    for row in observed["containers"]:
        host = row["HostConfig"]
        core._refuse(row["Id"] in seen or host["NanoCpus"] <= 0 or host["Memory"] <= 0,
                     "ambiguous or uncapped inventory")
        seen.add(row["Id"])
        used_cpu += host["NanoCpus"]
        used_memory += host["Memory"]
        core._refuse(row["Id"] == proxy_id and (host["NanoCpus"] != PROXY_CPU
                                                or host["Memory"] != PROXY_MEMORY),
                     "shared proxy bounds mismatch")
    used_cpu += 2 * sum(item[1] for item in ROLES.values()) + RESERVE_CPU
    used_memory += 2 * sum(item[2] for item in ROLES.values()) + RESERVE_MEMORY
    core._refuse(proxy_id not in seen or not 0 <= host_cpu < 70 or free < MIN_FREE_MEMORY
                 or used_cpu > cpus * 1e9 or used_memory > memory, "capacity refused")


def container_labels(generation: str, role: str, slot: int) -> dict:
    return {OWNER_LABEL: generation, "io.mjobs.b1-role": role,
            "io.mjobs.b1-slot": str(slot), "io.mjobs.b1-shard": str(gates.SHARDS[slot])}


def _verify_container(row: dict, *, role: str, container_id: str, image_id: str,
                      network_id: str, name: str, labels: dict) -> dict:
    command, cpu, memory = ROLES[role]
    host, config = row["HostConfig"], row["Config"]
    networks = row["NetworkSettings"]["Networks"]
    core._refuse(
        row["Id"] != container_id or row["Image"] != image_id or row["Name"] != "/" + name
        or config["User"] != "1001:1001" or host["Privileged"] is not False
        or config["Entrypoint"] != ENTRYPOINT or config["Cmd"] != [command]
        or config["OpenStdin"] is not True
        or any((config.get("Labels") or {}).get(key) != value for key, value in labels.items())
        or any(item.upper().startswith(CREDENTIAL_ENV) for item in config.get("Env") or [])
        or host["CapDrop"] != ["ALL"] or bool(host.get("CapAdd"))
        or "no-new-privileges:true" not in host["SecurityOpt"]
        or host["NanoCpus"] != cpu or not host["Memory"] == host["MemorySwap"] == memory
        or host["PidsLimit"] != 512 or host["RestartPolicy"]["Name"] != "no"
        or bool(row["Mounts"]) or any(host.get(key) for key in (
            "Binds", "Tmpfs", "PortBindings", "Devices", "DeviceRequests", "VolumesFrom",
            "ExtraHosts", "PidMode", "Links"))
        or host.get("IpcMode") not in ("private", "")
        or len(networks) != 1
        or any(item["NetworkID"] != network_id for item in networks.values()),
        "container isolation mismatch")
    return {"container_id": row["Id"], "image_id": row["Image"],
            "network_id": next(iter(networks.values()))["NetworkID"]}


def executor_request(lease: dict, attribution: dict) -> dict:
    """The image's nonregistered request, built only from approved and attributed values."""
    return {
        "request_id": lease["generation"], "mode": "qualification",
        "repository": core.REPOSITORY, "source_sha": lease["requested_sha"],
        "source_ref": lease["source_ref"], "profile_sha256": gates.PROFILE,
        "slot": attribution["slot"], "shard": attribution["shard"],
        "run_id": lease["run_id"], "run_attempt": lease["run_attempt"],
        "postgres_template": False}


def executor_result(lease: dict, attribution: dict, *, admission_sha256: str,
                    executor_container_id: str, executor_image_id: str,
                    executor_network_id: str,
                    executor_exit: int, oom_killed: bool, status: str, source_tree: str | None,
                    test_exit: int | None, runtime_report_sha256: str | None,
                    outcomes_sha256: str | None) -> dict:
    """The record the listener turns into its receipt."""
    return {
        "schema_version": 1, "kind": RESULT_KIND, "generation": lease["generation"],
        "slot": attribution["slot"], "shard": attribution["shard"],
        "run_id": lease["run_id"], "run_attempt": lease["run_attempt"],
        "job_id": attribution["job_id"], "requested_sha": lease["requested_sha"],
        "source_tree": source_tree, "release_sha256": lease["release_sha256"],
        "binding_sha256": lease["binding_sha256"], "admission_sha256": admission_sha256,
        "executor_container_id": executor_container_id,
        "executor_image_id": executor_image_id,
        "executor_network_id": executor_network_id, "executor_exit": executor_exit,
        "oom_killed": oom_killed,
        "status": status, "test_exit": test_exit,
        "runtime_report_sha256": runtime_report_sha256,
        "outcomes_sha256": outcomes_sha256}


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


def run_window(documents: Documents, *, run_id: int,
               approval_loader: WindowApprovalLoader, current_head: str,
               adapter_factory, clock: Clock, consumed_directory: Path,
               elevated_check=process_is_elevated) -> dict:
    """Run one window. Refusals before the nonce burn raise and mutate nothing."""
    core._refuse(not elevated_check(), "elevated administrator process required")
    core._refuse(not callable(getattr(approval_loader, "consume", None)),
                 "trusted owner approval store is not configured")
    try:
        approval_receipt, owner_approval = approval_loader.consume(
            current_head=current_head, run_id=run_id,
            documents_sha256=documents_sha256(documents), now=clock.now())
    except Exception:
        raise ReceiptRefused("trusted owner approval unavailable") from None
    verify_window_approval(approval_receipt, owner_approval, documents,
                           current_head=current_head, run_id=run_id, now=clock.now())
    try:
        docker, writer, github, journal, clock = adapter_factory()
    except Exception:
        raise ReceiptRefused("pilot adapters unavailable") from None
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
    _verify_capacity(docker.capacity(), ownership["proxy_container_id"])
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
    return _Window(lease, ownership, config, docker, writer, github, journal,
                   clock).execute()


class _Window:
    def __init__(self, lease, ownership, config, docker, writer, github, journal, clock):
        self.lease, self.ownership = lease, ownership
        self.docker, self.writer, self.github = docker, writer, github
        self.journal, self.clock = journal, clock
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
                self.start_listener(slot)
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

    def names(self, slot: _Slot) -> dict:
        return {"listener": slot.spec["runner_name"],
                "executor": gates.executor_name(self.lease["generation"], slot.spec["slot"])}

    def create(self, slot: _Slot, role: str) -> str:
        """Create one exact owned container and check it before anything uses it."""
        name, number = self.names(slot)[role], slot.spec["slot"]
        network = self.ownership[role + "_network_id"]
        self.in_time()
        self.note("create-intent", slot=number, role=role, name=name)
        slot.pending.add(role)
        labels = container_labels(self.lease["generation"], role, number)
        try:
            container_id = self.docker.create_container(
                role=role, name=name, image_id=self.lease["runner_image_id"], network_id=network,
                labels=labels)
        except Exception:
            # Docker can create the resource and lose only the response. Recover
            # solely from one exact run-scoped name+label match, then inspect it.
            candidates = self.docker.find_container_candidates(name=name, labels=labels)
            core._refuse(not isinstance(candidates, list) or len(candidates) != 1,
                         "container create outcome unresolved")
            container_id = candidates[0]
            observed = _verify_container(
                self.docker.inspect_container(container_id), role=role,
                container_id=container_id, image_id=self.lease["runner_image_id"],
                network_id=network, name=name, labels=labels)
            if role == "executor":
                slot.observed_executor = observed
            self.note("create-reconciled", slot=number, role=role, container_id=container_id)
        known = [ident for item in self.slots for ident in item.containers.values()]
        core._refuse(not gates._final(container_id, 64) or container_id in known
                     or container_id == self.ownership["proxy_container_id"],
                     "exact distinct container ID required")
        slot.containers[role] = container_id
        slot.pending.discard(role)
        self.note("created", slot=number, role=role, container_id=container_id)
        self.verify_owned_container(slot, role)
        return container_id

    def verify_owned_container(self, slot: _Slot, role: str) -> None:
        container_id = slot.containers[role]
        observed = _verify_container(
            self.docker.inspect_container(container_id), role=role,
            container_id=container_id, image_id=self.lease["runner_image_id"],
            network_id=self.ownership[role + "_network_id"], name=self.names(slot)[role],
            labels=container_labels(self.lease["generation"], role, slot.spec["slot"]))
        if role == "executor":
            slot.observed_executor = observed
        _verify_topology(self.docker, self.ownership, self.slots,
                         self.lease["runner_image_id"])

    def register(self, slot: _Slot) -> None:
        name, number = slot.spec["runner_name"], slot.spec["slot"]
        container_id = self.create(slot, "listener")
        self.in_time()
        self.note("register-intent", slot=number, name=name)
        slot.pending.add("runner")
        try:
            runner_id, slot_secret = self.github.generate_jitconfig(
                name=name, runner_group_id=self.lease["runner_group_id"],
                labels=list(slot.spec["labels"]))
        except Exception:
            # A runner row proves cleanup identity, never access to the lost JIT
            # secret. Delete the exact match during teardown and quarantine.
            candidates = self.github.runners_named(name)
            exact = []
            for row in candidates if isinstance(candidates, list) else ():
                if (isinstance(row, dict) and gates._positive(row.get("id"))
                        and row.get("name") == name
                        and type(row.get("runner_group_id")) is int
                        and row["runner_group_id"] == self.lease["runner_group_id"]):
                    labels = row.get("labels")
                    if isinstance(labels, list) and all(isinstance(item, dict) for item in labels):
                        try:
                            gates.exact_labels([item.get("name") for item in labels], number)
                        except ReceiptRefused:
                            continue
                        exact.append(row["id"])
            if len(exact) == 1:
                slot.runner_id = exact[0]
                slot.pending.discard("runner")
                self.note("registration-reconciled", slot=number, runner_id=str(exact[0]))
            raise ReceiptRefused("JIT registration outcome unresolved; quarantine") from None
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

    def start_listener(self, slot: _Slot) -> None:
        self.in_time()
        self.note("start-intent", slot=slot.spec["slot"], role="listener")
        self.docker.start_listener(slot.containers["listener"],
                                   self.secrets.pop(slot.spec["slot"]))

    def state(self, container_id: str) -> dict:
        state = self.docker.container_state(container_id)
        core._refuse(not isinstance(state, dict) or state.get("Id") != container_id
                     or type(state.get("Running")) is not bool, "container state unreadable")
        return state

    def pause(self) -> None:
        self.clock.sleep(min(self.poll, max(0, self.work_stop - self.clock.now())))

    def place(self, slot: _Slot, path: str, record: dict) -> str:
        """Write one root-owned record into this slot's running listener."""
        container_id = slot.containers["listener"]
        self.in_time()
        core._refuse(not self.state(container_id)["Running"], "listener is not running")
        self.verify_owned_container(slot, "listener")
        content = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("ascii")
        file = RootFile(container_id, path, content)
        digest = hashlib.sha256(content).hexdigest()
        name = path.rsplit("/", 1)[1]
        self.note("write-intent", slot=slot.spec["slot"], file=name, sha256=digest)
        self.writer.create(file)
        core._refuse(self.writer.read(container_id, path) != file,
                     name + " readback mismatch")
        self.note("written", slot=slot.spec["slot"], file=name, sha256=digest)
        return digest

    def admit_and_execute(self, slot: _Slot) -> None:
        # Whole seconds, never past the work stop, so within the release window.
        stop_at = int(self.work_stop)
        core._refuse(not self.clock.now() < stop_at, "work deadline reached")
        slot.admission_sha256 = self.place(slot, ADMISSION_PATH, admission_record(
            self.lease, slot.registration, slot.attribution, stop_at))
        container_id = self.create(slot, "executor")
        slot.request = executor_request(self.lease, slot.attribution)
        raw = json.dumps(slot.request, sort_keys=True, separators=(",", ":")).encode("ascii")
        core._refuse(len(raw) > MAX_REQUEST_BYTES, "executor request too large")
        self.in_time()
        self.note("start-intent", slot=slot.spec["slot"], role="executor")
        self.docker.start_executor(container_id, raw)

    def read_executor(self, slot: _Slot) -> tuple[str, str, int, dict]:
        """Verify the stopped executor's report, checkout and every listed output."""
        container_id = slot.containers["executor"]
        raw = self.docker.copy_file(container_id, RUNTIME_REPORT_PATH, 1024**2)
        report = job_receipt.runtime_report(raw)
        core._refuse(report.get("request") != slot.request, "stale or foreign runtime report")
        slot.checkout = gates.verify_checkout(
            self.lease, slot.registration, executor_container_id=container_id,
            observed=self.docker.observe_checkout(container_id), runtime_report=report)
        outcomes = report.get("outcomes")
        core._refuse(not isinstance(outcomes, dict)
                     or not 0 < len(outcomes) <= MAX_OUTCOME_FILES, "test outputs missing")
        for path, digest in outcomes.items():
            core._refuse(not core._match(path, r"outputs/ci/[A-Za-z0-9][A-Za-z0-9._-]{0,120}")
                         or not gates._final(digest, 64), "test output entry refused")
            data = self.docker.copy_file(
                container_id, f"/work/{self.lease['generation']}/source/{path}",
                MAX_OUTCOME_BYTES)
            core._refuse(not isinstance(data, bytes)
                         or hashlib.sha256(data).hexdigest() != digest,
                         "test output differs from report")
        core._refuse(type(report.get("test_exit")) is not int
                     or not isinstance(report.get("status"), str), "runtime report incomplete")
        return (hashlib.sha256(raw).hexdigest(), core.receipt_digest(outcomes),
                report["test_exit"], report["status"])

    def relay_result(self, slot: _Slot, state: dict) -> None:
        """The host alone chooses the status. Anything unverified is FAIL_SETUP."""
        container_id = slot.containers["executor"]
        exit_code, oom = state.get("ExitCode"), state.get("OOMKilled")
        core._refuse(type(exit_code) is not int or type(oom) is not bool,
                     "executor exit state missing")
        status, report_sha, outcomes_sha, test_exit = "FAIL_SETUP", None, None, None
        try:
            observed = _verify_container(
                self.docker.inspect_container(container_id), role="executor",
                container_id=container_id, image_id=self.lease["runner_image_id"],
                network_id=self.ownership["executor_network_id"],
                name=self.names(slot)["executor"],
                labels=container_labels(self.lease["generation"], "executor",
                                        slot.spec["slot"]))
            core._refuse(observed != slot.observed_executor,
                         "executor host identity changed")
            _verify_topology(self.docker, self.ownership, self.slots,
                             self.lease["runner_image_id"])
            core._refuse(not isinstance(observed, dict)
                         or observed != {"container_id": container_id,
                                         "image_id": self.lease["runner_image_id"],
                                         "network_id": self.ownership["executor_network_id"]},
                         "executor host identity mismatch")
            core._refuse(oom, "executor was OOM-killed")
            found_report, found_outcomes, found_exit, claimed = self.read_executor(slot)
            passed = exit_code == 0 and found_exit == 0 and claimed == (
                "EXECUTED_PENDING_COMPARISON")
            failed = exit_code == 1 and found_exit != 0 and claimed == "FAIL_TESTS"
            core._refuse(not passed and not failed, "executor exit and report disagree")
            status = claimed
            report_sha, outcomes_sha, test_exit = found_report, found_outcomes, found_exit
        except ReceiptRefused as exc:
            self.problems.append(f"executor evidence: {exc}")
        slot.result = executor_result(
            self.lease, slot.attribution, admission_sha256=slot.admission_sha256,
            executor_container_id=(slot.observed_executor or {}).get("container_id", ""),
            executor_image_id=(slot.observed_executor or {}).get("image_id", ""),
            executor_network_id=(slot.observed_executor or {}).get("network_id", ""),
            executor_exit=exit_code, oom_killed=oom, status=status,
            source_tree=slot.checkout["source_tree"] if slot.checkout else None,
            test_exit=test_exit, runtime_report_sha256=report_sha,
            outcomes_sha256=outcomes_sha)
        self.place(slot, RESULT_PATH, slot.result)

    def follow_jobs(self) -> None:
        """Drive each slot from assignment through executor, result and job end."""
        run_id, attempt = self.lease["run_id"], self.lease["run_attempt"]
        while any(slot.conclusion is None for slot in self.slots):
            self.in_time()
            for slot in self.slots:
                if slot.request is not None and slot.result is None:
                    state = self.state(slot.containers["executor"])
                    if not state["Running"]:
                        self.relay_result(slot, state)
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
                if mine[0]["status"] == "in_progress" and slot.request is None:
                    self.admit_and_execute(slot)
                if mine[0]["status"] == "completed":
                    core._refuse(slot.result is None,
                                 "job completed without a host result")
                    conclusion = mine[0].get("conclusion")
                    core._refuse(not isinstance(conclusion, str) or not conclusion,
                                 "job conclusion missing")
                    slot.conclusion = conclusion
            for slot in self.slots:
                if (slot.conclusion is None
                        and not self.state(slot.containers["listener"])["Running"]):
                    # Allow the job record to lag behind the listener's exit.
                    if slot.stopped_since is None:
                        slot.stopped_since = self.clock.now()
                    core._refuse(
                        self.clock.now() - slot.stopped_since >= STOPPED_GRACE_SECONDS,
                        "listener stopped before its job completed")
            if any(slot.conclusion is None for slot in self.slots):
                self.pause()

    def await_stopped(self, slot: _Slot) -> None:
        """Inspect the listener's files only after it has stopped."""
        container_id = slot.containers["listener"]
        state = self.state(container_id)
        while state["Running"]:
            self.in_time()
            self.pause()
            state = self.state(container_id)
        slot.exit_code = state.get("ExitCode")
        core._refuse(type(slot.exit_code) is not int or slot.exit_code != 0
                     or state.get("OOMKilled") is not False, "listener did not exit cleanly")

    def collect(self, slot: _Slot) -> None:
        self.in_time()
        core._refuse(slot.checkout is None or slot.result is None,
                     "no verified executor result")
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
                slot.containers["listener"], job_receipt.CONTAINER_PATH,
                job_receipt.MAX_JSON_BYTES),
            lease=self.lease, attribution=slot.attribution, checkout=slot.checkout,
            result=slot.result, conclusion=slot.conclusion)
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
            number, names = slot.spec["slot"], self.names(slot)
            residue += [{"slot": number, "kind": kind, "id": None,
                         "name": names.get(kind, slot.spec["runner_name"])}
                        for kind in sorted(slot.pending)]
            present = {"executor": None, "listener": None}
            for role in ("executor", "listener"):  # Executor first: it runs candidate code.
                container_id = slot.containers.get(role)
                if container_id is None:
                    continue
                self.attempt(role + " log",
                             lambda i=container_id: self.docker.saved_log_sha256(i))
                self.attempt(role + " removal",
                             lambda i=container_id: self.docker.remove_container(i))
                present[role] = self.attempt(
                    role + " readback",
                    lambda i=container_id: self.docker.container_exists(i))
                if present[role] is not False:
                    residue.append({"slot": number, "kind": role, "id": container_id})
            status = None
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
                "container_id": slot.containers.get("listener"),
                "container_present": present["listener"],
                "executor_container_id": slot.containers.get("executor"),
                "executor_present": present["executor"],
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
                          "containers": slot.containers, "result": slot.result,
                          "admission_sha256": slot.admission_sha256}
                         for slot in self.slots],
                "proxy_log_sha256": self.proxy_log_sha256, "live_proof": gates.NOT_PROVEN}
