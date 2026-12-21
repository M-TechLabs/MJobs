"""Construct matching routing values for the operator-controlled MJobs benchmark."""

import re


BENCHMARK_LABEL = "mjobs-shard-benchmark"
ROUTE_PREFIX = "mjobs-shard-route-"
STABLE_LABELS = frozenset({"self-hosted", "linux", "x64", BENCHMARK_LABEL})


def routing_labels(route: str) -> list[str]:
    if not re.fullmatch(rf"{ROUTE_PREFIX}[0-9a-f]{{32}}", route):
        raise ValueError("Invalid benchmark routing label")
    return sorted(STABLE_LABELS | {route})


def dispatch_inputs(route: str, mode: str, runner_names: list[str]) -> dict[str, str]:
    routing_labels(route)
    expected_count = {"single": 1, "pair": 2}.get(mode)
    if (expected_count != len(runner_names) or len(set(runner_names)) != expected_count
            or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name) for name in runner_names)):
        raise ValueError("Invalid benchmark runner name list")
    return {"runner_label": route, "shard_mode": mode, "expected_runners": ",".join(runner_names)}
