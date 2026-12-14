"""Canonical acceptance history records: immutable snapshots and truthful signed deltas."""
from __future__ import annotations
import copy
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from tools.agent_dashboard.progress_history import ProgressHistory, current_capture, compare, state_fingerprint

ROOT=Path(__file__).resolve().parents[2]

def test_history_capture_source_and_totals():
    data=current_capture(ROOT)
    assert data["original"]["total"]==366
    assert data["reference"]["total"]==59
    assert len(data["requirements"])==366
    assert len(data["references"])==59
    assert sum(data["original"][k] for k in ("pass","partial","not_run"))==366

def test_append_only_dedupe_manual_and_signed_changes(tmp_path):
    root=tmp_path/"workspace"
    root.mkdir()
    data=current_capture(ROOT)
    db=ProgressHistory(root,db_path=tmp_path/"history.db")
    revised=copy.deepcopy(data)
    names=sorted(revised["requirements"])
    first=next(k for k in names if revised["requirements"][k]["status"]=="NOT_RUN")
    revised["requirements"][first]["status"]="PASS"
    area=revised["requirements"][first]["area"]
    pri=revised["requirements"][first]["priority"]
    for group,label in [("areas",area),("priorities",pri)]:
        revised[group][label]["pass"]+=1
        revised[group][label]["not_run"]-=1
    revised["original"]["pass"]+=1
    revised["original"]["not_run"]-=1
    with patch("tools.agent_dashboard.progress_history.current_capture",side_effect=[data,data,revised,revised,data]):
        a=db.observe()
        same=db.observe()
        b=db.observe()
        manual=db.observe(force=True)
        regress=db.observe()
    assert a["created"] and not same["created"]
    assert b["created"] and manual["reason"]=="manual"
    assert regress["created"]
    points=db.timeline()["points"]
    assert [x["id"] for x in points]==[a["snapshot_id"],b["snapshot_id"],manual["snapshot_id"],regress["snapshot_id"]]
    forward=db.difference(a["snapshot_id"],b["snapshot_id"])["delta"]
    assert forward["original_pass"]==1
    assert forward["areas"][area]["pass"]==1
    assert forward["transitions"]["requirements"][0]["id"]==first
    backward=db.difference(b["snapshot_id"],regress["snapshot_id"])["delta"]
    assert backward["original_pass"]==-1
    assert backward["transitions"]["requirements"][0]["after"]=="NOT_RUN"
    assert db.detail(manual["snapshot_id"])["reason"]=="manual"

def test_history_different_roots_do_not_share_db(tmp_path):
    a=ProgressHistory(tmp_path/"one")
    b=ProgressHistory(tmp_path/"two")
    assert a.db_path != b.db_path

def test_history_does_not_mutate_source_matrices(tmp_path):
    fake=tmp_path/"project"
    (fake/"planning").mkdir(parents=True)
    for name in ["CAPABILITY_MATRIX.json","REFERENCE_GAP_MATRIX.json","IMPLEMENTATION_STATE.json","ISSUE_SEED.jsonl"]:
        shutil.copyfile(ROOT/"planning"/name,fake/"planning"/name)
    before={p.name:p.read_bytes() for p in (fake/"planning").iterdir()}
    db=ProgressHistory(fake,db_path=tmp_path/"isolated.db")
    db.observe()
    db.observe()
    assert all(p.read_bytes()==before[p.name] for p in (fake/"planning").iterdir())

def test_missing_history_id_and_rejected_limit(tmp_path):
    h=ProgressHistory(ROOT,tmp_path/"history.db")
    with pytest.raises(KeyError):
        h.detail(12345)
    with pytest.raises(ValueError):
        h.timeline(limit=0)

