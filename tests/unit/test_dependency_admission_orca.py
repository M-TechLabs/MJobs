"""Offline tests for the bounded local-Orca dependency-admission transport.

Every Orca call goes through an injected fake runner that records argv. No
test starts a worker, creates a task, or touches the live runtime.
"""
import hashlib
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import tools.verification.dependency_admission_orca as adapter
from tools.verification.dependency_admission_orca import (
    AdapterError, LaunchSettings, OrcaTransport, Placement,
)

RUN = "run_396f13f7fa2b"
TASK = "task_0ffd85598e2a"
OTHER_TASK = "task_111111111111"
DISPATCH = "ctx_e3221178d90d"
DISPATCH_OLD = "ctx_bbbbbbbbbbbb"
DISPATCH_OTHER = "ctx_aaaaaaaaaaaa"
DISPATCH_NEW = "ctx_dddddddddddd"
HANDLE = "orca_session_id:ba2da4af-bc33-465e-9cdc-6f13ca5a375b"
MARKER = "MJOBS-DAI-0123456789abcdef"
SPEC = f"Remediate dependency admission. Marker {MARKER}. Scope: adapter only."
WS = "id:ws-1"
REPO = "id:repo-mjobs"
SHA = "0123456789abcdef0123456789abcdef01234567"
NAME = "mjobs-dai-child"
CODEX = LaunchSettings("codex-gpt-6-luna-medium")
CLAUDE = LaunchSettings("claude-haiku")
CREATED_1 = "2026-12-16T01:00:00Z"
CREATED_2 = "2026-12-16T02:00:00Z"
CREATED_3 = "2026-12-16T03:00:00Z"
STORE_CLAIM = "claim-abcdefgh01"
LOCAL_TAIL = ["--environment", "local", "--from", HANDLE, "--json"]
# Verbs that Orca rejects with --from (invalid_argument) use this tail instead.
NO_FROM_TAIL = ["--environment", "local", "--json"]
REPORT_MESSAGE = "msg_abcdef0123456789"
ASSIGNEE = "orca_session_id:11111111-2222-3333-4444-555555555555"
REPORT_AT = "2026-12-16T04:00:00.000Z"
REPORT = {"provenance": "worker_report", "outcome": "failed", "messageId": REPORT_MESSAGE,
          "reportedBy": ASSIGNEE, "subject": "Failed", "body": "Could not finish.",
          "completedBy": ASSIGNEE, "filesModified": [], "reportPath": "C:/reports/failed.md",
          "completedAt": REPORT_AT}


def task_row(task_id=TASK, status="ready", spec="Existing task without a marker"):
    return {"id": task_id, "run_id": RUN, "status": status, "spec": spec, "task_title": "t"}


def task_list(tasks=None, *, legacy=False, count=None):
    tasks = [task_row()] if tasks is None else tasks
    return {"ok": True, "result": {"runId": RUN, "legacyReadOnly": legacy, "tasks": tasks,
                                   "count": len(tasks) if count is None else count}}


def worker_row(dispatch_id=DISPATCH, task_id=TASK, terminal="retained", state="failed"):
    """One row as Orca's full worker-list view reports it (observed nested fields included)."""
    return {"dispatchId": dispatch_id, "taskId": task_id, "runId": RUN, "terminalState": terminal,
            "workerState": state, "dispatchStatus": "failed", "agentTerminalHandle": None,
            "coordinatedFrom": None, "projection": {"dispatchId": dispatch_id}, "resource": None}


def rows_for(state, dispatch_ids, task_id=TASK):
    return {"worker-list": worker_list([worker_row(d, task_id, state) for d in dispatch_ids])}


def worker_list(rows=None, *, cursor=None, scope_run=RUN, source="flag", total=None, counts=None, limit=100):
    """A full-view worker-list page: result.page, result.counts and result.workers, as observed."""
    rows = [] if rows is None else rows
    scope = {"source": source}
    if scope_run is not None:
        scope["run"] = scope_run
    if counts is None:
        counts = {}
        for row in rows:
            if row.get("terminalState") is not None:
                counts[row["terminalState"]] = counts.get(row["terminalState"], 0) + 1
    page = {"limit": limit, "total": len(rows) if total is None else total,
            "hasMore": cursor is not None, "nextCursor": cursor}
    return {"ok": True, "result": {"workers": rows, "scope": scope, "page": page, "counts": counts,
                                   "warnings": []}}


def worker_show(dispatch_id=DISPATCH, task_id=TASK, *, status="failed", state="failed", residual=None,
                retry_of=None, created=CREATED_1, workspace=WS, start_options=None):
    worker = {"dispatchId": dispatch_id, "state": state, "stage": "x", "worktreeId": workspace,
              "residualResources": [] if residual is None else residual,
              "startOptions": {} if start_options is None else start_options}
    dispatch = {"id": dispatch_id, "runId": RUN, "taskId": task_id, "status": status,
                "retryOfDispatchId": retry_of, "createdAt": created}
    return {"ok": True, "result": {"dispatch": dispatch, "worker": worker}}


def task_none():
    return {"ok": True, "result": {"dispatch": None}}


def task_show(dispatch_id=DISPATCH, *, status="dispatched", task=TASK, run=RUN):
    """dispatch-show --task body: one task-scoped dispatch record in snake_case."""
    return {"ok": True, "result": {"dispatch": {"id": dispatch_id, "run_id": run, "task_id": task,
                                                "status": status, "retry_of_dispatch_id": None}}}


def live_row(dispatch_id, task_id=TASK):
    return worker_row(dispatch_id, task_id, terminal="active", state="ready")


def retry_transport(prior, shows, *, receipt=None, active=(), task_status="failed"):
    """Transport whose task-scoped identity reports ``prior`` until a launch changes it."""
    responses = ready_responses({
        "task-list": task_list([task_row(status=task_status)]),
        "worker-show": lambda argv: shows[argv[argv.index("--dispatch") + 1]],
        ("worker-list", "active"): worker_list([live_row(d) for d in active]),
        "worker-start": receipt or start_receipt(dispatch_id=DISPATCH_NEW),
    })
    runner = FakeRunner(responses, reported=prior)
    return OrcaTransport(coordinator_handle=HANDLE, runner=runner), runner


def live_show(argv):
    """Default readback: a live, unobserved dispatch in the placement workspace."""
    return worker_show(argv[argv.index("--dispatch") + 1], status="dispatched", state="ready")


class FakeRunner:
    """Records argv and returns canned responses keyed by operation (and terminal state)."""

    def __init__(self, responses=None, reported=None):
        self.responses = dict(responses or {})
        self.calls = []
        # What task-scoped dispatch-show reports; a launch receipt updates it.
        self.task_reported = reported

    def __call__(self, argv, *, input_bytes, timeout, env):
        self.calls.append({"argv": list(argv), "input": input_bytes, "timeout": timeout, "env": env})
        op = argv[2]
        key = op
        if op == "worker-list" and "--terminal-state" in argv and argv[argv.index("--terminal-state") + 1] == "active":
            key = ("worker-list", "active")
        response = self.responses.get(key, self.responses.get(op))
        if op == "dispatch-show" and "dispatch-show" not in self.responses:
            response = task_show(self.task_reported) if self.task_reported else task_none()
        if isinstance(response, list):
            response = response.pop(0)
        if response is None:
            response = {"ok": True, "result": {}}
        if isinstance(response, BaseException):
            raise response
        if callable(response):
            response = response(argv)
        if op == "worker-start" and isinstance(response, dict) and response.get("ok"):
            receipt_id = (response.get("result") or {}).get("dispatchId")
            if receipt_id:
                self.task_reported = receipt_id
        if isinstance(response, tuple):
            rc, raw = response
            return subprocess.CompletedProcess(argv, rc, stdout=raw, stderr=b"")
        return subprocess.CompletedProcess(argv, 0 if response.get("ok") else 1,
                                           stdout=json.dumps(response).encode("utf-8"), stderr=b"")

    def ops(self):
        return [call["argv"][2] for call in self.calls]

    def argv_of(self, op):
        return [call["argv"] for call in self.calls if call["argv"][2] == op]

    def args_of(self, op):
        """Operation arguments only: between the subcommand and the fixed local tail."""
        tail = LOCAL_TAIL if op in adapter.FROM_VERBS else NO_FROM_TAIL
        return [argv[3:-len(tail)] for argv in self.argv_of(op)]


def transport(responses=None, **kwargs):
    runner = FakeRunner(responses)
    return OrcaTransport(coordinator_handle=HANDLE, runner=runner, **kwargs), runner


def ready_responses(extra=None, **kwargs):
    responses = {"task-list": task_list(), "worker-show": live_show}
    responses["worker-list"] = worker_list()
    responses[("worker-list", "active")] = worker_list()
    responses.update(extra or {})
    responses.update(kwargs)
    return responses


def start_receipt(state="ready", dispatch_id=DISPATCH, task=TASK, **extra):
    result = {"dispatchId": dispatch_id, "taskId": task, "runId": RUN, "state": state,
              "effects": [{"kind": "worktree", "id": WS}]}
    result.update(extra)
    return {"ok": True, "result": result}


def fresh_existing_args(settings=CODEX, timeout_ms=120000):
    return ["--task", TASK, "--run", RUN, *settings.argv(), "--worktree", WS,
            "--timeout-ms", str(timeout_ms), "--full"]


