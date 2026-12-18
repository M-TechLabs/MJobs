"""Parse and normalize MJobs worker blocker reports carried on Orca mail envelopes.

The parser is pure: it takes one Orca inbox row (as returned by
`orca orchestration inbox --full --json`) plus the coordinator's own expected
run/task/dispatch/handle facts, and returns either a legacy completion
classification or a normalized, inert blocker report. It never reads Orca,
never consumes mail, never starts workers and never validates evidence.

Trust model
- Trusted: row `id`, `run_id`, `sequence`, `type`, `from_handle`, `to_handle`
  as delivered by Orca, compared against the caller's expected values.
- Worker-authored: `subject`, `body`, `payload` (including `taskId`,
  `dispatchId`, `outcome` and any blocker envelope). These are cross-checked
  against the expected identities but never establish identity on their own.
- A valid blocker is data only. `evidence_verified` and
  `authorizes_remediation` are always False, and `recommended_action` is an
  opaque label that no code here acts on.

Transports
- `reportPath` (live-proven key: a worker_done payload carried it in Orca
  inbox metadata). The file named by `reportPath` is read by a caller-supplied
  bounded reader. Only a file whose top-level `schema` is this module's schema
  is treated as a blocker; any other file keeps the legacy classification.
- `blockerReport` (inline object in the payload). The key is accepted, but no
  live sample has proven that Orca preserves arbitrary `--payload` keys, so
  this transport is unverified.

Usage (library): `parse_message(row, expected, read_report=...)`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Callable, Mapping

SCHEMA = "mjobs.orca_blocker_report"
VERSION = 1
MAX_PAYLOAD_BYTES = 16 * 1024
MAX_REPORT_BYTES = 64 * 1024
MAX_LIST_ITEMS = 16
MAX_SUMMARY_CHARS = 500
# Maximum JSON object/array nesting, counting the outermost container as 1. Enforced
# by a non-recursive pre-scan before json.loads so the outcome does not depend on the
# interpreter's C recursion limit, which differs between platforms and builds. A valid
# envelope nests at most 4 levels (payload, blockerReport, evidence_refs, one ref).
MAX_JSON_DEPTH = 32

CLASSES = frozenset({
    "temporary_missing_evidence",
    "invalid_evidence",
    "permanent_missing_evidence",
    "external_approval_required",
    "out_of_scope",
    "operator_decision",
})
DEPENDENCY_CLASSES = frozenset({
    "temporary_missing_evidence",
    "invalid_evidence",
    "permanent_missing_evidence",
})
RECOMMENDED_ACTIONS = frozenset({
    "wait",
    "supply_evidence",
    "request_approval",
    "reassign_or_split",
    "escalate",
    "no_action",
})
EVIDENCE_TYPES = frozenset({"sha256", "message_id", "repo_path"})
MESSAGE_TYPES = frozenset({"worker_done", "escalation"})
OUTCOMES = frozenset({"succeeded", "failed"})

_RUN_RE = re.compile(r"^run_[A-Za-z0-9]{6,64}$")
_TASK_RE = re.compile(r"^task_[A-Za-z0-9]{6,64}$")
_DISPATCH_RE = re.compile(r"^ctx_[A-Za-z0-9]{6,64}$")
_MESSAGE_RE = re.compile(r"^msg_[A-Za-z0-9]{8,32}$")
_DEPENDENCY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REPO_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+){0,15}$")
_MAX_REPO_PATH = 200

_ENVELOPE_KEYS = frozenset({
    "schema", "version", "run_id", "task_id", "dispatch_id", "class",
    "missing_dependencies", "evidence_refs", "recommended_action", "summary",
})
_EVIDENCE_KEYS = frozenset({"type", "value"})
_ROW_KEYS = ("id", "run_id", "type", "from_handle", "to_handle", "sequence", "payload")


class BlockerReportError(ValueError):
    """Rejected input. `code` is one of a fixed set so callers can branch on it."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Expected:
    """Facts the coordinator already knows; the worker cannot set these."""

    run_id: str
    task_id: str
    dispatch_id: str
    sender_handle: str
    coordinator_handle: str
    known_dependencies: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Identity:
    """Durable idempotency identity for the next worker to store.

    `key` is derived only from trusted delivery fields. Replays of the same
    Orca message yield the same key; a new message always yields a new key,
    even when its content is identical.
    """

    key: str
    run_id: str
    message_id: str
    # None for a retained-failure source, which has no inbox sequence.
    sequence: int | None