@pytest.fixture
def published_history_app(tmp_path, monkeypatch):
    """Real capture/storage, with an owned publication and no refresh thread."""
    from tools.agent_dashboard import server
    from tools.agent_dashboard.published_acceptance import (
        Publication, PublishedAcceptance, PublishedEvidence, REQUIRED_PATHS,
    )

    root = tmp_path / "workspace"
    root.mkdir()
    evidence_root = tmp_path / "published-evidence"
    for name in REQUIRED_PATHS:
        target = evidence_root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    original_inputs = {
        name: (evidence_root / name).read_bytes() for name in REQUIRED_PATHS
    }
    revision = "a" * 40
    expected = current_capture(evidence_root)
    expected.update(source="PUBLISHED_CANONICAL_MATRICES", source_revision=revision)
    evidence = PublishedEvidence(
        revision,
        {"available": True, "original": expected["original"],
         "reference": expected["reference"]},
        {"available": True, "campaigns": []},
        expected,
    )
    trackers = []
    input_revisions = []

    class OwnedPublication(PublishedAcceptance):
        def __init__(self, mission, history, origin):
            super().__init__(mission, history, origin)
            self.view = Publication("current", "checked", "confirmed", evidence)
            trackers.append(self)

        @contextmanager
        def _inputs(self, requested_revision):
            assert requested_revision == revision
            input_revisions.append(requested_revision)
            yield evidence_root

        def _git(self, *_args, **_kwargs):
            raise AssertionError("History route fixture must not execute Git")

        def refresh(self):
            raise AssertionError("History route fixture must not start publication refresh")

    supervisor = SimpleNamespace(root=root, bus=tmp_path, mission_instance=True)
    monkeypatch.setattr(server, "AgentSupervisor", lambda *_args, **_kwargs: supervisor)
    monkeypatch.setattr(server, "published_origin", lambda _root: "owned-test-publication")
    monkeypatch.setattr(server, "PublishedAcceptance", OwnedPublication)
    app = server.create_app(
        root, mission_instance=True, progress_history_db=tmp_path / "route.db",
        acceptance_history_db=tmp_path / "acceptance.db",
    )
    assert len(trackers) == 1
    # Route tests do not enter lifespan: the published state is explicit and no
    # asynchronous Git refresh or automatic history observation is started.
    client = TestClient(app)
    try:
        yield SimpleNamespace(client=client, app=app, tracker=trackers[0],
                              expected=expected, input_revisions=input_revisions)
    finally:
        client.close()
        assert all((evidence_root / name).read_bytes() == raw
                   for name, raw in original_inputs.items())
        assert not (root / ".git").exists()


def test_progress_history_api_routes_and_token(published_history_app):
    fixture = published_history_app
    client, app = fixture.client, fixture.app
    token = app.state.mission_control.token
    headers = {"X-MJobs-Launch-Token": token}
    assert client.post("/api/progress/history/capture").status_code == 403
    assert client.post("/api/progress/history/capture", headers={
        **headers, "Origin": "https://foreign.invalid",
    }).status_code == 403
    assert client.get("/api/progress/history").json()["points"] == []
    assert fixture.input_revisions == []

    progress = client.get("/api/progress").json()
    assert progress["publication"]["status"] == "current"
    assert progress["publication"]["revision"] == fixture.expected["source_revision"]
    assert progress["original"] == fixture.expected["original"]
    assert client.get("/api/progress/history").json()["points"] == []

    capture = client.post("/api/progress/history/capture", headers=headers)
    assert capture.status_code == 200, capture.text
    receipt = capture.json()
    assert receipt["created"] is True and receipt["reason"] == "manual"
    sid = receipt["snapshot_id"]
    timeline = client.get("/api/progress/history")
    assert timeline.status_code == 200
    assert [point["id"] for point in timeline.json()["points"]] == [sid]
    detail = client.get(f"/api/progress/history/{sid}")
    assert detail.status_code == 200
    assert detail.json()["reason"] == "manual"
    assert detail.json()["data"] == fixture.expected
    assert fixture.input_revisions == [fixture.expected["source_revision"]]
    assert client.get("/api/progress/history/12345678").status_code == 404
    assert client.get("/api/progress/history?limit=0").status_code == 422


@pytest.mark.parametrize("status", ["checking", "unavailable", "stale"])
def test_progress_history_capture_requires_current_publication(published_history_app, status):
    from tools.agent_dashboard.published_acceptance import Publication

    fixture = published_history_app
    evidence = fixture.tracker.view.evidence if status == "stale" else None
    fixture.tracker.view = Publication(status, evidence=evidence)
    client = fixture.client
    headers = {"X-MJobs-Launch-Token": fixture.app.state.mission_control.token}
    progress = client.get("/api/progress").json()
    assert progress["publication"]["status"] == status
    assert progress["available"] is (status == "stale")
    response = client.post("/api/progress/history/capture", headers=headers)
    assert response.status_code == 503
    assert response.json()["detail"] == "No current published acceptance evidence to capture"
    assert client.get("/api/progress/history").json()["points"] == []
    assert fixture.input_revisions == []