class ArgvAndEnvironmentTests(unittest.TestCase):
    def test_every_call_uses_fixed_local_argv_with_coordinator_handle(self):
        transport_, runner = transport(ready_responses())
        transport_.list_tasks(RUN)
        argv = runner.calls[0]["argv"]
        self.assertEqual(argv[:3], ["orca", "orchestration", "task-list"])
        self.assertEqual(argv[argv.index("--environment") + 1], "local")
        self.assertEqual(argv[argv.index("--from") + 1], HANDLE)
        self.assertEqual(argv[-1], "--json")

    def test_no_operation_outside_the_allowlist_is_ever_run(self):
        transport_, runner = transport(ready_responses())
        transport_.reconcile_task(RUN, TASK)
        self.assertNotIn("check", runner.ops())
        self.assertNotIn("dispatch", runner.ops())
        self.assertTrue(set(runner.ops()) <= {"task-list", "worker-list", "worker-show", "dispatch-show",
                                              "request-show", "inbox", "task-create", "worker-start"})

    def test_reads_scrub_bound_worker_session_but_mutations_keep_environment(self):
        transport_, runner = transport(ready_responses({"task-create": {"ok": True, "result": {"task": {
            "id": OTHER_TASK, "status": "ready", "spec": SPEC}}}}))
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "bound-token"}):
            transport_.list_tasks(RUN)
            self.assertNotIn("ORCA_AGENT_SESSION_ID", runner.calls[-1]["env"])
            transport_.create_remediation_task(RUN, title="Remediate deps", spec=SPEC, marker=MARKER)
        create_env = [c for c in runner.calls if c["argv"][2] == "task-create"][0]["env"]
        self.assertEqual(create_env.get("ORCA_AGENT_SESSION_ID"), "bound-token")

    def test_default_runner_never_uses_a_shell(self):
        with patch.object(adapter.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, b"{}", b"")) as run:
            adapter._default_runner(["orca", "orchestration", "task-list"], input_bytes=None, timeout=1, env={})
        self.assertFalse(run.call_args.kwargs.get("shell", False))

    def test_handle_and_argv_elements_are_validated(self):
        with self.assertRaises(AdapterError):
            OrcaTransport(coordinator_handle="bad handle; rm")
        transport_, _ = transport()
        with self.assertRaises(AdapterError):
            transport_._invoke("task-list", ("--run", "run_a\nb"), mutating=False)


class ProfileAndPlacementTests(unittest.TestCase):
    def test_codex_profile_is_gpt_6_luna_medium_and_claude_is_haiku_without_effort(self):
        self.assertEqual(CODEX.argv(), ["--agent", "codex", "--model", "gpt-6-luna", "--effort", "medium"])
        self.assertEqual(CLAUDE.argv(), ["--agent", "claude", "--model", "haiku"])
        self.assertEqual(sorted(adapter.PROFILES), ["claude-haiku", "codex-gpt-6-luna-medium"])

    def test_profiles_reject_effort_escalation_unknown_models_and_bad_timeouts(self):
        for bad in ["codex-gpt-6-luna-high", "codex-gpt-6-luna", "claude-haiku-high", "claude", "", None]:
            with self.subTest(profile=bad), self.assertRaises(AdapterError):
                LaunchSettings(bad)
        for timeout in [999, 300001, True, "120000"]:
            with self.subTest(timeout=timeout), self.assertRaises(AdapterError):
                LaunchSettings("claude-haiku", timeout_ms=timeout)
        with self.assertRaises(TypeError):
            LaunchSettings("claude-haiku", effort="high")

    def test_existing_placement_argv_is_exact(self):
        self.assertEqual(Placement.existing(WS).argv(), ["--worktree", "id:ws-1"])

    def test_new_child_placement_argv_is_exact_and_setup_is_skipped(self):
        placement = Placement.new_child(repo=REPO, base_pin=SHA, name=NAME)
        self.assertEqual(placement.argv(), ["--worktree", "new-child", "--repo", "id:repo-mjobs",
                                            "--base-branch", SHA, "--name", NAME, "--setup", "skip"])

    def test_dynamic_current_active_and_foreign_selectors_are_refused(self):
        refused = ["current", "active", "new-child", "new-top-level", "path:C:\\repo", "branch:main",
                   "name:x", "identity:abc", "id:current", "id:active-1", "id:new-x", "id:ws-1/../x",
                   "", "id:", "id:ws 1"]
        for selector in refused:
            with self.subTest(selector=selector), self.assertRaises(AdapterError):
                Placement.existing(selector)

    def test_new_child_refuses_bad_repo_base_pin_or_name(self):
        cases = [
            dict(repo="repo-mjobs", base_pin=SHA, name=NAME),
            dict(repo=REPO, base_pin="main", name=NAME),
            dict(repo=REPO, base_pin=SHA[:12], name=NAME),
            dict(repo=REPO, base_pin=SHA.upper(), name=NAME),
            dict(repo=REPO, base_pin=SHA, name="bad name"),
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(AdapterError):
                Placement.new_child(**kwargs)

    def test_placement_kind_is_typed(self):
        with self.assertRaises(AdapterError):
            Placement(kind="current")
        with self.assertRaises(AdapterError):
            Placement(kind="existing", workspace_id=WS, name="extra")

    def test_coordinator_workspace_is_refused_before_any_call(self):
        transport_, runner = transport(ready_responses(), coordinator_workspace_ids=["ws-1"])
        with self.assertRaises(AdapterError):
            transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS))
        self.assertEqual(runner.calls, [])


class StartArgvTests(unittest.TestCase):
    def test_fresh_existing_start_argv_is_exact_with_item(self):
        transport_, runner = transport(ready_responses({"worker-start": start_receipt()}))
        outcome = transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), item=42)
        self.assertEqual(outcome.outcome, "ready")
        self.assertEqual(runner.args_of("worker-start"), [fresh_existing_args() + ["--item", "42"]])
        self.assertEqual(runner.argv_of("worker-start")[0][-5:], LOCAL_TAIL)
        self.assertNotIn("--retry-of", runner.argv_of("worker-start")[0])
        self.assertNotIn("--retry-request", runner.argv_of("worker-start")[0])
        self.assertNotIn("--spec", runner.argv_of("worker-start")[0])

    def test_fresh_new_child_start_argv_is_exact_and_claude_has_no_effort(self):
        placement = Placement.new_child(repo=REPO, base_pin=SHA, name=NAME)
        responses = ready_responses({
            "worker-start": start_receipt(effects=[]),
            "worker-show": lambda argv: worker_show(
                argv[argv.index("--dispatch") + 1], workspace="id:ws-new",
                start_options={"worktree": "new-child", "name": NAME, "baseBranch": SHA, "repo": REPO,
                               "setup": "skip"}, status="dispatched", state="ready")})
        transport_, runner = transport(responses)
        outcome = transport_.start_task_worker(RUN, TASK, CLAUDE, placement)
        self.assertEqual(outcome.outcome, "ready")
        self.assertEqual(runner.args_of("worker-start"), [[
            "--task", TASK, "--run", RUN, "--agent", "claude", "--model", "haiku",
            "--worktree", "new-child", "--repo", REPO, "--base-branch", SHA,
            "--name", NAME, "--setup", "skip", "--timeout-ms", "120000", "--full"]])

    def test_retry_argv_names_retry_of_and_the_same_authorized_workspace(self):
        shows = {DISPATCH: worker_show(DISPATCH), DISPATCH_NEW: worker_show(DISPATCH_NEW, retry_of=DISPATCH,
                                                                           status="dispatched", state="ready")}
        transport_, runner = retry_transport(DISPATCH, shows)
        outcome = transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), retry_of=DISPATCH, store_claim_id=STORE_CLAIM)
        self.assertEqual(outcome.outcome, "ready")
        self.assertEqual(runner.args_of("worker-start"), [fresh_existing_args() + ["--retry-of", DISPATCH]])

    def test_replay_request_id_is_passed_only_when_supplied(self):
        transport_, runner = transport(ready_responses({"worker-start": start_receipt()}))
        transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS))
        self.assertNotIn("--retry-request", runner.argv_of("worker-start")[0])
        transport_, runner = transport(ready_responses({"worker-start": start_receipt()}))
        transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), replay_request_id="req-abcdefgh01")
        self.assertEqual(runner.args_of("worker-start")[0][-2:], ["--retry-request", "req-abcdefgh01"])

    def test_start_timeout_is_bounded_by_the_launch_timeout(self):
        transport_, runner = transport(ready_responses({"worker-start": start_receipt()}))
        transport_.start_task_worker(RUN, TASK, LaunchSettings("codex-gpt-6-luna-medium", timeout_ms=120000),
                                     Placement.existing(WS))
        start_call = [c for c in runner.calls if c["argv"][2] == "worker-start"][0]
        self.assertEqual(start_call["timeout"], 150.0)


class PlacementContextTests(unittest.TestCase):
    def test_receipt_and_readback_on_another_workspace_is_placement_mismatch(self):
        responses = ready_responses({
            "worker-start": start_receipt(effects=[{"kind": "worktree", "id": "id:other"}]),
            "worker-show": lambda argv: worker_show(argv[argv.index("--dispatch") + 1], workspace="id:other",
                                                    status="dispatched", state="ready")})
        transport_, _ = transport(responses)
        outcome = transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS))
        self.assertEqual((outcome.outcome, outcome.dispatch_id), ("placement_mismatch", DISPATCH))

    def test_unreturned_workspace_identity_is_placement_unproven(self):
        responses = ready_responses({
            "worker-start": start_receipt(effects=[]),
            "worker-show": lambda argv: worker_show(argv[argv.index("--dispatch") + 1], workspace=None,
                                                    status="dispatched", state="ready")})
        transport_, _ = transport(responses)
        self.assertEqual(transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS)).outcome,
                         "placement_unproven")

    def test_new_child_base_or_name_drift_is_placement_mismatch(self):
        drifted = {"worktree": "new-child", "name": NAME, "baseBranch": "f" * 40, "repo": REPO, "setup": "skip"}
        responses = ready_responses({
            "worker-start": start_receipt(effects=[]),
            "worker-show": lambda argv: worker_show(argv[argv.index("--dispatch") + 1], workspace="id:ws-new",
                                                    start_options=drifted, status="dispatched", state="ready")})
        transport_, _ = transport(responses)
        outcome = transport_.start_task_worker(RUN, TASK, CLAUDE,
                                               Placement.new_child(repo=REPO, base_pin=SHA, name=NAME))
        self.assertEqual(outcome.outcome, "placement_mismatch")

    def test_new_child_without_start_options_is_unproven(self):
        responses = ready_responses({
            "worker-start": start_receipt(effects=[]),
            "worker-show": lambda argv: worker_show(argv[argv.index("--dispatch") + 1], workspace="id:ws-new",
                                                    start_options={}, status="dispatched", state="ready")})
        transport_, _ = transport(responses)
        outcome = transport_.start_task_worker(RUN, TASK, CLAUDE,
                                               Placement.new_child(repo=REPO, base_pin=SHA, name=NAME))
        self.assertEqual(outcome.outcome, "placement_unproven")

    def test_unreadable_launched_dispatch_is_unknown_not_ready(self):
        responses = ready_responses({"worker-start": start_receipt(),
                                     "worker-show": {"ok": False, "error": {"code": "runtime_timeout"}}})
        transport_, _ = transport(responses)
        outcome = transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS))
        self.assertEqual((outcome.outcome, outcome.dispatch_id), ("unknown", DISPATCH))

    def test_retry_into_a_different_workspace_is_refused(self):
        responses = ready_responses({"worker-list": worker_list([worker_row(DISPATCH)]),
                                     "worker-show": worker_show(workspace="id:ws-old")})
        transport_, runner = transport(responses)
        outcome = transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), retry_of=DISPATCH, store_claim_id=STORE_CLAIM)
        self.assertEqual(outcome.outcome, "refused")
        self.assertNotIn("worker-start", runner.ops())


