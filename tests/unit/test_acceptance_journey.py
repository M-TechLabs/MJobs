"""Failure controls for the connected journey coordinator; no browser or Docker."""
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import httpx

from cli import acceptance_journey as journey


EMPTY_HASH = hashlib.sha256(b"").hexdigest()
SOURCE = {"commit": "a" * 40, "tree": "b" * 40,
          "working_tree_diff_sha256": EMPTY_HASH,
          "working_tree_status_sha256": EMPTY_HASH}
RUN_ID = "mj292-test-run"
TARGET = {"project_name": "mjobs-fixture-012345abcdef", "port": 18777,
          "base_url": "http://127.0.0.1:18777"}
IDENTITY = {"profile_id": "profile-1", "application_id": "application-1",
            "operation_id": "operation-1", "request_id": "request-1"}
RUNTIME = {"source_manifest_sha256": "d" * 64, "compose_files": ["compose.yml"],
           "images": {"api": "sha256:" + "e" * 64}, "containers": {"api": "container-1", "scheduler": "scheduler-1"},
           "frontend_assets": {"index.html": "f" * 64}, "dockerfile_sha256": "2" * 64}


@pytest.fixture(autouse=True)
def bound_archive(monkeypatch):
    monkeypatch.setattr(journey, "source_archive_sha256", lambda _: "1" * 64)
    monkeypatch.setattr(journey, "_public_browser_module", lambda: None)


def build_receipt():
    return {"schema_version": 1, "source_commit": SOURCE["commit"], "source_tree": SOURCE["tree"],
            "image_id": RUNTIME["images"]["api"], "frontend_assets": RUNTIME["frontend_assets"],
            "source_archive_sha256": "1" * 64, "dockerfile_sha256": "2" * 64,
            "result": "PASS", "completed_at_utc": journey.utc_now(), "build_command": ["docker", "build"]}


def observation(step=4):
    return {"step": step, "status": "PASS", "observable_result": "Synthetic resume upload visible",
            "evidence_kind": "CONTROLLED_FIXTURE", "source_commit": SOURCE["commit"],
            "run_id": RUN_ID, "continuity": dict(IDENTITY),
            "checks": [{"name": "resume_upload_and_extraction_visible", "passed": True}]}


def inventory(ids=("mock-job-1",)):
    jobs = [{"job_id": identifier, "canonical_sha256": "a" * 64, "source_copy_count": 1,
             "source_copies_sha256": "b" * 64} for identifier in ids]
    return {"schema_version": 3, "profile_id": IDENTITY["profile_id"], "job_count": len(jobs),
            "source_copy_count": len(jobs), "jobs": jobs, "sha256": journey.recovery._inventory_digest(jobs)}


def complete_inventory(count=601):
    from packages.persistence.job_inventory import digest, snapshot_digest
    rows = [{"job_id": f"job-{index:04}", "canonical_sha256": "a" * 64,
             "route_count": 0, "source_copy_count": 0, "source_copies": [],
             "source_copies_sha256": digest([])} for index in range(count)]
    return {"schema_version": 4, "scope": "ALL_PERSISTED_JOBS", "profile_id": IDENTITY["profile_id"],
            "profile_version": "b" * 64, "job_count": count, "source_copy_count": 0,
            "jobs": rows, "sha256": digest(rows),
            "snapshot_sha256": snapshot_digest(IDENTITY["profile_id"], "b" * 64, rows)}


@pytest.mark.parametrize("readback", ["public", "recovery"])
def test_recapture_preserves_all_601_persisted_jobs_without_legacy_fallback(readback):
    original = baseline()
    expected = original["job_inventory"] = complete_inventory()
    seen = []
    def handle(request):
        path = request.url.path
        seen.append(str(request.url))
        if path.endswith("/applications/" + IDENTITY["application_id"]):
            return httpx.Response(200, json={**IDENTITY, "id": IDENTITY["application_id"],
                "job_id": "mock-job-1", "route_id": "mock-route-1", "target": "MOCK"})
        assert path == "/profiles/" + IDENTITY["profile_id"] + "/job-inventory"
        start = int(request.url.params.get("cursor", "0"))
        limit = int(request.url.params["limit"])
        rows = expected["jobs"][start:start + limit]
        end = start + len(rows)
        return httpx.Response(200, json={"schema_version": 4, "scope": expected["scope"],
            "profile_id": original["profile_id"], "profile_version": expected["profile_version"],
            "snapshot_sha256": expected["snapshot_sha256"], "total": expected["job_count"],
            "source_copy_count": 0, "jobs": rows, "after": expected["jobs"][start - 1]["job_id"] if start else None,
            "complete": end == expected["job_count"], "next_cursor": str(end) if end < expected["job_count"] else None})
    client = httpx.Client(base_url=TARGET["base_url"], transport=httpx.MockTransport(handle))
    with patch.object(journey.httpx, "Client", return_value=client), \
            patch.object(journey.persistence, "observe_http", return_value=original["local_persistence"]), \
            patch.object(journey.recovery, "verify_recovered_application"):
        if readback == "public":
            actual = journey.recapture_public_baseline(original,
                {"selected_application_job_id": "mock-job-1", "selected_application_route_id": "mock-route-1"}, TARGET)
        else:
            actual = journey.observe_recovery_readbacks(TARGET, original)
    assert actual["job_inventory"] == expected
    assert len(seen) == 6  # Application, four full pages, exact-snapshot confirmation.


@pytest.mark.parametrize("before,after", [(3, 4), (4, 3)])
def test_public_recapture_cannot_change_inventory_schema_or_scope(before, after):
    original = baseline()
    original["job_inventory"] = inventory() if before == 3 else complete_inventory()
    updated = copy.deepcopy(original)
    updated["job_inventory"] = inventory() if after == 3 else complete_inventory()
    with pytest.raises(ValueError, match="scope|schema"):
        journey._validate_recaptured_baseline(original, updated)


def test_monitoring_check_registry_matches_schema_neutral_producer():
    from cli import acceptance_monitoring
    assert journey.REQUIRED_CHECKS[60] == set(acceptance_monitoring.CHECKS[60])


def baseline():
    return {**IDENTITY, "source": SOURCE, "acceptance_run_id": RUN_ID,
            "timestamp": journey.utc_now(), "result": "PARTIAL", "mode": "ONBOARDING_FIXTURE",
            "target_origin": TARGET["base_url"],
            "external_submission_enabled": False,
            "observed_job_ids": ["browse-job-1", "mock-job-1"],
            "selected_application_job_id": "mock-job-1",
            "application_document_ids": ["resume-1", "base-1", "letter-1"],
            "job_inventory": inventory(),
            "local_persistence": {"schema_version": 1, "domains": {
                name: {"count": 1, "sha256": "a" * 64} for name in journey.persistence.DOMAINS}},
            "confirmation": {"application_id": IDENTITY["application_id"],
                             "receipt": "synthetic-receipt", "submission_count": 1},
            "acceptance_observations": [observation()]}


@pytest.fixture
def recovery_project_root(tmp_path, monkeypatch):
    root = tmp_path.with_name(tmp_path.name + "-synthetic-project").resolve()
    root.mkdir()
    monkeypatch.setattr(journey, "ROOT", root)
    return root


def recovered(project_root):
    return {"application_id": IDENTITY["application_id"], "timestamp": journey.utc_now(),
            "result": "PASS", "external_submission_enabled": False,
            "compose_target": {"project_name": TARGET["project_name"], "port": TARGET["port"],
                               "compose_files": RUNTIME["compose_files"], "profile": "fixture",
                               "project_directory": str(Path(project_root).resolve())}}


def test_synthetic_recovery_root_omits_checkout_and_rejects_foreign_identity(tmp_path, recovery_project_root):
    checkout_root = Path(__file__).resolve().parents[2]
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    fixture_path = tmp_path / "recovery.json"
    emit(fixture_path, recovered(recovery_project_root))
    serialized = json.loads(fixture_path.read_text(encoding="utf-8"))
    project_identity = serialized["compose_target"]["project_directory"]
    assert project_identity == str(recovery_project_root)
    assert str(checkout_root) not in project_identity

    foreign_root = tmp_path.with_name(tmp_path.name + "-foreign-project").resolve()
    foreign_root.mkdir()
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", side_effect=lambda _, path, **kw: emit(path, baseline())), \
            patch.object(journey.recovery, "run", side_effect=lambda _, path, *args: emit(path, recovered(foreign_root))):
        with pytest.raises(ValueError, match="target identity mismatch"):
            invoke(evidence_dir)


def emit(path, value):
    Path(path).write_text(json.dumps(value), encoding="utf-8")


def invoke(tmp_path, **kwargs):
    if "build_receipt" not in kwargs:
        receipt_path = tmp_path.with_name(tmp_path.name + "-build.json")
        emit(receipt_path, build_receipt())
        kwargs["build_receipt"] = receipt_path
    return journey.run(base_url=TARGET["base_url"], evidence_dir=tmp_path,
                       project_name=TARGET["project_name"], port=TARGET["port"], run_id=RUN_ID, **kwargs)


def test_clean_source_rejects_missing_dirty_and_unavailable_bindings():
    assert journey.validate_clean_source(SOURCE) == SOURCE
    for invalid in ({}, {**SOURCE, "commit": None},
                    {**SOURCE, "state": "UNAVAILABLE"},
                    {**SOURCE, "working_tree_diff_sha256": "c" * 64},
                    {**SOURCE, "working_tree_status_sha256": "c" * 64}):
        with pytest.raises(ValueError):
            journey.validate_clean_source(invalid)


def test_source_changes_and_run_mismatch_reject_resume(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)
    checkpoint.persist()
    for run_id, source, target in (("another-run", SOURCE, TARGET),
                                    (RUN_ID, {**SOURCE, "commit": "c" * 40}, TARGET),
                                    (RUN_ID, SOURCE, {**TARGET, "port": 18778})):
        with pytest.raises(ValueError):
            journey.JourneyCheckpoint.resume(checkpoint.path, run_id, source, target)


def test_large_recovery_baseline_uses_artifacts_read_limit(tmp_path):
    path = tmp_path / "recovery-baseline.json"
    baseline = {"job_inventory": {"jobs": [
        {"job_id": f"job-{index}", "source_copy": "a" * 700}
        for index in range(750)
    ]}}
    journey.JourneyCheckpoint(path, baseline).persist()
    assert journey.ui_e2e.EvidenceJournal.MAX_BYTES < path.stat().st_size <= journey.MAX_ARTIFACT_BYTES
    readback, _ = journey._read_artifact(path)
    assert readback["job_inventory"] == baseline["job_inventory"]
    with pytest.raises(ValueError, match="evidence size limit exceeded"):
        journey.JourneyCheckpoint(path, {"oversized": "a" * journey.MAX_ARTIFACT_BYTES}).persist()
    assert journey._read_artifact(path)[0] == readback


def test_missing_numbered_observations_do_not_infer_pass_from_actions(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)
    assert len(checkpoint.payload()["steps"]) == 60
    artifact = {"source": SOURCE, "actions": [
        {"action": "Everything worked, all sixty criteria passed", "result": "PASS"}]}
    assert journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID,
                                         source=SOURCE, identity={}) == []
    assert {step["status"] for step in checkpoint.payload()["steps"]} == {"NOT_RUN"}
    assert checkpoint.payload()["result"] != "PASS"


def test_interrupt_preserves_completed_artifact_without_replaying_uncertain_segment(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)
    checkpoint.begin("ui")
    checkpoint.fail(KeyboardInterrupt())
    saved = json.loads(checkpoint.path.read_text(encoding="utf-8"))
    assert saved["result"] == "FAIL"
    assert saved["segments"]["ui"]["status"] == "INTERRUPTED"
    assert saved["segments"]["recovery"]["status"] == "NOT_RUN"
    assert {row["status"] for row in saved["steps"]} == {"NOT_RUN"}
    with pytest.raises(ValueError, match="interrupted"):
        journey.JourneyCheckpoint.resume(checkpoint.path, RUN_ID, SOURCE, TARGET)


def test_atomic_checkpoint_preserves_prior_bytes_when_replace_fails(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)
    checkpoint.persist()
    prior = checkpoint.path.read_bytes()
    with patch("cli.ui_e2e.os.replace", side_effect=OSError("private diagnostic")):
        with pytest.raises(OSError):
            checkpoint.begin("ui")
    assert checkpoint.path.read_bytes() == prior
    assert list(tmp_path.glob("*.tmp")) == []


def test_invalid_target_never_runs_preflight_or_producers(tmp_path):
    with patch.object(journey, "preflight") as preflight, patch.object(journey.ui_e2e, "run") as ui:
        with pytest.raises(ValueError):
            journey.run(base_url="https://example.com", evidence_dir=tmp_path,
                        project_name="production", port=443, run_id=RUN_ID)
    preflight.assert_not_called()
    ui.assert_not_called()


@pytest.mark.parametrize("mutate", [
    lambda a: a["acceptance_observations"][0].update(checks=[]),
    lambda a: a["acceptance_observations"][0]["checks"][0].update(passed=False),
    lambda a: a["acceptance_observations"][0].update(run_id="other-run"),
    lambda a: a["acceptance_observations"][0].update(source_commit="c" * 40),
    lambda a: a["acceptance_observations"][0].update(continuity={}),
    lambda a: a["acceptance_observations"][0]["continuity"].update(profile_id="other-profile"),
    lambda a: a["acceptance_observations"][0].update(step=11),
    lambda a: a["acceptance_observations"][0].update(step=True),
    lambda a: a["acceptance_observations"][0].update(step=61),
    lambda a: a["acceptance_observations"][0].update(step=54),
    lambda a: a["acceptance_observations"][0].update(evidence_kind="PUBLIC_READ_ONLY"),
    lambda a: a.update(source={**SOURCE, "commit": "c" * 40}),
    lambda a: a.update(acceptance_run_id="other-run"),
    lambda a: a["acceptance_observations"].append(copy.deepcopy(a["acceptance_observations"][0])),
])
def test_fabricated_or_cross_run_observations_fail_closed(mutate):
    artifact = baseline()
    mutate(artifact)
    with pytest.raises(ValueError):
        journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID,
                                      source=SOURCE, identity=IDENTITY)


def test_connected_run_uses_the_same_baseline_and_does_not_promote_legacy_recovery(tmp_path, recovery_project_root):
    def ui(url, path, onboarding=False, acceptance_run_id=None):
        assert url == TARGET["base_url"] and onboarding is True and acceptance_run_id == RUN_ID
        emit(path, baseline())

    def recovery(path, output, project, port):
        assert Path(path) == tmp_path / "ui.json"
        assert json.loads(Path(path).read_text())["profile_id"] == IDENTITY["profile_id"]
        assert (project, port) == (TARGET["project_name"], TARGET["port"])
        emit(output, recovered(recovery_project_root))

    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", side_effect=ui) as ui_mock, \
            patch.object(journey.recovery, "run", side_effect=recovery) as recovery_mock:
        # Preserve a real optional-parameter signature while tracking invocation.
        ui_mock.__signature__ = journey.inspect.signature(ui)
        report = invoke(tmp_path)
    assert report["result"] == "PARTIAL"
    assert report["steps"][3]["status"] == "PASS"
    assert report["steps"][10]["status"] == "NOT_RUN"
    assert report["steps"][53]["status"] == "NOT_RUN"
    assert report["scoreboard"]["observed_PASS"] == 1
    assert report["scoreboard"]["NOT_RUN"] == 59
    assert report["segments"]["recovery"]["status"] == "COMPLETE"
    assert report["steps"][3]["verification"]["evidence_sha256"] == hashlib.sha256((tmp_path / "ui.json").read_bytes()).hexdigest()
    assert ui_mock.call_count == recovery_mock.call_count == 1


def test_resume_revalidates_artifact_and_continues_only_recovery(tmp_path, recovery_project_root):
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", side_effect=lambda _, path, **kw: emit(path, baseline())):
        invoke(tmp_path, stop_after_ui=True)
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run") as ui, \
            patch.object(journey.recovery, "run", side_effect=lambda _, path, *args: emit(path, recovered(recovery_project_root))) as recovery:
        report = invoke(tmp_path, resume=True)
    ui.assert_not_called()
    assert recovery.call_count == 1
    assert report["steps"][3]["status"] == "PASS"


def test_modified_baseline_or_runtime_rejects_resume_before_producer(tmp_path):
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", side_effect=lambda _, path, **kw: emit(path, baseline())):
        invoke(tmp_path, stop_after_ui=True)
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value={**RUNTIME, "images": {"api": "sha256:" + "f" * 64}}), \
            patch.object(journey.recovery, "run") as recovery:
        with pytest.raises(ValueError, match="Runtime"):
            invoke(tmp_path, resume=True)
    recovery.assert_not_called()
    with (tmp_path / "ui.json").open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(ValueError, match="hash mismatch"):
        journey.JourneyCheckpoint.resume(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)


def test_interrupted_producer_does_not_run_recovery_or_leak_exception(tmp_path):
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", side_effect=KeyboardInterrupt("private-token")), \
            patch.object(journey.recovery, "run") as recovery:
        with pytest.raises(KeyboardInterrupt):
            invoke(tmp_path)
    recovery.assert_not_called()
    saved = (tmp_path / "journey.json").read_text()
    assert "private-token" not in saved
    assert json.loads(saved)["segments"]["ui"]["status"] == "INTERRUPTED"


def test_stale_ui_artifact_cannot_be_presented_as_fresh_run(tmp_path):
    stale = baseline()
    stale["timestamp"] = "2000-01-01T00:00:00+00:00"
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", side_effect=lambda _, path, **kw: emit(path, stale)), \
            patch.object(journey.recovery, "run") as recovery:
        with pytest.raises(ValueError, match="timestamp"):
            invoke(tmp_path)
    recovery.assert_not_called()


def test_step55_requires_nested_inventory_pass_even_if_recovery_passes(recovery_project_root):
    artifact = {**recovered(recovery_project_root), "acceptance_run_id": RUN_ID, "source": SOURCE,
                "acceptance_observations": [observation(55)],
                "public_job_inventory_recovery": {"result": "NOT_RUN"}}
    with pytest.raises(ValueError, match="complete inventory"):
        journey.numbered_observations(artifact, segment="recovery", run_id=RUN_ID,
                                      source=SOURCE, identity=IDENTITY)


def test_preflight_rejects_stale_container_source_before_ui(tmp_path):
    source_hashes = {"cli/ui_e2e.py": "a" * 64}
    targets = {name: {"container_id": name} for name in journey.recovery.RECOVERY_RESTART_SERVICES}

    def command(args, **kwargs):
        if kwargs["action"] == "Inspect journey service start":
            return "2000-01-01T00:00:00+00:00"
        if kwargs["action"] == "Inspect journey fixture mode":
            return "MJOBS_OPERATION_MODE=FIXTURE\nMJOBS_COMPOSE_MOCK=1\n"
        return json.dumps("sha256:" + "e" * 64) if args[1] == "inspect" else json.dumps({"cli/ui_e2e.py": "b" * 64})

    with patch.object(journey.recovery, "resolve_compose_files", return_value=(Path("compose.yml"),)), \
            patch.object(journey.recovery, "preflight_recovery_targets", return_value=targets), \
            patch.object(journey, "source_files", return_value=source_hashes), \
            patch.object(journey.recovery, "_run_bounded", side_effect=command), \
            patch.object(journey.ui_e2e, "run") as ui:
        with pytest.raises(ValueError, match="Runtime source bytes"):
            journey.preflight(TARGET, SOURCE)
    ui.assert_not_called()


def test_preflight_refuses_personal_worker_even_with_matching_source():
    source_hashes = {"cli/ui_e2e.py": "a" * 64}
    targets = {name: {"container_id": name} for name in journey.recovery.RECOVERY_RESTART_SERVICES}

    def command(args, **kwargs):
        if kwargs["action"] == "Inspect journey service start":
            return "2000-01-01T00:00:00+00:00"
        if kwargs["action"] == "Inspect journey fixture mode":
            return ""
        return json.dumps("sha256:" + "e" * 64) if args[1] == "inspect" else json.dumps(source_hashes)

    with patch.object(journey.recovery, "resolve_compose_files", return_value=(Path("compose.yml"),)), \
            patch.object(journey.recovery, "preflight_recovery_targets", return_value=targets), \
            patch.object(journey, "source_files", return_value=source_hashes), \
            patch.object(journey.ui_e2e, "_onboarding_preflight"), \
            patch.object(journey.recovery, "_run_bounded", side_effect=command):
        with pytest.raises(ValueError, match="fixture mode"):
            journey.preflight(TARGET, SOURCE)


