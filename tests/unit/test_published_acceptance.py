"""Published acceptance follows remote main even with a stale, dirty checkout."""
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

from tools.agent_dashboard.mission_control import MissionControl
from tools.agent_dashboard.progress_history import ProgressHistory
from tools.agent_dashboard.published_acceptance import (
    EVIDENCE_PATHS, PublishedAcceptance, VERIFIED_REF,
)


ROOT = Path(__file__).resolve().parents[2]


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def test_refresh_tracks_published_evidence_and_preserves_last_good_view(tmp_path, monkeypatch):
    origin = tmp_path / "remote"
    origin.mkdir()
    git(origin, "init", "-b", "main")
    git(origin, "config", "user.name", "Mission Test")
    git(origin, "config", "user.email", "mission-test@example.invalid")
    for name in EVIDENCE_PATHS:
        source = ROOT / name
        target = origin / name
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    git(origin, "add", ".")
    git(origin, "commit", "-m", "Initial published evidence")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", str(origin), str(checkout))
    local_head = git(checkout, "rev-parse", "HEAD")
    matrix_path = "planning/CAPABILITY_MATRIX.json"
    dirty_matrix = checkout / matrix_path
    dirty_matrix.write_bytes(b"uncommitted invalid evidence")
    initial_git_status = git(checkout, "status", "--porcelain")
    monkeypatch.setenv("MJOBS_CAMPAIGN_ROOT", str(tmp_path / "stale-override"))

    mission = MissionControl(SimpleNamespace(root=checkout, bus=tmp_path))
    history = ProgressHistory(checkout, db_path=tmp_path / "history.sqlite3")
    tracker = PublishedAcceptance(mission, history, str(origin))
    tracker.refresh()
    initial = tracker.view.evidence
    assert tracker.view.status == "current"
    assert initial.revision == local_head

    matrix = origin / matrix_path
    data = json.loads(matrix.read_text(encoding="utf-8"))
    requirement = next(item for item in data["requirements"] if item["result"] == "NOT_RUN")
    requirement["result"] = "PASS"
    matrix.write_text(json.dumps(data), encoding="utf-8")
    git(origin, "commit", "-am", "Record verified acceptance on main")
    new_head = git(origin, "rev-parse", "HEAD")
    tracker.refresh()
    current = tracker.view.evidence
    assert tracker.view.status == "current"
    assert current.revision == new_head
    assert current.progress["checkpoint"]["scope"] == "local_checkout"
    assert current.progress["checkpoint"]["checkout_head_sha"] == local_head
    assert current.progress["checkpoint"]["current"] is False
    assert current.progress["evidence_checkpoint"]["scope"] == "published_main"
    assert current.progress["evidence_checkpoint"]["revision"] == new_head
    assert current.progress["original"]["pass"] == initial.progress["original"]["pass"] + 1
    assert current.campaigns["overview"]["original"] == current.capture["original"]
    assert current.campaigns["campaigns"][0]["source_kind"] == "published_main"
    assert current.campaigns["campaigns"][0]["source_revision"] == new_head
    assert len(history.timeline()["points"]) == 2
    assert git(checkout, "rev-parse", VERIFIED_REF) == new_head

    matrix.write_text("{}", encoding="utf-8")
    git(origin, "commit", "-am", "Invalid evidence must not replace the validated view")
    tracker.refresh()
    assert tracker.view.status == "stale"
    assert tracker.view.evidence is current
    assert git(checkout, "rev-parse", VERIFIED_REF) == new_head
    offline = PublishedAcceptance(mission, history, str(tmp_path / "missing"))
    offline.refresh()
    assert offline.view.status == "stale"
    assert offline.view.evidence.revision == new_head
    assert offline.view.confirmed_at is None
    assert len(history.timeline()["points"]) == 2
    assert git(checkout, "rev-parse", "HEAD") == local_head
    assert git(checkout, "rev-parse", "refs/remotes/origin/main") == local_head
    assert git(checkout, "status", "--porcelain") == initial_git_status
    assert dirty_matrix.read_bytes() == b"uncommitted invalid evidence"


def test_published_capture_revalidates_sources_and_preserves_local_checkpoint(tmp_path):
    import pytest
    from tools.agent_dashboard.progress_history import current_capture

    root = tmp_path / "evidence"
    for name in EVIDENCE_PATHS:
        source, target = ROOT / name, root / name
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    history = ProgressHistory(root, db_path=tmp_path / "observations.sqlite3")
    revision = "a" * 40
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    local = history.observe()
    published = history.observe(evidence_root=root, published_revision=revision)
    assert published["created"] and published["snapshot_id"] != local["snapshot_id"]
    point = history.detail(published["snapshot_id"])
    assert point["data"]["source"] == "PUBLISHED_CANONICAL_MATRICES"
    assert point["data"]["source_revision"] == revision
    assert point["data"]["original"] == current_capture(root)["original"]
    assert all(p.read_bytes() == value for p, value in before.items())
    with pytest.raises(ValueError):
        history.observe(published_revision=revision)
    with pytest.raises(ValueError):
        history.observe(evidence_root=root, published_revision="not-a-revision")
    (root / "planning/CAPABILITY_MATRIX.json").write_text("{}", encoding="utf-8")
    with pytest.raises((ValueError, KeyError)):
        history.observe(evidence_root=root, published_revision=revision)
    assert len(history.timeline()["points"]) == 2


