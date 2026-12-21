"""Fixed allowlisted current-protected-main workload for the local runner fleet."""
from __future__ import annotations

import re


WORKFLOW_FILE = "local-runner-main-integration.yml"
WORKLOAD_REPOSITORY = "M-TechLabs/MJobs"
WORKLOAD_REF = "refs/heads/main"
WORKLOAD_REF_FULL = (
    f"{WORKLOAD_REPOSITORY}/.github/workflows/{WORKFLOW_FILE}@{WORKLOAD_REF}"
)
WORKLOAD_LABEL = "mjobs-current-main-integration"
ROUTE_PREFIX = "mjobs-main-route-"
WORKLOAD_SOURCE = "/opt/mjobs-main-integration/source"
WORKLOAD_CHROMIUM = "/opt/mjobs-main-integration/chromium"
WORKLOAD_SHARD_COUNT = 8
WORKLOAD_SHARDS = (1, 2)
WORKLOAD_RUNNER_COUNT = 2


def routing_labels(route: str) -> list[str]:
    if not re.fullmatch(rf"{ROUTE_PREFIX}[0-9a-f]{{32}}", route):
        raise ValueError("Invalid current-main workload routing label")
    return sorted({"self-hosted", "linux", "x64", WORKLOAD_LABEL, route})


def dispatch_inputs(route: str, main_sha: str, runner_names: list[str]) -> dict[str, str]:
    routing_labels(route)
    if not re.fullmatch(r"[0-9a-f]{40}", main_sha):
        raise ValueError("Invalid exact protected-main SHA")
    if (
        len(runner_names) != WORKLOAD_RUNNER_COUNT
        or len(set(runner_names)) != WORKLOAD_RUNNER_COUNT
        or any(
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name)
            for name in runner_names
        )
    ):
        raise ValueError("Invalid workload runner name pair")
    return {
        "runner_label": route,
        "expected_main_sha": main_sha,
        "expected_runners": ",".join(runner_names),
    }