class RefusalAndLineageTests(unittest.TestCase):
    def test_first_attempt_refused_when_task_scoped_identity_reports_a_dispatch(self):
        # The roster is never consulted for admission; the task-scoped identity alone decides.
        transport_, runner = transport(ready_responses({"dispatch-show": task_show(DISPATCH)}))
        outcome = transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS))
        self.assertEqual((outcome.outcome, outcome.existing_dispatch_ids), ("refused", (DISPATCH,)))
        self.assertNotIn("worker-start", runner.ops())

    def test_first_attempt_refused_for_non_ready_task(self):
        transport_, runner = transport(ready_responses({"task-list": task_list([task_row(status="dispatched")])}))
        self.assertEqual(transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS)).outcome, "refused")
        self.assertNotIn("worker-start", runner.ops())

    def test_retry_admitted_past_settled_history_when_task_identity_is_the_recorded_prior(self):
        shows = {DISPATCH_OLD: worker_show(DISPATCH_OLD, created=CREATED_1),
                 DISPATCH: worker_show(DISPATCH, created=CREATED_2, retry_of=DISPATCH_OLD),
                 DISPATCH_NEW: worker_show(DISPATCH_NEW, created=CREATED_3, retry_of=DISPATCH,
                                           status="dispatched", state="ready")}
        transport_, runner = retry_transport(DISPATCH, shows)
        outcome = transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), retry_of=DISPATCH, store_claim_id=STORE_CLAIM)
        self.assertEqual(outcome.outcome, "ready")
        self.assertEqual(runner.args_of("worker-start")[0][-2:], ["--retry-of", DISPATCH])

    def test_retry_refused_when_task_identity_reports_a_different_newer_dispatch(self):
        shows = {DISPATCH: worker_show(DISPATCH)}
        transport_, runner = retry_transport(DISPATCH_NEW, shows)
        outcome = transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), retry_of=DISPATCH, store_claim_id=STORE_CLAIM)
        self.assertEqual(outcome.outcome, "refused")
        self.assertNotIn("worker-start", runner.ops())

    def test_retry_refused_while_a_live_row_for_the_task_is_in_the_active_response(self):
        shows = {DISPATCH: worker_show(DISPATCH)}
        transport_, runner = retry_transport(DISPATCH, shows, active=[DISPATCH_OTHER])
        self.assertEqual(transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS),
                                                      retry_of=DISPATCH, store_claim_id=STORE_CLAIM).outcome, "refused")
        self.assertNotIn("worker-start", runner.ops())

    def test_retry_refused_unless_the_recorded_prior_is_a_settled_failure(self):
        cases = {"live": worker_show(DISPATCH, status="dispatched", state="ready"),
                 "residual": worker_show(DISPATCH, residual=["terminal"]),
                 "completed": worker_show(DISPATCH, status="completed", state="ready")}
        for name, body in cases.items():
            with self.subTest(case=name):
                transport_, runner = retry_transport(DISPATCH, {DISPATCH: body})
                self.assertEqual(transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS),
                                                              retry_of=DISPATCH, store_claim_id=STORE_CLAIM).outcome, "refused")
                self.assertNotIn("worker-start", runner.ops())

    def test_retry_refused_on_lineage_loop_or_when_it_exceeds_the_attempt_budget(self):
        loop = {DISPATCH: worker_show(DISPATCH, retry_of=DISPATCH_OLD),
                DISPATCH_OLD: worker_show(DISPATCH_OLD, retry_of=DISPATCH)}
        transport_, _ = retry_transport(DISPATCH, loop)
        self.assertIn("loops", transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS),
                                                            retry_of=DISPATCH, store_claim_id=STORE_CLAIM).reason)
        chain = {DISPATCH: worker_show(DISPATCH, retry_of="ctx_aaaaaaaaaaa1"),
                 "ctx_aaaaaaaaaaa1": worker_show("ctx_aaaaaaaaaaa1", retry_of="ctx_aaaaaaaaaaa2"),
                 "ctx_aaaaaaaaaaa2": worker_show("ctx_aaaaaaaaaaa2", retry_of="ctx_aaaaaaaaaaa3"),
                 "ctx_aaaaaaaaaaa3": worker_show("ctx_aaaaaaaaaaa3")}
        transport_, _ = retry_transport(DISPATCH, chain)
        outcome = transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), retry_of=DISPATCH, store_claim_id=STORE_CLAIM)
        self.assertEqual(outcome.outcome, "refused")
        self.assertIn("budget", outcome.reason)

    def test_retry_is_never_a_new_child_placement(self):
        transport_, _ = transport(ready_responses())
        with self.assertRaises(AdapterError):
            transport_.start_task_worker(RUN, TASK, CODEX, Placement.new_child(repo=REPO, base_pin=SHA, name=NAME),
                                         retry_of=DISPATCH, store_claim_id=STORE_CLAIM)

    def test_reconcile_uses_task_scoped_identity_and_the_single_active_response(self):
        transport_, _ = transport(ready_responses())
        result = transport_.reconcile_task(RUN, TASK)
        self.assertEqual((result.verdict, result.quiescent, result.needs_intervention), ("absent", True, False))
        transport_, _ = transport(ready_responses({"dispatch-show": task_show(DISPATCH), "worker-show": worker_show()}))
        result = transport_.reconcile_task(RUN, TASK)
        self.assertEqual((result.verdict, result.retry_candidate, result.needs_intervention),
                         ("single", DISPATCH, False))
        transport_, _ = transport(ready_responses({"dispatch-show": task_show(DISPATCH), "worker-show": live_show,
                                                   ("worker-list", "active"): worker_list([live_row(DISPATCH)])}))
        self.assertTrue(transport_.reconcile_task(RUN, TASK).needs_intervention)
        transport_, _ = transport(ready_responses({"task-list": task_list([task_row(status="dispatched")])}))
        self.assertTrue(transport_.reconcile_task(RUN, TASK).needs_intervention)
        transport_, _ = transport({"task-list": task_list([])})
        self.assertEqual(transport_.reconcile_task(RUN, TASK).verdict, "task_absent")


class CompetingEffectTests(unittest.TestCase):
    """Adverse equal-count page substitution must not admit or retry a worker."""

    def test_start_never_reads_the_paginated_roster(self):
        for roster in [worker_list([worker_row(DISPATCH_OLD)]), worker_list([worker_row(DISPATCH_OTHER)])]:
            transport_, runner = transport(ready_responses({"worker-list": roster, "worker-start": start_receipt()}))
            self.assertEqual(transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS)).outcome, "ready")
            informational = [a for a in runner.argv_of("worker-list") if "--terminal-state" not in a]
            self.assertEqual(informational, [])

    def test_equal_count_roster_substitution_cannot_admit_a_retry(self):
        shows = {DISPATCH: worker_show(DISPATCH), DISPATCH_NEW: worker_show(DISPATCH_NEW, retry_of=DISPATCH,
                                                                           status="dispatched", state="ready")}
        for roster in [worker_list([worker_row(DISPATCH, terminal="retained")]),
                       worker_list([worker_row(DISPATCH_OTHER, terminal="retained")])]:
            transport_, runner = retry_transport(DISPATCH, shows)
            transport_.runner = runner
            runner.responses["worker-list"] = roster
            outcome = transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), retry_of=DISPATCH, store_claim_id=STORE_CLAIM)
            self.assertEqual(outcome.outcome, "ready")

    def test_a_multi_page_active_response_is_refused_not_trusted(self):
        transport_, runner = retry_transport(None, {}, active=[], task_status="ready")
        runner.responses[("worker-list", "active")] = worker_list([live_row(DISPATCH_OTHER)], cursor="cur-AAAAAAAA")
        with self.assertRaises(AdapterError):
            transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS))
        self.assertNotIn("worker-start", runner.ops())

    def test_an_active_response_for_another_run_or_with_bad_total_is_refused(self):
        transport_, runner = retry_transport(None, {}, active=[])
        runner.responses[("worker-list", "active")] = worker_list([live_row(DISPATCH_OTHER)], scope_run="run_x0000000")
        with self.assertRaises(AdapterError):
            transport_.reconcile_task(RUN, TASK) if False else transport_.active_inventory(RUN)
        bad_total = worker_list([live_row(DISPATCH_OTHER)], total=2)
        runner.responses[("worker-list", "active")] = bad_total
        with self.assertRaises(AdapterError):
            transport_.active_inventory(RUN)

    def test_null_terminal_rows_are_a_documented_boundary_not_checked_by_admission(self):
        rows = [worker_row(DISPATCH, terminal=None, state="succeeded")]
        transport_, _ = transport({"task-list": task_list(), "dispatch-show": task_show(DISPATCH),
                                   "worker-show": worker_show(DISPATCH), "worker-list": worker_list(rows, counts={}),
                                   ("worker-list", "active"): worker_list()})
        result = transport_.reconcile_task(RUN, TASK)
        self.assertEqual(result.verdict, "single")
        self.assertTrue(result.quiescent)


