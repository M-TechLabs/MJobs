"""Read-only B1 launcher planning and artifact readback. Activation is HOLD.

No registration, credential intake or Docker mutation is exposed. The reviewed
image-input qualification dependency is injected, never imported from an open PR.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Protocol

from admission import configuration, read_json
from lifecycle import Held
from proxy_contract import IMAGE, reference

ROOT = Path(__file__).resolve().parents[3]
POOL = Path(__file__).resolve().parent


class InputQualification(Protocol):
    def verify(self, *, root: Path, source_sha: str, binding: dict) -> dict:
        """Verify trusted operator receipt and current inputs; no activation.

        Implement only after PR #1903's final reviewed API is integrated. The
        implementation owns PASS provenance and must reject missing/changed
        operator inputs. A recipe match alone cannot implement this contract.
        """


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def git_blob(root: Path, commit: str, path: str) -> bytes:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise Held("full source commit required")
    result = subprocess.run(["git", "-C", str(root), "show", f"{commit}:{path}"],
                            capture_output=True, timeout=30, check=False)
    if result.returncode:
        raise Held("immutable evidence unavailable")
    return result.stdout


def verify_binding(config: dict, *, root=ROOT, pool=POOL) -> dict:
    raw = (pool / "artifact-binding.json").read_bytes()
    if digest(raw) != config["contract_sha256"]:
        raise Held("artifact binding changed")
    binding = json.loads(raw)
    if (binding["schema_version"] != 1 or binding["activation"] != "HOLD"
            or binding["scope"] != "artifact-binding-only"
            or binding["qualified_combined_pool_contract"] is not False
            or binding["proxy_scope"] != "shared-workload-pair"
            or binding["runner_source_commit"] != config["source_sha"]
            or binding["runner_image_id"] != config["runner_image_id"]
            or binding["proxy_image_id"] != config["proxy_image_id"]
            or binding["proxy_image_id"] != IMAGE):
        raise Held("artifact binding mismatch")
    evidence = binding["runner_receipt"]
    receipt_raw = git_blob(root, config["source_sha"], evidence["path"])
    if digest(receipt_raw) != evidence["sha256"]:
        raise Held("runner evidence mismatch")
    receipt = json.loads(receipt_raw)
    if (receipt["summary"]["verdict"] != "PASS_LOCAL_CONTRACTS"
            or receipt["summary"]["failed"] != 0
            or receipt["metadata"]["image_id"] != config["runner_image_id"]
            or receipt["metadata"]["recipe_hashes"] != binding["recipe_hashes"]):
        raise Held("runner qualification mismatch")
    if set(binding["recipe_hashes"]) != {"Dockerfile", "entrypoint.py", "jit_config.py", "qualify.py"}:
        raise Held("recipe set mismatch")
    for name, expected in binding["recipe_hashes"].items():
        path = "infra/local-runner/jit-runner/" + name
        current = root / path
        if (current.is_symlink() or digest(current.read_bytes()) != expected
                or digest(git_blob(root, config["source_sha"], path)) != expected):
            raise Held("qualified image inputs changed; requalify")
    proxy = binding["proxy_receipt"]
    proxy_raw = git_blob(root, proxy["commit"], proxy["path"])
    if digest(proxy_raw) != proxy["sha256"]:
        raise Held("proxy evidence mismatch")
    if json.loads(proxy_raw)["proxy_image"]["image_id"] != config["proxy_image_id"]:
        raise Held("proxy image binding mismatch")
    return binding


def verify_image(image: dict, *, image_id: str, user: str, entrypoint: list[str]):
    cfg = image["Config"]
    if (image["Id"] != image_id or image["Os"] != "linux"
            or image["Architecture"] != "amd64" or cfg["User"] != user
            or cfg["Entrypoint"] != entrypoint or cfg.get("Cmd")
            or cfg.get("Volumes") or cfg.get("ExposedPorts")):
        raise Held("local immutable image readback mismatch")


def runner_arguments(config: dict, *, network_id: str, lease_key: str) -> list[str]:
    """Reviewable create plan only, never execute it from this module."""
    if not re.fullmatch(r"[0-9a-f]{64}", network_id) or not re.fullmatch(r"[0-9a-f]{32}", lease_key):
        raise Held("exact network and lease identity required")
    if (config["cpus"], config["memory_gib"], config["pids_limit"]) != (1, 2, 512):
        raise Held("only qualified runtime sizing supported")
    args = ["docker", "create", "--pull=never", "-i", "--read-only", "--restart=no",
            "--network", network_id, "--cap-drop", "ALL", "--security-opt",
            "no-new-privileges:true", "--user", "1001:1001", "--cpus", "1",
            "--memory", "2g", "--memory-swap", "2g", "--pids-limit", "512",
            "--log-driver=none", "--label", "io.mjobs.pool.lease=" + lease_key]
    for path, execute, size in (("/var/lib/mjobs-jit", "exec", 1024), ("/tmp", "noexec", 64),
                                ("/run", "noexec", 16)):
        args += ["--tmpfs", f"{path}:rw,nosuid,nodev,{execute},uid=1001,gid=1001,mode=0700,size={size}m"]
    for key, value in reference()["runner_proxy_environment"].items():
        args += ["--env", f"{key}={value}"]
    args += ["--env", f"MJOBS_JIT_RUNNER_TIMEOUT_SECONDS={config['job_ttl_seconds']}",
             config["runner_image_id"]]
    return args


def plan(*, qualification: InputQualification | None = None, readback=False) -> dict:
    config = configuration(POOL / "candidate.json")
    binding = verify_binding(config)
    input_status = "BLOCKED_DEPENDENCY"
    if qualification is not None:
        result = qualification.verify(root=ROOT, source_sha=config["source_sha"], binding=binding)
        if (result.get("status") != "INPUTS_MATCH"
                or result.get("activation") != "NOT_AUTHORIZED"):
            raise Held("input qualification refused")
        input_status = "INPUTS_MATCH"
    if readback:
        for image_id, user, entrypoint in (
            (config["runner_image_id"], "1001:1001",
             ["/usr/bin/python3.12", "-I", "-B", "/opt/mjobs/jit/entrypoint.py"]),
            (config["proxy_image_id"], "1002:1002", ["/mjobs-egress-proxy"]),
        ):
            images = read_json(["docker", "image", "inspect", image_id])
            if len(images) != 1:
                raise Held("ambiguous image readback")
            verify_image(images[0], image_id=image_id, user=user, entrypoint=entrypoint)
    return {"activation": "HOLD", "artifact_binding": "MATCH",
            "image_readback": "MATCH" if readback else "NOT_RUN",
            "input_qualification": input_status, "slots": config["slots"],
            "max_slots": config["max_slots"], "source_sha": config["source_sha"],
            "network_scope": binding["proxy_scope"],
            "remaining_gates": ["reviewed PR1903 qualification adapter and trusted operator receipt",
                                "Dylan network ownership decision and isolation qualification",
                                "fresh independent exact-head audit and operator activation release"],
            "runner_create_plan_example": runner_arguments(config, network_id="0" * 64,
                                                           lease_key="0" * 32)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["dry-run", "preflight"])
    args = parser.parse_args()
    try:
        print(json.dumps(plan(readback=args.mode == "preflight"), indent=2))
    except (Held, OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
        print(json.dumps({"activation": "HOLD", "status": "BLOCKED_SOURCE"}))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
