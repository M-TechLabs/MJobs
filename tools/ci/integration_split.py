"""Exact, isolated scheduling of expensive integration cases; never shorten their waits."""
from __future__ import annotations

from pathlib import Path

RECOVERY_FILE = 'tests/integration/test_rq_workhorse_recovery.py'
RECOVERY_CLASS = 'RqWorkhorseRecoveryTests'
RECOVERY_CASES = (
    'test_abandoned_execution_maintenance_redelivers_to_fresh_production_workhorse',
    'test_abandoned_mock_submit_with_unavailable_receipt_remains_uncertain_without_resubmission',
)

# Stage 3: the nine integration tests that spend most of their wall time waiting
# for real clocks, leases and RQ hard timeouts. They are scheduled as exact
# nodes and run beside the other tests in their shard; no wait or timeout is
# shortened.
CLOCK_FILES: dict[str, tuple[str, ...]] = {
    RECOVERY_FILE: (
        f'{RECOVERY_FILE}::{RECOVERY_CLASS}::{RECOVERY_CASES[0]}',
        f'{RECOVERY_FILE}::{RECOVERY_CLASS}::{RECOVERY_CASES[1]}',
        f'{RECOVERY_FILE}::{RECOVERY_CLASS}::test_frozen_workhorse_timeout_reaps_captured_browser_descendants',
        f'{RECOVERY_FILE}::{RECOVERY_CLASS}::test_frozen_mock_browser_timeout_reaps_captured_descendants',
    ),
    'tests/integration/test_rq_ack_redis_reconnect_sustain_009.py': (
        'tests/integration/test_rq_ack_redis_reconnect_sustain_009.py::RqAckRedisReconnectRecoveryTests::'
        'test_proxy_disconnect_natural_expiry_reclaims_and_fences_stale_attempt',
        'tests/integration/test_rq_ack_redis_reconnect_sustain_009.py::RqAckRedisReconnectRecoveryTests::'
        'test_terminal_commit_before_rq_ack_is_idempotent_after_natural_retry',
    ),
    'tests/integration/test_source_trust_construction_recovery_004.py': (
        'tests/integration/test_source_trust_construction_recovery_004.py::SourceTrustConstructionRecovery004Tests::'
        'test_cold_ssl_constructor_is_hard_timed_out_then_durably_requeued',
    ),
    'tests/integration/test_discover_workhorse_deadline_403.py': (
        'tests/integration/test_discover_workhorse_deadline_403.py::TestDiscoverWorkhorseDeadline::'
        'test_rq_timeout_signal_maps_to_durable_discover_failure',
    ),
    'tests/integration/test_company_monitoring_policy_transport.py': (
        'tests/integration/test_company_monitoring_policy_transport.py::CompanyMonitoringPolicyTransportTests::'
        'test_real_tls_floor_fifteen_rpm_five_samples_save_receipt',
    ),
}
SPLIT_NODES = tuple(node for nodes in CLOCK_FILES.values() for node in nodes)
SPLIT_IDENTITIES = {
    (f'{node.split("::", 1)[0].removesuffix(".py").replace("/", ".")}.'
     f'{node.split("::")[1]}', node.split("::")[2]): node
    for node in SPLIT_NODES
}
SPLIT_FILES = CLOCK_FILES

# Files whose entire test inventory consists of the scheduled split nodes.
# Only these files may legitimately produce a collection-only remainder target
# with an empty selected/completed set when sibling shards own the split nodes.
# Mixed files always contain non-split tests and must never be accepted empty.
SPLIT_ONLY_FILES = frozenset({
    'tests/integration/test_rq_ack_redis_reconnect_sustain_009.py',
    'tests/integration/test_source_trust_construction_recovery_004.py',
    'tests/integration/test_discover_workhorse_deadline_403.py',
})

# Conservative fallbacks only used if a refreshed profile omits a node. The
# committed profile records every split node's measured duration.
DEFAULT_CASE_SECONDS = {
    SPLIT_NODES[0]: 152.0,
    SPLIT_NODES[1]: 152.0,
    SPLIT_NODES[2]: 92.0,
    SPLIT_NODES[3]: 33.0,
    SPLIT_NODES[4]: 183.0,
    SPLIT_NODES[5]: 183.0,
    SPLIT_NODES[6]: 92.0,
    SPLIT_NODES[7]: 31.0,
    SPLIT_NODES[8]: 31.0,
}


def target_weights(files: list[str], timings: dict[str, float],
                   case_timings: dict[str, float]) -> tuple[list[str], dict[str, float]]:
    """Keep every whole-file remainder; schedule known expensive cases independently."""
    targets = list(files)
    weights = dict(timings)
    for file in files:
        nodes = SPLIT_FILES.get(file)
        if not nodes:
            continue
        node_weights = {
            node: case_timings.get(node, DEFAULT_CASE_SECONDS[node])
            for node in nodes
        }
        targets.extend(nodes)
        weights.update(node_weights)
        original = timings.get(file)
        if isinstance(original, (int, float)) and not isinstance(original, bool):
            weights[file] = max(0.001, original - sum(node_weights.values()))
    return targets, weights


def invocation(targets: list[str]) -> tuple[list[str], list[str]]:
    """A shard owning a file remainder runs the file minus exactly unowned split nodes."""
    selected = set(targets)
    paths = [
        target for target in targets
        if not (target in SPLIT_NODES and target_file(target) in selected)
    ]
    excluded = [
        node for node in SPLIT_NODES
        if target_file(node) in selected and node not in selected
    ]
    return paths, excluded


def target_for_case(file: str, classname: str, name: str) -> str:
    return SPLIT_IDENTITIES.get((classname, name), file)


def target_file(target: str) -> str:
    return Path(target.split('::', 1)[0]).as_posix()