class ReplayReadbackTests(unittest.TestCase):
    def test_replay_lands_on_one_settled_task_scoped_dispatch(self):
        transport_, runner = transport(ready_responses({
            "dispatch-show": task_show(DISPATCH), "worker-show": worker_show(),
            "request-show": {"ok": True, "result": {"status": "completed"}}}))
        result = transport_.replay_readback(RUN, TASK, "req-abcdefgh01")
        self.assertEqual((result.outcome, result.dispatch_id, result.request_status),
                         ("landed", DISPATCH, "completed"))
        self.assertEqual(runner.ops()[0], "request-show")

    def test_replay_holds_on_a_live_task_scoped_dispatch(self):
        transport_, _ = transport(ready_responses({
            "dispatch-show": task_show(DISPATCH), "worker-show": live_show,
            "request-show": {"ok": True, "result": {"status": "pending"}}}))
        result = transport_.replay_readback(RUN, TASK, "req-abcdefgh01")
        self.assertEqual((result.outcome, result.dispatch_id), ("hold", DISPATCH))

    def test_replay_holds_when_task_identity_reports_nothing(self):
        transport_, _ = transport(ready_responses({"request-show": {"ok": True, "result": {"status": "not_found"}}}))
        self.assertEqual(transport_.replay_readback(RUN, TASK, "req-abcdefgh01").outcome, "hold")

    def test_replay_holds_when_landed_dispatch_is_in_another_workspace(self):
        transport_, _ = transport(ready_responses({
            "dispatch-show": task_show(DISPATCH), "worker-show": worker_show(workspace="id:ws-other"),
            "request-show": {"ok": True, "result": {"status": "completed"}}}))
        result = transport_.replay_readback(RUN, TASK, "req-abcdefgh01", Placement.existing(WS))
        self.assertEqual(result.outcome, "hold")
        self.assertIn("placement mismatch", result.reason)

    def test_replay_fails_closed_when_request_readback_fails(self):
        transport_, _ = transport(ready_responses({"request-show": {"ok": False, "error": {"code": "x"}}}))
        with self.assertRaises(AdapterError):
            transport_.replay_readback(RUN, TASK, "req-abcdefgh01")


class InboxTests(unittest.TestCase):
    def test_inbox_reads_full_rows_with_exact_argv(self):
        rows = [{"id": "msg_1", "type": "worker_done", "read": 1}]
        transport_, runner = transport({"inbox": {"ok": True, "result": {"messages": rows, "count": 1}}})
        self.assertEqual(transport_.read_inbox(RUN, 5), tuple(rows))
        self.assertEqual(runner.args_of("inbox"), [["--run", RUN, "--limit", "5", "--full"]])

    def test_inbox_full_row_keys_match_the_observed_orca_shape(self):
        keys = ["id", "run_id", "delivery_contract", "from_handle", "to_handle", "subject", "body", "type",
                "priority", "thread_id", "payload", "read", "sequence", "created_at", "delivered_at",
                "sender_pane_key", "whole_offer_operation_id", "pointer_enter_pending", "pointer_pty_id",
                "pointer_process_incarnation"]
        row = {key: None for key in keys}
        row.update({"id": "msg_example", "type": "worker_done", "read": 1})
        transport_, _ = transport({"inbox": {"ok": True, "result": {"messages": [row], "count": 1}}})
        self.assertEqual(set(transport_.read_inbox(RUN, 5)[0]), set(keys))

    def test_full_page_is_refused_because_completeness_is_unprovable(self):
        rows = [{"id": f"msg_{i}"} for i in range(5)]
        transport_, _ = transport({"inbox": {"ok": True, "result": {"messages": rows, "count": 5}}})
        with self.assertRaises(AdapterError):
            transport_.read_inbox(RUN, 5)

    def test_count_mismatch_and_bad_limits_fail_closed(self):
        transport_, _ = transport({"inbox": {"ok": True, "result": {"messages": [{"id": "m"}], "count": 9}}})
        with self.assertRaises(AdapterError):
            transport_.read_inbox(RUN, 5)
        transport_, runner = transport()
        for bad in [0, 101, True]:
            with self.subTest(limit=bad), self.assertRaises(AdapterError):
                transport_.read_inbox(RUN, bad)
        self.assertEqual(runner.calls, [])


class PagedInventoryTests(unittest.TestCase):
    """Adversarial cases for the worker-list page contract (review ctx_3d450710cab4)."""

    CUR_A = "cur-AAAAAAAA"
    CUR_B = "cur-BBBBBBBB"

    def _roster(self, *responses):
        transport_, runner = transport({"worker-list": list(responses)})
        return transport_, runner

    def test_observed_live_full_page_is_parsed_as_the_nested_shape(self):
        rows = [worker_row(DISPATCH, terminal="active", state="ready"),
                worker_row(DISPATCH_OTHER, terminal="reclaimable", state="succeeded"),
                worker_row(DISPATCH_OLD, terminal="released", state="succeeded")]
        observed = worker_list(rows)
        observed["result"]["page"] = {"limit": 100, "total": 3, "hasMore": False, "nextCursor": None}
        observed["result"]["counts"] = {"active": 1, "reclaimable": 1, "released": 1}
        transport_, _ = self._roster(observed)
        self.assertEqual([r["dispatchId"] for r in transport_.list_run_workers(RUN)],
                         sorted([DISPATCH, DISPATCH_OTHER, DISPATCH_OLD]))

    def test_concise_shape_without_page_metadata_is_refused_not_treated_as_empty(self):
        concise = {"ok": True, "result": {"workers": [], "scope": {"source": "flag", "run": RUN},
                                          "nextCursor": "x"}}
        transport_, _ = self._roster(concise)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)
        bare_empty = {"ok": True, "result": {"workers": [], "scope": {"source": "flag", "run": RUN}}}
        transport_, _ = self._roster(bare_empty)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)

    def test_has_more_without_a_cursor_or_cursor_without_has_more_is_refused(self):
        cases = [
            {"ok": True, "result": {**worker_list()["result"], "page": {"limit": 100, "total": 0,
                                                                        "hasMore": True, "nextCursor": None}}},
            {"ok": True, "result": {**worker_list()["result"], "page": {"limit": 100, "total": 0,
                                                                        "hasMore": False, "nextCursor": self.CUR_A}}},
        ]
        for case in cases:
            with self.subTest(case=case["result"]["page"]):
                transport_, _ = self._roster(case)
                with self.assertRaises(AdapterError):
                    transport_.list_run_workers(RUN)

    def test_missing_or_contradictory_counts_are_refused(self):
        no_counts = worker_list([worker_row()])
        del no_counts["result"]["counts"]
        transport_, _ = self._roster(no_counts)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)
        contradictory = worker_list([worker_row(terminal="released")], counts={"active": 1})
        transport_, _ = self._roster(contradictory)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)

    def test_complete_two_page_inventory_follows_the_cursor_exactly(self):
        first = worker_list([worker_row(DISPATCH, terminal="retained")], cursor=self.CUR_A, total=2,
                            counts={"retained": 2})
        second = worker_list([worker_row(DISPATCH_OLD, terminal="retained")], total=2, counts={"retained": 2})
        transport_, runner = self._roster(first, second)
        rows = transport_.list_run_workers(RUN)
        self.assertEqual([r["dispatchId"] for r in rows], sorted([DISPATCH, DISPATCH_OLD]))
        args = runner.args_of("worker-list")
        self.assertNotIn("--cursor", args[0])
        self.assertEqual(args[1][-2:], ["--cursor", self.CUR_A])

    def test_repeated_cursor_and_page_bound_are_refused(self):
        looping = [worker_list([worker_row(DISPATCH)], cursor=self.CUR_A, total=2, counts={"retained": 1}),
                   worker_list([worker_row(DISPATCH_OLD)], cursor=self.CUR_A, total=2, counts={"retained": 1})]
        transport_, _ = self._roster(*looping)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)
        endless = [worker_list([worker_row(f"ctx_{i:012x}")], cursor=f"cur-{i:08d}", total=99,
                               counts={"retained": 1}) for i in range(adapter.MAX_WORKER_PAGES)]
        transport_, _ = self._roster(*endless)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)

    def test_total_or_counts_changing_during_the_read_hold(self):
        first = worker_list([worker_row(DISPATCH)], cursor=self.CUR_A, total=2, counts={"retained": 1})
        second = worker_list([worker_row(DISPATCH_OLD)], total=3, counts={"retained": 2})
        transport_, _ = self._roster(first, second)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)
        first = worker_list([worker_row(DISPATCH)], cursor=self.CUR_A, total=2, counts={"retained": 1})
        second = worker_list([worker_row(DISPATCH_OLD)], total=2, counts={"retained": 1, "active": 0})
        transport_, _ = self._roster(first, second)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)

    def test_partial_duplicate_and_mismatched_rows_are_refused(self):
        partial = worker_list([worker_row(DISPATCH)], total=2, counts={"retained": 1})
        transport_, _ = self._roster(partial)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)
        across = [worker_list([worker_row(DISPATCH)], cursor=self.CUR_A, total=2, counts={"retained": 2}),
                  worker_list([worker_row(DISPATCH)], total=2, counts={"retained": 2})]
        transport_, _ = self._roster(*across)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)
        in_page = worker_list([worker_row(DISPATCH), worker_row(DISPATCH)], counts={"retained": 2})
        transport_, _ = self._roster(in_page)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)
        other_run = worker_list([{**worker_row(DISPATCH), "runId": "run_other000000"}])
        transport_, _ = self._roster(other_run)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)
        unscoped = worker_list([worker_row(DISPATCH)], source="all", scope_run=None)
        transport_, _ = self._roster(unscoped)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)
        unknown_state = worker_list([worker_row(DISPATCH, terminal="mystery")], counts={"mystery": 1})
        transport_, _ = self._roster(unknown_state)
        with self.assertRaises(AdapterError):
            transport_.list_run_workers(RUN)

