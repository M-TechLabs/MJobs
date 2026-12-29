"""Run owned synthetic verification. No target URL or evidence-file import API.

Exit 0: all connected synthetic checks executed successfully; 1: failure or
blocked admission; 2: dependencies unavailable. These are not deployment health
or whole-product acceptance claims. Runtime readiness remains a separate mode.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from uuid import uuid4

from cli.verification_process import CleanupError, ContainmentUnavailable, OwnedProcess


ROOT = Path(__file__).resolve().parents[1]
CHECKS = (
    "adapter registry", "mock global source", "mock company discovery", "ATS detector",
    "Scoring functional",
    "Document engine healthy", "Browser worker healthy", "Dry-run mode functional",
    "mock application fill", "mock upload", "mock confirmation",
    "duplicate-submission protection", "durable readback",
)
DRY_RUN_CHECKS = tuple(name for name in CHECKS if name not in {
    "mock confirmation", "duplicate-submission protection",
})


def checks_for(mode):
    if mode == "CONNECTED":
        return CHECKS
    if mode == "DRY_RUN":
        return DRY_RUN_CHECKS
    raise ValueError("unsupported verification execution mode")


def validate_connected_timeout(value):
    value = float(value)
    if not math.isfinite(value) or not 1 <= value <= 120:
        raise ValueError("connected timeout must be from 1 through 120 seconds")
    return value


def source_identity():
    """Identify actual inputs, including local edits, not merely the Git HEAD."""
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=5).strip()
    digest = hashlib.sha256()
    for folder in ("cli", "apps/api", "packages", "services", "workers", "fixtures"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            digest.update(path.relative_to(ROOT).as_posix().encode())
            digest.update(b"\0")
            digest.update(path.read_bytes())
    for name in ("requirements.lock", "tests/integration/test_spine.py"):
        digest.update(name.encode())
        digest.update((ROOT / name).read_bytes())
    return revision, digest.hexdigest()


def new_report(invocation_id, revision, source_hash, *, mode="CONNECTED"):
    return {
        "schema_version": 2, "scope": "isolated synthetic FIXTURE; not deployment readiness",
        "execution_mode": mode,
        "invocation_id": invocation_id, "revision": revision, "source_sha256": source_hash,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "external_submission_enabled": False,
        "checks": {name: {"status": "NOT_RUN", "reason": "prerequisite not completed"}
                   for name in checks_for(mode)}, "observations": {},
    }


def validate_report(report, expected, *, pid):
    """Only accept the just-launched child's report for the exact invocation."""
    if not isinstance(report, dict):
        raise ValueError("invalid connected evidence")
    for key in ("schema_version", "invocation_id", "revision", "source_sha256", "started_at", "execution_mode"):
        if report.get(key) != expected[key]:
            raise ValueError("connected evidence identity mismatch")
    runtime = report.get("runtime")
    # Windows venv python.exe is a launcher: the executing interpreter can be
    # its direct child. Both identities are observed by the interpreter itself.
    if (not isinstance(runtime, dict) or pid not in (runtime.get("pid"), runtime.get("parent_pid"))
            or runtime.get("python") != sys.version.split()[0]
            or report.get("external_submission_enabled") is not False):
        raise ValueError("connected evidence runtime mismatch")
    checks = report.get("checks")
    if not isinstance(checks, dict) or set(checks) != set(checks_for(expected["execution_mode"])):
        raise ValueError("invalid connected check set")
    for row in checks.values():
        if (not isinstance(row, dict) or row.get("status") not in {"PASS", "FAIL", "NOT_RUN", "BLOCKED"}
                or not isinstance(row.get("reason"), str) or not row["reason"]):
            raise ValueError("invalid connected check result")
    finished = datetime.fromisoformat(report["finished_at"])
    started = datetime.fromisoformat(expected["started_at"])
    if not started <= finished <= datetime.now(timezone.utc):
        raise ValueError("stale connected evidence")
    if any(row["status"] == "PASS" for row in checks.values()):
        _corroborate(report, expected)