@dataclass(frozen=True)
class BlockerReport:
    schema: str
    version: int
    run_id: str
    task_id: str
    dispatch_id: str
    cls: str
    missing_dependencies: tuple[str, ...]
    evidence_refs: tuple[tuple[str, str], ...]
    recommended_action: str
    summary: str


@dataclass(frozen=True)
class ParsedMessage:
    kind: str  # legacy_completion | legacy_completion_unread_report | plain_escalation | blocker_report
    identity: Identity
    outcome: str | None
    transport: str | None = None
    report: BlockerReport | None = None
    evidence_verified: bool = False
    authorizes_remediation: bool = False
    notes: tuple[str, ...] = field(default_factory=tuple)


ReportReader = Callable[[str], bytes]


def _validate_report_path(report_path: object) -> None:
    """Syntactic rules shared by every report-path carrier; no filesystem access."""
    if not isinstance(report_path, str) or not report_path or len(report_path) > 260:
        raise BlockerReportError("unsafe_input", "report path must be a short non-empty string")
    _check_text(report_path, "report path")
    if "\x00" in report_path or "\\" in report_path or report_path.startswith("/"):
        raise BlockerReportError("unsafe_input", "report path must be a relative POSIX path")
    if re.match(r"^[A-Za-z]:", report_path):
        raise BlockerReportError("unsafe_input", "report path must not carry a drive letter")
    parts = report_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise BlockerReportError("unsafe_input", "report path has empty or traversal segments")


def read_report_file(report_path: str, root: Path) -> bytes:
    """Read a worker report from under `root` with path and size bounds."""
    _validate_report_path(report_path)
    try:
        base = Path(root).resolve()
        target = (base / report_path).resolve()
        if base != target and base not in target.parents:
            raise BlockerReportError("unsafe_input", "report path escapes its root")
        if not target.is_file():
            raise BlockerReportError("unsafe_input", "report path is not a regular file")
        if target.stat().st_size > MAX_REPORT_BYTES:
            raise BlockerReportError("unbounded_input", "report file exceeds the byte bound")
        with target.open("rb") as handle:
            data = handle.read(MAX_REPORT_BYTES + 1)
    except BlockerReportError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise BlockerReportError("unsafe_input", "report path could not be read safely") from exc
    if len(data) > MAX_REPORT_BYTES:
        raise BlockerReportError("unbounded_input", "report file exceeds the byte bound")
    return data


def parse_message(
    row: Mapping[str, object],
    expected: Expected,
    read_report: ReportReader | None = None,
) -> ParsedMessage:
    """Classify one Orca mail row. Raises BlockerReportError on any rejection."""
    if not isinstance(row, Mapping):
        raise BlockerReportError("malformed", "message row must be an object")
    for key in _ROW_KEYS:
        if key not in row:
            raise BlockerReportError("malformed", f"message row lacks {key}")

    identity = _trusted_identity(row, expected)
    message_type = row["type"]
    if not _in(message_type, MESSAGE_TYPES):
        raise BlockerReportError("malformed", "message type is not worker_done or escalation")

    payload = _loads_payload(row["payload"], MAX_PAYLOAD_BYTES)
    _check_outer_identity(payload, message_type, expected)
    outcome = _outer_outcome(payload, message_type)

    has_inline = "blockerReport" in payload
    has_path = "reportPath" in payload
    if has_inline and "blockerReportPath" in payload:
        raise BlockerReportError("malformed", "inline and path blocker transports are mutually exclusive")

    if has_inline:
        envelope = payload["blockerReport"]
        if not isinstance(envelope, dict):
            raise BlockerReportError("malformed", "inline blocker report must be an object")
        return _blocker(envelope, message_type, outcome, expected, identity, "inline")

    if not has_path:
        if message_type == "worker_done":
            return ParsedMessage("legacy_completion", identity, outcome)
        return ParsedMessage("plain_escalation", identity, None)

    report_path = payload["reportPath"]
    if not isinstance(report_path, str):
        raise BlockerReportError("malformed", "reportPath must be a string")
    _check_text(report_path, "reportPath")
    if read_report is None:
        if message_type == "worker_done":
            return ParsedMessage(
                "legacy_completion_unread_report", identity, outcome,
                notes=("reportPath present but no reader supplied; blocker status unknown",),
            )
        return ParsedMessage("plain_escalation", identity, None,
                             notes=("reportPath present but no reader supplied",))

    document = _read_document(read_report, report_path)
    if document.get("schema") != SCHEMA:
        # Not a blocker envelope: keep the legacy classification untouched.
        if message_type == "worker_done":
            return ParsedMessage("legacy_completion", identity, outcome)
        return ParsedMessage("plain_escalation", identity, None)
    return _blocker(document, message_type, outcome, expected, identity, "report_path")


