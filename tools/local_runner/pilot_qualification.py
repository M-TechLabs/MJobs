"""Read-only B1 pre-window readiness harness. It never consumes approval or registers.

It runs the same readbacks the supervisor performs before a window: installed
configuration and approvals, shared network and proxy identity, capacity, the
pinned runner image, zero pilot and fast-lane runners and containers, the run
readback, and the workflow file at the run head. Any mismatch raises ReceiptRefused
with a fixed reason. A pass is only a readiness observation at this moment; it is
not live qualification evidence and does not start a window.
"""
from __future__ import annotations

from tools.local_runner import activation_receipts as core
from tools.local_runner import pilot_gates as gates
from tools.local_runner import pilot_supervisor as supervisor
from tools.local_runner.activation_receipts import ReceiptRefused

STATUS = "READINESS_OBSERVED_UNPROVEN"
CHECKS = (
    "configuration_and_approvals", "shared_topology", "capacity", "runner_image",
    "pilot_runners_absent", "fast_lane_drained", "run_readback", "workflow_at_head",
)


def check_readiness(documents: supervisor.Documents, *, run_id: int, docker, github) -> dict:
    """Return the fixed check list on success; raise ReceiptRefused on the first mismatch."""
    if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id < 1:
        raise ReceiptRefused("run id refused")

    config, binding = supervisor._verify_config(documents)
    del config
    ownership = core.load_receipt(documents.ownership)
    core._approved(binding, documents.binding_approval, gates.BINDING, gates._BINDING_KEYS)
    core._approved(ownership, documents.ownership_approval, gates.OWNERSHIP,
                   gates._OWNERSHIP_KEYS)
    passed = ["configuration_and_approvals"]

    supervisor._verify_shared(docker, ownership)
    passed.append("shared_topology")
    supervisor._verify_capacity(docker.capacity(), ownership["proxy_container_id"])
    passed.append("capacity")

    image = binding["runner_image_id"]
    core._refuse(docker.image_id(image) != image, "pilot image is not present")
    passed.append("runner_image")

    core._refuse(github.pilot_runners() != 0, "pilot runners already registered")
    passed.append("pilot_runners_absent")
    core._refuse(github.fast_lane_runners() != 0 or docker.fast_lane_containers() != 0,
                 "fast lane is not drained")
    passed.append("fast_lane_drained")

    run = github.run(run_id)
    core._refuse(not isinstance(run, dict) or run.get("id") != run_id, "run readback mismatch")
    passed.append("run_readback")
    head = run.get("head_sha")
    core._refuse(not isinstance(head, str) or len(head) != 40, "run head refused")
    content = github.file_at(gates.WORKFLOW_PATH, head)
    core._refuse(not isinstance(content, bytes) or not content, "workflow file unavailable")
    passed.append("workflow_at_head")
    return {"status": STATUS, "run_id": run_id, "checks": list(passed)}