@pytest.mark.parametrize("mode_output,accepted", [
    ("MJOBS_OPERATION_MODE=FIXTURE\nMJOBS_COMPOSE_MOCK=1\n\n", True),
    ("MJOBS_OPERATION_MODE=FIXTURE\nMJOBS_COMPOSE_MOCK=1\nUNEXPECTED_SAFE_VALUE\n", False),
    ("MJOBS_OPERATION_MODE=FIXTURE\n\n", False),
    ("MJOBS_OPERATION_MODE=FIXTURE\nMJOBS_COMPOSE_MOCK=1\n \n", False),
])
def test_fixture_mode_projection_ignores_only_docker_empty_lines(mode_output, accepted):
    source_hashes = {"cli/ui_e2e.py": "a" * 64, "infra/docker/Dockerfile": "b" * 64}
    targets = {name: {"container_id": name} for name in journey.recovery.RECOVERY_RESTART_SERVICES}
    assets = {"index.html": "c" * 64}
    def command(args, **kwargs):
        action = kwargs["action"]
        if action == "Inspect journey service start":
            return "2000-01-01T00:00:00+00:00"
        if action == "Inspect journey fixture mode":
            return mode_output
        if action == "Inspect journey image":
            return json.dumps("sha256:" + "e" * 64)
        if action == "Hash journey frontend assets":
            return json.dumps(assets)
        assert action == "Verify committed journey runtime source"
        return json.dumps(source_hashes)
    with patch.object(journey.recovery, "resolve_compose_files", return_value=(Path("compose.yml"),)), \
            patch.object(journey.recovery, "preflight_recovery_targets", return_value=targets), \
            patch.object(journey, "source_files", return_value=source_hashes), \
            patch.object(journey.recovery, "_run_bounded", side_effect=command), \
            patch.object(journey.ui_e2e, "_onboarding_preflight") as api, \
            patch.object(journey, "verify_served_assets") as frontend:
        if accepted:
            runtime = journey.preflight(TARGET, SOURCE)
            assert set(runtime["images"]) == set(journey.recovery.RECOVERY_RESTART_SERVICES)
            api.assert_called_once_with(TARGET["base_url"])
            frontend.assert_called_once_with(TARGET["base_url"], assets)
        else:
            with pytest.raises(ValueError, match="fixture mode"):
                journey.preflight(TARGET, SOURCE)
            api.assert_not_called()
            frontend.assert_not_called()


def test_ui_origin_mismatch_is_not_admitted(tmp_path):
    def ui(_, path, **kw):
        value = baseline()
        value["target_origin"] = "http://127.0.0.1:18778"
        emit(path, value)

    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", side_effect=ui), \
            patch.object(journey.recovery, "run") as recovery:
        with pytest.raises(ValueError, match="origin"):
            invoke(tmp_path)
    recovery.assert_not_called()


def test_unregistered_step_or_wrong_check_cannot_earn_observed_pass():
    for step, name in ((4, "an_authored_true_boolean"), (36, "application_prepared"),
                       (59, "scheduler_process_running"), (60, "stack_restarted")):
        artifact = baseline()
        artifact["acceptance_observations"][0].update(step=step, checks=[{"name": name, "passed": True}])
        if step == 36:
            artifact["acceptance_observations"][0]["continuity"]["job_id"] = "mock-job-1"
        with pytest.raises(ValueError, match="registered"):
            journey.numbered_observations(artifact, segment="monitor_after" if step >= 59 else "ui",
                                          run_id=RUN_ID, source=SOURCE, identity=journey._identity(artifact))


def test_ui_observation_withholds_pass_without_exact_built_asset_receipt(tmp_path):
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", side_effect=lambda _, path, **kw: emit(path, baseline())):
        report = invoke(tmp_path, stop_after_ui=True, build_receipt=None)
    assert report["steps"][3]["status"] == "PARTIAL"
    assert report["steps"][3]["producer_status"] == "PASS"
    assert report["steps"][3]["credit_withheld"] == "FRONTEND_BUILD_NOT_BOUND"
    assert report["scoreboard"]["observed_PASS"] == 0


def test_frontend_receipt_must_bind_source_tree_image_and_actual_assets():
    receipt = build_receipt()
    assert journey.validate_frontend_build_receipt(receipt, SOURCE, RUNTIME)["status"] == "PASS"
    for key, value in (("schema_version", True), ("source_commit", "c" * 40), ("source_tree", "c" * 40),
                       ("image_id", "sha256:" + "c" * 64), ("frontend_assets", {"index.html": "c" * 64}),
                       ("source_archive_sha256", "c" * 64), ("dockerfile_sha256", "c" * 64)):
        with pytest.raises(ValueError, match="frontend"):
            journey.validate_frontend_build_receipt({**receipt, key: value}, SOURCE, RUNTIME)


def test_checkpoint_schema_boolean_is_not_a_version_number(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)
    checkpoint.binding["schema_version"] = True
    checkpoint.persist()
    with pytest.raises(ValueError, match="identity mismatch"):
        journey.JourneyCheckpoint.resume(checkpoint.path, RUN_ID, SOURCE, TARGET)


def test_resume_retains_original_timestamp_and_marks_imported_observations(tmp_path):
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", side_effect=lambda _, path, **kw: emit(path, baseline())):
        first = invoke(tmp_path, stop_after_ui=True)
    restored = journey.JourneyCheckpoint.resume(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET).payload()
    assert restored["started_at_utc"] == first["started_at_utc"]
    assert restored["steps"][3]["verification"]["executed_at_utc"] == first["steps"][3]["verification"]["executed_at_utc"]
    assert restored["steps"][3]["verification"]["resume_imported"] is True
    assert restored["review_status"] == "NOT_RUN"


def test_served_asset_hashes_are_actual_bounded_loopback_response_bytes():
    assets = {"index.html": b"<html>synthetic</html>", "assets/main.js": b"synthetic js"}
    expected = {name: hashlib.sha256(value).hexdigest() for name, value in assets.items()}
    requested = []

    def serve(request):
        requested.append(str(request.url))
        return httpx.Response(200, content=assets[request.url.path.lstrip("/") or "index.html"])

    client = httpx.Client(transport=httpx.MockTransport(serve))
    with patch.object(journey.httpx, "Client", return_value=client):
        journey.verify_served_assets(TARGET["base_url"], expected)
    assert len(requested) == 3
    assert all(url.startswith(TARGET["base_url"] + "/") for url in requested)


def test_stale_or_redirected_served_bundle_fails_closed():
    expected = {"index.html": hashlib.sha256(b"expected").hexdigest()}
    for status, data in ((200, b"old bundle"), (302, b"")):
        client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status, content=data)))
        with patch.object(journey.httpx, "Client", return_value=client):
            with pytest.raises(ValueError, match="frontend asset"):
                journey.verify_served_assets(TARGET["base_url"], expected)


def test_asset_manifest_paths_cannot_escape_the_owned_origin():
    for name in ("../outside", "https://example.com", "//example.com", "assets/../secret", "assets\\secret"):
        with patch.object(journey.httpx, "Client") as client, pytest.raises(ValueError):
            journey.verify_served_assets(TARGET["base_url"], {"index.html": "f" * 64, name: "f" * 64})
        client.assert_not_called()


def public_artifact(provider="wwr"):
    row = observation(11)
    row.update(evidence_kind="PUBLIC_READ_ONLY", checks=[
        {"name": "same_profile_public_readonly_jobs_observed", "passed": True}])
    return {**IDENTITY, "timestamp": journey.utc_now(), "source": SOURCE,
            "acceptance_run_id": RUN_ID, "result": "PASS", "provider": provider,
            "collection_operation_id": "collection-op", "collection_request_id": "collection-request", "source_id": "public-source",
            "source_policy_sha256": "7" * 64,
            "profile_version": 1,
            "execution_scope": "LIVE_PUBLIC_READ_ONLY", "external_submission_enabled": False,
            "observed_real_job_ids": ["real-job-1"], "selected_application_job_id": "mock-job-1",
            "selected_application_route_id": "mock-route-1", "cleanup": {"status": "RESTORED_DISABLED"},
            "acceptance_observations": [row]}


def test_public_stage_requires_explicit_provider_and_containment_callback(tmp_path):
    with patch.object(journey.ui_e2e, "run") as ui:
        with pytest.raises(ValueError, match="containment"):
            invoke(tmp_path, public_source_provider="wwr")
    ui.assert_not_called()


@pytest.mark.parametrize("browser_mode", [None, "legacy", "job-list"])
def test_public_provider_stage_rebases_only_inventory_and_keeps_mock_application(tmp_path, browser_mode, recovery_project_root):
    events = []
    state = baseline()
    state["acceptance_observations"].extend(
        {**observation(step), "checks": [{"name": name, "passed": True}
            for name in sorted(journey.REQUIRED_CHECKS[step])]}
        for step in sorted(journey.PUBLIC_JOB_LIST_STEPS))
    public = public_artifact()
    browser = public_browser_artifact(state, public)
    if browser_mode == "job-list":
        public, browser = public_job_list_artifacts(state)

    def ui_run(url, path, **kwargs):
        emit(path, {**state, "timestamp": journey.utc_now()})

    def public_run(url, original, path, **kwargs):
        assert kwargs["provider"] == "wwr" and kwargs["acceptance_run_id"] == RUN_ID
        assert original["application_id"] == IDENTITY["application_id"]
        events.append("public")
        emit(path, {**public, "timestamp": journey.utc_now()})

    def recapture(original, public, target):
        return {**original, "job_inventory": inventory(("mock-job-1", *public["observed_real_job_ids"])),
                "selected_application_job_id": "mock-job-1",
                "selected_application_route_id": "mock-route-1"}

    def browser_run(url, original, public, **kwargs):
        events.append("browser")
        return _seal_browser({**browser, "timestamp_utc": journey.utc_now()})

    def recovery(path, output, *args):
        events.append("recovery")
        assert Path(path).name == "recovery-baseline.json"
        value = json.loads(Path(path).read_text())
        assert value["application_id"] == IDENTITY["application_id"]
        assert value["baseline_lineage"]["ui_sha256"] == hashlib.sha256((tmp_path / "ui.json").read_bytes()).hexdigest()
        emit(output, recovered(recovery_project_root))

    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey, "_public_source_module", return_value=SimpleNamespace(run=public_run)), \
            patch.object(journey, "_public_browser_module", return_value=SimpleNamespace(run=browser_run) if browser_mode else None), \
            patch.object(journey, "recapture_public_baseline", side_effect=recapture), \
            patch.object(journey.ui_e2e, "run", side_effect=ui_run), \
            patch.object(journey.recovery, "run", side_effect=recovery):
        report = invoke(tmp_path, public_source_provider="wwr",
                        public_source_preflight=lambda stage, context: events.append(stage))
    assert events == (["public", "browser", "release", "recovery"] if browser_mode else ["public", "release", "recovery"])
    assert report["steps"][10]["status"] == ("PASS" if browser_mode else "PARTIAL")
    if browser_mode:
        assert report["steps"][15]["status"] == "PASS"
        assert report["steps"][10]["verification"]["evidence_artifact"] == "public-observations.json"
        joined = json.loads((tmp_path / "public-observations.json").read_text())
        assert joined["public_sha256"] == hashlib.sha256((tmp_path / "public.json").read_bytes()).hexdigest()
        assert joined["browser_sha256"] == hashlib.sha256((tmp_path / "public-browser.json").read_bytes()).hexdigest()
    else:
        assert report["steps"][10]["credit_withheld"] == "PUBLIC_BROWSER_NOT_OBSERVED"
    assert report["steps"][10]["observation"]["evidence_kind"] == "PUBLIC_READ_ONLY"
    assert report["selected_application_job_id"] == "mock-job-1"
    assert report["observed_real_job_ids"] == public["observed_real_job_ids"]
    assert report["result"] == "PARTIAL"
    restored = journey.JourneyCheckpoint.resume(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET, "wwr").payload()
    assert restored["steps"][10]["verification"]["resume_imported"] is True
    assert restored["derived_baseline"] == report["derived_baseline"]
    for step in sorted(journey.PUBLIC_JOB_LIST_STEPS):
        saved = report["steps"][step - 1]
        if browser_mode == "job-list":
            assert saved["status"] == "PASS"
            assert saved["verification"]["evidence_artifact"] == "public-observations.json"
            assert saved["verification"]["public_job_list_lineage"]["job_ids"] == public["observed_real_job_ids"]
        else:
            assert saved["status"] == "PARTIAL"
            assert saved["producer_status"] == "PASS"
            assert saved["credit_withheld"] == "PUBLIC_JOB_LIST_NOT_OBSERVED"
        assert restored["steps"][step - 1]["status"] == saved["status"]
        assert restored["steps"][step - 1]["verification"]["resume_imported"] is True
    assert report["steps"][24]["status"] == "NOT_RUN"
    if browser_mode:
        browser_path = tmp_path / "public-browser.json"
        encoded = browser_path.read_bytes()
        browser_path.write_bytes(encoded + b" ")
        with pytest.raises(ValueError, match="browser joined evidence lineage"):
            journey.JourneyCheckpoint.resume(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET, "wwr")
        browser_path.write_bytes(encoded)
    with (tmp_path / "recovery-baseline.json").open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(ValueError, match="lineage"):
        journey.JourneyCheckpoint.resume(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET, "wwr")


def test_public_failure_keeps_containment_and_never_restarts_or_recaptures(tmp_path):
    def public_run(_, original, path, **kwargs):
        value = public_artifact()
        value.update(result="FAIL", cleanup={"status": "PRESERVED_POLICY_CHANGED"})
        emit(path, value)

    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey, "_public_source_module", return_value=SimpleNamespace(run=public_run)), \
            patch.object(journey.ui_e2e, "run", side_effect=lambda _, path, **kw: emit(path, baseline())), \
            patch.object(journey, "recapture_public_baseline") as recapture, \
            patch.object(journey.recovery, "run") as recovery:
        releases = []
        with pytest.raises(ValueError, match="public"):
            invoke(tmp_path, public_source_provider="wwr",
                   public_source_preflight=lambda stage, context: releases.append(stage))
    assert releases == []
    recapture.assert_not_called()
    recovery.assert_not_called()
    saved = json.loads((tmp_path / "journey.json").read_text())
    assert saved["segments"]["public"]["status"] == "FAIL"


def test_public_fixture_or_selected_mock_job_cannot_earn_real_source_credit():
    for field, value in (("execution_scope", "CONTROLLED_TRANSPORT"),
                         ("observed_real_job_ids", ["mock-job-1"]),
                         ("profile_id", "other-profile")):
        artifact = public_artifact()
        artifact[field] = value
        with pytest.raises(ValueError, match="public"):
            journey.validate_public_artifact(artifact, baseline(), "wwr", RUN_ID)


def test_recaptured_baseline_allows_only_catalog_and_inventory_changes():
    original = baseline()
    updated = copy.deepcopy(original)
    updated["job_inventory"] = inventory(("mock-job-1", "real-job-1"))
    updated["local_persistence"]["domains"]["company_source_catalog"] = {"count": 2, "sha256": "b" * 64}
    assert journey._validate_recaptured_baseline(original, updated) == updated
    for domain in journey.persistence.DOMAINS:
        if domain == "company_source_catalog":
            continue
        changed = copy.deepcopy(updated)
        changed["local_persistence"]["domains"][domain]["sha256"] = "c" * 64
        with pytest.raises(ValueError, match="protected persistence"):
            journey._validate_recaptured_baseline(original, changed)
    changed = copy.deepcopy(updated)
    changed["confirmation"]["receipt"] = "another-receipt"
    with pytest.raises(ValueError, match="protected UI baseline"):
        journey._validate_recaptured_baseline(original, changed)


def scoped_observation(step):
    row = observation(step)
    row["checks"] = [{"name": name, "passed": True} for name in sorted(journey.REQUIRED_CHECKS[step])]
    row["continuity"] = {"profile_id": IDENTITY["profile_id"],
                         "job_id": "browse-job-1" if step < 32 else "mock-job-1"}
    if step >= 33:
        row["continuity"]["application_id"] = IDENTITY["application_id"]
    if step == 33:
        row["continuity"]["document_ids"] = ["resume-1", "letter-1"]
    elif step == 34:
        row["continuity"]["document_ids"] = ["base-1", "resume-1"]
    elif step == 35:
        row["continuity"]["document_id"] = "letter-1"
    return row


def resume_comparison_artifact():
    artifact = baseline()
    row = scoped_observation(34)
    artifact["acceptance_observations"] = [row]
    scope = {key: row["continuity"][key] for key in ("profile_id", "application_id", "job_id")}
    base_id, tailored_id = row["continuity"]["document_ids"]
    base = {**scope, "kind": "resume", "id": base_id, "version": 2,
            "profile_version": "a" * 64, "sha256": {"txt": "b" * 64}}
    tailored = {**base, "id": tailored_id, "version": 4, "sha256": {"txt": "c" * 64}}
    sql = {"fact_id": "sql-fact", "kind": "skill", "text": "SQL"}

    def snapshot(document, facts):
        return {**{key: document[key] for key in ("id", "version", "profile_version")},
                "sha256": document["sha256"]["txt"], "facts": facts}

    comparison = {"base": snapshot(base, [sql]), "tailored": snapshot(tailored, []), "omitted": [sql]}
    artifact[journey.RESUME_COMPARISON_RECEIPT] = journey.ui_e2e.generated_resume_omission_receipt(
        comparison, base=base, tailored=tailored, omitted_fact=sql, **scope)
    return artifact


@pytest.mark.parametrize("step", [17, 18, 19, 20, 21, 22, 32, 33, 34, 35])
def test_pass_requires_concrete_job_and_document_lineage(step):
    artifact = resume_comparison_artifact() if step == 34 else baseline()
    if step != 34:
        artifact["acceptance_observations"] = [scoped_observation(step)]
    rows = journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID,
                                        source=SOURCE, identity=journey._identity(artifact))
    assert rows[0]["continuity"]["job_id"] == ("browse-job-1" if step < 32 else "mock-job-1")
    for field in ("job_id", *( ["application_id"] if step >= 33 else []),
                  *( ["document_ids"] if step in {33, 34} else []),
                  *( ["document_id"] if step == 35 else [])):
        missing = copy.deepcopy(artifact)
        missing["acceptance_observations"][0]["continuity"].pop(field)
        with pytest.raises(ValueError, match="continuity"):
            journey.numbered_observations(missing, segment="ui", run_id=RUN_ID,
                                          source=SOURCE, identity=journey._identity(missing))


@pytest.mark.parametrize("step,changes", [
    (18, {"job_id": "another-profile-job"}),
    (18, {"application_id": IDENTITY["application_id"]}),
    (32, {"job_id": "browse-job-1"}),
    (33, {"job_id": "browse-job-1"}),
    (33, {"application_id": "other-application"}),
    (33, {"document_ids": ["other-application-document"]}),
    (34, {"document_ids": ["resume-1"]}),
    (34, {"document_ids": ["resume-1", "resume-1"]}),
    (34, {"document_ids": "resume-1"}),
    (35, {"document_id": "other-application-letter"}),
])
def test_mismatched_job_or_document_lineage_is_rejected(step, changes):
    artifact = baseline()
    artifact["acceptance_observations"] = [scoped_observation(step)]
    artifact["acceptance_observations"][0]["continuity"].update(changes)
    with pytest.raises(ValueError, match="continuity"):
        journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID,
                                      source=SOURCE, identity=journey._identity(artifact))


@pytest.mark.parametrize("field,value", [
    ("observed_job_ids", ["https://example.com/private"]),
    ("observed_job_ids", ["job-1", "job-1"]),
    ("selected_application_job_id", "https://example.com/private"),
    ("application_document_ids", []),
    ("application_document_ids", ["document-1"] * 101),
    ("selected_application_id", "another-application"),
])
def test_authoritative_lineage_readback_ids_are_bounded_and_consistent(field, value):
    artifact = baseline()
    artifact[field] = value
    with pytest.raises(ValueError, match="identity"):
        journey._identity(artifact)


