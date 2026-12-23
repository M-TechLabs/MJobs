"""Fail-closed checks for the B1 activation receipts. Verification only.

Nothing here creates a receipt, registers a runner, starts a container or grants
activation. A receipt is accepted only when its whole-content digest matches an
approval the owner holds separately. This module cannot authenticate that
approval store: any process able to write it can approve anything.

Image-input qualification is owned by tools.local_runner.qualification_inputs
(PR 1903). Its result and receipt are passed in; they are not recreated here.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = 1
REPOSITORY = "M-TechLabs/MJobs"
DECISION_ID = "dylan-2026-12-22T00:38Z"
PAIR_OWNER = "pr1893-main-pair"
SLOTS = 2
POOL_LABEL = "mjobs-local-pool"
POOL_LABELS = frozenset({"self-hosted", "linux", "x64", "mjobs-local-pr", POOL_LABEL})
# merge_group is excluded: its payload cannot prove the head is same-repository.
EVENTS = frozenset({"push", "pull_request", "workflow_dispatch"})
MAX_RELEASE_SECONDS = 1800
MAX_CONTRACT_SECONDS = 600
MAX_RECEIPT_BYTES = 65536
# Denies the artifact-storage hosts with dns_too_many_answers (2026-12-22).
SUPERSEDED_PROXY_IMAGES = frozenset({
    "sha256:6bb2d7bd4c23c94b766555bdbec81a197fa1c0e936368ae288385c986d5908b3",
})

OWNERSHIP = "b1-shared-pair-ownership"
RELEASE = "b1-operator-release"
QUALIFICATION = "b1-live-qualification"
ATTRIBUTION = "b1-job-attribution"

# Every check needs direct evidence from a live bounded window. NOT_RUN refuses.
REQUIRED_CHECKS = frozenset({
    "jit.stdin-only-no-argv-env-file-log",
    "jit.replay-refused",
    "registration.exact-id-name-labels-group",
    "registration.removed-by-exact-id",
    "job.same-repository-job-completed-listener-exited",
    "job.fork-and-merge-group-rejected-before-steps",
    "cleanup.container-absent-by-exact-id",
    "cleanup.no-runner-credentials-remain",
    "cleanup.ttl-expiry",
    "cleanup.interrupted-controller-quarantines",
    "cleanup.shared-pair-unchanged-refcount-zero",
    "isolation.no-host-lan-metadata-dns-route",
    "isolation.direct-egress-refused",
    "isolation.proxy-allowlist-enforced",
    "isolation.nonroot-readonly-capdrop-limits",
    "isolation.no-host-mount-or-docker-socket",
    "resources.job-peak-recorded",
})

_OWNERSHIP_KEYS = frozenset({
    "schema_version", "kind", "decision_id", "owner", "repository", "generation",
    "network_id", "egress_network_id", "proxy_container_id", "proxy_image_id",
    "runner_group_id", "observed_at",
})
_RELEASE_KEYS = frozenset({
    "schema_version", "kind", "purpose", "operator", "nonce", "issued_at",
    "expires_at", "binding_sha256", "runner_image_id",
    "proxy_image_id", "input_receipt_sha256", "ownership_receipt_sha256",
    "live_qualification_sha256", "slots", "peer_access_accepted",
})
_QUALIFICATION_KEYS = frozenset({
    "schema_version", "kind", "input_tree_sha256", "binding_sha256", "runner_image_id",
    "proxy_image_id", "ownership_receipt_sha256", "release_sha256",
    "observed_at", "checks",
})


class ReceiptRefused(ValueError):
    """Fixed messages only; receipt content is never echoed."""


@dataclass(frozen=True)
class Approval:
    """Loaded from the owner's store, never derived from the candidate receipt."""

    kind: str
    receipt_sha256: str


def _refuse(condition: bool, message: str) -> None:
    if condition:
        raise ReceiptRefused(message)


