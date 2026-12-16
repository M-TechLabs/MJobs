"""Synthetic, offline regression tests for Project-first Ready intake."""
from datetime import datetime, timedelta, timezone
import copy
import gc
import hashlib
import io
import json
from types import ModuleType, SimpleNamespace
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import tools.verification.project_ready_queue as queue_module

from tools.verification.project_ready_queue import (
    KNOWN_PILOT_TOOLING_PATHS, MAX_LIVE_CALLS, MAX_LIVE_GITHUB_CALLS,
    MAX_LIVE_ORCA_CALLS, MAX_ORCA_CALLS_PER_OWNERSHIP_PASS, MAX_ORCA_WORKERS,
    OwnershipRace, SourceError, _active_worker_rows,
    _field_value, _load_reviewed_ownership, _owners_from_rows, _pilot_path_issue,
    _live_owners_once, _reviewed_ownership_path, _reviewed_task_scope,
    classify_task_scope, evaluate, live_owners, live_snapshot, orca_json,
    project_items_query, reconcile_owner_inventory,
)
from unittest.mock import patch


NOW = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)


def snapshot():
    return {
        "schema_version": 1,
        "generated_at": NOW.isoformat(),
        "project_complete": True,
        "issues_complete": True,
        "owners_complete": True,
        "project_items": [
            {"issue_number": 12, "repository": "MulattoTech/MJobs", "status": "Ready",
             "priority": "P1", "area": "matching", "category": "feature"},
            {"issue_number": 10, "repository": "MulattoTech/MJobs", "status": "Ready",
             "priority": "P0", "area": "data", "category": "feature"},
        ],
        "issues": [
            {"number": 10, "state": "open", "title": "P0 issue", "labels": ["priority:P0"], "blocked_by": [],
             "sub_issues": [], "hierarchy_complete": True},
            {"number": 12, "state": "open", "title": "P1 issue", "labels": ["priority:P1"], "blocked_by": [],
             "sub_issues": [], "hierarchy_complete": True},
        ],
        "open_pull_requests": [],
        "owners": [],
    }


