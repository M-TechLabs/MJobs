"""Report live dependency readiness from the API's observed runtime checks."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

import httpx

from cli import contract
from services.ai.providers import AIProviderError
from services.ai.providers.transport import request_guard


_QUEUE_LABELS = (
    ("mjobs-application", "Application worker"),
    ("mjobs-company-discovery", "Company discovery worker"),
    ("mjobs-discovery", "Discovery worker"),
    ("mjobs-document", "Document worker"),
)
DEFAULT_API = "http://127.0.0.1:18700"
MAX_TIMEOUT_SECONDS = 30.0
MAX_RESPONSE_BYTES = 64 * 1024

# Mutually exclusive execution modes, refused with one stable code before any
# work when more than one is selected.
_MODE_FLAGS = ("--full", "--connected", "--dry-run")
_ARGUMENT_CODES = (
    ("--connected-timeout", contract.ERROR_CODE_CONNECTED_TIMEOUT_INVALID),
    ("--timeout", contract.ERROR_CODE_TIMEOUT_INVALID),
    ("--api", contract.ERROR_CODE_API_INVALID),
)


def validate_timeout(value):
    """Bound network waiting time and reject non-finite float values."""
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("timeout must be a number from 0 through 30 seconds") from exc
    if not math.isfinite(timeout) or not 0 < timeout <= MAX_TIMEOUT_SECONDS:
        raise ValueError("timeout must be a number from 0 through 30 seconds")
    return timeout


def validate_api_origin(value):
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("API port must be valid") from error
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
            or port is not None and not 0 < port <= 65535
            or any(ord(char) <= 32 or ord(char) == 127 for char in value)):
        raise ValueError("API must be an HTTP(S) origin without credentials, query or path")
    return value.rstrip("/")


def _result(value):
    if type(value) is bool:
        return "PASS" if value else "FAIL"
    return "NOT_RUN"


def evaluate_readiness(payload, *, http_status=200):
    """Require explicit live evidence for config, schema, services, and queues."""
    checks = payload.get("checks") if isinstance(payload, dict) else None
    if not isinstance(checks, dict):
        checks = {}
    workers = checks.get("workers")
    if not isinstance(workers, dict):
        workers = {}
    postgres = _result(checks.get("database"))
    if (postgres == "PASS"
            and (not isinstance(payload.get("db_backend"), str)
                 or payload["db_backend"].casefold() != "postgresql")):
        postgres = "NOT_RUN"
    outcomes = {
        "Configuration valid": _result(checks.get("configuration")),
        "Database schema current": _result(checks.get("schema")),
        "PostgreSQL reachable": postgres,
        "Redis reachable": _result(checks.get("queue")),
        "Scheduler healthy": _result(checks.get("scheduler")),
    }
    for queue, label in _QUEUE_LABELS:
        outcomes[label] = _result(workers.get(queue))
    outcomes["All required workers"] = _result(checks.get("worker"))
    ready = (http_status == 200 and isinstance(payload, dict) and payload.get("status") == "ready"
             and all(value == "PASS" for value in outcomes.values()))
    return {"ready": ready, "checks": outcomes}


def _read_runtime_json(base_url, path, deadline):
    """Bound DNS, TCP, TLS, headers and streamed bytes with one deadline."""
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, None
        # A fresh client keeps each guard's transport/socket ownership local.
        with httpx.Client(base_url=base_url, timeout=remaining, trust_env=False,
                          follow_redirects=False) as client, request_guard(client, deadline=deadline) as guard:
            with client.stream("GET", path, headers={"Accept-Encoding": "identity"},
                               extensions={"trace": guard.trace}) as response:
                guard.bind_response(response)
                status = response.status_code
                if status != 200 or response.headers.get("content-encoding", "identity").lower() != "identity":
                    return None, status
                length = response.headers.get("content-length")
                if length is not None and (not length.isdecimal() or int(length) > MAX_RESPONSE_BYTES):
                    return None, status
                body = bytearray()
                for chunk in response.iter_raw():
                    guard.check()
                    if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                        return None, status
                    body.extend(chunk)
                guard.check()
                return json.loads(body), status
    except (AIProviderError, httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, RecursionError):
        return None, None


def collect_readiness(base_url, *, timeout=5.0, include_identity=False):
    """Read live health without returning response text or private fields."""
    base_url = validate_api_origin(base_url)
    deadline = time.monotonic() + validate_timeout(timeout)
    payload, http_status = _read_runtime_json(base_url, "/readiness", deadline)
    identity = None
    if include_identity:
        value, status = _read_runtime_json(base_url, "/__deployment", deadline)
        if (status == 200 and isinstance(value, dict)
                and isinstance(value.get("commit"), str)
                and re.fullmatch(r"[0-9a-f]{40}", value["commit"])
                and isinstance(value.get("version"), str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}", value["version"])
                and isinstance(value.get("operation_mode"), str)
                and value["operation_mode"] in {"PERSONAL", "FIXTURE"}):
            identity = {name: value[name] for name in ("commit", "version", "operation_mode")}
    result = evaluate_readiness(payload, http_status=http_status)
    result.update(observed_at=datetime.now(timezone.utc).isoformat(),
                  scope="observed API runtime readiness", api_origin=base_url)
    if include_identity:
        result["deployment"] = identity
        result["checks"]["Deployment identity"] = "PASS" if identity is not None else "NOT_RUN"
        result["ready"] = result["ready"] and identity is not None
    return result


def readiness_document(result):
    """Wrap one observed readiness result in the versioned agent contract."""
    status, exit_code, evidence = contract.readiness_document_status(
        result["checks"], ready=result["ready"])
    return contract.verification_envelope(
        status=status,
        exit_code=exit_code,
        evidence=evidence,
        observed_at=result["observed_at"],
        api_origin=result["api_origin"],
        scope=result["scope"],
        checks=result["checks"],
    )


def run(base_url=DEFAULT_API, *, timeout=5.0, json_output=False):
    """Print a bounded readiness report; return nonzero unless all checks pass."""
    result = collect_readiness(base_url, timeout=timeout)
    if json_output:
        document = readiness_document(result)
        print(json.dumps(document, indent=2))
        return document["exit_code"]
    print("Job Platform Verification")
    for name, status in result["checks"].items():
        print(f"[{status}] {name}")
    # Historical text contract stays 0/1: an operator reading the check lines is
    # told ready or not ready. The tri-state 0/1/2 distinction (which separates a
    # confirmed blocker from absent evidence) belongs to the machine-readable
    # JSON document only, so existing text-mode callers are not broken.
    return 0 if result["ready"] else 1


def working_tree_clean():
    from cli.verification_checks import ROOT
    try:
        result = subprocess.run(["git", "status", "--porcelain", "--untracked-files=normal"],
            cwd=ROOT, text=True, capture_output=True, timeout=5)
        return result.returncode == 0 and not result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False


def _completion_report_error(result):
    try:
        contract.validate_execution_report(result)
    except (TypeError, ValueError) as error:
        return str(error)
    return None


def _completion_report_valid(result):
    return _completion_report_error(result) is None


def run_full(base_url, *, fixture=False, timeout=5.0, connected_timeout=120):
    """Combine fresh live observations and fresh owned functional execution."""
    from cli.verification_checks import run_connected, exit_status, source_identity
    if fixture is not True:
        raise ValueError("full verification requires explicit fixture admission")
    started = datetime.now(timezone.utc).isoformat()
    source_before = source_identity()
    clean_before = working_tree_clean()
    before = collect_readiness(base_url, timeout=timeout, include_identity=True)
    functional = run_connected(fixture=True, timeout=connected_timeout)
    after = collect_readiness(base_url, timeout=timeout, include_identity=True)
    source_after = source_identity()
    clean_after = working_tree_clean()
    clean = clean_before and clean_after
    # The child's own before/after hash only covers functional execution.
    # Bind it to the clean source around both live probes too: edits reverted
    # during the final probe must not qualify a different tested input tree.
    source_matches = isinstance(functional, dict) and source_before == source_after == (
        functional.get("revision"), functional.get("source_sha256"))
    functional_revision = functional.get("revision") if isinstance(functional, dict) else None
    deployment = after.get("deployment")
    identity_matches = (isinstance(deployment, dict) and before.get("deployment") == deployment
                        and deployment.get("commit") == functional_revision
                        and source_matches and clean)
    functional_status = exit_status(functional)
    connected_functional = (isinstance(functional, dict)
                            and functional.get("execution_mode") == "CONNECTED")
    cleanup_evidence = functional.get("cleanup") if isinstance(functional, dict) else None
    cleanup_passed = (isinstance(cleanup_evidence, dict)
                      and cleanup_evidence.get("status") == "PASS"
                      and contract.valid_evidence_reason(cleanup_evidence.get("reason")))
    passed = (before["ready"] and after["ready"] and identity_matches and connected_functional
              and functional_status == 0 and cleanup_passed)
    report = {
        "schema_version": 1, "mode": "FULL", "started_at": started,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "status": "PASS" if passed else "FAIL",
        "exit_code": 0 if passed else (2 if connected_functional and functional_status == 2
            and before["ready"] and after["ready"] and identity_matches and cleanup_passed else 1),
        "runtime_before": before, "runtime_after": after, "functional": functional,
        "revision_identity": {
            "status": "PASS" if identity_matches else "FAIL", "working_tree_clean": clean,
            "source_before": {"revision": source_before[0], "source_sha256": source_before[1]},
            "source_after": {"revision": source_after[0], "source_sha256": source_after[1]},
            "functional_inputs_match": source_matches,
            "reason": ("same deployment and clean source revision/input digest before and after functional execution"
                       if identity_matches else "deployment/source revision or inputs missing, changed, different or local tree dirty"),
        },
    }
    if not contract.valid_json_evidence(report):
        report["status"] = "FAIL"
        report["exit_code"] = 1
        report["revision_identity"]["status"] = "FAIL"
        report["revision_identity"]["reason"] = "completion evidence is not representable as strict JSON"
    elif not _completion_report_valid(report):
        report["status"] = "FAIL"
        report["exit_code"] = 1
        report["revision_identity"]["status"] = "FAIL"
        report["revision_identity"]["reason"] = "completion evidence does not satisfy the execution report contract"
    try:
        report["manifest"] = contract.full_report_manifest(report)
    except (TypeError, ValueError, RecursionError):
        pass
    return report


def print_functional(result):
    result = result if isinstance(result, dict) else {}
    print(f"Invocation: {result.get('invocation_id', '')} Revision: {result.get('revision', '')} "
          f"Inputs: {result.get('source_sha256', '')}")
    print(f"Execution: {result.get('execution_mode', '')}")
    report_error = _completion_report_error(result)
    if not contract.valid_json_evidence(result):
        print("[FAIL] Completion report: malformed non-JSON completion evidence")
    elif report_error is not None:
        print(f"[FAIL] Completion report: {report_error}")
    checks = result.get("checks")
    if not isinstance(checks, dict):
        print("[FAIL] Checks: malformed check evidence")
    else:
        for name, row in checks.items():
            if (not isinstance(row, dict) or not isinstance(row.get("status"), str)
                    or row["status"] not in contract.STATUS_VALUES
                    or not contract.valid_evidence_reason(row.get("reason"))):
                print(f"[FAIL] {name}: malformed check evidence")
            else:
                print(f"[{row['status']}] {name}: {row['reason']}")
    cleanup = result.get("cleanup")
    if "cleanup" in result:
        if not isinstance(cleanup, dict):
            cleanup = {"status": "BLOCKED", "reason": "malformed cleanup evidence"}
        else:
            status = cleanup.get("status")
            reason = cleanup.get("reason")
            if (not isinstance(status, str) or status not in contract.STATUS_VALUES
                    or not contract.valid_evidence_reason(reason)):
                cleanup = {"status": "BLOCKED", "reason": "malformed cleanup evidence"}
    else:
        cleanup = {"status": "NOT_RUN", "reason": "no owned execution admitted"}
    print(f"[{cleanup['status']}] Isolated cleanup: {cleanup['reason']}")


def _render_completion_json(result):
    if not contract.valid_json_evidence(result):
        return None
    try:
        return json.dumps(result, indent=2, allow_nan=False)
    except RecursionError:
        try:
            return json.dumps(result, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            return None
    except (TypeError, ValueError):
        return None


def _print_full_completion(result):
    print("Job Platform Verification")
    report_error = _completion_report_error(result)
    if report_error is not None:
        print(f"[FAIL] Completion report: {report_error}")
    for label in ("runtime_before", "runtime_after"):
        runtime = result.get(label)
        if not isinstance(runtime, dict):
            print(f"Observed runtime ({label}): [FAIL] missing or malformed runtime snapshot")
            continue
        observed_at = runtime.get("observed_at")
        observed_text = observed_at if isinstance(observed_at, str) else "unavailable"
        print(f"Observed runtime ({label}, {observed_text}):")
        checks = runtime.get("checks")
        if not isinstance(checks, dict):
            print(f"[FAIL] {label} checks: malformed runtime check evidence")
        else:
            for name, status in checks.items():
                if isinstance(name, str) and isinstance(status, str):
                    print(f"[{status}] {name}")
                else:
                    print(f"[FAIL] {name}: malformed runtime check evidence")
        try:
            deployment_text = json.dumps(runtime.get("deployment"), allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            deployment_text = "unavailable"
        print("Deployment:", deployment_text)
    print("Executed functional checks — owned synthetic FIXTURE:")
    print_functional(result.get("functional"))
    identity = result.get("revision_identity")
    if (isinstance(identity, dict) and isinstance(identity.get("status"), str)
            and isinstance(identity.get("reason"), str)):
        print(f"[{identity['status']}] Revision identity: {identity['reason']}")
    else:
        print("[FAIL] Revision identity: missing or malformed revision identity evidence")
    status = result.get("status") if isinstance(result.get("status"), str) else "FAIL"
    print(f"[{status}] Complete verification")


class _ArgumentParser(argparse.ArgumentParser):
    """Refuse with a stable code instead of exiting inside argparse itself."""

    def error(self, message):
        code = _code_for_argument_error(message)
        # Never repeat argparse's rendering: it can echo a caller-supplied
        # --api value, including embedded credentials.
        raise contract.AdmissionError(code, contract.CANONICAL_MESSAGES[code])


def _code_for_argument_error(message):
    text = message if isinstance(message, str) else ""
    for option, code in _ARGUMENT_CODES:
        if f"argument {option}:" in text:
            return code
    if "not allowed with argument" in text:
        return contract.ERROR_CODE_MODE_CONFLICT
    return contract.ERROR_CODE_USAGE


def _select_modes(argv):
    selected = [flag for flag in argv if flag in _MODE_FLAGS]
    if len(selected) > 1:
        raise contract.AdmissionError(
            contract.ERROR_CODE_MODE_CONFLICT,
            contract.CANONICAL_MESSAGES[contract.ERROR_CODE_MODE_CONFLICT])


def _admit_command(args):
    """Fail closed before any probe or child process, with a stable code."""
    if args.full:
        if not args.fixture:
            raise contract.AdmissionError(
                contract.ERROR_CODE_FIXTURE_REQUIRED,
                contract.CANONICAL_MESSAGES[contract.ERROR_CODE_FIXTURE_REQUIRED])
        return
    if args.connected or args.dry_run:
        if not args.fixture:
            raise contract.AdmissionError(
                contract.ERROR_CODE_FIXTURE_REQUIRED,
                contract.CANONICAL_MESSAGES[contract.ERROR_CODE_FIXTURE_REQUIRED])
        if args.api != DEFAULT_API:
            raise contract.AdmissionError(
                contract.ERROR_CODE_API_NOT_ALLOWED,
                contract.CANONICAL_MESSAGES[contract.ERROR_CODE_API_NOT_ALLOWED])
        return
    if args.fixture or args.connected_timeout != 120:
        raise contract.AdmissionError(
            contract.ERROR_CODE_FLAG_REQUIRES_MODE,
            contract.CANONICAL_MESSAGES[contract.ERROR_CODE_FLAG_REQUIRES_MODE])


def _parser():
    parser = _ArgumentParser(description=__doc__)
    parser.add_argument("--api", type=validate_api_origin, default=DEFAULT_API)
    parser.add_argument("--timeout", type=validate_timeout, default=5.0)
    from cli.verification_checks import validate_connected_timeout
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--connected", action="store_true", help="Execute isolated synthetic flows, including one mock confirmation")
    modes.add_argument("--dry-run", action="store_true", help="Execute the full isolated pipeline and stop after form validation with zero submissions")
    modes.add_argument("--full", action="store_true", help="Observe live readiness and execute fresh isolated functional checks against the same source revision")
    parser.add_argument("--fixture", action="store_true", help="Explicitly admit a newly owned temporary FIXTURE/API/database")
    parser.add_argument("--connected-timeout", type=validate_connected_timeout, default=120,
                        help="Total connected child deadline, 1..120 seconds")
    parser.add_argument("--json", action="store_true",
                        help="Emit one versioned JSON document instead of human-oriented text")
    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    json_requested = "--json" in argv
    wants_help = any(flag in argv for flag in ("-h", "--help"))
    try:
        if not wants_help:
            _select_modes(argv)
        args = _parser().parse_args(argv)
        _admit_command(args)
    except contract.AdmissionError as error:
        if json_requested:
            print(json.dumps(contract.error_envelope(
                mode="READINESS", code=error.code, message=error.message), indent=2),
                file=sys.stderr)
        else:
            print(f"verify_readiness.py: error: {error.message}", file=sys.stderr)
        raise SystemExit(contract.EXIT_REFUSED) from None
    from cli.verification_checks import run_connected, exit_status
    if args.full:
        result = run_full(args.api, fixture=True, timeout=args.timeout,
                          connected_timeout=args.connected_timeout)
        if not _completion_report_valid(result):
            if not isinstance(result, dict):
                return 1
            result = dict(result)
            result["status"] = "FAIL"
            result["exit_code"] = 1
        if args.json:
            rendered = _render_completion_json(result)
            if rendered is None:
                print("verify_readiness.py: error: completion report is not valid JSON evidence",
                      file=sys.stderr)
                return 1
            print(rendered)
        else:
            _print_full_completion(result)
        return result["exit_code"]
    if args.connected or args.dry_run:
        result = run_connected(fixture=True, timeout=args.connected_timeout,
                               mode="DRY_RUN" if args.dry_run else "CONNECTED")
        status = exit_status(result)
        if not _completion_report_valid(result):
            status = 1
        if args.json:
            rendered = _render_completion_json(result)
            if rendered is None:
                print("verify_readiness.py: error: completion report is not valid JSON evidence",
                      file=sys.stderr)
                return 1
            print(rendered)
        else:
            print("Job Platform Verification — isolated synthetic FIXTURE (not deployment readiness)")
            print_functional(result)
        return status
    return run(args.api, timeout=args.timeout, json_output=args.json)


if __name__ == "__main__":
    sys.exit(main())
