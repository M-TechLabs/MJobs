"""Validate the job-written pilot receipt (runner owner contract v1). Pure.

The listener writes the receipt from the host's result record, but the file and
artifact remain job-side, and the executor output behind the result shares a UID
with the tests. So they are claims. GitHub's artifact record only shows which bytes that run stored.
Acceptance means the claims agree with what the host observed; no status is a
PASS. GitHub marks digest, workflow_run and the timestamps nullable, so a null
quarantines. The record carries no run attempt: only the name does.
"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
import zlib

from tools.local_runner import activation_receipts as core
from tools.local_runner import pilot_gates as gates
from tools.local_runner.activation_receipts import ReceiptRefused

CONTAINER_PATH = "/work/listener/_work/_b1-receipt/b1-pilot-receipt.json"
FILE_NAME = "b1-pilot-receipt.json"
KIND = "b1-pilot-job-receipt"
MAX_JSON_BYTES = 16384
MAX_ZIP_BYTES = 32768
STATUSES = ("EXECUTED_PENDING_COMPARISON", "FAIL_TESTS", "FAIL_SETUP", "REFUSED")
REASONS = (None, "admission", "identity", "replay", "deadline", "setup", "tests")
_HEX = {"generation": 32, "workflow_head_sha": 40, "workflow_blob_sha": 40,
        "requested_sha": 40, "source_tree": 40, "release_sha256": 64, "binding_sha256": 64,
        "runtime_report_sha256": 64, "outcomes_sha256": 64}
_POSITIVE = ("run_id", "run_attempt", "job_id")
IDENTITY = ("generation", "slot", "shard", *_POSITIVE, "workflow_head_sha",
            "workflow_blob_sha", "requested_sha", "source_tree", "release_sha256",
            "binding_sha256")
KEYS = frozenset({"schema_version", "kind", "status", "reason", "test_exit",
                  "runtime_report_sha256", "outcomes_sha256", *IDENTITY})


def artifact_name(run_id: int, run_attempt: int, shard: int) -> str:
    return f"b1-pilot-receipt-{run_id}-{run_attempt}-shard-{shard}"


def parse(raw: object) -> dict:
    """Schema only: exactly one object with the exact keys and value shapes."""
    core._refuse(not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_JSON_BYTES,
                 "job receipt missing or oversized")
    value = core.load_receipt(raw)
    core._refuse(set(value) != KEYS or type(value["schema_version"]) is not int
                 or value["schema_version"] != 1 or value["kind"] != KIND,
                 "job receipt schema mismatch")
    core._refuse(value["status"] not in STATUSES or value["reason"] not in REASONS,
                 "job receipt status or reason unknown")
    valid = all(value[key] is None or core._hex(value[key], size) for key, size in _HEX.items())
    valid &= all(value[key] is None or gates._positive(value[key]) for key in _POSITIVE)
    for key, allowed in (("slot", tuple(gates.SHARDS)), ("shard", tuple(gates.SHARDS.values()))):
        valid &= value[key] is None or (type(value[key]) is int and value[key] in allowed)
    valid &= value["test_exit"] is None or type(value["test_exit"]) is int
    core._refuse(not valid, "job receipt field malformed")
    core._refuse(value["status"] == "REFUSED" and value["reason"] == "admission"
                 and any(value[key] is not None for key in IDENTITY),
                 "unadmitted receipt must not carry identity")
    return value


def select_artifact(listing: object, *, name: str, run_id: int, head_sha: str,
                    repository_id: int, now: float) -> dict:
    """The single record for this name from the run's artifact list."""
    records = listing.get("artifacts") if isinstance(listing, dict) else None
    core._refuse(not isinstance(records, list) or len(records) != 1
                 or type(listing.get("total_count")) is not int or listing["total_count"] != 1
                 or not isinstance(records[0], dict), "exactly one artifact record required")
    record = records[0]
    run = record.get("workflow_run")
    core._refuse(
        record.get("name") != name or not gates._positive(record.get("id"))
        or not isinstance(run, dict) or not gates._positive(repository_id)
        or type(run.get("id")) is not int or run["id"] != run_id
        or run.get("head_sha") != head_sha or run.get("head_branch") != "main"
        or any(type(run.get(key)) is not int or run[key] != repository_id
               for key in ("repository_id", "head_repository_id")),
        "artifact belongs to another run")
    core._timestamp(record.get("created_at"))
    core._timestamp(record.get("updated_at"))
    core._refuse(record.get("expired") is not False
                 or not now < core._timestamp(record.get("expires_at")), "artifact expired")
    size, digest = record.get("size_in_bytes"), record.get("digest")
    core._refuse(type(size) is not int or not 0 < size <= MAX_ZIP_BYTES,
                 "artifact size refused")
    core._refuse(not isinstance(digest, str) or not digest.startswith("sha256:")
                 or not core._hex(digest[7:], 64), "artifact digest required")
    return record