class LineageAndIdentityTests(unittest.TestCase):
    def test_readback_retry_of_must_equal_the_exact_recorded_prior(self):
        shows = {DISPATCH: worker_show(DISPATCH),
                 DISPATCH_NEW: worker_show(DISPATCH_NEW, retry_of=DISPATCH_OLD, status="dispatched", state="ready")}
        transport_, _ = retry_transport(DISPATCH, shows)
        outcome = transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), retry_of=DISPATCH, store_claim_id=STORE_CLAIM)
        self.assertEqual((outcome.outcome, outcome.dispatch_id), ("lineage_mismatch", DISPATCH_NEW))

    def test_receipt_naming_the_recorded_prior_is_stale_identity(self):
        shows = {DISPATCH: worker_show(DISPATCH)}
        transport_, _ = retry_transport(DISPATCH, shows, receipt=start_receipt(dispatch_id=DISPATCH))
        self.assertEqual(transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS),
                                                      retry_of=DISPATCH, store_claim_id=STORE_CLAIM).outcome, "identity_mismatch")

    def test_task_scoped_identity_that_diverges_after_launch_is_identity_mismatch(self):
        shows = {DISPATCH: worker_show(DISPATCH), DISPATCH_NEW: worker_show(DISPATCH_NEW, retry_of=DISPATCH,
                                                                           status="dispatched", state="ready")}
        transport_, _ = transport(ready_responses({
            "dispatch-show": [task_show(DISPATCH), task_show(DISPATCH_OTHER)],
            "worker-show": lambda argv: shows[argv[argv.index("--dispatch") + 1]],
            "worker-start": start_receipt(dispatch_id=DISPATCH_NEW)}))
        outcome = transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), retry_of=DISPATCH, store_claim_id=STORE_CLAIM)
        self.assertEqual(outcome.outcome, "identity_mismatch")

    def test_first_attempt_whose_readback_claims_a_retry_is_lineage_mismatch(self):
        transport_, _ = transport(ready_responses({
            "worker-show": worker_show(DISPATCH, retry_of=DISPATCH_OLD, status="dispatched", state="ready"),
            "worker-start": start_receipt()}))
        self.assertEqual(transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS)).outcome,
                         "lineage_mismatch")

    def test_conflicting_worker_identity_in_worker_show_is_refused(self):
        body = worker_show(DISPATCH)
        body["result"]["worker"]["dispatchId"] = DISPATCH_OTHER
        transport_, _ = transport({"worker-show": body})
        with self.assertRaises(AdapterError):
            transport_.show_dispatch(DISPATCH, RUN, TASK)


class ReadbackHardeningTests(unittest.TestCase):
    def test_truncated_or_inconsistent_task_list_fails_closed(self):
        cases = {
            "count mismatch": task_list(count=5),
            "duplicate id": task_list([task_row(), task_row()]),
            "unknown status": task_list([task_row(status="mystery")]),
            "truncated spec": task_list([dict(task_row(), spec_truncated=True)]),
            "wrong run": {"ok": True, "result": {"runId": "run_other000000", "legacyReadOnly": False,
                                                 "tasks": [], "count": 0}},
            "no legacy flag": {"ok": True, "result": {"runId": RUN, "tasks": [], "count": 0}},
        }
        for name, payload in cases.items():
            with self.subTest(case=name):
                transport_, _ = transport({"task-list": payload})
                with self.assertRaises(AdapterError):
                    transport_.list_tasks(RUN)

    def test_failed_envelopes_duplicate_keys_oversize_and_timeouts_fail_closed(self):
        transport_, _ = transport({"task-list": {"ok": False, "error": {"code": "run_required"}}})
        with self.assertRaises(AdapterError):
            transport_.list_tasks(RUN)
        raw = b'{"ok": true, "result": {"runId": "run_396f13f7fa2b", "runId": "run_x", "tasks": [], "count": 0}}'
        transport_, _ = transport({"task-list": (0, raw)})
        with self.assertRaises(AdapterError):
            transport_.list_tasks(RUN)
        transport_, _ = transport({"task-list": (0, b" " * (adapter.MAX_STDOUT_BYTES + 1))})
        with self.assertRaises(AdapterError):
            transport_.list_tasks(RUN)
        transport_, _ = transport({"task-list": subprocess.TimeoutExpired("orca", 30)})
        with self.assertRaises(AdapterError):
            transport_.list_tasks(RUN)

    def test_missing_binary_is_not_launched(self):
        transport_, _ = transport({"task-list": FileNotFoundError("orca")})
        self.assertEqual(transport_._invoke("task-list", ("--run", RUN), mutating=False).status, "not_launched")

    def test_show_dispatch_requires_exact_identity(self):
        transport_, _ = transport({"worker-show": worker_show(task_id=OTHER_TASK)})
        with self.assertRaises(AdapterError):
            transport_.show_dispatch(DISPATCH, RUN, TASK)

    def test_find_marker_tasks_reports_every_match(self):
        other = task_row(OTHER_TASK, spec=f"other {MARKER}")
        transport_, _ = transport({"task-list": task_list([task_row(spec=SPEC), other])})
        self.assertEqual(transport_.find_marker_tasks(RUN, MARKER), tuple(sorted([TASK, OTHER_TASK])))


CANONICAL = "mjobs-remediation-" + "ab" * 32
CANONICAL_SPEC = f"Remediate dependency admission. Marker {CANONICAL}. Scope: adapter only."
OTHER_READBACK = "task_222222222222"
OTHER_RUN = "run_otherxxxxxx"


def created_row(task_id=OTHER_TASK, spec=CANONICAL_SPEC, status="ready", title="Remediate deps", run=RUN):
    return {"id": task_id, "run_id": run, "status": status, "spec": spec, "task_title": title}


def create_receipt(task_id=OTHER_TASK, spec=CANONICAL_SPEC):
    return {"ok": True, "result": {"task": {"id": task_id, "status": "ready", "spec": spec}}}


def create_responses(readback, *, receipt=None, pre=()):
    """Pre-create task-list has the given rows (none by default); the readback task-list has ``readback``."""
    return ready_responses({"task-list": [task_list(list(pre)), task_list(list(readback))],
                            "task-create": receipt or create_receipt()})


CREATE_ARGS = ["--spec-file", "-", "--task-title", "Remediate deps", "--run", RUN, "--full"]


