"""Read-only B1 pre-window readiness harness. It never consumes approval or registers.

It runs the same admission checks the supervisor applies before a window, using
the same side-effect-free gates.verify_admission that admit calls before its nonce
burn: configuration and approvals, shared network and proxy identity, capacity, the
pinned runner image, pilot runners, fast-lane drain, the run readback, the workflow
blob at the run head, and the release record. It also checks that the release
nonce has no consumption marker, without creating one.

Checks it does not run are listed under not_checked: the owner window approval and
its single-use consume (both mutate or need the approval itself), and the journal
unresolved check (it takes a lock and creates a lock file). A pass is only a readiness
observation at this moment. It is not live qualification evidence and does not start a window.
"""
from __future__ import annotations

import time
from pathlib import Path

from tools.local_runner import activation_receipts as core
from tools.local_runner import pilot_gates as gates
from tools.local_runner import pilot_supervisor as supervisor
from tools.local_runner.activation_receipts import ReceiptRefused

STATUS = "READINESS_OBSERVED_UNPROVEN"
CHECKS = (
    "configuration_and_approvals", "pilot_runners_absent", "shared_topology", "capacity",
    "runner_image", "run_readback", "workflow_at_head", "admission_checks",
    "release_not_consumed",
)
NOT_CHECKED = ("window_approval_consume", "journal_unresolved")


def check_readiness(documents: supervisor.Documents, *, run_id: int, docker, github,
                    consumed_directory: Path, now: float | None = None) -> dict:
    """Return the fixed check list on success; raise ReceiptRefused on the first mismatch."""
    if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id < 1:
        raise ReceiptRefused("run id refused")
    now = time.time() if now is None else now

    config, binding = supervisor._verify_config(documents)
    del config
    ownership = core.load_receipt(documents.ownership)
    core._approved(binding, documents.binding_approval, gates.BINDING, gates._BINDING_KEYS)
    core._approved(ownership, documents.ownership_approval, gates.OWNERSHIP,
                   gates._OWNERSHIP_KEYS)
    passed = ["configuration_and_approvals"]

    core._refuse(github.pilot_runners() != 0, "pilot runners already registered")
    passed.append("pilot_runners_absent")
    supervisor._verify_shared(docker, ownership)
    passed.append("shared_topology")
    supervisor._verify_capacity(docker.capacity(), ownership["proxy_container_id"])
    passed.append("capacity")
    image = binding["runner_image_id"]
    core._refuse(docker.image_id(image) != image, "pilot image is not present")
    passed.append("runner_image")

    run = github.run(run_id)
    core._refuse(not isinstance(run, dict) or run.get("id") != run_id, "run readback mismatch")
    passed.append("run_readback")
    head = run.get("head_sha")
    content = github.file_at(gates.WORKFLOW_PATH, head)
    core._refuse(not isinstance(content, bytes) or not content, "workflow file unavailable")
    passed.append("workflow_at_head")

    gates.verify_admission(
        binding=binding, binding_approval=documents.binding_approval, ownership=ownership,
        ownership_approval=documents.ownership_approval,
        release=core.load_receipt(documents.release),
        release_approval=documents.release_approval,
        input_receipt=core.load_receipt(documents.input_receipt),
        input_result=documents.input_result, main_sha=github.main_sha(), run=run,
        workflow_content=content, workflow_ref_sha=head,
        fast_lane_runners=github.fast_lane_runners(),
        fast_lane_containers=docker.fast_lane_containers(), now=now)
    passed.append("admission_checks")

    release = core.load_receipt(documents.release)
    nonce = release.get("nonce")
    core._refuse(not core._hex(nonce, 64), "release nonce required")
    marker = Path(consumed_directory) / (nonce + ".consumed")
    core._refuse(marker.exists() or marker.is_symlink(), "release already consumed")
    passed.append("release_not_consumed")
    return {"status": STATUS, "run_id": run_id, "checks": list(passed),
            "not_checked": list(NOT_CHECKED)}
