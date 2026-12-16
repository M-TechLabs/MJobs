"""Bounded local-Orca transport for dependency admission (MJ item 59, #1639).

This module is a transport and readback layer only. It does not admit work,
check runtime capacity or policy, keep the coordinator ledger, read worker
output, or expose a CLI. Every Orca call is a fixed argv list run without a
shell. Coordinator text reaches Orca only as validated flag values or as the
stdin body of a preregistered remediation spec. Worker-authored flags, specs,
command text and paths are never accepted.

Placement is always explicit and typed:
  * ``Placement.existing(selector)`` names one exact ``id:`` workspace that the
    operator authorized. ``current``, ``active``, ``path:``, ``branch:``,
    ``name:`` and the coordinator's own workspace are refused.
  * ``Placement.new_child(repo, base_pin, name)`` creates one registered-repo
    child workspace pinned to a full commit SHA, with setup skipped.

Outcome vocabulary:
  start:  ready | live_unready | failed_start | failed_with_residuals |
          placement_mismatch | placement_unproven | identity_mismatch | lineage_mismatch |
          rejected | not_launched | unknown | refused
  create: created | rejected | not_launched | unknown | conflict | duplicate_marker | refused
  replay: landed | hold
``unknown`` and ``hold`` mean a mutation may already have taken effect. The
caller must reconcile (``reconcile_task``, ``replay_readback``) and must not
resend. Orca's documented ``count`` on inbox reads is the number of rows
returned, not the total, so a full page is refused rather than trusted.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

ORCA_EXECUTABLE = "orca"
ORCA_ENVIRONMENT = "local"
READ_TIMEOUT_SECONDS = 30.0
TASK_CREATE_TIMEOUT_SECONDS = 60.0
MUTATION_TIMEOUT_MARGIN_SECONDS = 30.0
MAX_MUTATION_TIMEOUT_SECONDS = 330.0
MAX_STDOUT_BYTES = 4 * 1024 * 1024
MAX_MESSAGE_CHARS = 240
WORKER_PAGE_LIMIT = 100
MAX_WORKER_PAGES = 10
MAX_WORKERS_PER_RUN = 1000
MAX_TASKS_PER_RUN = 500
MAX_INBOX_LIMIT = 100
MAX_DISPATCHES_PER_TASK = 3
MAX_SPEC_CHARS = 20000
MAX_TITLE_CHARS = 120
MAX_ITEM = 10 ** 9
MIN_TIMEOUT_MS = 1000
MAX_TIMEOUT_MS = 300000
TERMINAL_STATES = ("active", "reclaimable", "retained", "release_pending", "release_unknown", "released")
KNOWN_TERMINAL_STATES = frozenset({"active", "reclaimable", "retained", "release_pending",
                                  "release_unknown", "released"})
TASK_STATUSES = frozenset({"pending", "ready", "dispatched", "completed", "failed", "blocked"})
DISPATCH_TERMINAL_STATUSES = frozenset({"failed", "completed", "canceled", "cancelled", "stopped",
                                        "released", "superseded", "retired", "abandoned", "settled"})
LIVE_WORKER_STATES = frozenset({"starting", "ready", "running", "live"})
# Documented settled (dispatch.status, worker.state) pairs, observed in Orca's worker-show and
# worker-list records. Any other pair, including an unknown or contradictory one, is not settled.
SETTLED_LIFECYCLES = frozenset({("completed", "succeeded"), ("failed", "failed"), ("failed", "stopped")})
# The settled pairs that describe a failed attempt, the only kind a retry may build on.
RETRY_FAILURE_LIFECYCLES = frozenset({("failed", "failed"), ("failed", "stopped")})
STORE_CLAIM_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,128}$")
# Orca's own usage-error code: rejected before any side effect.
DEFINITE_VALIDATION_CODES = frozenset({"invalid_argument"})

# Explicit launch profiles. No effort escalation and no other agent or model.
# Claude takes the bare model alias ``haiku`` (the configured model), no effort.
PROFILES: dict[str, tuple[str, str, str | None]] = {
    "codex-gpt-6-luna-medium": ("codex", "gpt-6-luna", "medium"),
    "claude-haiku": ("claude", "haiku", None),
}

RUN_RE = re.compile(r"^run_[A-Za-z0-9]{6,64}$")
TASK_RE = re.compile(r"^task_[A-Za-z0-9]{6,64}$")
DISPATCH_RE = re.compile(r"^ctx_[A-Za-z0-9]{6,64}$")
REQUEST_RE = re.compile(r"^[A-Za-z0-9_:.-]{8,128}$")
HANDLE_RE = re.compile(r"^[A-Za-z0-9_:.-]{1,128}$")
# Store-canonical remediation marker (exact pattern); the legacy MJOBS-DAI form stays accepted.
CANONICAL_MARKER_RE = re.compile(r"^mjobs-remediation-[0-9a-f]{64}$")
LEGACY_MARKER_RE = re.compile(r"^MJOBS-DAI-[A-Za-z0-9]{16,64}$")
MARKER_TOKEN_BOUNDARY = r"(?<![A-Za-z0-9_-]){}(?![A-Za-z0-9_-])"
TASK_ACCEPTED_STATUSES = frozenset({"pending", "ready"})
TITLE_RE = re.compile(r"^[A-Za-z0-9 _.,:()#/\[\]-]{3,%d}$" % MAX_TITLE_CHARS)
WORKSPACE_SELECTOR_RE = re.compile(r"^id:[A-Za-z0-9_.:\\/-]{1,200}$")
REPO_SELECTOR_RE = re.compile(r"^id:[A-Za-z0-9_.:-]{1,120}$")
BASE_PIN_RE = re.compile(r"^[0-9a-f]{40}$")
WORKSPACE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,80}$")
CURSOR_RE = re.compile(r"^[A-Za-z0-9_\-=+/.:]{1,512}$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
COMPLETED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})$")
MAX_REPORT_TEXT_CHARS = 20000
MAX_REPORT_PATH_CHARS = 512
MAX_REPORT_FILES = 1000
# Retained failure record: the exact key set Orca stores in dispatch.lastFailure (a JSON string).
LAST_FAILURE_KEYS = frozenset({"provenance", "outcome", "messageId", "reportedBy", "subject", "body",
                               "completedBy", "filesModified", "reportPath", "completedAt"})
# Verbs that accept --from. Orca rejects it on every other verb, so it is sent only to these.
FROM_VERBS = frozenset({"task-list", "dispatch-show", "task-create", "worker-start"})


class AdapterError(Exception):
    """A read or readback could not be proven; the caller must fail closed."""


@dataclass(frozen=True)
class Placement:
    """Typed, operator-authorized workspace placement. Never worker-authored."""

    kind: str
    workspace_id: str | None = None  # full ``id:`` selector for kind "existing"
    repo: str | None = None          # ``id:`` selector for kind "new_child"
    base_pin: str | None = None      # full 40-hex commit SHA for kind "new_child"
    name: str | None = None

    def __post_init__(self) -> None:
        if self.kind == "existing":
            if (not isinstance(self.workspace_id, str) or not WORKSPACE_SELECTOR_RE.fullmatch(self.workspace_id)
                    or ".." in self.workspace_id.split(":", 1)[1]):
                raise AdapterError("existing placement needs one exact id: workspace selector")
            if any(self.workspace_id.startswith(f"id:{word}") for word in ("current", "active", "new-")):
                raise AdapterError("placement may not name the coordinator or a dynamic selector")
            if self.repo or self.base_pin or self.name:
                raise AdapterError("existing placement takes no creation fields")
        elif self.kind == "new_child":
            if not isinstance(self.repo, str) or not REPO_SELECTOR_RE.fullmatch(self.repo):
                raise AdapterError("new-child placement needs one registered repo id: selector")
            if not isinstance(self.base_pin, str) or not BASE_PIN_RE.fullmatch(self.base_pin):
                raise AdapterError("new-child placement needs a full 40-hex base commit pin")
            if not isinstance(self.name, str) or not WORKSPACE_NAME_RE.fullmatch(self.name):
                raise AdapterError("new-child placement name is outside its bound")
            if self.workspace_id is not None:
                raise AdapterError("new-child placement cannot name an existing workspace")
        else:
            raise AdapterError("placement kind is not supported")

    @classmethod
    def existing(cls, workspace_id: str) -> "Placement":
        return cls(kind="existing", workspace_id=workspace_id)

    @classmethod
    def new_child(cls, *, repo: str, base_pin: str, name: str) -> "Placement":
        return cls(kind="new_child", repo=repo, base_pin=base_pin, name=name)

    @property
    def stripped_id(self) -> str | None:
        return self.workspace_id[3:] if self.workspace_id else None

    def argv(self) -> list[str]:
        if self.kind == "existing":
            return ["--worktree", str(self.workspace_id)]
        return ["--worktree", "new-child", "--repo", str(self.repo), "--base-branch", str(self.base_pin),
                "--name", str(self.name), "--setup", "skip"]


@dataclass(frozen=True)
class LaunchSettings:
    """A named, approved launch profile plus a bounded timeout."""

    profile: str
    timeout_ms: int = 120000

    def __post_init__(self) -> None:
        if not isinstance(self.profile, str) or self.profile not in PROFILES:
            raise AdapterError("launch profile is not in the approved set")
        if (not isinstance(self.timeout_ms, int) or isinstance(self.timeout_ms, bool)
                or not MIN_TIMEOUT_MS <= self.timeout_ms <= MAX_TIMEOUT_MS):
            raise AdapterError("launch timeout is outside the approved bounds")

    @property
    def agent(self) -> str:
        return PROFILES[self.profile][0]

    @property
    def model(self) -> str:
        return PROFILES[self.profile][1]

    @property
    def effort(self) -> str | None:
        return PROFILES[self.profile][2]

    def argv(self) -> list[str]:
        args = ["--agent", self.agent, "--model", self.model]
        if self.effort is not None:
            args += ["--effort", self.effort]
        return args


@dataclass(frozen=True)
class CallRecord:
    operation: str
    status: str  # exited | not_launched | timed_out | oversized | bad_output
    returncode: int | None
    payload: Mapping[str, Any] | None
    error_code: str | None
    message: str


@dataclass(frozen=True)
class TaskSnapshot:
    run_id: str
    tasks: tuple[Mapping[str, Any], ...]
    legacy_read_only: bool
    result_run: str | None = None  # the result's explicit runId, when Orca reports one


@dataclass(frozen=True)
class DispatchRecord:
    dispatch_id: str
    run_id: str
    task_id: str
    status: str
    worker_state: str
    residual_resources: tuple[Any, ...]
    retry_of: str | None
    created_at: str
    workspace_ids: tuple[str, ...]
    start_options: Mapping[str, Any]
    terminal_state: str

    @property
    def settled(self) -> bool:
        """Settled only for an allowlisted (status, state) pair with a verified empty residual list.

        Competing effects are checked separately against the single-response active inventory,
        never against a paginated roster.
        """
        return ((self.status, self.worker_state) in SETTLED_LIFECYCLES
                and isinstance(self.residual_resources, tuple) and len(self.residual_resources) == 0)

    @property
    def retry_proven_failed(self) -> bool:
        return self.settled and (self.status, self.worker_state) in RETRY_FAILURE_LIFECYCLES


@dataclass(frozen=True)
class Reconciliation:
    run_id: str
    task_id: str
    task_status: str | None
    dispatches: tuple[DispatchRecord, ...]
    verdict: str  # task_absent | absent | single | multiple
    quiescent: bool
    retry_candidate: str | None
    needs_intervention: bool


@dataclass(frozen=True)
class StartOutcome:
    outcome: str
    dispatch_id: str | None
    state: str | None
    reason: str
    error_code: str | None = None
    existing_dispatch_ids: tuple[str, ...] = ()
    workspace_ids: tuple[str, ...] = ()
    kept_open: bool | None = None


@dataclass(frozen=True)
class AcceptedTaskRegistration:
    """A remediation task proven by an exact task-list readback. Owned by Orca; nothing here is assignee-bound."""
    run_id: str
    task_id: str
    marker: str
    spec_sha256: str
    task_title: str
    status: str
    request_fingerprint: str


@dataclass(frozen=True)
class CreateOutcome:
    """create outcomes: created | rejected | not_launched | unknown | conflict | duplicate_marker | refused.

    ``registration`` is set only for ``created``. ``conflict`` means a readback contradicts the
    receipt, so a mutation may have landed and the caller must hold and reconcile.
    """
    outcome: str
    task_id: str | None
    reason: str
    error_code: str | None = None
    existing_task_ids: tuple[str, ...] = ()
    request_fingerprint: str | None = None
    registration: AcceptedTaskRegistration | None = None
    # Absence is one readback's view. It never authorizes a resend, so this stays False everywhere.
    authorizes_resend: bool = False


@dataclass(frozen=True)
class ReplayReadback:
    outcome: str  # landed | hold
    request_status: str | None
    dispatch_id: str | None
    reason: str
    reconciliation: Reconciliation | None = None


@dataclass(frozen=True)
class CoordinatorInbox:
    """Full coordinator-mailbox rows as Orca returned them. ``truncated`` means the page filled."""
    rows: tuple[Mapping[str, Any], ...]
    truncated: bool


@dataclass(frozen=True)
class RetainedWorkerFailure:
    """A failed worker's own report, read from the dispatch's retained ``lastFailure`` record."""
    run_id: str
    task_id: str
    dispatch_id: str
    message_id: str
    reported_by: str
    report_path: str | None
    completed_at: str


Runner = Callable[..., Any]


def _default_runner(argv: Sequence[str], *, input_bytes: bytes | None, timeout: float,
                    env: Mapping[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), input=input_bytes, capture_output=True, shell=False,
                          timeout=timeout, env=dict(env), check=False)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _check_marker(marker: Any) -> str:
    if isinstance(marker, str) and (CANONICAL_MARKER_RE.fullmatch(marker) or LEGACY_MARKER_RE.fullmatch(marker)):
        return marker
    raise AdapterError("marker is not a canonical or legacy remediation marker")


def _marker_hits(spec: str, marker: str) -> int:
    """Count exact occurrences of the marker as a whole token, never inside a longer identifier."""
    return len(re.findall(MARKER_TOKEN_BOUNDARY.format(re.escape(marker)), spec))


def _run_scope(row: Mapping[str, Any], run_id: str) -> str:
    """``ok`` when every explicit run key equals run_id; ``missing`` when none is present; else ``conflict``."""
    values = [row[key] for key in ("run_id", "runId") if key in row]
    if not values:
        return "missing"
    return "ok" if all(value == run_id for value in values) else "conflict"


def _validate_request(run_id: str, title: str, spec: str, marker: str, replay_request_id: str | None) -> None:
    _check(RUN_RE, run_id, "run id")
    _check_marker(marker)
    if not isinstance(title, str) or not TITLE_RE.fullmatch(title):
        raise AdapterError("remediation title is outside its bound")
    if not isinstance(spec, str) or not 1 <= len(spec) <= MAX_SPEC_CHARS or "\x00" in spec:
        raise AdapterError("remediation spec is outside its bound")
    if _marker_hits(spec, marker) != 1:
        raise AdapterError("remediation spec must contain its marker exactly once as a whole token")
    if replay_request_id is not None:
        _check(REQUEST_RE, replay_request_id, "replay request id")


def request_fingerprint(run_id: str, title: str, spec: str, marker: str, request_id: str | None,
                        task_id: str | None = None) -> str:
    """Canonical digest of one request and its proven task identity. The spec enters only as its SHA-256."""
    body = json.dumps({"requestId": request_id, "runId": run_id, "marker": marker, "taskId": task_id,
                       "title": title, "specSha256": hashlib.sha256(spec.encode("utf-8")).hexdigest()},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(body.encode("ascii")).hexdigest()


def _sanitize(text: str) -> str:
    return " ".join(CONTROL_RE.sub(" ", text).split())[:MAX_MESSAGE_CHARS]


def _check(pattern: re.Pattern[str], value: Any, name: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise AdapterError(f"{name} is not a valid identifier")
    return value


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _mutation_timeout(timeout_ms: int) -> float:
    return min(max(60.0, timeout_ms / 1000 + MUTATION_TIMEOUT_MARGIN_SECONDS), MAX_MUTATION_TIMEOUT_SECONDS)


def _dispatch_id_of(result: Mapping[str, Any]) -> str | None:
    nested = result.get("dispatch") if isinstance(result.get("dispatch"), dict) else {}
    value = result.get("dispatchId", nested.get("id"))
    return value if isinstance(value, str) and DISPATCH_RE.fullmatch(value) else None


def _receipt_workspace_ids(result: Mapping[str, Any]) -> tuple[str, ...]:
    ids: list[str] = []
    for effect in result.get("effects") or []:
        if isinstance(effect, dict) and effect.get("kind") == "worktree" and isinstance(effect.get("id"), str):
            ids.append(effect["id"])
    if isinstance(result.get("workspace"), str):
        ids.append(result["workspace"])
    return tuple(sorted(set(ids)))


def placement_verdict(placement: Placement, workspace_ids: Sequence[str],
                      start_options: Mapping[str, Any]) -> tuple[str, str]:
    """Return (matched | mismatch | unproven, reason) for one exact placement."""
    if placement.kind == "existing":
        selector = placement.workspace_id or ""
        if not workspace_ids:
            return "unproven", "no workspace identity was returned"
        if all(value in (selector, placement.stripped_id) for value in workspace_ids):
            return "matched", "workspace identity matches the authorized selector"
        return "mismatch", "returned workspace differs from the authorized selector"
    if not workspace_ids:
        return "unproven", "new-child workspace identity was not returned"
    wanted = {"worktree": "new-child", "name": placement.name, "baseBranch": placement.base_pin,
              "repo": placement.repo, "setup": "skip"}
    missing = [key for key in wanted if key not in start_options]
    if missing:
        return "unproven", "start options lack " + ",".join(missing)
    if any(start_options[key] != value for key, value in wanted.items()):
        return "mismatch", "new-child start options differ from the approved placement"
    return "matched", "new-child start options match the approved placement"


class OrcaTransport:
    """Fixed-argv transport to the local Orca orchestration verbs."""

    def __init__(self, *, coordinator_handle: str, coordinator_workspace_ids: Sequence[str] = (),
                 runner: Runner | None = None, executable: str = ORCA_EXECUTABLE) -> None:
        self._handle = _check(HANDLE_RE, coordinator_handle, "coordinator handle")
        self._forbidden = frozenset(coordinator_workspace_ids)
        self._runner: Runner = runner or _default_runner
        self._executable = executable

    # ----- transport -------------------------------------------------------
    def _invoke(self, operation: str, args: Sequence[str], *, mutating: bool,
                input_text: str | None = None, timeout: float = READ_TIMEOUT_SECONDS) -> CallRecord:
        if operation not in {"task-list", "worker-list", "worker-show", "dispatch-show", "request-show",
                             "inbox", "task-create", "worker-start"}:
            raise AdapterError("operation is not in the adapter allowlist")
        caller = ("--from", self._handle) if operation in FROM_VERBS else ()
        argv = (self._executable, "orchestration", operation, *args,
                "--environment", ORCA_ENVIRONMENT, *caller, "--json")
        for part in argv:
            if not isinstance(part, str) or "\x00" in part or "\n" in part or "\r" in part:
                raise AdapterError("argv element is not a plain string")
        env = dict(os.environ)
        if not mutating:
            env.pop("ORCA_AGENT_SESSION_ID", None)
        input_bytes = input_text.encode("utf-8") if input_text is not None else None
        try:
            proc = self._runner(argv, input_bytes=input_bytes, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            return CallRecord(operation, "timed_out", None, None, None, "timed out")
        except OSError as exc:
            return CallRecord(operation, "not_launched", None, None, None,
                              _sanitize(f"not launched: {exc.__class__.__name__}"))
        stdout = proc.stdout or b""
        if isinstance(stdout, str):
            stdout = stdout.encode("utf-8")
        if len(stdout) > MAX_STDOUT_BYTES:
            return CallRecord(operation, "oversized", proc.returncode, None, None, "stdout exceeded bound")
        try:
            payload = json.loads(stdout.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
        except (UnicodeDecodeError, ValueError):
            return CallRecord(operation, "bad_output", proc.returncode, None, None, "stdout is not one JSON object")
        if not isinstance(payload, dict):
            return CallRecord(operation, "bad_output", proc.returncode, None, None, "JSON root is not an object")
        error = payload.get("error") if payload.get("ok") is False else None
        code = error.get("code") if isinstance(error, dict) and isinstance(error.get("code"), str) else None
        message = error.get("message") if isinstance(error, dict) and isinstance(error.get("message"), str) else ""
        return CallRecord(operation, "exited", proc.returncode, payload, code, _sanitize(message))

    def _require_ok(self, record: CallRecord) -> dict[str, Any]:
        if record.status != "exited" or record.payload is None or record.payload.get("ok") is not True:
            raise AdapterError(f"{record.operation} failed closed: {record.error_code or record.status}")
        result = record.payload.get("result")
        if not isinstance(result, dict):
            raise AdapterError(f"{record.operation} returned no result object")
        return result

    def _check_placement_allowed(self, placement: Placement) -> None:
        if placement.kind == "existing" and placement.stripped_id in self._forbidden:
            raise AdapterError("placement names the coordinator's own workspace")

    # ----- reads -----------------------------------------------------------
    def list_tasks(self, run_id: str) -> TaskSnapshot:
        _check(RUN_RE, run_id, "run id")
        result = self._require_ok(self._invoke("task-list", ("--run", run_id, "--full"), mutating=False))
        if result.get("runId") not in (None, run_id):
            raise AdapterError("task-list names a different run")
        tasks, count = result.get("tasks"), result.get("count")
        if not isinstance(tasks, list) or not isinstance(count, int) or isinstance(count, bool):
            raise AdapterError("task-list has no complete task list")
        if count != len(tasks) or len(tasks) > MAX_TASKS_PER_RUN:
            raise AdapterError("task-list is truncated or exceeds its bound")
        seen: set[str] = set()
        for task in tasks:
            if not isinstance(task, dict):
                raise AdapterError("task-list row is not an object")
            task_id = _check(TASK_RE, task.get("id"), "task id")
            if task_id in seen:
                raise AdapterError("task-list repeats a task id")
            seen.add(task_id)
            if task.get("status") not in TASK_STATUSES or not isinstance(task.get("spec"), str):
                raise AdapterError("task-list row has an unknown status or no spec")
            if task.get("spec_truncated") is True:
                raise AdapterError("task-list spec is truncated")
        legacy = result.get("legacyReadOnly")
        if not isinstance(legacy, bool):
            raise AdapterError("task-list does not state its legacy mode")
        return TaskSnapshot(run_id, tuple(tasks), legacy, result.get("runId"))

    def find_task(self, snapshot: TaskSnapshot, task_id: str) -> Mapping[str, Any] | None:
        _check(TASK_RE, task_id, "task id")
        matches = [task for task in snapshot.tasks if task.get("id") == task_id]
        if len(matches) > 1:
            raise AdapterError("task id is duplicated in the run")
        return matches[0] if matches else None

    def list_run_workers(self, run_id: str) -> tuple[dict[str, Any], ...]:
        """INFORMATIONAL ONLY: a paginated dispatch roster for one Run.

        Never use this as proof of absence, sole eligibility, retry lineage or a receipt. Pages are
        read as separate responses and may be composed from different moments. Admission uses
        ``task_dispatch`` and ``active_inventory`` instead.

        Complete dispatch inventory for one Run, read through bounded cursor pages.

        Orca's full view reports ``page.{limit,total,hasMore,nextCursor}`` and a
        run-wide ``counts`` object. The inventory is accepted only when every
        page is consistent: the scope names this run, ``hasMore`` and the cursor
        agree, no cursor repeats, ``total`` and ``counts`` do not change during
        the read, no dispatch repeats, every row names this run, the row count
        equals ``total``, and the counts match the rows. A row whose
        ``terminalState`` is null is kept, is never settled, and is never
        silently dropped. Any contradiction raises ``AdapterError`` (hold).
        """
        _check(RUN_RE, run_id, "run id")
        rows_by_id: dict[str, dict[str, Any]] = {}
        seen_cursors: set[str] = set()
        cursor: str | None = None
        total: int | None = None
        counts: dict[str, int] | None = None
        for _ in range(MAX_WORKER_PAGES):
            args = ["--run", run_id, "--limit", str(WORKER_PAGE_LIMIT), "--full"]
            if cursor is not None:
                args += ["--cursor", cursor]
            result = self._require_ok(self._invoke("worker-list", args, mutating=False))
            scope = result.get("scope")
            if not isinstance(scope, dict) or scope.get("source") != "flag" or scope.get("run") != run_id:
                raise AdapterError("worker-list is not scoped to the requested run")
            page = result.get("page")
            if not isinstance(page, dict):
                raise AdapterError("worker-list has no page metadata; an empty or partial read is not proven")
            page_limit, page_total = page.get("limit"), page.get("total")
            has_more, next_cursor = page.get("hasMore"), page.get("nextCursor")
            if page_limit != WORKER_PAGE_LIMIT or not _is_count(page_total) or not isinstance(has_more, bool):
                raise AdapterError("worker-list page metadata is malformed")
            if has_more:
                if not isinstance(next_cursor, str) or not CURSOR_RE.fullmatch(next_cursor):
                    raise AdapterError("worker-list reports more pages without a valid cursor")
                if next_cursor in seen_cursors:
                    raise AdapterError("worker-list cursor repeats; refusing a looping read")
                seen_cursors.add(next_cursor)
            elif next_cursor is not None:
                raise AdapterError("worker-list reports no more pages but still gives a cursor")
            if total is None:
                total = page_total
            elif page_total != total:
                raise AdapterError("worker-list total changed during the read; hold and re-read later")
            page_counts = result.get("counts")
            if not isinstance(page_counts, dict) or not all(
                    isinstance(k, str) and _is_count(v) for k, v in page_counts.items()):
                raise AdapterError("worker-list counts are missing or malformed")
            if counts is None:
                counts = dict(page_counts)
            elif page_counts != counts:
                raise AdapterError("worker-list counts changed during the read; hold and re-read later")
            rows = result.get("workers")
            if not isinstance(rows, list) or len(rows) > WORKER_PAGE_LIMIT:
                raise AdapterError("worker-list rows are missing or exceed the page limit")
            for row in rows:
                if not isinstance(row, dict):
                    raise AdapterError("worker-list row is not an object")
                dispatch_id = _check(DISPATCH_RE, row.get("dispatchId"), "dispatch id")
                _check(TASK_RE, row.get("taskId"), "task id")
                if row.get("runId") != run_id:
                    raise AdapterError("worker-list row names a different run")
                terminal = row.get("terminalState")
                if terminal is not None and terminal not in KNOWN_TERMINAL_STATES:
                    raise AdapterError("worker-list row has an unknown terminal state")
                if dispatch_id in rows_by_id:
                    raise AdapterError("worker-list repeats a dispatch across or within pages")
                rows_by_id[dispatch_id] = row
            if len(rows_by_id) > MAX_WORKERS_PER_RUN:
                raise AdapterError("worker-list inventory exceeds its bound")
            if not has_more:
                break
            cursor = next_cursor
        else:
            raise AdapterError("worker-list exceeded its page bound; inventory incomplete")
        if total is None or counts is None or len(rows_by_id) != total:
            raise AdapterError("worker-list rows do not match the reported total")
        accounted: dict[str, int] = {}
        for row in rows_by_id.values():
            if row["terminalState"] is not None:
                accounted[row["terminalState"]] = accounted.get(row["terminalState"], 0) + 1
        if any(accounted.get(state, 0) != count for state, count in counts.items()) or any(
                state not in counts for state in accounted):
            raise AdapterError("worker-list counts contradict its rows")
        return tuple(rows_by_id[key] for key in sorted(rows_by_id))

    def show_dispatch(self, dispatch_id: str, run_id: str, task_id: str,
                      terminal_state: str = "active") -> DispatchRecord:
        _check(DISPATCH_RE, dispatch_id, "dispatch id")
        _check(RUN_RE, run_id, "run id")
        _check(TASK_RE, task_id, "task id")
        result = self._require_ok(self._invoke("worker-show", ("--dispatch", dispatch_id, "--full"), mutating=False))
        dispatch = result.get("dispatch")
        worker = result.get("worker")
        if not isinstance(dispatch, dict) or not isinstance(worker, dict):
            raise AdapterError("worker-show has no dispatch or worker object")
        if (dispatch.get("id") != dispatch_id or dispatch.get("runId") != run_id
                or dispatch.get("taskId") != task_id):
            raise AdapterError("worker-show identity does not match the requested dispatch")
        if worker.get("dispatchId") not in (None, dispatch_id):
            raise AdapterError("worker-show worker names a different dispatch (stale or conflicting identity)")
        status, state, created = dispatch.get("status"), worker.get("state"), dispatch.get("createdAt")
        if not isinstance(status, str) or not status or not isinstance(state, str) or not state \
                or not isinstance(created, str):
            raise AdapterError("worker-show has no lifecycle status, state or creation time")
        # Only a real list is accepted. A missing, null or object residual is not "no residuals".
        if "residualResources" not in worker or not isinstance(worker["residualResources"], list):
            raise AdapterError("worker-show residual resources are missing or not a list")
        residual = worker["residualResources"]
        retry_of = dispatch.get("retryOfDispatchId")
        ids = {worker.get("worktreeId"), (worker.get("startOptions") or {}).get("resolvedWorktreeId")}
        workspace_ids = tuple(sorted(value for value in ids if isinstance(value, str) and value))
        start_options = worker.get("startOptions") if isinstance(worker.get("startOptions"), dict) else {}
        return DispatchRecord(dispatch_id, run_id, task_id, status, state, tuple(residual),
                              retry_of if isinstance(retry_of, str) else None, created,
                              workspace_ids, start_options, terminal_state)

    def task_dispatch(self, run_id: str, task_id: str) -> str | None:
        """Task-scoped identity: the dispatch Orca reports for this task, or None when it reports none.

        ``dispatch-show --task`` returns one record, so its completeness for tasks with several
        dispatches is not proven here. Callers therefore compare it with a recorded prior attempt
        and never treat a non-null value as the only attempt that exists.
        """
        _check(RUN_RE, run_id, "run id")
        _check(TASK_RE, task_id, "task id")
        result = self._require_ok(self._invoke("dispatch-show", ("--task", task_id), mutating=False))
        if "dispatch" not in result:
            raise AdapterError("dispatch-show reports no dispatch field")
        dispatch = result.get("dispatch")
        if dispatch is None:
            return None
        if not isinstance(dispatch, dict):
            raise AdapterError("dispatch-show dispatch is malformed")
        if dispatch.get("task_id") != task_id or dispatch.get("run_id") != run_id:
            raise AdapterError("dispatch-show names another task or run")
        dispatch_id = dispatch.get("id")
        if not isinstance(dispatch_id, str) or not DISPATCH_RE.fullmatch(dispatch_id):
            raise AdapterError("dispatch-show dispatch id is malformed")
        return dispatch_id

    def active_inventory(self, run_id: str) -> tuple[dict[str, Any], ...]:
        """Live dispatches of one Run from a single response, used as a competing-effect guard.

        Only one page is accepted. A response that reports more pages is refused, so the guard
        never asserts a stable multi-page snapshot. The result is a snapshot of this response only.
        """
        _check(RUN_RE, run_id, "run id")
        result = self._require_ok(self._invoke(
            "worker-list", ("--run", run_id, "--terminal-state", "active", "--limit",
                            str(WORKER_PAGE_LIMIT), "--full"), mutating=False))
        scope = result.get("scope")
        if not isinstance(scope, dict) or scope.get("source") != "flag" or scope.get("run") != run_id:
            raise AdapterError("active inventory is not scoped to the requested run")
        page = result.get("page")
        if not isinstance(page, dict) or page.get("hasMore") is not False or page.get("nextCursor") is not None:
            raise AdapterError("active inventory spans more than one response; competing effects not proven")
        rows = result.get("workers")
        if not isinstance(rows, list) or page.get("total") != len(rows):
            raise AdapterError("active inventory total does not match its rows")
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise AdapterError("active inventory row is not an object")
            dispatch_id = _check(DISPATCH_RE, row.get("dispatchId"), "dispatch id")
            _check(TASK_RE, row.get("taskId"), "task id")
            if row.get("runId") != run_id or row.get("terminalState") != "active" or dispatch_id in seen:
                raise AdapterError("active inventory row is inconsistent")
            seen.add(dispatch_id)
        return tuple(rows)

    def _lineage_ok(self, run_id: str, task_id: str, dispatch: DispatchRecord) -> str | None:
        """Walk retry_of links through task-scoped worker-show readbacks; return a refusal reason."""
        seen = {dispatch.dispatch_id}
        current = dispatch
        for _ in range(MAX_DISPATCHES_PER_TASK):
            if current.retry_of is None:
                return None
            if current.retry_of in seen:
                return "retry lineage loops"
            seen.add(current.retry_of)
            current = self.show_dispatch(current.retry_of, run_id, task_id)
        return "retry lineage exceeds the attempt budget"

    def reconcile_task(self, run_id: str, task_id: str) -> Reconciliation:
        """Readback for a lost receipt, from task-scoped identity and the single active response.

        ``verdict`` is ``absent`` when Orca reports no dispatch for the task, ``single`` when it
        reports one (its completeness is not claimed), or ``task_absent``. ``quiescent`` needs a
        settled dispatch and no live row for the task in the active response.
        """
        snapshot = self.list_tasks(run_id)
        task = self.find_task(snapshot, task_id)
        if task is None:
            return Reconciliation(run_id, task_id, None, (), "task_absent", False, None, True)
        dispatch_id = self.task_dispatch(run_id, task_id)
        if dispatch_id is None:
            live_rows = [row for row in self.active_inventory(run_id) if row["taskId"] == task_id]
            needs = bool(live_rows) or task.get("status") != "ready"
            return Reconciliation(run_id, task_id, str(task.get("status")), (), "absent", not live_rows,
                                  None, needs)
        dispatch = self.show_dispatch(dispatch_id, run_id, task_id)
        live_rows = [row for row in self.active_inventory(run_id) if row["taskId"] == task_id]
        lineage_problem = self._lineage_ok(run_id, task_id, dispatch)
        quiescent = dispatch.settled and not live_rows and lineage_problem is None
        candidate = dispatch.dispatch_id if (quiescent and dispatch.retry_proven_failed) else None
        needs = not quiescent
        return Reconciliation(run_id, task_id, str(task.get("status")), (dispatch,), "single", quiescent,
                              candidate, needs)

    def find_marker_tasks(self, run_id: str, marker: str) -> tuple[str, ...]:
        _check_marker(marker)
        snapshot = self.list_tasks(run_id)
        return tuple(sorted(str(task["id"]) for task in snapshot.tasks if _marker_hits(task["spec"], marker)))

    def request_show(self, request_id: str) -> dict[str, Any]:
        """Read whether a prior mutation request took effect; never replays it."""
        _check(REQUEST_RE, request_id, "request id")
        return self._require_ok(self._invoke("request-show", ("--request", request_id), mutating=False))

    def read_inbox(self, run_id: str, limit: int) -> tuple[Mapping[str, Any], ...]:
        """Read-only full inbox view. Never runs ``check``, which consumes mail.

        Orca reports ``count`` as the rows returned and offers no cursor, so a
        page that fills the limit may be truncated and is refused.
        """
        _check(RUN_RE, run_id, "run id")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_INBOX_LIMIT:
            raise AdapterError("inbox limit is outside its bound")
        result = self._require_ok(self._invoke("inbox", ("--run", run_id, "--limit", str(limit), "--full"),
                                               mutating=False))
        rows, count = result.get("messages"), result.get("count")
        if not isinstance(rows, list) or not isinstance(count, int) or count != len(rows):
            raise AdapterError("inbox is missing its message list or count")
        if len(rows) >= limit:
            raise AdapterError("inbox page is full; completeness cannot be proven, refusing")
        if any(not isinstance(row, dict) for row in rows):
            raise AdapterError("inbox row is not an object")
        return tuple(rows)

    def read_coordinator_inbox(self, run_id: str, limit: int) -> CoordinatorInbox:
        """Read-only coordinator mailbox (``--terminal run:<run_id>``). Never consumes mail.

        Rows are returned exactly as Orca reports them. A page that fills ``limit`` is marked
        ``truncated``; it is not proof of anything absent. Callers must not treat a missing row as
        evidence that an event never happened.
        """
        _check(RUN_RE, run_id, "run id")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_INBOX_LIMIT:
            raise AdapterError("inbox limit is outside its bound")
        result = self._require_ok(self._invoke(
            "inbox", ("--terminal", f"run:{run_id}", "--limit", str(limit), "--full"), mutating=False))
        rows, count = result.get("messages"), result.get("count")
        if not isinstance(rows, list) or not isinstance(count, int) or isinstance(count, bool) \
                or count != len(rows):
            raise AdapterError("coordinator inbox is missing its message list or count")
        if len(rows) > limit:
            raise AdapterError("coordinator inbox exceeds the requested limit")
        if any(not isinstance(row, dict) for row in rows):
            raise AdapterError("coordinator inbox row is not an object")
        return CoordinatorInbox(tuple(rows), truncated=len(rows) >= limit)

    def read_retained_worker_failure(self, run_id: str, task_id: str,
                                     dispatch_id: str) -> RetainedWorkerFailure | None:
        """Read a failed attempt's retained worker report, bound to its exact run, task and dispatch.

        Returns ``None`` only when the dispatch carries no ``lastFailure`` record. Any record that
        is present must be a verified failed, settled attempt whose report is well formed and whose
        reporter is the dispatch's assignee; anything else raises ``AdapterError``.
        """
        _check(RUN_RE, run_id, "run id")
        _check(TASK_RE, task_id, "task id")
        _check(DISPATCH_RE, dispatch_id, "dispatch id")
        result = self._require_ok(self._invoke("worker-show", ("--dispatch", dispatch_id, "--full"),
                                               mutating=False))
        dispatch, worker = result.get("dispatch"), result.get("worker")
        if not isinstance(dispatch, dict) or not isinstance(worker, dict):
            raise AdapterError("worker-show has no dispatch or worker object")
        # Orca's worker-show dispatch carries camel-case identity; a snake-case twin, if present, must agree.
        for camel, snake, expected in (("runId", "run_id", run_id), ("taskId", "task_id", task_id)):
            if not isinstance(dispatch.get(camel), str) or dispatch[camel] != expected:
                raise AdapterError("retained failure names a different run or task")
            if snake in dispatch and dispatch[snake] != expected:
                raise AdapterError("retained failure snake and camel identity disagree")
        if dispatch.get("id") != dispatch_id or worker.get("dispatchId") not in (None, dispatch_id):
            raise AdapterError("retained failure names a different dispatch")
        if dispatch.get("lastFailure") is None:
            return None
        if not isinstance(dispatch["lastFailure"], str):
            raise AdapterError("lastFailure is not a JSON string")
        try:
            report = json.loads(dispatch["lastFailure"], object_pairs_hook=_reject_duplicate_keys)
        except (ValueError, RecursionError):
            raise AdapterError("lastFailure is not valid JSON") from None
        if not isinstance(report, dict) or set(report) != LAST_FAILURE_KEYS:
            raise AdapterError("lastFailure has unknown, missing or non-object keys")
        if report["provenance"] != "worker_report" or report["outcome"] != "failed":
            raise AdapterError("lastFailure is not a worker-reported failure")
        # The attempt must be verified failed and quiescent: a settled failed lifecycle, no residuals.
        status, state = dispatch.get("status"), worker.get("state")
        if (status, state) not in RETRY_FAILURE_LIFECYCLES:
            raise AdapterError("retained failure is not on a settled failed lifecycle")
        residual = worker.get("residualResources")
        if not isinstance(residual, list) or residual:
            raise AdapterError("retained failure has residual resources or no residual list")
        message_id, reported_by = report["messageId"], report["reportedBy"]
        if not isinstance(message_id, str) or not REQUEST_RE.fullmatch(message_id):
            raise AdapterError("lastFailure message id is malformed")
        if not isinstance(reported_by, str) or not HANDLE_RE.fullmatch(reported_by):
            raise AdapterError("lastFailure reporter is malformed")
        # The reporter must be the dispatch's assignee. A missing or different assignee is not a match.
        if dispatch.get("assigneeHandle") != reported_by:
            raise AdapterError("lastFailure reporter is not the dispatch assignee")
        for key in ("subject", "body", "completedBy"):
            value = report[key]
            if value is not None and (not isinstance(value, str) or len(value) > MAX_REPORT_TEXT_CHARS):
                raise AdapterError(f"lastFailure {key} is malformed or exceeds its bound")
        files = report["filesModified"]
        if not isinstance(files, list) or len(files) > MAX_REPORT_FILES \
                or not all(isinstance(item, str) for item in files):
            raise AdapterError("lastFailure filesModified is malformed")
        report_path = report["reportPath"]
        if report_path is not None and (not isinstance(report_path, str) or not report_path
                                        or len(report_path) > MAX_REPORT_PATH_CHARS
                                        or any(ord(ch) < 32 or ord(ch) == 127 for ch in report_path)):
            raise AdapterError("lastFailure reportPath is malformed")
        completed_at = report["completedAt"]
        if not isinstance(completed_at, str) or not COMPLETED_AT_RE.fullmatch(completed_at):
            raise AdapterError("lastFailure completedAt is malformed")
        return RetainedWorkerFailure(run_id, task_id, dispatch_id, message_id, reported_by,
                                     report_path, completed_at)

    def replay_readback(self, run_id: str, task_id: str, request_id: str,
                        placement: Placement | None = None) -> ReplayReadback:
        """After an unknown outcome, prove what a replayed request did, or hold.

        ``landed`` needs the task-scoped dispatch to be settled, with no live row for the task
        in the active response and, when a placement is given, a matching workspace. Anything
        else (including a live dispatch) holds, and the caller must not resend.
        """
        _check(REQUEST_RE, request_id, "request id")
        request = self.request_show(request_id)
        status = request.get("status") if isinstance(request.get("status"), str) else None
        recon = self.reconcile_task(run_id, task_id)
        if recon.verdict != "single" or not recon.quiescent or recon.needs_intervention:
            dispatch_id = recon.dispatches[0].dispatch_id if recon.dispatches else None
            return ReplayReadback("hold", status, dispatch_id,
                                  "no settled task-scoped dispatch proven; do not resend", recon)
        landed = recon.dispatches[0]
        if placement is not None:
            verdict, reason = placement_verdict(placement, landed.workspace_ids, landed.start_options)
            if verdict != "matched":
                return ReplayReadback("hold", status, landed.dispatch_id,
                                      f"placement {verdict}: {reason}", recon)
        return ReplayReadback("landed", status, landed.dispatch_id,
                              "one settled task-scoped dispatch and no live row", recon)

    def _snapshot_for_proof(self, run_id: str) -> TaskSnapshot | None:
        try:
            return self.list_tasks(run_id)
        except AdapterError:
            return None

    def _prove_snapshot(self, snapshot: TaskSnapshot, run_id: str, *, title: str, spec: str, marker: str,
                        request_id: str | None, receipt_id: str | None, success: str) -> CreateOutcome:
        """Accept a marker task only when one exact, explicitly run-scoped readback row proves it.

        The result must name this run explicitly; a row must carry an explicit run scope equal to it.
        ``receipt_id`` (when a receipt exists) must equal the single marker row's id. The registration
        id always comes from the row, never from the receipt. Anything missing, foreign or
        contradictory yields no registration.
        """
        if snapshot.result_run != run_id:
            return CreateOutcome("unknown", None, "readback result carries no explicit run scope",
                                 request_fingerprint=request_fingerprint(run_id, title, spec, marker, request_id))
        hits = [row for row in snapshot.tasks if _marker_hits(row["spec"], marker)]
        pre_fp = request_fingerprint(run_id, title, spec, marker, request_id)
        if not hits:
            return CreateOutcome("unknown", None, "marker task is not visible in readback", request_fingerprint=pre_fp)
        for row in hits:
            scope = _run_scope(row, run_id)
            if scope == "missing":
                return CreateOutcome("unknown", None, "marker task carries no explicit run scope",
                                     request_fingerprint=pre_fp)
            if scope == "conflict":
                return CreateOutcome("conflict", None, "marker task run scope is foreign or self-contradictory",
                                     request_fingerprint=pre_fp)
        if len(hits) != 1 or (receipt_id is not None and hits[0]["id"] != receipt_id):
            return CreateOutcome("conflict", None, "readback shows a different or duplicate marker task",
                                 existing_task_ids=tuple(sorted(str(row["id"]) for row in hits)),
                                 request_fingerprint=pre_fp)
        row = hits[0]
        if row["spec"] != spec:
            return CreateOutcome("conflict", None, "readback spec differs from the approved spec",
                                 request_fingerprint=pre_fp)
        if row.get("task_title") is None:
            return CreateOutcome("unknown", None, "marker task carries no task title in readback",
                                 request_fingerprint=pre_fp)
        if row["task_title"] != title:
            return CreateOutcome("conflict", None, "readback title differs from the approved title",
                                 request_fingerprint=pre_fp)
        if row.get("status") not in TASK_ACCEPTED_STATUSES:
            return CreateOutcome("conflict", None, "readback task state is not pending or ready",
                                 request_fingerprint=pre_fp)
        fingerprint = request_fingerprint(run_id, title, spec, marker, request_id, row["id"])
        registration = AcceptedTaskRegistration(
            run_id=run_id, task_id=row["id"], marker=marker,
            spec_sha256=hashlib.sha256(spec.encode("utf-8")).hexdigest(), task_title=title,
            status=row["status"], request_fingerprint=fingerprint)
        return CreateOutcome(success, row["id"], "proven by exact scoped readback",
                             request_fingerprint=fingerprint, registration=registration)

    def recover_remediation_task(self, run_id: str, *, title: str, spec: str, marker: str,
                                 replay_request_id: str | None = None) -> CreateOutcome:
        """Lost-receipt recovery: read whether the marker task exists, and accept it only when exact.

        ``absent`` is returned only when the result names this run explicitly and every row of the
        complete inventory carries an explicit run scope equal to it. Missing scope is ``unknown``,
        foreign or contradictory scope is ``conflict``. ``absent`` never authorizes a resend
        (``authorizes_resend`` is False). Nothing here mutates Orca.
        """
        _validate_request(run_id, title, spec, marker, replay_request_id)
        pre_fp = request_fingerprint(run_id, title, spec, marker, replay_request_id)
        try:
            snapshot = self.list_tasks(run_id)
        except AdapterError:
            return CreateOutcome("unknown", None, "readback unavailable; effect unproven", request_fingerprint=pre_fp)
        if snapshot.result_run != run_id:
            return CreateOutcome("unknown", None, "readback result carries no explicit run scope",
                                 request_fingerprint=pre_fp)
        if any(_marker_hits(row["spec"], marker) for row in snapshot.tasks):
            return self._prove_snapshot(snapshot, run_id, title=title, spec=spec, marker=marker,
                                        request_id=replay_request_id, receipt_id=None, success="recovered")
        scopes = [_run_scope(row, run_id) for row in snapshot.tasks]
        if "conflict" in scopes:
            return CreateOutcome("conflict", None, "inventory holds foreign or self-contradictory rows; absence unsupported",
                                 request_fingerprint=pre_fp)
        if "missing" in scopes:
            return CreateOutcome("unknown", None, "inventory rows lack explicit run scope; absence unsupported",
                                 request_fingerprint=pre_fp)
        return CreateOutcome("absent", None, "exact scoped inventory holds no marker task; absence does not authorize a resend",
                             request_fingerprint=pre_fp, authorizes_resend=False)

    def create_remediation_task(self, run_id: str, *, title: str, spec: str, marker: str,
                                replay_request_id: str | None = None) -> CreateOutcome:
        """Create one preregistered remediation task and accept it only on an exact scoped readback.

        The spec travels on stdin only. The receipt's id is a hint: the registration's task id comes
        from the task-list readback. Unavailable or unscoped readback is ``unknown``; a readback that
        contradicts the receipt is ``conflict``. Both mean a mutation may have landed.
        """
        _validate_request(run_id, title, spec, marker, replay_request_id)
        pre_fp = request_fingerprint(run_id, title, spec, marker, replay_request_id)
        snapshot = self.list_tasks(run_id)
        if snapshot.legacy_read_only:
            return CreateOutcome("refused", None, "run is legacy read-only", request_fingerprint=pre_fp)
        if len(snapshot.tasks) >= MAX_TASKS_PER_RUN:
            return CreateOutcome("refused", None, "run task capacity reached", request_fingerprint=pre_fp)
        existing = tuple(sorted(str(t["id"]) for t in snapshot.tasks if _marker_hits(t["spec"], marker)))
        if existing:
            return CreateOutcome("duplicate_marker", None, "marker already present", existing_task_ids=existing,
                                 request_fingerprint=pre_fp)
        args = ["--spec-file", "-", "--task-title", title, "--run", run_id, "--full"]
        if replay_request_id is not None:
            args += ["--retry-request", replay_request_id]
        record = self._invoke("task-create", args, mutating=True, input_text=spec,
                              timeout=TASK_CREATE_TIMEOUT_SECONDS)
        if record.status == "not_launched":
            return CreateOutcome("not_launched", None, record.message, request_fingerprint=pre_fp)
        if record.status == "exited" and record.payload is not None and record.payload.get("ok") is False:
            if record.error_code in DEFINITE_VALIDATION_CODES:
                return CreateOutcome("rejected", None, "validation rejected before any side effect",
                                     error_code=record.error_code, request_fingerprint=pre_fp)
            return CreateOutcome("unknown", None, "task-create failed with an unclassified error",
                                 error_code=record.error_code, request_fingerprint=pre_fp)
        if record.status != "exited" or record.payload is None or record.payload.get("ok") is not True:
            return CreateOutcome("unknown", None, f"task-create result unproven: {record.status}",
                                 error_code=record.error_code, request_fingerprint=pre_fp)
        result = record.payload.get("result")
        task = result.get("task") if isinstance(result, dict) else None
        receipt_id = task.get("id") if isinstance(task, dict) else None
        if not isinstance(receipt_id, str) or not TASK_RE.fullmatch(receipt_id):
            return CreateOutcome("unknown", None, "task-create receipt lacks a verifiable identity",
                                 request_fingerprint=pre_fp)
        after = self._snapshot_for_proof(run_id)
        if after is None:
            return CreateOutcome("unknown", None, "readback unavailable; effect unproven",
                                 request_fingerprint=pre_fp)
        return self._prove_snapshot(after, run_id, title=title, spec=spec, marker=marker,
                                    request_id=replay_request_id, receipt_id=receipt_id, success="created")

    def start_task_worker(self, run_id: str, task_id: str, settings: LaunchSettings, placement: Placement, *,
                          item: int | None = None, retry_of: str | None = None,
                          replay_request_id: str | None = None,
                          store_claim_id: str | None = None) -> StartOutcome:
        """Start one worker for one preregistered task, in an authorized placement.

        ``retry_of`` is the recorded prior attempt from the coordinator ledger, or None for a
        first attempt. Admission needs task-scoped identity to agree: a first attempt needs
        ``dispatch-show --task`` to report no dispatch, and a retry needs it to report exactly
        ``retry_of``. The retried attempt must read back as a settled failure whose lineage is
        bounded, and no live row for the task may appear in the active response. Paginated
        rosters are never used for absence, eligibility or retry.
        """
        _check(RUN_RE, run_id, "run id")
        _check(TASK_RE, task_id, "task id")
        if not isinstance(settings, LaunchSettings) or not isinstance(placement, Placement):
            raise AdapterError("launch settings and placement must be typed")
        self._check_placement_allowed(placement)
        if item is not None and (not isinstance(item, int) or isinstance(item, bool) or not 1 <= item <= MAX_ITEM):
            raise AdapterError("item is outside its bound")
        if retry_of is not None:
            _check(DISPATCH_RE, retry_of, "retry dispatch id")
            if placement.kind != "existing":
                raise AdapterError("a retry must reuse the authorized existing workspace")
            if store_claim_id is None:
                raise AdapterError("a retry requires the coordinator's shared store claim")
            _check(STORE_CLAIM_RE, store_claim_id, "store claim id")
        if replay_request_id is not None:
            _check(REQUEST_RE, replay_request_id, "replay request id")
        snapshot = self.list_tasks(run_id)
        if snapshot.legacy_read_only:
            return StartOutcome("refused", None, None, "run is legacy read-only")
        task = self.find_task(snapshot, task_id)
        if task is None:
            return StartOutcome("refused", None, None, "task is absent from the run")
        reported = self.task_dispatch(run_id, task_id)
        if retry_of is None:
            if reported is not None:
                return StartOutcome("refused", None, None,
                                    "task-scoped identity reports a dispatch; a first attempt is not admissible",
                                    existing_dispatch_ids=(reported,))
            if task.get("status") != "ready":
                return StartOutcome("refused", None, None, "task is not ready")
        else:
            if reported != retry_of:
                return StartOutcome("refused", None, None,
                                    "task-scoped identity is not the recorded prior attempt",
                                    existing_dispatch_ids=tuple(x for x in (reported,) if x))
            if task.get("status") not in {"failed", "dispatched", "ready"}:
                return StartOutcome("refused", None, None, "task status does not allow a retry")
            target = self.show_dispatch(retry_of, run_id, task_id)
            if not target.retry_proven_failed:
                return StartOutcome("refused", None, None,
                                    "recorded prior attempt is not an allowlisted settled failure")
            lineage = self._lineage_ok(run_id, task_id, target)
            if lineage is not None:
                return StartOutcome("refused", None, None, lineage)
            if not (target.workspace_ids and all(
                    value in (placement.workspace_id, placement.stripped_id) for value in target.workspace_ids)):
                return StartOutcome("refused", None, None,
                                    "retry placement differs from the retried dispatch's workspace")
        live = [row for row in self.active_inventory(run_id) if row["taskId"] == task_id]
        if live:
            return StartOutcome("refused", None, None, "a live dispatch for this task holds admission",
                                existing_dispatch_ids=tuple(sorted(str(row["dispatchId"]) for row in live)))
        args = ["--task", task_id, "--run", run_id, *settings.argv(), *placement.argv(),
                "--timeout-ms", str(settings.timeout_ms), "--full"]
        if item is not None:
            args += ["--item", str(item)]
        if retry_of is not None:
            args += ["--retry-of", retry_of]
        if replay_request_id is not None:
            args += ["--retry-request", replay_request_id]
        record = self._invoke("worker-start", args, mutating=True, timeout=_mutation_timeout(settings.timeout_ms))
        outcome = _classify_start(record, run_id, task_id)
        if outcome.dispatch_id is None or outcome.outcome not in {"ready", "live_unready", "failed_start",
                                                                  "failed_with_residuals"}:
            return outcome
        return self._verify_launched(outcome, run_id, task_id, placement, record, retry_of=retry_of)

    def _verify_launched(self, outcome: StartOutcome, run_id: str, task_id: str, placement: Placement,
                         record: CallRecord, *, retry_of: str | None = None) -> StartOutcome:
        """Own-task readback: the task-scoped identity, lineage and placement must all match the launch."""
        receipt = record.payload.get("result") if record.payload else None
        receipt_ids = _receipt_workspace_ids(receipt) if isinstance(receipt, dict) else ()
        if outcome.dispatch_id == retry_of:
            return StartOutcome("identity_mismatch", outcome.dispatch_id, outcome.state,
                                "receipt names the recorded prior attempt (stale identity)", workspace_ids=receipt_ids)
        try:
            reported = self.task_dispatch(run_id, task_id)
            dispatch = self.show_dispatch(str(outcome.dispatch_id), run_id, task_id)
        except AdapterError:
            return StartOutcome("unknown", outcome.dispatch_id, outcome.state,
                                "launched dispatch could not be read back", workspace_ids=receipt_ids)
        if reported != outcome.dispatch_id:
            return StartOutcome("identity_mismatch", outcome.dispatch_id, outcome.state,
                                "task-scoped identity does not report the launched dispatch",
                                workspace_ids=receipt_ids)
        if dispatch.retry_of != retry_of:
            return StartOutcome("lineage_mismatch", outcome.dispatch_id, outcome.state,
                                "readback retryOfDispatchId is not the recorded prior attempt",
                                workspace_ids=receipt_ids)
        ids = tuple(sorted(set(dispatch.workspace_ids) | set(receipt_ids)))
        verdict, reason = placement_verdict(placement, ids, dispatch.start_options)
        kept = receipt.get("keptOpen") if isinstance(receipt, dict) and isinstance(receipt.get("keptOpen"), bool) else None
        if verdict != "matched":
            return StartOutcome("placement_mismatch" if verdict == "mismatch" else "placement_unproven",
                                outcome.dispatch_id, outcome.state, reason, workspace_ids=ids, kept_open=kept)
        return StartOutcome(outcome.outcome, outcome.dispatch_id, outcome.state, outcome.reason,
                            workspace_ids=ids, kept_open=kept)


def _classify_start(record: CallRecord, run_id: str, task_id: str) -> StartOutcome:
    if record.status == "not_launched":
        return StartOutcome("not_launched", None, None, record.message)
    if record.status != "exited" or record.payload is None:
        return StartOutcome("unknown", None, None, f"worker-start result unproven: {record.status}")
    if record.payload.get("ok") is False:
        if record.error_code in DEFINITE_VALIDATION_CODES:
            return StartOutcome("rejected", None, None, "validation rejected before any side effect",
                                error_code=record.error_code)
        return StartOutcome("unknown", None, None, "worker-start failed with an unclassified error",
                            error_code=record.error_code)
    result = record.payload.get("result")
    if not isinstance(result, dict):
        return StartOutcome("unknown", None, None, "worker-start receipt has no result object")
    dispatch_id = _dispatch_id_of(result)
    receipt_task = result.get("taskId", (result.get("dispatch") or {}).get("taskId"))
    receipt_run = result.get("runId", (result.get("dispatch") or {}).get("runId"))
    if receipt_task not in (None, task_id) or receipt_run not in (None, run_id):
        return StartOutcome("identity_mismatch", dispatch_id, None, "receipt names a different task or run")
    state = result.get("state")
    if state == "ready" and record.returncode == 0 and dispatch_id:
        return StartOutcome("ready", dispatch_id, state, "worker ready")
    if state == "starting" and record.returncode == 0 and dispatch_id:
        return StartOutcome("live_unready", dispatch_id, state, "worker live; agent not ready; do not restart")
    if state == "failed":
        residual = result.get("residualResources") or []
        if residual:
            return StartOutcome("failed_with_residuals", dispatch_id, state, "failed start left resources")
        return StartOutcome("failed_start", dispatch_id, state, "start failed; retry needs readback proof")
    return StartOutcome("unknown", dispatch_id, state if isinstance(state, str) else None,
                        "worker-start state is unknown or outcome is unobserved")