class CreateTests(unittest.TestCase):
    def create(self, transport_, spec=CANONICAL_SPEC, marker=CANONICAL, replay=None):
        return transport_.create_remediation_task(RUN, title="Remediate deps", spec=spec, marker=marker,
                                                  replay_request_id=replay)

    def test_canonical_marker_created_only_on_exact_readback(self):
        transport_, runner = transport(create_responses([created_row()]))
        outcome = self.create(transport_)
        self.assertEqual((outcome.outcome, outcome.task_id), ("created", OTHER_TASK))
        self.assertEqual(runner.args_of("task-create"), [CREATE_ARGS])
        self.assertNotIn(CANONICAL_SPEC, " ".join(runner.argv_of("task-create")[0]))
        create_call = [c for c in runner.calls if c["argv"][2] == "task-create"][0]
        self.assertEqual(create_call["input"], CANONICAL_SPEC.encode("utf-8"))

    def test_registration_is_typed_and_bound_to_readback(self):
        transport_, _ = transport(create_responses([created_row()]))
        outcome = self.create(transport_)
        reg = outcome.registration
        self.assertIsInstance(reg, adapter.AcceptedTaskRegistration)
        expected_fp = adapter.request_fingerprint(RUN, "Remediate deps", CANONICAL_SPEC, CANONICAL, None,
                                                  OTHER_TASK)
        self.assertEqual(reg, adapter.AcceptedTaskRegistration(
            run_id=RUN, task_id=OTHER_TASK, marker=CANONICAL,
            spec_sha256=hashlib.sha256(CANONICAL_SPEC.encode("utf-8")).hexdigest(),
            task_title="Remediate deps", status="ready", request_fingerprint=expected_fp))
        self.assertEqual(outcome.request_fingerprint, expected_fp)

    def test_registration_is_absent_for_every_non_created_outcome(self):
        transport_, _ = transport(create_responses([]))
        self.assertIsNone(self.create(transport_).registration)

    def test_old_marker_present_blocks_create_before_any_mutation(self):
        transport_, runner = transport(create_responses([], pre=[created_row(OTHER_TASK)]))
        outcome = self.create(transport_)
        self.assertEqual((outcome.outcome, outcome.existing_task_ids), ("duplicate_marker", (OTHER_TASK,)))
        self.assertNotIn("task-create", runner.ops())

    def test_legacy_marker_still_creates_with_exact_readback(self):
        spec = f"Remediate. Marker {MARKER}. Scope: adapter only."
        transport_, _ = transport(create_responses([created_row(spec=spec)], receipt=create_receipt(spec=spec)))
        self.assertEqual(self.create(transport_, spec=spec, marker=MARKER).outcome, "created")

    def test_only_invalid_argument_is_a_definite_rejection(self):
        transport_, _ = transport(ready_responses({"task-create": {"ok": False,
                                                                   "error": {"code": "invalid_argument"}}}))
        self.assertEqual(self.create(transport_).outcome, "rejected")
        transport_, _ = transport(ready_responses({"task-create": {"ok": False,
                                                                   "error": {"code": "runtime_timeout"}}}))
        self.assertEqual(self.create(transport_).outcome, "unknown")

    def test_timeout_and_unverifiable_receipt_are_unknown(self):
        transport_, _ = transport(ready_responses({"task-create": subprocess.TimeoutExpired("orca", 60)}))
        self.assertEqual(self.create(transport_).outcome, "unknown")
        transport_, _ = transport(ready_responses({"task-create": {"ok": True, "result": {"task": {
            "spec": CANONICAL_SPEC}}}}))
        self.assertEqual(self.create(transport_).outcome, "unknown")

    def test_rejected_or_unavailable_readback_cannot_prove_no_effect(self):
        transport_, _ = transport(ready_responses({
            "task-list": [task_list([]), {"ok": False, "error": {"code": "runtime_unavailable"}}],
            "task-create": create_receipt()}))
        self.assertEqual(self.create(transport_).outcome, "unknown")

    def test_created_task_missing_from_readback_is_unknown_not_absent(self):
        transport_, _ = transport(create_responses([]))
        self.assertEqual(self.create(transport_).outcome, "unknown")

    def test_conflicting_readback_holds_with_no_registration(self):
        cases = {
            "readback id differs from receipt": [created_row(OTHER_READBACK)],
            "duplicate marker rows": [created_row(OTHER_TASK), created_row(OTHER_READBACK)],
            "wrong spec text": [created_row(spec=CANONICAL_SPEC + " extra")],
            "wrong run": [created_row(run=OTHER_RUN)],
            "wrong state": [created_row(status="completed")],
            "wrong title": [created_row(title="Other title")],
        }
        for name, readback in cases.items():
            with self.subTest(case=name):
                transport_, _ = transport(create_responses(readback))
                outcome = self.create(transport_)
                self.assertEqual(outcome.outcome, "conflict")
                self.assertIsNone(outcome.task_id)
                self.assertIsNone(outcome.registration)

    def test_receipt_task_id_is_never_used_raw(self):
        transport_, _ = transport(create_responses([created_row(OTHER_READBACK)], receipt=create_receipt(OTHER_TASK)))
        outcome = self.create(transport_)
        self.assertNotEqual(outcome.outcome, "created")
        self.assertIsNone(outcome.task_id)

    def test_marker_must_be_canonical_or_legacy_exact_pattern(self):
        bad = ["mjobs-remediation-" + "AB" * 32, "mjobs-remediation-" + "ab" * 31,
               "mjobs-remediation-" + "ab" * 32 + "0", "MJOBS-DAI-short", " " + CANONICAL]
        transport_, runner = transport()
        for marker in bad:
            with self.subTest(marker=marker), self.assertRaises(AdapterError):
                self.create(transport_, spec=f"x {marker} y", marker=marker)
        self.assertEqual(runner.calls, [])

    def test_marker_must_be_one_whole_token_delimited_in_spec(self):
        transport_, runner = transport()
        for spec in [f"x {CANONICAL}0 y", f"x 0{CANONICAL} y", f"{CANONICAL} and {CANONICAL}",
                     f"nothing here"]:
            with self.subTest(spec=spec), self.assertRaises(AdapterError):
                self.create(transport_, spec=spec)
        self.assertEqual(runner.calls, [])
        # A dot, comma or parenthesis is a valid delimiter.
        for delimiter in [f"({CANONICAL})", f"{CANONICAL}."]:
            with self.subTest(delimiter=delimiter):
                spec = f"Remediate {delimiter} scope"
                transport_, _ = transport(create_responses([created_row(spec=spec)], receipt=create_receipt(spec=spec)))
                self.assertEqual(self.create(transport_, spec=spec).outcome, "created")

    def test_longer_identifier_is_not_the_marker_in_readback(self):
        longer = f"Remediate {CANONICAL}0 scope"
        transport_, _ = transport(create_responses([created_row(spec=longer)], receipt=create_receipt(spec=longer)))
        self.assertEqual(self.create(transport_, spec=CANONICAL_SPEC).outcome, "unknown")

    def test_run_capacity_bound_refuses_before_create(self):
        full = [task_row(f"task_{i:012d}", spec=f"other {i}") for i in range(adapter.MAX_TASKS_PER_RUN)]
        transport_, runner = transport({"task-list": task_list(full)})
        self.assertEqual(self.create(transport_).outcome, "refused")
        self.assertNotIn("task-create", runner.ops())

    def test_request_fingerprint_is_deterministic_and_attributable(self):
        same = adapter.request_fingerprint(RUN, "T", CANONICAL_SPEC, CANONICAL, "req-abcdefgh01")
        self.assertEqual(same, adapter.request_fingerprint(RUN, "T", CANONICAL_SPEC, CANONICAL, "req-abcdefgh01"))
        self.assertNotEqual(same, adapter.request_fingerprint(RUN, "T", CANONICAL_SPEC, CANONICAL, "req-zzzzzzzz01"))
        self.assertNotEqual(same, adapter.request_fingerprint(RUN, "T", CANONICAL_SPEC + "x", CANONICAL,
                                                              "req-abcdefgh01"))
        self.assertNotIn(CANONICAL_SPEC, same)


class RetryLifecycleAuthorizationTests(unittest.TestCase):
    """Only allowlisted settled lifecycles, bound to the recorded prior, can authorize a retry."""

    def _prior_body(self, **overrides):
        body = worker_show(DISPATCH)
        worker = body["result"]["worker"]
        dispatch = body["result"]["dispatch"]
        for key, value in overrides.items():
            target = dispatch if key.startswith("dispatch.") else worker
            target[key.split(".", 1)[-1]] = value
        return body

    def _retry(self, prior_body, *, receipt=None, claim=STORE_CLAIM):
        shows = {DISPATCH: prior_body,
                 DISPATCH_NEW: worker_show(DISPATCH_NEW, retry_of=DISPATCH, status="dispatched", state="ready")}
        transport_, runner = retry_transport(DISPATCH, shows, receipt=receipt)
        return transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), retry_of=DISPATCH,
                                            store_claim_id=claim), runner

    def test_previously_failing_control_failed_with_mystery_state_never_launches(self):
        # Faithful reproduction of the reviewed defect: dispatch failed, worker state unknown.
        outcome, runner = self._retry(worker_show(DISPATCH, status="failed", state="mystery"))
        self.assertEqual(outcome.outcome, "refused")
        self.assertNotIn("worker-start", runner.ops())

    def test_allowlisted_failed_prior_with_verified_empty_residuals_is_admitted_and_read_back(self):
        outcome, runner = self._retry(worker_show(DISPATCH, status="failed", state="failed", residual=[]))
        self.assertEqual(outcome.outcome, "ready")
        self.assertEqual(runner.args_of("worker-start")[0][-2:], ["--retry-of", DISPATCH])

    def test_failed_and_stopped_worker_is_also_an_allowlisted_failure(self):
        outcome, _ = self._retry(worker_show(DISPATCH, status="failed", state="stopped", residual=[]))
        self.assertEqual(outcome.outcome, "ready")

    def test_completed_or_contradictory_or_live_priors_are_never_retry_eligible(self):
        cases = {
            "completed succeeded": worker_show(DISPATCH, status="completed", state="succeeded", residual=[]),
            "failed but worker succeeded": worker_show(DISPATCH, status="failed", state="succeeded", residual=[]),
            "unknown pair": worker_show(DISPATCH, status="failed", state="mystery", residual=[]),
            "live": worker_show(DISPATCH, status="dispatched", state="ready", residual=[]),
            "residual objects": worker_show(DISPATCH, status="failed", state="failed", residual=[{"id": "x"}]),
        }
        for name, body in cases.items():
            with self.subTest(case=name):
                outcome, runner = self._retry(body)
                self.assertEqual(outcome.outcome, "refused")
                self.assertNotIn("worker-start", runner.ops())

    def test_residual_must_be_a_real_empty_list_not_null_missing_or_object(self):
        for bad in [None, {}, {"count": 0}, "none", 0]:
            with self.subTest(residual=bad):
                body = worker_show(DISPATCH, status="failed", state="failed")
                body["result"]["worker"]["residualResources"] = bad
                transport_, _ = transport({"worker-show": body})
                with self.assertRaises(AdapterError):
                    transport_.show_dispatch(DISPATCH, RUN, TASK)
        body = worker_show(DISPATCH, status="failed", state="failed")
        del body["result"]["worker"]["residualResources"]
        transport_, _ = transport({"worker-show": body})
        with self.assertRaises(AdapterError):
            transport_.show_dispatch(DISPATCH, RUN, TASK)

    def test_missing_null_or_empty_lifecycle_fields_fail_closed(self):
        for key, value in [("dispatch.status", None), ("dispatch.status", ""), ("state", None), ("state", ""),
                           ("state", 7)]:
            with self.subTest(field=key, value=value):
                body = self._prior_body(**{key: value})
                transport_, _ = transport({"worker-show": body})
                with self.assertRaises(AdapterError):
                    transport_.show_dispatch(DISPATCH, RUN, TASK)
        body = worker_show(DISPATCH)
        del body["result"]["worker"]["state"]
        transport_, _ = transport({"worker-show": body})
        with self.assertRaises(AdapterError):
            transport_.show_dispatch(DISPATCH, RUN, TASK)

    def test_prior_identity_must_bind_to_the_requested_dispatch_and_task(self):
        body = worker_show(DISPATCH_OTHER, status="failed", state="failed", residual=[])
        transport_, _ = transport({"worker-show": body})
        with self.assertRaises(AdapterError):
            transport_.show_dispatch(DISPATCH, RUN, TASK)
        body = worker_show(DISPATCH, task_id=OTHER_TASK, status="failed", state="failed", residual=[])
        transport_, _ = transport({"worker-show": body})
        with self.assertRaises(AdapterError):
            transport_.show_dispatch(DISPATCH, RUN, TASK)

    def test_store_claim_is_required_and_well_formed_before_any_call(self):
        transport_, runner = retry_transport(DISPATCH, {DISPATCH: worker_show(DISPATCH, residual=[])})
        with self.assertRaises(AdapterError):
            transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), retry_of=DISPATCH)
        with self.assertRaises(AdapterError):
            transport_.start_task_worker(RUN, TASK, CODEX, Placement.existing(WS), retry_of=DISPATCH,
                                         store_claim_id="bad claim!")
        self.assertEqual(runner.calls, [])

    def test_reconcile_never_offers_a_retry_candidate_for_an_unknown_lifecycle(self):
        transport_, _ = transport(ready_responses({"dispatch-show": task_show(DISPATCH),
                                                   "worker-show": worker_show(DISPATCH, status="failed",
                                                                              state="mystery", residual=[])}))
        result = transport_.reconcile_task(RUN, TASK)
        self.assertIsNone(result.retry_candidate)
        self.assertFalse(result.quiescent)


