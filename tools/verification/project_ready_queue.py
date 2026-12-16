"""Read-only, fail-closed Project #1 Ready queue for MJobs intake."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode


OWNER = "MulattoTech"
REPOSITORY = "MulattoTech/MJobs"
PROJECT_NUMBER = 1
MAX_CANDIDATES = 5
MAX_AGE_SECONDS = 600
MAX_ORCA_WORKERS = 100
MAX_READY_TO_INSPECT = 25
MAX_NATIVE_ISSUE_GRAPH = 100
MAX_OWNERSHIP_RETRIES = 2
MAX_OWNERSHIP_PASSES_PER_ATTEMPT = 2
# Each GitHub helper invocation paginates internally. At the supported caps,
# live_snapshot needs four fixed reads (Project, fields, items, open PRs), at
# most one parent-field read per inspected Ready card, two issue reads per
# reachable graph node (initial details plus a closed-prerequisite refresh),
# two graph-edge reads per node, and one timeline read per Ready card.
MAX_LIVE_GITHUB_CALLS = (4 + MAX_READY_TO_INSPECT + 2 * MAX_NATIVE_ISSUE_GRAPH
                         + 2 * MAX_NATIVE_ISSUE_GRAPH + MAX_READY_TO_INSPECT)
# A complete ownership pass costs one roster read plus, in the worst case,
# one worker-show and one task-list for every worker (all distinct Runs).
MAX_ORCA_CALLS_PER_OWNERSHIP_PASS = 1 + 2 * MAX_ORCA_WORKERS
MAX_LIVE_ORCA_CALLS = (MAX_OWNERSHIP_RETRIES + 1) * MAX_OWNERSHIP_PASSES_PER_ATTEMPT * MAX_ORCA_CALLS_PER_OWNERSHIP_PASS
# Hard process-command ceiling derived from all supported live-source bounds.
MAX_LIVE_CALLS = MAX_LIVE_GITHUB_CALLS + MAX_LIVE_ORCA_CALLS
MAX_REVIEWED_OWNERSHIP_BYTES = 64 * 1024
MAX_REVIEWED_OWNERSHIP_TTL_SECONDS = 600
PRIORITY_ORDER = {f"P{i}": i for i in range(7)}
PROJECT_STATUSES = {"Todo", "Ready", "In Progress", "Done", "Verification", "Blocked", "In Review"}
_LIVE_DEADLINE: float | None = None
_LIVE_CALLS = 0
KNOWN_PILOT_TOOLING_PATHS = {
    "AGENTS.md",
    ".agents/skills/mjobs-delivery/SKILL.md",
    "tools/verification/project_ready_queue.py",
    "tests/unit/test_project_ready_queue.py",
    "tests/fixtures/project_ready_queue_positive.json",
    "tests/fixtures/project_ready_queue_positive.expected.json",
    "docs/AI_AGENT_CONTINUITY.md",
}
PILOT_AUTHORIZED_PATH_BOUNDARIES = {389: "apps/browser-companion/"}


class SourceError(RuntimeError):
    pass


class OwnershipRace(SourceError):
    pass


def _time(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise SourceError("invalid or missing UTC timestamp") from exc
    if result.tzinfo is None:
        raise SourceError("timestamp must include a timezone")
    return result.astimezone(timezone.utc)


def _validate_snapshot(snapshot: dict[str, Any], now: datetime) -> list[str]:
    if not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1:
        raise SourceError("snapshot schema_version must be 1")
    observed = _time(snapshot.get("generated_at"))
    age = (now.astimezone(timezone.utc) - observed).total_seconds()
    if age < -30 or age > MAX_AGE_SECONDS:
        raise SourceError("snapshot is stale or from the future")
    for name in ("project_items", "issues", "open_pull_requests", "owners"):
        if not isinstance(snapshot.get(name), list):
            raise SourceError(f"incomplete source: {name} must be a list")
    if snapshot.get("project_complete") is not True or snapshot.get("issues_complete") is not True:
        raise SourceError("incomplete paginated Project or issue source")
    if snapshot.get("owners_complete") is not True:
        raise SourceError("incomplete or ambiguous fresh Orca ownership evidence")
    return []


def _issue_graph(issues: list[dict[str, Any]]) -> tuple[dict[int, dict[str, Any]], set[int]]:
    by_number: dict[int, dict[str, Any]] = {}
    for issue in issues:
        if not isinstance(issue, dict) or type(issue.get("number")) is not int:
            raise SourceError("incomplete issue record")
        if issue["number"] in by_number:
            raise SourceError("duplicate issue record")
        if issue.get("state") not in {"open", "closed"}:
            raise SourceError(f"incomplete or ambiguous state for issue #{issue['number']}")
        by_number[issue["number"]] = issue
        if not isinstance(issue.get("blocked_by"), list) or not isinstance(issue.get("sub_issues"), list):
            raise SourceError(f"incomplete native dependency or hierarchy data for #{issue['number']}")
    graph = {n: [d for d in row["blocked_by"] if type(d) is int] for n, row in by_number.items()}
    visiting: set[int] = set()
    visited: set[int] = set()
    cyclic: set[int] = set()
    path: list[int] = []

    def visit(node: int) -> None:
        if node in visiting:
            cyclic.update(path[path.index(node):])
            return
        if node in visited:
            return
        visiting.add(node)
        path.append(node)
        for dependency in graph.get(node, []):
            visit(dependency)
        path.pop()
        visiting.remove(node)
        visited.add(node)

    for number in graph:
        visit(number)
    return by_number, cyclic


def evaluate(snapshot: dict[str, Any], *, now: datetime | None = None,
             pilot: bool = False, pilot_issues: set[int] | None = None,
             limit: int = MAX_CANDIDATES) -> dict[str, Any]:
    """Evaluate a normalized read-only snapshot; malformed evidence fails closed."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise SourceError("evaluation clock must include a timezone")
    _validate_snapshot(snapshot, now)
    if type(limit) is not int or not 1 <= limit <= MAX_CANDIDATES:
        raise SourceError("limit must be between 1 and 5")
    if pilot and not pilot_issues:
        raise SourceError("pilot mode requires an explicit authorized issue membership list")
    by_number, cyclic = _issue_graph(snapshot["issues"])
    items: dict[int, dict[str, Any]] = {}
    for item in snapshot["project_items"]:
        if not isinstance(item, dict):
            raise SourceError("incomplete Project item")
        n = item.get("issue_number")
        if type(n) is not int or n in items:
            raise SourceError("missing, invalid, or duplicate Project issue card")
        items[n] = item
    prs = snapshot["open_pull_requests"]
    if any(not isinstance(pr, dict) or type(pr.get("number")) is not int
           or not isinstance(pr.get("issue_numbers"), list)
           or any(type(number) is not int for number in pr["issue_numbers"]) for pr in prs):
        raise SourceError("incomplete open pull request linkage data")
    owners = snapshot["owners"]
    bounded_pilot = pilot and pilot_issues == {389}
    owner_path_issues: dict[int, int | None] = {}
    for index, owner in enumerate(owners):
        if (not isinstance(owner, dict) or not isinstance(owner.get("issue_numbers"), list)
                or any(type(number) is not int for number in owner["issue_numbers"])
                or type(owner.get("active")) is not bool or type(owner.get("fresh")) is not bool
                or type(owner.get("ambiguous")) is not bool or owner["ambiguous"]):
            raise SourceError("incomplete or ambiguous Orca owner record")
        paths = owner.get("owned_paths", [])
        if not isinstance(paths, list):
            raise SourceError("incomplete or ambiguous Orca owner path evidence")
        normalized_paths = [_validate_reviewed_path(path) for path in paths]
        if normalized_paths != sorted(set(normalized_paths)):
            raise SourceError("Orca owner paths must be unique and sorted")
        path_issue = _pilot_path_issue(normalized_paths) if normalized_paths else None
        if path_issue is not None and not bounded_pilot:
            raise SourceError("#389 path ownership requires the explicitly bounded #389 pilot")
        if not owner["issue_numbers"] and (not bounded_pilot or not normalized_paths):
            raise SourceError("empty Orca issue scope requires exact paths in the bounded #389 pilot")
        owner_path_issues[index] = path_issue

    candidates: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for n, item in items.items():
        archived_at = item.get("archived_at")
        if archived_at is not None:
            if not isinstance(archived_at, str):
                raise SourceError(f"invalid archived_at value for Project card #{n}")
            if archived_at.strip():
                continue
        issue = by_number.get(n)
        if item.get("repository") != REPOSITORY:
            continue
        if issue is None:
            raise SourceError(f"Project card #{n} has no matching repository issue")
        if item.get("status") not in PROJECT_STATUSES:
            raise SourceError(f"missing or ambiguous Project Status field for #{n}")
        if issue.get("state") != "open" or item.get("status") != "Ready":
            continue
        reasons: list[str] = []
        priority = item.get("priority")
        labels = issue.get("labels")
        if not isinstance(labels, list) or any(not isinstance(label, str) for label in labels):
            raise SourceError(f"incomplete issue label metadata for #{n}")
        labeled_priorities = [label.split(":", 1)[1] for label in labels if label.startswith("priority:")]
        if (priority not in PRIORITY_ORDER or item.get("priority_ambiguous") is True
                or labeled_priorities != [priority]):
            reasons.append("missing or ambiguous priority")
        if not all(isinstance(item.get(k), str) and item[k].strip()
                   for k in ("area", "category")) or item.get("metadata_ambiguous") is True:
            reasons.append("missing or ambiguous metadata")
        if pilot and n not in (pilot_issues or set()):
            reasons.append("outside authorized pilot membership")
        if n in cyclic:
            reasons.append("dependency cycle")
        if issue.get("hierarchy_complete") is not True:
            reasons.append("incomplete or ambiguous issue hierarchy")
        parent = item.get("parent_issue")
        if parent is not None:
            if type(parent) is not int or parent not in by_number:
                reasons.append("unknown or incomplete parent issue")
            elif n not in by_number[parent].get("sub_issues", []):
                reasons.append("parent and sub-issue hierarchy evidence disagrees")
        for child in issue["sub_issues"]:
            if type(child) is not int or child not in by_number:
                reasons.append("unknown or incomplete sub-issue")
            elif by_number[child].get("state") != "closed":
                reasons.append(f"open sub-issue #{child}")
        dependency_stack = list(issue["blocked_by"])
        dependency_seen: set[int] = set()
        while dependency_stack:
            dep_number = dependency_stack.pop()
            if type(dep_number) is not int or dep_number not in by_number:
                reasons.append("unknown or incomplete dependency")
                continue
            if dep_number in dependency_seen:
                continue
            dependency_seen.add(dep_number)
            if dep_number in cyclic:
                reasons.append("dependency cycle")
            dep = by_number[dep_number]
            if dep.get("state") != "closed":
                reasons.append(f"blocked by open issue #{dep_number}")
                continue
            if dep.get("hierarchy_complete") is not True:
                reasons.append(f"incomplete dependency hierarchy for closed prerequisite #{dep_number}")
            if type(dep.get("duplicate")) is not bool:
                reasons.append(f"unknown duplicate classification for closed prerequisite #{dep_number}")
            elif dep.get("duplicate") is True:
                replacement = dep.get("replacement")
                evidence = dep.get("replacement_evidence") or {}
                if (type(replacement) is not int or replacement not in by_number
                        or by_number[replacement].get("state") != "closed"
                        or evidence.get("verified") is not True
                        or evidence.get("source_sha") != evidence.get("current_sha")
                        or not evidence.get("current_sha")):
                    reasons.append(f"closed duplicate prerequisite #{dep_number} lacks a verified current replacement")
            dependency_stack.extend(dep.get("blocked_by", []))
        for pr in prs:
            if n in pr["issue_numbers"]:
                reasons.append(f"related open PR #{pr['number']}")
        for owner_index, owner in enumerate(owners):
            owner_path_overlap = bounded_pilot and n == 389 and owner_path_issues[owner_index] == 389
            if n in owner["issue_numbers"] or owner_path_overlap:
                if not owner["fresh"]:
                    reasons.append("stale ownership evidence")
                elif owner["active"]:
                    reasons.append("overlapping active owner")
        if reasons:
            rejected.append({"issue": n, "reasons": sorted(set(reasons))})
            continue
        candidates.append({"issue": n, "priority": priority,
                           "title": issue.get("title", ""),
                           "branch": f"codex/mjobs-{n}-<short-scope>",
                           "evidence": ["open MJobs issue", "Project status Ready", "priority and metadata unambiguous",
                                        "dependencies and hierarchy complete", "no related open PR",
                                        "fresh Orca ownership clear"],
                           "next_action": "inspect issue contract and current evidence, then implement on an isolated branch"})
    candidates.sort(key=lambda row: (PRIORITY_ORDER[row["priority"]], row["issue"]))
    return {"state": "READY" if candidates else "EMPTY", "candidates": candidates[:limit],
            "candidate_count": len(candidates), "limit": limit,
            "rejected_ready_cards": sorted(rejected, key=lambda row: row["issue"]),
            "authorization": "none; /goal alone does not authorize implementation"}