def test_lineage_authority_is_required_and_public_recapture_cannot_retarget_application():
    artifact = baseline()
    artifact["acceptance_observations"] = [scoped_observation(33)]
    for field in ("selected_application_job_id", "application_document_ids"):
        missing = copy.deepcopy(artifact)
        missing.pop(field)
        with pytest.raises(ValueError, match="continuity"):
            journey.numbered_observations(missing, segment="ui", run_id=RUN_ID,
                                          source=SOURCE, identity=journey._identity(missing))
    updated = copy.deepcopy(artifact)
    updated["selected_application_job_id"] = "different-job"
    with pytest.raises(ValueError, match="selected application"):
        journey._validate_recaptured_baseline(artifact, updated)


def test_report_keeps_browsed_job_scope_separate_from_selected_application_scope(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)
    checkpoint.binding["frontend_build"] = {"status": "PASS"}
    artifact = baseline()
    artifact["acceptance_observations"] = [scoped_observation(18), scoped_observation(33)]
    checkpoint.complete_segment("ui", artifact, "a" * 64)
    report = checkpoint.payload()
    assert report["steps"][17]["verification"]["job_scope"] == "SAME_PROFILE_BROWSED_JOB"
    assert report["steps"][32]["verification"]["job_scope"] == "SELECTED_APPLICATION_JOB"
    assert report["steps"][17]["verification"]["continuity"]["job_id"] == "browse-job-1"
    assert report["steps"][32]["verification"]["continuity"]["job_id"] == "mock-job-1"
    assert report["steps"][32]["verification"]["continuity"]["document_ids"] == ["resume-1", "letter-1"]


def complete_recovery_payload(project_root):
    value = recovered(project_root)
    value["compose_target"]["services"] = list(journey.recovery.RECOVERY_RESTART_SERVICES)
    health = {name: {"status": "running", "health": "healthy"} for name in journey.recovery.RECOVERY_RESTART_SERVICES}
    value["container_health"] = {"before": health, "after": copy.deepcopy(health)}
    value["local_persistence"] = {"result": "PASS", "domains": list(journey.persistence.DOMAINS)}
    value["public_job_inventory_recovery"] = {"result": "PASS", **{
        key: inventory()[key] for key in ("profile_id", "job_count", "source_copy_count", "sha256")}}
    return value


def recovery_runtime(started):
    return {**RUNTIME, "service_started_at": {name: started for name in journey.recovery.RECOVERY_RESTART_SERVICES}}


def test_recovery_credit_requires_real_restart_markers_and_specific_readbacks(tmp_path, recovery_project_root):
    raw = complete_recovery_payload(recovery_project_root)
    before = recovery_runtime("2000-01-01T00:00:00+00:00")
    after = recovery_runtime("2001-01-01T00:00:00+00:00")
    state = baseline()
    with patch.object(journey, "observe_recovery_readbacks", return_value={
            "job_inventory": state["job_inventory"], "local_persistence": state["local_persistence"],
            "application_recovered": True}):
        bound = bind_test_recovery(tmp_path, state, raw, before, after)
    assert bound["recovery_artifact_sha256"] == hashlib.sha256((tmp_path / "compose-recovery.json").read_bytes()).hexdigest()
    assert bound["completed_at_utc"] == raw["timestamp"]
    assert bound["source"] == SOURCE
    assert all(bound[key] == IDENTITY[key] for key in IDENTITY)
    assert {row["step"] for row in bound["acceptance_observations"] if row["status"] == "PASS"} == set(range(54, 59))


def test_v4_recovery_receipt_preserves_601_job_manifest_and_schema_neutral_check(tmp_path, recovery_project_root):
    state = baseline()
    state["job_inventory"] = complete_inventory()
    raw = complete_recovery_payload(recovery_project_root)
    raw["public_job_inventory_recovery"] = journey.recovery.compare_public_job_inventory(
        state, state["job_inventory"], state["job_inventory"])
    with patch.object(journey, "observe_recovery_readbacks", return_value={
            "job_inventory": state["job_inventory"], "local_persistence": state["local_persistence"],
            "application_recovered": True}):
        bound = bind_test_recovery(tmp_path, state, raw,
            recovery_runtime("2000-01-01T00:00:00+00:00"), recovery_runtime("2001-01-01T00:00:00+00:00"))
    row = next(row for row in bound["acceptance_observations"] if row["step"] == 55)
    assert row["status"] == "PASS"
    assert {check["name"] for check in row["checks"]} == {"same_profile_job_inventory_preserved"}
    assert bound["public_job_inventory_recovery"]["job_count"] == 601


@pytest.mark.parametrize("field", ["schema_version", "profile_version", "snapshot_sha256"])
@pytest.mark.parametrize("mutation", ["missing", "changed"])
def test_v4_raw_recovery_summary_requires_exact_snapshot_fields(tmp_path, field, mutation, recovery_project_root):
    state = baseline()
    state["job_inventory"] = complete_inventory()
    raw = complete_recovery_payload(recovery_project_root)
    raw["public_job_inventory_recovery"] = {"result": "PASS", **{
        key: state["job_inventory"][key] for key in (
            "schema_version", "profile_version", "snapshot_sha256", "profile_id", "job_count", "source_copy_count", "sha256")}}
    if mutation == "missing":
        raw["public_job_inventory_recovery"].pop(field)
    else:
        raw["public_job_inventory_recovery"][field] = 3 if field == "schema_version" else "c" * 64
    with patch.object(journey, "observe_recovery_readbacks", return_value={
            "job_inventory": state["job_inventory"], "local_persistence": state["local_persistence"],
            "application_recovered": True}), pytest.raises(ValueError, match="inventory receipt"):
        bind_test_recovery(tmp_path, state, raw,
            recovery_runtime("2000-01-01T00:00:00+00:00"), recovery_runtime("2001-01-01T00:00:00+00:00"))


def test_imported_v4_bound_recovery_rechecks_raw_snapshot_binding(tmp_path, recovery_project_root):
    state = baseline()
    state["job_inventory"] = complete_inventory()
    raw = complete_recovery_payload(recovery_project_root)
    raw["public_job_inventory_recovery"] = {"result": "PASS", **{
        key: state["job_inventory"][key] for key in (
            "schema_version", "profile_version", "snapshot_sha256", "profile_id", "job_count", "source_copy_count", "sha256")}}
    with patch.object(journey, "observe_recovery_readbacks", return_value={
            "job_inventory": state["job_inventory"], "local_persistence": state["local_persistence"],
            "application_recovered": True}):
        bound = bind_test_recovery(tmp_path, state, raw,
            recovery_runtime("2000-01-01T00:00:00+00:00"), recovery_runtime("2001-01-01T00:00:00+00:00"))
    raw["public_job_inventory_recovery"]["snapshot_sha256"] = "c" * 64
    path = tmp_path / "compose-recovery.json"
    emit(path, raw)
    bound["recovery_artifact_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    bound["public_job_inventory_recovery"] = raw["public_job_inventory_recovery"]
    with pytest.raises(ValueError, match="inventory receipt"):
        journey._validate_bound_recovery(bound, state, tmp_path)


@pytest.mark.parametrize("version", [3, 4])
@pytest.mark.parametrize("field", ["job_count", "source_copy_count"])
def test_recovery_inventory_receipt_rejects_boolean_counts(version, field):
    state = baseline()
    if version == 4:
        state["job_inventory"] = complete_inventory(1)
    summary = journey.recovery.compare_public_job_inventory(state, state["job_inventory"], state["job_inventory"])
    summary[field] = bool(summary[field])
    with pytest.raises(ValueError, match="inventory receipt"):
        journey._validate_recovery_inventory_receipt(summary, state)


def test_legacy_recovery_overall_pass_does_not_fabricate_54_to_58(tmp_path, recovery_project_root):
    with patch.object(journey, "observe_recovery_readbacks") as observe:
        bound = bind_test_recovery(tmp_path, baseline(), recovered(recovery_project_root), RUNTIME, RUNTIME)
    observe.assert_not_called()
    assert {row["status"] for row in bound["acceptance_observations"]} == {"NOT_RUN"}


def test_step55_nested_not_run_is_not_promoted_by_persistence_pass(tmp_path, recovery_project_root):
    raw = complete_recovery_payload(recovery_project_root)
    raw["public_job_inventory_recovery"] = {"result": "NOT_RUN"}
    state = baseline()
    with patch.object(journey, "observe_recovery_readbacks", return_value={
            "job_inventory": state["job_inventory"], "local_persistence": state["local_persistence"],
            "application_recovered": True}):
        bound = bind_test_recovery(tmp_path, state, raw,
            recovery_runtime("2000-01-01T00:00:00+00:00"), recovery_runtime("2001-01-01T00:00:00+00:00"))
    by_step = {row["step"]: row for row in bound["acceptance_observations"]}
    assert by_step[55]["status"] == "NOT_RUN"
    assert by_step[56]["status"] == by_step[57]["status"] == by_step[58]["status"] == "PASS"


def test_restart_marker_or_fresh_inventory_drift_cannot_earn_pass(tmp_path, recovery_project_root):
    raw = complete_recovery_payload(recovery_project_root)
    state = baseline()
    readbacks = {"job_inventory": state["job_inventory"], "local_persistence": state["local_persistence"],
                 "application_recovered": True}
    runtime = recovery_runtime("2000-01-01T00:00:00+00:00")
    with patch.object(journey, "observe_recovery_readbacks", return_value=readbacks):
        bound = bind_test_recovery(tmp_path, state, raw, runtime, runtime)
    assert next(row for row in bound["acceptance_observations"] if row["step"] == 54)["status"] != "PASS"
    assert not any(row["status"] == "PASS" for row in bound["acceptance_observations"])
    changed = {**readbacks, "job_inventory": inventory(("different-job",))}
    with patch.object(journey, "observe_recovery_readbacks", return_value=changed), pytest.raises(ValueError):
        bind_test_recovery(tmp_path, state, raw, runtime, runtime)


def bind_test_recovery(tmp_path, state, raw, before, after):
    path = tmp_path / "compose-recovery.json"
    emit(path, raw)
    return journey.bind_recovery_evidence(state, path, RUN_ID, TARGET, before, after)


def monitor_preparation(state):
    now = journey.datetime.now(timezone.utc)
    binding = {"profile_id": state["profile_id"], "source_id": "company-source-1",
               "source_version": "a" * 64, "revision": 1, "enabled": True,
               "poll_interval": 300, "external_submission_enabled": False,
               "operation_id": "monitor-before", "completed_operation_id": "monitor-before",
               "next_due": (now + timedelta(seconds=300)).isoformat()}
    operation = {"id": "monitor-before", "state": "COMPLETED", "attempt_count": 1,
                 "started_at": now.isoformat(), "completed_at": now.isoformat(),
                 "params": {"fixture_source_id": "company-source-1", "profile_id": state["profile_id"]}}
    return {**IDENTITY, "source": SOURCE, "acceptance_run_id": RUN_ID, "result": "PARTIAL",
            "stage": "prepare", "stage_result": "PASS", "timestamp": now.isoformat(),
            "baseline_sha256": journey.digest(state), "external_submission_enabled": False,
            "monitoring_binding": binding, "monitoring_context": {"source_id": "company-source-1"},
            "refresh_operation": operation,
            "refresh_receipt": {"kind": "PUBLIC_COMPLETED_OPERATION_POINTER", "profile_id": state["profile_id"],
                                "source_id": "company-source-1", "operation_id": "monitor-before"},
            "job_inventory": state["job_inventory"], "local_persistence": state["local_persistence"], "observations": []}


def monitor_after_artifact(state, prep, receipt):
    value = copy.deepcopy(prep)
    value.update(stage="after_restart", timestamp=journey.utc_now(), preparation_sha256=journey.digest(prep),
                 recovery_evidence_sha256=journey.digest(receipt))
    value["monitoring_binding"].update(operation_id="monitor-after", completed_operation_id="monitor-after",
                                      next_due=(journey.datetime.now(timezone.utc) + timedelta(seconds=300)).isoformat())
    value["refresh_operation"].update(id="monitor-after", started_at=journey.utc_now(), completed_at=journey.utc_now())
    value["refresh_operation"]["params"].update(predecessor_operation_id="monitor-before", scheduled_for=prep["monitoring_binding"]["next_due"])
    value["refresh_receipt"]["operation_id"] = "monitor-after"
    value["observations"] = [{"step": step, "status": "PASS", "observable_result": "Bound natural scheduled operation observed",
        "evidence_kind": "CONTROLLED_FIXTURE", "source_commit": SOURCE["commit"], "run_id": RUN_ID,
        "continuity": dict(IDENTITY), "checks": [{"name": name, "passed": True} for name in sorted(journey.REQUIRED_CHECKS[step])]}
        for step in (59, 60)]
    return value


def test_monitoring_is_opt_in_and_hooks_bracket_actual_recovery(tmp_path, recovery_project_root):
    clock = [datetime.now(timezone.utc)]
    initial_time = clock[0]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]
    events = []
    retained = {}
    def prepare(url, state, path, **kwargs):
        events.append("prepare")
        retained["baseline"] = copy.deepcopy(state)
        retained["preparation"] = monitor_preparation(state)
        emit(path, retained["preparation"])
    def raw_recovery(path, output, *args):
        events.append("recovery")
        candidate = json.loads(Path(path).read_text())
        assert "monitoring_preparation" in candidate
        assert candidate["monitoring_preparation"]["artifact_sha256"] == hashlib.sha256((tmp_path / "monitor_prepare.json").read_bytes()).hexdigest()
        clock[0] += timedelta(seconds=10)
        emit(output, complete_recovery_payload(recovery_project_root))
    def after(url, state, preparation, path, **kwargs):
        events.append("after")
        assert state == retained["baseline"] and preparation == retained["preparation"]
        receipt = kwargs["recovery_evidence"]
        assert receipt["recovery_artifact_sha256"] == hashlib.sha256(Path(receipt["recovery_artifact_path"]).read_bytes()).hexdigest()
        clock[0] = journey._instant(preparation["monitoring_binding"]["next_due"]) + timedelta(seconds=1)
        emit(path, monitor_after_artifact(state, preparation, receipt))
    def runtime(*_):
        stamp = initial_time - timedelta(seconds=10) if "recovery" not in events else initial_time + timedelta(seconds=1)
        return recovery_runtime(stamp.isoformat())
    with patch.object(journey, "datetime", Clock), patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", side_effect=runtime), \
            patch.object(journey, "_monitoring_module", return_value=SimpleNamespace(prepare=prepare, after_restart=after)), \
            patch.object(journey.ui_e2e, "run", side_effect=lambda _, path, **kw: emit(path, baseline())), \
            patch.object(journey.recovery, "run", side_effect=raw_recovery), \
            patch.object(journey, "observe_recovery_readbacks", side_effect=lambda _, state: {
                "job_inventory": state["job_inventory"], "local_persistence": state["local_persistence"], "application_recovered": True}):
        report = invoke(tmp_path, monitoring=True)
        restored = journey.JourneyCheckpoint.resume(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET, monitoring=True).payload()
        assert restored["steps"][59]["verification"]["resume_imported"] is True
        assert restored["steps"][59]["verification"]["executed_at_utc"] == report["steps"][59]["verification"]["executed_at_utc"]
        with (tmp_path / "monitor_prepare.json").open("ab") as stream:
            stream.write(b" ")
        with pytest.raises(ValueError, match="lineage"):
            journey.JourneyCheckpoint.resume(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET, monitoring=True)
    assert events == ["prepare", "recovery", "after"]
    assert all(report["steps"][step - 1]["status"] == "PASS" for step in range(54, 61))
    assert report["result"] == "PARTIAL"
    assert json.loads((tmp_path / "ui.json").read_text()) == retained["baseline"]


def test_monitoring_prepare_failure_stops_before_recovery(tmp_path):
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey, "_monitoring_module", return_value=SimpleNamespace(
                prepare=lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("controlled failure")))), \
            patch.object(journey.ui_e2e, "run", side_effect=lambda _, path, **kw: emit(path, baseline())), \
            patch.object(journey.recovery, "run") as recovery:
        with pytest.raises(RuntimeError):
            invoke(tmp_path, monitoring=True)
    recovery.assert_not_called()
    assert json.loads((tmp_path / "journey.json").read_text())["segments"]["monitor_prepare"]["status"] == "FAIL"


def application_stage_artifact(step=44):
    artifact = baseline()
    row = observation(step)
    row["checks"] = [{"name": name, "passed": True} for name in sorted(journey.REQUIRED_CHECKS[step])]
    row["continuity"] = {"profile_id": IDENTITY["profile_id"], "application_id": IDENTITY["application_id"], "job_id": "mock-job-1"}
    if step in {41, 42}:
        row["continuity"]["document_id"] = "resume-1" if step == 41 else "letter-1"
    artifact["acceptance_observations"] = [row]
    artifact["runtime_identity"] = {key: RUNTIME[key] for key in ("source_manifest_sha256", "images")}
    artifact["stage_lineage"] = [{"step": step, "operation_kind": "APPLY_MOCK", "operation_id": "paused-operation",
        "request_id": "paused-request", "profile_id": IDENTITY["profile_id"],
        "application_id": IDENTITY["application_id"], "job_id": "mock-job-1"}]
    return artifact


def test_stage_lineage_preserves_earlier_operation_without_replacing_final_submit(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)
    artifact = application_stage_artifact()
    checkpoint.binding.update(runtime=RUNTIME, frontend_build={"status": "PASS"})
    checkpoint.complete_segment("ui", artifact, "a" * 64)
    report = checkpoint.payload()
    assert report["continuity"]["operation_id"] == IDENTITY["operation_id"]
    assert report["stage_lineage"][0]["operation_id"] == "paused-operation"
    assert report["steps"][43]["verification"]["stage_lineage"] == artifact["stage_lineage"][0]
    assert report["steps"][43]["status"] == "PASS"


@pytest.mark.parametrize("field,value", [("application_id", "other-app"), ("profile_id", "other-profile"),
    ("job_id", "browse-job-1"), ("operation_id", "https://private"), ("operation_kind", "PREPARE"), ("step", True)])
def test_stage_lineage_rejects_scope_and_operation_drift(field, value):
    artifact = application_stage_artifact()
    artifact["stage_lineage"][0][field] = value
    with pytest.raises(ValueError, match="lineage"):
        journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID, source=SOURCE, identity=journey._identity(artifact))


@pytest.mark.parametrize("step", range(36, 54))
def test_application_stages_require_actual_stage_lineage(step):
    artifact = application_stage_artifact(step)
    artifact.pop("stage_lineage")
    with pytest.raises(ValueError, match="lineage"):
        journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID, source=SOURCE, identity=journey._identity(artifact))


def application_receipt_artifact(step):
    artifact = application_stage_artifact(step)
    stage = artifact["stage_lineage"][0]
    stage["operation_id"] = "8" * 64
    if step == 36:
        stage["operation_kind"] = "PREPARE"
        artifact["acceptance_observations"][0]["continuity"]["document_ids"] = ["resume-1", "letter-1"]
        artifact["prepared_document_pair"] = {key: stage[key] for key in ("profile_id", "application_id", "job_id")}
        artifact["prepared_document_pair"].update(profile_version="c" * 64, document_version=1,
            documents={"resume": "resume-1", "cover-letter": "letter-1"})
    else:
        artifact.update(operation_id=stage["operation_id"], request_id=stage["request_id"])
        artifact["application_audit_trace"] = {"run_id": RUN_ID, "source_commit": SOURCE["commit"],
            "profile_id": stage["profile_id"], "application_id": stage["application_id"], "events": [
                {"id": str(index) * 32, "type": kind, "timestamp": f"2026-11-26T14:00:0{4-index}+00:00",
                 "application_id": stage["application_id"], "index": index}
                for index, kind in enumerate(("APPLICATION_STATUS_REPORTED", "APPLICATION_CONFIRMED",
                                              "APPLICATION_SUBMITTED"), 1)]}
    return artifact


def application_receipt_rows(artifact):
    return journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID,
                                         source=SOURCE, identity=journey._identity(artifact))


