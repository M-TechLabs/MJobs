"""Offline, fail-closed checks for the manual B1 database pilot (interface v1).

Follows infra/local-runner/db-runner-pilot and the approved two-container design:
per slot a listener holding the runner registration and a credential-free
executor, on separate internal networks. Nothing here calls
GitHub or Docker, registers a runner or starts a container. The caller supplies
receipts and raw readback objects; this module cannot tell an authenticated
response from a fabricated one. A returned record therefore means the supplied
values agree, never that a live gate passed.

Admission consumes the release nonce. All other functions are pure.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from tools.local_runner import activation_receipts as core
from tools.local_runner.activation_receipts import receipt_digest

WORKFLOW_PATH = ".github/workflows/b1-local-shard-qualification.yml"
LABELS = frozenset({"self-hosted", "linux", "x64", "mjobs-local-pr", "mjobs-local-pool",
                    "mjobs-b1-pilot"})
SHARDS = {0: 5, 1: 4}
SHARD_LABELS = {slot: f"mjobs-b1-shard-{shard}" for slot, shard in SHARDS.items()}
TOOLS_IMAGE = "sha256:539b5b5f28eff774e5d3b45134afedf0da11e87b00835a670d7cb5808d779bb0"
RUNNER_TEMPLATE = "sha256:a6112eb2efc48e7a459fca36fc65997c41c71d5d9e4b04a8f92284a59631e310"
PROXY_IMAGE = "sha256:b71e2460b4e3ac385822fe75345006898e74d8951d643b9a9783ebd1ba3b9d25"
PROXY_CONFIG = "sha256:04520fc6c9c6ec2c37b18522f6683f40cf81235deb0216a18aee971d71c2af38"
PROXY_BINARY = "c59f7d9df8817cda1b8fbfe16bd77e313f8c0674f1b44ecc8e47b03917e71be4"
PROFILE = "0d799225232f029698bc6d8a5fddef2564c2351e05ea99d75f8b994d60b11606"
PURPOSE = "live-qualification"
NOT_PROVEN = "NOT_ESTABLISHED"

BINDING = "b1-pilot-binding"
OWNERSHIP = "b1-pilot-ownership"
RELEASE = "b1-pilot-release"

_BINDING_KEYS = frozenset({
    "schema_version", "kind", "repository", "decision_id", "owner", "workflow_path",
    "workflow_blob_sha", "requested_sha", "source_ref", "source_tree", "recipe_sha", "runner_image_id",
    "proxy_image_id", "proxy_config_digest", "proxy_binary_sha256", "profile_sha256",
    "input_binding_sha256", "input_receipt_sha256", "ownership_receipt_sha256",
})
_OWNERSHIP_KEYS = frozenset({
    "schema_version", "kind", "decision_id", "owner", "repository", "generation",
    "listener_network_id", "executor_network_id", "egress_network_id",
    "proxy_container_id", "proxy_image_id",
    "runner_group_id", "observed_at",
})
_RELEASE_KEYS = frozenset({
    "schema_version", "kind", "purpose", "operator", "nonce", "issued_at", "expires_at",
    "binding_sha256", "slots", "peer_access_accepted",
})


def _final(value: object, size: int) -> bool:
    """A real digest: placeholders such as null, PENDING or all zeros refuse."""
    return core._hex(value, size) and len(set(value)) > 1


def _final_image(value: object) -> bool:
    return core._image(value) and _final(value[7:], 64)


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


def _source_ref(value: object) -> bool:
    """Same branch grammar as the image's Request."""
    return (core._match(value, r"refs/heads/[A-Za-z0-9][A-Za-z0-9_./-]{0,160}")
            and not any(item in value for item in ("..", "//", "@{"))
            and not value.endswith(("/", ".", ".lock")))


def git_blob_sha(content: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(content) + content, usedforsecurity=False).hexdigest()


def runner_name(generation: str, slot: int) -> str:
    """Same value as the listener's container name."""
    return f"b1-pilot-{generation}-{slot}"


def executor_name(generation: str, slot: int) -> str:
    return runner_name(generation, slot) + "-exec"


def slot_labels(slot: int) -> frozenset:
    return LABELS | {SHARD_LABELS[slot]}