def _read_document(read_report: ReportReader, report_path: str) -> dict:
    """Run a caller-supplied bounded reader and decode its bytes as one strict JSON object."""
    try:
        raw = read_report(report_path)
    except BlockerReportError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise BlockerReportError("unsafe_input", "report reader failed safely") from exc
    if not isinstance(raw, (bytes, bytearray)):
        raise BlockerReportError("malformed", "reader must return bytes")
    if len(raw) > MAX_REPORT_BYTES:
        raise BlockerReportError("unbounded_input", "report file exceeds the byte bound")
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BlockerReportError("malformed", "report file is not UTF-8") from exc
    return _loads_strict(text, MAX_REPORT_BYTES)


def _trusted_identity(row: Mapping[str, object], expected: Expected) -> Identity:
    message_id = row["id"]
    run_id = row["run_id"]
    sequence = row["sequence"]
    if not _is_str(message_id, _MESSAGE_RE):
        raise BlockerReportError("malformed", "message id has an unexpected shape")
    if not _is_str(run_id, _RUN_RE):
        raise BlockerReportError("malformed", "run id has an unexpected shape")
    if type(sequence) is not int or sequence < 0:
        raise BlockerReportError("malformed", "sequence must be a non-negative integer")
    if run_id != expected.run_id:
        raise BlockerReportError("identity_mismatch", "message run does not match the expected run")
    if row["from_handle"] != expected.sender_handle:
        raise BlockerReportError("identity_mismatch", "sender handle does not match the active dispatch")
    if row["to_handle"] != expected.coordinator_handle:
        raise BlockerReportError("identity_mismatch", "recipient is not the expected coordinator")
    return Identity(
        key=f"orca-msg:{run_id}:{message_id}",
        run_id=run_id,
        message_id=message_id,
        sequence=sequence,
    )


_MAX_REPORTER_CHARS = 200


def parse_retained_failure(
    *,
    run_id: str,
    task_id: str,
    dispatch_id: str,
    message_id: str,
    reported_by: str,
    report_path: str,
    expected: Expected,
    read_report: ReportReader,
) -> ParsedMessage:
    """Classify a blocker report reachable only through a retained failed worker.

    Precondition, enforced by the caller and not verifiable here: the coordinator
    runtime has authenticated an exact Orca worker-show result for this Dispatch
    and passes its identifiers. This function never reads Orca and never builds a
    synthetic inbox row. The retained source has no inbox sequence, so the
    identity sequence is None. Its idempotency key is the same
    `orca-msg:<run_id>:<message_id>` form as the live inbox source, so one Orca
    message yields one key across both carriers.

    The receipt classifies a blocker only. evidence_verified and
    authorizes_remediation stay False.
    """
    for name, value, pattern in (
        ("run_id", run_id, _RUN_RE),
        ("task_id", task_id, _TASK_RE),
        ("dispatch_id", dispatch_id, _DISPATCH_RE),
        ("message_id", message_id, _MESSAGE_RE),
    ):
        if not _is_str(value, pattern):
            raise BlockerReportError("malformed", f"retained {name} has an unexpected shape")
    if not isinstance(reported_by, str) or not reported_by or len(reported_by) > _MAX_REPORTER_CHARS:
        raise BlockerReportError("malformed", "reported_by must be a short non-empty string")
    _check_text(reported_by, "reported_by")
    if run_id != expected.run_id or task_id != expected.task_id:
        raise BlockerReportError("identity_mismatch", "retained run or task does not match the expected scope")
    if dispatch_id != expected.dispatch_id:
        raise BlockerReportError("stale_dispatch", "retained dispatch is not the active dispatch")
    if reported_by != expected.sender_handle:
        raise BlockerReportError("identity_mismatch", "reported_by does not match the dispatch assignee")
    _validate_report_path(report_path)
    document = _read_document(read_report, report_path)
    if document.get("schema") != SCHEMA:
        raise BlockerReportError("malformed", "retained report is not a blocker envelope")
    identity = Identity(
        key=f"orca-msg:{run_id}:{message_id}",
        run_id=run_id,
        message_id=message_id,
        sequence=None,
    )
    return _blocker(document, "retained_failure", None, expected, identity, "retained_report_path")


def _loads_payload(value: object, limit: int) -> dict:
    if not isinstance(value, str):
        raise BlockerReportError("malformed", "payload must be a JSON string")
    return _loads_strict(value, limit)


