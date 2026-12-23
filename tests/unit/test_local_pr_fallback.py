from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from tools.ci.check_repository import check_workflows
from tools.local_runner.pr_fallback_watch import LABELS, Refused, pages, replace, target

REPO = "owner/repo"
BASE = "/repos/" + REPO
SHA = "a" * 40
NOW = datetime(2026, 12, 21, 19, 0, tzinfo=UTC)
RUN = {
    "display_title": "local-pr-source:" + "c" * 40,
    "id": 123,
    "path": ".github/workflows/ci.yml",
    "status": "queued",
    "event": "pull_request",
    "head_sha": SHA,
    "head_branch": "feature/test",
    "head_repository": {"full_name": REPO},
    "run_attempt": 1,
    "created_at": "2026-12-21T18:55:00Z",
    "pull_requests": [{"number": 42, "base": {"sha": "b" * 40}}],
}
PR = {
    "number": 42,
    "labels": [{"name": "audit-go:" + SHA}],
    "merge_commit_sha": "c" * 40,
    "state": "open",
    "draft": False,
    "head": {
        "repo": {"full_name": REPO, "fork": False},
        "ref": "feature/test",
        "sha": SHA,
    },
    "base": {"sha": "b" * 40, "ref": "main", "repo": {"full_name": REPO, "fork": False}},
}
JOB = {
    "id": 9,
    "status": "queued",
    "started_at": None,
    "runner_id": 0,
    "labels": sorted(LABELS),
}


class Fake:
    def __init__(self):
        self.calls = []
        self.run = deepcopy(RUN)
        self.pr = deepcopy(PR)
        self.jobs = [deepcopy(JOB)]
        self.cancelled = False
        self.duplicates = []
        self.branch_sha = SHA
        self.cancel_pending = False
        self.raced_start = False
        self.dispatch_error = False

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "POST":
            if path == BASE + "/actions/runs/123/cancel":
                self.cancelled = True
                return {}
            assert path == BASE + "/actions/workflows/ci.yml/dispatches"
            if self.dispatch_error:
                raise TimeoutError("Unknown dispatch outcome")
            return {}
        if path == BASE + "/git/commits/" + "c" * 40:
            return {"parents": [{"sha": "b" * 40}, {"sha": SHA}]}
        if "/contents/.github/workflows/ci.yml?ref=" in path:
            return {"type": "file", "sha": "e" * 40}
        if path == BASE + "/pulls/42":
            return deepcopy(self.pr)
        if path == BASE + "/git/ref/heads/feature%2Ftest":
            return {"object": {"sha": self.branch_sha}}
        if (
            path
            == BASE
            + "/actions/workflows/ci.yml/runs?event=workflow_dispatch&head_sha="
            + SHA
            + "&per_page=100&page=1"
        ):
            return {"workflow_runs": self.duplicates}
        if path == BASE + "/actions/runs/123/jobs?per_page=100&page=1":
            if self.cancelled and not self.cancel_pending:
                return {
                    "jobs": [
                        dict(
                            JOB,
                            status="completed",
                            conclusion="cancelled",
                            started_at="2026-12-21T18:59:59Z"
                            if self.raced_start
                            else None,
                        )
                    ]
                }
            return {"jobs": deepcopy(self.jobs)}
        assert path == BASE + "/actions/runs/123"
        if self.cancelled and not self.cancel_pending:
            return dict(self.run, status="completed", conclusion="cancelled")
        return deepcopy(self.run)


def execute(api, **kwargs):
    return replace(api, REPO, RUN, NOW, sleep=lambda _: None, **kwargs)


def writes(api):
    return [call for call in api.calls if call[0] == "POST"]


@pytest.mark.parametrize("scope_status", ["queued", "completed"])
@pytest.mark.parametrize("workflow", ["ci.yml", "integration.yml"])
def test_composed_mixed_run_refuses_without_writes(scope_status, workflow):
    api = Fake()
    root = Path(__file__).resolve().parents[2]
    doc = yaml.load((root / ".github/workflows" / workflow).read_text(), Loader=yaml.BaseLoader)
    light = [job for key, job in doc["jobs"].items() if key in {"changes", "repository", "required"}]
    assert all(job["runs-on"] == "ubuntu-24.04" for job in light)
    api.jobs = [dict(JOB, id=i, name=job["name"], labels=[job["runs-on"]], status=scope_status)
                for i, job in enumerate(light, 1)] + [deepcopy(JOB)]
    with pytest.raises(Refused, match="non-local"):
        execute(api, apply=True, enabled=True)
    assert not writes(api)