def exact_labels(labels: object, slot: int) -> list:
    """Base labels plus this slot's shard label: ASCII case-insensitive, nothing else."""
    expected = slot_labels(slot)
    core._refuse(
        not isinstance(labels, list) or len(labels) != len(expected)
        or not all(isinstance(item, str) and item.isascii() for item in labels)
        or {item.lower() for item in labels} != expected, "pilot labels mismatch; quarantine")
    return sorted(item.lower() for item in labels)


def _verify_binding(binding: object, approval: object) -> str:
    digest = core._approved(binding, approval, BINDING, _BINDING_KEYS)
    core._refuse(binding["repository"] != core.REPOSITORY
                 or binding["workflow_path"] != WORKFLOW_PATH, "pilot binding scope mismatch")
    for key in ("decision_id", "owner"):
        core._refuse(not core._match(binding[key], r"[A-Za-z0-9][A-Za-z0-9._:-]{2,63}"),
                     "approved decision and owner required")
    core._refuse(
        not all(_final(binding[key], 40) for key in
                ("workflow_blob_sha", "requested_sha", "source_tree", "recipe_sha"))
        or not all(_final(binding[key], 64) for key in
                   ("input_binding_sha256", "input_receipt_sha256", "ownership_receipt_sha256"))
        or not _final_image(binding["runner_image_id"]), "final pilot hashes pending")
    core._refuse(not _source_ref(binding["source_ref"]), "approved source ref required")
    core._refuse(binding["runner_image_id"] in (TOOLS_IMAGE, RUNNER_TEMPLATE, PROXY_IMAGE),
                 "runner image is not a qualified pilot image")
    core._refuse(binding["proxy_image_id"] != PROXY_IMAGE
                 or binding["proxy_config_digest"] != PROXY_CONFIG
                 or binding["proxy_binary_sha256"] != PROXY_BINARY, "proxy pin mismatch")
    core._refuse(binding["profile_sha256"] != PROFILE, "scheduling profile mismatch")
    return digest


def _verify_ownership(receipt: object, approval: object, binding: dict) -> str:
    digest = core._approved(receipt, approval, OWNERSHIP, _OWNERSHIP_KEYS)
    core._refuse(any(receipt[key] != binding[key] for key in
                     ("decision_id", "owner", "repository", "proxy_image_id"))
                 or digest != binding["ownership_receipt_sha256"], "pilot ownership mismatch")
    ids = [receipt[key] for key in ("listener_network_id", "executor_network_id",
                                    "egress_network_id", "proxy_container_id")]
    core._refuse(not _final(receipt["generation"], 32) or not all(_final(i, 64) for i in ids)
                 or len(set(ids)) != 4, "exact distinct pilot identities required")
    core._refuse(not _positive(receipt["runner_group_id"]), "runner group required")
    core._timestamp(receipt["observed_at"])
    return digest


def _verify_release(receipt: object, approval: object, binding_sha256: str, now: float) -> str:
    digest = core._approved(receipt, approval, RELEASE, _RELEASE_KEYS)
    core._refuse(receipt["purpose"] != PURPOSE, "release purpose mismatch")
    core._refuse(not core._match(receipt["operator"], r"[A-Za-z0-9][A-Za-z0-9._@-]{2,63}")
                 or not _final(receipt["nonce"], 64), "release operator and nonce required")
    issued = core._timestamp(receipt["issued_at"])
    expires = core._timestamp(receipt["expires_at"])
    # 1800 s is the existing limit; a longer pilot window needs an owner decision.
    core._refuse(type(now) not in (int, float) or not issued <= now < expires
                 or expires - issued > core.MAX_RELEASE_SECONDS, "release window refused")
    core._refuse(receipt["binding_sha256"] != binding_sha256, "release binding mismatch")
    core._refuse(type(receipt["slots"]) is not int or receipt["slots"] != len(SHARDS)
                 or receipt["peer_access_accepted"] is not True,
                 "approved slot and peer terms required")
    return digest


def _verify_inputs(binding: dict, receipt: object, result: object, main_sha: object) -> None:
    core._refuse(not _final(main_sha, 40) or not isinstance(receipt, dict)
                 or not isinstance(result, dict), "input receipt and comparison required")
    core._refuse(receipt_digest(receipt) != binding["input_receipt_sha256"],
                 "input receipt differs from bound receipt")
    tree = receipt.get("qualified_input_tree_hash")
    core._refuse(not _final(tree, 64) or result.get("status") != "INPUTS_MATCH"
                 or result.get("current_main_sha") != main_sha
                 or result.get("qualified_input_tree_hash") != tree,
                 "current-main input comparison required")
    components = receipt.get("components")
    pins = components.get("image_pins") if isinstance(components, dict) else None
    core._refuse(not isinstance(pins, dict)
                 or pins.get("runner_image_sha256") != binding["runner_image_id"]
                 or pins.get("proxy_image_sha256") != binding["proxy_image_id"],
                 "input receipt qualifies different images")