def test_step34_stores_exact_producer_comparison_witness_in_verification(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)
    artifact = resume_comparison_artifact()
    artifact["acceptance_observations"].extend(scoped_observation(step) for step in (33, 35))
    checkpoint.binding["frontend_build"] = {"status": "PASS"}
    checkpoint.complete_segment("ui", artifact, "a" * 64)
    rows = checkpoint.payload()["steps"]
    for step in (33, 34, 35):
        assert rows[step - 1]["status"] == "PASS"
        assert (journey.RESUME_COMPARISON_RECEIPT in rows[step - 1]["verification"]) is (step == 34)
    assert rows[33]["verification"][journey.RESUME_COMPARISON_RECEIPT] == artifact[journey.RESUME_COMPARISON_RECEIPT]


@pytest.mark.parametrize("change", [
    "empty-receipt", "empty-documents", "empty-omission", "wrong-profile", "wrong-application",
    "wrong-job", "wrong-document", "swapped-roles", "same-version", "reversed-versions", "same-hash", "invalid-version",
    "bad-profile-version", "wrong-omission", "raw-omission-text",
])
def test_step34_rejects_malformed_or_conflicting_witness(change):
    artifact = resume_comparison_artifact()
    field = journey.RESUME_COMPARISON_RECEIPT
    receipt = artifact[field]
    documents = receipt["documents"]
    base, tailored = documents["base"], documents["tailored"]
    if change == "empty-receipt":
        artifact[field] = {}
    elif change == "empty-documents":
        receipt["documents"] = {}
    elif change == "empty-omission":
        receipt["omitted"] = {}
    elif change in {"wrong-profile", "wrong-application", "wrong-job"}:
        receipt[change.removeprefix("wrong-") + "_id"] = "unrelated"
    elif change == "wrong-document":
        tailored["id"] = "letter-1"
    elif change == "swapped-roles":
        documents["base"], documents["tailored"] = tailored, base
    elif change == "same-version":
        tailored["version"] = base["version"]
    elif change == "reversed-versions":
        base["version"], tailored["version"] = tailored["version"], base["version"]
    elif change == "same-hash":
        tailored["sha256"] = base["sha256"]
    elif change == "invalid-version":
        base["version"] = True
    elif change == "bad-profile-version":
        base["profile_version"] = "not-a-hash"
    elif change == "wrong-omission":
        receipt["omitted"]["text_sha256"] = hashlib.sha256(b"Python").hexdigest()
    elif change == "raw-omission-text":
        receipt["omitted"]["text"] = "SQL"
    with pytest.raises(ValueError, match="Criterion 34"):
        application_receipt_rows(artifact)


@pytest.mark.parametrize("step", [34, 36, 53])
def test_application_receipt_is_required_even_when_legacy_booleans_are_true(step):
    artifact = resume_comparison_artifact() if step == 34 else application_receipt_artifact(step)
    artifact.pop(journey.UI_RECEIPTS[step])
    with pytest.raises(ValueError, match=f"Criterion {step}"):
        application_receipt_rows(artifact)


@pytest.mark.parametrize("step", [34, 36, 53])
def test_resume_withholds_credit_for_historical_missing_receipt_without_rewriting_it(tmp_path, step):
    journey_path = tmp_path / "journey.json"
    ui_path = tmp_path / "ui.json"
    checkpoint = journey.JourneyCheckpoint.create(journey_path, RUN_ID, SOURCE, TARGET)
    state = resume_comparison_artifact() if step == 34 else application_receipt_artifact(step)
    field = journey.UI_RECEIPTS[step]
    state.pop(field)
    state["acceptance_observations"].append({**observation(4),
        "continuity": {key: state[key] for key in IDENTITY}})
    emit(ui_path, state)
    before = ui_path.read_bytes()
    saved = checkpoint.payload()
    saved.update(runtime=RUNTIME, frontend_build={"status": "PASS"})
    saved["segments"]["ui"] = {"status": "COMPLETE", "artifact": "ui.json", "sha256": hashlib.sha256(before).hexdigest()}
    emit(journey_path, saved)
    result = journey.JourneyCheckpoint.resume(journey_path, RUN_ID, SOURCE, TARGET).payload()
    restored = result["steps"][step - 1]
    assert restored["status"] == "PARTIAL" and restored["producer_status"] == "PASS"
    assert restored["credit_withheld"] == ("RESUME_COMPARISON_RECEIPT_NOT_RECORDED" if step == 34
                                           else "APPLICATION_RECEIPT_NOT_RECORDED")
    assert restored["verification"]["resume_imported"] is True
    assert result["steps"][3]["status"] == "PASS"
    assert ui_path.read_bytes() == before

    state[field] = None  # A corrupt present receipt must never use the legacy path.
    emit(ui_path, state)
    saved["segments"]["ui"]["sha256"] = hashlib.sha256(ui_path.read_bytes()).hexdigest()
    emit(journey_path, saved)
    with pytest.raises(ValueError, match=f"Criterion {step}"):
        journey.JourneyCheckpoint.resume(journey_path, RUN_ID, SOURCE, TARGET)


def test_step36_prepared_pair_and_revision_are_preserved_in_verification(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)
    artifact = application_receipt_artifact(36)
    checkpoint.binding.update(runtime=RUNTIME, frontend_build={"status": "PASS"})
    checkpoint.complete_segment("ui", artifact, "a" * 64)
    row = checkpoint.payload()["steps"][35]
    assert row["status"] == "PASS"
    assert row["verification"]["prepared_document_pair"] == artifact["prepared_document_pair"]
    assert row["verification"]["stage_lineage"]["operation_kind"] == "PREPARE"
    assert row["observation"]["continuity"]["document_ids"] == ["resume-1", "letter-1"]
    assert checkpoint.payload()["steps"][52]["status"] == "NOT_RUN"


def test_step36_accepts_exact_ui_producer_document_pair():
    producer = getattr(journey.ui_e2e, "prepared_document_pair", None)
    if producer is None:
        pytest.skip("Requires isolated cb0f3900 producer dependency")
    artifact = application_receipt_artifact(36)
    receipt = artifact["prepared_document_pair"]
    pins = {key: receipt[key] for key in ("profile_id", "application_id", "job_id")}
    documents = [{**pins, "kind": kind, "id": document, "version": receipt["document_version"],
                  "profile_version": receipt["profile_version"]} for kind, document in receipt["documents"].items()]
    application = {**pins, "id": receipt["application_id"],
                   "profile_version": receipt["profile_version"], "document_version": receipt["document_version"]}
    receipt["documents"] = producer(application, documents, **pins)
    assert application_receipt_rows(artifact)[0]["status"] == "PASS"


@pytest.mark.parametrize("change", ["application", "profile", "job", "missing-document", "duplicate-document", "swapped-kind",
    "different-document", "receipt-extra", "zero-version", "bool-version", "invalid-profile-version", "wrong-stage",
    "unbound-operation", "no-row-pair", "wrong-row-order", "unread-document",
    "missing-receipt", "empty-receipt", "non-digest-profile-version", "uppercase-profile-version",
    "short-profile-version", "nonhex-profile-version", "non-string-profile-version"])
def test_step36_rejects_unbound_or_tampered_prepared_pair(change):
    artifact = application_receipt_artifact(36)
    pair = artifact["prepared_document_pair"]
    docs = pair["documents"]
    continuity = artifact["acceptance_observations"][0]["continuity"]
    if change == "application": pair["application_id"] = "other-application"
    if change == "profile": pair["profile_id"] = "other-profile"
    if change == "job": pair["job_id"] = "browse-job-1"
    if change == "missing-document": docs.pop("cover-letter")
    if change == "duplicate-document": docs["cover-letter"] = docs["resume"]
    if change == "swapped-kind": docs["resume"], docs["cover-letter"] = docs["cover-letter"], docs["resume"]
    if change == "different-document": docs["resume"] = "base-1"
    if change == "receipt-extra": pair["payload"] = {"private": True}
    if change == "zero-version": pair["document_version"] = 0
    if change == "bool-version": pair["document_version"] = True
    if change == "invalid-profile-version": pair["profile_version"] = " "
    if change == "missing-receipt": artifact.pop("prepared_document_pair")
    if change == "empty-receipt": pair.clear()
    if change == "non-digest-profile-version": pair["profile_version"] = "not-a-digest"
    if change == "uppercase-profile-version": pair["profile_version"] = "C" * 64
    if change == "short-profile-version": pair["profile_version"] = "c" * 63
    if change == "nonhex-profile-version": pair["profile_version"] = "g" * 64
    if change == "non-string-profile-version": pair["profile_version"] = 7
    if change == "wrong-stage": artifact["stage_lineage"][0]["operation_kind"] = "APPLY_MOCK"
    if change == "unbound-operation": artifact["stage_lineage"][0]["operation_id"] = "not-a-sha"
    if change == "no-row-pair": continuity.pop("document_ids")
    if change == "wrong-row-order": continuity["document_ids"].reverse()
    if change == "unread-document": artifact["application_document_ids"].remove("letter-1")
    with pytest.raises(ValueError, match="Criterion 36|continuity"):
        application_receipt_rows(artifact)


def test_step53_fails_closed_before_exact_audit_helper_is_installed(monkeypatch):
    monkeypatch.setitem(sys.modules, "cli.acceptance_audit", None)
    with pytest.raises(ValueError, match="exact application audit trace validator"):
        application_receipt_rows(application_receipt_artifact(53))


@pytest.mark.parametrize("change", ["other-operation", "non-producer-operation", "unrelated-document"])
def test_step53_requires_final_submit_lineage_before_loading_audit_helper(change):
    artifact = application_receipt_artifact(53)
    if change == "other-operation":
        artifact["stage_lineage"][0]["operation_id"] = "7" * 64
    if change == "non-producer-operation":
        artifact["stage_lineage"][0]["operation_id"] = artifact["operation_id"] = "not-a-sha"
    if change == "unrelated-document":
        artifact["acceptance_observations"][0]["continuity"]["document_id"] = "resume-1"
    with pytest.raises(ValueError, match="Criterion 53|lineage"):
        application_receipt_rows(artifact)


def test_step53_accepts_exact_producer_trace_and_keeps_other_steps_unobserved(tmp_path):
    producer = pytest.importorskip("cli.acceptance_audit").application_audit_trace
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)
    artifact = application_receipt_artifact(53)
    trace = artifact["application_audit_trace"]
    events = [{key: value for key, value in event.items() if key != "index"} for event in trace["events"]]
    events.insert(1, {**events[0], "application_id": "other-application"})
    trace = producer({"profile_id": trace["profile_id"], "events": events},
                     **{key: value for key, value in trace.items() if key != "events"})
    artifact["application_audit_trace"] = trace
    checkpoint.binding.update(runtime=RUNTIME, frontend_build={"status": "PASS"})
    checkpoint.complete_segment("ui", artifact, "a" * 64)
    rows = checkpoint.payload()["steps"]
    assert rows[52]["status"] == "PASS"
    assert rows[52]["verification"]["application_audit_trace"] == trace
    assert [item["index"] for item in trace["events"]] == [0, 2, 3]
    assert rows[35]["status"] == rows[51]["status"] == "NOT_RUN"


@pytest.mark.parametrize("change", ["run", "source", "profile", "application", "event-application", "missing-event", "duplicate-id",
    "reordered", "wrong-type", "non-utc", "same-time", "same-index", "index-overflow", "bool-index", "private-field", "trace-extra"])
def test_step53_rejects_tampered_trace_using_exact_producer_validator(change):
    pytest.importorskip("cli.acceptance_audit")
    artifact = application_receipt_artifact(53)
    trace = artifact["application_audit_trace"]
    events = trace["events"]
    if change == "run": trace["run_id"] = "other-run"
    if change == "source": trace["source_commit"] = "9" * 40
    if change == "profile": trace["profile_id"] = "other-profile"
    if change == "application": trace["application_id"] = "other-application"
    if change == "event-application": events[1]["application_id"] = "other-application"
    if change == "missing-event": events.pop()
    if change == "duplicate-id": events[1]["id"] = events[0]["id"]
    if change == "reordered": events.reverse()
    if change == "wrong-type": events[1]["type"] = "APPLICATION_PREPARED"
    if change == "non-utc": events[0]["timestamp"] = "2026-11-26T15:00:03+01:00"
    if change == "same-time": events[0]["timestamp"] = events[1]["timestamp"]
    if change == "same-index": events[0]["index"] = events[1]["index"]
    if change == "index-overflow": events[2]["index"] = 100
    if change == "bool-index": events[0]["index"] = True
    if change == "private-field": events[0]["answer"] = "fixture-only"
    if change == "trace-extra": trace["raw"] = []
    with pytest.raises(ValueError, match="Criterion 53"):
        application_receipt_rows(artifact)


@pytest.mark.parametrize("step", [41, 42])
def test_upload_observations_require_document_identity(step):
    artifact = application_stage_artifact(step)
    artifact["acceptance_observations"][0]["continuity"].pop("document_id")
    with pytest.raises(ValueError, match="continuity"):
        journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID, source=SOURCE, identity=journey._identity(artifact))


def test_application_credit_requires_runtime_identity_and_final_lineage_matches_submit(tmp_path):
    artifact = application_stage_artifact()
    artifact.pop("runtime_identity")
    with pytest.raises(ValueError, match="runtime"):
        journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID, source=SOURCE, identity=journey._identity(artifact))
    artifact = application_stage_artifact(49)
    with pytest.raises(ValueError, match="lineage"):
        journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID, source=SOURCE, identity=journey._identity(artifact))
    artifact = application_stage_artifact()
    artifact["runtime_identity"] = {**artifact["runtime_identity"], "images": {"api": "sha256:" + "0" * 64}}
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)
    checkpoint.binding["runtime"] = RUNTIME
    artifact["timestamp"] = journey.utc_now()
    with pytest.raises(ValueError, match="runtime"):
        checkpoint.complete_segment("ui", artifact, "a" * 64)


def test_runtime_identity_is_passed_only_to_compatible_ui_producer():
    captured = {}
    def producer(*args, acceptance_run_id=None, runtime_identity=None):
        captured.update(run_id=acceptance_run_id, runtime_identity=runtime_identity)
    runtime = {key: RUNTIME[key] for key in ("source_manifest_sha256", "images")}
    journey._invoke(producer, (), RUN_ID, runtime_identity=runtime)
    assert captured == {"run_id": RUN_ID, "runtime_identity": runtime}
    journey._invoke(lambda: None, (), RUN_ID, runtime_identity=runtime)


@pytest.mark.parametrize("mutation", ["run", "source", "baseline", "preparation", "receipt", "early", "same-operation", "missed-due", "documents"])
def test_monitoring_rejects_stale_or_mismatched_proof(mutation):
    state = baseline()
    prep = monitor_preparation(state)
    prep["monitoring_binding"]["next_due"] = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    prep["timestamp"] = (datetime.now(timezone.utc) - timedelta(seconds=20)).isoformat()
    receipt = {"completed_at_utc": (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()}
    after = monitor_after_artifact(state, prep, receipt)
    if mutation == "run": after["acceptance_run_id"] = "other-run"
    if mutation == "source": after["source"] = {**SOURCE, "commit": "c" * 40}
    if mutation == "baseline": after["baseline_sha256"] = "0" * 64
    if mutation == "preparation": after["preparation_sha256"] = "0" * 64
    if mutation == "receipt": after["recovery_evidence_sha256"] = "0" * 64
    if mutation == "early": after["refresh_operation"]["started_at"] = receipt["completed_at_utc"]
    if mutation == "same-operation": after["refresh_operation"]["id"] = prep["refresh_operation"]["id"]
    if mutation == "missed-due": receipt["completed_at_utc"] = journey.utc_now(); after["recovery_evidence_sha256"] = journey.digest(receipt)
    if mutation == "documents": after["local_persistence"] = copy.deepcopy(after["local_persistence"]); after["local_persistence"]["domains"]["cover_letters"]["sha256"] = "b" * 64
    with pytest.raises(ValueError):
        journey.validate_monitoring_result("monitor_after", after, state, RUN_ID, preparation=prep, recovery_evidence=receipt)


def test_bound_recovery_rejects_modified_actual_raw_bytes(tmp_path, recovery_project_root):
    state = baseline()
    bound = bind_test_recovery(tmp_path, state, recovered(recovery_project_root), RUNTIME, RUNTIME)
    assert journey._validate_bound_recovery(bound, state, tmp_path) == bound
    with (tmp_path / "compose-recovery.json").open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(ValueError, match="raw artifact"):
        journey._validate_bound_recovery(bound, state, tmp_path)


def test_default_run_never_loads_monitoring_and_requires_explicit_boolean(tmp_path, recovery_project_root):
    with patch.object(journey, "_monitoring_module") as module, \
            patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", side_effect=lambda _, path, **kw: emit(path, baseline())), \
            patch.object(journey.recovery, "run", side_effect=lambda _, path, *args: emit(path, recovered(recovery_project_root))):
        report = invoke(tmp_path)
        module.assert_not_called()
        assert set(report["segments"]) == {"ui", "recovery"}
        with pytest.raises(ValueError, match="boolean"):
            invoke(tmp_path, monitoring="true")


def startup_receipt_and_runtime():
    services = journey.recovery.RECOVERY_RESTART_SERVICES
    created = "2026-11-06T00:00:01+00:00"
    started = "2026-11-06T00:00:02+00:00"
    runtime = {**RUNTIME, "images": {name: "sha256:" + "e" * 64 for name in services},
        "containers": {name: name + "-container" for name in services},
        "service_started_at": {name: started for name in services},
        "container_created_at": {name: created for name in services},
        "health": {name: {"status": "running", "health": "healthy"} for name in services},
        "migration": {"container_id": "migrate-container", "status": "exited", "exit_code": 0,
            "created_at": created, "finished_at_utc": started, "image_id": "sha256:" + "e" * 64}}
    receipt = {"schema_version": 1, "result": "PASS", "source": SOURCE, "acceptance_run_id": RUN_ID,
        "target": TARGET, "started_at_utc": "2026-11-06T00:00:00+00:00",
        "completed_at_utc": "2026-11-06T00:00:03+00:00", "preexisting_container_ids": [], "preexisting_volume_ids": [],
        "command": ["docker", "compose", "--project-name", TARGET["project_name"], "-f", "compose.yml", "up", "-d", "--no-build"],
        "command_exit_code": 0, **{key: copy.deepcopy(runtime[key]) for key in
            ("images", "containers", "service_started_at", "container_created_at", "health", "migration")}}
    return receipt, runtime


def test_startup_requires_actual_initial_creation_migration_and_ready_stack():
    receipt, runtime = startup_receipt_and_runtime()
    row = journey.validate_startup_receipt(receipt, SOURCE, RUN_ID, TARGET, runtime)
    assert row["step"] == 1 and row["status"] == "PASS"
    assert {check["name"] for check in row["checks"]} == journey.REQUIRED_CHECKS[1]


@pytest.mark.parametrize("change", ["prior-container", "prior-volume", "old-created", "restarted", "migration", "image", "run", "target", "source", "command", "compose-files", "duplicate-project", "schema"])
def test_startup_rejects_reused_or_unready_runtime(change):
    receipt, runtime = startup_receipt_and_runtime()
    if change == "prior-container": receipt["preexisting_container_ids"] = ["already-there"]
    if change == "prior-volume": receipt["preexisting_volume_ids"] = ["already-there"]
    if change == "old-created": runtime["container_created_at"]["api"] = "2026-11-05T00:00:00+00:00"
    if change == "restarted": runtime["service_started_at"]["api"] = journey.utc_now()
    if change == "migration": runtime["migration"]["exit_code"] = 1
    if change == "image": runtime["images"]["api"] = "sha256:" + "0" * 64
    if change == "run": receipt["acceptance_run_id"] = "old-run"
    if change == "target": receipt["target"] = {**TARGET, "port": 18888}
    if change == "source": receipt["source"] = {**SOURCE, "commit": "f" * 40}
    if change == "command": receipt["command"] = ["docker", "compose", "restart"]
    if change == "compose-files": receipt["command"][6] = "other.yml"
    if change == "duplicate-project": receipt["command"][2:2] = ["-p", "mjobs-fixture-aaaaaaaaaaaa"]
    if change == "schema": receipt["schema_version"] = True
    with pytest.raises(ValueError):
        journey.validate_startup_receipt(receipt, SOURCE, RUN_ID, TARGET, runtime)


def test_startup_receipt_is_optional_and_preserved_as_historical_proof_on_resume(tmp_path):
    receipt, runtime = startup_receipt_and_runtime()
    input_path = tmp_path / "actual-startup.json"
    emit(input_path, receipt)
    directory = tmp_path / "evidence"
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=runtime), \
            patch.object(journey, "observe_startup_runtime", return_value=runtime) as observe, \
            patch.object(journey.ui_e2e, "run", side_effect=lambda _, path, **kw: emit(path, baseline())):
        report = invoke(directory, startup_receipt=input_path, stop_after_ui=True)
        assert report["steps"][0]["status"] == "PASS"
        assert report["steps"][0]["verification"]["executed_at_utc"] == receipt["completed_at_utc"]
        resumed = invoke(directory, resume=True, stop_after_ui=True)
        assert observe.call_count == 1
        assert resumed["steps"][0]["verification"]["resume_imported"] is True
        assert (directory / "startup-receipt.json").read_bytes() == input_path.read_bytes()
        with (directory / "startup-receipt.json").open("ab") as stream:
            stream.write(b" ")
        with pytest.raises(ValueError, match="Startup evidence lineage"):
            invoke(directory, resume=True, stop_after_ui=True)


