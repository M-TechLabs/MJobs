"""Read-only, fail-closed Project #1 Ready queue for MJobs intake."""
from __future__ import annotations

import argparse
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
MAX_LIVE_CALLS = 250
PRIORITY_ORDER = {f"P{i}": i for i in range(7)}
_LIVE_DEADLINE: float | None = None
_LIVE_CALLS = 0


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
    if any(not isinstance(owner, dict) or not isinstance(owner.get("issue_numbers"), list)
           or not owner["issue_numbers"] or any(type(number) is not int for number in owner["issue_numbers"])
           or type(owner.get("active")) is not bool or type(owner.get("fresh")) is not bool
           or type(owner.get("ambiguous")) is not bool or owner["ambiguous"]
           for owner in owners):
        raise SourceError("incomplete or ambiguous Orca owner record")

    candidates: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for n, item in items.items():
        issue = by_number.get(n)
        if item.get("repository") != REPOSITORY:
            continue
        if issue is None:
            raise SourceError(f"Project card #{n} has no matching repository issue")
        if item.get("status") not in {"Todo", "Ready", "In Progress", "Done"}:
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
        for owner in owners:
            if n in owner["issue_numbers"]:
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


def _live_run(argv: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    global _LIVE_CALLS
    _LIVE_CALLS += 1
    if _LIVE_CALLS > MAX_LIVE_CALLS:
        raise SourceError("live source exceeded the 250-call safety bound")
    if _LIVE_DEADLINE is not None:
        remaining = _LIVE_DEADLINE - time.monotonic()
        if remaining <= 0:
            raise SourceError("live source exceeded the 180-second run bound")
        timeout = min(timeout, max(1, int(remaining)))
    return subprocess.run(argv, text=True, encoding="utf-8", errors="replace",
                          capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)


def orca_json(*args: str, timeout: int = 30) -> dict[str, Any]:
    result = _live_run(["orca", "orchestration", *args, "--json"], timeout)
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
    if not isinstance(workers, list) or result.get("nextCursor"):
        raise SourceError("active Orca ownership inventory is incomplete or exceeds its 100-worker bound")
    if any(not isinstance(row, dict) for row in workers):
        raise SourceError("Orca returned an ambiguous active worker record")
    return workers


def _is_mjobs_workspace(row: dict[str, Any]) -> bool:
    workspace = str(row.get("workspace") or "").replace("\\", "/").casefold()
    return "workspaces/mjobs/" in workspace or workspace.endswith("/mjobs")


def _branch_issue_refs(workspace: str) -> set[int]:
    repo_path = workspace.split("::", 1)[-1]
    try:
        branch_run = _live_run(["git", "-C", repo_path, "branch", "--show-current"], 5)
    except subprocess.TimeoutExpired as exc:
        raise SourceError("could not resolve active MJobs worktree branch") from exc
    if branch_run.returncode:
        raise SourceError("could not resolve active MJobs worktree branch")
    return {int(value) for value in re.findall(
        r"(?:mjobs|mjreq|fix)[-_](\d{2,4})(?:[-_/]|$)", branch_run.stdout.strip(), re.I)}


def reconcile_owner_inventory(initial: dict[str, set[int]], final: dict[str, set[int]],
                              candidate_numbers: set[int]) -> None:
    """Ignore known unrelated fleet churn; reject candidate-affecting changes."""
    for dispatch_id in set(initial) - set(final):
        if candidate_numbers.intersection(initial[dispatch_id]):
            raise OwnershipRace("a candidate issue owner exited during the ownership scan")
    for dispatch_id in set(final) - set(initial):
        if not final[dispatch_id]:
            raise SourceError("new active MJobs worker has ambiguous issue ownership")
        if candidate_numbers.intersection(final[dispatch_id]):
            raise OwnershipRace("a candidate issue owner appeared during the ownership scan")
    for dispatch_id in set(initial).intersection(final):
        if initial[dispatch_id] != final[dispatch_id] and candidate_numbers.intersection(
                initial[dispatch_id] | final[dispatch_id]):
            raise OwnershipRace("candidate issue ownership changed during the scan")


def _live_owners_once(candidate_numbers: set[int]) -> list[dict[str, Any]]:
    rows = _active_worker_rows()
    active: list[dict[str, Any]] = []
    observed: dict[str, set[int]] = {}
    for row in rows:
        if not _is_mjobs_workspace(row):
            continue
        workspace = str(row.get("workspace") or "")
        dispatch_id = str(row.get("dispatchId") or "")
        branch_refs = _branch_issue_refs(workspace)
        if row.get("liveness") != "live" or row.get("terminalState") != "active":
            if not branch_refs:
                raise SourceError("an Orca worker has ambiguous ownership evidence")
            if candidate_numbers.intersection(branch_refs):
                raise OwnershipRace("candidate issue worker liveness changed during the ownership scan")
            continue
        show = orca_json("worker-show", "--dispatch", str(row.get("dispatchId")), "--full")
        dispatch = ((show.get("result") or {}).get("dispatch") or {})
        observation = (((show.get("result") or {}).get("observation") or {}))
        if (dispatch.get("status") != "dispatched" or observation.get("status") != "live"
                or observation.get("exactWorker") is not True):
            if not branch_refs:
                raise SourceError("an Orca worker changed state and its issue ownership is ambiguous")
            if candidate_numbers.intersection(branch_refs):
                raise OwnershipRace("a candidate issue owner changed state during the ownership scan")
            # The worktree is issue-specific and unrelated to current Ready
            # cards, so its stale inventory row cannot claim a candidate.
            continue
        run_id = dispatch.get("runId")
        tasks_payload = orca_json("task-list", "--run", str(run_id), "--full")
        tasks = ((tasks_payload.get("result") or {}).get("tasks") or [])
        task = next((candidate for candidate in tasks if candidate.get("id") == row.get("taskId")), None)
        if not isinstance(task, dict) or task.get("status") not in {"dispatched", "ready"}:
            if not branch_refs:
                raise SourceError("active MJobs Orca task has ambiguous ownership")
            if candidate_numbers.intersection(branch_refs):
                raise OwnershipRace("a candidate Orca task changed status during the ownership scan")
            continue
        title_refs = {int(value) for value in re.findall(r"#(\d{1,5})\b", str(task.get("task_title") or ""))}
        refs = branch_refs or title_refs
        if not refs:
            raise SourceError("active MJobs Orca task has no issue-specific ownership evidence")
        observed[dispatch_id] = refs
        active.append({"issue_numbers": sorted(refs),
                       "active": True, "fresh": True,
                       "ambiguous": False,
                       "task_title": str(task.get("task_title") or "")[:160],
                       "workspace": workspace})
    # Reconcile a second live inventory. Changes confined to known issue IDs
    # outside the Ready set are harmless; candidate-affecting changes retry.
    final_rows = _active_worker_rows()
    final_by_id = {str(row.get("dispatchId")): row for row in final_rows
                   if _is_mjobs_workspace(row) and row.get("liveness") == "live"
                   and row.get("terminalState") == "active"}
    final_refs = {dispatch_id: _branch_issue_refs(str(row.get("workspace") or ""))
                  for dispatch_id, row in final_by_id.items()}
    reconcile_owner_inventory(observed, final_refs, candidate_numbers)
    return active


def live_owners(candidate_numbers: set[int]) -> list[dict[str, Any]]:
    """Read/reconcile active owners with two bounded retries for fleet churn."""
    last_race = "Orca ownership inventory changed during the scan"
    for attempt in range(3):
        try:
            return _live_owners_once(candidate_numbers)
        except OwnershipRace as exc:
            last_race = str(exc)
            if attempt == 2:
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


def live_snapshot(*, pilot: bool = False, pilot_issues: set[int] | None = None) -> dict[str, Any]:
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
            if related not in issues:
                issues[related] = _normalize_issue(_api_issue(related))
            if related in issues[number]["blocked_by"] and related not in needed:
                needed.add(related)
                pending.append(related)
            if related in issues[number]["blocked_by"] and issues[related].get("duplicate") is True:
                replacement = issues[related].get("replacement")
                if type(replacement) is int and replacement not in issues:
                    issues[replacement] = _normalize_issue(_api_issue(replacement))
            if len(issues) > MAX_NATIVE_ISSUE_GRAPH:
                raise SourceError("native dependency/hierarchy graph exceeded 100 issue records")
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
    owners = live_owners(set(inspect_ready)) if inspect_ready else []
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
    parser = argparse.ArgumentParser(description="Read-only Project #1 Ready queue")
    parser.add_argument("--snapshot", help="synthetic or exported normalized JSON snapshot")
    parser.add_argument("--pilot", action="store_true", help="limit to explicitly supplied authorized pilot issues")
    parser.add_argument("--pilot-issue", action="append", type=int, default=[],
                        help="issue number in the authorized pilot membership (repeatable)")
    parser.add_argument("--limit", type=int, default=MAX_CANDIDATES)
    parser.add_argument("--now", help="fixed UTC clock for a synthetic --snapshot only")
    parser.add_argument("--dry-run", action="store_true", help="explicitly affirm read-only queue inspection")
    args = parser.parse_args(argv)
    try:
        if args.pilot and not args.pilot_issue:
            raise SourceError("pilot mode requires an explicit authorized issue membership list")
        if args.now and not args.snapshot:
            raise SourceError("--now is only allowed with a synthetic snapshot")
        snapshot = (json.load(open(args.snapshot, encoding="utf-8")) if args.snapshot
                    else live_snapshot(pilot=args.pilot, pilot_issues=set(args.pilot_issue)))
        now = _time(args.now) if args.now else None
        report = evaluate(snapshot, now=now, pilot=args.pilot,
                          pilot_issues=set(args.pilot_issue), limit=args.limit)
    except (OSError, json.JSONDecodeError, SourceError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"state": "BLOCKED_SOURCE", "reason": str(exc), "candidates": [],
                          "authorization": "none; /goal alone does not authorize implementation"}, indent=2))
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