def _verify_run(run: object) -> None:
    core._refuse(not isinstance(run, dict), "run record required")
    for key in ("repository", "head_repository"):
        repo = run.get(key)
        core._refuse(not isinstance(repo, dict) or repo.get("full_name") != core.REPOSITORY
                     or repo.get("fork") is not False, "same-repository non-fork run required")
    core._refuse(run.get("event") != "workflow_dispatch" or run.get("head_branch") != "main",
                 "manual main dispatch required")
    core._refuse(run.get("path") not in (WORKFLOW_PATH, WORKFLOW_PATH + "@main",
                                         WORKFLOW_PATH + "@refs/heads/main"),
                 "workflow path mismatch")
    core._refuse(not _positive(run.get("id")) or not _positive(run.get("run_attempt"))
                 or not _final(run.get("head_sha"), 40), "run identity required")


def admit(*, binding: object, binding_approval: object, ownership: object,
          ownership_approval: object, release: object, release_approval: object,
          input_receipt: object, input_result: object, main_sha: str, run: object,
          workflow_content: bytes, workflow_ref_sha: str,
          fast_lane_runners: int, fast_lane_containers: int,
          consumed_directory: Path, now: float) -> dict:
    """Check everything, then burn the release once and return the lease.

    The checks are verify_admission; this only adds the one-use nonce burn.
    """
    lease = verify_admission(
        binding=binding, binding_approval=binding_approval, ownership=ownership,
        ownership_approval=ownership_approval, release=release,
        release_approval=release_approval, input_receipt=input_receipt,
        input_result=input_result, main_sha=main_sha, run=run,
        workflow_content=workflow_content, workflow_ref_sha=workflow_ref_sha,
        fast_lane_runners=fast_lane_runners, fast_lane_containers=fast_lane_containers,
        now=now)
    core.consume_release(consumed_directory, lease["release_sha256"], release["nonce"])
    return lease


def verify_admission(*, binding: object, binding_approval: object, ownership: object,
                     ownership_approval: object, release: object, release_approval: object,
                     input_receipt: object, input_result: object, main_sha: str, run: object,
                     workflow_content: bytes, workflow_ref_sha: str,
                     fast_lane_runners: int, fast_lane_containers: int, now: float) -> dict:
    """Every admission check with no side effect: no nonce burn, no registration.

    Shared by admit (which then burns the release) and the read-only readiness
    harness, so both apply the same checks. Returns the lease description.

    run.head_sha is the dispatched workflow revision; requested_sha is the
    application under test, taken only from the approved binding and compared
    with the checkout later by verify_checkout. GitHub's run object does not
    return dispatch inputs, so none are accepted, inferred or recorded here.
    """
    core._refuse(type(fast_lane_runners) is not int or type(fast_lane_containers) is not int
                 or fast_lane_runners != 0 or fast_lane_containers != 0,
                 "fast lane must be drained and torn down")
    binding_sha = _verify_binding(binding, binding_approval)
    ownership_sha = _verify_ownership(ownership, ownership_approval, binding)
    release_sha = _verify_release(release, release_approval, binding_sha, now)
    _verify_inputs(binding, input_receipt, input_result, main_sha)
    _verify_run(run)
    core._refuse(run.get("status") not in ("queued", "in_progress", "waiting", "pending"),
                 "run is not awaiting runners")
    core._refuse(core._timestamp(run.get("created_at"))
                 < core._timestamp(release["issued_at"]), "run predates release")
    core._refuse(workflow_ref_sha != run["head_sha"] or not isinstance(workflow_content, bytes)
                 or git_blob_sha(workflow_content) != binding["workflow_blob_sha"],
                 "workflow blob mismatch")
    return {
        "generation": ownership["generation"], "run_id": run["id"],
        "run_attempt": run["run_attempt"], "workflow_head_sha": run["head_sha"],
        "workflow_blob_sha": binding["workflow_blob_sha"],
        "requested_sha": binding["requested_sha"], "source_ref": binding["source_ref"],
        "source_tree": binding["source_tree"],
        "runner_image_id": binding["runner_image_id"], "binding_sha256": binding_sha,
        "ownership_receipt_sha256": ownership_sha, "release_sha256": release_sha,
        "runner_group_id": ownership["runner_group_id"],
        "expires_at": core._timestamp(release["expires_at"]),
        "slots": [{"slot": slot, "shard": shard,
                   "runner_name": runner_name(ownership["generation"], slot),
                   "labels": sorted(slot_labels(slot))}
                  for slot, shard in SHARDS.items()],
        "live_proof": NOT_PROVEN,
    }