def _corroborate(report, expected):
    """Read back owned on-disk artifacts before accepting successful flags.

    Paths come from the parent's fresh temporary directory, never evidence.
    This also rejects an all-PASS JSON object without executed side effects.
    """
    observed = report.get("observations")
    if not isinstance(observed, dict) or report.get("workspace") != expected.get("workspace"):
        raise ValueError("connected observations missing or workspace mismatch")
    checks = report["checks"]
    passed = lambda name: isinstance(checks.get(name), dict) and checks[name].get("status") == "PASS"
    held = observed.get("owner_review_required") is True
    if held:
        if (not passed("Browser worker healthy") or not passed("Document engine healthy")
                or not passed("mock global source")
                or any(checks[name]["status"] != "NOT_RUN" for name in checks_for(expected["execution_mode"])
                       if name in CHECKS[7:])):
            raise ValueError("owner approval hold cannot attest to browser execution")
    elif passed("Browser worker healthy"):
        dry_run_submissions = observed.get("dry_run_submission_count")
        if (not passed("Dry-run mode functional") or not passed("mock application fill")
                or type(dry_run_submissions) is not int or dry_run_submissions != 0):
            raise ValueError("browser execution evidence missing")
    if passed("duplicate-submission protection") and (
            not passed("mock confirmation") or not passed("mock global source")):
        raise ValueError("duplicate-submission evidence missing")
    if passed("duplicate-submission protection"):
        confirmation_operation_id = observed.get("confirmation_operation_id")
        retry_operation_id = observed.get("duplicate_retry_operation_id")
        retry_submission_count = observed.get("duplicate_retry_submission_count")
        if (not isinstance(confirmation_operation_id, str) or not confirmation_operation_id.strip()
                or retry_operation_id != confirmation_operation_id
                or observed.get("duplicate_retry_confirmation_matches") is not True
                or type(retry_submission_count) is not int or retry_submission_count != 1):
            raise ValueError("duplicate replay evidence missing")
    # A PASS from the global source probe depends on the registry's selected
    # source identity too; do not let downstream success bypass that evidence
    # when the registry row is FAIL or NOT_RUN.
    if passed("adapter registry") or passed("mock global source"):
        if observed.get("registry_requests") != [
                "/v1/boards/fixture", "/v1/boards/fixture/jobs"]:
            raise ValueError("registry request evidence missing")
        expected_source = {
            "registry_company": "Synthetic employer",
            "registry_job_requisition": "288",
            "registry_provider": "greenhouse",
            "registry_tenant": "fixture",
        }
        if any(observed.get(name) != value for name, value in expected_source.items()):
            raise ValueError("registry source identity corroboration missing")
    if not any(passed(name) for name in ("mock global source", "mock company discovery", "Scoring functional")):
        return
    profile_id = "verification-" + expected["invocation_id"]
    if observed.get("profile_id") != profile_id:
        raise ValueError("discovery identity mismatch")
    root = Path(expected["workspace"])
    with closing(sqlite3.connect((root / "fixture.db").as_uri() + "?mode=ro", uri=True)) as db:
        if passed("mock global source") and (observed.get("canonical_jobs") != 2 or
                db.execute("SELECT COUNT(*) FROM job_postings").fetchone()[0] != 4):
            raise ValueError("discovery persistence missing")
        if passed("mock global source"):
            operation = db.execute("SELECT kind, entity_id, state, params FROM worker_operations WHERE id = ?",
                (observed.get("discovery_operation_id"),)).fetchone()
            prior_ids, fresh_id = observed.get("discovery_prior_audit_ids"), observed.get("discovery_audit_id")
            if (operation is None or operation[:3] != ("DISCOVER", profile_id, "COMPLETED")
                    or not isinstance(prior_ids, list) or not all(isinstance(item, str) for item in prior_ids)
                    or len(prior_ids) != len(set(prior_ids)) or not isinstance(fresh_id, str) or fresh_id in prior_ids):
                raise ValueError("fresh global discovery operation evidence missing")
            params = json.loads(operation[3])
            audits = {row[0] for row in db.execute("SELECT id FROM audit_events WHERE entity_id = ? "
                "AND action = 'MOCK_DISCOVERY_COMPLETE'", (profile_id,))}
            if (params.get("rescore_only") is True
                    or params.get("request_id") != "discover-" + expected["invocation_id"]
                    or audits != set(prior_ids) | {fresh_id}):
                raise ValueError("fresh global discovery audit mismatch")
        if passed("mock company discovery"):
            source = db.execute("SELECT company_id, provider, tenant FROM company_job_sources").fetchall()
            operation = db.execute("SELECT kind, entity_id, state, params FROM worker_operations WHERE id = ?",
                (observed.get("company_operation_id"),)).fetchone()
            if (len(source) != 1 or source[0] != (observed.get("company_id"), "mock-ats", "example")
                    or operation is None or operation[:3] != ("COMPANY_DISCOVER", source[0][0], "COMPLETED")):
                raise ValueError("company operation persistence missing")
            params = json.loads(operation[3])
            if (params.get("profile_id") != profile_id
                    or params.get("request_id") != "company-" + expected["invocation_id"]):
                raise ValueError("company operation invocation mismatch")
        if passed("Scoring functional"):
            profile = db.execute("SELECT version FROM career_profiles WHERE id = ?", (profile_id,)).fetchone()
            operation = db.execute("SELECT kind, entity_id, state, params FROM worker_operations WHERE id = ?",
                (observed.get("scoring_operation_id"),)).fetchone()
            if (not passed("mock global source") or profile is None or operation is None
                    or operation[:3] != ("DISCOVER", profile_id, "COMPLETED")):
                raise ValueError("scoring operation persistence missing")
            params = json.loads(operation[3])
            rows = db.execute("SELECT job_id, profile_version, score, missing, components FROM job_matches "
                "WHERE profile_id = ? AND profile_version = ?", (profile_id, profile[0])).fetchall()
            if (params.get("rescore_only") is not True or params.get("profile_version") != profile[0]
                    or params.get("request_id") != "score-" + expected["invocation_id"]
                    or observed.get("scored_profile_version") != profile[0] or len(rows) != 2
                    or not isinstance(observed.get("scoring_previous_version"), str)
                    or observed["scoring_previous_version"] == profile[0]
                    or type(observed.get("scores_before_rescore")) is not int
                    or observed["scores_before_rescore"] != 0):
                raise ValueError("current scoring evidence missing")
            selected = [row for row in rows if row[0] == observed.get("scored_job_id")]
            if len(selected) != 1:
                raise ValueError("scored job identity mismatch")
            row = selected[0]
            strengths = {item.get("skill"): item.get("strength")
                         for item in json.loads(row[4]).get("requirements", [])}
            if (row[2] != 100 or json.loads(row[3]) or observed.get("score") != 100
                    or strengths != {"Python": "REQUIRED", "SQL": "REQUIRED"}):
                raise ValueError("persisted scoring explanation mismatch")
        if passed("Document engine healthy"):
            rows = db.execute("SELECT application_id, files, sha256 FROM documents").fetchall()
            if len(rows) != 2:
                raise ValueError("document persistence missing")
            for app_id, files_json, hashes_json in rows:
                files, hashes = json.loads(files_json), json.loads(hashes_json)
                for extension in ("pdf", "docx"):
                    path = (root / app_id / files[extension]).resolve()
                    if not path.is_relative_to(root.resolve()) or hashlib.sha256(path.read_bytes()).hexdigest() != hashes[extension]:
                        raise ValueError("document evidence mismatch")
        if held:
            rows = db.execute("SELECT id, state, confirmation FROM applications WHERE profile_id = ?",
                              (profile_id,)).fetchall()
            if (len(rows) != 1 or rows[0][1] != "REVIEW_REQUIRED" or rows[0][2] not in (None, "null")
                    or observed.get("persisted_state") != "REVIEW_REQUIRED"
                    or observed.get("application_id") != rows[0][0]):
                raise ValueError("dry-run persistence missing or submission occurred")
            receipts = root / "receipts.json"
            if receipts.exists() and json.loads(receipts.read_text(encoding="utf-8")):
                raise ValueError("dry-run receipt must be absent")
            counts = json.loads((root / "request-counts.json").read_text(encoding="utf-8"))
            operations = db.execute("SELECT state, params FROM worker_operations WHERE kind = 'APPLY_MOCK'").fetchall()
            if (any(type(value) is not int or value != 0 for value in (
                    counts.get("submit"), counts.get("review"), observed.get("submission_count"),
                    observed.get("dry_run_submission_count")))
                    or len(operations) != 1 or operations[0][0] != "BLOCKED"
                    or json.loads(operations[0][1]).get("submit") is not False):
                raise ValueError("dry-run zero-submission execution evidence missing")
        elif expected.get("execution_mode") == "DRY_RUN" and passed("durable readback"):
            rows = db.execute("SELECT id, state, confirmation FROM applications WHERE profile_id = ?",
                              (profile_id,)).fetchall()
            if (len(rows) != 1 or rows[0][1] != "DRY_RUN_COMPLETE"
                    or rows[0][2] not in (None, "null")
                    or observed.get("persisted_state") != "DRY_RUN_COMPLETE"
                    or observed.get("application_id") != rows[0][0]
                    or type(observed.get("submission_count")) is not int or observed["submission_count"] != 0):
                raise ValueError("dry-run persistence missing or submission occurred")
            receipt_path = root / "receipts.json"
            if receipt_path.exists() and json.loads(receipt_path.read_text(encoding="utf-8")):
                raise ValueError("dry-run receipt must be absent")
            counts = json.loads((root / "request-counts.json").read_text(encoding="utf-8"))
            operations = db.execute("SELECT state, params FROM worker_operations WHERE kind = 'APPLY_MOCK'").fetchall()
            if (type(counts.get("submit")) is not int or counts["submit"] != 0
                    or type(counts.get("review")) is not int or counts["review"] != 1 or len(operations) != 1
                    or operations[0][0] != "COMPLETED"
                    or json.loads(operations[0][1]).get("submit") is not False
                    or not all(passed(name) for name in DRY_RUN_CHECKS)):
                raise ValueError("dry-run zero-submission execution evidence missing")
        elif passed("mock confirmation") or passed("duplicate-submission protection") or passed("durable readback"):
            row = db.execute("SELECT id, state, confirmation FROM applications WHERE profile_id = ?", (profile_id,)).fetchall()
            if len(row) != 1 or row[0][1] != "CONFIRMED":
                raise ValueError("confirmed application persistence missing")
            receipt = json.loads((root / "receipts.json").read_text(encoding="utf-8"))[row[0][0]]
            confirmation = json.loads(row[0][2])
            if (receipt["submission_count"] != 1 or receipt["receipt"] != confirmation["receipt"]
                    or observed.get("submission_count") != 1):
                raise ValueError("confirmation evidence mismatch")
            if passed("durable readback") and observed.get("persisted_state") != "CONFIRMED":
                raise ValueError("durable readback evidence mismatch")