def gh_json(path: str, *, timeout: int = 30) -> Any:
    result = _live_run(["gh", "api", path], timeout)
    if result.returncode:
        detail = (result.stderr or "GitHub REST request failed").strip().splitlines()[0]
        raise SourceError(f"GitHub REST source unavailable: {detail[:220]}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise SourceError("GitHub REST returned invalid JSON") from exc


def gh_pages(path: str, *, timeout: int = 60, jq_filter: str = ".[] | @json") -> list[Any]:
    result = _live_run(["gh", "api", path, "--paginate", "--jq", jq_filter], timeout)
    if result.returncode:
        detail = (result.stderr or "GitHub REST pagination failed").strip().splitlines()[0]
        raise SourceError(f"GitHub REST source unavailable: {detail[:220]}")
    try:
        return [json.loads(line) for line in result.stdout.splitlines() if line]
    except json.JSONDecodeError as exc:
        raise SourceError("GitHub REST returned invalid paginated JSON") from exc


def _live_run(argv: list[str], timeout: int, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    global _LIVE_CALLS
    _LIVE_CALLS += 1
    if _LIVE_CALLS > MAX_LIVE_CALLS:
        raise SourceError(f"live source exceeded the {MAX_LIVE_CALLS}-command safety bound")
    if _LIVE_DEADLINE is not None:
        remaining = _LIVE_DEADLINE - time.monotonic()
        if remaining <= 0:
            raise SourceError("live source exceeded the 180-second run bound")
        timeout = min(timeout, max(1, int(remaining)))
    return subprocess.run(argv, text=True, encoding="utf-8", errors="replace",
                          capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout, env=env)


def orca_json(*args: str, timeout: int = 30) -> dict[str, Any]:
    # A bound worker token makes worker-list look complete while showing only
    # its Run. Remove only the child session selector for the read-only roster.
    child_env = os.environ.copy()
    child_env.pop("ORCA_AGENT_SESSION_ID", None)
    result = _live_run(["orca", "orchestration", *args, "--json"], timeout, env=child_env)
    if result.returncode:
        raise SourceError("fresh Orca ownership source unavailable: "
                          + (result.stderr or "command failed").strip().splitlines()[0][:180])
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise SourceError("Orca returned invalid ownership JSON") from exc
    if not isinstance(payload, dict) or payload.get("ok") is False:
        raise SourceError("Orca ownership query was not successful")
    return payload


def _active_worker_rows() -> list[dict[str, Any]]:
    payload = orca_json("worker-list", "--terminal-state", "active", "--limit", str(MAX_ORCA_WORKERS))
    result = payload.get("result") or {}
    workers = result.get("workers")
    scope = result.get("scope")
    if not isinstance(workers, list) or not isinstance(scope, dict) or scope.get("source") != "all":
        raise SourceError("Orca worker-list is bound, not a complete local ownership roster")
    if result.get("nextCursor"):
        raise SourceError("active Orca ownership inventory is incomplete or exceeds its 100-worker bound")
    if any(not isinstance(row, dict) for row in workers):
        raise SourceError("Orca returned an ambiguous active worker record")
    return workers


def _is_mjobs_workspace(row: dict[str, Any]) -> bool:
    """Use the exact Orca workspace locator only to select this repository."""
    workspace = str(row.get("workspace") or "").replace("\\", "/").casefold()
    return "workspaces/mjobs/" in workspace or workspace.endswith("/mjobs")


def _task_issue_refs(spec: str) -> set[int]:
    """Read explicit coordinator task Issue anchors, never incidental references."""
    return {int(value) for value in re.findall(
        r"(?im)^\s*(?:owned issue|issue scope|target issue)\s*[:=]\s*#?(\d{1,5})\b", spec)}


def _owner_clause_paths(spec: str) -> tuple[list[str], bool]:
    """Extract relative file paths only from one explicitly bounded owner clause."""
    clauses = list(re.finditer(r"(?i)\b(?:own only|stage only|sole owned paths?|sole writer of)\b", spec))
    if len(clauses) != 1:
        return [], bool(clauses)
    marker = clauses[0]
    tail = spec[marker.end():]
    stop = re.search(r"\.\s+[A-Z]|\n", tail)
    clause = tail[:stop.start()] if stop else tail
    explicitly_closed = bool(re.search(r"(?i)\bno (?:other|additional) paths\b", clause))
    sentence_closed = bool(stop) or tail.rstrip().endswith(".")
    if not sentence_closed and not explicitly_closed:
        return [], True
    if any(char in clause for char in "*?[]{}"):
        return [], True
    # Coordinator task contracts may attach exact Git/raw blob digests to each
    # staged path; these are provenance references, not additional paths.
    clause = re.sub(r"(?i)\bGit\s+[0-9a-f]{40}/raw\s+[0-9a-f]{64}\b", " ", clause)
    matches = list(re.finditer(
        r"(?i)(?:\.agents|apps|services|tests|tools|docs|planning|fixtures|workers|packages)/[\w./-]+",
        clause))
    paths: set[str] = set()
    unmatched = list(clause)
    for match in matches:
        raw = match.group().rstrip(".,;:").replace("\\", "/")
        for index in range(match.start(), match.end()):
            unmatched[index] = " "
        if match.start() > 0 and clause[match.start() - 1] in "/\\":
            return [], True
        parts = raw.split("/")
        if (any(part in {"", ".", ".."} for part in parts)
                or "." not in parts[-1] or parts[-1].startswith(".")):
            return [], True
        paths.add(raw)
    if not paths or "/" in unmatched or "\\" in unmatched:
        return [], True
    remainder = tail[stop.start():] if stop else ""
    if re.search(
            r"(?is)\b(?:also|additionally|plus)\s+(?:edit|modify|write|stage|change|implement|add|update|own)\b.{0,200}"
            r"(?:\.agents|apps|services|tests|tools|docs|planning|fixtures|workers|packages)/[\w./*?-]+",
            remainder):
        return [], True
    return sorted(paths), False


def _same_owner_issue_scope(spec: str) -> tuple[int | None, list[str], bool]:
    """Accept Same #N only when paired with one valid explicit owner clause."""
    anchors = [int(value) for value in re.findall(r"(?i)\bSame\s+#(\d{1,5})\s+owner\b", spec)]
    if not anchors:
        return None, [], False
    paths, invalid = _owner_clause_paths(spec)
    opening = re.match(r"(?is)^\s*Use mjobs-delivery\.\s*Same\s+#(\d{1,5})\s+owner\b", spec)
    valid = (len(anchors) == 1 and opening is not None and int(opening.group(1)) == anchors[0]
             and bool(paths) and not invalid)
    return (anchors[0] if valid else None), paths, True


def _pilot_path_issue(paths: list[str]) -> int | None:
    """Map paths under the coordinator-approved #389 slice boundary."""
    matches: set[int] = set()
    for issue, boundary in PILOT_AUTHORIZED_PATH_BOUNDARIES.items():
        overlaps = [path.casefold().startswith(boundary.casefold()) for path in paths]
        if any(overlaps) and not all(overlaps):
            raise SourceError("active Orca task mixes paths inside and outside the authorized pilot boundary")
        if overlaps and all(overlaps):
            matches.add(issue)
    if len(matches) > 1:
        raise SourceError("active Orca task path scope overlaps multiple pilot issues")
    return next(iter(matches), None)


def _validate_reviewed_path(value: Any) -> str:
    if (not isinstance(value, str) or not value or len(value) > 512 or "\\" in value
            or any(c in value for c in "*?[]{}")):
        raise SourceError("reviewed ownership path is not a canonical relative file path")
    clause = f"Own only {value}."
    paths, invalid = _owner_clause_paths(clause)
    if invalid or paths != [value]:
        raise SourceError("reviewed ownership path is not a canonical relative file path")
    return value


def _load_reviewed_ownership(path: str | None, *, now: datetime | None = None) -> dict[tuple[str, str], dict[str, Any]]:
    if path is None:
        return {}
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        with open(path, "rb") as stream:
            raw = stream.read(MAX_REVIEWED_OWNERSHIP_BYTES + 1)
    except OSError as exc:
        raise SourceError("reviewed ownership file is unavailable") from exc
    if len(raw) > MAX_REVIEWED_OWNERSHIP_BYTES:
        raise SourceError("reviewed ownership file exceeds its 64 KiB bound")
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SourceError("reviewed ownership file is not valid UTF-8 JSON") from exc
    if (not isinstance(document, dict) or set(document) != {"version", "records"}
            or type(document.get("version")) is not int or document["version"] != 1
            or not isinstance(document.get("records"), list)):
        raise SourceError("reviewed ownership file must match schema version 1")
    if len(document["records"]) > MAX_ORCA_WORKERS:
        raise SourceError("reviewed ownership file exceeds the 100-record roster bound")
    records: dict[tuple[str, str], dict[str, Any]] = {}
    required = {"dispatch_id", "task_id", "spec_sha256", "workspace", "expires_at",
                "kind", "issues", "paths"}
    for record in document["records"]:
        if not isinstance(record, dict) or set(record) != required:
            raise SourceError("reviewed ownership record has missing or unknown fields")
        dispatch_id, task_id = record["dispatch_id"], record["task_id"]
        spec_hash, workspace = record["spec_sha256"], record["workspace"]
        if (not isinstance(dispatch_id, str) or len(dispatch_id) > 128 or not dispatch_id.startswith("ctx_")
                or not isinstance(task_id, str) or len(task_id) > 128 or not task_id.startswith("task_")
                or not isinstance(spec_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", spec_hash)
                or not isinstance(workspace, str) or not workspace or len(workspace) > 4096):
            raise SourceError("reviewed ownership record has invalid dispatch, task, spec hash, or workspace")
        expires = _time(record["expires_at"])
        ttl = (expires - now).total_seconds()
        if ttl <= 0 or ttl > MAX_REVIEWED_OWNERSHIP_TTL_SECONDS:
            raise SourceError("reviewed ownership record is expired or exceeds its 10-minute lifetime")
        issues, paths, kind = record["issues"], record["paths"], record["kind"]
        if not isinstance(issues, list) or not isinstance(paths, list):
            raise SourceError("reviewed ownership issues and paths must be lists")
        if (len(issues) > MAX_ORCA_WORKERS or len(paths) > MAX_ORCA_WORKERS
                or any(type(issue) is not int or issue <= 0 or issue > 1_000_000_000 for issue in issues)
                or issues != sorted(set(issues))):
            raise SourceError("reviewed ownership issue numbers must be positive, unique, sorted integers")
        normalized_paths = [_validate_reviewed_path(value) for value in paths]
        if normalized_paths != sorted(set(normalized_paths)):
            raise SourceError("reviewed ownership paths must be unique and sorted")
        if kind == "issues":
            valid_scope = bool(issues) and not paths
        elif kind == "paths":
            valid_scope = bool(paths) and not issues
            if valid_scope:
                _pilot_path_issue(normalized_paths)
        elif kind == "read_only":
            valid_scope = not issues and not paths
        else:
            valid_scope = False
        if not valid_scope:
            raise SourceError("reviewed ownership kind must be issues, paths, or read_only with matching data")
        key = (dispatch_id, task_id)
        if key in records:
            raise SourceError("reviewed ownership file contains duplicate dispatch/task records")
        records[key] = {**record, "paths": normalized_paths}
    return records


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SourceError("reviewed ownership JSON contains a duplicate object key")
        result[key] = value
    return result


def _reviewed_task_scope(record: dict[str, Any], *, dispatch_id: str, task_id: str,
                         spec: str, workspace: str, now: datetime | None = None) -> dict[str, Any]:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if record["dispatch_id"] != dispatch_id or record["task_id"] != task_id:
        raise SourceError("reviewed ownership binding does not match the active dispatch/task")
    if record["workspace"] != workspace:
        raise SourceError("reviewed ownership workspace does not match the live Orca row")
    actual_hash = hashlib.sha256(spec.encode("utf-8")).hexdigest()
    if record["spec_sha256"] != actual_hash:
        raise SourceError("reviewed ownership spec SHA-256 does not match the live task contract")
    ttl = (_time(record["expires_at"]) - now).total_seconds()
    if ttl <= 0 or ttl > MAX_REVIEWED_OWNERSHIP_TTL_SECONDS:
        raise SourceError("reviewed ownership record expired or exceeds its 10-minute lifetime")
    if record["kind"] == "read_only":
        return {"kind": "read_only", "issue_numbers": [], "owned_paths": []}
    if record["kind"] == "issues":
        return {"kind": "issue_scoped", "issue_numbers": list(record["issues"]), "owned_paths": []}
    paths = list(record["paths"])
    path_issue = _pilot_path_issue(paths)
    if path_issue is not None:
        return {"kind": "issue_scoped", "issue_numbers": [path_issue], "owned_paths": paths}
    return {"kind": "path_scoped_nonoverlap", "issue_numbers": [], "owned_paths": paths}


def _reviewed_ownership_path(argument: str | None, environment: str | None) -> str | None:
    if argument and environment and argument != environment:
        raise SourceError("--reviewed-ownership conflicts with MJOBS_REVIEWED_OWNERSHIP_FILE")
    return argument or environment


def _is_explicit_read_only(spec: str) -> bool:
    text = spec.casefold()
    qualified_denial = re.compile(
        r"(?i)\b(?:do not|don't|must not|never)\s+(?:edit|write|modify|change)\s+"
        r"(?!(?:any(?:thing|where)?|all|every(?:thing|where)?|the repository|the codebase|"
        r"code|source|files?)\b)[^.!?;\n]+|"
        r"\bno edits?\s+(?:to|of)\s+(?!(?:any(?:thing|where)?|all|every(?:thing|where)?|"
        r"the repository|the codebase|code|source|files?)\b)[^.!?;\n]+")
    text = qualified_denial.sub(" ", text)
    read_markers = ("mjobs-delivery read only", "read-only analysis", "lightweight read-only",
                    "do not edit", "do not write", "no edits")
    has_read = any(marker in text for marker in read_markers)
    has_write = re.search(
        r"\b(?:own\s+only|stage(?:\s+only)?|sole\s+writer\s+of|implement|commit|author|before\s+edits)\b",
        text) is not None
    if has_read and has_write:
        raise SourceError("Orca task contract mixes read-only and write instructions")
    return has_read


def _has_pilot_tooling_scope_markers(spec: str) -> bool:
    text = spec.casefold()
    required = (
        "own only root agents.md",
        "repo-local mjobs-delivery skill",
        "minimum read-only project queue tooling",
        "direct regression tests",
        "continuity instructions",
        "no github writes, project mutations, issue edits, claims",
    )
    return all(marker in text for marker in required)


def _is_known_pilot_tooling_task(dispatch_id: str, task_id: str, spec: str) -> bool:
    """Validate the current contract's explicit no-product owned-path scope."""
    if not _has_pilot_tooling_scope_markers(spec):
        return False
    if _task_issue_refs(spec):
        return False
    # The contract's noun scopes map only to this exact allowlist. Any literal
    # extra path in its Own-only clause invalidates the no-product classification.
    clause = re.search(r"(?is)Own only root AGENTS\.md,(.*?continuity instructions(?: if needed)?)(?=\.)", spec)
    if not clause:
        return False
    path_tokens = re.findall(
        r"(?i)(?:\.agents|apps|services|tests|tools|docs|planning|fixtures|workers|packages)/[\w./-]+",
        clause.group(1))
    normalized = {token.rstrip(".,;:").replace("\\", "/") for token in path_tokens}
    allowed_tokens = {path for path in KNOWN_PILOT_TOOLING_PATHS if path != "AGENTS.md"}
    if not normalized.issubset(allowed_tokens):
        return False
    return bool(dispatch_id and task_id)


def classify_task_scope(dispatch_id: str, task_id: str, title: str, spec: str,
                        status: str) -> dict[str, Any]:
    """Classify ownership only from current Orca task-contract evidence."""
    if status in {"completed", "failed", "cancelled"}:
        return {"kind": "settled", "issue_numbers": [], "owned_paths": []}
    readonly = _is_explicit_read_only(spec)
    issue_numbers = sorted(_task_issue_refs(spec))
    same_owner_issue, same_owner_paths, has_same_owner = _same_owner_issue_scope(spec)
    if readonly:
        return {"kind": "read_only", "issue_numbers": issue_numbers, "owned_paths": []}
    if has_same_owner:
        if same_owner_issue is not None and (not issue_numbers or issue_numbers == [same_owner_issue]):
            refs = set(issue_numbers) | {same_owner_issue}
            path_issue = _pilot_path_issue(same_owner_paths)
            if path_issue is not None:
                refs.add(path_issue)
            return {"kind": "issue_scoped", "issue_numbers": sorted(refs),
                    "owned_paths": same_owner_paths}
        return {"kind": "unknown_write_scope", "issue_numbers": [],
                "owned_paths": same_owner_paths}
    if _has_pilot_tooling_scope_markers(spec) and not _is_known_pilot_tooling_task(
            dispatch_id, task_id, spec):
        return {"kind": "unknown_write_scope", "issue_numbers": [],
                "owned_paths": sorted(KNOWN_PILOT_TOOLING_PATHS)}
    if _is_known_pilot_tooling_task(dispatch_id, task_id, spec):
        return {"kind": "tooling_only", "issue_numbers": [],
                "owned_paths": sorted(KNOWN_PILOT_TOOLING_PATHS)}
    owned_paths, invalid_owner_clause = _owner_clause_paths(spec)
    if invalid_owner_clause:
        return {"kind": "unknown_write_scope", "issue_numbers": [],
                "owned_paths": owned_paths}
    if issue_numbers:
        refs = set(issue_numbers)
        path_issue = _pilot_path_issue(owned_paths) if owned_paths else None
        if path_issue is not None:
            refs.add(path_issue)
        return {"kind": "issue_scoped", "issue_numbers": sorted(refs), "owned_paths": owned_paths}
    if owned_paths:
        path_issue = _pilot_path_issue(owned_paths)
        if path_issue is not None:
            return {"kind": "issue_scoped", "issue_numbers": [path_issue],
                    "owned_paths": owned_paths}
        return {"kind": "path_scoped_nonoverlap", "issue_numbers": [], "owned_paths": owned_paths}
    return {"kind": "unknown_write_scope", "issue_numbers": [], "owned_paths": owned_paths}


def reconcile_owner_inventory(initial: dict[str, set[int]], final: dict[str, set[int]],
                              candidate_numbers: set[int]) -> None:
    """Ignore known unrelated fleet churn; reject candidate-affecting changes."""
    for dispatch_id in set(initial) - set(final):
        if candidate_numbers.intersection(initial[dispatch_id]):
            raise OwnershipRace("a candidate issue owner exited during the ownership scan")
    for dispatch_id in set(final) - set(initial):
        if candidate_numbers.intersection(final[dispatch_id]):
            raise OwnershipRace("a candidate issue owner appeared during the ownership scan")
    for dispatch_id in set(initial).intersection(final):
        if initial[dispatch_id] != final[dispatch_id] and candidate_numbers.intersection(
                initial[dispatch_id] | final[dispatch_id]):
            raise OwnershipRace("candidate issue ownership changed during the scan")


def _scope_candidate_claims(scope: dict[str, Any], candidate_numbers: set[int]) -> set[int]:
    claims = set(scope.get("issue_numbers", [])) & candidate_numbers
    paths = scope.get("owned_paths", [])
    if paths:
        path_issue = _pilot_path_issue(paths)
        if path_issue is not None and path_issue in candidate_numbers:
            claims.add(path_issue)
    return claims


def _owners_from_rows(rows: list[dict[str, Any]], candidate_numbers: set[int],
                      reviewed_ownership_file: str | None = None,
                      task_cache: dict[str, list[dict[str, Any]]] | None = None) -> list[dict[str, Any]]:
    owners: list[dict[str, Any]] = []
    task_cache = task_cache if task_cache is not None else {}
    mjobs_rows = [row for row in rows if _is_mjobs_workspace(row)]
    reviewed = _load_reviewed_ownership(reviewed_ownership_file)
    live_pairs = {(str(row.get("dispatchId") or ""), str(row.get("taskId") or ""))
                  for row in mjobs_rows}
    if set(reviewed) - live_pairs:
        raise SourceError("reviewed ownership file contains a stale or different dispatch/task reference")
    for row in mjobs_rows:
        dispatch_id, task_id = str(row.get("dispatchId") or ""), str(row.get("taskId") or "")
        show = orca_json("worker-show", "--dispatch", dispatch_id, "--full")
        result = show.get("result") or {}
        dispatch = result.get("dispatch") or {}
        observation = result.get("observation") or {}
        run_id = dispatch.get("runId")
        if not run_id or dispatch.get("taskId") != task_id:
            raise SourceError(f"Orca active worker {dispatch_id} has no exact task binding")
        if str(run_id) not in task_cache:
            tasks_payload = orca_json("task-list", "--run", str(run_id), "--full")
            task_cache[str(run_id)] = ((tasks_payload.get("result") or {}).get("tasks") or [])
        tasks = task_cache[str(run_id)]
        task = next((candidate for candidate in tasks if candidate.get("id") == task_id), None)
        if not isinstance(task, dict) or not isinstance(task.get("spec"), str):
            raise SourceError(f"Orca task contract missing for active dispatch {dispatch_id}/{task_id}")
        reviewed_record = reviewed.get((dispatch_id, task_id))
        if reviewed_record is not None:
            workspace = str(row.get("workspace") or "")
            reviewed_scope = _reviewed_task_scope(
                reviewed_record, dispatch_id=dispatch_id, task_id=task_id,
                spec=task["spec"], workspace=workspace)
            fresh_live = (dispatch.get("status") == "dispatched"
                          and observation.get("status") == "live"
                          and observation.get("exactWorker") is True
                          and row.get("liveness") == "live"
                          and row.get("terminalState") == "active")
            if not fresh_live:
                raise OwnershipRace(f"reviewed ownership requires a live exact worker for {dispatch_id}/{task_id}")
            try:
                legacy_scope = classify_task_scope(
                    dispatch_id, task_id, str(task.get("task_title") or ""),
                    task["spec"], str(task.get("status") or ""))
            except SourceError as exc:
                # Only the prose-triggered read-only/write marker collision is
                # resolvable by an exact, fresh, coordinator-reviewed receipt.
                if str(exc) != "Orca task contract mixes read-only and write instructions":
                    raise
            else:
                if legacy_scope["kind"] == "settled":
                    raise SourceError("reviewed ownership record refers to a settled Orca task")
                legacy_claims = _scope_candidate_claims(legacy_scope, candidate_numbers)
                reviewed_claims = _scope_candidate_claims(reviewed_scope, candidate_numbers)
                if legacy_claims and not legacy_claims.issubset(reviewed_claims):
                    raise SourceError("reviewed ownership contradicts an explicit candidate-overlapping legacy scope")
            scope = reviewed_scope
        else:
            scope = classify_task_scope(dispatch_id, task_id, str(task.get("task_title") or ""),
                                        task["spec"], str(task.get("status") or ""))
        if reviewed_record is None and scope["kind"] == "unknown_write_scope":
            raise SourceError(f"active Orca task {dispatch_id}/{task_id} has unknown writable scope; "
                              f"owned paths: {', '.join(scope.get('owned_paths', [])) or 'none declared'}")
        if scope["kind"] in {"settled", "read_only", "tooling_only"}:
            continue
        if scope["kind"] not in {"issue_scoped", "path_scoped_nonoverlap"}:
            paths = ", ".join(scope.get("owned_paths", [])) or "none declared"
            raise SourceError(f"active Orca task {dispatch_id}/{task_id} has unknown writable scope; owned paths: {paths}")
        refs = set(scope["issue_numbers"])
        fresh_live = (dispatch.get("status") == "dispatched"
                      and observation.get("status") == "live"
                      and observation.get("exactWorker") is True)
        if not fresh_live or row.get("liveness") != "live" or row.get("terminalState") != "active":
            if candidate_numbers.intersection(refs):
                raise OwnershipRace(f"candidate issue owner {dispatch_id}/{task_id} changed during the scan")
            continue
        owners.append({"issue_numbers": sorted(refs), "active": True, "fresh": True,
                       "ambiguous": False, "dispatch_id": dispatch_id, "task_id": task_id,
                       "task_title": str(task.get("task_title") or "")[:160],
                       "owned_paths": scope.get("owned_paths", [])})
    return owners


def _live_owners_once(candidate_numbers: set[int],
                      reviewed_ownership_file: str | None = None) -> list[dict[str, Any]]:
    # Cache task-list only within a single roster pass; each pass gets fresh
    # task specs and worker evidence, preserving mutable-fact revalidation.
    first = _owners_from_rows(_active_worker_rows(), candidate_numbers, reviewed_ownership_file, {})
    second = _owners_from_rows(_active_worker_rows(), candidate_numbers, reviewed_ownership_file, {})
    first_map = {owner["dispatch_id"]: set(owner["issue_numbers"]) for owner in first}
    second_map = {owner["dispatch_id"]: set(owner["issue_numbers"]) for owner in second}
    reconcile_owner_inventory(first_map, second_map, candidate_numbers)
    return second


def live_owners(candidate_numbers: set[int], reviewed_ownership_file: str | None = None) -> list[dict[str, Any]]:
    """Read/reconcile active owners with two bounded retries for fleet churn."""
    last_race = "Orca ownership inventory changed during the scan"
    for attempt in range(MAX_OWNERSHIP_RETRIES + 1):
        try:
            return _live_owners_once(candidate_numbers, reviewed_ownership_file)
        except OwnershipRace as exc:
            last_race = str(exc)
            if attempt == MAX_OWNERSHIP_RETRIES:
                break
    raise SourceError("unstable Orca ownership after two retries: " + last_race)


def _field_value(fields: list[dict[str, Any]], name: str) -> Any:
    row = next((field for field in fields if field.get("name") == name), None)
    if not row:
        return None
    value = row.get("value")
    if isinstance(value, dict):
        option_name = value.get("name")
        if isinstance(option_name, dict):
            option_name = option_name.get("raw")
        return option_name if option_name is not None else value.get("raw")
    return value


def project_items_query(field_ids: list[int]) -> str:
    """Build GitHub's repeated, percent-encoded REST fields[] selectors."""
    if not field_ids or any(type(value) is not int for value in field_ids):
        raise SourceError("Project field IDs are incomplete")
    return urlencode([("per_page", "100"), *(('fields[]', str(value)) for value in field_ids)])


def _api_issue(number: int) -> dict[str, Any]:
    return gh_json(f"/repos/{REPOSITORY}/issues/{number}")


def _related_open_prs(number: int, open_pr_numbers: set[int]) -> list[dict[str, Any]]:
    timeline = gh_pages(f"/repos/{REPOSITORY}/issues/{number}/timeline?per_page=100",
        jq_filter='.[] | select(.event=="cross-referenced") | {number:(.source.issue.number // null),is_pr:(.source.issue.pull_request != null)} | @json')
    related = set()
    for event in timeline:
        if isinstance(event, dict) and event.get("number") in open_pr_numbers and event.get("is_pr") is True:
            related.add(event["number"])
    return [{"number": pr, "issue_numbers": [number]} for pr in sorted(related)]


def live_snapshot(*, pilot: bool = False, pilot_issues: set[int] | None = None,
                  reviewed_ownership_file: str | None = None) -> dict[str, Any]:
    """Fetch paginated Project items and bounded current GitHub/Orca evidence."""
    global _LIVE_DEADLINE, _LIVE_CALLS
    _LIVE_DEADLINE = time.monotonic() + 180
    _LIVE_CALLS = 0
    project_path = f"/users/{OWNER}/projectsV2/{PROJECT_NUMBER}"
    project = gh_json(project_path)
    if project.get("public") is not True or project.get("number") != PROJECT_NUMBER:
        raise SourceError("Project #1 is not verified as the public user-owned source")
    fields = gh_json(project_path + "/fields")
    # REST only returns custom item values when their field IDs are selected.
    # Percent-encode each repeated fields[] parameter so PowerShell/cmd layers
    # cannot split or reinterpret the URL query.
    field_by_name = {field.get("name"): field for field in fields if isinstance(field, dict)}
    required = {"Status", "Priority", "Area", "Category"}
    if not required.issubset(field_by_name):
        raise SourceError("Project metadata schema is incomplete")
    field_ids = [field_by_name[name].get("id") for name in
                 ("Status", "Priority", "Area", "Category", "Acceptance")
                 if name in field_by_name]
    if any(type(field_id) is not int for field_id in field_ids):
        raise SourceError("Project field IDs are incomplete")
    query = project_items_query(field_ids)
    items = gh_pages(project_path + "/items?" + query)
    issue_cards = [row for row in items if row.get("content_type") == "Issue"
                   and not row.get("archived_at")
                   and (row.get("content") or {}).get("repository_url", "").endswith("/repos/" + REPOSITORY)]
    missing = [str(row.get("content", {}).get("number", "?")) for row in issue_cards
               if not isinstance(row.get("fields"), list)
               or not required.issubset({field.get("name") for field in row["fields"]
                                         if isinstance(field, dict)})]
    if missing:
        raise SourceError("Project REST item fields unavailable (Status/Priority/Area/Category omitted) for "
                          + f"{len(missing)} cards; sample #{missing[0]}")
    open_cards = []
    for row in issue_cards:
        content = row["content"]
        values = {field["name"]: _field_value(row["fields"], field["name"])
                  for field in row["fields"] if field.get("name") in required}
        open_cards.append({"issue_number": content["number"], "repository": REPOSITORY,
                           "status": values["Status"], "priority": values["Priority"],
                           "area": values["Area"], "category": values["Category"],
                           "project_item_id": row["id"], "parent_issue": None})
    if len(items) > 1000:
        raise SourceError("Project #1 exceeds the 1000-item safety bound")
    # Project #1 is the complete intake universe; do not enumerate the
    # repository's unbounded closed-issue archive. Fetch external prerequisites
    # individually when a Ready card's native dependency graph references them.
    issues = {row["content"]["number"]: _normalize_issue(row["content"]) for row in issue_cards}
    for card in open_cards:
        if card["issue_number"] not in issues:
            raise SourceError(f"Project issue #{card['issue_number']} is absent from repository issue inventory")
    ready = [row["issue_number"] for row in open_cards
             if row["status"] == "Ready" and issues[row["issue_number"]]["state"] == "open"]
    if len(ready) > MAX_READY_TO_INSPECT:
        raise SourceError("more than 25 Ready cards; refusing unbounded dependency inspection")
    inspect_ready = [number for number in ready
                     if not pilot or number in (pilot_issues or set())]
    needed: set[int] = set(inspect_ready)
    reachable: set[int] = set(inspect_ready)
    pending = list(inspect_ready)
    parent_field_id = field_by_name.get("Parent issue", {}).get("id")
    if inspect_ready and type(parent_field_id) is not int:
        raise SourceError("Project parent issue field ID is missing")
    for card in open_cards:
        if card["issue_number"] in inspect_ready:
            parent_item = gh_json(project_path + f"/items/{card['project_item_id']}?"
                                  + urlencode([("fields[]", str(parent_field_id))]))
            parent_fields = parent_item.get("fields")
            if not isinstance(parent_fields, list) or not any(field.get("name") == "Parent issue"
                                                              for field in parent_fields if isinstance(field, dict)):
                raise SourceError(f"Project parent issue evidence is incomplete for #{card['issue_number']}")
            card["parent_issue"] = _parent_number(_field_value(parent_fields, "Parent issue"))
        if card["issue_number"] in inspect_ready and card["parent_issue"] is not None:
            pending.append(card["parent_issue"])
            reachable.add(card["parent_issue"])
            if len(reachable) > MAX_NATIVE_ISSUE_GRAPH:
                raise SourceError("native dependency/hierarchy graph exceeded 100 reachable issue records")
            if card["parent_issue"] not in issues:
                issues[card["parent_issue"]] = _normalize_issue(_api_issue(card["parent_issue"]))
            issues[card["issue_number"]]["parent_issue"] = card["parent_issue"]
    processed: set[int] = set()
    while pending:
        number = pending.pop()
        if number in processed:
            continue
        processed.add(number)
        if number not in issues:
            raise SourceError(f"Project issue #{number} is absent from complete repository issue inventory")
        if issues[number]["state"] == "closed" and issues[number].get("duplicate") is None:
            # Closed not-planned prerequisites need explicit duplicate evidence;
            # fetch the body only for reachable prerequisites, never board-wide.
            issues[number].update(_normalize_issue(_api_issue(number)))
        blocked = gh_pages(f"/repos/{REPOSITORY}/issues/{number}/dependencies/blocked_by?per_page=100",
                           jq_filter=".[] | {number} | @json")
        subissues = gh_pages(f"/repos/{REPOSITORY}/issues/{number}/sub_issues?per_page=100",
                             jq_filter=".[] | {number} | @json")
        issues[number]["blocked_by"] = [item["number"] for item in blocked if isinstance(item, dict)]
        issues[number]["sub_issues"] = [item["number"] for item in subissues if isinstance(item, dict)]
        issues[number]["hierarchy_complete"] = True
        for related in issues[number]["blocked_by"] + issues[number]["sub_issues"]:
            reachable.add(related)
            if len(reachable) > MAX_NATIVE_ISSUE_GRAPH:
                raise SourceError("native dependency/hierarchy graph exceeded 100 reachable issue records")
            if related not in issues:
                issues[related] = _normalize_issue(_api_issue(related))
            if related in issues[number]["blocked_by"] and related not in needed:
                needed.add(related)
                pending.append(related)
            if related in issues[number]["blocked_by"] and issues[related].get("duplicate") is True:
                replacement = issues[related].get("replacement")
                if type(replacement) is int:
                    reachable.add(replacement)
                    if len(reachable) > MAX_NATIVE_ISSUE_GRAPH:
                        raise SourceError("native dependency/hierarchy graph exceeded 100 reachable issue records")
                    if replacement not in issues:
                        issues[replacement] = _normalize_issue(_api_issue(replacement))
    open_prs = gh_pages(f"/repos/{REPOSITORY}/pulls?state=open&per_page=100",
                        jq_filter=".[] | {number} | @json")
    if len(open_prs) > 1000:
        raise SourceError("open pull request inventory exceeds the 1000-record safety bound")
    pr_numbers = {pr["number"] for pr in open_prs if isinstance(pr, dict)}
    linked_prs = []
    for number in inspect_ready:
        linked_prs.extend(_related_open_prs(number, pr_numbers))
    unique_links = {(row["number"], tuple(row["issue_numbers"])): row for row in linked_prs}
    linked_prs = list(unique_links.values())
    owners = (live_owners(set(inspect_ready), reviewed_ownership_file)
              if inspect_ready else [])
    return {"schema_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(),
            "project_complete": True, "issues_complete": True, "owners_complete": True,
            "project_items": open_cards, "issues": list(issues.values()),
            "open_pull_requests": linked_prs, "owners": owners}


def _normalize_issue(issue: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(issue, dict) or type(issue.get("number")) is not int:
        raise SourceError("native issue hierarchy returned an invalid issue record")
    body = str(issue.get("body") or "")
    duplicate_match = re.search(r"(?i)\bduplicate\s+of\s+#(\d+)\b",
                                str(issue.get("title", "")) + "\n" + body)
    labels = [label["name"] for label in issue.get("labels", [])
              if isinstance(label, dict) and "name" in label]
    state = str(issue.get("state", "")).lower()
    reason = issue.get("state_reason")
    duplicate = (True if duplicate_match is not None or any(label.casefold() == "duplicate" for label in labels)
                 else False if state != "closed" or reason == "completed" else None)
    return {"number": issue["number"], "state": state,
            "title": issue.get("title", ""), "labels": labels,
            "duplicate": duplicate,
            "replacement": int(duplicate_match.group(1)) if duplicate_match else None,
            "replacement_evidence": {"verified": False, "source_sha": None, "current_sha": None},
            "blocked_by": [], "sub_issues": [], "hierarchy_complete": False}


def _parent_number(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("number")
    if type(value) is not int:
        raise SourceError("Project parent issue value is ambiguous")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=("Project #1 Ready selector and campaign admission. A supervised native worker_done "
                     "completion wake can request one authenticated, selector-bound pass; use explicit "
                     "reconcile for startup catch-up because Orca automation triggers do not expose worker_done."))
    parser.add_argument("--snapshot", help="synthetic or exported normalized JSON snapshot")
    parser.add_argument("--pilot", action="store_true", help="limit to explicitly supplied authorized pilot issues")
    parser.add_argument("--pilot-issue", action="append", type=int, default=[],
                        help="issue number in the authorized pilot membership (repeatable)")
    parser.add_argument("--limit", type=int, default=MAX_CANDIDATES)
    parser.add_argument("--now", help="fixed UTC clock for a synthetic --snapshot only")
    parser.add_argument("--reviewed-ownership", help="local coordinator-reviewed ownership JSON for exact legacy task scopes")
    parser.add_argument("--dry-run", action="store_true", help="explicitly affirm read-only queue inspection")
    parser.add_argument("--admission-reconcile", action="store_true",
                        help="run one live campaign admission pass through the configured local campaign runtime")
    parser.add_argument("--admission-worker-done", action="store_true",
                        help="authenticate a supervised native worker_done wake and run one selector-bound pass (not an automation trigger or inbox poll)")
    parser.add_argument("--run-id", help="exact run identity supplied with --admission-worker-done")
    parser.add_argument("--task-id", help="exact task identity supplied with --admission-worker-done")
    parser.add_argument("--dispatch-id", help="exact dispatch identity supplied with --admission-worker-done")
    parser.add_argument("--message-id", help="exact worker_done message identity supplied with --admission-worker-done")
    parser.add_argument("--admission-status", action="store_true",
                        help="show bounded read-only campaign admission status from the existing local ledger")
    args = parser.parse_args(argv)
    if args.admission_status:
        if (args.admission_reconcile or args.admission_worker_done or args.snapshot or args.pilot or args.now
                or args.reviewed_ownership or args.run_id or args.task_id or args.dispatch_id or args.message_id):
            print(json.dumps({
                "state": "BLOCKED_STATUS_INPUTS",
                "read_only": True,
                "reason": "--admission-status must use its approved local status inputs alone.",
                "next_step": "Run --admission-status by itself; do not combine it with selector or reconcile inputs.",
            }, ensure_ascii=True, indent=2))
            return 2
        try:
            from tools.verification.dependency_admission_runtime import load_status_inputs
            from tools.verification.dependency_admission_status import (
                admission_status,
                render_admission_status,
            )

            inputs = load_status_inputs()
            store = inputs.store
            if getattr(store, "read_only", None) is not True:
                raise ValueError("status ledger was not opened read-only")
            status = admission_status(
                store=store,
                run_id=inputs.run_id,
                scope=inputs.scope,
                registrations=inputs.registrations,
                remediation_rules=inputs.remediation_rules,
            )
            print(render_admission_status(status))
            return 0
        except Exception:
            # Do not expose configuration values, exception messages, or local
            # paths: this failure shape is actionable and bounded by design.
            print(json.dumps({
                "state": "BLOCKED_STATUS_INPUTS",
                "read_only": True,
                "reason": "Approved status inputs or the existing compatible ledger could not be read.",
                "next_step": "Check the local status configuration and existing ledger permissions/schema.",
            }, ensure_ascii=True, indent=2))
            return 2
    try:
        wake_values = (args.run_id, args.task_id, args.dispatch_id, args.message_id)
        if not args.admission_worker_done and any(wake_values):
            raise SourceError("worker_done identity fields require --admission-worker-done")
        if args.admission_worker_done:
            if (args.admission_reconcile or args.snapshot or args.pilot or args.now
                    or args.dry_run or args.reviewed_ownership):
                raise SourceError("--admission-worker-done accepts only its exact callback identity and selector limit")
            if any(not isinstance(value, str) or not value.strip() for value in wake_values):
                raise SourceError("--admission-worker-done requires --run-id, --task-id, --dispatch-id and --message-id")
            from dataclasses import asdict
            from tools.verification.dependency_admission_controller import (
                WorkerDoneWakeError,
                load_runtime,
                run_worker_done_wake_pass,
            )
            runtime = load_runtime()
            try:
                result = run_worker_done_wake_pass(
                    selector_loader=lambda: evaluate(live_snapshot(), limit=args.limit),
                    runtime=runtime,
                    run_id=args.run_id, task_id=args.task_id,
                    dispatch_id=args.dispatch_id, message_id=args.message_id,
                )
            except WorkerDoneWakeError:
                print(json.dumps({
                    "state": "BLOCKED_ADMISSION_WAKE",
                    "reason": "The exact approved worker completion could not be authenticated.",
                    "next_step": "Check run, task, dispatch and message identity with the supervised completion wake.",
                    "dispatch_started": False,
                }, indent=2))
                return 2
            except Exception as exc:
                print(json.dumps({"state": "BLOCKED_ADMISSION",
                                  "reason": f"campaign callback pass failed closed ({type(exc).__name__})",
                                  "candidates": []}, indent=2))
                return 2
            print(json.dumps(asdict(result), indent=2))
            return 0
        if args.admission_reconcile:
            if (args.admission_worker_done or args.snapshot or args.pilot or args.now
                    or args.dry_run or args.reviewed_ownership or any(wake_values)):
                raise SourceError("--admission-reconcile requires a fresh live selector pass and cannot be combined with read-only/synthetic options")
            from dataclasses import asdict
            from tools.verification.dependency_admission_controller import (
                load_runtime,
                run_live_selector_pass,
            )
            selector_snapshot = live_snapshot()
            selector_report = evaluate(selector_snapshot, limit=args.limit)
            runtime = load_runtime()
            try:
                result = run_live_selector_pass(selector_report=selector_report, runtime=runtime)
            except Exception as exc:
                print(json.dumps({"state": "BLOCKED_ADMISSION",
                                  "reason": f"campaign runtime failed closed ({type(exc).__name__})",
                                  "candidates": []}, indent=2))
                return 2
            print(json.dumps(asdict(result), indent=2))
            return 0
        env_reviewed = os.environ.get("MJOBS_REVIEWED_OWNERSHIP_FILE")
        reviewed_ownership_file = _reviewed_ownership_path(args.reviewed_ownership, env_reviewed)
        if args.pilot and not args.pilot_issue:
            raise SourceError("pilot mode requires an explicit authorized issue membership list")
        if args.now and not args.snapshot:
            raise SourceError("--now is only allowed with a synthetic snapshot")
        if args.snapshot and reviewed_ownership_file:
            raise SourceError("reviewed ownership applies only to a fresh live inventory, not snapshots")
        snapshot = (json.load(open(args.snapshot, encoding="utf-8")) if args.snapshot
                    else live_snapshot(pilot=args.pilot, pilot_issues=set(args.pilot_issue),
                                       reviewed_ownership_file=reviewed_ownership_file))
        now = _time(args.now) if args.now else None
        report = evaluate(snapshot, now=now, pilot=args.pilot,
                          pilot_issues=set(args.pilot_issue), limit=args.limit)
    except (OSError, ImportError, json.JSONDecodeError, SourceError, subprocess.TimeoutExpired,
            RuntimeError, ValueError) as exc:
        print(json.dumps({"state": "BLOCKED_SOURCE", "reason": str(exc), "candidates": [],
                          "authorization": "none; /goal alone does not authorize implementation"}, indent=2))
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