def read_archive(data: object, record: dict) -> bytes:
    """Check the whole ZIP against the API record, then read one entry in memory."""
    core._refuse(not isinstance(data, bytes) or len(data) != record["size_in_bytes"]
                 or "sha256:" + hashlib.sha256(data).hexdigest() != record["digest"],
                 "artifact bytes differ from API record")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            core._refuse(
                len(entries) != 1 or entries[0].orig_filename != FILE_NAME
                or entries[0].flag_bits & 1 or entries[0].file_size > MAX_JSON_BYTES
                or entries[0].compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED),
                "artifact archive layout refused")
            with archive.open(entries[0]) as handle:
                raw = handle.read(MAX_JSON_BYTES + 1)
    except ReceiptRefused:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError,
            ValueError, OSError):
        raise ReceiptRefused("malformed artifact archive") from None
    core._refuse(len(raw) != entries[0].file_size, "artifact archive layout refused")
    return raw


def runtime_report(raw: object) -> dict:
    """Bounded strict parse of the copied runtime.json."""
    core._refuse(not isinstance(raw, bytes) or not 0 < len(raw) <= 1024**2,
                 "runtime report missing or oversized")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=core._unique,
                           parse_constant=core._constant)
    except ReceiptRefused:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ReceiptRefused("malformed runtime report") from None
    core._refuse(not isinstance(value, dict), "runtime report object required")
    return value


def match(*, artifact_bytes: bytes, container_bytes: object, lease: dict,
          attribution: dict, checkout: dict, result: dict, conclusion: str) -> dict:
    """Compare the listener's receipt with the host's own records. Refusal quarantines.

    result is the record the host delivered to the listener.
    """
    core._refuse(artifact_bytes != container_bytes, "artifact differs from container copy")
    value = parse(artifact_bytes)
    status = value["status"]
    core._refuse(status not in ("EXECUTED_PENDING_COMPARISON", "FAIL_TESTS"),
                 "job reports no completed test run")
    expected = {
        "generation": lease["generation"], "slot": attribution["slot"],
        "shard": attribution["shard"], "run_id": lease["run_id"],
        "run_attempt": lease["run_attempt"], "job_id": attribution["job_id"],
        "workflow_head_sha": lease["workflow_head_sha"],
        "workflow_blob_sha": lease["workflow_blob_sha"], "requested_sha": checkout["app_sha"],
        "source_tree": checkout["source_tree"], "release_sha256": lease["release_sha256"],
        "binding_sha256": lease["binding_sha256"],
        **{key: result[key] for key in
           ("status", "test_exit", "runtime_report_sha256", "outcomes_sha256")},
    }
    core._refuse(any(value[key] != item for key, item in expected.items()),
                 "job receipt differs from host records")
    passed = status == "EXECUTED_PENDING_COMPARISON"
    core._refuse(
        value["test_exit"] is None or (value["test_exit"] == 0) is not passed
        or value["reason"] not in ((None,) if passed else (None, "tests"))
        or conclusion != ("success" if passed else "failure")
        or value["runtime_report_sha256"] is None or value["outcomes_sha256"] is None,
        "job receipt contradicts itself or the job")
    return {"source": "job-written", "status": status, "test_exit": value["test_exit"],
            "receipt_sha256": hashlib.sha256(artifact_bytes).hexdigest(),
            "outcomes_sha256": value["outcomes_sha256"], "live_proof": gates.NOT_PROVEN}