def exit_status(report):
    statuses = {row["status"] for row in report["checks"].values()}
    if report.get("cleanup", {}).get("status") in {"FAIL", "BLOCKED"}:
        return 1
    if statuses & {"FAIL", "BLOCKED"}:
        return 1
    return 2 if "NOT_RUN" in statuses else 0


def _stop(process):
    """Finalize retained Job ownership, independently of direct-root liveness."""
    process.finalize()


def run_connected(*, fixture=False, timeout=120, mode="CONNECTED"):
    timeout = validate_connected_timeout(timeout)
    revision, source_hash = source_identity()
    report = new_report(uuid4().hex, revision, source_hash, mode=mode)
    if fixture is not True:
        report["checks"][CHECKS[0]] = {"status": "BLOCKED", "reason": "explicit --fixture admission required"}
        return report
    try:
        return _execute_connected(report, timeout)
    except ContainmentUnavailable:
        report["checks"][CHECKS[0]] = {"status": "BLOCKED", "reason": "atomic retained process-tree containment unavailable; no uncontained fallback"}
        report["cleanup"] = {"status": "BLOCKED", "reason": "contained execution was not admitted"}
        return report
    except CleanupError:
        report["cleanup"] = {"status": "BLOCKED", "reason": "owned process-tree cleanup could not be proven"}
        return report
    except (OSError, subprocess.SubprocessError):
        # Permission/missing local executable errors are dependencies, not a
        # successful check or a dump of arbitrary private environment details.
        for row in report["checks"].values():
            row.update(status="NOT_RUN", reason="local execution or temporary-storage dependency unavailable")
        return report


