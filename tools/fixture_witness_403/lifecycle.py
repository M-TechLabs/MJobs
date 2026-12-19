"""Pure, dormant lifecycle planning for the #403 witness.

Every function is side-effect free. Callers must pass observed facts explicitly;
nothing here discovers Docker, Redis or the filesystem.
"""
import re

from . import pins

RUN_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")


class WitnessRefused(RuntimeError):
    """Raised for every fail-closed condition."""


def preflight(*, archive_sha256, archive_bytes, manifest_sha256, image_id, selector, runner):
    """Refuse unless every pin matches exactly and the runner dependency is reviewed."""
    if archive_sha256 != pins.ARCHIVE_SHA256 or archive_bytes != pins.ARCHIVE_BYTES:
        raise WitnessRefused("archive pin mismatch")
    if manifest_sha256 != pins.ARCHIVE_MANIFEST_SHA256:
        raise WitnessRefused("archive manifest pin mismatch")
    if not isinstance(image_id, str) or not IMAGE_ID_RE.fullmatch(image_id) or image_id != pins.REDIS_IMAGE_ID:
        raise WitnessRefused("redis image pin mismatch")
    if selector != pins.SELECTOR:
        raise WitnessRefused("selector pin mismatch")
    if runner.get("status") != "PINNED" or not runner.get("digest"):
        raise WitnessRefused("runner dependency pin pending; fail closed")
    return True


def new_plan(run_id, created_epoch):
    """Derive names, labels and the TTL/cleanup-reserve window for one run."""
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise WitnessRefused("run id must be 32 lowercase hex characters")
    expiry = int(created_epoch) + pins.TTL_SECONDS
    labels = {
        pins.LABEL_RUN: run_id,
        pins.LABEL_OWNER: pins.OWNER_VALUE,
        pins.LABEL_EXPIRY: str(expiry),
    }
    return {
        "run_id": run_id,
        "labels": labels,
        "redis_name": "mjobs-403-witness-redis-" + run_id,
        "runner_name": "mjobs-403-witness-runner-" + run_id,
        "expiry": expiry,
        "reserve_start": expiry - pins.CLEANUP_RESERVE_SECONDS,
    }


def redis_run_args(plan):
    """Fixed argv for the isolated Redis container. No ports, no volumes, no pull, no shell."""
    args = [
        "run", "--detach", "--pull", "never",
        "--name", plan["redis_name"],
        "--network", "none",
        "--read-only",
        "--tmpfs", "/data:rw,noexec,nosuid,size=" + pins.REDIS_TMPFS_SIZE + ",mode=1777",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--memory", pins.REDIS_MEMORY,
        "--pids-limit", pins.REDIS_PIDS,
        "--restart", "no",
    ]
    for key in sorted(plan["labels"]):
        args += ["--label", key + "=" + plan["labels"][key]]
    args += [
        pins.REDIS_IMAGE_ID,
        "redis-server", "--save", "", "--appendonly", "no",
        "--bind", "127.0.0.1", "--port", "6379", "--dir", "/data",
    ]
    return args


def expected_readback():
    """Config values that must be observed before the witness may start."""
    return {"appendonly": "no", "save": "", "dir": "/data"}


def verify_readback(observed):
    expected = expected_readback()
    for key, value in expected.items():
        if observed.get(key) != value:
            raise WitnessRefused("redis readback mismatch for " + key)
    return True


def runner_run_args(plan, runner_pin):
    """Runner argv exists only after a reviewed runner pin; otherwise it refuses."""
    if runner_pin.get("status") != "PINNED" or not runner_pin.get("digest"):
        raise WitnessRefused("runner dependency pin pending; fail closed")
    return [
        "run", "--detach", "--pull", "never",
        "--name", plan["runner_name"],
        "--network", "container:" + plan["redis_name"],
        "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--restart", "no",
        runner_pin["digest"],
    ]


def ownership_rows_ok(rows, plan):
    """Every listed container must carry exactly this run's labels and names."""
    allowed_names = {"/" + plan["redis_name"], "/" + plan["runner_name"]}
    for row in rows:
        labels = row.get("Labels") or {}
        for key, value in plan["labels"].items():
            if labels.get(key) != value:
                raise WitnessRefused("cleanup refused: unowned or mismatched container")
        if row.get("Name") not in allowed_names:
            raise WitnessRefused("cleanup refused: unexpected container name")
    ids = [row["Id"] for row in rows]
    if len(set(ids)) != len(ids):
        raise WitnessRefused("cleanup refused: duplicate container identity")
    return ids


def cleanup_targets(listing_rows, plan):
    """Owned IDs only. An empty listing is a valid, already-clean state."""
    return ownership_rows_ok(listing_rows, plan)


def ttl_state(now_epoch, plan):
    if now_epoch < plan["reserve_start"]:
        return "ACTIVE"
    if now_epoch < plan["expiry"]:
        return "RESERVE"
    return "EXPIRED"