def _slot(lease: dict, slot: object) -> dict:
    core._refuse(type(slot) is not int or slot not in SHARDS, "two slots only")
    return lease["slots"][slot]


def verify_registration(lease: dict, *, slot: int, container_id: str, runner: object,
                        now: float) -> dict:
    """Match a runner readback by ID to this lease slot, inside the window.

    GitHub's runner schema marks runner_group_id optional; a readback without it
    is refused rather than filled in from the registration request.
    """
    expected = _slot(lease, slot)
    core._refuse(type(now) not in (int, float) or not now < lease["expires_at"],
                 "registration window closed")
    core._refuse(not _final(container_id, 64), "exact container ID required")
    core._refuse(not isinstance(runner, dict) or not _positive(runner.get("id"))
                 or runner.get("name") != expected["runner_name"]
                 or type(runner.get("runner_group_id")) is not int
                 or runner["runner_group_id"] != lease["runner_group_id"],
                 "registration identity mismatch")
    labels = runner.get("labels")
    core._refuse(not isinstance(labels, list)
                 or not all(isinstance(item, dict) for item in labels),
                 "registration labels required")
    exact_labels([item.get("name") for item in labels], slot)
    return {**expected, "runner_id": str(runner["id"]), "container_id": container_id,
            "generation": lease["generation"], "live_proof": NOT_PROVEN}


def _pair(records: object) -> list:
    """Exactly one record per slot, with distinct runners and containers."""
    core._refuse(not isinstance(records, list) or len(records) != len(SHARDS)
                 or not all(isinstance(item, dict) for item in records),
                 "exactly two slot records required")
    core._refuse(
        any(type(item.get("slot")) is not int for item in records)
        or {item["slot"] for item in records} != set(SHARDS)
        or any(len({item.get(key) for item in records}) != len(SHARDS)
               for key in ("runner_id", "container_id")), "duplicate slot identity")
    return sorted(records, key=lambda item: item["slot"])


def attribute_assignment(lease: dict, registration: dict, *, run: object, job: object) -> dict:
    """Bind the assigned job to its slot. A refusal means quarantine."""
    expected = _slot(lease, registration.get("slot"))
    core._refuse(registration.get("generation") != lease["generation"]
                 or registration.get("runner_name") != expected["runner_name"],
                 "registration belongs to another lease")
    _verify_run(run)
    core._refuse(run["id"] != lease["run_id"] or run["run_attempt"] != lease["run_attempt"]
                 or run["head_sha"] != lease["workflow_head_sha"], "stale or foreign run")
    core._refuse(not isinstance(job, dict), "job record required")
    labels = exact_labels(job.get("labels"), expected["slot"])
    core._refuse(job.get("name") != f"B1 qualification / shard {expected['shard']}",
                 "job shard does not match slot")
    record = core.attribute_job(
        run, {**job, "labels": labels}, runner_id=registration["runner_id"],
        runner_name=expected["runner_name"], runner_group_id=lease["runner_group_id"],
        release_sha256=lease["release_sha256"], allowed_labels=slot_labels(expected["slot"]))
    return {**record, "slot": expected["slot"], "shard": expected["shard"],
            "container_id": registration["container_id"],
            "generation": lease["generation"], "requested_sha": lease["requested_sha"],
            "source_tree": lease["source_tree"],
            "workflow_blob_sha": lease["workflow_blob_sha"],
            "binding_sha256": lease["binding_sha256"], "live_proof": NOT_PROVEN}