def _execute_connected(report, timeout):
    revision, source_hash = report["revision"], report["source_sha256"]
    # Do not inherit personal database, service, provider, proxy or credential settings.
    allowed = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP",
               "USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOME", "PLAYWRIGHT_BROWSERS_PATH"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env["PYTHONUTF8"] = "1"
    temporary = tempfile.TemporaryDirectory(prefix="mjobs-connected-verification-")
    process = None
    cleanup_failed = False
    try:
        root = Path(temporary.name)
        request = root / "invocation.json"
        output = root / "result.json"
        report["workspace"] = str(root / "fixture")
        request.write_text(json.dumps(report), encoding="utf-8")
        process = OwnedProcess(
            [sys.executable, "-m", "cli.verification_fixture", str(request), str(output), str(timeout)],
            cwd=ROOT, env=env,
        )
        try:
            process.wait(timeout=timeout)
            received = json.loads(output.read_text(encoding="utf-8"))
            validate_report(received, report, pid=process.pid)
            if source_identity() != (revision, source_hash):
                raise ValueError("verification inputs changed during invocation")
            if process.returncode != exit_status(received):
                raise ValueError("connected child exit/evidence disagreement")
            report = received
        except subprocess.TimeoutExpired:
            report["checks"][CHECKS[0]] = {"status": "FAIL", "reason": "connected execution deadline exceeded; child cancelled"}
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            report["checks"][CHECKS[0]] = {"status": "FAIL", "reason": "missing, malformed or mismatched current child evidence"}
    finally:
        # Every path, including a valid report or crashed/exited host, finalizes
        # the Job before deleting inputs. A dead numeric PID is never used.
        if process is not None:
            try:
                _stop(process)
            except CleanupError:
                cleanup_failed = True
        try:
            temporary.cleanup()
        except OSError:
            cleanup_failed = True
        if cleanup_failed:
            report["cleanup"] = {"status": "BLOCKED", "reason": "owned tree termination or workspace removal could not be proven"}
        elif process is None:
            report["cleanup"] = {"status": "NOT_RUN", "reason": "no contained child admitted; temporary workspace removed"}
        else:
            report["cleanup"] = {"status": "PASS", "reason": "retained Job has zero active members; original host reaped and owned workspace removed"}
    return report