def test_published_campaign_keeps_revision_and_digest_binding(tmp_path):
    import hashlib
    from tools.agent_dashboard.campaign_progress import campaign_progress
    from tests.unit.test_campaign_progress import ledger

    root = tmp_path / "published"
    from tools.agent_dashboard.published_acceptance import REQUIRED_PATHS
    for name in REQUIRED_PATHS:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    path = root / "planning/acceptance/MJ-REQ-292.json"
    path.parent.mkdir(parents=True)
    value = ledger()
    value["source_revision"] = "1" * 40
    path.write_text(json.dumps(value), encoding="utf-8")
    handoff = root / "planning/agent_handoffs/MJ-REQ-292.json"
    handoff.parent.mkdir(parents=True)
    data = {"task": "MJ-REQ-292", "head_sha": "f" * 40,
            "acceptance_ledger_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    handoff.write_text(json.dumps(data), encoding="utf-8")
    result = campaign_progress(root, published_revision="2" * 40)
    campaign = result["campaigns"][0]
    assert campaign["source_kind"] == "published_main"
    assert campaign["source_revision"] == "2" * 40
    assert campaign["evidence_revision"] == "1" * 40
    assert campaign["scoreboard_percentages"] == {
        "verified_pass": 0.0, "PARTIAL": 0.0, "NOT_RUN": 100.0, "FAIL": 0.0, "BLOCKED": 0.0,
    }
    assert campaign["ledger_hash_match"] is True
    assert len([b for b in campaign["blockers"] if "revision differs" in b]) == 2
    data["acceptance_ledger_sha256"] = "0" * 64
    handoff.write_text(json.dumps(data), encoding="utf-8")
    failed = campaign_progress(root, published_revision="2" * 40)
    assert failed["available"] is False and failed["campaigns"] == []


def test_published_routes_retain_token_origin_and_current_evidence_gates(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from tools.agent_dashboard import server
    from tools.agent_dashboard.published_acceptance import Publication, PublishedEvidence

    captures = []
    tracker = SimpleNamespace(view=Publication(), capture=lambda **kwargs: captures.append(kwargs) or {"snapshot_id": 7})
    supervisor = SimpleNamespace(root=tmp_path, bus=tmp_path, mission_instance=True,
                                 _cached_telemetry=lambda _key, _ttl, callback: callback())
    monkeypatch.setattr(server, "AgentSupervisor", lambda *_args, **_kwargs: supervisor)
    monkeypatch.setattr(server, "published_origin", lambda _root: "synthetic-origin")
    monkeypatch.setattr(server, "PublishedAcceptance", lambda *_args: tracker)
    monkeypatch.setattr(server, "read_orchestrator_profile", lambda: {"state": "not_linked"})
    app = server.create_app(tmp_path, mission_instance=True, progress_history_db=tmp_path / "routes.sqlite3")
    # No lifespan is entered: this route test never starts a refresh thread or contacts a remote.
    client = TestClient(app)
    try:
        assert client.get("/api/progress").json()["available"] is False
        assert client.get("/api/progress/campaigns").json()["campaigns"] == []
        assert client.get("/api/orchestrator-profile").json() == {"state": "not_linked"}
        headers = {"X-MJobs-Launch-Token": app.state.mission_control.token}
        assert client.post("/api/progress/history/capture").status_code == 403
        assert client.post("/api/progress/history/capture", headers=headers).status_code == 503
        assert client.post("/api/progress/history/capture", headers={**headers, "Origin": "https://foreign.invalid"}).status_code == 403
        evidence = PublishedEvidence("b" * 40, {"available": True, "source": "fixture"},
                                     {"available": True, "campaigns": []}, {})
        tracker.view = Publication("current", "checked", "confirmed", evidence, {"snapshot_id": 6})
        response = client.get("/api/progress").json()
        assert response["publication"]["revision"] == "b" * 40
        assert response["history_capture"]["snapshot_id"] == 6
        assert client.post("/api/progress/history/capture", headers=headers).json() == {"snapshot_id": 7}
        assert captures == [{"force": True}]
        tracker.view = Publication("stale", evidence=evidence)
        assert client.post("/api/progress/history/capture", headers=headers).status_code == 503
        assert captures == [{"force": True}]
    finally:
        client.close()


def test_unchanged_acceptance_at_new_published_revision_keeps_exact_source_identity(tmp_path):
    from tools.agent_dashboard.published_acceptance import REQUIRED_PATHS

    root = tmp_path / "source"
    for name in REQUIRED_PATHS:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    history = ProgressHistory(root, db_path=tmp_path / "history.sqlite3")
    first = history.observe(evidence_root=root, published_revision="a" * 40)
    second = history.observe(evidence_root=root, published_revision="b" * 40)
    same = history.observe(evidence_root=root, published_revision="b" * 40)
    assert first["snapshot_id"] != second["snapshot_id"] and second["created"]
    assert same["snapshot_id"] == second["snapshot_id"] and not same["created"]
    one, two = history.detail(first["snapshot_id"]), history.detail(second["snapshot_id"])
    assert one["data"]["original"] == two["data"]["original"]
    assert one["data"]["source_revision"] == "a" * 40
    assert two["data"]["source_revision"] == "b" * 40
    assert history.difference(first["snapshot_id"], second["snapshot_id"])["delta"]["changed_count"] == 0