def failure_response(report=None, *, lifecycle=("failed", "failed"), residual=None, assignee=ASSIGNEE,
                     dispatch_id=DISPATCH):
    """worker-show for a settled failed dispatch whose dispatch.lastFailure is a JSON string."""
    response = worker_show(dispatch_id, TASK, status=lifecycle[0], state=lifecycle[1], residual=residual)
    dispatch = response["result"]["dispatch"]
    dispatch["task_id"], dispatch["run_id"] = TASK, RUN
    dispatch["assigneeHandle"] = assignee
    payload = REPORT if report is None else report
    dispatch["lastFailure"] = payload if isinstance(payload, str) else json.dumps(payload)
    return response


class CoordinatorInboxTests(unittest.TestCase):
    def test_inbox_uses_exact_terminal_run_argv_without_from(self):
        row = {"id": "msg_1", "type": "worker_done"}
        transport_, runner = transport({"inbox": {"ok": True, "result": {"messages": [row], "count": 1}}})
        inbox = transport_.read_coordinator_inbox(RUN, 5)
        self.assertEqual(runner.args_of("inbox"), [["--terminal", f"run:{RUN}", "--limit", "5", "--full"]])
        self.assertNotIn("--from", runner.argv_of("inbox")[0])
        self.assertFalse(inbox.truncated)

    def test_rows_are_the_authentic_objects_and_a_short_page_is_not_truncated(self):
        rows = [{"id": "msg_1", "subject": "a"}, {"id": "msg_2", "subject": "b"}]
        transport_, _ = transport({"inbox": {"ok": True, "result": {"messages": rows, "count": 2}}})
        inbox = transport_.read_coordinator_inbox(RUN, 5)
        # The fake runner round-trips through JSON, so rows are compared by value, unaltered and in order.
        self.assertEqual(inbox.rows, tuple(rows))
        self.assertFalse(inbox.truncated)

    def test_full_page_is_marked_truncated_not_treated_as_whole_run(self):
        rows = [{"id": f"msg_{i}"} for i in range(3)]
        transport_, _ = transport({"inbox": {"ok": True, "result": {"messages": rows, "count": 3}}})
        inbox = transport_.read_coordinator_inbox(RUN, 3)
        self.assertTrue(inbox.truncated)
        self.assertEqual(len(inbox.rows), 3)

    def test_empty_page_reports_no_rows_without_claiming_absence(self):
        transport_, _ = transport({"inbox": {"ok": True, "result": {"messages": [], "count": 0}}})
        inbox = transport_.read_coordinator_inbox(RUN, 5)
        self.assertEqual(inbox.rows, ())
        self.assertFalse(inbox.truncated)

    def test_malformed_inbox_and_bad_limits_fail_closed(self):
        cases = [
            {"messages": [{"id": "m"}], "count": 9},
            {"messages": [{"id": "m"}]},
            {"messages": "m", "count": 1},
            {"messages": [{"id": "a"}, {"id": "b"}, {"id": "c"}], "count": 3},
            {"messages": ["not-an-object"], "count": 1},
        ]
        for result in cases:
            with self.subTest(result=result):
                transport_, _ = transport({"inbox": {"ok": True, "result": result}})
                with self.assertRaises(AdapterError):
                    transport_.read_coordinator_inbox(RUN, 2)
        transport_, runner = transport()
        for bad in [0, 101, True, "5"]:
            with self.subTest(limit=bad), self.assertRaises(AdapterError):
                transport_.read_coordinator_inbox(RUN, bad)
        with self.assertRaises(AdapterError):
            transport_.read_coordinator_inbox("run_bad;rm", 5)
        self.assertEqual(runner.calls, [])


class RetainedWorkerFailureTests(unittest.TestCase):
    def read(self, response):
        transport_, runner = transport({"worker-show": response})
        return transport_.read_retained_worker_failure(RUN, TASK, DISPATCH), runner

    def test_positive_retained_failure_binds_only_present_facts(self):
        found, runner = self.read(failure_response())
        self.assertEqual(found, adapter.RetainedWorkerFailure(
            RUN, TASK, DISPATCH, REPORT_MESSAGE, ASSIGNEE, "C:/reports/failed.md", REPORT_AT))
        self.assertEqual(runner.args_of("worker-show"), [["--dispatch", DISPATCH, "--full"]])
        self.assertNotIn("--from", runner.argv_of("worker-show")[0])

    def test_null_report_path_is_kept_as_absent(self):
        found, _ = self.read(failure_response({**REPORT, "reportPath": None}))
        self.assertIsNone(found.report_path)

    def test_absent_last_failure_is_none_and_authorizes_nothing(self):
        for mutate in (lambda d: d.update(lastFailure=None), lambda d: d.pop("lastFailure")):
            response = failure_response()
            mutate(response["result"]["dispatch"])
            found, _ = self.read(response)
            self.assertIsNone(found)

    def test_malformed_or_contradictory_records_fail_closed(self):
        dropped = {k: v for k, v in REPORT.items() if k != "reportPath"}
        cases = {
            "not json": failure_response("{not json"),
            "json list": failure_response("[]"),
            "duplicate key": failure_response('{"outcome":"failed","outcome":"failed"}'),
            "unknown key": failure_response({**REPORT, "sender": "x"}),
            "missing key": failure_response(dropped),
            "not a worker report": failure_response({**REPORT, "provenance": "orchestrator"}),
            "succeeded outcome": failure_response({**REPORT, "outcome": "succeeded"}),
            "malformed message id": failure_response({**REPORT, "messageId": "bad id!"}),
            "empty reporter": failure_response({**REPORT, "reportedBy": ""}),
            "reporter not assignee": failure_response(assignee="orca_session_id:other"),
            "assignee missing": failure_response(assignee=None),
            "files not a list": failure_response({**REPORT, "filesModified": "x.py"}),
            "files not strings": failure_response({**REPORT, "filesModified": [1]}),
            "empty report path": failure_response({**REPORT, "reportPath": ""}),
            "control char in path": failure_response({**REPORT, "reportPath": "C:/a\nb"}),
            "bad completedAt": failure_response({**REPORT, "completedAt": "yesterday"}),
            "body not text": failure_response({**REPORT, "body": 5}),
            "last failure a number": failure_response(5),
        }
        for name, response in cases.items():
            with self.subTest(case=name), self.assertRaises(AdapterError):
                self.read(response)

    def test_lifecycle_and_identity_contradictions_fail_closed(self):
        residual_object = failure_response()
        residual_object["result"]["worker"]["residualResources"] = {"kind": "worktree"}
        residual_list = failure_response(residual=[{"kind": "worktree"}])
        residual_null = failure_response()
        residual_null["result"]["worker"]["residualResources"] = None
        wrong_run = failure_response()
        wrong_run["result"]["dispatch"]["runId"] = "run_other123456"
        wrong_snake = failure_response()
        wrong_snake["result"]["dispatch"]["task_id"] = OTHER_TASK
        wrong_dispatch = failure_response()
        wrong_dispatch["result"]["dispatch"]["id"] = DISPATCH_OTHER
        cases = {
            "completed lifecycle": failure_response(lifecycle=("completed", "succeeded")),
            "unknown worker state": failure_response(lifecycle=("failed", "mystery")),
            "still dispatched": failure_response(lifecycle=("dispatched", "ready")),
            "residual objects": residual_object,
            "residual non-empty list": residual_list,
            "residual null": residual_null,
            "run mismatch": wrong_run,
            "snake task disagrees": wrong_snake,
            "dispatch mismatch": wrong_dispatch,
        }
        for name, response in cases.items():
            with self.subTest(case=name), self.assertRaises(AdapterError):
                self.read(response)

    def test_identity_is_refused_before_any_call_when_inputs_are_malformed(self):
        transport_, runner = transport()
        for args in [("run_bad;rm", TASK, DISPATCH), (RUN, "task_x", DISPATCH), (RUN, TASK, "ctx;x")]:
            with self.subTest(args=args), self.assertRaises(AdapterError):
                transport_.read_retained_worker_failure(*args)
        self.assertEqual(runner.calls, [])


class FromFlagScopeTests(unittest.TestCase):
    def test_verbs_orca_rejects_with_from_are_sent_without_it(self):
        transport_, runner = transport({
            "request-show": {"ok": True, "result": {"status": "pending"}},
            "inbox": {"ok": True, "result": {"messages": [], "count": 0}},
            "worker-show": failure_response(),
        })
        transport_.request_show("req-abcdefgh01")
        transport_.read_coordinator_inbox(RUN, 2)
        transport_.read_retained_worker_failure(RUN, TASK, DISPATCH)
        for op in ("request-show", "inbox", "worker-show"):
            with self.subTest(op=op):
                self.assertNotIn("--from", runner.argv_of(op)[0])
                self.assertEqual(runner.argv_of(op)[0][-3:], NO_FROM_TAIL[-3:])

    def test_verbs_orca_accepts_keep_from(self):
        transport_, runner = transport(ready_responses())
        transport_.list_tasks(RUN)
        self.assertIn("--from", runner.argv_of("task-list")[0])


def raw_row(task_id=OTHER_TASK, spec=CANONICAL_SPEC, status="ready", title="Remediate deps", **scope):
    """A task-list row with exactly the given scope keys (none, run_id, runId or both)."""
    row = {"id": task_id, "status": status, "spec": spec, "task_title": title}
    row.update(scope)
    return row


def raw_list(rows, *, result_run=RUN, drop_result_run=False):
    body = task_list(list(rows))
    if drop_result_run:
        del body["result"]["runId"]
    else:
        body["result"]["runId"] = result_run
    return body


