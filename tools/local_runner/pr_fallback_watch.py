"""Bounded, fail-closed local-runner fallback; observe-only unless explicitly enabled.

Only wholly unstarted runs can be replaced. Cancellation is irreversible: a failed
or ambiguous dispatch is reported for operator recovery, never retried blindly.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from datetime import UTC, datetime
from urllib.parse import quote
from urllib.request import Request, urlopen

from tools.ci.dispatch_admission import validate as validate_dispatch

LABELS = frozenset({"self-hosted", "linux", "x64", "mjobs-local-pr"})
WORKFLOWS = frozenset({".github/workflows/ci.yml", ".github/workflows/integration.yml"})
SHA = re.compile(r"[0-9a-f]{40}\Z")


class Refused(RuntimeError):
    """Evidence is missing, stale or unsafe; do not mutate."""


class API:
    def __init__(self, token: str):
        self.token = token

    def __call__(self, method: str, path: str, body=None):
        if not path.startswith("/repos/"):
            raise Refused("Repository-relative API path required")
        request = Request(
            "https://api.github.com" + path,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
            },
        )
        with urlopen(request, timeout=30) as response:
            data = response.read()
        return json.loads(data) if data else {}


def pages(api, path, key):
    result = []
    for page in range(1, 11):
        separator = "&" if "?" in path else "?"
        payload = api("GET", f"{path}{separator}per_page=100&page={page}")
        batch = payload.get(key)
        if not isinstance(batch, list):
            raise Refused("Missing API collection")
        result.extend(batch)
        if len(batch) < 100:
            return result
    raise Refused("API inventory exceeds bounded scan; refusing partial evidence")


def unstarted(jobs):
    return bool(jobs) and all(
        {"id", "status", "started_at", "runner_id", "labels"} <= job.keys()
        and job.get("status") == "queued"
        and not job.get("started_at")
        and not job.get("runner_id")
        and LABELS <= set(job.get("labels", []))
        for job in jobs
    )


def target(api, base, repo, run):
    """Resolve a dispatchable branch with the exact original tested head."""
    sha = run.get("head_sha", "")
    if (
        not SHA.fullmatch(sha)
        or run.get("head_repository", {}).get("full_name") != repo
    ):
        raise Refused("Missing exact same-repository head")
    if run.get("event") == "pull_request":
        prs = run.get("pull_requests", [])
        if len(prs) != 1 or not isinstance(prs[0].get("number"), int):
            raise Refused("Ambiguous PR mapping")
        pr = api("GET", f"{base}/pulls/{prs[0]['number']}")
        head = pr.get("head", {})
        if (
            pr.get("state") != "open"
            or pr.get("draft") is not False
            or head.get("repo", {}).get("full_name") != repo
            or head.get("repo", {}).get("fork") is not False
            or pr.get("base", {}).get("repo", {}).get("full_name") != repo
            or pr.get("base", {}).get("ref") != "main"
            or head.get("sha") != sha
        ):
            raise Refused("Fork, draft, closed or stale PR")
        ref = head.get("ref", "")
        source_sha = pr.get("merge_commit_sha", "")
        original_base = prs[0].get("base", {}).get("sha", "")
        try:
            validate_dispatch(
                pr, repository=repo, number=str(prs[0]["number"]),
                head=sha, base=original_base, run_sha=sha,
            )
        except ValueError as exc:
            raise Refused(str(exc)) from exc
        if not SHA.fullmatch(source_sha) or not SHA.fullmatch(original_base):
            raise Refused("Missing original merge-source identity")
        merge = api("GET", f"{base}/git/commits/{source_sha}")
        if [parent.get("sha") for parent in merge.get("parents", [])] != [
            original_base,
            sha,
        ]:
            raise Refused("PR merge source no longer matches original base and head")
    else:
        # Queue refs can contain maintainer-enqueued fork PRs. A repository-owned
        # queue branch does not establish trust in its constituent source.
        raise Refused("Only pull_request sources qualify; merge groups stay hosted")
    if not ref or ref.startswith("refs/") or any(c in ref for c in ("?", "#", "\\")):
        raise Refused("Invalid dispatch branch")
    resolved = api("GET", f"{base}/git/ref/heads/{quote(ref, safe='')}")
    if resolved.get("object", {}).get("sha") != sha:
        raise Refused("Branch moved or disappeared")
    if run.get("display_title") != "local-pr-source:" + source_sha:
        raise Refused("Original workflow source SHA is missing or changed")
    # Dispatch loads YAML from the branch, whereas PR events load the merge tree.
    # Do not replace a run if those workflow definitions differ.
    if source_sha != sha:
        workflow_path = run["path"]
        original = api("GET", f"{base}/contents/{workflow_path}?ref={source_sha}")
        dispatched = api("GET", f"{base}/contents/{workflow_path}?ref={sha}")
        if (
            original.get("type") != "file"
            or dispatched.get("type") != "file"
            or not SHA.fullmatch(original.get("sha", ""))
            or original.get("sha") != dispatched.get("sha")
        ):
            raise Refused("Dispatch workflow differs from the original merge workflow")
    return ref, sha, source_sha


def replace(api, repo, run, now, *, apply=False, enabled=False, sleep=time.sleep):
    base = f"/repos/{repo}"
    path = run.get("path")
    if (
        path not in WORKFLOWS
        or run.get("event") != "pull_request"
        or run.get("status") != "queued"
        or run.get("run_attempt") != 1
    ):
        raise Refused("Not an allowlisted initial queued pull_request run")
    created = datetime.fromisoformat(run["created_at"])
    if (now - created).total_seconds() < 180:
        raise Refused("Local pickup grace period not elapsed")
    run_id = run.get("id")
    if not isinstance(run_id, int) or run_id <= 0:
        raise Refused("Invalid run identity")
    endpoint = f"{base}/actions/runs/{run_id}"
    jobs = pages(api, endpoint + "/jobs", "jobs")
    if not unstarted(jobs):
        raise Refused("Run has started or includes non-local jobs")
    ref, sha, source_sha = target(api, base, repo, run)
    workflow = path.rsplit("/", 1)[1]
    previous = pages(
        api,
        f"{base}/actions/workflows/{workflow}/runs?event=workflow_dispatch&head_sha={sha}",
        "workflow_runs",
    )
    if previous:
        raise Refused("Existing dispatch for this workflow and SHA; no duplicate")
    if not apply or not enabled:
        return {
            "run_id": run_id,
            "workflow": workflow,
            "sha": sha,
            "ref": ref,
            "result": "OBSERVE",
        }
    # Reconcile immediately before cancellation; never cancel a different attempt.
    fresh = api("GET", endpoint)
    if any(
        fresh.get(k) != run.get(k)
        for k in (
            "id",
            "path",
            "event",
            "head_sha",
            "head_branch",
            "display_title",
            "run_attempt",
            "status",
        )
    ):
        raise Refused("Run changed during reconciliation")
    if target(api, base, repo, fresh) != (ref, sha, source_sha) or not unstarted(
        pages(api, endpoint + "/jobs", "jobs")
    ):
        raise Refused("Source or jobs changed before cancellation")
    api("POST", endpoint + "/cancel", {})
    # Bounded read-only polling; never retry either mutating request.
    for attempt in range(7):
        cancelled = api("GET", endpoint)
        if cancelled.get("status") == "completed":
            break
        if attempt < 6:
            sleep(5)
    if (
        cancelled.get("status") != "completed"
        or cancelled.get("conclusion") != "cancelled"
        or cancelled.get("run_attempt") != run["run_attempt"]
    ):
        raise Refused("Cancellation not confirmed; dispatch NOT performed")
    final_jobs = pages(api, endpoint + "/jobs", "jobs")
    if {job.get("id") for job in final_jobs} != {job["id"] for job in jobs} or any(
        not {"started_at", "runner_id", "status", "conclusion"} <= job.keys()
        or job.get("started_at")
        or job.get("runner_id")
        or job.get("status") != "completed"
        or job.get("conclusion") != "cancelled"
        for job in final_jobs
    ):
        raise Refused("A job was picked up during cancellation; dispatch NOT performed")
    if target(api, base, repo, cancelled) != (ref, sha, source_sha):
        raise Refused("Source changed after cancellation")
    api(
        "POST",
        f"{base}/actions/workflows/{workflow}/dispatches",
        {
            "ref": ref,
            "inputs": {
                "force_hosted": "true",
                "expected_sha": sha,
                "expected_source_sha": source_sha,
                "trusted_base_sha": run["pull_requests"][0]["base"]["sha"],
                "audit_go_head_sha": sha,
                "pr_number": str(run["pull_requests"][0]["number"]),
            },
        },
    )
    return {"run_id": run_id, "workflow": workflow, "sha": sha, "result": "DISPATCHED"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo):
        parser.error("Invalid repository")
    api = API(os.environ["GH_TOKEN"])
    runs = pages(api, f"/repos/{args.repo}/actions/runs?status=queued", "workflow_runs")
    for run in runs:
        if run.get("path") not in WORKFLOWS:
            continue
        try:
            result = replace(
                api,
                args.repo,
                run,
                datetime.now(UTC),
                apply=args.apply,
                enabled=os.environ.get("MJOBS_LOCAL_PR_FALLBACK_ENABLED") == "true",
            )
        except Refused as exc:
            result = {"run_id": run.get("id"), "result": "REFUSED", "reason": str(exc)}
        print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