def test_ui_cannot_claim_startup_from_its_numbered_boolean():
    artifact = baseline()
    receipt, runtime = startup_receipt_and_runtime()
    artifact["acceptance_observations"] = [journey.validate_startup_receipt(receipt, SOURCE, RUN_ID, TARGET, runtime)]
    with pytest.raises(ValueError, match="out-of-segment"):
        journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID, source=SOURCE, identity=journey._identity(artifact))


def public_browser_artifact(state, public):
    runtime = {key: RUNTIME[key] for key in ("source_manifest_sha256", "images", "dockerfile_sha256", "frontend_assets")}
    value = {key: public.get(key) for key in (*IDENTITY, "source", "acceptance_run_id", "selected_application_job_id", "observed_real_job_ids",
        "collection_operation_id", "collection_request_id", "source_id", "provider", "execution_scope")}
    value.update(schema_version=1, result="PASS", evidence_kind="PUBLIC_BROWSER_READ_ONLY", timestamp_utc=journey.utc_now(),
        runtime_identity=runtime, runtime_identity_sha256=journey.digest(runtime),
        browser={"loopback_only": True, "get_head_only": True, "external_requests": 0, "page_errors": 0,
                 "blocked_write_attempts": 0, "blocked_write_paths": []},
        baseline_readback={"unchanged": True, "before_sha256": "a" * 64, "after_sha256": "a" * 64, "profile_version": public["profile_version"],
            "selected_application_job_id": public["selected_application_job_id"],
            "selected_application_route_id": public["selected_application_route_id"], "document_ids": state["application_document_ids"]},
        acceptance_observations=[{"step": 11, "status": "PASS", "checks": {"public_jobs_visible_in_same_profile_ui": True}},
                                 {"step": 16, "status": "PASS", "checks": {"source_remote_restriction_visible": True}}])
    value["sha256"] = journey.digest(value)
    return value


def _seal_browser(value):
    value.pop("sha256", None)
    value["sha256"] = hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
    return value


def public_job_list_artifacts(state, provider="wwr", scope="LIVE_PUBLIC_READ_ONLY", *, extra_titles=False, expanded=False):
    public = public_artifact(provider)
    source = public["source_id"]
    first, second = "real-job-1", "real-job-2"
    endpoint = {"wwr": "https://weworkremotely.com/remote-jobs.rss",
                "remotive": "https://remotive.com/api/remote-jobs"}[provider]
    title = "Técnico Platform"
    selected = [(second, "Support Engineer", 2, 91), (first, title, 1, 60)]
    if extra_titles:
        selected[1:1] = [("real-job-3", "Platform Strategist", 3, 82), ("real-job-4", "Data Analyst", 4, 70)]
    if expanded:
        selected = [(f"real-job-{index}", f"Support Engineer {index}", index, 100) for index in range(2, 7)]
        selected.append((first, title, 1, 66.67))
    admitted = sorted(job_id for job_id, _, _, _ in selected)
    public.update(endpoint=endpoint, observed_real_job_ids=admitted, execution_scope=scope,
                  profile_version="c" * 64)
    public["observations"] = [{"job_id": job_id, "source_id": source, "source_endpoint": endpoint,
        "fictional": False, "native_posting_id": native if provider == "remotive" else f"post-{native}",
        "postings": [{"posting_id": f"posting-{native}"}]} for job_id, _, native, _ in selected]
    if expanded:
        for proof, (_, _, _, match_score) in zip(public["observations"], selected, strict=True):
            proof["ranked_match_score"] = match_score
    browser = public_browser_artifact(state, public)
    browser["endpoint"] = endpoint
    browser["observations"] = []
    for (_, name, _, _), proof in zip(selected, public["observations"]):
        native = proof["native_posting_id"]
        detail = {"id": proof["job_id"], "title": name, "company": "Example",
                  "native_posting_id": native, "source_posting_ids": [proof["postings"][0]["posting_id"]]}
        browser["observations"].append({"job_id": proof["job_id"], "source_id": source, "source_endpoint": endpoint,
            "native_posting_id": str(native), "title": name, "company": "Example",
            "selected_job_api_readback_sha256": _seal_browser(detail)["sha256"],
            "checks": {"active_profile_matches": True, "canonical_job_id_bound_to_selected_detail_readback": True,
                       "native_posting_id_bound_to_source_snapshot": True}})
    status = "PASS" if scope == "LIVE_PUBLIC_READ_ONLY" else "NOT_RUN"
    if status == "NOT_RUN":
        for row in browser["acceptance_observations"]:
            row["status"] = status
    ranked = [{"job_id": job_id, "match_score": score} for job_id, _, _, score in selected]
    query_results = [first, second, "real-job-3"] if extra_titles else [first]
    browser["job_list_observation"] = {"schema_version": 1, "source_id": source,
        "admitted_job_ids": list(admitted), "source_scoped_job_ids": list(admitted), "observations": [
            {"step": 12, "status": status, "checks": {"matching_job_visible": True, "nonmatching_job_hidden": True},
             "probe": {"query_sha256": journey.digest("Platform"), "matching_job_id": first,
                       "visible_job_ids": query_results,
                       "excluded_job_ids": [job_id for job_id in admitted if job_id not in query_results]}},
            {"step": 13, "status": status, "checks": {"filtered_job_visible": True, "other_title_hidden": True},
             "probe": {"title_sha256": hashlib.sha256(json.dumps(title, ensure_ascii=False).encode("utf-8")).hexdigest(),
                       "expected_job_ids": [first], "visible_job_ids": [first], "excluded_job_ids": admitted[1:]}},
            {"step": 14, "status": status, "checks": {"match_sort_order": True},
             "ranked_jobs": ranked, "title_sorted_jobs": sorted(copy.deepcopy(ranked), key=lambda row: row["job_id"])},
        ]}
    return public, _seal_browser(browser)


@pytest.mark.parametrize("provider", ["wwr", "remotive"])
@pytest.mark.parametrize("decimal_scores", [False, True])
def test_public_job_list_joins_exact_profile_cohort_for_search_filter_and_match_sort(provider, decimal_scores):
    state = baseline()
    public, browser = public_job_list_artifacts(state, provider)
    if decimal_scores:
        ranking = browser["job_list_observation"]["observations"][2]
        for rows in (ranking["ranked_jobs"], ranking["title_sorted_jobs"]):
            for row in rows:
                if row["match_score"] is not None:
                    row["match_score"] -= 0.25
        browser = _seal_browser(browser)
    joined = journey.join_public_browser(state, public, browser, "a" * 64, "b" * 64, RUNTIME)
    rows = journey.numbered_observations(joined, segment="public_browser", run_id=RUN_ID,
                                         source=SOURCE, identity=journey._identity(state))
    assert [(row["step"], row["status"]) for row in rows] == [(11, "PASS"), (16, "PASS"),
                                                             (12, "PASS"), (13, "PASS"), (14, "PASS")]
    for row in rows[2:]:
        assert row["continuity"] == {"profile_id": state["profile_id"],
            "operation_id": public["collection_operation_id"], "request_id": public["collection_request_id"]}
    assert joined["public_job_list_lineage"]["job_ids"] == public["observed_real_job_ids"]


def test_public_search_requires_all_title_matches_but_allows_extra_text_matches():
    state = baseline()
    public, browser = public_job_list_artifacts(state, extra_titles=True)
    search = browser["job_list_observation"]["observations"][0]
    joined = journey.join_public_browser(state, public, browser, "a" * 64, "b" * 64, RUNTIME)
    assert next(row for row in joined["acceptance_observations"] if row["step"] == 12)["status"] == "PASS"
    # The target is still visible and the legitimate negative is still excluded.
    # Another admitted title match cannot disappear behind those two checks.
    search["probe"]["visible_job_ids"].remove("real-job-3")
    with pytest.raises(ValueError, match="contradicts its bound evidence"):
        journey.join_public_browser(state, public, _seal_browser(browser), "a" * 64, "b" * 64, RUNTIME)
    search.update(status="PARTIAL", checks={"matching_job_visible": False, "nonmatching_job_hidden": True})
    joined = journey.join_public_browser(state, public, _seal_browser(browser), "a" * 64, "b" * 64, RUNTIME)
    assert next(row for row in joined["acceptance_observations"] if row["step"] == 12)["status"] == "PARTIAL"


def test_public_sort_cannot_manufacture_distinct_scores_from_a_tied_title_baseline():
    state = baseline()
    public, browser = public_job_list_artifacts(state)
    sort = browser["job_list_observation"]["observations"][2]
    for row in sort["title_sorted_jobs"]:
        row["match_score"] = 60
    with pytest.raises(ValueError, match="contradicts its bound evidence"):
        journey.join_public_browser(state, public, _seal_browser(browser), "a" * 64, "b" * 64, RUNTIME)
    sort.update(status="PARTIAL", checks={"match_sort_order": False})
    joined = journey.join_public_browser(state, public, _seal_browser(browser), "a" * 64, "b" * 64, RUNTIME)
    assert next(row for row in joined["acceptance_observations"] if row["step"] == 14)["status"] == "PARTIAL"


def test_expanded_public_sort_requires_equal_source_and_browser_score_witnesses():
    state = baseline()
    public, browser = public_job_list_artifacts(state, expanded=True)
    joined = journey.join_public_browser(state, public, browser, "a" * 64, "b" * 64, RUNTIME)
    assert next(row for row in joined["acceptance_observations"] if row["step"] == 14)["status"] == "PASS"

    public["observations"][-1]["ranked_match_score"] = 50
    with pytest.raises(ValueError, match="contradicts its bound evidence"):
        journey.join_public_browser(state, public, browser, "a" * 64, "b" * 64, RUNTIME)

    del public["observations"][-1]["ranked_match_score"]
    with pytest.raises(ValueError, match="Real public jobs must remain distinct"):
        journey.join_public_browser(state, public, browser, "a" * 64, "b" * 64, RUNTIME)


@pytest.mark.parametrize("change", ["source-id", "endpoint", "profile", "profile-version", "inventory-version",
    "malformed-profile-version", "submission-enabled", "operation", "source-policy",
    "job-substitution", "scoped-duplicate", "native-id", "posting", "card-title", "missing-card", "bad-query",
    "forged-search-negative", "query-outside-cohort", "filter-expected", "filter-outside-cohort", "wrong-rank-order",
    "wrong-source-order", "increasing-score", "score-tie", "bool-score", "duplicate-step", "fake-status",
    "missing-title-baseline", "wrong-title-order", "incomplete-title-baseline", "title-score-drift",
    "title-null-vs-integer", "title-bool-score", "title-extra-field"])
def test_public_job_list_rejects_resealed_unbound_or_contradictory_receipts(change):
    state = baseline()
    public, browser = public_job_list_artifacts(state)
    receipt = browser["job_list_observation"]
    search, title, sort = receipt["observations"]
    if change == "source-id": receipt["source_id"] = "different-source"
    if change == "endpoint": browser["endpoint"] = "https://example.invalid"
    if change == "profile": browser["profile_id"] = public["profile_id"] = "other-profile"
    if change == "profile-version": browser["baseline_readback"]["profile_version"] = "other-version"
    if change == "inventory-version": state["job_inventory"]["profile_version"] = "d" * 64
    if change == "malformed-profile-version": browser["baseline_readback"]["profile_version"] = public["profile_version"] = 1
    if change == "submission-enabled": public["external_submission_enabled"] = True
    if change == "operation": browser["collection_operation_id"] = "different-operation"
    if change == "source-policy": public["source_policy_sha256"] = "different-policy"
    if change == "job-substitution": receipt["admitted_job_ids"][0] = "mock-job-1"
    if change == "scoped-duplicate": receipt["source_scoped_job_ids"][0] = receipt["source_scoped_job_ids"][1]
    if change == "native-id": browser["observations"][0]["native_posting_id"] = "other-post"
    if change == "posting": public["observations"][0]["postings"][0]["posting_id"] = "other-posting"
    if change == "card-title": browser["observations"][0]["title"] = "Forged Title"
    if change == "missing-card": browser["observations"].pop()
    if change == "bad-query": search["probe"]["query_sha256"] = journey.digest("Impersonation")
    if change == "forged-search-negative": search["probe"]["excluded_job_ids"] = ["real-job-1"]
    if change == "query-outside-cohort": search["probe"]["visible_job_ids"].append("other-job")
    if change == "filter-expected": title["probe"]["expected_job_ids"].append("real-job-2")
    if change == "filter-outside-cohort": title["probe"]["visible_job_ids"].append("mock-job-1")
    if change == "wrong-rank-order": sort["ranked_jobs"].reverse()
    if change == "wrong-source-order": public["observations"].reverse()
    if change == "increasing-score": sort["ranked_jobs"][0]["match_score"] = 40
    if change == "score-tie": sort["ranked_jobs"][0]["match_score"] = 60
    if change == "bool-score": sort["ranked_jobs"][0]["match_score"] = True
    if change == "duplicate-step": sort["step"] = 13
    if change == "fake-status": search["checks"]["nonmatching_job_hidden"] = False
    if change == "missing-title-baseline": sort.pop("title_sorted_jobs")
    if change == "wrong-title-order": sort["title_sorted_jobs"].reverse()
    if change == "incomplete-title-baseline": sort["title_sorted_jobs"].pop()
    if change == "title-score-drift": sort["title_sorted_jobs"][0]["match_score"] = 61
    if change == "title-null-vs-integer": sort["title_sorted_jobs"][0]["match_score"] = None
    if change == "title-bool-score": sort["title_sorted_jobs"][0]["match_score"] = True
    if change == "title-extra-field": sort["title_sorted_jobs"][0]["title"] = "unexpected"
    with pytest.raises(ValueError):
        journey.join_public_browser(state, public, _seal_browser(browser), "a" * 64, "b" * 64, RUNTIME)


@pytest.mark.parametrize("scope,step11_status,expected", [
    ("CONTROLLED_TRANSPORT", "NOT_RUN", "NOT_RUN"), ("LIVE_PUBLIC_READ_ONLY", "PARTIAL", "PARTIAL")])
def test_public_job_list_requires_live_positive_step11_visibility(scope, step11_status, expected):
    state = baseline()
    public, browser = public_job_list_artifacts(state, scope=scope)
    if step11_status == "PARTIAL":
        browser["acceptance_observations"][0].update(status=step11_status,
            checks={"public_jobs_visible_in_same_profile_ui": False})
    joined = journey.join_public_browser(state, public, _seal_browser(browser), "a" * 64, "b" * 64, RUNTIME)
    assert [row["status"] for row in joined["acceptance_observations"] if row["step"] in {12, 13, 14}] == [expected] * 3


def test_numbered_public_list_requires_entire_group_and_collection_identity():
    state = baseline()
    public, browser = public_job_list_artifacts(state)
    evidence = journey.join_public_browser(state, public, browser, "a" * 64, "b" * 64, RUNTIME)
    for mutation in ("missing-lineage", "missing-row", "application-pair"):
        altered = copy.deepcopy(evidence)
        if mutation == "missing-lineage": altered.pop("public_job_list_lineage")
        if mutation == "missing-row": altered["acceptance_observations"].pop()
        if mutation == "application-pair": altered["acceptance_observations"][-1]["continuity"]["operation_id"] = IDENTITY["operation_id"]
        with pytest.raises(ValueError):
            journey.numbered_observations(altered, segment="public_browser", run_id=RUN_ID,
                                          source=SOURCE, identity=journey._identity(state))


def test_public_browser_join_requires_both_provenance_and_visible_checks():
    state, public = baseline(), public_artifact()
    browser = public_browser_artifact(state, public)
    joined = journey.join_public_browser(state, public, browser, "a" * 64, "b" * 64, RUNTIME)
    rows = journey.numbered_observations(joined, segment="public_browser", run_id=RUN_ID, source=SOURCE, identity=journey._identity(state))
    assert [(row["step"], row["status"]) for row in rows] == [(11, "PASS"), (16, "PASS")]
    assert {row["name"] for row in rows[0]["checks"]} == journey.REQUIRED_CHECKS[11]
    browser["acceptance_observations"][0].update(status="PARTIAL", checks={"public_jobs_visible_in_same_profile_ui": False})
    browser["sha256"] = journey.digest({key: value for key, value in browser.items() if key != "sha256"})
    assert journey.join_public_browser(state, public, browser, "a" * 64, "b" * 64, RUNTIME)["acceptance_observations"][0]["status"] == "PARTIAL"


@pytest.mark.parametrize("change", ["run", "source", "jobs", "runtime", "documents", "mutated", "egress", "stale", "fabricated-pass"])
def test_public_browser_join_rejects_mismatched_or_missing_observation(change):
    state, public = baseline(), public_artifact()
    browser = public_browser_artifact(state, public)
    if change == "run": browser["acceptance_run_id"] = "other-run"
    if change == "source": browser["source"] = {**SOURCE, "commit": "b" * 40}
    if change == "jobs": browser["observed_real_job_ids"] = ["other-job"]
    if change == "runtime": browser["runtime_identity"] = {}
    if change == "documents": browser["baseline_readback"]["document_ids"] = ["other-doc"]
    if change == "mutated": browser["baseline_readback"]["after_sha256"] = "c" * 64
    if change == "egress": browser["browser"]["external_requests"] = 1
    if change == "stale": browser["timestamp_utc"] = "2000-01-01T00:00:00Z"
    if change == "fabricated-pass": browser["acceptance_observations"][0]["checks"]["public_jobs_visible_in_same_profile_ui"] = False
    browser["sha256"] = journey.digest({key: value for key, value in browser.items() if key != "sha256"})
    with pytest.raises(ValueError):
        journey.join_public_browser(state, public, browser, "a" * 64, "b" * 64, RUNTIME)


def employer_artifact(step):
    artifact = baseline()
    artifact["employer_discovery_lineage"] = {"profile_id": IDENTITY["profile_id"], "operation_id": "initial-discovery",
        "request_id": "initial-discovery-request", "job_ids": ["browse-job-1", "mock-job-1"]}
    artifact["acceptance_observations"] = [{"step": step, "status": "PASS", "observable_result": "Observed same-profile employer discovery predicate",
        "evidence_kind": "CONTROLLED_FIXTURE", "source_commit": SOURCE["commit"], "run_id": RUN_ID,
        "continuity": {"profile_id": IDENTITY["profile_id"], "job_id": "browse-job-1", "operation_id": "initial-discovery",
                       "request_id": "initial-discovery-request"},
        "checks": [{"name": name, "passed": True} for name in journey.REQUIRED_CHECKS[step]]}]
    return artifact