class ScopedCreateTests(unittest.TestCase):
    def create(self, transport_):
        return transport_.create_remediation_task(RUN, title="Remediate deps", spec=CANONICAL_SPEC,
                                                  marker=CANONICAL)

    def responses(self, readback_body):
        return ready_responses({"task-list": [task_list([]), readback_body],
                                "task-create": create_receipt()})

    def assert_no_registration(self, outcome, expected):
        self.assertEqual(outcome.outcome, expected)
        self.assertIsNone(outcome.registration)
        self.assertIsNone(outcome.task_id)

    def test_normal_observed_shape_is_created_with_both_scope_keys(self):
        transport_, _ = transport(self.responses(raw_list([raw_row(run_id=RUN, runId=RUN)])))
        outcome = self.create(transport_)
        self.assertEqual((outcome.outcome, outcome.registration.run_id), ("created", RUN))

    def test_legitimate_single_alias_matching_the_run_is_accepted(self):
        transport_, _ = transport(self.responses(raw_list([raw_row(runId=RUN)])))
        self.assertEqual(self.create(transport_).outcome, "created")
        transport_, _ = transport(self.responses(raw_list([raw_row(run_id=RUN)])))
        self.assertEqual(self.create(transport_).outcome, "created")

    def test_reproduced_created_with_missing_task_row_run_is_not_accepted(self):
        transport_, _ = transport(self.responses(raw_list([raw_row()])))
        self.assert_no_registration(self.create(transport_), "unknown")

    def test_reproduced_matching_run_id_with_contradictory_runid_is_a_conflict(self):
        transport_, _ = transport(self.responses(raw_list([raw_row(run_id=RUN, runId=OTHER_RUN)])))
        self.assert_no_registration(self.create(transport_), "conflict")

    def test_foreign_row_scope_is_a_conflict_and_never_accepted(self):
        transport_, _ = transport(self.responses(raw_list([raw_row(run_id=OTHER_RUN)])))
        self.assert_no_registration(self.create(transport_), "conflict")

    def test_result_without_an_explicit_run_is_not_accepted(self):
        transport_, _ = transport(self.responses(raw_list([raw_row(run_id=RUN)], drop_result_run=True)))
        self.assert_no_registration(self.create(transport_), "unknown")

    def test_foreign_result_run_is_not_accepted(self):
        transport_, _ = transport(self.responses(raw_list([raw_row(run_id=RUN)], result_run=OTHER_RUN)))
        self.assert_no_registration(self.create(transport_), "unknown")

    def test_fingerprint_binds_request_task_identity_and_spec_hash(self):
        transport_, _ = transport(self.responses(raw_list([raw_row(run_id=RUN)])))
        outcome = self.create(transport_)
        reg = outcome.registration
        self.assertEqual(reg.spec_sha256, hashlib.sha256(CANONICAL_SPEC.encode("utf-8")).hexdigest())
        self.assertEqual(reg.request_fingerprint, adapter.request_fingerprint(
            RUN, "Remediate deps", CANONICAL_SPEC, CANONICAL, None, OTHER_TASK))
        self.assertNotEqual(reg.request_fingerprint, adapter.request_fingerprint(
            RUN, "Remediate deps", CANONICAL_SPEC, CANONICAL, None, OTHER_READBACK))
        self.assertNotEqual(reg.request_fingerprint, adapter.request_fingerprint(
            RUN, "Remediate deps", CANONICAL_SPEC, CANONICAL, "req-abcdefgh01", OTHER_TASK))

    def test_absent_or_null_task_title_is_not_accepted(self):
        for name, row in {
            "absent title": {"id": OTHER_TASK, "status": "ready", "spec": CANONICAL_SPEC, "run_id": RUN},
            "null title": raw_row(run_id=RUN, task_title=None),
        }.items():
            with self.subTest(case=name):
                transport_, _ = transport(self.responses(raw_list([row])))
                self.assert_no_registration(self.create(transport_), "unknown")

    def test_null_result_run_or_null_alias_is_never_accepted(self):
        body = raw_list([raw_row(run_id=RUN)])
        body["result"]["runId"] = None
        transport_, _ = transport(self.responses(body))
        self.assert_no_registration(self.create(transport_), "unknown")
        transport_, _ = transport(self.responses(raw_list([raw_row(run_id=None, runId=RUN)])))
        self.assert_no_registration(self.create(transport_), "conflict")

    def test_one_bounded_read_accepts_more_than_one_hundred_real_rows(self):
        others = [raw_row(f"task_{i:012d}", spec=f"other {i}", run_id=RUN, runId=RUN, task_title="x")
                  for i in range(102)]
        transport_, runner = transport({"task-list": [raw_list(others), raw_list(others + [raw_row(run_id=RUN, runId=RUN)])],
                                        "task-create": create_receipt()})
        outcome = self.create(transport_)
        self.assertEqual(outcome.outcome, "created")
        self.assertEqual(runner.ops().count("task-list"), 2)

    def test_approved_spec_hash_mismatch_is_a_conflict(self):
        transport_, _ = transport(self.responses(raw_list([raw_row(run_id=RUN, spec=CANONICAL_SPEC + " x")])))
        self.assert_no_registration(self.create(transport_), "conflict")


class LostReceiptRecoveryTests(unittest.TestCase):
    def recover(self, body, replay=None):
        transport_, runner = transport({"task-list": body})
        outcome = transport_.recover_remediation_task(RUN, title="Remediate deps", spec=CANONICAL_SPEC,
                                                      marker=CANONICAL, replay_request_id=replay)
        return outcome, runner

    def test_lost_receipt_recovers_the_exact_task_from_readback(self):
        outcome, runner = self.recover(raw_list([raw_row(run_id=RUN, runId=RUN)]), replay="req-abcdefgh01")
        self.assertEqual((outcome.outcome, outcome.task_id), ("recovered", OTHER_TASK))
        self.assertEqual(outcome.registration.task_id, OTHER_TASK)
        self.assertEqual(outcome.registration.request_fingerprint, adapter.request_fingerprint(
            RUN, "Remediate deps", CANONICAL_SPEC, CANONICAL, "req-abcdefgh01", OTHER_TASK))
        self.assertEqual(runner.ops(), ["task-list"])

    def test_absent_marker_authorizes_nothing_and_registers_nothing(self):
        outcome, _ = self.recover(raw_list([]))
        self.assertEqual(outcome.outcome, "absent")
        self.assertIsNone(outcome.registration)

    def test_same_marker_duplicate_in_readback_is_a_conflict(self):
        outcome, _ = self.recover(raw_list([raw_row(OTHER_TASK, run_id=RUN), raw_row(OTHER_READBACK, run_id=RUN)]))
        self.assertEqual(outcome.outcome, "conflict")
        self.assertIsNone(outcome.registration)

    def test_recovery_refuses_unscoped_or_foreign_rows(self):
        for name, body in {
            "missing row scope": raw_list([raw_row()]),
            "foreign row scope": raw_list([raw_row(run_id=OTHER_RUN)]),
            "missing result scope": raw_list([raw_row(run_id=RUN)], drop_result_run=True),
        }.items():
            with self.subTest(case=name):
                outcome, _ = self.recover(body)
                self.assertIsNone(outcome.registration)
                self.assertIn(outcome.outcome, {"unknown", "conflict"})

    def test_unavailable_readback_is_unknown_and_registers_nothing(self):
        transport_, _ = transport({"task-list": {"ok": False, "error": {"code": "runtime_unavailable"}}})
        outcome = transport_.recover_remediation_task(RUN, title="Remediate deps", spec=CANONICAL_SPEC,
                                                      marker=CANONICAL)
        self.assertEqual(outcome.outcome, "unknown")
        self.assertIsNone(outcome.registration)

    def test_empty_result_without_explicit_run_is_never_absent(self):
        outcome, _ = self.recover(raw_list([], drop_result_run=True))
        self.assertEqual(outcome.outcome, "unknown")
        self.assertIsNone(outcome.registration)
        self.assertFalse(outcome.authorizes_resend)

    def test_unrelated_rows_with_missing_scope_make_absence_unsupported(self):
        outcome, _ = self.recover(raw_list([raw_row(OTHER_READBACK, spec="unrelated task")]))
        self.assertEqual(outcome.outcome, "unknown")
        self.assertIsNone(outcome.registration)
        self.assertFalse(outcome.authorizes_resend)

    def test_unrelated_rows_with_foreign_or_contradictory_scope_are_a_conflict(self):
        for name, row in {
            "foreign": raw_row(OTHER_READBACK, spec="unrelated task", run_id=OTHER_RUN),
            "contradictory aliases": raw_row(OTHER_READBACK, spec="unrelated task", run_id=RUN, runId=OTHER_RUN),
            "null alias": raw_row(OTHER_READBACK, spec="unrelated task", run_id=None, runId=RUN),
        }.items():
            with self.subTest(case=name):
                outcome, _ = self.recover(raw_list([row]))
                self.assertEqual(outcome.outcome, "conflict")
                self.assertIsNone(outcome.registration)
                self.assertFalse(outcome.authorizes_resend)

    def test_true_exact_absence_is_reported_but_never_authorizes_a_resend(self):
        outcome, runner = self.recover(raw_list([raw_row(OTHER_READBACK, spec="unrelated task", run_id=RUN, runId=RUN)]))
        self.assertEqual(outcome.outcome, "absent")
        self.assertIsNone(outcome.registration)
        self.assertIsNone(outcome.task_id)
        self.assertFalse(outcome.authorizes_resend)
        self.assertEqual(runner.ops(), ["task-list"])
        empty, _ = self.recover(raw_list([]))
        self.assertEqual(empty.outcome, "absent")
        self.assertFalse(empty.authorizes_resend)

    def test_recovery_rejects_malformed_inputs_before_any_read(self):
        transport_, runner = transport()
        with self.assertRaises(AdapterError):
            transport_.recover_remediation_task(RUN, title="Remediate deps", spec=CANONICAL_SPEC, marker="bad")
        self.assertEqual(runner.calls, [])


class ModuleContractTests(unittest.TestCase):
    def test_module_has_no_shell_true_no_check_verb_and_no_cli_entry(self):
        source = Path(adapter.__file__).read_text(encoding="utf-8")
        self.assertNotIn("shell=True", source)
        self.assertNotIn('"check"', source)
        self.assertNotIn("__main__", source)
        self.assertNotIn("argparse", source)


if __name__ == "__main__":
    unittest.main()
