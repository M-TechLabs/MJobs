"""Read-only admission and timing evidence for the B1 ephemeral runner pool.

This tool never registers runners, starts containers, changes routing or reads
credentials. A successful capacity check is not image/isolation qualification.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from proxy_contract import IMAGE, SHARED_DECISION, reference

GIB = 1024 ** 3
LABELS = ["self-hosted", "linux", "x64", "mjobs-local-pr", "mjobs-local-pool"]
HOSTED_ONLY = ["connected-acceptance.yml", "release.yml"]
# Existing integration/workload image is explicitly incompatible with this pool's
# read-only-rootfs contract; runtime exit 0 did not prove Runner.Listener started.
INCOMPATIBLE_RUNNER_IMAGE = "sha256:20700fe77dabb072a0cb49c723e54b9a26c2057c20416843063a72995445aaf2"


def capacity(info: dict, containers: list[dict], *, slots: int = 2,
             cpus: float = 1, memory_gib: float = 2,
             shared_proxy_id: str | None = None) -> dict:
    """Budget against the Docker VM, including every existing running container.

    An unlimited incumbent fails closed: observed RSS/CPU samples are not a
    resource reservation. Memory is the cgroup total, including tmpfs pages.
    Dylan approved 1.5 daemon CPUs, four GiB reserve and one 0.5 CPU/256 MiB
    shared proxy. An optional exact ID accounts for an already-running proxy
    once, only after image, owner label and resource readback match. This is
    arithmetic, not authenticated ownership or network qualification. The live
    CLI does not accept this input until a trusted ownership adapter is reviewed.
    Every incumbent remains in reservations, including the matched proxy.
    """
    if type(slots) is not int or not 2 <= slots <= 4:
        raise ValueError("pool size must be 2 through 4")
    if (type(cpus) not in (int, float) or type(memory_gib) not in (int, float)
            or not 0 < cpus <= 2 or not 0 < memory_gib <= 3):
        raise ValueError("invalid per-slot resource limits")
    errors = []
    proxy_accounted = False
    if shared_proxy_id is not None:
        if not isinstance(shared_proxy_id, str) or not re.fullmatch(r"[0-9a-f]{64}", shared_proxy_id):
            raise ValueError("full shared proxy container ID required")
        matches = [c for c in containers if c.get("Id") == shared_proxy_id]
        if len(matches) == 1:
            proxy = matches[0]
            host = proxy.get("HostConfig", {})
            labels = proxy.get("Config", {}).get("Labels") or {}
            proxy_accounted = (
                proxy.get("State", {}).get("Running") is True
                and proxy.get("Image") == IMAGE
                and all(labels.get(k) == v for k, v in reference()["owner_labels"].items())
                and host.get("NanoCpus") == 500_000_000
                and host.get("Memory") == SHARED_DECISION["shared_proxy_memory_bytes"]
                and host.get("MemorySwap") == SHARED_DECISION["shared_proxy_memory_bytes"])
        if not proxy_accounted:
            errors.append("shared proxy exact-ID resource readback mismatch")
    if info.get("OSType") != "linux" or info.get("Architecture") not in {"x86_64", "amd64"}:
        errors.append("Docker must be linux/amd64")
    reserved_cpu = SHARED_DECISION["daemon_reserve_cpus"]
    reserved_memory = 4 * GIB
    running = 0
    for container in containers:
        if not container.get("State", {}).get("Running"):
            continue
        running += 1
        host = container.get("HostConfig", {})
        nano = host.get("NanoCpus", 0)
        quota, period = host.get("CpuQuota", 0), host.get("CpuPeriod", 0)
        cpu_limit = nano / 1e9 if nano > 0 else (quota / period if quota > 0 and period > 0 else 0)
        memory_limit = host.get("Memory", 0)
        if cpu_limit <= 0 or memory_limit <= 0:
            errors.append("existing running container has unbounded CPU or memory")
        reserved_cpu += max(0, cpu_limit)
        reserved_memory += max(0, memory_limit)
    total_cpu = info.get("NCPU", 0)
    total_memory = info.get("MemTotal", 0)
    requested_cpu = slots * cpus + SHARED_DECISION["shared_proxy_cpus"]
    requested_memory = int(slots * memory_gib * GIB) + SHARED_DECISION["shared_proxy_memory_bytes"]
    if proxy_accounted:
        requested_cpu -= SHARED_DECISION["shared_proxy_cpus"]
        requested_memory -= SHARED_DECISION["shared_proxy_memory_bytes"]
    if requested_cpu + reserved_cpu > total_cpu:
        errors.append("pool plus reservations exceeds Docker CPU allocation")
    if requested_memory + reserved_memory > total_memory:
        errors.append("pool plus reservations exceeds Docker memory allocation")
    return {"status": "BLOCKED_ENVIRONMENT" if errors else "CAPACITY_ONLY_PASS",
            "slots": slots, "max_slots": 4, "docker_cpus": total_cpu,
            "docker_memory_bytes": total_memory, "existing_running_containers": running,
            "requested_cpus": requested_cpu, "requested_memory_bytes": requested_memory,
            "runner_cpus": slots * cpus, "runner_memory_bytes": int(slots * memory_gib * GIB),
            "daemon_reserve_cpus": SHARED_DECISION["daemon_reserve_cpus"],
            "shared_proxy_cpus": SHARED_DECISION["shared_proxy_cpus"],
            "shared_proxy_memory_bytes": SHARED_DECISION["shared_proxy_memory_bytes"],
            "shared_proxy_accounting": "IN_EXISTING_RESERVATIONS" if proxy_accounted else "ADDITIONAL_RESERVATION",
            "ownership_qualification": "NOT_VERIFIED",
            "slot_decision": "APPROVED_TWO_SLOTS" if slots == 2 else "NEW_DECISION_REQUIRED",
            "reserved_cpus": reserved_cpu, "reserved_memory_bytes": reserved_memory,
            "errors": sorted(set(errors))}


def configuration(path: Path) -> dict:
    """Strict candidate configuration; placeholders cannot admit a live job."""
    config = json.loads(path.read_text(encoding="utf-8"))
    expected = {"version", "slots", "max_slots", "cpus", "memory_gib", "pids_limit",
                "job_ttl_seconds", "runner_image_id", "proxy_image_id", "contract_sha256", "source_sha",
                "shared_pair_decision"}
    if not isinstance(config, dict) or set(config) != expected or config["version"] != 2:
        raise ValueError("unexpected pool configuration schema")
    if (json.dumps(config["shared_pair_decision"], sort_keys=True, allow_nan=False)
            != json.dumps(SHARED_DECISION, sort_keys=True) or config["slots"] != 2):
        raise ValueError("explicit two-slot shared-pair decision required")
    if (config["source_sha"] is not None
            and (not isinstance(config["source_sha"], str)
                 or not re.fullmatch(r"[0-9a-f]{40}", config["source_sha"]))):
        raise ValueError("exact qualified source SHA required")
    if config["runner_image_id"] is not None and config["source_sha"] is None:
        raise ValueError("runner pin requires a reviewed source binding")
    if config["runner_image_id"] == INCOMPATIBLE_RUNNER_IMAGE:
        raise ValueError("integration workload image is not a read-only ephemeral JIT runner")
    if (type(config["max_slots"]) is not int or not 2 <= config["max_slots"] <= 4
            or type(config["slots"]) is not int or not 2 <= config["slots"] <= config["max_slots"]):
        raise ValueError("invalid configured slot bounds")
    capacity({"OSType": "linux", "Architecture": "amd64"}, [], slots=config["slots"],
             cpus=config["cpus"], memory_gib=config["memory_gib"])
    if (type(config["pids_limit"]) is not int or not 64 <= config["pids_limit"] <= 512
            or type(config["job_ttl_seconds"]) is not int
            or not 60 <= config["job_ttl_seconds"] <= 3600):
        raise ValueError("invalid PID or lifetime bounds")
    for key in ("runner_image_id", "proxy_image_id", "contract_sha256"):
        value = config[key]
        pattern = r"sha256:[0-9a-f]{64}" if key.endswith("image_id") else r"[0-9a-f]{64}"
        if value is not None and (not isinstance(value, str) or not re.fullmatch(pattern, value)):
            raise ValueError("image and contract dependencies require immutable digests")
    return config


def stamp(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    return result


def timing(run: dict, jobs: list[dict]) -> dict:
    """Record API job durations; never equate them with test execution time.

    Queue delay requires job.created_at. run.created_at is not a substitute
    because a job may wait for dependencies long before it becomes runnable.
    Missing runner assignment/steps cannot produce a local timing sample.
    """
    samples = []
    for job in jobs:
        labels = job.get("labels", [])
        executor = ("local" if "self-hosted" in labels else "hosted"
                    if any(label in {"ubuntu-24.04", "ubuntu-latest", "windows-latest"}
                           for label in labels) else "unknown")
        assigned = bool(job.get("runner_id")) and bool(job.get("steps"))
        started, finished = job.get("started_at"), job.get("completed_at")
        duration = None
        queue = None
        if assigned and started and finished and job.get("status") == "completed":
            duration = (stamp(finished) - stamp(started)).total_seconds()
            if duration < 0:
                raise ValueError("job finished before it started")
            if job.get("created_at"):
                queue = (stamp(started) - stamp(job["created_at"])).total_seconds()
                if queue < 0:
                    raise ValueError("job started before it was created")
        samples.append({"job_id": job["id"], "name": job["name"],
                        "executor": executor,
                        "conclusion": job.get("conclusion"), "assigned": assigned,
                        "job_wall_seconds": duration, "job_queue_seconds": queue,
                        "queue_status": "MEASURED" if queue is not None else "NOT_MEASURED"})
    return {"run_id": run["id"], "head_sha": run["head_sha"],
            "run_attempt": run.get("run_attempt"), "workflow_path": run.get("path"),
            "samples": samples,
            "comparison": "NOT_RUN: paired equal-source/equal-workload samples required"}


def read_json(command: list[str]):
    result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        # Do not forward CLI error text: Docker/GitHub diagnostics can carry secrets.
        raise RuntimeError(f"read-only {command[0]} query failed (exit {result.returncode})")
    return json.loads(result.stdout)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    preflight = sub.add_parser("preflight")
    preflight.add_argument("--config", type=Path, default=Path(__file__).with_name("candidate.json"))
    measurements = sub.add_parser("measure")
    measurements.add_argument("--run-id", type=int, required=True)
    args = parser.parse_args()
    if args.command == "preflight":
        config = configuration(args.config)
        info = read_json(["docker", "info", "--format", "{{json .}}"])
        listed = subprocess.run(["docker", "ps", "-q", "--no-trunc"], capture_output=True,
                                text=True, timeout=30, check=True).stdout.split()
        containers = read_json(["docker", "inspect", *listed]) if listed else []
        # Recheck inventory to detect concurrent starts/stops instead of certifying a stale budget.
        after = subprocess.run(["docker", "ps", "-q", "--no-trunc"], capture_output=True,
                               text=True, timeout=30, check=True).stdout.split()
        if sorted(after) != sorted(listed):
            raise RuntimeError("Docker inventory changed during preflight; no admission")
        report = capacity(info, containers, slots=config["slots"], cpus=config["cpus"],
                          memory_gib=config["memory_gib"])
        report["max_slots"] = config["max_slots"]
        report["capacity_status"] = report["status"]
        if report["status"] == "CAPACITY_ONLY_PASS":
            report["status"] = "BLOCKED_DEPENDENCY"
        report["dependencies"] = {key: "PINNED_NOT_VERIFIED" if config[key] else "MISSING"
                                  for key in ("runner_image_id", "proxy_image_id", "contract_sha256")}
        report.update({"activation": "OFF", "labels_required": LABELS,
                       "hosted_only_workflows": HOSTED_ONLY,
                       "candidate_source_sha": config["source_sha"],
                       "remaining_gates": ["artifact binding and local image readback via launcher preflight",
                                           "fast lane drained and torn down; no simultaneous B1 activation",
                                           "reviewed PR1903 input adapter and trusted operator receipt",
                                           "qualified bounded writable runtime contract",
                                           "trusted shared-pair ownership, operator release and job attribution receipts",
                                           "operator-approved registration and lifecycle",
                                           "fresh independent exact-head review"]})
    else:
        if args.run_id <= 0:
            parser.error("run ID must be positive")
        endpoint = f"repos/M-TechLabs/MJobs/actions/runs/{args.run_id}"
        run = read_json(["gh", "api", endpoint])
        pages = read_json(["gh", "api", "--paginate", "--slurp", endpoint + "/jobs?filter=latest&per_page=100"])
        report = timing(run, [job for page in pages for job in page["jobs"]])
    report["observed_at"] = datetime.now(UTC).isoformat()
    print(json.dumps(report, indent=2))
    # No candidate can authorize activation: image/network/lifecycle gates are external.
    return 2 if args.command == "preflight" else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
        raise SystemExit(f"BLOCKED_SOURCE: {type(exc).__name__}; no activation performed") from None
