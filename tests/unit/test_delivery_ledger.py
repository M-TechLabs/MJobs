"""Read-only delivery history: real local Git fixtures and synthetic GitHub data."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from tools.agent_dashboard import delivery_ledger as ledger
from tools.agent_dashboard.progress_history import ProgressHistory


def run(*args, cwd=None):
    proc = subprocess.run(
        list(map(str, args)), cwd=cwd, check=True,
        capture_output=True, encoding="utf8", errors="replace",
    )
    return proc.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    project = tmp_path / "MJobs"
    project.mkdir()
    run("git", "init", "-q", "-b", "main", project)
    run("git", "-C", project, "config", "user.name", "Fixture")
    run("git", "-C", project, "config", "user.email", "fixture@example.invalid")
    (project / "planning").mkdir()
    return project


@pytest.fixture
def ledger_api_app(monkeypatch, repo, tmp_path):
    """Keep real ledger routes within owned storage and a bounded monitor."""
    from tools.agent_dashboard import server

    expected_root = repo.resolve()
    history_db = tmp_path / "history.sqlite3"
    archive_db = tmp_path / "archive.sqlite3"
    stopped_roots = []
    supervisors = []

    def finish_fixture_monitor(supervisor):
        # Native monitoring is outside these read-only route/privacy checks.
        assert supervisor.root == expected_root
        stopped_roots.append(supervisor.root)

    monkeypatch.setattr(
        server.AgentSupervisor, "_monitor_loop", finish_fixture_monitor)

    def create():
        app = server.create_app(
            repo, progress_history_db=history_db, acceptance_history_db=archive_db)
        supervisor = app.state.supervisor
        supervisors.append(supervisor)
        supervisor._monitor.join(timeout=2)
        assert not supervisor._monitor.is_alive()
        assert supervisor.root == expected_root
        assert supervisor.common.resolve().is_relative_to(expected_root)
        assert supervisor.log_dir.resolve().is_relative_to(expected_root)
        assert supervisor._children == {} and supervisor._viewers == {}
        assert app.state.progress_history.db_path.resolve() == history_db.resolve()
        assert app.state.acceptance_timeline.archive.db_path.resolve() == archive_db.resolve()
        assert history_db.is_file()
        return app

    yield create

    assert len(supervisors) == 1
    assert stopped_roots == [expected_root]
    assert not supervisors[0]._monitor.is_alive()
    assert supervisors[0]._children == {} and supervisors[0]._viewers == {}


def commit(project, message):
    run("git", "-C", project, "add", "-A")
    run("git", "-C", project, "commit", "-q", "-m", message)
    sha = run("git", "-C", project, "rev-parse", "HEAD")
    run("git", "-C", project, "update-ref", "refs/remotes/origin/main", sha)
    return sha


def put_matrices(project, *, req_status, ref_status="PARTIAL"):
    original = {
        "schema_version": 1,
        "requirements": [
            {"requirement_id": "MJ-REQ-277", "result": req_status, "priority": "P1"},
            {"requirement_id": "MJ-REQ-014", "result": "PARTIAL", "priority": "P0"},
        ],
    }
    refs = {
        "canonical_ids": ["MJ-REF-001"],
        "result_by_id": {"MJ-REF-001": ref_status},
    }
    (project / "planning" / "CAPABILITY_MATRIX.json").write_text(json.dumps(original))
    (project / "planning" / "REFERENCE_GAP_MATRIX.json").write_text(json.dumps(refs))


def test_status_map_preserves_authoritative_ids_and_results():
    assert ledger._status_map({"requirements": [
        {"requirement_id": "MJ-REQ-001", "result": "PASS"},
        {"requirement_id": "MJ-REQ-002", "result": "unverified"},
    ]}, "original") == {"MJ-REQ-001": "PASS"}
    assert ledger._status_map({"result_by_id": {
        "MJ-REF-001": {"result": "PASS"}, "MJ-REF-002": "PARTIAL",
    }}, "reference") == {"MJ-REF-001": "PASS", "MJ-REF-002": "PARTIAL"}
    assert ledger._status_map(None, "original") == {}


def test_git_matrix_history_proves_real_main_promotion_and_not_baseline(repo):
    put_matrices(repo, req_status="PARTIAL")
    commit(repo, "baseline acceptance")
    put_matrices(repo, req_status="PASS", ref_status="PASS")
    promotion = commit(repo, "accept MJ-REQ-277")
    revisions = ledger._git_matrix_commits(repo, "planning/CAPABILITY_MATRIX.json")
    assert len(revisions) == 2
    objects = ledger._batch_matrix(repo, revisions, "planning/CAPABILITY_MATRIX.json")
    assert objects[0]["requirements"][0]["result"] == "PASS"
    assert objects[1]["requirements"][0]["result"] == "PARTIAL"
    events, coverage = ledger._matrix_events(repo, {"MJ-REQ-277": 278})
    assert len(events) == 2
    req = next(event for event in events if event["requirement_id"] == "MJ-REQ-277")
    assert req["before"] == "PARTIAL" and req["after"] == "PASS"
    assert req["verified_pass"] is True and req["sha"] == promotion
    assert req["url"] == "https://github.com/MulattoTech/MJobs/issues/278"
    assert coverage["original"]["compared"] == 1


def test_first_observation_is_not_falsely_declared_as_promotion(repo, tmp_path):
    history = ProgressHistory(repo, db_path=tmp_path / "history.sqlite3")
    capture = {
        "requirements": {"MJ-REQ-014": {"status": "PASS"}},
        "references": {"MJ-REF-001": {"status": "PASS"}},
    }
    with history._db() as db:
        db.execute(
            "INSERT INTO observations (captured_at,fingerprint,data,reason) VALUES(?,?,?,?)",
            ("2026-10-14T12:00:00Z", "finger1", json.dumps(capture), "baseline"),
        )
    assert ledger._captured_transitions(history, {}) == []


def test_capture_transition_marks_only_first_observed_time(repo, tmp_path):
    history = ProgressHistory(repo, db_path=tmp_path / "history.sqlite3")
    prior = {
        "requirements": {"MJ-REQ-277": {"status": "PARTIAL"}},
        "references": {"MJ-REF-001": {"status": "NOT_RUN"}},
    }
    current = {
        "requirements": {"MJ-REQ-277": {"status": "PASS"}},
        "references": {"MJ-REF-001": {"status": "PARTIAL"}},
    }
    with history._db() as db:
        for i, capture in enumerate([prior, current], 1):
            db.execute(
                "INSERT INTO observations (captured_at,fingerprint,data,reason) VALUES(?,?,?,?)",
                (f"2026-10-14T12:0{i}:00Z", f"finger{i}", json.dumps(capture),
                 "baseline" if i == 1 else "changed"),
            )
    events = ledger._captured_transitions(history, {"MJ-REQ-277": 278})
    assert len(events) == 2
    passed = next(event for event in events if event["requirement_id"] == "MJ-REQ-277")
    assert passed["verified_pass"] is True
    assert passed["evidence"].startswith("First observed in capture #")
    assert passed["url"].endswith("/issues/278")
    assert passed["at"].startswith("2026-10-14T12:02")


def test_github_history_records_open_merge_and_closure_without_faking_pass(monkeypatch):
    def pages(path):
        if path.startswith("pulls?"):
            return [
                {"number": 650, "title": "Safety slice", "created_at": "2026-10-13T10:00:00Z",
                 "merged_at": "2026-10-14T10:00:00Z", "closed_at": "2026-10-14T10:00:00Z"},
                {"number": 651, "title": "Unmerged", "created_at": "2026-10-14T12:00:00Z",
                 "closed_at": "2026-10-14T15:00:00Z", "merged_at": None},
            ]
        if path.startswith("issues?"):
            return [
                {"number": 278, "title": "Settings", "created_at": "2026-10-12T12:00:00Z",
                 "closed_at": "2026-10-14T10:00:00Z"},
                {"number": 650, "pull_request": {}, "created_at": "2026-10-13T10:00:00Z"},
            ]
        return [{"name": "fix/branch", "commit": {"sha": "a" * 40}}]
    monkeypatch.setattr(ledger, "_gh_pages", pages)
    events, sources = ledger._github_events()
    assert len([x for x in events if x["kind"] == "pr"]) == 4
    assert len([x for x in events if x["kind"] == "issue"]) == 2
    merged = next(x for x in events if x["id"] == "pr:merged:650")
    assert merged["status"] == "merged"
    assert not merged.get("verified_pass")
    assert sources["branches"]["heads"][0]["name"] == "fix/branch"


def test_commit_deduplicates_local_branches_and_includes_unique_clone_history(repo):
    (repo / "README.md").write_text("base")
    base = commit(repo, "first")
    run("git", "-C", repo, "branch", "feature-one")
    clones = repo / ".mjobs-recovery" / "clones" / "another"
    clones.parent.mkdir(parents=True)
    run("git", "clone", "-q", "--local", repo, clones)
    run("git", "-C", clones, "config", "user.name", "Fixture")
    run("git", "-C", clones, "config", "user.email", "fixture@example.invalid")
    (clones / "UNIQUE.md").write_text("unpublished")
    run("git", "-C", clones, "add", "UNIQUE.md")
    run("git", "-C", clones, "commit", "-q", "-m", "unique local recovery")
    events, coverage = ledger._all_git_events(repo)
    assert len(events) == 2
    assert coverage["unique_commits"] == 2
    original = next(row for row in events if row["sha"] == base)
    assert original["published_on_cached_main"] is True
    assert len(original["scopes"]) == 2
    unique = next(row for row in events if row["sha"] != base)
    assert unique["published_on_cached_main"] is False and unique["url"] is None


def test_archived_dirty_work_is_in_inventory_not_falsely_new_delivery_event(repo):
    (repo / "README.md").write_text("main")
    commit(repo, "baseline")
    active = repo / ".mjobs-recovery" / "active" / "round3"
    archived = repo / ".mjobs-recovery" / "clones" / "historic"
    for folder in [active, archived]:
        folder.parent.mkdir(parents=True, exist_ok=True)
        run("git", "clone", "-q", repo, folder)
        (folder / "new.py").write_text("pending work")
    items, events, coverage = ledger._workspace_inventory(repo)
    assert coverage["registered_and_independent"] >= 3
    assert coverage["archived_dirty_workspaces"] == 1
    assert len([e for e in events if e["kind"] == "workspace"]) == 1
    assert events[0]["workspace"] == str(active)
    assert any(row["workspace"] == str(archived) and row["state"] == "DIRTY"
               for row in items)


def test_paginated_filters_cover_all_types_without_misreporting(monkeypatch, repo, tmp_path):
    history = ProgressHistory(repo, db_path=tmp_path / "history.sqlite3")
    event1 = ledger._event("commit", "commit:abc", "2026-10-13T00:00:00Z",
                           "startup implementation", "Git history")
    event2 = ledger._event("acceptance", "matrix:123:MJ-REQ-014",
                           "2026-10-14T00:00:00Z", "MJ-REQ-014: PARTIAL -> PASS",
                           "Git main", requirement_id="MJ-REQ-014", verified_pass=True)
    store = ledger.DeliveryLedger(repo, history)
    calls = []
    def fake():
        calls.append(1)
        return {"events": [event2, event1], "inventory": [],
                "coverage": {}, "observed_at": "2026-10-14T13:00:00Z", "note": "sample"}
    monkeypatch.setattr(store, "_read", fake)
    assert store.query(limit=1)["events"][0]["id"] == event2["id"]
    assert store.query(offset=1, limit=1)["events"][0]["id"] == event1["id"]
    assert store.query(kind="pass")["total_matching"] == 1
    assert store.query(kind="commit", search="startup")["total_matching"] == 1
    assert len(calls) == 1


@pytest.mark.parametrize("kwargs", [
    {"kind": "unauthorized"}, {"limit": 151}, {"offset": -1},
    {"search": "x" * 121},
])
def test_invalid_query_fails_before_read(monkeypatch, repo, tmp_path, kwargs):
    history = ProgressHistory(repo, db_path=tmp_path / "history.sqlite3")
    store = ledger.DeliveryLedger(repo, history)
    monkeypatch.setattr(store, "_read", Mock(side_effect=AssertionError("source touched")))
    with pytest.raises(ValueError):
        store.query(**kwargs)


def test_api_route_is_readonly_and_enforces_bounds(monkeypatch, ledger_api_app):
    monkeypatch.setattr(
        ledger.DeliveryLedger, "_read",
        lambda self: {"events": [ledger._event(
            "commit", "commit:abc", "2026-10-14T12:00:00Z",
            "task", "Git history")], "inventory": [], "coverage": {},
            "observed_at": "2026-10-14T13:00:00Z", "note": "fixture"},
    )
    app = ledger_api_app()
    with TestClient(app) as client:
        assert client.get("/api/feature-studio/health").status_code == 404
        assert client.get("/static/feature-studio.html").status_code == 404
        response = client.get("/api/delivery-ledger?limit=1")
        assert response.status_code == 200
        assert response.json()["events"][0]["kind"] == "commit"
        assert client.get("/api/delivery-ledger?kind=invalid").status_code == 422
        assert client.get("/api/delivery-ledger?limit=151").status_code == 422


def test_capture_failure_does_not_expose_exception_text_in_ledger_api(monkeypatch, ledger_api_app):

    secret_marker = "synthetic-private-diagnostic-marker"
    monkeypatch.setattr(ledger, "_issue_seeds", lambda _root: {})
    monkeypatch.setattr(ledger, "_all_git_events", lambda _root: ([], {}))
    monkeypatch.setattr(ledger, "_matrix_events", lambda _root, _seeds: ([], {}))
    monkeypatch.setattr(ledger, "_workspace_inventory", lambda _root: ([], [], {}))
    monkeypatch.setattr(ledger, "_github_events", lambda: ([], {}))
    monkeypatch.setattr(ledger, "_remote_branch_events", lambda _heads: ([], {}))

    def failed_capture(_history, _seeds):
        raise OSError(secret_marker)

    monkeypatch.setattr(ledger, "_captured_transitions", failed_capture)
    app = ledger_api_app()
    with TestClient(app) as client:
        response = client.get("/api/delivery-ledger?refresh=true")
    assert response.status_code == 200
    assert response.json()["coverage"]["captures"]["available"] is False
    assert secret_marker not in response.text


def test_capture_history_read_failure_recovers_on_refresh(monkeypatch, ledger_api_app):
    monkeypatch.setattr(ledger, "_issue_seeds", lambda _root: {})
    monkeypatch.setattr(ledger, "_all_git_events", lambda _root: ([], {}))
    monkeypatch.setattr(ledger, "_matrix_events", lambda _root, _seeds: ([], {}))
    monkeypatch.setattr(ledger, "_workspace_inventory", lambda _root: ([], [], {}))
    monkeypatch.setattr(ledger, "_github_events", lambda: ([], {}))
    monkeypatch.setattr(ledger, "_remote_branch_events", lambda _heads: ([], {}))
    app = ledger_api_app()
    history = app.state.progress_history
    with history._db() as db:
        for index, status in enumerate(("PARTIAL", "PASS"), 1):
            payload = {"requirements": {"MJ-REQ-014": {"status": status}}}
            db.execute(
                "INSERT INTO observations (captured_at,fingerprint,data,reason) VALUES(?,?,?,?)",
                (f"2026-10-14T12:0{index}:00Z", f"synthetic-{index}", json.dumps(payload),
                 "baseline" if index == 1 else "changed"),
            )

    marker = "synthetic-capture-read-error"
    with TestClient(app) as client:
        with monkeypatch.context() as failing:
            failing.setattr(history, "_db", Mock(side_effect=OSError(marker)))
            failed = client.get("/api/delivery-ledger?refresh=true")
        assert failed.status_code == 200
        assert failed.json()["coverage"]["captures"] == {
            "available": False, "reason": "Capture history unavailable",
        }
        assert marker not in failed.text
        recovered = client.get("/api/delivery-ledger?refresh=true")

    assert recovered.status_code == 200
    assert recovered.json()["coverage"]["captures"] == {"available": True}
    assert any(event["kind"] == "capture" and event["requirement_id"] == "MJ-REQ-014"
               and event["verified_pass"] is True for event in recovered.json()["events"])


def test_remote_git_branch_commits_are_read_without_local_fetch(monkeypatch):
    calls = []
    remote_sha = "b" * 40
    def fake_run(command, *, timeout=25):
        calls.append(command)
        assert command[:2] == ["gh", "api"]
        assert "compare/main..." in command[-1]
        return json.dumps({
            "ahead_by": 1,
            "commits": [{
                "sha": remote_sha,
                "commit": {
                    "message": "Implement MJ-REQ-014",
                    "author": {"name": "Codex", "date": "2026-10-14T20:00:00Z"},
                    "committer": {"date": "2026-10-14T20:00:00Z"},
                },
            }],
        })
    monkeypatch.setattr(ledger, "_run", fake_run)
    events, coverage = ledger._remote_branch_events([
        {"name": "fix/feature-startup", "sha": remote_sha},
    ])
    assert coverage["inspected"] == 1
    assert coverage["additional_commit_rows"] == 1
    assert coverage["branch_head_events"] == 1
    assert not coverage["truncated"]
    commit_row = next(e for e in events if e["kind"] == "commit")
    assert commit_row["sha"] == remote_sha
    assert "MJ-REQ-014" in commit_row["requirement_ids"]
    assert commit_row["scopes"] == ["GitHub branch: fix/feature-startup"]
    branch_row = next(e for e in events if e["kind"] == "branch")
    assert branch_row["branch"] == "fix/feature-startup"
    assert len(calls) == 1


def test_remote_branch_comparison_failures_surface_as_partial_coverage(monkeypatch):
    def blocked(*args, **kwargs):
        raise RuntimeError("synthetic inaccessible branch")
    monkeypatch.setattr(ledger, "_run", blocked)
    events, coverage = ledger._remote_branch_events([
        {"name": "fix/inaccessible", "sha": "a" * 40},
        {"name": "bad..path", "sha": "b" * 40},
    ])
    assert events == []
    assert coverage["inspected"] == 2
    assert coverage["truncated"] is True
    assert len(coverage["errors"]) == 2


def test_remote_branch_api_does_not_return_unverified_pass_state(monkeypatch):
    monkeypatch.setattr(ledger, "_run", lambda *args, **kwargs: json.dumps({
        "ahead_by": 200,
        "commits": [{
            "sha": "f" * 40,
            "commit": {"message": "Fix MJ-REQ-277",
                       "committer": {"date": "2026-10-14T11:00:00Z"}},
        }],
    }))
    events, coverage = ledger._remote_branch_events([
        {"name": "feat/pending", "sha": "f" * 40},
    ])
    assert coverage["truncated"] is True
    assert not any(e.get("verified_pass") for e in events)
    assert coverage["errors"][0]["ahead_by"] == 200


def test_branch_kind_is_valid_pagination_filter(monkeypatch, repo, tmp_path):
    history = ProgressHistory(repo, db_path=tmp_path / "history.sqlite3")
    store = ledger.DeliveryLedger(repo, history)
    row = ledger._event(
        "branch", "branch-head:feature", "2026-10-14T18:00:00Z",
        "Branch HEAD", "GitHub branch head",
    )
    monkeypatch.setattr(store, "_read", lambda: {
        "events": [row], "inventory": [], "coverage": {},
        "observed_at": "2026-10-14T18:00:00Z", "note": "",
    })
    assert store.query(kind="branch")["total_matching"] == 1

def test_search_finds_branch_scopes_and_issue_number(monkeypatch, repo, tmp_path):
    history = ProgressHistory(repo, db_path=tmp_path / "history.sqlite3")
    store = ledger.DeliveryLedger(repo, history)
    now = "2026-10-14T19:00:00Z"
    commit = ledger._event(
        "commit", "commit:branch-sha", now, "Routine work", "Git history",
        scopes=["GitHub branch: feat/matching-special"], sha="f" * 40,
    )
    pr = ledger._event(
        "pr", "pr:merged:655", now, "Merged implementation", "GitHub pull requests",
        number=655,
    )
    head = ledger._event(
        "branch", "branch-head:feat/matching-special", now,
        "GitHub branch HEAD", "GitHub branch head",
        branch="feat/matching-special",
    )
    monkeypatch.setattr(store, "_read", lambda: {
        "events": [commit, pr, head], "inventory": [], "coverage": {},
        "observed_at": now, "note": "",
    })
    assert store.query(kind="commit", search="matching-special")["total_matching"] == 1
    assert store.query(kind="branch", search="matching-special")["total_matching"] == 1
    assert store.query(kind="pr", search="655")["total_matching"] == 1