def verify_checkout(lease: dict, registration: dict, *, executor_container_id: str,
                    observed: object, runtime_report: object) -> dict:
    """Compare the approved application SHA with what actually ran.

    observed must come from the host's own inspection of the stopped executor, not
    from job output, environment or dispatch inputs. runtime_report is the
    container's runtime.json: untrusted, so it must agree but never suffices.
    """
    expected = _slot(lease, registration.get("slot"))
    core._refuse(registration.get("generation") != lease["generation"],
                 "registration belongs to another lease")
    core._refuse(not _final(executor_container_id, 64)
                 or executor_container_id == registration["container_id"],
                 "separate executor container required")
    core._refuse(
        not isinstance(observed, dict)
        or set(observed) != {"container_id", "head_sha", "source_tree", "clean", "observed_at"}
        or observed["container_id"] != executor_container_id
        or observed["head_sha"] != lease["requested_sha"]
        or observed["source_tree"] != lease["source_tree"]
        or observed["clean"] is not True, "observed checkout mismatch; quarantine")
    core._timestamp(observed["observed_at"])
    request = runtime_report.get("request") if isinstance(runtime_report, dict) else None
    core._refuse(
        not isinstance(request, dict) or runtime_report.get("app_sha") != lease["requested_sha"]
        or runtime_report.get("source_tree") != lease["source_tree"]
        or request.get("source_sha") != lease["requested_sha"]
        or request.get("source_ref") != lease["source_ref"]
        or type(request.get("shard")) is not int or request["shard"] != expected["shard"],
        "runtime report mismatch; quarantine")
    return {"generation": lease["generation"], "slot": expected["slot"],
            "shard": expected["shard"], "container_id": registration["container_id"],
            "executor_container_id": executor_container_id,
            "runner_id": registration["runner_id"], "app_sha": observed["head_sha"],
            "source_tree": observed["source_tree"],
            "runtime_report_sha256": receipt_digest(runtime_report), "live_proof": NOT_PROVEN}


def verify_cleanup(lease: dict, *, registrations: list, attributions: list,
                   checkouts: list, observations: list) -> dict:
    """Require absence of exactly both containers and the runner of each slot.

    Each observation is an inspect by each container ID and a GET by runner ID, plus
    digests of the saved artifact and job log. The digests are not opened here.
    """
    registered = _pair(registrations)
    attributed = _pair(attributions)
    checked = _pair(checkouts)
    core._refuse(any(item.get("generation") != lease["generation"]
                     or item.get("app_sha") != lease["requested_sha"]
                     or any(item.get(key) != known[key] for key in ("runner_id", "container_id"))
                     for item, known in zip(checked, registered, strict=True)),
                 "checkout identity mismatch; quarantine")
    containers = [item.get("container_id") for item in registered]
    containers += [item.get("executor_container_id") for item in checked]
    core._refuse(len(set(containers)) != 2 * len(SHARDS), "duplicate container identity")
    observed = _pair(observations)
    core._refuse(len({item.get("job_id") for item in attributed}) != len(SHARDS),
                 "duplicate job attribution")
    for slot, (known, job, seen) in enumerate(zip(registered, attributed, observed, strict=True)):
        core._refuse(
            any(item.get("generation") != lease["generation"] for item in (known, job))
            or job.get("release_sha256") != lease["release_sha256"]
            or job.get("shard") != SHARDS[slot]
            or any(item.get(key) != known.get(key) for item in (job, seen)
                   for key in ("runner_id", "container_id")),
            "cleanup identity mismatch; quarantine")
        core._refuse(seen.get("executor_container_id")
                     != checked[slot]["executor_container_id"],
                     "cleanup identity mismatch; quarantine")
        core._refuse(
            set(seen) != {"slot", "runner_id", "container_id", "container_present",
                          "executor_container_id", "executor_present", "runner_http_status", "artifact_sha256", "job_log_sha256",
                          "observed_at"}
            or seen["container_present"] is not False
            or seen["executor_present"] is not False
            or type(seen["runner_http_status"]) is not int or seen["runner_http_status"] != 404
            or not _final(seen["artifact_sha256"], 64) or not _final(seen["job_log_sha256"], 64),
            "removal not proven; quarantine")
        core._timestamp(seen["observed_at"])
    return {"generation": lease["generation"], "release_sha256": lease["release_sha256"],
            "removed": [{**{key: item[key] for key in ("slot", "runner_id", "container_id")},
                         "executor_container_id": other["executor_container_id"]}
                        for item, other in zip(registered, checked, strict=True)],
            "live_proof": NOT_PROVEN}
