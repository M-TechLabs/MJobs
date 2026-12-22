"""Temporary routing is exact, marked, and confined to the web job."""
import json
from pathlib import Path

import pytest
import yaml

from tools.ci import check_repository as policy

ROOT = Path(__file__).resolve().parents[2]
ROUTES = (("ci.yml", "web"),)


def _workflow(name):
    return yaml.load((ROOT / ".github/workflows" / name).read_text("utf-8"), Loader=yaml.BaseLoader)


@pytest.mark.parametrize("filename,job", ROUTES)
@pytest.mark.parametrize("repository", ["M-TechLabs/MJobs", "fork/MJobs"])
@pytest.mark.parametrize("event", ["merge_group", "push", "pull_request", "pull_request_target",
                                   "workflow_dispatch", "schedule", "workflow_run"])
@pytest.mark.parametrize("ref", ["refs/heads/main", "refs/heads/feature", "refs/tags/main"])
@pytest.mark.parametrize("head_repo", ["M-TechLabs/MJobs", "fork/MJobs", ""])
def test_actual_expression_routes_only_authorized_contexts(filename, job, repository, event, ref, head_repo):
    expression = _workflow(filename)["jobs"][job]["runs-on"]
    assert expression == policy.TEMPORARY_FASTLANE_RUNS_ON
    # Evaluate the checked-in expression's Boolean/string subset, with JSON decoding.
    body = expression.removeprefix("${{ ").removesuffix(" }}")
    for key, value in (("github.event.pull_request.head.repo.full_name", head_repo),
                       ("github.repository", repository), ("github.event_name", event),
                       ("github.ref", ref)):
        body = body.replace(key, repr(value))
    actual = eval(body.replace("&&", " and ").replace("||", " or "),
                  {"__builtins__": {}, "fromJSON": json.loads})
    trusted = repository == "M-TechLabs/MJobs" and (
        event == "workflow_dispatch" or (event == "push" and ref == "refs/heads/main")
        or (event == "pull_request" and head_repo == repository))
    assert actual == (["self-hosted", "mjobs-fastlane"] if trusted else ["ubuntu-24.04"])


@pytest.mark.parametrize("filename,job", ROUTES)
@pytest.mark.parametrize("mutation", ["other-job", "other-file", "literal", "no-guard", "wrong-label",
                                     "other-event", "other-ref", "missing-marker", "moved-marker",
                                     "retired-exception", "merge-group", "duplicate-marker",
                                     "old-integration", "old-connected"])
def test_policy_rejects_broadened_or_unmarked_routes(tmp_path, monkeypatch, filename, job, mutation):
    source = (ROOT / ".github/workflows" / filename).read_text("utf-8")
    if mutation == "other-job":
        source = source.replace(f"  {job}:\n", "  unrelated:\n")
    elif mutation == "other-file":
        filename = "unrelated.yml"
    elif mutation in {"old-integration", "old-connected"}:
        filename, old_job = (("integration.yml", "shard") if mutation == "old-integration"
                             else ("connected-acceptance.yml", "full-stack"))
        source = source.replace(f"  {job}:\n", f"  {old_job}:\n")
    elif mutation == "merge-group":
        source = source.replace("github.event_name == 'workflow_dispatch'", "github.event_name == 'merge_group'")
    elif mutation == "duplicate-marker":
        source = policy.TEMPORARY_FASTLANE_MARKER + "\n" + source
    elif mutation == "literal":
        source = source.replace(policy.TEMPORARY_FASTLANE_RUNS_ON, '[self-hosted, personal]')
    elif mutation == "no-guard":
        source = source.replace("github.event.pull_request.head.repo.full_name == github.repository", "true")
    elif mutation == "wrong-label":
        source = source.replace('"mjobs-fastlane"', '"personal"')
    elif mutation == "other-event":
        source = source.replace("github.event_name == 'workflow_dispatch'", "github.event_name == 'schedule'")
    elif mutation == "other-ref":
        source = source.replace("github.ref == 'refs/heads/main'", "github.ref == 'refs/heads/feature'")
    elif mutation in {"missing-marker", "moved-marker"}:
        source = source.replace(f"    {policy.TEMPORARY_FASTLANE_MARKER}\n", "")
        if mutation == "moved-marker":
            source = policy.TEMPORARY_FASTLANE_MARKER + "\n" + source
    else:
        monkeypatch.setattr(policy, "TEMPORARY_FASTLANE_JOBS", frozenset())
    directory = tmp_path / ".github/workflows"
    directory.mkdir(parents=True)
    (directory / filename).write_text(source, encoding="utf-8")
    assert any("public CI must not use a personal runner" in e for e in policy.check_workflows(tmp_path))


def test_only_web_route_and_stable_hosted_gates():
    for filename, heavy in ROUTES:
        jobs = _workflow(filename)["jobs"]
        for job_id, job in jobs.items():
            assert job["runs-on"] == (policy.TEMPORARY_FASTLANE_RUNS_ON if job_id == heavy else "ubuntu-24.04")
    for filename, expected in (("ci.yml", "CI / required"),
                               ("integration.yml", "Integration / PostgreSQL and Redis"),
                               ("connected-acceptance.yml", "Disposable Compose / mock end-to-end")):
        gate = _workflow(filename)["jobs"]["required"]
        assert gate["name"] == expected
        assert gate["runs-on"] == "ubuntu-24.04"
    for filename in ("integration.yml", "connected-acceptance.yml"):
        assert all(job["runs-on"] == "ubuntu-24.04" for job in _workflow(filename)["jobs"].values())
    assert not policy.check_workflows(ROOT)