@pytest.mark.parametrize("mutation", ["base", "number", "go", "base_fork"])
@pytest.mark.parametrize("after_cancel", [False, True])
def test_dispatch_binding_is_rechecked_before_and_after_cancel(mutation, after_cancel):
    api = Fake()

    def call(method, path, body=None):
        if path == BASE + "/pulls/42" and (not after_cancel or api.cancelled):
            if mutation == "base":
                api.pr["base"]["sha"] = "d" * 40
            elif mutation == "number":
                api.pr["number"] = 43
            elif mutation == "go":
                api.pr["labels"] = [{"name": "audit-go:" + "d" * 40}]
            else:
                api.pr["base"]["repo"]["fork"] = True
        return api(method, path, body)

    with pytest.raises(Refused):
        execute(call, apply=True, enabled=True)
    assert len(writes(api)) == int(after_cancel)
    assert not any(path.endswith("/dispatches") for _, path, _ in writes(api))


def test_exact_api_order_and_payload():
    api = Fake()
    assert execute(api, apply=True, enabled=True)["result"] == "DISPATCHED"
    assert writes(api) == [
        ("POST", BASE + "/actions/runs/123/cancel", {}),
        (
            "POST",
            BASE + "/actions/workflows/ci.yml/dispatches",
            {
                "ref": "feature/test",
                "inputs": {
                    "force_hosted": "true",
                    "expected_sha": SHA,
                    "expected_source_sha": "c" * 40,
                    "trusted_base_sha": "b" * 40,
                    "audit_go_head_sha": SHA,
                    "pr_number": "42",
                },
            },
        ),
    ]
    cancel_index = next(i for i, call in enumerate(api.calls) if call[0] == "POST")
    assert [c[:2] for c in api.calls[cancel_index + 1 :]] == [
        ("GET", BASE + "/actions/runs/123"),
        ("GET", BASE + "/actions/runs/123/jobs?per_page=100&page=1"),
        ("GET", BASE + "/pulls/42"),
        ("GET", BASE + "/git/commits/" + "c" * 40),
        ("GET", BASE + "/git/ref/heads/feature%2Ftest"),
        ("GET", BASE + "/contents/.github/workflows/ci.yml?ref=" + "c" * 40),
        ("GET", BASE + "/contents/.github/workflows/ci.yml?ref=" + SHA),
        ("POST", BASE + "/actions/workflows/ci.yml/dispatches"),
    ]


@pytest.mark.parametrize(
    "apply,enabled", [(False, False), (True, False), (False, True)]
)
def test_observe_and_kill_switch_never_mutate(apply, enabled):
    api = Fake()
    assert execute(api, apply=apply, enabled=enabled)["result"] == "OBSERVE"
    assert not writes(api)


@pytest.mark.parametrize(
    "mutation",
    [
        "fork",
        "other_repo",
        "closed",
        "draft",
        "stale_pr",
        "stale_ref",
        "started",
        "runner_assigned",
        "wrong_label",
        "duplicate",
        "rerun",
        "changed_run",
    ],
)
def test_refuses_unsafe_candidates(mutation):
    api = Fake()
    if mutation == "fork":
        api.pr["head"]["repo"]["fork"] = True
    if mutation == "other_repo":
        api.pr["head"]["repo"]["full_name"] = "fork/repo"
    if mutation == "closed":
        api.pr["state"] = "closed"
    if mutation == "draft":
        api.pr["draft"] = True
    if mutation == "stale_pr":
        api.pr["head"]["sha"] = "b" * 40
    if mutation == "stale_ref":
        api.branch_sha = "b" * 40
    if mutation == "started":
        api.jobs[0]["started_at"] = "2026-12-21T18:59:59Z"
    if mutation == "runner_assigned":
        api.jobs[0]["runner_id"] = 99
    if mutation == "wrong_label":
        api.jobs[0]["labels"] = ["ubuntu-24.04"]
    if mutation == "duplicate":
        api.duplicates = [{"id": 456}]
    if mutation == "rerun":
        api.run["run_attempt"] = 2
    if mutation == "changed_run":
        api.run["head_sha"] = "b" * 40
    with pytest.raises(Refused):
        execute(api, apply=True, enabled=True)
    assert not writes(api)


@pytest.mark.parametrize("attribute", ["cancel_pending", "raced_start"])
def test_never_dispatches_without_unstarted_cancellation_proof(attribute):
    api = Fake()
    setattr(api, attribute, True)
    with pytest.raises(Refused):
        execute(api, apply=True, enabled=True)
    assert len(writes(api)) == 1