def _check_nesting_depth(text: str, limit: int) -> None:
    """Reject JSON text nested deeper than `limit` containers, without recursion.

    Tracks string literals and escapes so brackets inside strings are ignored. Text
    that is not valid JSON is left for json.loads to reject with its own error.
    """
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > limit:
                raise BlockerReportError("malformed", f"JSON nesting exceeds {limit} levels")
        elif char in "]}":
            depth -= 1


def _loads_strict(text: str, limit: int) -> dict:
    _check_text(text, "document")
    if _utf8_len(text, "document") > limit:
        raise BlockerReportError("unbounded_input", "JSON document exceeds the byte bound")
    _check_nesting_depth(text, MAX_JSON_DEPTH)

    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict:
        out: dict[str, object] = {}
        for key, item in pairs:
            if key in out:
                raise BlockerReportError("malformed", f"duplicate key {key!r}")
            out[key] = item
        return out

    def reject_constant(name: str) -> object:
        raise BlockerReportError("malformed", f"non-finite number {name} is not allowed")

    try:
        document = json.loads(text, object_pairs_hook=reject_duplicates, parse_constant=reject_constant)
    except BlockerReportError:
        raise
    except (ValueError, RecursionError) as exc:
        # JSONDecodeError, oversized integers (int digit limit) and
        # over-deep nesting all arrive here from untrusted input.
        raise BlockerReportError("malformed", "document is not valid JSON") from exc
    if not isinstance(document, dict):
        raise BlockerReportError("malformed", "document must be a JSON object")
    return document


def _utf8_len(text: str, what: str) -> int:
    """Byte length of `text` as UTF-8; lone surrogates raise a controlled error."""
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise BlockerReportError("unsafe_input", f"{what} contains a lone surrogate") from exc


_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _check_text(value: str, what: str) -> None:
    """Central rule: untrusted text must be encodable UTF-8 with no lone surrogates.

    Well-formed Unicode, including escaped surrogate pairs (which json decodes
    into one astral code point), is not affected.
    """
    if _SURROGATE_RE.search(value) is not None:
        raise BlockerReportError("unsafe_input", f"{what} contains a lone surrogate")
    _utf8_len(value, what)


def _check_nested_text(root: object) -> None:
    """Walk every nested string and key of parsed JSON with an explicit stack."""
    stack: list[object] = [root]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            _check_text(item, "string value")
        elif isinstance(item, dict):
            for key, value in item.items():
                _check_text(key, "key")
                stack.append(value)
        elif isinstance(item, list):
            stack.extend(item)


def _check_outer_identity(payload: dict, message_type: str, expected: Expected) -> None:
    if payload.get("taskId") != expected.task_id:
        raise BlockerReportError("identity_mismatch", "payload task does not match the expected task")
    if payload.get("dispatchId") != expected.dispatch_id:
        raise BlockerReportError("stale_dispatch", "payload dispatch is not the active dispatch")


def _outer_outcome(payload: dict, message_type: str) -> str | None:
    if message_type == "worker_done":
        outcome = payload.get("outcome")
        if not _in(outcome, OUTCOMES):
            raise BlockerReportError("malformed", "worker_done requires outcome succeeded or failed")
        return outcome
    if "outcome" in payload:
        raise BlockerReportError("malformed", "escalation must not carry an outcome")
    return None