def saved_search_artifact(step=10):
    """Sanitized shape of the completed ea58 UI producer's historical searches."""
    artifact = baseline()
    artifact.update(discovery_operation_id="matching-discovery", discovery_request_id="matching-request")
    artifact["discovery_search_proofs"] = [
        {"search_profile_id": "it-search", "operation_id": "initial-discovery", "request_id": "initial-request",
         "profile_id": IDENTITY["profile_id"], "profile_version": "a" * 64,
         "operation_profile_version": "a" * 64, "filtered_titles": [], "result": "PASS"},
        {"search_profile_id": "data-search", "operation_id": "matching-discovery", "request_id": "matching-request",
         "profile_id": IDENTITY["profile_id"], "profile_version": "a" * 64,
         "operation_profile_version": "a" * 64, "current_profile_version": "b" * 64,
         "filtered_titles": ["Data Engineer"], "result": "PASS"},
    ]
    artifact["acceptance_observations"] = [{"step": step, "status": "PARTIAL" if step == 11 else "PASS",
        "observable_result": "Same-profile saved search and completed fixture discovery read back",
        "evidence_kind": "CONTROLLED_FIXTURE", "source_commit": SOURCE["commit"], "run_id": RUN_ID,
        "continuity": {"profile_id": IDENTITY["profile_id"], "operation_id": "matching-discovery",
                       "request_id": "matching-request"},
        "checks": [{"name": name, "passed": step != 11} for name in journey.REQUIRED_CHECKS[step]]}]
    if step == 8:
        readback = {"profile_id": IDENTITY["profile_id"], "search_profile_id": "it-search",
                    "include_titles": ["IT Support Specialist"], "remote": "REQUIRED"}
        artifact["saved_it_search_reload"] = {"before_active_profile_id": IDENTITY["profile_id"],
            "after_active_profile_id": IDENTITY["profile_id"], "visible_search_profile_id": "it-search",
            "before_reload": copy.deepcopy(readback), "after_reload": copy.deepcopy(readback)}
    return artifact


@pytest.mark.parametrize("step", [8, 10, 11])
def test_ui_saved_search_uses_completed_discover_identity_not_final_submit(step):
    artifact = saved_search_artifact(step)
    rows = journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID,
        source=SOURCE, identity=journey._identity(artifact))
    assert rows[0]["continuity"] == artifact["acceptance_observations"][0]["continuity"]
    assert rows[0]["status"] == ("PARTIAL" if step == 11 else "PASS")
    assert artifact["operation_id"] == IDENTITY["operation_id"]


@pytest.mark.parametrize("change", ["missing", "no-after", "active-profile", "visible-id", "readback-profile",
    "readback-id", "title", "remote", "unrelated-search", "it-operation", "replaced-proof-version", "duplicate-proof"])
def test_step8_requires_exact_saved_it_search_reload_and_preserves_step10_gate(change):
    artifact = saved_search_artifact(8)
    receipt = artifact["saved_it_search_reload"]
    it_proof = artifact["discovery_search_proofs"][0]
    if change == "missing": artifact.pop("saved_it_search_reload")
    if change == "no-after": receipt.pop("after_reload")
    if change == "active-profile": receipt["after_active_profile_id"] = "other-profile"
    if change == "visible-id": receipt["visible_search_profile_id"] = "other-search"
    if change == "readback-profile": receipt["after_reload"]["profile_id"] = "other-profile"
    if change == "readback-id": receipt["after_reload"]["search_profile_id"] = "other-search"
    if change == "title": receipt["after_reload"]["include_titles"] = ["Data Engineer"]
    if change == "remote": receipt["after_reload"]["remote"] = "ANY"
    if change == "unrelated-search":
        receipt["visible_search_profile_id"] = "data-search"
        for key in ("before_reload", "after_reload"):
            receipt[key]["search_profile_id"] = "data-search"
    if change == "it-operation": it_proof["operation_id"] = artifact["discovery_operation_id"]
    if change == "replaced-proof-version": it_proof["operation_profile_version"] = "8" * 64
    if change == "duplicate-proof": artifact["discovery_search_proofs"].append(copy.deepcopy(it_proof))
    with pytest.raises(ValueError, match="Criterion 8"):
        journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID, source=SOURCE,
                                      identity=journey._identity(artifact))
    artifact["acceptance_observations"] = saved_search_artifact(10)["acceptance_observations"]
    rows = journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID, source=SOURCE,
                                         identity=journey._identity(artifact))
    assert [(row["step"], row["status"]) for row in rows] == [(10, "PASS")]


def test_step8_guarded_receipt_is_indexed_and_legacy_replay_withholds_only_step8(tmp_path):
    path = tmp_path / "journey.json"
    ui_path = tmp_path / "ui.json"
    checkpoint = journey.JourneyCheckpoint.create(path, RUN_ID, SOURCE, TARGET)
    artifact = saved_search_artifact(8)
    artifact["acceptance_observations"].extend(saved_search_artifact(10)["acceptance_observations"])
    checkpoint.binding.update(runtime=RUNTIME, frontend_build={"status": "PASS"})
    checkpoint.complete_segment("ui", artifact, "a" * 64, persist=False)
    assert checkpoint.payload()["steps"][7]["verification"]["saved_it_search_reload"] == artifact["saved_it_search_reload"]

    artifact.pop("saved_it_search_reload")
    emit(ui_path, artifact)
    retained = ui_path.read_bytes()
    saved = checkpoint.payload()
    saved["segments"]["ui"]["sha256"] = hashlib.sha256(retained).hexdigest()
    emit(path, saved)
    replay = journey.JourneyCheckpoint.resume(path, RUN_ID, SOURCE, TARGET).payload()["steps"]
    assert (replay[7]["status"], replay[7]["credit_withheld"], replay[9]["status"]) == (
        "PARTIAL", "SAVED_IT_SEARCH_RELOAD_NOT_RECORDED", "PASS")
    assert ui_path.read_bytes() == retained


@pytest.mark.parametrize("change", ["missing-proof", "duplicate-proof", "replaced-proof", "missing-top-request",
    "proof-request", "proof-profile", "proof-version", "proof-result", "proof-search", "proof-empty-results",
    "row-final-operation", "row-final-request", "row-earlier-search", "row-partial-pair", "row-application",
    "artifact-profile", "artifact-source", "artifact-run"])
def test_ui_saved_search_rejects_missing_replaced_or_unrelated_proof(change):
    artifact = saved_search_artifact()
    proof = artifact["discovery_search_proofs"][1]
    row = artifact["acceptance_observations"][0]["continuity"]
    if change == "missing-proof": artifact.pop("discovery_search_proofs")
    if change == "duplicate-proof": artifact["discovery_search_proofs"].append(copy.deepcopy(proof))
    if change == "replaced-proof": artifact["discovery_search_proofs"] = [artifact["discovery_search_proofs"][0]]
    if change == "missing-top-request": artifact.pop("discovery_request_id")
    if change == "proof-request": proof["request_id"] = "other-request"
    if change == "proof-profile": proof["profile_id"] = "other-profile"
    if change == "proof-version": proof["operation_profile_version"] = "c" * 64
    if change == "proof-result": proof["result"] = "PARTIAL"
    if change == "proof-search": proof["search_profile_id"] = ""
    if change == "proof-empty-results": proof["filtered_titles"] = []
    if change == "row-final-operation": row["operation_id"] = IDENTITY["operation_id"]
    if change == "row-final-request": row["request_id"] = IDENTITY["request_id"]
    if change == "row-earlier-search": row.update(operation_id="initial-discovery", request_id="initial-request")
    if change == "row-partial-pair": row.pop("request_id")
    if change == "row-application": row["application_id"] = IDENTITY["application_id"]
    if change == "artifact-profile": artifact["profile_id"] = "other-profile"
    if change == "artifact-source": artifact["source"] = {**SOURCE, "commit": "c" * 40}
    if change == "artifact-run": artifact["acceptance_run_id"] = "other-run"
    with pytest.raises(ValueError):
        journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID,
            source=SOURCE, identity=journey._identity(baseline()))


@pytest.mark.parametrize("segment,step", [("ui", 4), ("public_source", 11), ("recovery", 54)])
def test_saved_search_identity_does_not_relax_other_steps_or_segments(segment, step):
    artifact = saved_search_artifact()
    row = artifact["acceptance_observations"][0]
    row.update(step=step, status="PASS", checks=[{"name": name, "passed": True}
        for name in journey.REQUIRED_CHECKS[step]])
    if segment == "public_source": row["evidence_kind"] = "PUBLIC_READ_ONLY"
    with pytest.raises(ValueError, match="continuity"):
        journey.numbered_observations(artifact, segment=segment, run_id=RUN_ID,
            source=SOURCE, identity=journey._identity(artifact))


@pytest.mark.parametrize("step", range(23, 32))
def test_employer_discovery_uses_original_discover_identity_not_final_submit(step):
    artifact = employer_artifact(step)
    rows = journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID, source=SOURCE, identity=journey._identity(artifact))
    assert rows[0]["continuity"]["operation_id"] == "initial-discovery"
    assert artifact["operation_id"] == IDENTITY["operation_id"]


@pytest.mark.parametrize("change", ["missing-lineage", "final-operation", "final-request", "wrong-profile", "wrong-job", "application-scope"])
def test_employer_discovery_rejects_unrelated_stage_or_job(change):
    artifact = employer_artifact(24)
    continuity = artifact["acceptance_observations"][0]["continuity"]
    if change == "missing-lineage": artifact.pop("employer_discovery_lineage")
    if change == "final-operation": continuity["operation_id"] = IDENTITY["operation_id"]
    if change == "final-request": continuity["request_id"] = IDENTITY["request_id"]
    if change == "wrong-profile": artifact["employer_discovery_lineage"]["profile_id"] = "other-profile"
    if change == "wrong-job": artifact["employer_discovery_lineage"]["job_ids"] = ["other-job"]
    if change == "application-scope": continuity["application_id"] = IDENTITY["application_id"]
    with pytest.raises(ValueError, match="identity|continuity"):
        journey.numbered_observations(artifact, segment="ui", run_id=RUN_ID, source=SOURCE, identity=journey._identity(artifact))


@pytest.mark.parametrize("cleanup_status", ["RESTORED_DISABLED", "NOT_REQUIRED"])
@pytest.mark.parametrize("child_count", [0, 1])
def test_public_release_preserves_latched_live_callback_identity(tmp_path, cleanup_status, child_count, recovery_project_root):
    from cli.acceptance_public_source import child_containment_context, CHILD_FIELDS, CHILD_DYNAMIC
    latched = {}
    events = []
    fields = ("collection_operation_id", "collection_request_id", "source_id", "source_policy_sha256", "newly_created",
              "collection_operation_attempt", "child_discovery_requested", "owned_child_operation_ids",
              "owned_child_request_ids", "owned_child_lineage_sha256", "owned_child_sources")
    def containment(stage, context):
        if stage == "poll":
            latched.update({key: context[key] for key in fields})
            return {"scheduler_contained": True}
        assert stage == "release"
        assert latched and {key: context.get(key) for key in fields} == latched
        assert context["cleanup_status"] == cleanup_status
        events.append("release")
        return {"released": True, "scheduler_contained": False}
    def public_run(url, original, path, **kwargs):
        value = public_artifact()
        value["cleanup"]["status"] = cleanup_status
        value["collection_operation_attempt"] = 1
        child = {key: "child-" + key for key in CHILD_FIELDS}
        child.update(revision=2, operation_attempt=1, parent_operation_attempt=1, state="COMPLETED", reason=None,
                     profile_id=value["profile_id"], source_id=value["source_id"],
                     parent_operation_id=value["collection_operation_id"])
        children = [child] if child_count else []
        value["child_discovery"] = {"status": "COMPLETED" if children else "NOT_RUN",
            "parent_operation_id": value["collection_operation_id"], "parent_operation_attempt": 1,
            "children": children, "enrolled_sources": [],
            "lineage_sha256": journey.digest([{key: row[key] for key in CHILD_FIELDS if key not in CHILD_DYNAMIC}
                                               for row in children])}
        # This is the exact post-POST callback context emitted by the LIVE
        # helper's own HTTP transport, without injecting a request proxy.
        assert "request" not in kwargs
        kwargs["containment_preflight"]("poll", {
            **{key: value[key] for key in fields[:4]}, "newly_created": cleanup_status == "RESTORED_DISABLED",
            **child_containment_context(value)})
        emit(path, value)
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey, "_public_source_module", return_value=SimpleNamespace(run=public_run)), \
            patch.object(journey, "recapture_public_baseline", side_effect=lambda original, *_: {
                **original, "job_inventory": inventory(("mock-job-1", "real-job-1"))}), \
            patch.object(journey.ui_e2e, "run", side_effect=lambda _, path, **kw: emit(path, baseline())), \
            patch.object(journey.recovery, "run", side_effect=lambda _, path, *args: (events.append("recovery"), emit(path, recovered(recovery_project_root)))):
        report = invoke(tmp_path, public_source_provider="wwr", public_source_preflight=containment)
    assert events == ["release", "recovery"]
    assert report["segments"]["public"]["status"] == "COMPLETE"


@pytest.mark.parametrize("policy_hash", [None, "not-a-policy-hash"])
def test_public_release_cannot_use_missing_or_malformed_policy_identity(policy_hash):
    artifact = public_artifact()
    artifact["source_policy_sha256"] = policy_hash
    with pytest.raises(ValueError, match="policy identity"):
        journey.validate_public_artifact(artifact, baseline(), "wwr", RUN_ID)


def source_setup_artifact(state, public):
    primary_provider = public["provider"]
    extra_provider = {"wwr": "remotive", "remotive": "wwr"}[primary_provider]
    policy = {"provider": extra_provider, "tenant": "default", "enabled": True, "poll_interval": 604800,
        "concurrency": 1, "request_timeout": 10, "rate_limit": 1, "jitter_seconds": 0}
    projection = {**policy, "id": "extra-" + extra_provider, "strategy": "HTTP", "capabilities": ["DISCOVER"]}
    artifact = {"schema_version": 2, "result": "PASS", "timestamp": journey.utc_now(), "source": SOURCE,
        "acceptance_run_id": RUN_ID, "target_origin": TARGET["base_url"], "profile_id": state["profile_id"],
        "application_id": state["application_id"], "job_id": state["selected_application_job_id"],
        "runtime_identity": {key: RUNTIME[key] for key in ("source_manifest_sha256", "images")},
        "primary": {"provider": primary_provider, "source_id": public["source_id"], "policy_sha256": public["source_policy_sha256"]},
        "owned_extra": {"provider": extra_provider, "source_id": "extra-" + extra_provider, "enabled_policy_sha256": journey.digest(projection),
                        "disabled_policy_sha256": journey.digest({**projection, "enabled": False}), "disabled": True},
        "extra_collection_operation_ids": [],
        "extra_operation_readback_sha256": journey.digest([]),
        "acceptance_observations": [{"step": 9, "status": "PASS", "observable_result": "Both configured sources visible and enabled before owned extra was disabled",
            "evidence_kind": "PUBLIC_READ_ONLY", "run_id": RUN_ID, "source_commit": SOURCE["commit"],
            "continuity": {"profile_id": state["profile_id"]},
            "checks": [{"name": name, "passed": True} for name in sorted(journey.REQUIRED_CHECKS[9])]}]}
    extra, primary = artifact["owned_extra"], artifact["primary"]
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    binding = {"acceptance_run_id": RUN_ID, "target_origin": TARGET["base_url"],
        "profile_id": state["profile_id"], "application_id": state["application_id"],
        "job_id": state["selected_application_job_id"], "primary_provider": primary_provider,
        "primary_source_id": primary["source_id"], "primary_policy_sha256": primary["policy_sha256"],
        "extra_source_id": extra["source_id"], "extra_enabled_policy_sha256": extra["enabled_policy_sha256"],
        "extra_disabled_policy_sha256": extra["disabled_policy_sha256"], "extra_enabled": False}
    flags = {key: True for key in ("scheduler_contained", "source_policy_exclusive", "source_collection_exclusive")}
    release = {**{key: False for key in flags}, "additional_source_exclusive": False, "released": True,
        "project": TARGET["project_name"], "scheduler_container_id": RUNTIME["containers"]["scheduler"],
        "lease_expired_at": artifact["timestamp"]}
    primary_checks = []
    primary_stages = ["preflight"]
    if public["cleanup"]["status"] == "RESTORED_DISABLED":
        primary_stages.append("enable")
    primary_stages.extend(["dispatch", "read", "dispatch", "poll", "poll", "read", "finalize"])
    if public["cleanup"]["status"] == "RESTORED_DISABLED":
        primary_stages.extend(["cleanup", "read", "cleanup", "read"])
    primary_stages.extend(["finalize", "release"])
    first_dispatch = primary_stages.index("dispatch")
    transition_read = next(index for index in range(first_dispatch + 1, len(primary_stages))
                           if primary_stages[index] == "read")
    for index, stage in enumerate(primary_stages):
        row = {**binding, "stage": stage, "verified": True, **flags,
            "owner": "fixture-owner", "token_sha256": "7" * 64, "lease_expires_at": expiry,
            "checked_at": artifact["timestamp"], "receipt": {**flags, "lease_expires_at": expiry}}
        if stage == "preflight":
            row.update(primary_source_id=None, primary_policy_sha256=None,
                extra_source_id=None, extra_enabled_policy_sha256=None, extra_disabled_policy_sha256=None)
        else:
            enabled = index < transition_read
            row.update(extra_source_id=extra["source_id"],
                extra_enabled_policy_sha256=extra["enabled_policy_sha256"],
                extra_disabled_policy_sha256=None if enabled else extra["disabled_policy_sha256"],
                extra_enabled=enabled)
        if stage == "release":
            row.update(**{key: False for key in flags}, owner=None, token_sha256=None,
                       lease_expires_at=None, receipt=release)
        primary_checks.append(row)
    owner_checks = [{"stage": "bind_absent", "verified": True, "verification_scope": "LIVE_OWNER_API",
        "provider": extra_provider, "tenant": "default", "source_id": None,
        "enabled_policy_sha256": None, "disabled_policy_sha256": None, "enabled": False,
        "lease_expires_at": expiry, "lease_model": "LOCAL_OPERATOR_CLAIM_NO_SERVER_SIDE_CAS",
        "receipt": {"additional_source_absent": True, "provider": extra_provider, "tenant": "default",
            "lease_expires_at": expiry, "lease_model": "LOCAL_OPERATOR_CLAIM_NO_SERVER_SIDE_CAS"}}]
    for stage, enabled in (("created", True), ("check", True), ("before_disable", True),
                           ("disabled", False), ("check", False), ("release", False)):
        owner_checks.append({"stage": stage, "verified": True, "verification_scope": "LIVE_OWNER_API",
            "source_id": extra["source_id"], "enabled_policy_sha256": extra["enabled_policy_sha256"],
            "disabled_policy_sha256": None if enabled else extra["disabled_policy_sha256"],
            "enabled": enabled, "lease_expires_at": expiry,
            "receipt": {"additional_source_policy_verified": True, "additional_source_id": extra["source_id"],
                "additional_source_enabled": enabled, "lease_expires_at": expiry}})
    artifact.update(trust_boundary={"target": "ISOLATED_LOCAL_FIXTURE",
        "source_policy_ownership": "OPERATOR_COOPERATIVE_EXCLUSIVE", "source_policy_atomic_cas": False},
        extra_policy_readbacks=[{"stage": stage, "provider": extra_provider, "tenant": "default", "present": False,
                                 "expected_policy": policy, "policy": None}
            for stage in ("preflight_absent", "immediately_before_create")] + [
                {"stage": stage, "source_id": extra["source_id"], "enabled": enabled,
                 "expected_policy": {**policy, "enabled": enabled}, "policy": {**projection, "enabled": enabled},
                 "policy_sha256": extra["enabled_policy_sha256" if enabled else "disabled_policy_sha256"]}
                for stage, enabled in (("created_enabled", True), ("before_disable", True),
                                       ("disabled_readback", False), ("release", False))],
        extra_operation_readbacks=[{"stage": stage, "source_id": extra["source_id"], "inventory_count": 1, "matching_operation_ids": [],
            "source_policy_sha256": extra["enabled_policy_sha256" if stage == "created_before_primary_collection" else "disabled_policy_sha256"],
            "matching_ids_sha256": journey.digest([])} for stage in (
                "created_before_primary_collection", "disabled_before_primary_collection", "release")],
        additional_owner_checks=owner_checks, primary_containment_checks=primary_checks,
        release_receipt={"released": True, "receipt": release,
            "binding": {**binding, "extra_provider": extra_provider, "owner": "fixture-owner",
                        "token_sha256": "7" * 64, "lease_expires_at": expiry,
                        "project": TARGET["project_name"], "scheduler_container_id": RUNTIME["containers"]["scheduler"]},
            "additional_owner_release": copy.deepcopy(owner_checks[-1])})
    return artifact