def _match(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _hex(value: object, size: int) -> bool:
    return _match(value, f"[0-9a-f]{{{size}}}")


def _image(value: object) -> bool:
    return _match(value, "sha256:[0-9a-f]{64}")


def _timestamp(value: object) -> float:
    _refuse(not _match(value, r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"), "UTC timestamp required")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ReceiptRefused("UTC timestamp required") from None
    return parsed.replace(tzinfo=UTC).timestamp()


def _unique(pairs):
    result = dict(pairs)
    _refuse(len(result) != len(pairs), "duplicate receipt field")
    return result


def _constant(_value):
    raise ReceiptRefused("non-finite receipt number")


def load_receipt(raw: bytes) -> dict:
    _refuse(not raw or len(raw) > MAX_RECEIPT_BYTES, "receipt size refused")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_constant)
    except ReceiptRefused:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ReceiptRefused("malformed receipt") from None
    _refuse(not isinstance(value, dict), "receipt object required")
    return value


def receipt_digest(receipt: dict) -> str:
    """Same canonical form as qualification_inputs.receipt_digest."""
    try:
        data = json.dumps(receipt, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ReceiptRefused("malformed receipt") from None
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def _approved(receipt: object, approval: object, kind: str, keys: frozenset) -> str:
    _refuse(not isinstance(receipt, dict) or set(receipt) != keys, f"{kind} schema mismatch")
    _refuse(type(receipt["schema_version"]) is not int or receipt["schema_version"] != SCHEMA
            or receipt["kind"] != kind, f"{kind} schema mismatch")
    _refuse(not isinstance(approval, Approval) or approval.kind != kind
            or not _hex(approval.receipt_sha256, 64), f"independent {kind} approval required")
    actual = receipt_digest(receipt)
    _refuse(actual != approval.receipt_sha256, f"{kind} does not match its approval")
    return actual


def verify_ownership(receipt: object, approval: object, *, proxy_image_id: str) -> str:
    """Return the digest of an approved shared-pair identity record."""
    _refuse(proxy_image_id in SUPERSEDED_PROXY_IMAGES, "superseded proxy image; requalify")
    actual = _approved(receipt, approval, OWNERSHIP, _OWNERSHIP_KEYS)
    _refuse(receipt["decision_id"] != DECISION_ID or receipt["owner"] != PAIR_OWNER
            or receipt["repository"] != REPOSITORY, "shared-pair decision mismatch")
    ids = [receipt[key] for key in ("network_id", "egress_network_id", "proxy_container_id")]
    _refuse(not _hex(receipt["generation"], 32) or not all(_hex(item, 64) for item in ids)
            or len(set(ids)) != 3, "exact distinct shared-pair identities required")
    _refuse(not _image(proxy_image_id) or receipt["proxy_image_id"] != proxy_image_id,
            "shared proxy image mismatch")
    _refuse(type(receipt["runner_group_id"]) is not int or receipt["runner_group_id"] <= 0,
            "runner group required")
    _timestamp(receipt["observed_at"])
    return actual


def verify_release(receipt: object, approval: object, *, purpose: str, now: float,
                   binding_sha256: str, runner_image_id: str, proxy_image_id: str,
                   ownership_sha256: str) -> str:
    """Return the digest of an approved, current release for one purpose.

    Releases do not name a main commit: current main is checked against the
    released input receipt at composition time.
    """
    actual = _approved(receipt, approval, RELEASE, _RELEASE_KEYS)
    _refuse(purpose not in ("live-qualification", "activation")
            or receipt["purpose"] != purpose, "release purpose mismatch")
    _refuse(not _match(receipt["operator"], r"[A-Za-z0-9][A-Za-z0-9._@-]{2,63}")
            or not _hex(receipt["nonce"], 64), "release operator and nonce required")
    issued, expires = _timestamp(receipt["issued_at"]), _timestamp(receipt["expires_at"])
    _refuse(type(now) not in (int, float) or not issued <= now < expires
            or expires - issued > MAX_RELEASE_SECONDS, "release window refused")
    _refuse(not _hex(binding_sha256, 64)
            or not _image(runner_image_id) or not _image(proxy_image_id)
            or not _hex(ownership_sha256, 64), "expected release bindings required")
    _refuse(receipt["binding_sha256"] != binding_sha256
            or receipt["runner_image_id"] != runner_image_id
            or receipt["proxy_image_id"] != proxy_image_id
            or receipt["ownership_receipt_sha256"] != ownership_sha256, "release binding mismatch")
    _refuse(not _hex(receipt["input_receipt_sha256"], 64), "input receipt digest required")
    qualified = receipt["live_qualification_sha256"]
    # A qualification window cannot cite a result it has not produced yet.
    _refuse(qualified is not None if purpose == "live-qualification" else not _hex(qualified, 64),
            "live qualification reference refused")
    _refuse(type(receipt["slots"]) is not int or receipt["slots"] != SLOTS
            or receipt["peer_access_accepted"] is not True, "approved slot and peer terms required")
    return actual


def verify_qualification(receipt: object, approval: object, *, input_tree_sha256: str,
                         binding_sha256: str, runner_image_id: str, proxy_image_id: str,
                         ownership_sha256: str) -> str:
    """Require every live check to PASS against the exact qualified inputs."""
    actual = _approved(receipt, approval, QUALIFICATION, _QUALIFICATION_KEYS)
    _refuse(not _hex(input_tree_sha256, 64)
            or receipt["input_tree_sha256"] != input_tree_sha256
            or receipt["binding_sha256"] != binding_sha256
            or receipt["runner_image_id"] != runner_image_id
            or receipt["proxy_image_id"] != proxy_image_id
            or receipt["ownership_receipt_sha256"] != ownership_sha256,
            "qualification binding mismatch; requalify")
    _refuse(not _hex(receipt["release_sha256"], 64), "qualification window release required")
    _timestamp(receipt["observed_at"])
    checks = receipt["checks"]
    _refuse(not isinstance(checks, dict) or set(checks) != REQUIRED_CHECKS,
            "live qualification check set incomplete")
    for result in checks.values():
        _refuse(not isinstance(result, dict) or set(result) != {"status", "evidence_sha256"}
                or result["status"] != "PASS" or not _hex(result["evidence_sha256"], 64),
                "live qualification check not proven")
    return actual


def activation_contract(*, release: object, release_approval: object, ownership: object,
                        ownership_approval: object, qualification: object,
                        qualification_approval: object, input_receipt: object,
                        input_result: object, main_sha: str, binding_sha256: str,
                        runner_image_id: str, proxy_image_id: str,
                        fast_lane_runners: int, fast_lane_containers: int,
                        now: float) -> dict:
    """Compose the pool Contract/SharedPair keyword values, or refuse.

    The caller must pass freshly authenticated current-main, live fast-lane
    counts and the output of compare_qualification for the same receipt.
    """
    _refuse(type(fast_lane_runners) is not int or type(fast_lane_containers) is not int
            or fast_lane_runners != 0 or fast_lane_containers != 0,
            "fast lane must be drained and torn down")
    ownership_sha = verify_ownership(ownership, ownership_approval, proxy_image_id=proxy_image_id)
    _refuse(not _hex(main_sha, 40) or not isinstance(input_receipt, dict)
            or not isinstance(input_result, dict), "input receipt and comparison required")
    input_tree = input_receipt.get("qualified_input_tree_hash")
    _refuse(not _hex(input_tree, 64) or input_result.get("status") != "INPUTS_MATCH"
            or input_result.get("current_main_sha") != main_sha
            or input_result.get("qualified_input_tree_hash") != input_tree,
            "current-main input comparison required")
    pins = {"binding_sha256": binding_sha256, "runner_image_id": runner_image_id,
            "proxy_image_id": proxy_image_id}
    release_sha = verify_release(release, release_approval, purpose="activation", now=now,
                                 ownership_sha256=ownership_sha, **pins)
    qualification_sha = verify_qualification(qualification, qualification_approval,
                                             input_tree_sha256=input_tree,
                                             ownership_sha256=ownership_sha, **pins)
    _refuse(release["live_qualification_sha256"] != qualification_sha,
            "release does not cite this qualification")
    _refuse(receipt_digest(input_receipt) != release["input_receipt_sha256"],
            "input receipt differs from released receipt")
    components = input_receipt.get("components")
    image_pins = components.get("image_pins") if isinstance(components, dict) else None
    # A main-integration input receipt must never qualify the B1 JIT runner.
    _refuse(not isinstance(image_pins, dict)
            or image_pins.get("runner_image_sha256") != runner_image_id
            or image_pins.get("proxy_image_sha256") != proxy_image_id,
            "input receipt qualifies different images")
    shared_pair = {key: ownership[key] for key in
                   ("generation", "network_id", "egress_network_id",
                    "proxy_container_id", "runner_group_id")}
    shared_pair.update(ownership_receipt_sha256=ownership_sha,
                       operator_release_sha256=release_sha, decision_id=DECISION_ID,
                       owner=PAIR_OWNER, peer_access_accepted=True)
    return {
        "contract": {
            "image_id": runner_image_id, "main_sha": main_sha, "proxy_id": proxy_image_id,
            "receipt_sha256": release["input_receipt_sha256"],
            "expires_at": min(_timestamp(release["expires_at"]), now + MAX_CONTRACT_SECONDS),
            "writable_qualified": True, "network_qualified": True,
            "network_scope": "shared-workload-pair", "runtime_kind": "ephemeral-jit-readonly",
        },
        "shared_pair": shared_pair,
    }


def consume_release(directory: Path, release_sha256: str, nonce: str) -> None:
    """Burn a release nonce once; an existing marker always refuses."""
    _refuse(not _hex(release_sha256, 64) or not _hex(nonce, 64), "release identity required")
    directory = Path(directory)
    _refuse(directory.is_symlink() or not directory.is_dir(), "consumption directory required")
    try:
        fd = os.open(directory / (nonce + ".consumed"), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ReceiptRefused("release already consumed") from None
    with os.fdopen(fd, "w", encoding="ascii", newline="\n") as handle:
        handle.write(release_sha256 + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def attribute_job(run: object, job: object, *, runner_id: str, runner_name: str,
                  runner_group_id: int, release_sha256: str,
                  allowed_labels: frozenset = POOL_LABELS) -> dict:
    """Bind the job GitHub actually assigned to the runner this lease registered.

    Inputs are raw REST run and job objects fetched by the trusted adapter. This
    is evidence after assignment, not admission: a refusal means a runner may
    already have accepted foreign work, so the caller must quarantine.
    """
    _refuse(not isinstance(run, dict) or not isinstance(job, dict), "run and job records required")
    _refuse(type(runner_group_id) is not int or runner_group_id <= 0
            or not _match(runner_id, "[1-9][0-9]{0,19}") or not runner_name
            or not isinstance(runner_name, str) or not _hex(release_sha256, 64),
            "lease runner identity required")
    for key in ("repository", "head_repository"):
        repo = run.get(key)
        _refuse(not isinstance(repo, dict) or repo.get("full_name") != REPOSITORY
                or repo.get("fork") is not False, "same-repository non-fork run required")
    event = run.get("event")
    _refuse(not isinstance(event, str) or event not in EVENTS, "event not allowed on this pool")
    _refuse(event == "push" and run.get("head_branch") != "main", "only main pushes allowed")
    for value in (run.get("id"), run.get("run_attempt"), job.get("id")):
        _refuse(type(value) is not int or value <= 0, "run and job identity required")
    _refuse(job.get("run_id") != run["id"] or job.get("run_attempt") != run["run_attempt"]
            or not _hex(run.get("head_sha"), 40) or job.get("head_sha") != run["head_sha"],
            "job does not belong to run")
    _refuse(job.get("status") not in ("in_progress", "completed"), "job not yet assigned")
    _refuse(type(job.get("runner_id")) is not int or str(job["runner_id"]) != runner_id
            or job.get("runner_name") != runner_name
            or job.get("runner_group_id") != runner_group_id, "job ran on a different runner")
    labels = job.get("labels")
    _refuse(not isinstance(labels, list) or not all(isinstance(item, str) for item in labels)
            or POOL_LABEL not in labels or not set(labels) <= allowed_labels,
            "job did not request the pool labels")
    _refuse(not _match(run.get("path"), r"\.github/workflows/[A-Za-z0-9._-]+\.yml(@.+)?"),
            "workflow path required")
    return {
        "schema_version": SCHEMA, "kind": ATTRIBUTION, "repository": REPOSITORY,
        "run_id": run["id"], "run_attempt": run["run_attempt"], "job_id": job["id"],
        "head_sha": run["head_sha"], "event": event, "workflow_path": run["path"],
        "runner_id": runner_id, "runner_name": runner_name,
        "runner_group_id": runner_group_id, "release_sha256": release_sha256,
    }
