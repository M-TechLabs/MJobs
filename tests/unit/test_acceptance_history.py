"""Acceptance history: durable evidence, truthful diffs, manual provenance and isolation."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from tools.agent_dashboard.acceptance_history import (
    AcceptanceHistory, build_canonical, comparison,
)


def make_project(tmp_path: Path):
    root=tmp_path/"MJobs"
    plan=root/"planning"
    plan.mkdir(parents=True)
    matrix={
        "requirements":[
            {"requirement_id":"MJ-REQ-001","result":"PASS"},
            {"requirement_id":"MJ-REQ-002","result":"PARTIAL"},
            {"requirement_id":"MJ-REQ-003","result":"NOT_RUN"},
            {"requirement_id":"MJ-REQ-004","result":"PASS"},
        ]
    }
    gaps={"canonical_ids":["MJ-REF-001","MJ-REF-002"],
          "result_by_id":{"MJ-REF-001":{"result":"PASS"},"MJ-REF-002":{"result":"NOT_RUN"}},
          "commercial_features":{"MJ-REF-002":{"title":"Safe AI provider fallback"}}}
    (plan/"CAPABILITY_MATRIX.json").write_text(json.dumps(matrix),encoding="utf-8")
    (plan/"REFERENCE_GAP_MATRIX.json").write_text(json.dumps(gaps),encoding="utf-8")
    return root,matrix,gaps


def fake_progress():
    return {
        "available":True,"observed_at":"2026-10-13T18:00:00Z",
        "original":{"pass":2,"partial":1,"not_run":1,"total":4,"accepted_percent":50},
        "reference":{"pass":1,"partial":0,"not_run":1,"total":2,"accepted_percent":50},
        "areas":[
            {"name":"matching_ai","pass":1,"partial":1,"not_run":0,"total":2,"accepted_percent":50},
            {"name":"test_harness","pass":1,"partial":0,"not_run":1,"total":2,"accepted_percent":50}
        ],
        "priorities":[
            {"name":"P0","pass":1,"partial":1,"not_run":0,"total":2,"accepted_percent":50},
            {"name":"P1","pass":1,"partial":0,"not_run":1,"total":2,"accepted_percent":50}
        ],
        "release_readiness":"UNKNOWN",
        "milestone":"TEST-001","original_as_of":"2026-10-13T17:58:00Z",
        "reference_as_of":"2026-10-12T18:00:00Z",
        "git":{"checkout_head_sha":"a"*40,"github_main_sha":"a"*40},
    }


def test_auto_capture_is_durable_and_deduplicated(tmp_path):
    root,_,_=make_project(tmp_path)
    db=tmp_path/"test-acceptance.sqlite3"
    store=AcceptanceHistory(root,db)
    value=fake_progress()
    first=store.observe(value)
    assert store.observe(value)==first
    assert AcceptanceHistory(root,db).get(first)["requirements"]["MJ-REQ-001"]=="PASS"
    assert store.list()["total"]==1
    assert store.get(first)["reference_titles"]["MJ-REF-002"]=="Safe AI provider fallback"
    assert db.is_file()
    assert not (root/"outputs").exists()


def test_same_aggregate_but_different_requirements_is_new_capture(tmp_path):
    root,matrix,_=make_project(tmp_path)
    store=AcceptanceHistory(root,tmp_path/"states.db")
    first=store.observe(fake_progress())
    matrix["requirements"][0]["result"]="NOT_RUN"
    matrix["requirements"][2]["result"]="PASS"
    (root/"planning"/"CAPABILITY_MATRIX.json").write_text(json.dumps(matrix),encoding="utf-8")
    second=store.observe(fake_progress())
    assert second!=first
    diff=comparison(store.get(first),store.get(second))
    assert diff["original"]["delta_pass"]==0
    assert diff["transitions_available"]
    assert [x["id"] for x in diff["status_transitions"]]==["MJ-REQ-001","MJ-REQ-003"]
    assert store.list()["total"]==2


def test_regression_reports_negative_acceptance(tmp_path):
    root,matrix,_=make_project(tmp_path)
    store=AcceptanceHistory(root,tmp_path/"states.db")
    first=store.observe(fake_progress())
    matrix["requirements"][3]["result"]="PARTIAL"
    (root/"planning"/"CAPABILITY_MATRIX.json").write_text(json.dumps(matrix),encoding="utf-8")
    new=fake_progress()
    new["original"].update({"pass":1,"partial":2,"accepted_percent":25})
    new["areas"][1].update({"pass":0,"partial":1,"accepted_percent":0})
    new["priorities"][1].update({"pass":0,"partial":1,"accepted_percent":0})
    second=store.observe(new)
    diff=comparison(store.get(first),store.get(second))
    assert diff["original"]["delta_pass"]==-1
    assert diff["original"]["delta_percent_points"]==-25
    assert next(x for x in diff["areas"] if x["name"]=="test_harness")["delta_pass"]==-1


def test_rejects_mixed_or_invalid_canonical_snapshots(tmp_path):
    root,_,_=make_project(tmp_path)
    mismatched=fake_progress()
    mismatched["original"]["pass"]=3
    with pytest.raises(ValueError,match="matrices changed"):
        build_canonical(root,mismatched)
    bad=fake_progress()
    bad["areas"][1]["name"]="matching_ai"
    with pytest.raises(ValueError,match="duplicated"):
        build_canonical(root,bad)


def test_manual_screenshot_is_attributed_and_lacks_fake_per_id_status(tmp_path):
    root,_,_=make_project(tmp_path)
    store=AcceptanceHistory(root,tmp_path/"states.db")
    screenshot={
        "provenance":"user_screenshot",
        "observed_at":"2026-10-12T15:49:31-05:00",
        "provenance_note":"From user-supplied dashboard image, not proof of acceptance.",
        "original":{"pass":1,"total":4,"partial":None,"not_run":None},
        "reference":{"pass":0,"total":2,"partial":None,"not_run":None},
        "areas":[{"name":"matching_ai","pass":1,"total":2,"partial":None,"not_run":None},
                 {"name":"test_harness","pass":0,"total":2,"partial":None,"not_run":None}],
        "priorities":[{"name":"P0","pass":1,"total":2,"partial":None,"not_run":None},
                      {"name":"P1","pass":0,"total":2,"partial":None,"not_run":None}],
    }
    manual_id=store.import_screenshot(screenshot)
    assert manual_id==store.import_screenshot(screenshot)
    historical=store.get(manual_id)
    assert historical["provenance"]=="user_screenshot"
    assert historical["requirements"]=={}
    assert historical["reference_statuses"]=={}
    now=store.observe(fake_progress())
    difference=comparison(historical,store.get(now))
    assert difference["original"]["delta_pass"]==1
    assert not difference["transitions_available"]


def test_manual_screenshot_must_reconcile_counts(tmp_path):
    root,_,_=make_project(tmp_path)
    bad={
        "provenance":"user_screenshot","observed_at":"2026-10-12T15:49:31-05:00",
        "original":{"pass":2,"total":4},"reference":{"pass":1,"total":2},
        "areas":[{"name":"matching_ai","pass":0,"total":4}],
        "priorities":[{"name":"P0","pass":2,"total":4}]
    }
    with pytest.raises(ValueError,match="area counts"):
        AcceptanceHistory(root,tmp_path/"db.sqlite3").import_screenshot(bad)


def test_parallel_observers_do_not_duplicate_or_corrupt_db(tmp_path):
    root,_,_=make_project(tmp_path)
    store=AcceptanceHistory(root,tmp_path/"parallel.db")
    with ThreadPoolExecutor(max_workers=5) as pool:
        results=list(pool.map(lambda _:store.observe(fake_progress()),range(18)))
    assert len(set(results))==1
    assert store.list()["total"]==1
    with sqlite3.connect(store.db_path) as db:
        assert db.execute("PRAGMA quick_check").fetchone()[0]=="ok"


def test_list_sorted_and_bounded(tmp_path):
    root,_,_=make_project(tmp_path)
    store=AcceptanceHistory(root,tmp_path/"bounded.db")
    first=store.observe(fake_progress())
    assert [x["id"] for x in store.list(limit=1)["captures"]]==[first]
    with pytest.raises(ValueError):
        store.list(limit=0)
    with pytest.raises(ValueError):
        store.get(-4)


def test_explicit_checkpoint_captures_zero_change_run(tmp_path):
    root,_,_=make_project(tmp_path)
    store=AcceptanceHistory(root,tmp_path/"manual-checkpoint.db")
    first=store.observe(fake_progress())
    second=store.observe(fake_progress(),force=True)
    assert first!=second
    saved=store.get(second)
    assert saved["capture_kind"]=="manual"
    assert saved["provenance"]=="canonical_local"
    assert saved["requirements"]["MJ-REQ-001"]=="PASS"
    assert store.observe(fake_progress())==first
    assert store.list()["total"]==2
    delta=comparison(store.get(first),saved)
    assert delta["original"]["delta_pass"]==0
    assert delta["reference"]["delta_pass"]==0


def test_archive_reads_do_not_create_files_and_default_roots_are_isolated(tmp_path, monkeypatch):
    from tools.agent_dashboard import acceptance_history

    monkeypatch.delenv("MJOBS_ACCEPTANCE_HISTORY_DB", raising=False)
    monkeypatch.setattr(acceptance_history, "DEFAULT_DB", tmp_path / "cache/default.sqlite3")
    first = AcceptanceHistory(tmp_path / "one")
    second = AcceptanceHistory(tmp_path / "two")
    assert first.db_path != second.db_path
    assert first.list()["captures"] == [] and first.get(1) is None
    assert not (tmp_path / "cache").exists()


def test_archive_rejects_reference_identity_substitution_with_same_counts(tmp_path):
    root, _, gaps = make_project(tmp_path)
    gaps["result_by_id"]["FOREIGN-REF"] = gaps["result_by_id"].pop("MJ-REF-002")
    (root / "planning/REFERENCE_GAP_MATRIX.json").write_text(json.dumps(gaps), encoding="utf-8")
    with pytest.raises(ValueError, match="canonical requirement IDs"):
        build_canonical(root, fake_progress())


def test_current_history_adapter_separates_imports_and_uses_exact_canonical_capture(tmp_path, monkeypatch):
    import shutil
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from tools.agent_dashboard import server
    from tools.agent_dashboard.progress_history import current_capture
    from tools.agent_dashboard.published_acceptance import REQUIRED_PATHS

    root = tmp_path / "current"
    source = Path(__file__).resolve().parents[2]
    for name in REQUIRED_PATHS:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target)
    current = current_capture(root)
    live = {"available": True, "observed_at": "2026-12-08T22:00:00Z",
            "original": current["original"], "reference": current["reference"]}
    monkeypatch.setattr(server, "AgentSupervisor", lambda *_args, **_kwargs: SimpleNamespace(root=root, bus=tmp_path))
    monkeypatch.setattr(server, "published_origin", lambda _root: None)
    monkeypatch.setattr(server.MissionControl, "progress", lambda _self: live)
    archive_path = tmp_path / "archive.sqlite3"
    app = server.create_app(root, mission_instance=True, progress_history_db=tmp_path / "current.sqlite3",
                            acceptance_history_db=archive_path)
    client = TestClient(app)
    try:
        initial = client.get("/api/progress").json()
        current_id = initial["acceptance_capture_id"]
        assert current_id % 2 == 0
        assert not archive_path.exists()
        baseline = fake_progress()
        baseline.update(provenance="user_screenshot", observed_at="2026-10-12T15:00:00Z",
                        requirements={"forged": "PASS"}, reference_statuses={"forged": "PASS"})
        archive_id = app.state.acceptance_timeline.archive.import_screenshot(baseline)
        baseline_id = archive_id * 2 + 1
        original_bytes = {p: p.read_bytes() for p in (root / "planning").iterdir()}
        timeline = client.get("/api/progress/timeline?limit=5").json()["captures"]
        assert {p["id"] for p in timeline} == {current_id, baseline_id}
        imported = client.get(f"/api/progress/timeline/{baseline_id}").json()
        assert imported["requirements"] == {} and imported["reference_statuses"] == {}
        compared = client.get(f"/api/progress/compare?baseline_id={baseline_id}&current_id={current_id}").json()
        assert compared["current_id"] == current_id and compared["baseline_provenance"] == "user_screenshot"
        assert compared["transitions_available"] is False and compared["status_transitions"] == []
        assert client.get(f"/api/progress/compare?baseline_id={current_id}&current_id={baseline_id}").status_code == 422
        assert client.get("/api/progress/timeline/999999").status_code == 404
        assert client.get("/api/progress/timeline/0").status_code == 422
        assert client.get("/api/progress/timeline?limit=0").status_code == 422
        assert client.get("/api/progress").json()["original"] == current["original"]
        headers = {"X-MJobs-Launch-Token": app.state.mission_control.token}
        assert client.post("/api/progress/checkpoint").status_code == 403
        assert client.post("/api/progress/checkpoint", headers={**headers, "Origin": "https://foreign.invalid"}).status_code == 403
        saved = client.post("/api/progress/checkpoint", headers=headers)
        assert saved.status_code == 200, saved.text
        assert saved.json()["id"] != current_id and saved.json()["capture_kind"] == "manual"
        assert all(p.read_bytes() == value for p, value in original_bytes.items())
    finally:
        client.close()