def source_setup_controlled(artifact):
    artifact["result"] = artifact["acceptance_observations"][0]["status"] = "NOT_RUN"
    for row in artifact["primary_containment_checks"]:
        row["verified"] = False
    for row in artifact["additional_owner_checks"]:
        row.update(verified=False, verification_scope="CONTROLLED_TRANSPORT")
    artifact["release_receipt"]["additional_owner_release"] = copy.deepcopy(artifact["additional_owner_checks"][-1])
    return artifact


def actual_composed_source_setup_trace(tmp_path, *, provider="wwr", existing_primary=False):
    """Run the real public producer and composed guards through a deterministic fake Page."""
    from tests.browser import test_acceptance_source_setup as producer
    from cli import acceptance_public_source

    current = {"api": None}

    class Request:
        def __init__(self, url, method, body):
            self.url, self.method = url, method
            self.post_data = json.dumps(body) if body is not None else None
            self.post_data_json = body

    class Route:
        def __init__(self, request, previous):
            self.request, self.previous, self.response = request, previous, None
        def fulfill(self, **response):
            self.response = response
        def abort(self):
            raise AssertionError("controlled source UI requested a blocked route")
        def fallback(self):
            assert self.previous is not None
            self.previous(self)

    class Locator:
        def __init__(self, page, name, text=None):
            self.page, self.name, self.text, self.first = page, name, text, self
        def get_by_role(self, role, name=None, exact=False):
            return Locator(self.page, name, self.text)
        def filter(self, has_text):
            return Locator(self.page, self.name, has_text)
        def count(self):
            if self.text is None:
                return 1
            return sum(self.text in row["provider"] + " / " + row["tenant"]
                       for row in current["api"].sources)
        def wait_for(self, **kwargs):
            return None
        def select_option(self, value):
            self.page.fields[self.name] = value
        def fill(self, value):
            self.page.fields[self.name] = value
        def click(self):
            if self.name == "Add source":
                fields = self.page.fields
                self.page.request("PUT", "/sources", {
                    "provider": fields["Source provider"], "tenant": "default", "enabled": True,
                    "poll_interval": int(fields["Interval (minutes)"]) * 60,
                    "request_timeout": int(fields["Request timeout (seconds)"]),
                    "rate_limit": int(fields["Rate limit (requests/minute)"]),
                    "concurrency": int(fields["Source concurrency"]),
                    "jitter_seconds": int(fields["Schedule jitter (seconds)"]),
                })
            elif self.name == "Disable":
                row = next(row for row in current["api"].sources
                           if self.text in row["provider"] + " / " + row["tenant"])
                policy = {key: row[key] for key in (
                    "provider", "tenant", "poll_interval", "concurrency", "request_timeout",
                    "rate_limit", "jitter_seconds")}
                self.page.request("PUT", "/sources", {**policy, "enabled": False})

    class Page:
        def __init__(self):
            self.handlers, self.origin = [], ""
            self.fields = {"Interval (minutes)": "60", "Request timeout (seconds)": "10",
                "Rate limit (requests/minute)": "60", "Source concurrency": "1",
                "Schedule jitter (seconds)": "30"}
        def route(self, pattern, handler):
            self.handlers.append(handler)
        def request(self, method, path, body=None):
            previous = self.handlers[-2] if len(self.handlers) > 1 else None
            route = Route(Request(self.origin + path, method, body), previous)
            self.handlers[-1](route)
            if path == "/":
                return {}
            return json.loads(route.response["body"]) if route.response and "body" in route.response else {}
        def goto(self, url, **kwargs):
            self.origin = url.rstrip("/")
            self.request("GET", "/")
        def reload(self, **kwargs):
            self.request("GET", "/")
        def get_by_role(self, role, name=None, exact=False):
            return Locator(self, name)
        def get_by_label(self, name=None, exact=False):
            return Locator(self, name)
        def get_by_text(self, text=None, exact=False):
            return Locator(self, text)
        def locator(self, selector):
            return Locator(self, selector)

    class Browser:
        def new_page(self):
            return Page()
        def close(self):
            return None
    class Chromium:
        def launch(self, **kwargs):
            return Browser()
    class FakePlaywright:
        chromium = Chromium()
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return None

    original_init = producer._PublicSetupAPI.__init__
    original_compose = producer.compose_owned_public_containment
    original_run = acceptance_public_source.run
    timeline = []
    def initialize_api(api, selected_provider, **options):
        original_init(api, selected_provider, **options)
        current["api"] = api
        if existing_primary:
            api.request("PUT", "/sources", json={"provider": selected_provider, "tenant": "default",
                "enabled": True, "poll_interval": 604800, "concurrency": 1,
                "request_timeout": 10, "rate_limit": 1, "jitter_seconds": 0})

    def compose_with_observed_release(*args, **options):
        composed = original_compose(*args, **options)
        def call(stage, context):
            if stage == "release" and context.get("cleanup_status") == "NOT_REQUIRED":
                context = {**context, "newly_created": False}
            return composed(stage, context)
        return call

    def run_with_public_timeline(*args, **options):
        containment = options["containment_preflight"]
        request = options["request"]
        def traced_containment(stage, context):
            timeline.append(("guard", stage))
            return containment(stage, context)
        def traced_request(method, path, **kwargs):
            timeline.append(("request", method, path))
            return request(method, path, **kwargs)
        options["containment_preflight"] = traced_containment
        options["request"] = traced_request
        return original_run(*args, **options)

    with patch.object(producer, "sync_playwright", FakePlaywright), \
            patch.object(producer._PublicSetupAPI, "__init__", initialize_api), \
            patch.object(producer, "compose_owned_public_containment", compose_with_observed_release), \
            patch.object(acceptance_public_source, "run", run_with_public_timeline):
        observed = producer._run_public_setup_join(tmp_path, provider)
        observed["callback_request_timeline"] = timeline
        return observed


def assert_public_dispatch_post_poll_order(observed):
    timeline = observed["callback_request_timeline"]
    dispatches = [index for index, event in enumerate(timeline)
                  if event[:2] == ("guard", "dispatch")]
    polls = [index for index, event in enumerate(timeline) if event[:2] == ("guard", "poll")]
    source_id = observed["public"]["source_id"]
    posts = [index for index, event in enumerate(timeline)
             if event == ("request", "POST", f"/sources/{source_id}/collect")]
    assert sum(method == "POST" and path.endswith("/collect")
               for method, path, _ in observed["calls"]) == 1
    assert len(dispatches) == 2 and len(posts) == 1 and len(polls) >= 2
    assert dispatches[1] < posts[0] < polls[0]


@pytest.mark.parametrize("provider", ["wwr", "remotive"])
def test_source_setup_requires_same_run_ui_source_policy_and_cleanup(tmp_path, provider):
    observed = actual_composed_source_setup_trace(tmp_path, provider=provider)
    state, public, artifact = observed["baseline"], observed["public"], observed["setup"]
    assert public["result"] == "PASS" and artifact is not None
    assert public["cleanup"]["status"] == "RESTORED_DISABLED"
    assert_public_dispatch_post_poll_order(observed)
    row = journey.validate_source_setup_artifact(artifact, state, public, observed["target"], observed["runtime"])
    assert row["step"] == 9 and row["status"] == "NOT_RUN"


@pytest.mark.parametrize("provider", ["wwr", "remotive"])
def test_source_setup_accepts_existing_enabled_primary_without_cleanup_guards(tmp_path, provider):
    observed = actual_composed_source_setup_trace(tmp_path, provider=provider, existing_primary=True)
    state, public, artifact = observed["baseline"], observed["public"], observed["setup"]
    assert public["result"] == "PASS" and artifact is not None
    assert public["cleanup"]["status"] == "NOT_REQUIRED"
    assert_public_dispatch_post_poll_order(observed)
    row = journey.validate_source_setup_artifact(artifact, state, public, observed["target"], observed["runtime"])
    assert row["step"] == 9 and row["status"] == "NOT_RUN"


def test_actual_composed_trace_records_guarded_transition_and_paired_polls(tmp_path):
    observed = actual_composed_source_setup_trace(tmp_path)
    checks = observed["setup"]["primary_containment_checks"]
    dispatches = [row for row in checks if row["stage"] == "dispatch"]
    polls = [index for index, row in enumerate(checks) if row["stage"] == "poll"]
    assert len(dispatches) == 2
    assert [row["extra_enabled"] for row in dispatches] == [True, False]
    first, second = (checks.index(row) for row in dispatches)
    assert any(row["stage"] == "read" and row["extra_enabled"] is False
               and row["extra_disabled_policy_sha256"] == observed["setup"]["owned_extra"]["disabled_policy_sha256"]
               for row in checks[first + 1:second])
    assert len(polls) >= 2 and len(polls) % 2 == 0
    assert all(right == left + 1 for left, right in zip(polls[::2], polls[1::2]))
    terminal_poll = max(polls)
    first_finalize = next(index for index, row in enumerate(checks) if row["stage"] == "finalize")
    first_cleanup, second_cleanup = [index for index, row in enumerate(checks) if row["stage"] == "cleanup"]
    assert any(row["stage"] == "read" for row in checks[terminal_poll + 1:first_finalize])
    assert any(row["stage"] == "read" for row in checks[first_cleanup + 1:second_cleanup])


@pytest.mark.parametrize("mutation", ["extra-dispatch", "single-poll", "missing-disable-readback",
                                       "terminal-poll-finalize", "adjacent-cleanup-guards"])
def test_source_setup_rejects_malformed_actual_producer_trace(tmp_path, mutation):
    observed = actual_composed_source_setup_trace(tmp_path)
    artifact = observed["setup"]
    checks = artifact["primary_containment_checks"]
    checked_at = [row["checked_at"] for row in checks]
    dispatches = [index for index, row in enumerate(checks) if row["stage"] == "dispatch"]
    if mutation == "extra-dispatch":
        checks.insert(dispatches[0] + 1, copy.deepcopy(checks[dispatches[0]]))
    elif mutation == "single-poll":
        poll = next(index for index in reversed(range(len(checks))) if checks[index]["stage"] == "poll")
        checks.pop(poll)
    elif mutation == "terminal-poll-finalize":
        polls = [index for index, row in enumerate(checks) if row["stage"] == "poll"]
        terminal_read = next(index for index in range(polls[-1] + 1, len(checks))
                             if checks[index]["stage"] == "read")
        first_finalize = next(index for index, row in enumerate(checks) if row["stage"] == "finalize")
        assert checks[terminal_read + 1]["stage"] == "read"
        checks[polls[0]]["stage"] = "read"
        checks[terminal_read]["stage"] = "poll"
        checks[terminal_read + 1]["stage"] = "finalize"
        checks[first_finalize]["stage"] = "read"
    elif mutation == "adjacent-cleanup-guards":
        cleanups = [index for index, row in enumerate(checks) if row["stage"] == "cleanup"]
        between = next(index for index in range(cleanups[0] + 1, cleanups[1])
                       if checks[index]["stage"] == "read")
        checks[between]["stage"] = "cleanup"
        checks[cleanups[1]]["stage"] = "read"
    else:
        for row in checks[dispatches[0] + 1:dispatches[1]]:
            if row["stage"] == "read" and row["extra_enabled"] is False:
                row["extra_enabled"] = True
                row["extra_disabled_policy_sha256"] = None
    if mutation in {"terminal-poll-finalize", "adjacent-cleanup-guards"}:
        assert [row["checked_at"] for row in checks] == checked_at
    with pytest.raises(ValueError):
        journey.validate_source_setup_artifact(artifact, observed["baseline"], observed["public"],
            observed["target"], observed["runtime"])


def test_source_setup_rejects_dispatch_after_cleanup_before_second_finalize():
    state, public = baseline(), public_artifact()
    artifact = source_setup_artifact(state, public)
    impossible_stages = ["preflight", "enable", "poll", "read", "finalize", "cleanup", "cleanup",
                         "dispatch", "dispatch", "finalize", "release"]
    for row, stage in zip(artifact["primary_containment_checks"], impossible_stages):
        row["stage"] = stage

    with pytest.raises(ValueError):
        journey.validate_source_setup_artifact(artifact, state, public, TARGET, RUNTIME)


@pytest.mark.parametrize("change", ["extra-dispatch", "conflicting-dispatch"])
def test_source_setup_rejects_duplicate_or_conflicting_dispatch_guards(change):
    state, public = baseline(), public_artifact()
    artifact = source_setup_artifact(state, public)
    checks = artifact["primary_containment_checks"]
    dispatches = [index for index, row in enumerate(checks) if row["stage"] == "dispatch"]
    if change == "extra-dispatch":
        checks.insert(checks.index(next(row for row in checks if row["stage"] == "poll")),
                      copy.deepcopy(checks[dispatches[-1]]))
    else:
        checks[dispatches[-1]]["primary_source_id"] = "conflicting-source"

    with pytest.raises(ValueError):
        journey.validate_source_setup_artifact(artifact, state, public, TARGET, RUNTIME)


@pytest.mark.parametrize("cleanup_status", ["NOT_REQUIRED", "RESTORED_DISABLED"])
def test_source_setup_cleanup_guards_must_match_public_cleanup_observation(cleanup_status):
    state, public = baseline(), public_artifact()
    public["cleanup"]["status"] = cleanup_status
    artifact = source_setup_artifact(state, public)
    checks = artifact["primary_containment_checks"]
    if cleanup_status == "NOT_REQUIRED":
        finalize = [index for index, row in enumerate(checks) if row["stage"] == "finalize"]
        checks.insert(finalize[-1], {**checks[finalize[-1]], "stage": "cleanup"})
    else:
        artifact["primary_containment_checks"] = [row for row in checks if row["stage"] != "cleanup"]

    with pytest.raises(ValueError):
        journey.validate_source_setup_artifact(artifact, state, public, TARGET, RUNTIME)


def test_source_setup_rejects_legacy_receipt_without_owned_release_history():
    state, public = baseline(), public_artifact()
    artifact = source_setup_artifact(state, public)
    artifact["schema_version"] = 1
    for key in ("trust_boundary", "extra_policy_readbacks", "extra_operation_readbacks",
                "additional_owner_checks", "primary_containment_checks", "release_receipt"):
        artifact.pop(key, None)
    with pytest.raises(ValueError):
        journey.validate_source_setup_artifact(artifact, state, public, TARGET, RUNTIME)


@pytest.mark.parametrize("change", ["schema-bool", "trust-missing", "trust-cas", "trust-owner",
    "policy-missing", "policy-order", "policy-hash", "absence", "operations-missing", "operations-unbounded",
    "operations-bool", "operations-nonempty", "operations-digest", "owner-missing", "owner-scope", "owner-order",
    "owner-policy", "owner-unverified", "owner-receipt", "primary-missing", "primary-owner", "primary-token",
    "primary-lease", "primary-disabled", "primary-stage", "primary-source", "release-missing", "release-false",
    "release-scheduler", "release-project", "release-contained", "release-extra", "release-binding", "release-raw", "absence-provider", "owner-provider",
    "owner-receipt-provider", "primary-provider", "release-extra-provider", "release-primary-provider"])
@pytest.mark.parametrize("provider", ["wwr", "remotive"])
def test_source_setup_v2_requires_ordered_ownership_and_release_receipts(change, provider):
    state, public = baseline(), public_artifact(provider)
    artifact = source_setup_artifact(state, public)
    if change == "schema-bool": artifact["schema_version"] = True
    if change == "trust-missing": artifact.pop("trust_boundary")
    if change == "trust-cas": artifact["trust_boundary"]["source_policy_atomic_cas"] = True
    if change == "trust-owner": artifact["trust_boundary"]["source_policy_ownership"] = "ASSUMED"
    if change == "policy-missing": artifact["extra_policy_readbacks"].pop()
    if change == "policy-order": artifact["extra_policy_readbacks"].reverse()
    if change == "policy-hash": artifact["extra_policy_readbacks"][3]["policy_sha256"] = "9" * 64
    if change == "absence": artifact["extra_policy_readbacks"][0]["present"] = True
    if change == "operations-missing": artifact["extra_operation_readbacks"].pop()
    if change == "operations-unbounded": artifact["extra_operation_readbacks"][0]["inventory_count"] = 100
    if change == "operations-bool": artifact["extra_operation_readbacks"][0]["inventory_count"] = True
    if change == "operations-nonempty": artifact["extra_operation_readbacks"][1]["matching_operation_ids"] = ["extra-collection"]
    if change == "operations-digest": artifact["extra_operation_readbacks"][1]["matching_ids_sha256"] = "a" * 64
    if change == "owner-missing": artifact.pop("additional_owner_checks")
    if change == "owner-scope": artifact["additional_owner_checks"][1]["verification_scope"] = "CONTROLLED_TRANSPORT"
    if change == "owner-order": artifact["additional_owner_checks"][1]["stage"] = "disabled"
    if change == "owner-policy": artifact["additional_owner_checks"][1]["enabled_policy_sha256"] = "a" * 64
    if change == "owner-unverified": artifact["additional_owner_checks"][1]["verified"] = False
    if change == "owner-receipt": artifact["additional_owner_checks"][1]["receipt"]["additional_source_id"] = "another-source"
    if change == "primary-missing": artifact.pop("primary_containment_checks")
    if change == "primary-owner": artifact["primary_containment_checks"][1]["owner"] = "another-owner"
    if change == "primary-token": artifact["primary_containment_checks"][1]["token_sha256"] = "f" * 64
    if change == "primary-lease": artifact["primary_containment_checks"][1]["lease_expires_at"] = state["timestamp"]
    if change == "primary-disabled": artifact["primary_containment_checks"][1]["scheduler_contained"] = False
    if change == "primary-stage": artifact["primary_containment_checks"][2]["stage"] = "unknown"
    if change == "primary-source": artifact["primary_containment_checks"][-1]["primary_source_id"] = "another-source"
    if change == "release-missing": artifact.pop("release_receipt")
    if change == "release-false": artifact["release_receipt"]["released"] = False
    if change == "release-scheduler": artifact["release_receipt"]["receipt"]["scheduler_container_id"] = "another-container"
    if change == "release-project": artifact["release_receipt"]["receipt"]["project"] = "another-project"
    if change == "release-contained": artifact["release_receipt"]["receipt"]["scheduler_contained"] = True
    if change == "release-extra": artifact["release_receipt"]["additional_owner_release"]["enabled"] = True
    if change == "release-binding": artifact["release_receipt"]["binding"]["token_sha256"] = "a" * 64
    if change == "release-raw": artifact["primary_containment_checks"][-1]["receipt"] = {}
    if change == "absence-provider": artifact["extra_policy_readbacks"][0]["provider"] = provider
    if change == "owner-provider": artifact["additional_owner_checks"][0]["provider"] = provider
    if change == "owner-receipt-provider": artifact["additional_owner_checks"][0]["receipt"]["provider"] = provider
    if change == "primary-provider": artifact["primary_containment_checks"][1]["primary_provider"] = artifact["owned_extra"]["provider"]
    if change == "release-extra-provider": artifact["release_receipt"]["binding"]["extra_provider"] = provider
    if change == "release-primary-provider": artifact["release_receipt"]["binding"]["primary_provider"] = artifact["owned_extra"]["provider"]
    with pytest.raises(ValueError):
        journey.validate_source_setup_artifact(artifact, state, public, TARGET, RUNTIME)


