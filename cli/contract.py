"""Versioned machine-readable contract for the agent-facing MJobs CLIs (MJ-REF-040).

The contract is deliberately small and dependency-free. ``REPORT_SCHEMA`` is the
single authority for the document shapes, ``validate_document`` interprets the
JSON Schema subset that ``REPORT_SCHEMA`` uses, and the shipped
``docs/reference/CLI_MACHINE_CONTRACT.schema.json`` must stay equal to
``REPORT_SCHEMA`` (enforced by ``tests/unit/test_cli_contract.py``).

Document kinds
--------------
``verification``
    Emitted on stdout by ``python -m cli.verify_readiness --json``. It reports the
    observed local API readiness only. It never claims deployment, functional,
    browser, or submission acceptance.
``error``
    Emitted on stderr when a command is refused before it does any work. ``code``
    is one of :data:`ERROR_CODES` and the process exit code is ``2``.

Execution modes (``--connected``, ``--dry-run``, ``--full``) keep emitting the
existing reports from :mod:`cli.verification_checks`; ``run_full`` emits
``schema_version`` 1 and the isolated execution report emits ``schema_version``
2. Both are covered by :func:`validate_execution_report`.

Exit codes
----------
``0`` PASS or success, ``1`` FAIL, ``2`` NOT_RUN, refusal, or an unavailable
dependency, ``130`` interrupted.

Resumption
----------
Every command covered here is read-only and keeps no partial state, so
``resumable`` is always ``false``. Resumable semantics belong to the durable
operation commands, not to this probe.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import re


SCHEMA_VERSION = 1
EXECUTION_REPORT_SCHEMA_VERSION = 2
FULL_REPORT_SCHEMA_VERSION = 1

EXIT_SUCCESS = 0
EXIT_FAILURE = 1
EXIT_REFUSED = 2
EXIT_OPERATION_IN_PROGRESS = 3
EXIT_INTERRUPTED = 130

STATUS_VALUES = ("PASS", "FAIL", "NOT_RUN", "BLOCKED")
DOCUMENT_VALUES = ("verification", "operation", "error")
EXECUTION_MODES = ("CONNECTED", "DRY_RUN")
CONNECTED_CHECKS = (
    "adapter registry", "mock global source", "mock company discovery", "ATS detector",
    "Scoring functional",
    "Document engine healthy", "Browser worker healthy", "Dry-run mode functional",
    "mock application fill", "mock upload", "mock confirmation",
    "duplicate-submission protection", "durable readback",
)
DRY_RUN_CHECKS = tuple(name for name in CONNECTED_CHECKS if name not in {
    "mock confirmation", "duplicate-submission protection",
})
EXECUTION_CHECKS = {"CONNECTED": CONNECTED_CHECKS, "DRY_RUN": DRY_RUN_CHECKS}
READINESS_SCOPE = "observed API runtime readiness"
OPERATION_SCOPE = "one profile-owned durable operation"

# Durable operation lifecycle vocabulary. Kept identical to the service-level
# terminal set in services/operations/progress.py so a caller sees no drift.
TERMINAL_OPERATION_STATES = (
    "COMPLETED", "FAILED", "BLOCKED", "CANCELLED", "DEAD_LETTERED", "DISCARDED",
)
OPERATION_SUCCESS_STATES = ("COMPLETED",)

# How much the probe actually observed. ``READY`` and ``CONFIRMED_NOT_READY``
# both come from positive evidence; the other two mean evidence is absent.
READINESS_OUTCOMES = ("READY", "CONFIRMED_NOT_READY", "INCOMPLETE", "UNAVAILABLE")

# --- cli.verify_readiness admission and usage gates -------------------------
ERROR_CODE_USAGE = "CLI_USAGE_INVALID"
ERROR_CODE_MODE_CONFLICT = "CLI_MODE_CONFLICT"
ERROR_CODE_FIXTURE_REQUIRED = "CLI_FIXTURE_REQUIRED"
ERROR_CODE_API_NOT_ALLOWED = "CLI_API_NOT_ALLOWED"
ERROR_CODE_FLAG_REQUIRES_MODE = "CLI_FLAG_REQUIRES_EXECUTION_MODE"
ERROR_CODE_TIMEOUT_INVALID = "CLI_TIMEOUT_INVALID"
ERROR_CODE_API_INVALID = "CLI_API_INVALID"
ERROR_CODE_CONNECTED_TIMEOUT_INVALID = "CLI_CONNECTED_TIMEOUT_INVALID"

# --- cli.__main__ read-only maintenance client (stable text, not an envelope)-
ERROR_CODE_ORIGIN_INVALID = "CLI_ORIGIN_INVALID"
ERROR_CODE_REMOTE_UNAVAILABLE = "CLI_REMOTE_UNAVAILABLE"
ERROR_CODE_RESPONSE_INVALID = "CLI_RESPONSE_INVALID"
ERROR_CODE_RESPONSE_TOO_LARGE = "CLI_RESPONSE_TOO_LARGE"
ERROR_CODE_HEALTH_INVALID = "CLI_HEALTH_INVALID"
ERROR_CODE_SOURCES_INVALID = "CLI_SOURCES_INVALID"
ERROR_CODE_UNSUPPORTED_COMMAND = "CLI_UNSUPPORTED_COMMAND"

# --- python -m cli.operation_progress status (durable operation reads) ------
ERROR_CODE_OPERATION_NOT_FOUND = "CLI_OPERATION_NOT_FOUND"
ERROR_CODE_OPERATION_INVALID = "CLI_OPERATION_PROGRESS_INVALID"
ERROR_CODE_OPERATION_UNAVAILABLE = "CLI_OPERATION_PROGRESS_UNAVAILABLE"

ADMISSION_CODES = frozenset((
    ERROR_CODE_USAGE,
    ERROR_CODE_MODE_CONFLICT,
    ERROR_CODE_FIXTURE_REQUIRED,
    ERROR_CODE_API_NOT_ALLOWED,
    ERROR_CODE_FLAG_REQUIRES_MODE,
    ERROR_CODE_TIMEOUT_INVALID,
    ERROR_CODE_API_INVALID,
    ERROR_CODE_CONNECTED_TIMEOUT_INVALID,
))
OPERATION_CODES = frozenset((
    ERROR_CODE_OPERATION_NOT_FOUND,
    ERROR_CODE_OPERATION_INVALID,
    ERROR_CODE_OPERATION_UNAVAILABLE,
))
MAINTENANCE_CODES = frozenset((
    ERROR_CODE_ORIGIN_INVALID,
    ERROR_CODE_REMOTE_UNAVAILABLE,
    ERROR_CODE_RESPONSE_INVALID,
    ERROR_CODE_RESPONSE_TOO_LARGE,
    ERROR_CODE_HEALTH_INVALID,
    ERROR_CODE_SOURCES_INVALID,
    ERROR_CODE_UNSUPPORTED_COMMAND,
))
ERROR_CODES = frozenset(ADMISSION_CODES | OPERATION_CODES | MAINTENANCE_CODES)

# Canonical, input-free messages for failure classes whose text would otherwise
# echo a caller-supplied value. The ``code`` is the authority; ``message`` stays
# stable across Python and argparse versions.
CANONICAL_MESSAGES = {
    ERROR_CODE_USAGE: "command line arguments are invalid",
    ERROR_CODE_MODE_CONFLICT: "only one execution mode may be selected",
    ERROR_CODE_FIXTURE_REQUIRED: "isolated execution requires explicit --fixture admission",
    ERROR_CODE_API_NOT_ALLOWED: "isolated execution owns its fixture target; --api cannot be used",
    ERROR_CODE_FLAG_REQUIRES_MODE: (
        "--fixture and --connected-timeout require --connected, --dry-run or --full"),
    ERROR_CODE_TIMEOUT_INVALID: "timeout must be a number from 0 through 30 seconds",
    ERROR_CODE_CONNECTED_TIMEOUT_INVALID: "connected timeout must be from 1 through 120 seconds",
    ERROR_CODE_API_INVALID: "API must be an HTTP(S) origin without credentials, query or path",
    ERROR_CODE_OPERATION_NOT_FOUND: "operation was not found for this profile",
    ERROR_CODE_OPERATION_INVALID: "operation progress response is invalid",
    ERROR_CODE_OPERATION_UNAVAILABLE: "operation progress is unavailable",
}
if not set(CANONICAL_MESSAGES).issubset(ERROR_CODES):
    raise AssertionError("canonical messages name an unregistered CLI error code")


class AdmissionError(Exception):
    """A command refused before any work, carrying a stable public code."""

    def __init__(self, code, message):
        if code not in ERROR_CODES:
            raise ValueError("unregistered CLI error code")
        super().__init__(message)
        self.code = code
        self.message = message


def _safe_message(message):
    """Keep a refusal message single-line, bounded, and free of control bytes."""
    if not isinstance(message, str):
        message = str(message)
    cleaned = "".join(" " if ord(char) < 32 or ord(char) == 127 else char for char in message)
    cleaned = " ".join(cleaned.split())
    return (cleaned or "command refused")[:360]


def readiness_document_status(checks, *, ready):
    """Map observed readiness evidence to a truthful status, exit code and outcome.

    ``FAIL``/``1`` is reserved for confirmed blocking evidence: at least one
    required check explicitly failed, or the service answered yet did not
    declare readiness. Absent or unreachable evidence is ``NOT_RUN``/``2``, so an
    operator never reads "no evidence" as "confirmed failure". A confirmed
    failure always wins over unavailable siblings.
    """
    values = set(checks.values())
    if ready and values == {"PASS"}:
        return "PASS", EXIT_SUCCESS, "READY"
    if "FAIL" in values:
        return "FAIL", EXIT_FAILURE, "CONFIRMED_NOT_READY"
    if values and values <= {"PASS"}:
        # Every check passed, yet the service did not declare readiness: that is
        # an explicit negative answer, not missing evidence.
        return "FAIL", EXIT_FAILURE, "CONFIRMED_NOT_READY"
    if "PASS" in values:
        return "NOT_RUN", EXIT_REFUSED, "INCOMPLETE"
    return "NOT_RUN", EXIT_REFUSED, "UNAVAILABLE"


def verification_envelope(*, status, exit_code, evidence, observed_at, api_origin, scope,
                          checks):
    """Build the versioned read-only readiness document."""
    document = {
        "schema_version": SCHEMA_VERSION,
        "document": "verification",
        "mode": "READINESS",
        "status": status,
        "exit_code": exit_code,
        "evidence": evidence,
        "resumable": False,
        "observed_at": observed_at,
        "api_origin": api_origin,
        "scope": scope,
        "provenance": {
            "source": "live_api_runtime_probe",
            "read_only": True,
            "verified_facts_only": True,
        },
        "checks": dict(checks),
    }
    validate_document(document)
    return document


def error_envelope(*, mode, code, message, exit_code=EXIT_REFUSED):
    """Build the versioned refusal document so a driver never parses prose."""
    if code not in ERROR_CODES:
        raise ValueError("unregistered CLI error code")
    document = {
        "schema_version": SCHEMA_VERSION,
        "document": "error",
        "mode": mode,
        "status": "ERROR",
        "exit_code": exit_code,
        "resumable": False,
        "error": {"code": code, "message": _safe_message(message)},
    }
    validate_document(document)
    return document


def operation_exit_code(state):
    """Documented exit code for one observed durable operation state."""
    if state in OPERATION_SUCCESS_STATES:
        return EXIT_SUCCESS
    if state in TERMINAL_OPERATION_STATES:
        return EXIT_FAILURE
    return EXIT_OPERATION_IN_PROGRESS


def execution_checks_for(mode):
    """Return the exact check inventory for one execution mode."""
    if not isinstance(mode, str) or mode not in EXECUTION_CHECKS:
        raise ValueError("unsupported verification execution mode")
    return EXECUTION_CHECKS[mode]


def valid_evidence_reason(value):
    """Return whether one evidence reason is a meaningful non-empty string."""
    return isinstance(value, str) and bool(value.strip())


def valid_json_evidence(value):
    """Return whether one report is representable as strict JSON evidence."""
    try:
        rendered = json.dumps(value, allow_nan=False)
        return json.loads(rendered) == value
    except (TypeError, ValueError, RecursionError):
        return False


def operation_document(*, profile_id, api_origin, observed_at, operation):
    """Build the versioned single-operation document.

    ``operation`` is the already-validated safe projection (never raw params,
    errors, recovery metadata or lease internals). ``resumable`` here means the
    observation can be resumed by re-running the same command for the same
    operation id; retry/discard eligibility is deliberately not reported.
    """
    state = operation["state"]
    terminal = state in TERMINAL_OPERATION_STATES
    document = {
        "schema_version": SCHEMA_VERSION,
        "document": "operation",
        "mode": "STATUS",
        "profile_id": profile_id,
        "api_origin": api_origin,
        "observed_at": observed_at,
        "scope": OPERATION_SCOPE,
        "operation_id": operation["operation_id"],
        "operation_type": operation["operation_type"],
        "entity_id": operation["entity_id"],
        "state": state,
        "terminal": terminal,
        "resumable": not terminal,
        "current_step": operation.get("current_step"),
        "progress": operation.get("progress"),
        "retry_count": operation.get("retry_count"),
        "recovery_summary": operation.get("recovery_summary"),
        "error_category": operation.get("error_category"),
        "provenance": {
            "source": "live_operation_progress_probe",
            "read_only": True,
            "verified_facts_only": True,
        },
    }
    validate_document(document)
    return document


# --- JSON Schema authority ---------------------------------------------------
REPORT_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://mjobs.invalid/schemas/cli-machine-contract.schema.json",
    "title": "MJobs agent-facing CLI document",
    "description": (
        "One document per invocation: a refused command (kind 'error', stderr), "
        "a read-only readiness probe (kind 'verification', stdout), or one "
        "profile-owned durable operation (kind 'operation', stdout). Reads keep "
        "no partial state; 'resumable' means the observation can be resumed, "
        "never that a retry or submission is authorized."
    ),
    "oneOf": [
        {"$ref": "#/$defs/verification"},
        {"$ref": "#/$defs/operation"},
        {"$ref": "#/$defs/error"},
    ],
    "$defs": {
        "status": {"enum": list(STATUS_VALUES)},
        "stateCode": {"type": "string", "pattern": r"[A-Z][A-Z0-9_]{0,63}"},
        "nullableStateCode": {
            "oneOf": [{"$ref": "#/$defs/stateCode"}, {"type": "null"}],
        },
        "verification": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "schema_version", "document", "mode", "status", "exit_code",
                "evidence", "resumable", "observed_at", "api_origin", "scope",
                "provenance", "checks",
            ],
            "properties": {
                "schema_version": {"type": "integer", "const": SCHEMA_VERSION},
                "document": {"const": "verification"},
                "mode": {"const": "READINESS"},
                "status": {"$ref": "#/$defs/status"},
                "exit_code": {"type": "integer", "enum": [0, 1, 2]},
                "evidence": {"enum": list(READINESS_OUTCOMES)},
                "resumable": {"type": "boolean", "const": False},
                "observed_at": {"type": "string", "minLength": 1},
                "api_origin": {"type": "string", "minLength": 1},
                "scope": {"const": READINESS_SCOPE},
                "provenance": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["source", "read_only", "verified_facts_only"],
                    "properties": {
                        "source": {"const": "live_api_runtime_probe"},
                        "read_only": {"type": "boolean", "const": True},
                        "verified_facts_only": {"type": "boolean", "const": True},
                    },
                },
                "checks": {
                    "type": "object",
                    "minProperties": 1,
                    "additionalProperties": {"$ref": "#/$defs/status"},
                },
            },
        },
        "operation": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "schema_version", "document", "mode", "profile_id", "api_origin",
                "observed_at", "scope", "operation_id", "operation_type",
                "entity_id", "state", "terminal", "resumable", "current_step",
                "progress", "retry_count", "recovery_summary", "error_category",
                "provenance",
            ],
            "properties": {
                "schema_version": {"type": "integer", "const": SCHEMA_VERSION},
                "document": {"const": "operation"},
                "mode": {"const": "STATUS"},
                "profile_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "api_origin": {"type": "string", "minLength": 1},
                "observed_at": {"type": "string", "minLength": 1},
                "scope": {"const": OPERATION_SCOPE},
                "operation_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "operation_type": {"$ref": "#/$defs/stateCode"},
                "entity_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "state": {"$ref": "#/$defs/stateCode"},
                "terminal": {"type": "boolean"},
                "resumable": {"type": "boolean"},
                "current_step": {"$ref": "#/$defs/nullableStateCode"},
                "progress": {
                    "oneOf": [
                        {"type": "integer", "minimum": 0, "maximum": 100},
                        {"type": "null"},
                    ],
                },
                "retry_count": {
                    "oneOf": [
                        {"type": "integer", "minimum": 0, "maximum": 1000000},
                        {"type": "null"},
                    ],
                },
                "recovery_summary": {
                    "oneOf": [
                        {"type": "string", "maxLength": 130},
                        {"type": "null"},
                    ],
                },
                "error_category": {
                    "oneOf": [
                        {"$ref": "#/$defs/stateCode"},
                        {"type": "null"},
                    ],
                },
                "provenance": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["source", "read_only", "verified_facts_only"],
                    "properties": {
                        "source": {"const": "live_operation_progress_probe"},
                        "read_only": {"type": "boolean", "const": True},
                        "verified_facts_only": {"type": "boolean", "const": True},
                    },
                },
            },
        },
        "error": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "schema_version", "document", "mode", "status", "exit_code",
                "resumable", "error",
            ],
            "properties": {
                "schema_version": {"type": "integer", "const": SCHEMA_VERSION},
                "document": {"const": "error"},
                "mode": {"type": "string", "minLength": 1},
                "status": {"const": "ERROR"},
                "exit_code": {"type": "integer", "enum": [2]},
                "resumable": {"type": "boolean", "const": False},
                "error": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["code", "message"],
                    "properties": {
                        "code": {"type": "string", "pattern": r"CLI_[A-Z0-9_]{1,59}"},
                        "message": {"type": "string", "minLength": 1, "maxLength": 360},
                    },
                },
            },
        },
    },
}


def _fail(path, message):
    raise ValueError(f"{path or '$'}: {message}")


def _resolve(root, reference):
    target = root
    for part in reference.lstrip("#/").split("/"):
        target = target[part]
    return target


def _validate(schema, value, root, path):
    if "$ref" in schema:
        return _validate(_resolve(root, schema["$ref"]), value, root, path)
    if "oneOf" in schema:
        matches = 0
        for branch in schema["oneOf"]:
            try:
                _validate(branch, value, root, path)
            except ValueError:
                continue
            matches += 1
        if matches != 1:
            _fail(path, "does not match exactly one permitted document shape")
        return
    if "const" in schema and value != schema["const"]:
        _fail(path, f"must equal {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        _fail(path, f"must be one of {schema['enum']!r}")
    kind = schema.get("type")
    if kind == "object":
        if type(value) is not dict:
            _fail(path, "must be an object")
        properties = schema.get("properties", {})
        for name in schema.get("required", ()):
            if name not in value:
                _fail(path, f"missing required field {name}")
        unexpected = set(value) - set(properties)
        if schema.get("additionalProperties") is False and unexpected:
            _fail(path, "unexpected fields: " + ", ".join(sorted(unexpected)))
        extension = schema.get("additionalProperties")
        for name, child in properties.items():
            if name in value:
                _validate(child, value[name], root, f"{path}.{name}" if path else name)
        if isinstance(extension, dict):
            for name in sorted(unexpected):
                _validate(extension, value[name], root, f"{path}.{name}" if path else name)
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            _fail(path, "has too few properties")
        return
    if kind == "string":
        if type(value) is not str:
            _fail(path, "must be a string")
        if "minLength" in schema and len(value) < schema["minLength"]:
            _fail(path, "is too short")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            _fail(path, "is too long")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            _fail(path, "does not match the required pattern")
        return
    if kind == "boolean":
        if type(value) is not bool:
            _fail(path, "must be a boolean")
        return
    if kind == "integer":
        if type(value) is not int:
            _fail(path, "must be an integer")
        if "minimum" in schema and value < schema["minimum"]:
            _fail(path, "is below the minimum")
        if "maximum" in schema and value > schema["maximum"]:
            _fail(path, "is above the maximum")
        return
    if kind == "null":
        if value is not None:
            _fail(path, "must be null")
        return
    if kind is None:
        return
    _fail(path, "uses an unsupported schema type")


def validate_document(document):
    """Validate one agent-facing document; raise ``ValueError`` when unstable."""
    _validate(REPORT_SCHEMA, document, REPORT_SCHEMA, "")
    return document


_HEX_REVISION = re.compile(r"[0-9a-f]{40}")
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
_FULL_MANIFEST_COMPONENTS = (
    "runtime_before", "runtime_after", "functional", "revision_identity",
)
_FULL_REPORT_FIELDS = frozenset({
    "schema_version", "mode", "started_at", "finished_at", "status", "exit_code",
    "runtime_before", "runtime_after", "functional", "revision_identity", "manifest",
})
_RUNTIME_SNAPSHOT_FIELDS = frozenset({
    "ready", "checks", "observed_at", "scope", "api_origin", "deployment",
})
_REVISION_IDENTITY_FIELDS = frozenset({
    "status", "working_tree_clean", "source_before", "source_after",
    "functional_inputs_match", "reason",
})
_EXECUTION_BODY_FIELDS = frozenset({
    "schema_version", "scope", "execution_mode", "invocation_id", "revision",
    "source_sha256", "started_at", "finished_at", "external_submission_enabled",
    "checks", "observations", "runtime", "workspace", "cleanup",
})
_RUNTIME_REPORT_FIELDS = frozenset({
    "pid", "parent_pid", "python", "platform", "database", "execution", "dependencies",
})


def _canonical_digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def full_report_manifest(report):
    """Build the digest manifest binding one FULL report's components."""
    outer = {name: report.get(name) for name in (
        "schema_version", "mode", "started_at", "finished_at", "status", "exit_code")}
    return {
        "schema_version": 1,
        "algorithm": "sha256",
        "outer": _canonical_digest(outer),
        "components": {name: _canonical_digest(report.get(name))
                       for name in _FULL_MANIFEST_COMPONENTS},
    }