def test_ambiguous_dispatch_never_retried():
    api = Fake()
    api.dispatch_error = True
    with pytest.raises(TimeoutError):
        execute(api, apply=True, enabled=True)
    assert len(writes(api)) == 2


@pytest.mark.parametrize(
    "change",
    [
        {"event": "workflow_dispatch"},
        {"run_attempt": 2},
        {"path": ".github/workflows/other.yml"},
        {"created_at": "2026-12-21T18:59:00Z"},
        {"head_repository": {"full_name": "fork/repo"}},
    ],
)
def test_refuses_invalid_source(change):
    api = Fake()
    with pytest.raises(Refused):
        replace(api, REPO, dict(RUN, **change), NOW, apply=True, enabled=True)
    assert not writes(api)


@pytest.mark.parametrize("prs", [[], [{"number": 42}], [{"number": 43}]])
@pytest.mark.parametrize("apply", [False, True])
def test_merge_group_is_refused_before_any_api_lookup_or_mutation(prs, apply):
    api = Mock(side_effect=AssertionError("merge groups must not reach the API"))
    run = dict(
        RUN,
        display_title="local-pr-source:" + SHA,
        event="merge_group",
        head_branch="gh-readonly-queue/main/pr-42-abc",
        pull_requests=prs,
    )
    with pytest.raises(Refused):
        replace(api, REPO, run, NOW, apply=apply, enabled=True)
    with pytest.raises(Refused):
        target(api, BASE, REPO, run)
    api.assert_not_called()


@pytest.mark.parametrize("workflow", ["ci.yml", "integration.yml"])
def test_every_job_requires_nonfork_pr_before_local_routing(workflow):
    root = Path(__file__).resolve().parents[2]
    doc = yaml.load(
        (root / ".github/workflows" / workflow).read_text(), Loader=yaml.BaseLoader
    )
    assert "merge_group" in doc["on"]  # Queue checks still run, on hosted runners.
    for job_id, job in doc["jobs"].items():
        if job_id not in ({"python", "web"} if workflow == "ci.yml" else {"shard"}):
            assert job["runs-on"] == "ubuntu-24.04"
            continue
        route = job["runs-on"]
        predicate, runners = route.split(' && \'["self-hosted"', 1)
        assert "merge_group" not in predicate
        assert "||" not in predicate  # No alternative can bypass the PR/fork guards.
        assert "github.event_name == 'pull_request'" in predicate
        assert (
            "github.event.pull_request.head.repo.full_name == github.repository"
            in predicate
        )
        assert "github.event.pull_request.head.repo.fork == false" in predicate
        assert "inputs.force_hosted != true" in predicate
        assert "vars.MJOBS_LOCAL_PR_ENABLED == 'true'" in predicate
        assert "vars.MJOBS_LOCAL_PR_POOL_QUALIFIED == 'true'" in predicate
        exact_go = "contains(github.event.pull_request.labels.*.name, format('audit-go:{0}', github.event.pull_request.head.sha))"
        assert exact_go in predicate
        # Pre-GO CI-fast jobs stay on hosted runners (main policy); only the routed runner needs GO.
        assert "vars.MJOBS_LOCAL_PR_FALLBACK_ENABLED == 'true'" in predicate
        assert "|| '[\"ubuntu-24.04\"]'" in runners


@pytest.mark.parametrize("workflow", ["ci.yml", "integration.yml"])
@pytest.mark.parametrize("mutation", ["merge_group", "fork", "repository"])
def test_policy_rejects_queue_or_fork_local_routing(tmp_path, workflow, mutation):
    root = Path(__file__).resolve().parents[2]
    source = (root / ".github/workflows" / workflow).read_text()
    before, after = {
        "merge_group": (
            "github.event_name == 'pull_request'",
            "(github.event_name == 'merge_group' || github.event_name == 'pull_request')",
        ),
        "fork": ("github.event.pull_request.head.repo.fork == false", "true"),
        "repository": (
            "github.event.pull_request.head.repo.full_name == github.repository",
            "true",
        ),
    }[mutation]
    assert before in source
    source = "\n".join(
        line.replace(before, after) if "runs-on:" in line else line
        for line in source.splitlines()
    )
    directory = tmp_path / ".github/workflows"
    directory.mkdir(parents=True)
    (directory / workflow).write_text(source)
    assert any(
        "public CI must not use a personal runner" in error
        for error in check_workflows(tmp_path)
    )


def test_pagination_is_bounded_and_never_uses_partial_inventory():
    api = Mock(return_value={"workflow_runs": [{}] * 100})
    with pytest.raises(Refused):
        pages(api, BASE + "/actions/runs?status=queued", "workflow_runs")
    assert api.call_count == 10