@pytest.mark.parametrize("change", ["run", "source", "profile", "application", "job", "runtime", "primary", "policy", "enabled-extra", "same-source", "missing-cleanup", "extra-operation", "operation-digest", "stale", "checks", "fixture-kind", "wrong-step", "primary-provider", "same-provider", "unknown-extra", "unknown-primary"])
@pytest.mark.parametrize("provider", ["wwr", "remotive"])
def test_source_setup_rejects_unbound_or_unclean_evidence(change, provider):
    state, public = baseline(), public_artifact(provider)
    artifact = source_setup_artifact(state, public)
    if change == "run": artifact["acceptance_run_id"] = "other-run"
    if change == "source": artifact["source"] = {**SOURCE, "commit": "b" * 40}
    if change == "profile": artifact["profile_id"] = "other-profile"
    if change == "application": artifact["application_id"] = "other-app"
    if change == "job": artifact["job_id"] = "other-job"
    if change == "runtime": artifact["runtime_identity"]["images"] = {"api": "sha256:" + "b" * 64}
    if change == "primary": artifact["primary"]["source_id"] = "other-source"
    if change == "policy": artifact["primary"]["policy_sha256"] = "6" * 64
    if change == "enabled-extra": artifact["owned_extra"]["disabled"] = False
    if change == "same-source": artifact["owned_extra"]["source_id"] = public["source_id"]
    if change == "missing-cleanup": artifact["owned_extra"].pop("disabled_policy_sha256")
    if change == "extra-operation": artifact["extra_collection_operation_ids"] = ["unapproved-collect"]
    if change == "operation-digest": artifact["extra_operation_readback_sha256"] = "a" * 64
    if change == "stale": artifact["timestamp"] = "2000-01-01T00:00:00Z"
    if change == "checks": artifact["acceptance_observations"][0]["checks"][0]["passed"] = False
    if change == "fixture-kind": artifact["acceptance_observations"][0]["evidence_kind"] = "CONTROLLED_FIXTURE"
    if change == "wrong-step": artifact["acceptance_observations"][0]["step"] = 11
    if change == "primary-provider": artifact["primary"]["provider"] = artifact["owned_extra"]["provider"]
    if change == "same-provider": artifact["owned_extra"]["provider"] = provider
    if change == "unknown-extra": artifact["owned_extra"]["provider"] = "remoteok"
    if change == "unknown-primary": public["provider"] = artifact["primary"]["provider"] = "remoteok"
    with pytest.raises(ValueError):
        journey.validate_source_setup_artifact(artifact, state, public, TARGET, RUNTIME)


@pytest.mark.parametrize("setup_present,release_fails", [(False, False), (True, False), (True, True)])
def test_optional_source_setup_joins_only_after_successful_release(tmp_path, setup_present, release_fails, recovery_project_root):
    def ui_run(url, path, **kwargs):
        value = baseline()
        value["acceptance_observations"].append({"step": 9, "status": "PARTIAL", "observable_result": "Additional source configuration not observed",
            "evidence_kind": "CONTROLLED_FIXTURE", "source_commit": SOURCE["commit"], "run_id": RUN_ID,
            "continuity": {"profile_id": IDENTITY["profile_id"]},
            "checks": [{"name": name, "passed": False} for name in sorted(journey.REQUIRED_CHECKS[9])]})
        emit(path, value)
    def release(stage, context):
        assert stage == "release"
        if setup_present:
            ui = json.loads((tmp_path / "ui.json").read_text())
            public = json.loads((tmp_path / "public.json").read_text())
            emit(tmp_path / "public-source-setup.json", source_setup_artifact(ui, public))
        if release_fails:
            raise RuntimeError("controlled release failure")
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey, "_public_source_module", return_value=SimpleNamespace(run=lambda _, state, path, **kwargs: emit(path, public_artifact()))), \
            patch.object(journey, "recapture_public_baseline", side_effect=lambda original, *_: {
                **original, "job_inventory": inventory(("mock-job-1", "real-job-1"))}), \
            patch.object(journey.ui_e2e, "run", side_effect=ui_run), \
            patch.object(journey.recovery, "run", side_effect=lambda _, path, *args: emit(path, recovered(recovery_project_root))) as recovery_run:
        if release_fails:
            with pytest.raises(RuntimeError, match="release failure"):
                invoke(tmp_path, public_source_provider="wwr", public_source_preflight=release)
            recovery_run.assert_not_called()
            report = json.loads((tmp_path / "journey.json").read_text())
            assert report["steps"][8]["status"] == "PARTIAL"
            assert "source_setup" not in report
            return
        report = invoke(tmp_path, public_source_provider="wwr", public_source_preflight=release)
    assert report["steps"][8]["status"] == ("PASS" if setup_present else "PARTIAL")
    if setup_present:
        verification = report["steps"][8]["verification"]
        assert verification["evidence_artifact"] == "public-source-setup.json"
        assert verification["evidence_sha256"] == hashlib.sha256((tmp_path / "public-source-setup.json").read_bytes()).hexdigest()
        restored = journey.JourneyCheckpoint.resume(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET, "wwr").payload()
        assert restored["steps"][8]["verification"]["resume_imported"] is True
        assert restored["steps"][8]["verification"]["executed_at_utc"] == verification["executed_at_utc"]
        with (tmp_path / "public-source-setup.json").open("ab") as stream:
            stream.write(b" ")
        with pytest.raises(ValueError, match="Source setup evidence reference hash mismatch"):
            journey.JourneyCheckpoint.resume(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET, "wwr")


@pytest.mark.parametrize("execution_scope,expected_status", [("LIVE_PUBLIC_READ_ONLY", "PASS"), ("CONTROLLED_TRANSPORT", "NOT_RUN")])
@pytest.mark.parametrize("provider", ["wwr", "remotive"])
def test_actual_source_setup_publisher_schema_joins_without_relabeling(tmp_path, execution_scope, expected_status, provider):
    """Use the real serializer, not a duplicate fixture envelope; no HTTP/browser execution."""
    producer = pytest.importorskip("cli.acceptance_source_setup")
    state, public = baseline(), public_artifact(provider)
    sample = source_setup_artifact(state, public)
    if execution_scope == "CONTROLLED_TRANSPORT":
        source_setup_controlled(sample)
    path = tmp_path / "public-source-setup.json"
    # Only serializer state is seeded. This verifies the schema contract and
    # earns no browser/provider acceptance; any accidental HTTP call fails.
    def no_request(*args, **kwargs):
        raise AssertionError("Schema test must not perform HTTP requests")
    with patch.object(journey.httpx, "Client") as client:
        client.return_value.request.side_effect = no_request
        wrapped = producer.compose_owned_public_containment(lambda *_: None,
            base_url=TARGET["base_url"], baseline=state, acceptance_run_id=RUN_ID,
            artifact_path=path, primary_provider=provider, runtime_identity=sample["runtime_identity"], execution_scope=execution_scope,
            **({"request": no_request} if execution_scope == "CONTROLLED_TRANSPORT" else {}))
        composed = wrapped.composed if execution_scope == "LIVE_PUBLIC_READ_ONLY" else wrapped
        composed.primary = sample["primary"]
        composed.extra_id = sample["owned_extra"]["source_id"]
        composed.enabled_policy_sha = sample["owned_extra"]["enabled_policy_sha256"]
        composed.disabled_policy_sha = sample["owned_extra"]["disabled_policy_sha256"]
        composed.extra_disabled = True
        composed.extra_operation_ids = []
        composed.extra_operation_readback_sha = sample["extra_operation_readback_sha256"]
        composed.policy_checks = sample["extra_policy_readbacks"]
        composed.operation_checks = sample["extra_operation_readbacks"]
        composed.additional_owner_checks = sample["additional_owner_checks"]
        composed.primary_containment_checks = sample["primary_containment_checks"]
        composed.release_receipt = sample["release_receipt"]
        composed.additional_release_receipt = sample["additional_owner_checks"][-1]
        composed.observation = sample["acceptance_observations"][0]
        composed._publish_after_release()
        client.return_value.request.assert_not_called()
    artifact, _ = journey._read_artifact(path)
    assert artifact["result"] == expected_status
    row = journey.validate_source_setup_artifact(artifact, state, public, TARGET, RUNTIME)
    assert row["status"] == expected_status and row["evidence_kind"] == "PUBLIC_READ_ONLY"


def test_controlled_source_setup_does_not_replace_prior_ui_partial(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET)
    state, public = baseline(), public_artifact()
    artifact = source_setup_artifact(state, public)
    source_setup_controlled(artifact)
    path = tmp_path / "public-source-setup.json"
    emit(path, artifact)
    checkpoint.binding.update(runtime=RUNTIME, source_setup={"artifact": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    original = {"number": 9, "status": "PARTIAL", "verification": {"evidence_artifact": "ui.json"}}
    checkpoint.binding["steps"][8] = copy.deepcopy(original)
    checkpoint.record_source_setup(state, public)
    assert checkpoint.binding["steps"][8] == original


def _employer_opt_in_baseline():
    from packages.persistence.job_inventory import digest, snapshot_digest
    from tests.unit.test_acceptance_employer_verification_opt_in import (
        _controlled_profile, _controlled_ui_artifact,
    )

    state = baseline()
    full = complete_inventory(1)
    full["jobs"][0]["job_id"] = "mock-job-1"
    full["sha256"] = digest(full["jobs"])
    full["snapshot_sha256"] = snapshot_digest(full["profile_id"], full["profile_version"], full["jobs"])
    profile = _controlled_profile(profile_id=IDENTITY["profile_id"], version=full["profile_version"])
    state.update(_controlled_ui_artifact(profile=profile, source=SOURCE, run_id=RUN_ID,
                                        origin=TARGET["base_url"], inventory=full))
    return state


def _emit_opt_in_ui(url, path, *, onboarding=False, acceptance_run_id=None,
                    runtime_identity=None, employer_verification=False):
    assert url == TARGET["base_url"] and onboarding is True
    assert acceptance_run_id == RUN_ID and employer_verification is True
    assert runtime_identity == {key: RUNTIME[key] for key in ("source_manifest_sha256", "images")}
    emit(path, _employer_opt_in_baseline())


def test_default_journey_keeps_legacy_ui_signature_without_opt_in_keyword(tmp_path):
    calls = []

    def legacy_ui(url, path, onboarding=False, acceptance_run_id=None):
        calls.append((url, onboarding, acceptance_run_id))
        emit(path, baseline())

    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", new=legacy_ui), \
            patch.object(journey, "_public_source_module") as public_module:
        report = invoke(tmp_path, stop_after_ui=True)
    assert calls == [(TARGET["base_url"], True, RUN_ID)]
    assert report["employer_verification"] is False
    assert "employer_verification_opt_in" not in json.loads((tmp_path / "ui.json").read_text())
    assert report["steps"][3]["status"] == "PASS"
    assert report["steps"][10]["status"] == "NOT_RUN"
    public_module.assert_not_called()


@pytest.mark.parametrize("value", [None, 0, 1, "true", [], {}])
def test_journey_rejects_non_boolean_opt_in_before_source_or_runtime(tmp_path, value):
    with patch.object(journey, "current_source") as source, \
            patch.object(journey, "preflight") as runtime, \
            patch.object(journey.ui_e2e, "run") as ui, \
            patch.object(journey, "_public_source_module") as public:
        with pytest.raises(ValueError, match="boolean"):
            invoke(tmp_path, employer_verification=value)
    source.assert_not_called()
    runtime.assert_not_called()
    ui.assert_not_called()
    public.assert_not_called()


@pytest.mark.parametrize("provider,callback", [(None, None), ("wwr", None), ("remoteok", None)])
def test_true_opt_in_requires_explicit_supported_public_plan_before_runtime(tmp_path, provider, callback):
    with patch.object(journey, "current_source") as source, \
            patch.object(journey, "preflight") as runtime, \
            patch.object(journey.ui_e2e, "run") as ui, \
            patch.object(journey, "_public_source_module") as public:
        with pytest.raises(ValueError):
            invoke(tmp_path, employer_verification=True, public_source_provider=provider,
                   public_source_preflight=callback)
    source.assert_not_called()
    runtime.assert_not_called()
    ui.assert_not_called()
    public.assert_not_called()


@pytest.mark.parametrize("saved,requested", [
    (True, False), (False, True), (1, True), (0, False), ("true", True), (None, False),
])
def test_checkpoint_opt_in_identity_rejects_toggles_and_boolean_lookalikes(tmp_path, saved, requested):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET,
        public_source_provider="wwr", employer_verification=True)
    checkpoint.binding["employer_verification"] = saved
    checkpoint.persist()
    with pytest.raises(ValueError, match="identity mismatch"):
        journey.JourneyCheckpoint.resume(checkpoint.path, RUN_ID, SOURCE, TARGET,
            public_source_provider="wwr", employer_verification=requested)


def test_historical_missing_opt_in_is_compatible_only_with_false(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET,
                                                  public_source_provider="wwr")
    checkpoint.binding.pop("employer_verification")
    checkpoint.persist()
    restored = journey.JourneyCheckpoint.resume(checkpoint.path, RUN_ID, SOURCE, TARGET,
                                                public_source_provider="wwr")
    assert restored.binding["employer_verification"] is False
    with pytest.raises(ValueError, match="identity mismatch"):
        journey.JourneyCheckpoint.resume(checkpoint.path, RUN_ID, SOURCE, TARGET,
            public_source_provider="wwr", employer_verification=True)


@pytest.mark.parametrize("provider", ["wwr", "remotive"])
def test_opted_in_ui_segment_binds_option_without_running_public_or_adding_acceptance(tmp_path, provider):
    from unittest.mock import Mock

    public = Mock()
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", new=_emit_opt_in_ui), \
            patch.object(journey, "_public_source_module", return_value=SimpleNamespace(run=public)), \
            patch.object(journey.recovery, "run") as recovery:
        report = invoke(tmp_path, employer_verification=True, public_source_provider=provider,
                        public_source_preflight=lambda *_: None, stop_after_ui=True)
    assert report["employer_verification"] is True
    assert report["segments"]["ui"]["status"] == "COMPLETE"
    assert report["segments"]["public"]["status"] == report["segments"]["recovery"]["status"] == "NOT_RUN"
    assert report["scoreboard"]["observed_PASS"] == 1
    assert report["scoreboard"]["NOT_RUN"] == 59
    assert all(row["status"] == "NOT_RUN" for row in report["steps"][22:31])
    assert "--employer-verification" in report["steps"][3]["verification"]["command"]
    public.assert_not_called()
    recovery.assert_not_called()
    restored = journey.JourneyCheckpoint.resume(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET,
        public_source_provider=provider, employer_verification=True).payload()
    assert restored["segments"]["ui"] == report["segments"]["ui"]
    assert restored["steps"][3]["verification"]["resume_imported"] is True
    assert restored["review_status"] == "NOT_RUN"


@pytest.mark.parametrize("requested,emitted", [(True, False), (False, True)])
def test_ui_witness_option_mismatch_stops_before_public_or_recovery(tmp_path, requested, emitted):
    from unittest.mock import Mock

    public = Mock()

    def ui(url, path, **kwargs):
        emit(path, _employer_opt_in_baseline() if emitted else baseline())

    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", side_effect=ui), \
            patch.object(journey, "_public_source_module", return_value=SimpleNamespace(run=public)), \
            patch.object(journey.recovery, "run") as recovery:
        with pytest.raises(ValueError):
            invoke(tmp_path, employer_verification=requested, public_source_provider="wwr",
                   public_source_preflight=lambda *_: None)
    saved = json.loads((tmp_path / "journey.json").read_text())
    assert saved["segments"]["ui"]["status"] == "FAIL"
    assert saved["segments"]["public"]["status"] == saved["segments"]["recovery"]["status"] == "NOT_RUN"
    public.assert_not_called()
    recovery.assert_not_called()


@pytest.mark.parametrize("change", ["activation-digest", "saved-policy-digest", "source", "run", "timestamp", "profile"])
def test_resume_rejects_modified_opt_in_witness_bytes_before_any_producer(tmp_path, change):
    from unittest.mock import Mock

    public = Mock()
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", new=_emit_opt_in_ui), \
            patch.object(journey, "_public_source_module", return_value=SimpleNamespace(run=public)):
        invoke(tmp_path, employer_verification=True, public_source_provider="wwr",
               public_source_preflight=lambda *_: None, stop_after_ui=True)
    path = tmp_path / "ui.json"
    artifact = json.loads(path.read_text())
    witness = artifact["employer_verification_opt_in"]
    if change == "activation-digest": witness["activation_id_sha256"] = "f" * 64
    elif change == "saved-policy-digest": witness["saved_policy_sha256"] = "f" * 64
    elif change == "source": witness["source"]["commit"] = "f" * 40
    elif change == "run": witness["acceptance_run_id"] = "another-run"
    elif change == "timestamp": witness["saved_at_utc"] = "2020-01-01T00:00:00+00:00"
    elif change == "profile": witness["profile_id"] = "another-profile"
    emit(path, artifact)  # Keep the previously sealed outer artifact hash unchanged.
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight") as runtime, \
            patch.object(journey.ui_e2e, "run") as ui, \
            patch.object(journey, "_public_source_module", return_value=SimpleNamespace(run=public)), \
            patch.object(journey.recovery, "run") as recovery:
        with pytest.raises(ValueError, match="hash mismatch"):
            invoke(tmp_path, employer_verification=True, public_source_provider="wwr",
                   public_source_preflight=lambda *_: None, resume=True)
    runtime.assert_not_called()
    ui.assert_not_called()
    public.assert_not_called()
    recovery.assert_not_called()


def test_resume_rechecks_witness_semantics_even_when_outer_bytes_are_rebound(tmp_path):
    with patch.object(journey, "current_source", return_value=SOURCE), \
            patch.object(journey, "preflight", return_value=RUNTIME), \
            patch.object(journey.ui_e2e, "run", new=_emit_opt_in_ui):
        invoke(tmp_path, employer_verification=True, public_source_provider="wwr",
               public_source_preflight=lambda *_: None, stop_after_ui=True)
    path = tmp_path / "ui.json"
    artifact = json.loads(path.read_text())
    artifact["employer_verification_opt_in"]["checks"]["normal_save_observed"] = False
    emit(path, artifact)
    checkpoint_path = tmp_path / "journey.json"
    saved = json.loads(checkpoint_path.read_text())
    saved["segments"]["ui"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    emit(checkpoint_path, saved)
    with pytest.raises(ValueError, match="witness"):
        journey.JourneyCheckpoint.resume(checkpoint_path, RUN_ID, SOURCE, TARGET,
            public_source_provider="wwr", employer_verification=True)


def test_ui_save_witness_alone_never_creates_any_numbered_pass(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET,
        public_source_provider="wwr", employer_verification=True)
    state = _employer_opt_in_baseline()
    state["acceptance_observations"] = []
    checkpoint.binding.update(runtime=RUNTIME, frontend_build={"status": "PASS"})
    checkpoint.complete_segment("ui", state, "f" * 64)
    assert len(checkpoint.binding["steps"]) == 60
    assert [row["number"] for row in checkpoint.binding["steps"]] == list(range(1, 61))
    assert {row["status"] for row in checkpoint.binding["steps"]} == {"NOT_RUN"}
    assert checkpoint.binding["scoreboard"]["observed_PASS"] == 0
    assert checkpoint.binding["result"] == "PARTIAL"


def test_ui_save_witness_cannot_predate_the_actual_journey_start(tmp_path):
    checkpoint = journey.JourneyCheckpoint.create(tmp_path / "journey.json", RUN_ID, SOURCE, TARGET,
        public_source_provider="wwr", employer_verification=True)
    state = _employer_opt_in_baseline()
    state["employer_verification_opt_in"]["saved_at_utc"] = (
        datetime.fromisoformat(checkpoint.binding["started_at_utc"]) - timedelta(seconds=1)).isoformat()
    checkpoint.binding.update(runtime=RUNTIME, frontend_build={"status": "PASS"})
    with pytest.raises(ValueError, match="predates"):
        checkpoint.complete_segment("ui", state, "f" * 64)


@pytest.mark.parametrize("version", ["reviewed", "f" * 63, "g" * 64, "f" * 65])
def test_step36_prepared_pair_requires_hashed_profile_version(version):
    artifact = application_receipt_artifact(36)
    artifact["prepared_document_pair"]["profile_version"] = version

    with pytest.raises(ValueError, match="Criterion 36"):
        application_receipt_rows(artifact)


@pytest.mark.parametrize("change", ["missing-receipt", "empty-receipt", "non-digest-profile-version", "uppercase-profile-version", "short-profile-version", "nonhex-profile-version", "non-string-profile-version"])
def test_step36_rejects_missing_or_malformed_historical_receipt(change):
    artifact = application_receipt_artifact(36)
    if change == "missing-receipt":
        artifact.pop("prepared_document_pair")
    elif change == "empty-receipt":
        artifact["prepared_document_pair"].clear()
    else:
        invalid_versions = {
            "non-digest-profile-version": "not-a-digest",
            "uppercase-profile-version": "C" * 64,
            "short-profile-version": "c" * 63,
            "nonhex-profile-version": "g" * 64,
            "non-string-profile-version": 7,
        }
        artifact["prepared_document_pair"]["profile_version"] = invalid_versions[change]
    with pytest.raises(ValueError, match="Criterion 36|continuity"):
        application_receipt_rows(artifact)