class ProjectReadyQueueTests(unittest.TestCase):
    def test_frozen_positive_fixture_is_deterministic_and_pilot_scoped(self):
        fixture = Path(__file__).parents[1] / "fixtures" / "project_ready_queue_positive.json"
        data = json.loads(fixture.read_text(encoding="utf-8"))
        result = evaluate(data, now=NOW, pilot=True, pilot_issues={10, 12})
        self.assertEqual(result["state"], "READY")
        self.assertEqual([item["issue"] for item in result["candidates"]], [10, 12])
        self.assertEqual(result["rejected_ready_cards"], [
            {"issue": 13, "reasons": ["outside authorized pilot membership"]}
        ])
        self.assertEqual(result["authorization"], "none; /goal alone does not authorize implementation")

    def test_documented_offline_command_matches_bounded_expected_output(self):
        root = Path(__file__).parents[2]
        result = subprocess.run([
            sys.executable, "-m", "tools.verification.project_ready_queue",
            "--snapshot", "tests/fixtures/project_ready_queue_positive.json",
            "--now", "2026-12-14T18:00:00Z", "--pilot", "--pilot-issue", "10",
            "--pilot-issue", "12", "--dry-run",
        ], cwd=root, text=True, encoding="utf-8", errors="replace", capture_output=True,
           timeout=15, check=False)
        expected = (root / "tests/fixtures/project_ready_queue_positive.expected.json").read_text(encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, expected.rstrip("\n") + "\n")
        self.assertLessEqual(len(result.stdout.encode("utf-8")), 3000)

    def test_admission_status_is_read_only_and_available_after_restart(self):
        from tools.verification.dependency_admission import (
            DependencyContract, DependencyKind, DependencyPin, ScopeIdentity,
        )
        from tools.verification.dependency_admission_controller import Registration
        from tools.verification.dependency_admission_orca import LaunchSettings, Placement
        from tools.verification.dependency_admission_store import DependencyAdmissionStore
        import tools.verification.project_ready_queue as queue_module

        run_id = "run_status01"
        scope = ScopeIdentity("project-1", run_id, "campaign-1")
        pin = DependencyPin("dep-status", DependencyKind.PRODUCER_TASK, "task_producer",
                            producer_actor_id="producer")
        reg = Registration(31, "task_status01", "registered-agent", "worker-agent",
                           DependencyContract((pin,), scope), "b" * 64,
                           LaunchSettings("codex-gpt-6-luna-medium"),
                           Placement.existing("id:workspace-approved"))
        tempdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tempdir.cleanup)
        path = Path(tempdir.name) / "status.sqlite3"
        writable = DependencyAdmissionStore(path)
        from tools.verification.dependency_admission_controller import _identity
        intent_id = _identity("intent", run_id, reg.task_id, scope.campaign_id,
                              reg.contract.fingerprint)
        intent = writable.admit_intent(
            intent_id=intent_id, task_id=reg.task_id, run_id=run_id,
            campaign_id=scope.campaign_id, contract_fingerprint=reg.contract.fingerprint,
            campaign_fingerprint="b" * 64, retry_limit=1, expected_version=0)
        claim = writable.claim_delivery(intent_id, expected_version=intent.version,
                                        attempt_id="attempt-status")
        writable.bind_dispatch(intent_id, expected_version=claim.version,
                               attempt_id=claim.attempt_id, actual_dispatch_id="ctx_secret123",
                               authenticated_receipt_ref="private-receipt-value")
        writable.record_worker_result(intent_id, attempt_id=claim.attempt_id,
                                      dispatch_id="ctx_secret123", result="FAILED",
                                      outcome="settled test result")
        writable.record_event(intent_id, attempt_id=claim.attempt_id, event_id="evt-status",
                              event_type="ORCA_BLOCKER_REPORT", payload={
                                  "task_id": reg.task_id,
                                  "run_id": run_id,
                                  "campaign_id": scope.campaign_id,
                                  "contract_fingerprint": reg.contract.fingerprint,
                                  "campaign_fingerprint": "b" * 64,
                                  "dispatch_id": "ctx_secret123",
                                  "class": "temporary_missing_evidence",
                                  "missing_dependencies": [pin.id],
                                  "summary": "private-worker-summary",
                                  "evidence_refs": [["sha256", "c" * 64]],
                              })
        before_intent = writable.get_intent(intent_id)
        before_events = writable.events(intent_id)

        def load_inputs():
            return SimpleNamespace(
                store=DependencyAdmissionStore.open_read_only(path),
                run_id=run_id,
                scope=scope,
                registrations=(reg,),
                remediation_rules=(),
            )

        runtime_module = ModuleType("tools.verification.dependency_admission_runtime")
        runtime_module.load_status_inputs = load_inputs
        with patch.dict(sys.modules, {runtime_module.__name__: runtime_module}):
            with patch.object(queue_module, "live_snapshot",
                              side_effect=AssertionError("selector must not run")):
                with patch.object(queue_module, "evaluate",
                                  side_effect=AssertionError("selector must not run")):
                    with patch("sys.stdout", new=io.StringIO()) as output:
                        assert queue_module.main(["--admission-status"]) == 0
                        first = json.loads(output.getvalue())
                    assert first["read_only"] is True and first["complete"] is True
                    assert first["tasks"][0]["intent"]["state"] == "FAILED"
                    first_text = json.dumps(first, sort_keys=True)
                    for private in ("ctx_secret123", "private-receipt-value", "private-worker-summary",
                                    "c" * 64, str(path)):
                        assert private not in first_text

                    # Reopen the existing file in mode=ro as a restarted process would.
                    with patch("sys.stdout", new=io.StringIO()) as output:
                        assert queue_module.main(["--admission-status"]) == 0
                        second_text = json.dumps(json.loads(output.getvalue()), sort_keys=True)
        assert second_text == first_text
        final_store = DependencyAdmissionStore.open_read_only(path)
        self.assertTrue(final_store.read_only)
        self.assertEqual(final_store.get_intent(intent_id), before_intent)
        self.assertEqual(final_store.events(intent_id), before_events)
        gc.collect()

    def test_admission_status_missing_or_unsupported_inputs_are_actionable_and_bounded(self):
        import tools.verification.project_ready_queue as queue_module

        secret_path = str(Path(tempfile.gettempdir()) / "private-status-config")
        runtime_module = ModuleType("tools.verification.dependency_admission_runtime")
        runtime_module.load_status_inputs = lambda: (_ for _ in ()).throw(
            RuntimeError(f"cannot open {secret_path}"))
        with patch.dict(sys.modules, {runtime_module.__name__: runtime_module}):
            with patch.object(queue_module, "live_snapshot", side_effect=AssertionError("selector ran")):
                with patch("sys.stdout", new=io.StringIO()) as output:
                    self.assertEqual(queue_module.main(["--admission-status"]), 2)
                    text = output.getvalue()
        data = json.loads(text)
        self.assertEqual(data["state"], "BLOCKED_STATUS_INPUTS")
        self.assertIn("next_step", data)
        self.assertLess(len(text.encode("utf-8")), 1000)
        self.assertNotIn(secret_path, text)

    def test_admission_status_does_not_initialize_an_absent_ledger(self):
        from tools.verification.dependency_admission_store import DependencyAdmissionStore
        import tools.verification.project_ready_queue as queue_module

        tempdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tempdir.cleanup)
        absent = Path(tempdir.name) / "missing.sqlite3"
        runtime_module = ModuleType("tools.verification.dependency_admission_runtime")
        runtime_module.load_status_inputs = lambda: DependencyAdmissionStore.open_read_only(absent)
        with patch.dict(sys.modules, {runtime_module.__name__: runtime_module}):
            with patch.object(queue_module, "live_snapshot", side_effect=AssertionError("selector ran")):
                with patch("sys.stdout", new=io.StringIO()) as output:
                    self.assertEqual(queue_module.main(["--admission-status"]), 2)
                    data = json.loads(output.getvalue())
        self.assertEqual(data["state"], "BLOCKED_STATUS_INPUTS")
        self.assertTrue(data["read_only"])
        self.assertFalse(absent.exists())

    def test_admission_status_rejects_other_modes_before_loading_runtime(self):
        import tools.verification.project_ready_queue as queue_module

        runtime_module = ModuleType("tools.verification.dependency_admission_runtime")
        runtime_module.load_status_inputs = lambda: (_ for _ in ()).throw(
            AssertionError("status runtime should not load for mixed modes"))
        with patch.dict(sys.modules, {runtime_module.__name__: runtime_module}):
            with patch("sys.stdout", new=io.StringIO()) as output:
                self.assertEqual(queue_module.main(["--admission-status", "--admission-reconcile"]), 2)
                self.assertEqual(json.loads(output.getvalue())["state"], "BLOCKED_STATUS_INPUTS")

    def test_worker_done_wake_authenticates_before_loading_live_selector(self):
        from tools.verification.dependency_admission_controller import (
            Gates, Registration, VerifiedWorkerDoneWake,
        )
        from tools.verification.dependency_admission import DependencyContract, EvaluationContext
        from tools.verification.dependency_admission_orca import LaunchSettings, Placement
        from tools.verification.dependency_admission_store import DependencyAdmissionStore

        tempdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tempdir.cleanup)

        run_id = "run_abcdef"
        reg = Registration(41, "task_abcdef", "registered-agent", "worker-agent",
                           DependencyContract(), "b" * 64,
                           LaunchSettings("codex-gpt-6-luna-medium"),
                           Placement.existing("id:workspace-approved"))

        class Runtime:
            def __init__(self):
                self.run_id = run_id
                from tools.verification.dependency_admission import ScopeIdentity
                self.scope = ScopeIdentity("project-1", run_id, "campaign-1")
                self.trusted_verifier_ids = frozenset()
                self.store = DependencyAdmissionStore(Path(tempdir.name) / "wake.sqlite3")
                self.transport = SimpleNamespace(
                    list_tasks=lambda run: SimpleNamespace(
                        run_id=run, legacy_read_only=False,
                        tasks=({"id": reg.task_id, "status": "ready", "dispatchId": None,
                                "spec": "registered"},)))
                self.calls = []
                self.wake = VerifiedWorkerDoneWake(
                    run_id, reg.task_id, "ctx_abcdef", "msg_abcdef", "succeeded", "auth-ref")

            def verify_worker_done_wake(self, *args):
                self.calls.append(("verify", args))
                return self.wake

            def registrations(self, run):
                self.calls.append(("registrations", run))
                return (reg,)

            def remediation_rules(self):
                return ()

            def report_messages(self, run):
                return ()

            def delivery_context(self, *args):
                return None

            def gates(self, run, task):
                self.calls.append(("gates", task))
                return Gates(False, False, False, False, True, "clear")

            def evidence(self, registration):
                self.calls.append(("evidence", registration.task_id))
                return EvaluationContext({}, scope=self.scope, trusted_verifier_ids=self.trusted_verifier_ids)

            def launch(self, *args, **kwargs):
                self.calls.append(("launch", args, kwargs))
                return SimpleNamespace(outcome="ready", dispatch_id="ctx_launch01", reason="ready")

            def bind_launch(self, intent_id, attempt_id, outcome):
                self.calls.append(("bind", intent_id))
                current = self.store.get_intent(intent_id)
                return self.store.bind_dispatch(
                    intent_id, expected_version=current.version, attempt_id=attempt_id,
                    actual_dispatch_id=outcome.dispatch_id,
                    authenticated_receipt_ref=f"receipt-{outcome.dispatch_id}")

            def reconcile_launch(self, *args):
                self.calls.append(("reconcile", args))

        runtime = Runtime()
        module = ModuleType("tools.verification.dependency_admission_runtime")
        module.load_runtime = lambda: runtime
        selector_calls = []
        def selector(*args, **kwargs):
            assert runtime.calls and runtime.calls[0][0] == "verify"
            selector_calls.append(True)
            return {"state": "READY", "candidates": [{"issue": 41}]}

        with patch.dict(sys.modules, {module.__name__: module}):
            with patch.object(queue_module, "live_snapshot", return_value={"selector": "snapshot"}):
                with patch.object(queue_module, "evaluate", side_effect=selector):
                    with patch("sys.stdout", new=io.StringIO()) as output:
                        self.assertEqual(queue_module.main([
                            "--admission-worker-done", "--run-id", run_id,
                            "--task-id", reg.task_id, "--dispatch-id", "ctx_abcdef",
                            "--message-id", "msg_abcdef",
                        ]), 0)
                        data = json.loads(output.getvalue())
        self.assertEqual(selector_calls, [True])
        self.assertEqual(data["candidates"][0]["state"], "DISPATCHED")

    def test_worker_done_wake_rejects_unauthenticated_before_selector_and_help_is_truthful(self):
        from tools.verification.dependency_admission import ScopeIdentity

        class Runtime:
            run_id = "run_abcdef"
            scope = ScopeIdentity("project-1", "run_abcdef", "campaign-1")
            def verify_worker_done_wake(self, *args):
                raise RuntimeError("private readback detail")

        module = ModuleType("tools.verification.dependency_admission_runtime")
        module.load_runtime = lambda: Runtime()
        with patch.dict(sys.modules, {module.__name__: module}):
            with patch.object(queue_module, "live_snapshot",
                              side_effect=AssertionError("selector must not run")):
                with patch("sys.stdout", new=io.StringIO()) as output:
                    self.assertEqual(queue_module.main([
                        "--admission-worker-done", "--run-id", "run_abcdef",
                        "--task-id", "task_abcdef", "--dispatch-id", "ctx_abcdef",
                        "--message-id", "msg_abcdef",
                    ]), 2)
                    body = output.getvalue()
        self.assertNotIn("private readback detail", body)
        self.assertEqual(json.loads(body)["state"], "BLOCKED_ADMISSION_WAKE")
        with patch("sys.stdout", new=io.StringIO()) as output:
            with self.assertRaises(SystemExit):
                queue_module.main(["--help"])
            help_text = output.getvalue()
        normalized_help = " ".join(help_text.split())
        self.assertIn("automation triggers do not expose worker_done", normalized_help)
        self.assertIn("not an automation trigger or inbox poll", normalized_help)

    def test_rest_custom_field_query_is_repeatable_and_percent_encoded(self):
        query = project_items_query([424527177, 424528328])
        self.assertEqual(query, "per_page=100&fields%5B%5D=424527177&fields%5B%5D=424528328")
        self.assertEqual(_field_value([{"name": "Status", "value": {"name": {"raw": "Ready"}}}], "Status"), "Ready")
        self.assertEqual(_field_value([{"name": "Area", "value": {"raw": "matching"}}], "Area"), "matching")

    def test_mocked_465_card_live_pilot_snapshot_handles_archived_status_and_path_owner(self):
        status_names = ["Todo", "Ready", "In Progress", "Done", "Verification", "Blocked", "In Review"]
        nonready = ["Todo", "In Progress", "Done", "Verification", "Blocked", "In Review"]
        numbers = [389, 919, *(1000 + i for i in range(463))]
        archived_number = numbers[-1]
        blockers = []
        project_fields = [
            {"id": 10, "name": "Status"}, {"id": 11, "name": "Priority"},
            {"id": 12, "name": "Area"}, {"id": 13, "name": "Category"},
            {"id": 14, "name": "Acceptance"}, {"id": 15, "name": "Parent issue"},
        ]
        rest_items = []
        for index, number in enumerate(numbers):
            status = ("Ready" if number == 389 or number == archived_number
                      else "Verification" if number == 919 else nonready[index % len(nonready)])
            fields = [] if number == archived_number else [
                {"name": "Status", "value": {"name": {"raw": status}}},
                {"name": "Priority", "value": {"name": {"raw": "P2"}}},
                {"name": "Area", "value": {"raw": "matching"}},
                {"name": "Category", "value": {"raw": "feature"}},
            ]
            content = {"number": number, "repository_url": "https://api.github.com/repos/MulattoTech/MJobs",
                       "state": "open", "title": f"Issue {number}", "body": "",
                       "labels": [{"name": "priority:P2"}]}
            item = {"id": f"PVTI_{number}", "content_type": "Issue", "content": content, "fields": fields}
            if number == archived_number:
                item["archived_at"] = "2026-12-14T18:00:00Z"
            rest_items.append(item)

        def fake_gh_json(path):
            if path == "/users/MulattoTech/projectsV2/1":
                return {"public": True, "number": 1}
            if path == "/users/MulattoTech/projectsV2/1/fields":
                return project_fields
            if path.startswith("/users/MulattoTech/projectsV2/1/items/"):
                return {"fields": [{"name": "Parent issue", "value": None}]}
            raise AssertionError(f"unexpected gh_json path {path}")

        def fake_gh_pages(path, **kwargs):
            if path.startswith("/users/MulattoTech/projectsV2/1/items?"):
                return rest_items
            if "/dependencies/blocked_by?" in path:
                return blockers
            if "/sub_issues?" in path:
                return []
            if "/pulls?state=open" in path or "/timeline?" in path:
                return []
            raise AssertionError(f"unexpected gh_pages path {path}")

        outside_owner = {"issue_numbers": [], "owned_paths": ["packages/persistence/profile_restore.py"],
                         "active": True, "fresh": True, "ambiguous": False}
        with patch("tools.verification.project_ready_queue.gh_json", side_effect=fake_gh_json), \
             patch("tools.verification.project_ready_queue.gh_pages", side_effect=fake_gh_pages), \
             patch("tools.verification.project_ready_queue.live_owners", return_value=[outside_owner]):
            data = live_snapshot(pilot=True, pilot_issues={389})

        self.assertEqual(len(data["project_items"]), 464)
        self.assertNotIn(archived_number, {item["issue_number"] for item in data["project_items"]})
        self.assertIn("Verification", {item["status"] for item in data["project_items"]})
        self.assertTrue(set(status_names).issubset({item["status"] for item in data["project_items"]}))
        blockers[:] = [{"number": number} for number in numbers[2:102]]
        with patch("tools.verification.project_ready_queue.gh_json", side_effect=fake_gh_json), \
             patch("tools.verification.project_ready_queue.gh_pages", side_effect=fake_gh_pages), \
             patch("tools.verification.project_ready_queue.live_owners", return_value=[outside_owner]):
            with self.assertRaisesRegex(SourceError, "100 reachable issue records"):
                live_snapshot(pilot=True, pilot_issues={389})
        blockers.clear()
        data["project_items"].append({"issue_number": archived_number, "repository": "MulattoTech/MJobs",
            "status": "Ready", "archived_at": "2026-12-14T18:00:00Z"})
        result = evaluate(data, now=datetime.now(timezone.utc), pilot=True, pilot_issues={389})
        self.assertEqual([candidate["issue"] for candidate in result["candidates"]], [389])
        self.assertNotIn(919, [candidate["issue"] for candidate in result["candidates"]])

        overlap = copy.deepcopy(data)
        overlap["owners"] = [{**outside_owner, "owned_paths": ["apps/browser-companion/src/selector.ts"]}]
        blocked = evaluate(overlap, now=datetime.now(timezone.utc), pilot=True, pilot_issues={389})
        self.assertEqual(blocked["candidates"], [])
        self.assertIn("overlapping active owner", blocked["rejected_ready_cards"][0]["reasons"])

        unknown = copy.deepcopy(data)
        unknown["owners"] = [{**outside_owner, "owned_paths": []}]
        with self.assertRaisesRegex(SourceError, "empty Orca issue scope"):
            evaluate(unknown, now=datetime.now(timezone.utc), pilot=True, pilot_issues={389})
        with self.assertRaisesRegex(SourceError, "empty Orca issue scope"):
            evaluate(copy.deepcopy(data), now=datetime.now(timezone.utc))

    def test_candidate_specific_inventory_ignores_known_unrelated_fleet_churn(self):
        reconcile_owner_inventory({"old": {701}}, {"new": {702}}, {389})
        reconcile_owner_inventory({"old": set()}, {"new": set()}, {389})
        with self.assertRaises(OwnershipRace):
            reconcile_owner_inventory({"old": {389}}, {}, {389})
        with self.assertRaises(OwnershipRace):
            reconcile_owner_inventory({}, {"new": {389}}, {389})

    def test_ownership_inventory_gets_two_bounded_retries(self):
        with patch("tools.verification.project_ready_queue._live_owners_once",
                   side_effect=[OwnershipRace("race one"), OwnershipRace("race two"), []]) as read:
            self.assertEqual(live_owners({389}), [])
        self.assertEqual(read.call_count, 3)

    def test_orca_child_read_unbinds_only_session_scope_without_global_change(self):
        observed = {}
        completed = subprocess.CompletedProcess(
            ["orca"], 0, stdout='{"ok":true,"result":{}}', stderr="")
        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "worker-session",
                                        "ORCA_ENVIRONMENT": "local",
                                        "ORCA_PAIRING_CODE": "preserved-routing"}):
            with patch("tools.verification.project_ready_queue.subprocess.run",
                       side_effect=lambda args, **kwargs: observed.update(kwargs) or completed):
                orca_json("worker-list", "--terminal-state", "active", "--limit", "100")
            self.assertNotIn("ORCA_AGENT_SESSION_ID", observed["env"])
            self.assertEqual(observed["env"]["ORCA_ENVIRONMENT"], "local")
            self.assertEqual(observed["env"]["ORCA_PAIRING_CODE"], "preserved-routing")
            self.assertEqual(__import__("os").environ["ORCA_AGENT_SESSION_ID"], "worker-session")

    def test_orca_roster_requires_all_scope_and_complete_pagination(self):
        with patch("tools.verification.project_ready_queue.orca_json", return_value={"result": {
                "scope": {"source": "bound"}, "workers": []}}):
            with self.assertRaisesRegex(SourceError, "bound"):
                _active_worker_rows()
        with patch("tools.verification.project_ready_queue.orca_json", return_value={"result": {
                "scope": {"source": "all"}, "workers": [], "nextCursor": "more"}}):
            with self.assertRaisesRegex(SourceError, "incomplete"):
                _active_worker_rows()

    def test_two_fresh_passes_cover_maximum_worker_roster_within_derived_budget(self):
        roster = [{"workspace": "worktree-id::C:/Users/Dylan/orca/workspaces/MJobs/worker",
                   "dispatchId": f"ctx_{index:012d}", "taskId": f"task_{index:012d}",
                   "liveness": "live", "terminalState": "active"}
                  for index in range(MAX_ORCA_WORKERS)]
        task_specs = {row["taskId"]: {"id": row["taskId"],
            "spec": "mjobs-delivery read only. Inspect the assigned independent slice.",
            "task_title": "Read-only bounded review", "status": "dispatched"} for row in roster}
        roster_reads = 0
        calls = []

        def fake_run(args, **kwargs):
            nonlocal roster_reads
            calls.append(args)
            command = args[2]
            if command == "worker-list":
                roster_reads += 1
                payload = {"result": {"scope": {"source": "all"}, "workers": roster}}
            elif command == "worker-show":
                dispatch_id = args[args.index("--dispatch") + 1]
                row = next(row for row in roster if row["dispatchId"] == dispatch_id)
                payload = {"result": {
                    "dispatch": {"taskId": row["taskId"], "runId": f"run-{row['taskId']}",
                                 "status": "dispatched"},
                    "observation": {"status": "live", "exactWorker": True}}}
            elif command == "task-list":
                run_id = args[args.index("--run") + 1]
                task_id = run_id.removeprefix("run-")
                payload = {"result": {"tasks": [task_specs[task_id]]}}
            else:
                self.fail(f"unexpected mocked command: {command}")
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

        with patch.object(queue_module, "_LIVE_CALLS", 0):
            with patch.object(queue_module, "_LIVE_DEADLINE", None):
                with patch("tools.verification.project_ready_queue.subprocess.run", side_effect=fake_run):
                    self.assertEqual(queue_module._live_owners_once({389}), [])
                self.assertEqual(roster_reads, 2)
                self.assertEqual(len(calls), 2 * MAX_ORCA_CALLS_PER_OWNERSHIP_PASS)
                self.assertEqual(queue_module._LIVE_CALLS, 402)
        self.assertEqual(MAX_LIVE_CALLS, MAX_LIVE_GITHUB_CALLS + MAX_LIVE_ORCA_CALLS)
        self.assertEqual(MAX_LIVE_ORCA_CALLS, 3 * 2 * (1 + 2 * MAX_ORCA_WORKERS))

    def test_live_command_budget_is_a_hard_cap(self):
        with patch.object(queue_module, "_LIVE_CALLS", MAX_LIVE_CALLS):
            with patch.object(queue_module, "_LIVE_DEADLINE", None):
                with patch("tools.verification.project_ready_queue.subprocess.run") as run:
                    with self.assertRaisesRegex(SourceError, f"{MAX_LIVE_CALLS}-command safety bound"):
                        queue_module._live_run(["unused"], 1)
                    run.assert_not_called()

    def test_oversize_and_candidate_changed_rosters_fail_closed(self):
        roster = [{"workspace": "worktree-id::C:/Users/Dylan/orca/workspaces/MJobs/worker",
                   "dispatchId": f"ctx_{index:012d}", "taskId": f"task_{index:012d}",
                   "liveness": "live", "terminalState": "active"}
                  for index in range(MAX_ORCA_WORKERS)]
        with patch("tools.verification.project_ready_queue.orca_json", return_value={"result": {
                "scope": {"source": "all"}, "workers": roster, "nextCursor": "more"}}) as read:
            with self.assertRaisesRegex(SourceError, "exceeds its 100-worker bound"):
                _active_worker_rows()
        read.assert_called_once()

        candidate_owner = {"workspace": "worktree-id::C:/Users/Dylan/orca/workspaces/MJobs/worker",
            "dispatchId": "ctx_candidate", "taskId": "task_candidate",
            "liveness": "live", "terminalState": "active"}
        show = {"result": {"dispatch": {"taskId": "task_candidate", "runId": "run-candidate",
                                           "status": "dispatched"},
                           "observation": {"status": "live", "exactWorker": True}}}
        tasks = {"result": {"tasks": [{"id": "task_candidate", "spec": "Owned issue: #389",
            "task_title": "Candidate writer", "status": "dispatched"}]}}
        with patch("tools.verification.project_ready_queue._active_worker_rows",
                   side_effect=[[], [candidate_owner]]) as inventories:
            with patch("tools.verification.project_ready_queue.orca_json",
                       side_effect=lambda *args: show if args[0] == "worker-show" else tasks):
                with self.assertRaisesRegex(OwnershipRace, "appeared during the ownership scan"):
                    queue_module._live_owners_once({389})
        self.assertEqual(inventories.call_count, 2)

    def test_contract_validates_exact_no_product_pilot_scope(self):
        spec = ("Implement Project #1 Ready-queue pilot. Own only root AGENTS.md, the repo-local "
                "mjobs-delivery skill, the minimum read-only Project queue tooling and direct "
                "regression tests, and corresponding succinct continuity instructions if needed. "
                "No GitHub writes, Project mutations, issue edits, claims.")
        result = classify_task_scope("ctx-pilot", "task-pilot", "Implement the queue", spec, "dispatched")
        self.assertEqual(result["kind"], "tooling_only")
        self.assertEqual(set(result["owned_paths"]), KNOWN_PILOT_TOOLING_PATHS)

    def test_mixed_or_expanded_no_product_scope_is_not_waived(self):
        base = ("Own only root AGENTS.md, the repo-local mjobs-delivery skill, the minimum read-only "
                "Project queue tooling and direct regression tests, and continuity instructions. "
                "No GitHub writes, Project mutations, issue edits, claims.")
        mixed = classify_task_scope("ctx", "task", "queue", base + "\nOwned issue: #389", "dispatched")
        self.assertEqual(mixed["kind"], "unknown_write_scope")
        expanded = base.replace("continuity instructions.",
                                "continuity instructions and apps/web/src/new-product.ts.")
        self.assertEqual(classify_task_scope("ctx", "task", "queue", expanded, "dispatched")["kind"],
                         "unknown_write_scope")
        with self.assertRaisesRegex(SourceError, "mixes read-only and write"):
            classify_task_scope("ctx", "task", "review",
                "Use mjobs-delivery read only. Own only apps/api/source.py. Do not edit.", "dispatched")

    def test_component_scoped_edit_prohibitions_do_not_turn_writer_read_only(self):
        for denial in (
            "Do not edit candidate None test, fixture authority, backend or browser ACL.",
            "No edits to the fixture authority, backend contract, or browser ACL.",
        ):
            with self.subTest(denial=denial):
                spec = ("Use mjobs-delivery. Stage only fixtures/mock_server.py and "
                        "tests/browser/test_dynamic_form_134_review.py. Commit the reviewed files. "
                        + denial)
                scope = classify_task_scope("ctx", "task", "#134 reviewed fixtures", spec, "dispatched")
                self.assertEqual(scope["kind"], "path_scoped_nonoverlap")
                self.assertEqual(scope["owned_paths"], [
                    "fixtures/mock_server.py", "tests/browser/test_dynamic_form_134_review.py"])

    def test_contract_level_read_only_with_writer_stays_blocked(self):
        for prefix in ("Use mjobs-delivery read only.", "Do not edit.", "Do not write anywhere.",
                       "No edits anywhere."):
            with self.subTest(prefix=prefix):
                with self.assertRaisesRegex(SourceError, "mixes read-only and write"):
                    classify_task_scope("ctx", "task", "contradiction",
                        prefix + " Stage only fixtures/mock_server.py.", "dispatched")

    def test_nonauthor_review_language_remains_read_only(self):
        spec = ("Your fixture correction is under separate nonauthor review. For Coordination question "
                "msg_0daf65acca55, trace exact protected 8bb77619948fd74293c59c42f4952b6e671d9d63; "
                "JUnit AF3FB3A91F88D805F515D4A02113134F16FBAB70ED2F49B90D91C54F0FB99D2E reproduces "
                "BROWSER_PROFILE_UNSAFE in four established integration selectors (questionnaire/options, "
                "mock submission deny, foreign scope/route, durable review replay). Identify which exact "
                "checks need repeated owned Chromium profile, existing valid private initialization and "
                "owned operation-scoped ephemeral fixture session issuer if applicable, and one safe "
                "harness or defensive correction. Check whether new one-test correction would touch same "
                "issue. Preserve working bytes; no edits, guard or ACL relaxation, no real user profiles, "
                "operations or runtime.")
        scope = classify_task_scope("ctx", "task", "#134 review", spec, "dispatched")
        self.assertEqual(scope["kind"], "read_only")

    def test_standalone_author_commit_and_implement_still_conflict_with_read_only(self):
        for action in ("Author a correction.", "Commit the reviewed fix.", "Implement the correction."):
            with self.subTest(action=action):
                with self.assertRaisesRegex(SourceError, "mixes read-only and write"):
                    classify_task_scope("ctx", "task", "contradiction",
                        "Use mjobs-delivery read only. " + action, "dispatched")

    def test_pr_or_prerequisite_numbers_do_not_claim_issue_ownership(self):
        result = classify_task_scope("ctx", "task", "Change PR #389",
                                     "Implement the change after prerequisite PR #389 merges.", "dispatched")
        self.assertEqual(result["kind"], "unknown_write_scope")
        exact = classify_task_scope("ctx", "task", "Change PR #389",
                                    "Owned issue: #389\nOwn only apps/web/src/companion.ts.", "dispatched")
        self.assertEqual(exact["kind"], "issue_scoped")
        self.assertEqual(exact["issue_numbers"], [389])

    def test_same_owner_requires_the_exact_bounded_selector_scope(self):
        contract = ("Use mjobs-delivery. Same #61 owner, new registered worktree at exact base. "
                    "Own only one new selector in tests/integration/"
                    "test_company_workspace_structured_observation_060.py. "
                    "No commit/runtime/tests/imports/setup/providers/publication.")
        result = classify_task_scope("ctx", "task", "Selector work", contract, "dispatched")
        self.assertEqual(result["kind"], "issue_scoped")
        self.assertEqual(result["issue_numbers"], [61])
        self.assertEqual(result["owned_paths"], [
            "tests/integration/test_company_workspace_structured_observation_060.py"])

    def test_same_owner_informational_or_pr_mentions_do_not_waive_scope(self):
        prose = classify_task_scope("ctx", "task", "PR #61", "Same #61 owner was mentioned; review PR #61.",
                                    "dispatched")
        self.assertEqual(prose["kind"], "unknown_write_scope")
        cited = classify_task_scope("ctx", "task", "selector",
            "A reference to Same #61 owner. Own only apps/browser-companion/src/a.ts.", "dispatched")
        self.assertEqual(cited["kind"], "unknown_write_scope")

    def test_same_owner_contract_has_explicit_nonoverlapping_paths(self):
        spec = ("Use mjobs-delivery. Same #134 owner. Fresh registered worktree. Sole owned paths "
                "fixtures/mock_server.py and tests/browser/test_dynamic_form_134_review.py. "
                "No tests/imports/runtime/setup/provider/network.")
        result = classify_task_scope("ctx", "task", "fixture variants", spec, "dispatched")
        self.assertEqual(result["kind"], "issue_scoped")
        self.assertEqual(result["issue_numbers"], [134])
        self.assertEqual(result["owned_paths"], [
            "fixtures/mock_server.py", "tests/browser/test_dynamic_form_134_review.py"])

    def test_actual_stage_only_contract_proves_nonoverlap(self):
        spec = ("Use mjobs-delivery. Fresh combined fixtures lane at exact base. Stage only "
                "fixtures/mock_server.py Git 66aca8cf77ee3b3ac172de3812c21cdb61a8580f/raw "
                "0E542EE33F8C45AB1406CE593002A500F721B902682D20B9797E5DBC56A67738 and "
                "tests/browser/test_dynamic_form_134_review.py Git "
                "2835c1cf0d11b6fcae14abd175ac95192e9437f8/raw "
                "799F8095A7593D49FC9E3FEE59524F611898AFE5B965EB003A6DF8879FA3F308. "
                "Other seven product pins and unchanged binder exact. No other edits, imports, "
                "tests/runtime/setup/provider/network/publication.")
        result = classify_task_scope("ctx", "task", "Commit exact reviewed fixtures", spec, "dispatched")
        self.assertEqual(result["kind"], "path_scoped_nonoverlap")
        self.assertEqual(result["issue_numbers"], [])
        self.assertEqual(result["owned_paths"], [
            "fixtures/mock_server.py", "tests/browser/test_dynamic_form_134_review.py"])

    def test_actual_sole_writer_contract_proves_nonoverlap(self):
        spec = ("Continue as sole writer of packages/persistence/profile_restore.py "
                "on your same owned donor, with no other paths.")
        result = classify_task_scope("ctx", "task", "Continue profile restore", spec, "dispatched")
        self.assertEqual(result["kind"], "path_scoped_nonoverlap")
        self.assertEqual(result["owned_paths"], ["packages/persistence/profile_restore.py"])

    def test_third_writable_path_after_clause_blocks(self):
        for spec in (
            "Stage only fixtures/mock_server.py. Also edit apps/browser-companion/src/extra.ts.",
            "Stage only fixtures/mock_server.py. Additionally edit apps/browser-companion/src/extra.ts.",
        ):
            with self.subTest(spec=spec):
                result = classify_task_scope("ctx", "task", "mixed fixture work", spec, "dispatched")
                self.assertEqual(result["kind"], "unknown_write_scope")

    def test_path_overlap_and_issue_overlap_both_claim_pilot_scope(self):
        path_claim = classify_task_scope("ctx", "task", "browser selector",
            "Own only apps/browser-companion/tests/selector.test.ts. No commit/tests.", "dispatched")
        self.assertEqual(path_claim["issue_numbers"], [389])
        mixed_issue_and_path = classify_task_scope("ctx", "task", "other issue",
            "Use mjobs-delivery. Same #134 owner. Own only apps/browser-companion/tests/selector.test.ts.",
            "dispatched")
        self.assertEqual(mixed_issue_and_path["issue_numbers"], [134, 389])
        explicit_issue = classify_task_scope("ctx", "task", "browser",
            "Owned issue: #389\nOwn only tests/other/unrelated.test.ts.", "dispatched")
        self.assertEqual(explicit_issue["issue_numbers"], [389])

    def test_mixed_boundary_and_unmapped_writers_block(self):
        with self.assertRaisesRegex(SourceError, "mixes paths inside and outside"):
            classify_task_scope("ctx", "task", "selector",
                "Own only apps/browser-companion/src/a.ts and tests/other/b.test.ts.", "dispatched")
        unknown = classify_task_scope("ctx", "task", "selector",
            "Own only services/discovery/sources/remoteok.py.", "dispatched")
        self.assertEqual(unknown["kind"], "path_scoped_nonoverlap")

    def test_unsafe_or_ambiguous_owned_paths_block(self):
        for clause in (
            "Own only apps/browser-companion/../services/a.py.",
            "Own only apps/browser-companion/src/*.ts.",
            "Own only apps/browser-companion/src/a.ts. Sole owned paths apps/browser-companion/src/b.ts.",
        ):
            with self.subTest(clause=clause):
                result = classify_task_scope("ctx", "task", "browser", clause, "dispatched")
                self.assertEqual(result["kind"], "unknown_write_scope")

    def test_free_text_paths_and_denied_operations_do_not_create_scope(self):
        result = classify_task_scope("ctx", "task", "mentions",
            "Review apps/browser-companion/src/selector.ts. No commit/runtime/tests/imports/setup/providers/publication.",
            "dispatched")
        self.assertEqual(result["kind"], "unknown_write_scope")
        self.assertEqual(result["owned_paths"], [])
        denied = classify_task_scope("ctx", "task", "denied",
            "Do not modify apps/browser-companion/src/selector.ts.", "dispatched")
        self.assertEqual(denied["kind"], "unknown_write_scope")

    def test_ownership_reader_has_no_claim_command(self):
        observed = {}
        with patch("tools.verification.project_ready_queue._live_run",
                   side_effect=lambda argv, timeout, **kwargs: observed.update(argv=argv) or
                   subprocess.CompletedProcess(argv, 0, stdout='{"ok":true,"result":{}}', stderr="")):
            orca_json("worker-list", "--terminal-state", "active", "--limit", "100")
        self.assertNotIn("claim", observed["argv"])

    def test_reviewed_scope_schema_accepts_only_typed_scopes(self):
        spec = "Legacy scope requiring exact reviewed ownership."
        workspace = "worktree-id::C:/Users/Dylan/orca/workspaces/MJobs/legacy"
        record_base = {
            "dispatch_id": "ctx_123456789abc", "task_id": "task_123456789abc",
            "spec_sha256": hashlib.sha256(spec.encode("utf-8")).hexdigest(),
            "workspace": workspace, "expires_at": (NOW + timedelta(minutes=5)).isoformat(),
            "issues": [], "paths": [],
        }
        cases = (
            ({**record_base, "kind": "issues", "issues": [134]}, "issue_scoped", [134]),
            ({**record_base, "kind": "paths", "paths": ["packages/persistence/profile_restore.py"]},
             "path_scoped_nonoverlap", []),
            ({**record_base, "kind": "read_only"}, "read_only", []),
        )
        for record, expected_kind, expected_issues in cases:
            with self.subTest(kind=record["kind"]), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "reviewed.json"
                record.setdefault("issues", [])
                record.setdefault("paths", [])
                path.write_text(json.dumps({"version": 1, "records": [record]}), encoding="utf-8")
                parsed = _load_reviewed_ownership(str(path), now=NOW)
                scope = _reviewed_task_scope(parsed[(record["dispatch_id"], record["task_id"])],
                    dispatch_id=record["dispatch_id"], task_id=record["task_id"], spec=spec,
                    workspace=workspace, now=NOW)
                self.assertEqual(scope["kind"], expected_kind)
                self.assertEqual(scope["issue_numbers"], expected_issues)

    def test_reviewed_scope_binding_expiry_and_invalid_paths_fail_closed(self):
        spec = "Legacy scope requiring exact reviewed ownership."
        workspace = "worktree-id::C:/Users/Dylan/orca/workspaces/MJobs/legacy"
        record = {"dispatch_id": "ctx_123456789abc", "task_id": "task_123456789abc",
                  "spec_sha256": hashlib.sha256(spec.encode("utf-8")).hexdigest(),
                  "workspace": workspace, "expires_at": (NOW + timedelta(minutes=5)).isoformat(),
                  "kind": "paths", "issues": [],
                  "paths": ["packages/persistence/profile_restore.py"]}
        valid = _reviewed_task_scope(record, dispatch_id=record["dispatch_id"],
            task_id=record["task_id"], spec=spec, workspace=workspace, now=NOW)
        self.assertEqual(valid["kind"], "path_scoped_nonoverlap")
        for change, message in (
            ({"spec_sha256": "0" * 64}, "spec SHA-256"),
            ({"workspace": "different"}, "workspace"),
            ({"expires_at": (NOW - timedelta(seconds=1)).isoformat()}, "expired"),
            ({"expires_at": (NOW + timedelta(minutes=11)).isoformat()}, "10-minute"),
            ({"paths": ["apps/browser-companion/../outside.py"]}, "canonical relative"),
            ({"paths": ["apps/browser-companion/src/*.ts"]}, "canonical relative"),
        ):
            with self.subTest(message=message):
                invalid = {**record, **change}
                if "paths" in change:
                    with tempfile.TemporaryDirectory() as directory:
                        path = Path(directory) / "reviewed.json"
                        path.write_text(json.dumps({"version": 1, "records": [invalid]}), encoding="utf-8")
                        with self.assertRaisesRegex(SourceError, message):
                            _load_reviewed_ownership(str(path), now=NOW)
                else:
                    with self.assertRaisesRegex(SourceError, message):
                        _reviewed_task_scope(invalid, dispatch_id=record["dispatch_id"],
                            task_id=record["task_id"], spec=spec, workspace=workspace, now=NOW)

    def test_reviewed_issue_or_path_overlap_blocks_candidate_and_unknown_is_not_waived(self):
        record = {"dispatch_id": "ctx_123456789abc", "task_id": "task_123456789abc",
                  "spec_sha256": hashlib.sha256(b"x").hexdigest(), "workspace": "worktree::C:/MJobs/legacy",
                  "expires_at": (NOW + timedelta(minutes=5)).isoformat(),
                  "kind": "issues", "issues": [389], "paths": []}
        issue_scope = _reviewed_task_scope(record, dispatch_id=record["dispatch_id"],
            task_id=record["task_id"], spec="x", workspace=record["workspace"], now=NOW)
        self.assertEqual(issue_scope["issue_numbers"], [389])
        path_scope = {**record, "kind": "paths", "issues": [],
                      "paths": ["apps/browser-companion/tests/selector.test.ts"]}
        actual_path_scope = _reviewed_task_scope(path_scope, dispatch_id=record["dispatch_id"],
            task_id=record["task_id"], spec="x", workspace=record["workspace"], now=NOW)
        self.assertEqual(actual_path_scope["issue_numbers"], [389])
        with self.assertRaisesRegex(SourceError, "mixes paths inside and outside"):
            _pilot_path_issue(["apps/browser-companion/src/a.ts", "tests/other/b.py"])
        unknown = classify_task_scope("ctx", "task", "legacy", "Legacy writer with no scope.", "dispatched")
        self.assertEqual(unknown["kind"], "unknown_write_scope")

    def test_reviewed_ownership_file_selection_is_local_and_conflict_fails(self):
        self.assertEqual(_reviewed_ownership_path("C:/private/review.json", None), "C:/private/review.json")
        self.assertEqual(_reviewed_ownership_path(None, "C:/private/review.json"), "C:/private/review.json")
        with self.assertRaisesRegex(SourceError, "conflicts"):
            _reviewed_ownership_path("C:/one.json", "C:/two.json")

    def test_reviewed_record_for_absent_task_is_stale_and_blocks(self):
        record = {"dispatch_id": "ctx_123456789abc", "task_id": "task_123456789abc",
                  "spec_sha256": hashlib.sha256(b"legacy").hexdigest(),
                  "workspace": "worktree::C:/MJobs/legacy",
                  "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                  "kind": "issues", "issues": [134], "paths": []}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reviewed.json"
            path.write_text(json.dumps({"version": 1, "records": [record]}), encoding="utf-8")
            with self.assertRaisesRegex(SourceError, "stale or different"):
                _owners_from_rows([], {389}, str(path))

    def test_exact_reviewed_read_only_receipts_resolve_only_legacy_prose_collisions(self):
        examples = (
            ("ctx_d1fc92c23a08", "task_d1fc92c23a08",
             "Use mjobs-delivery read only. Read the dirty file rather than an immutable commit blob."),
            ("ctx_59b3121cecc7", "task_59b3121cecc7",
             "Use mjobs-delivery read only. Read-only independent review; inspect stage-one behavior."),
        )
        for dispatch_id, task_id, spec in examples:
            with self.subTest(dispatch=dispatch_id), tempfile.TemporaryDirectory() as directory:
                workspace = "worktree-id::C:/Users/Dylan/orca/workspaces/MJobs/review"
                row = {"workspace": workspace, "dispatchId": dispatch_id, "taskId": task_id,
                       "liveness": "live", "terminalState": "active"}
                task_response = {"result": {"tasks": [{"id": task_id, "spec": spec,
                    "task_title": "Read-only review", "status": "dispatched"}]}}
                show_response = {"result": {"dispatch": {"taskId": task_id, "runId": "run-review",
                    "status": "dispatched"}, "observation": {"status": "live", "exactWorker": True}}}
                record = {"dispatch_id": dispatch_id, "task_id": task_id,
                    "spec_sha256": hashlib.sha256(spec.encode("utf-8")).hexdigest(),
                    "workspace": workspace, "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                    "kind": "read_only", "issues": [], "paths": []}
                path = Path(directory) / "reviewed.json"
                path.write_text(json.dumps({"version": 1, "records": [record]}), encoding="utf-8")
                def fake_orca_json(*args):
                    return show_response if args[0] == "worker-show" else task_response
                with patch("tools.verification.project_ready_queue.orca_json", side_effect=fake_orca_json):
                    self.assertEqual(_owners_from_rows([row], {389}, str(path)), [])

                with patch("tools.verification.project_ready_queue.orca_json", side_effect=fake_orca_json):
                    with self.assertRaisesRegex(SourceError, "mixes read-only and write"):
                        _owners_from_rows([row], {389})

    def test_reviewed_receipt_cannot_override_known_candidate_claims_or_bad_binding(self):
        dispatch_id, task_id = "ctx_123456789abc", "task_123456789abc"
        workspace = "worktree-id::C:/Users/Dylan/orca/workspaces/MJobs/legacy"
        spec = "Owned issue: #389\nOwn only apps/browser-companion/src/owned.ts."
        row = {"workspace": workspace, "dispatchId": dispatch_id, "taskId": task_id,
               "liveness": "live", "terminalState": "active"}
        task_response = {"result": {"tasks": [{"id": task_id, "spec": spec,
            "task_title": "Known overlapping owner", "status": "dispatched"}]}}
        show_response = {"result": {"dispatch": {"taskId": task_id, "runId": "run-review",
            "status": "dispatched"}, "observation": {"status": "live", "exactWorker": True}}}
        record = {"dispatch_id": dispatch_id, "task_id": task_id,
            "spec_sha256": hashlib.sha256(spec.encode("utf-8")).hexdigest(),
            "workspace": workspace, "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
            "kind": "issues", "issues": [134], "paths": []}
        def fake_orca_json(*args):
            return show_response if args[0] == "worker-show" else task_response
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reviewed.json"
            for change, expected in (
                ({}, "contradicts an explicit candidate-overlapping"),
                ({"kind": "read_only", "issues": []}, "contradicts an explicit candidate-overlapping"),
                ({"expires_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()}, "expired"),
                ({"spec_sha256": "0" * 64}, "spec SHA-256"),
                ({"workspace": "different"}, "workspace"),
                ({"dispatch_id": "ctx_000000000000"}, "stale or different"),
            ):
                with self.subTest(expected=expected):
                    path.write_text(json.dumps({"version": 1,
                        "records": [{**record, **change}]}), encoding="utf-8")
                    with patch("tools.verification.project_ready_queue.orca_json", side_effect=fake_orca_json):
                        with self.assertRaisesRegex(SourceError, expected):
                            _owners_from_rows([row], {389}, str(path))

    def test_reviewed_schema_rejects_duplicate_and_untyped_records(self):
        record = {"dispatch_id": "ctx_123456789abc", "task_id": "task_123456789abc",
                  "spec_sha256": hashlib.sha256(b"legacy").hexdigest(),
                  "workspace": "worktree::C:/MJobs/legacy",
                  "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                  "kind": "issues", "issues": [134], "paths": []}
        for document, reason in (
            ({"version": 1, "records": [record, record]}, "duplicate"),
            ({"version": 1, "records": [{**record, "kind": "branch"}]}, "kind"),
            ({"version": 1, "records": [{**record, "unexpected": True}]}, "unknown fields"),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "reviewed.json"
                path.write_text(json.dumps(document), encoding="utf-8")
                with self.assertRaisesRegex(SourceError, reason):
                    _load_reviewed_ownership(str(path))

    def test_unknown_live_writer_without_reviewed_record_still_blocks(self):
        row = {"workspace": "worktree-id::C:/Users/Dylan/orca/workspaces/MJobs/legacy",
               "dispatchId": "ctx_123456789abc", "taskId": "task_123456789abc",
               "liveness": "live", "terminalState": "active"}
        show = {"result": {"dispatch": {"taskId": row["taskId"], "runId": "run-1",
                                          "status": "dispatched"},
                           "observation": {"status": "live", "exactWorker": True}}}
        tasks = {"result": {"tasks": [{"id": row["taskId"], "spec": "Unclassified writable work.",
                                         "task_title": "Unknown task", "status": "dispatched"}]}}
        with patch("tools.verification.project_ready_queue.orca_json",
                   side_effect=lambda *args: show if args[0] == "worker-show" else tasks):
            with self.assertRaisesRegex(SourceError, "unknown writable scope"):
                _owners_from_rows([row], {389})

    def test_reviewed_file_and_live_spec_are_revalidated_on_both_inventory_passes(self):
        spec = "Legacy writer without recognized scope."
        workspace = "worktree-id::C:/Users/Dylan/orca/workspaces/MJobs/legacy"
        row = {"workspace": workspace, "dispatchId": "ctx_123456789abc",
               "taskId": "task_123456789abc", "liveness": "live", "terminalState": "active"}
        now = datetime.now(timezone.utc)
        record = {"dispatch_id": row["dispatchId"], "task_id": row["taskId"],
                  "spec_sha256": hashlib.sha256(spec.encode("utf-8")).hexdigest(),
                  "workspace": workspace, "expires_at": (now + timedelta(minutes=5)).isoformat(),
                  "kind": "issues", "issues": [134], "paths": []}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reviewed.json"
            path.write_text(json.dumps({"version": 1, "records": [record]}), encoding="utf-8")
            original_loader = _load_reviewed_ownership
            loads = 0

            def changing_loader(review_path):
                nonlocal loads
                loads += 1
                if loads == 2:
                    changed = {**record, "spec_sha256": "0" * 64}
                    path.write_text(json.dumps({"version": 1, "records": [changed]}), encoding="utf-8")
                return original_loader(review_path)

            show = {"result": {"dispatch": {"taskId": row["taskId"], "runId": "run-1",
                                              "status": "dispatched"},
                               "observation": {"status": "live", "exactWorker": True}}}
            tasks = {"result": {"tasks": [{"id": row["taskId"], "spec": spec,
                                             "task_title": "Legacy writer", "status": "dispatched"}]}}
            def fake_orca_json(*args):
                return show if args[0] == "worker-show" else tasks

            with patch("tools.verification.project_ready_queue._active_worker_rows",
                       side_effect=[[row], [row]]), \
                 patch("tools.verification.project_ready_queue._load_reviewed_ownership",
                       side_effect=changing_loader), \
                 patch("tools.verification.project_ready_queue.orca_json", side_effect=fake_orca_json):
                with self.assertRaisesRegex(SourceError, "spec SHA-256"):
                    _live_owners_once({389}, str(path))
            self.assertEqual(loads, 2)

    def test_settled_historical_dispatch_has_no_active_claim(self):
        self.assertEqual(classify_task_scope("ctx", "task", "old", "", "completed")["kind"], "settled")
        with patch("tools.verification.project_ready_queue._live_owners_once",
                   side_effect=OwnershipRace("still changing")) as read:
            with self.assertRaisesRegex(SourceError, "after two retries"):
                live_owners({389})
        self.assertEqual(read.call_count, 3)

    def test_deterministic_priority_then_issue_ranking_and_cap(self):
        data = snapshot()
        for n in range(13, 20):
            data["project_items"].append({"issue_number": n, "repository": "MulattoTech/MJobs",
                "status": "Ready", "priority": "P1", "area": "matching", "category": "feature"})
            data["issues"].append({"number": n, "state": "open", "title": str(n), "labels": ["priority:P1"], "blocked_by": [],
                "sub_issues": [], "hierarchy_complete": True})
        result = evaluate(data, now=NOW)
        self.assertEqual([c["issue"] for c in result["candidates"]], [10, 12, 13, 14, 15])
        self.assertEqual(result["candidate_count"], 9)

    def test_safe_empty_queue_is_valid(self):
        data = snapshot()
        data["project_items"][0]["status"] = "Todo"
        data["project_items"][1]["status"] = "In Progress"
        self.assertEqual(evaluate(data, now=NOW)["state"], "EMPTY")

    def test_missing_project_fields_are_source_failure_not_empty(self):
        data = snapshot()
        del data["project_items"][0]["status"]
        with self.assertRaises(SourceError):
            evaluate(data, now=NOW)

    def test_pilot_membership_is_required_and_limits_results(self):
        data = snapshot()
        with self.assertRaisesRegex(SourceError, "authorized issue membership"):
            evaluate(data, now=NOW, pilot=True)
        result = evaluate(data, now=NOW, pilot=True, pilot_issues={12})
        self.assertEqual([c["issue"] for c in result["candidates"]], [12])

    def test_duplicate_claim_or_overlapping_active_owner_blocks_candidate(self):
        data = snapshot()
        data["open_pull_requests"] = [{"number": 90, "issue_numbers": [10]}]
        data["owners"] = [{"issue_numbers": [12], "active": True, "fresh": True, "ambiguous": False}]
        result = evaluate(data, now=NOW)
        self.assertEqual(result["candidates"], [])
        self.assertIn("related open PR #90", result["rejected_ready_cards"][0]["reasons"])
        self.assertIn("overlapping active owner", result["rejected_ready_cards"][1]["reasons"])

    def test_stale_or_incomplete_owner_evidence_fails_closed(self):
        data = snapshot()
        data["owners_complete"] = False
        with self.assertRaisesRegex(SourceError, "ownership evidence"):
            evaluate(data, now=NOW)
        data["owners_complete"] = True
        data["owners"] = [{"issue_numbers": [10], "active": False, "fresh": False, "ambiguous": False}]
        self.assertEqual(evaluate(data, now=NOW)["candidates"][0]["issue"], 12)
        self.assertIn("stale ownership evidence", evaluate(data, now=NOW)["rejected_ready_cards"][0]["reasons"])

    def test_open_and_unknown_dependencies_block(self):
        data = snapshot()
        data["issues"][0]["blocked_by"] = [44]
        data["issues"].append({"number": 44, "state": "open", "blocked_by": [],
            "sub_issues": [], "hierarchy_complete": True})
        self.assertIn("blocked by open issue #44", evaluate(data, now=NOW)["rejected_ready_cards"][0]["reasons"])
        data["issues"][0]["blocked_by"] = [999]
        result = evaluate(data, now=NOW)
        self.assertIn("unknown or incomplete dependency", result["rejected_ready_cards"][0]["reasons"])

    def test_transitive_open_dependency_blocks_closed_prerequisite(self):
        data = snapshot()
        data["issues"][0]["blocked_by"] = [44]
        data["issues"].append({"number": 44, "state": "closed", "duplicate": False,
            "blocked_by": [45], "sub_issues": [], "hierarchy_complete": True})
        data["issues"].append({"number": 45, "state": "open", "blocked_by": [],
            "sub_issues": [], "hierarchy_complete": True})
        result = evaluate(data, now=NOW)
        self.assertIn("blocked by open issue #45", result["rejected_ready_cards"][0]["reasons"])

    def test_closed_unclassified_prerequisite_is_not_assumed_complete(self):
        data = snapshot()
        data["issues"][0]["blocked_by"] = [44]
        data["issues"].append({"number": 44, "state": "closed", "duplicate": None,
            "blocked_by": [], "sub_issues": [], "hierarchy_complete": True})
        result = evaluate(data, now=NOW)
        self.assertIn("unknown duplicate classification for closed prerequisite #44",
                      result["rejected_ready_cards"][0]["reasons"])

    def test_dependency_cycles_block_each_cycle_member(self):
        data = snapshot()
        data["issues"][0]["blocked_by"] = [12]
        data["issues"][1]["blocked_by"] = [10]
        self.assertTrue(all("dependency cycle" in row["reasons"]
                            for row in evaluate(data, now=NOW)["rejected_ready_cards"]))

    def test_incomplete_hierarchy_and_unknown_sub_issue_block(self):
        data = snapshot()
        data["issues"][0]["hierarchy_complete"] = False
        data["issues"][1]["sub_issues"] = [999]
        reasons = [row["reasons"] for row in evaluate(data, now=NOW)["rejected_ready_cards"]]
        self.assertIn("incomplete or ambiguous issue hierarchy", reasons[0])
        self.assertIn("unknown or incomplete sub-issue", reasons[1])

    def test_native_parent_and_child_hierarchy_must_agree(self):
        data = snapshot()
        data["project_items"][0]["parent_issue"] = 40
        data["issues"].append({"number": 40, "state": "open", "labels": [], "blocked_by": [],
            "sub_issues": [10], "hierarchy_complete": True})
        self.assertEqual(evaluate(data, now=NOW)["candidates"][0]["issue"], 10)
        data["issues"][2]["sub_issues"] = []
        result = evaluate(data, now=NOW)
        self.assertIn("parent and sub-issue hierarchy evidence disagrees",
                      result["rejected_ready_cards"][0]["reasons"])

    def test_closed_duplicate_requires_verified_current_replacement(self):
        data = snapshot()
        data["issues"][0]["blocked_by"] = [44]
        data["issues"].append({"number": 44, "state": "closed", "duplicate": True,
            "replacement": 45, "replacement_evidence": {"verified": True,
            "source_sha": "new", "current_sha": "new"}, "blocked_by": [],
            "sub_issues": [], "hierarchy_complete": True})
        data["issues"].append({"number": 45, "state": "closed", "blocked_by": [],
            "sub_issues": [], "hierarchy_complete": True})
        self.assertEqual(evaluate(data, now=NOW)["candidates"][0]["issue"], 10)
        data["issues"][2]["replacement_evidence"]["source_sha"] = "old"
        reasons = evaluate(data, now=NOW)["rejected_ready_cards"][0]["reasons"]
        self.assertTrue(any("lacks a verified current replacement" in reason for reason in reasons))

    def test_merged_pr_does_not_make_an_open_dependency_complete(self):
        data = snapshot()
        data["issues"][0]["blocked_by"] = [44]
        data["issues"].append({"number": 44, "state": "open", "blocked_by": [],
            "sub_issues": [], "hierarchy_complete": True,
            "merged_pr": {"state": "merged", "head_sha": "abc", "current_sha": "abc"}})
        self.assertIn("blocked by open issue #44", evaluate(data, now=NOW)["rejected_ready_cards"][0]["reasons"])

    def test_snapshot_and_owner_freshness_boundaries(self):
        data = snapshot()
        data["generated_at"] = "2026-12-14T17:49:59+00:00"
        with self.assertRaisesRegex(SourceError, "stale"):
            evaluate(data, now=NOW)
        data = snapshot()
        data["project_complete"] = False
        with self.assertRaisesRegex(SourceError, "incomplete paginated"):
            evaluate(data, now=NOW)

    def test_incomplete_pr_linkage_fails_closed(self):
        data = snapshot()
        data["open_pull_requests"] = [{"number": 9}]
        with self.assertRaisesRegex(SourceError, "pull request linkage"):
            evaluate(data, now=NOW)


if __name__ == "__main__":
    unittest.main()