def _validate_full_manifest(report):
    if "manifest" not in report:
        return
    manifest = report["manifest"]
    if (not isinstance(manifest, dict)
            or set(manifest) != {"schema_version", "algorithm", "outer", "components"}):
        raise ValueError("full execution report has an unstable manifest")
    if type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1:
        raise ValueError("full execution report has an unstable manifest version")
    if manifest["algorithm"] != "sha256":
        raise ValueError("full execution report has an unstable manifest algorithm")
    if (not isinstance(manifest["outer"], str)
            or not _HEX_DIGEST.fullmatch(manifest["outer"])):
        raise ValueError("full execution report has an unstable manifest digest")
    components = manifest["components"]
    if (not isinstance(components, dict)
            or set(components) != set(_FULL_MANIFEST_COMPONENTS)):
        raise ValueError("full execution report has an unstable manifest components")
    for digest in components.values():
        if not isinstance(digest, str) or not _HEX_DIGEST.fullmatch(digest):
            raise ValueError("full execution report has an unstable manifest digest")
    if manifest != full_report_manifest(report):
        raise ValueError("full execution report manifest does not match its evidence")


def _evidence_instant(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(f"execution report has an unstable {label}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"execution report has an unstable {label}") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"execution report has an unstable {label}")
    return parsed


def _validate_runtime_snapshot(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"full execution report has an unstable {label}")
    if set(value) - _RUNTIME_SNAPSHOT_FIELDS:
        raise ValueError(f"full execution report has unexpected {label} fields")
    observed = _evidence_instant(value.get("observed_at"), f"{label} observed_at")
    if type(value.get("ready")) is not bool:
        raise ValueError(f"full execution report has an unstable {label} ready")
    checks = value.get("checks")
    if not isinstance(checks, dict):
        raise ValueError(f"full execution report has an unstable {label} checks")
    if not checks:
        raise ValueError(f"full execution report {label} checks are empty")
    for name, status in checks.items():
        if (not isinstance(name, str) or not name or not isinstance(status, str)
                or status not in STATUS_VALUES):
            raise ValueError(f"full execution report has an unstable {label} check")
    if value["ready"] and any(status != "PASS" for status in checks.values()):
        raise ValueError(f"{label} readiness contradicts its checks")
    for key in ("scope", "api_origin"):
        if key in value and (not isinstance(value[key], str) or not value[key]):
            raise ValueError(f"full execution report has an unstable {label} {key}")
    deployment = value.get("deployment")
    if deployment is not None:
        if not isinstance(deployment, dict) or set(deployment) != {
                "commit", "version", "operation_mode"}:
            raise ValueError(f"full execution report has an unstable {label} deployment")
        operation_mode = deployment.get("operation_mode")
        if (not isinstance(deployment.get("commit"), str)
                or not _HEX_REVISION.fullmatch(deployment["commit"])
                or not isinstance(deployment.get("version"), str)
                or not _VERSION.fullmatch(deployment["version"])
                or not isinstance(operation_mode, str)
                or operation_mode not in {"PERSONAL", "FIXTURE"}):
            raise ValueError(f"full execution report has an unstable {label} deployment")
        if checks.get("Deployment identity") != "PASS":
            raise ValueError(
                f"full execution report {label} deployment identity contradicts its checks")
    else:
        if value["ready"]:
            raise ValueError(
                f"full execution report {label} readiness requires deployment identity")
        if checks.get("Deployment identity") == "PASS":
            raise ValueError(
                f"full execution report {label} deployment identity contradicts its checks")
    return value, observed


def _validate_revision_identity(value):
    if not isinstance(value, dict):
        raise ValueError("full execution report has an unstable revision_identity")
    if set(value) - _REVISION_IDENTITY_FIELDS:
        raise ValueError("full execution report has unexpected revision_identity fields")
    for name in ("status", "working_tree_clean", "source_before", "source_after",
                 "functional_inputs_match", "reason"):
        if name not in value:
            raise ValueError(f"full execution report revision_identity missing {name}")
    status = value["status"]
    if not isinstance(status, str) or status not in {"PASS", "FAIL"}:
        raise ValueError("full execution report revision_identity has an unstable status")
    if (type(value["working_tree_clean"]) is not bool
            or type(value["functional_inputs_match"]) is not bool):
        raise ValueError("full execution report revision_identity has an unstable flag")
    if not valid_evidence_reason(value["reason"]):
        raise ValueError("full execution report revision_identity has an unstable reason")
    for key in ("source_before", "source_after"):
        source = value[key]
        if not isinstance(source, dict) or set(source) != {"revision", "source_sha256"}:
            raise ValueError(f"full execution report revision_identity has an unstable {key}")
        if (not isinstance(source["revision"], str)
                or not _HEX_REVISION.fullmatch(source["revision"])
                or not isinstance(source["source_sha256"], str)
                or not _HEX_DIGEST.fullmatch(source["source_sha256"])):
            raise ValueError(f"full execution report revision_identity has an unstable {key}")
    return value


def _validate_runtime_report(value):
    if not isinstance(value, dict):
        raise ValueError("execution report has unstable runtime")
    if set(value) - _RUNTIME_REPORT_FIELDS:
        raise ValueError("execution report has unexpected runtime fields")
    for key in ("pid", "parent_pid"):
        if key in value and (type(value[key]) is not int or value[key] <= 0):
            raise ValueError(f"execution report has unstable runtime {key}")
    for key in ("python", "platform", "database", "execution"):
        if key in value and (not isinstance(value[key], str) or not value[key]):
            raise ValueError(f"execution report has unstable runtime {key}")
    if "dependencies" in value:
        dependencies = value["dependencies"]
        if not isinstance(dependencies, dict):
            raise ValueError("execution report has unstable runtime dependencies")
        for name, version in dependencies.items():
            if (not isinstance(name, str) or not name
                    or not isinstance(version, str) or not version):
                raise ValueError("execution report has unstable runtime dependencies")


def validate_execution_report(report):
    """Validate the stable invariants of the existing execution reports.

    ``run_full`` returns an outer FULL report (``schema_version`` 1); the
    isolated ``run_connected`` report carries ``schema_version`` 2. Both are
    covered here so an agent can rely on the same invariants in either mode.
    """
    if not isinstance(report, dict):
        raise ValueError("execution report must be an object")
    if not valid_json_evidence(report):
        raise ValueError("execution report is not representable as strict JSON")
    version = report.get("schema_version")
    if type(version) is not int:
        raise ValueError("unsupported execution report version")
    if report.get("mode") == "FULL" and version == FULL_REPORT_SCHEMA_VERSION:
        if set(report) - _FULL_REPORT_FIELDS:
            raise ValueError("full execution report has unexpected fields")
        for name in ("status", "exit_code", "runtime_before", "runtime_after",
                     "functional", "revision_identity", "started_at", "finished_at"):
            if name not in report:
                raise ValueError(f"full execution report missing {name}")
        for name in ("runtime_before", "runtime_after", "revision_identity"):
            if not isinstance(report[name], dict):
                raise ValueError(f"full execution report has an unstable {name}")
        before, before_observed = _validate_runtime_snapshot(
            report["runtime_before"], "runtime_before")
        after, after_observed = _validate_runtime_snapshot(
            report["runtime_after"], "runtime_after")
        identity = _validate_revision_identity(report["revision_identity"])
        started_at = _evidence_instant(report["started_at"], "started_at")
        finished_at = _evidence_instant(report["finished_at"], "finished_at")
        if finished_at < started_at:
            raise ValueError("full execution report finish precedes start")
        if (not isinstance(report["status"], str)
                or report["status"] not in {"PASS", "FAIL"}):
            raise ValueError("full execution report has an unstable status")
        if (type(report["exit_code"]) is not int
                or report["exit_code"] not in {EXIT_SUCCESS, EXIT_FAILURE, EXIT_REFUSED}):
            raise ValueError("full execution report has an unstable exit code")
        if (report["status"] == "PASS") != (report["exit_code"] == EXIT_SUCCESS):
            raise ValueError("full execution report status and exit code disagree")
        body = _validate_execution_body(report["functional"])
        functional_started = _evidence_instant(body.get("started_at"), "functional started_at")
        functional_finished = _evidence_instant(body.get("finished_at"), "functional finished_at")
        if functional_finished < functional_started:
            raise ValueError("functional execution report finish precedes start")
        if not (started_at <= before_observed <= functional_started
                and functional_finished <= after_observed <= finished_at):
            raise ValueError("full execution report evidence sequence is stale or out of order")
        if body.get("execution_mode") != "CONNECTED":
            raise ValueError("full execution report requires CONNECTED functional evidence")
        expected_source = {"revision": body["revision"], "source_sha256": body["source_sha256"]}
        before_deployment = before.get("deployment")
        after_deployment = after.get("deployment")
        coherent_run = (
            before.get("ready") is True and after.get("ready") is True
            and isinstance(before_deployment, dict)
            and before_deployment == after_deployment
            and before_deployment.get("commit") == body["revision"]
            and before.get("checks") == after.get("checks")
            and before.get("scope") == after.get("scope")
            and before.get("api_origin") == after.get("api_origin")
            and identity["status"] == "PASS"
            and identity["working_tree_clean"] is True
            and identity["functional_inputs_match"] is True
            and identity["source_before"] == expected_source
            and identity["source_after"] == expected_source
        )
        cleanup = body.get("cleanup")
        cleanup_passed = isinstance(cleanup, dict) and cleanup.get("status") == "PASS"
        statuses = {row["status"] for row in body["checks"].values()}
        if report["exit_code"] in {EXIT_SUCCESS, EXIT_REFUSED}:
            if not coherent_run:
                raise ValueError("full execution report evidence identity does not match its run")
            if not cleanup_passed:
                raise ValueError("full partial execution report requires proven cleanup")
            if report["exit_code"] == EXIT_REFUSED:
                if "NOT_RUN" not in statuses or statuses & {"FAIL", "BLOCKED"}:
                    raise ValueError("full partial execution report requires incomplete NOT_RUN evidence")
        if report["status"] == "PASS":
            if any(row["status"] != "PASS" for row in body["checks"].values()):
                raise ValueError("full execution report PASS requires all functional checks PASS")
            if not cleanup_passed:
                raise ValueError("full execution report PASS requires proven cleanup")
        if report["exit_code"] == EXIT_FAILURE:
            if coherent_run and cleanup_passed and not statuses & {"FAIL", "BLOCKED"}:
                raise ValueError(
                    "full execution report FAIL status contradicts coherent pass/partial evidence")
        _validate_full_manifest(report)
        return report
    if version != EXECUTION_REPORT_SCHEMA_VERSION:
        raise ValueError("unsupported execution report version")
    _validate_execution_body(report)
    return report


def _validate_execution_body(report):
    if not isinstance(report, dict):
        raise ValueError("execution report body must be an object")
    version = report.get("schema_version")
    if type(version) is not int or version != EXECUTION_REPORT_SCHEMA_VERSION:
        raise ValueError("execution report body has an unsupported version")
    if set(report) - _EXECUTION_BODY_FIELDS:
        raise ValueError("execution report has unexpected fields")
    mode = report.get("execution_mode")
    if mode not in EXECUTION_MODES:
        raise ValueError("execution report has an unstable execution mode")
    if report.get("external_submission_enabled") is not False:
        raise ValueError("execution report must not enable external submission")
    if not isinstance(report.get("scope"), str) or not report["scope"]:
        raise ValueError("execution report must state its scope")
    if not isinstance(report.get("invocation_id"), str) or not report["invocation_id"]:
        raise ValueError("execution report must state its invocation identity")
    if not _HEX_REVISION.fullmatch(str(report.get("revision", ""))):
        raise ValueError("execution report must state a full source revision")
    if not _HEX_DIGEST.fullmatch(str(report.get("source_sha256", ""))):
        raise ValueError("execution report must state a full input digest")
    if "started_at" in report:
        started_at = _evidence_instant(report["started_at"], "started_at")
        if "finished_at" in report:
            finished_at = _evidence_instant(report["finished_at"], "finished_at")
            if finished_at < started_at:
                raise ValueError("execution report finish precedes start")
    elif "finished_at" in report:
        _evidence_instant(report["finished_at"], "finished_at")
    if "observations" in report and not isinstance(report["observations"], dict):
        raise ValueError("execution report has unstable observations")
    if "runtime" in report:
        _validate_runtime_report(report["runtime"])
    if "workspace" in report and (
            not isinstance(report["workspace"], str) or not report["workspace"]):
        raise ValueError("execution report has unstable workspace")
    checks = report.get("checks")
    if not isinstance(checks, dict) or set(checks) != set(execution_checks_for(mode)):
        raise ValueError("execution report has an unstable check inventory")
    for name, row in checks.items():
        if not isinstance(name, str) or not name:
            raise ValueError("execution report has an unstable check name")
        if isinstance(row, dict) and set(row) - {"status", "reason"}:
            raise ValueError("execution report has unexpected check fields")
        if (not isinstance(row, dict) or not isinstance(row.get("status"), str)
                or row["status"] not in STATUS_VALUES):
            raise ValueError("execution report has an unstable check status")
        if not valid_evidence_reason(row.get("reason")):
            raise ValueError("execution report has an unstable check reason")
    if "cleanup" not in report:
        if any(row["status"] != "NOT_RUN" for row in checks.values()):
            raise ValueError("execution report with executed checks requires cleanup evidence")
    else:
        cleanup = report["cleanup"]
        if not isinstance(cleanup, dict):
            raise ValueError("execution report has an unstable cleanup shape")
        if set(cleanup) != {"status", "reason"}:
            raise ValueError("execution report has unexpected cleanup fields")
        status = cleanup.get("status")
        if not isinstance(status, str) or status not in STATUS_VALUES:
            raise ValueError("execution report has an unstable cleanup status")
        if not valid_evidence_reason(cleanup.get("reason")):
            raise ValueError("execution report has an unstable cleanup reason")
        if status == "NOT_RUN" and any(
                row["status"] != "NOT_RUN" for row in checks.values()):
            raise ValueError("execution report has incomplete cleanup evidence")
    return report