def _blocker(
    envelope: dict,
    message_type: str,
    outcome: str | None,
    expected: Expected,
    identity: Identity,
    transport: str,
) -> ParsedMessage:
    _check_nested_text(envelope)
    if set(envelope) - _ENVELOPE_KEYS or not _ENVELOPE_KEYS <= set(envelope):
        missing = _ENVELOPE_KEYS - set(envelope)
        extra = set(envelope) - _ENVELOPE_KEYS
        raise BlockerReportError("malformed", f"envelope keys differ (missing={sorted(missing)}, extra={sorted(extra)})")

    if envelope["schema"] != SCHEMA:
        raise BlockerReportError("malformed", "envelope schema is not the blocker report schema")
    version = envelope["version"]
    if type(version) is not int or version != VERSION:
        raise BlockerReportError("unknown_version", f"unsupported blocker report version {version!r}")

    if envelope["run_id"] != expected.run_id or identity.run_id != expected.run_id:
        raise BlockerReportError("identity_mismatch", "envelope run does not match")
    if envelope["task_id"] != expected.task_id:
        raise BlockerReportError("identity_mismatch", "envelope task does not match")
    if envelope["dispatch_id"] != expected.dispatch_id:
        raise BlockerReportError("stale_dispatch", "envelope dispatch is not the active dispatch")
    for name, pattern in (("run_id", _RUN_RE), ("task_id", _TASK_RE), ("dispatch_id", _DISPATCH_RE)):
        if not _is_str(envelope[name], pattern):
            raise BlockerReportError("malformed", f"envelope {name} has an unexpected shape")

    if message_type == "worker_done" and outcome != "failed":
        raise BlockerReportError("malformed", "a blocker worker_done must carry outcome failed")

    cls = envelope["class"]
    if not _in(cls, CLASSES):
        raise BlockerReportError("malformed", f"unknown blocker class {cls!r}")
    action = envelope["recommended_action"]
    if not _in(action, RECOMMENDED_ACTIONS):
        raise BlockerReportError("malformed", f"unknown recommended action {action!r}")

    deps = _dependencies(envelope["missing_dependencies"], expected.known_dependencies)
    if cls in DEPENDENCY_CLASSES and not deps:
        raise BlockerReportError("malformed", f"class {cls} requires at least one missing dependency")

    refs = _evidence_refs(envelope["evidence_refs"])
    summary = _summary(envelope["summary"])

    report = BlockerReport(
        schema=SCHEMA,
        version=VERSION,
        run_id=envelope["run_id"],
        task_id=envelope["task_id"],
        dispatch_id=envelope["dispatch_id"],
        cls=cls,
        missing_dependencies=deps,
        evidence_refs=refs,
        recommended_action=action,
        summary=summary,
    )
    return ParsedMessage(
        "blocker_report", identity, outcome, transport=transport, report=report,
        notes=("recommended_action is inert data; evidence is not verified",),
    )


def _dependencies(value: object, known: frozenset[str]) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise BlockerReportError("malformed", "missing_dependencies must be a list")
    if len(value) > MAX_LIST_ITEMS:
        raise BlockerReportError("unbounded_input", "too many missing dependencies")
    seen: list[str] = []
    for item in value:
        if not _is_str(item, _DEPENDENCY_RE):
            raise BlockerReportError("malformed", "dependency identifier has an unexpected shape")
        if item in seen:
            raise BlockerReportError("malformed", "duplicate dependency identifier")
        if not _in(item, known):
            raise BlockerReportError("unknown_dependency", "dependency identifier is not in the known set")
        seen.append(item)
    return tuple(seen)


def _evidence_refs(value: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list):
        raise BlockerReportError("malformed", "evidence_refs must be a list")
    if len(value) > MAX_LIST_ITEMS:
        raise BlockerReportError("unbounded_input", "too many evidence references")
    refs: list[tuple[str, str]] = []
    for item in value:
        if not isinstance(item, dict) or set(item) != _EVIDENCE_KEYS:
            raise BlockerReportError("malformed", "evidence reference must have exactly type and value")
        kind, ref = item["type"], item["value"]
        if not _in(kind, EVIDENCE_TYPES):
            raise BlockerReportError("malformed", f"unknown evidence type {kind!r}")
        if kind == "sha256":
            if not _is_str(ref, _SHA256_RE):
                raise BlockerReportError("malformed", "sha256 evidence must be 64 lowercase hex digits")
        elif kind == "message_id":
            if not _is_str(ref, _MESSAGE_RE):
                raise BlockerReportError("malformed", "message_id evidence has an unexpected shape")
        else:
            _safe_repo_path(ref)
        refs.append((kind, ref))
    return tuple(refs)


def _safe_repo_path(ref: object) -> None:
    if not isinstance(ref, str) or len(ref) > _MAX_REPO_PATH:
        raise BlockerReportError("unbounded_input", "repo_path evidence must be a short string")
    if not _REPO_PATH_RE.match(ref) or any(part in (".", "..") for part in ref.split("/")):
        raise BlockerReportError("unsafe_input", "repo_path evidence must be a clean relative path")


def _summary(value: object) -> str:
    if not isinstance(value, str):
        raise BlockerReportError("malformed", "summary must be a string")
    if len(value) > MAX_SUMMARY_CHARS:
        raise BlockerReportError("unbounded_input", "summary exceeds the character bound")
    _check_text(value, "summary")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise BlockerReportError("unsafe_input", "summary contains control characters")
    return value


def _in(value: object, allowed: frozenset[str]) -> bool:
    # Membership in a frozenset raises TypeError for lists and dicts, so
    # untrusted values are type-checked before any hashed lookup.
    return isinstance(value, str) and value in allowed


def _is_str(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.match(value) is not None