@pytest.mark.parametrize(
    "mutation",
    ["fork_guard", "first_guard", "checkout", "secret", "write", "ready_cancel"],
)
def test_policy_rejects_weakened_routing(tmp_path, mutation):
    root = Path(__file__).resolve().parents[2]
    source = (root / ".github/workflows/ci.yml").read_text()
    if mutation == "fork_guard":
        source = source.replace(
            "github.event.pull_request.head.repo.fork == false", "true"
        )
    if mutation == "first_guard":
        source = source.replace(
            'EXPECTED_SHA" = "$RUN_SHA', 'EXPECTED_SHA" != "$RUN_SHA'
        )
    if mutation == "checkout":
        source = source.replace(
            "ref: ${{ inputs.expected_source_sha || github.sha }}", "ref: main"
        )
    if mutation == "secret":
        source = source.replace(
            "RUN_SHA: ${{ github.sha }}", "RUN_SHA: ${{ secrets.EXTRA }}"
        )
    if mutation == "write":
        source = source.replace("checks: read", "checks: write")
    if mutation == "ready_cancel":
        source = source.replace(
            "cancel-in-progress: ${{ github.event_name == 'pull_request' }}",
            "cancel-in-progress: true",
        )
    directory = tmp_path / ".github/workflows"
    directory.mkdir(parents=True)
    (directory / "ci.yml").write_text(source)
    assert check_workflows(tmp_path)


def test_workflow_contract_preserves_names_and_watchdog_permissions():
    root = Path(__file__).resolve().parents[2]
    load = lambda name: yaml.load(
        (root / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader
    )
    assert load("ci.yml")["jobs"]["required"]["name"] == "CI / required"
    assert (
        load("integration.yml")["jobs"]["required"]["name"]
        == "Integration / PostgreSQL and Redis"
    )
    watch = load("local-pr-fallback-watch.yml")
    assert watch["jobs"]["watch"]["permissions"] == {
        "contents": "read",
        "actions": "write",
        "pull-requests": "read",
    }
    assert watch["jobs"]["watch"]["steps"][0]["with"]["ref"] == "main"
    assert not check_workflows(root)


@pytest.mark.parametrize("field", ["started_at", "runner_id", "labels", "id"])
def test_missing_pickup_evidence_is_not_assumed_unstarted(field):
    api = Fake()
    del api.jobs[0][field]
    with pytest.raises(Refused):
        execute(api, apply=True, enabled=True)
    assert not writes(api)


def test_source_metadata_must_equal_original_merge_sha():
    api = Fake()
    with pytest.raises(Refused, match="source SHA"):
        replace(
            api,
            REPO,
            dict(RUN, display_title="local-pr-source:" + "d" * 40),
            NOW,
            apply=True,
            enabled=True,
        )
    assert not writes(api)


def test_changed_merge_base_refuses_before_cancellation():
    api = Fake()

    def call(method, path, body=None):
        if "/git/commits/" in path:
            return {"parents": [{"sha": "d" * 40}, {"sha": SHA}]}
        return api(method, path, body)

    with pytest.raises(Refused, match="original base"):
        execute(call, apply=True, enabled=True)
    assert not writes(api)


def test_http_transport_paths_headers_and_dispatch_encoding(monkeypatch):
    import json

    from tools.local_runner import pr_fallback_watch as watch

    response = Mock()
    response.read.return_value = b""
    context = Mock()
    context.__enter__ = Mock(return_value=response)
    context.__exit__ = Mock(return_value=False)
    opener = Mock(return_value=context)
    monkeypatch.setattr(watch, "urlopen", opener)
    payload = {"ref": "feature/test", "inputs": {"expected_sha": SHA}}
    assert (
        watch.API("synthetic-test-token")(
            "POST", BASE + "/actions/workflows/ci.yml/dispatches", payload
        )
        == {}
    )
    request = opener.call_args.args[0]
    assert (
        request.full_url
        == "https://api.github.com" + BASE + "/actions/workflows/ci.yml/dispatches"
    )
    assert request.method == "POST"
    assert json.loads(request.data) == payload
    assert request.get_header("X-github-api-version") == "2022-11-28"
    assert opener.call_args.kwargs["timeout"] == 30


def test_dispatch_yaml_must_match_original_merge_workflow():
    api = Fake()

    def call(method, path, body=None):
        if "/contents/" in path:
            return {"type": "file", "sha": "e" * 40 if path.endswith(SHA) else "f" * 40}
        return api(method, path, body)

    with pytest.raises(Refused, match="workflow differs"):
        execute(call, apply=True, enabled=True)
    assert not writes(api)
