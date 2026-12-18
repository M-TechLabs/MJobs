"""Strict, side-effect-free tests for the first-party admission config boundary."""

import copy
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tools.verification import dependency_admission_orca as orca_adapter
from tools.verification import dependency_admission_controller as controller
from tools.verification import dependency_admission_runtime as runtime_module
from tools.verification import project_ready_queue as queue_module
from tools.verification.dependency_admission_runtime import (
    RuntimeConfigError,
    _RegisteredWorktreeIndex,
    _registered_worktree_roots,
    _config_fingerprint,
    _read_local_evidence,
    _strict_json,
    _validate_config,
    _verify_pinned_git_object,
    _worktree_paths_from_metadata,
    _workspace_root_from_metadata,
)


def config():
    return {
        "schema_version": 1,
        "project": "MulattoTech/MJobs",
        "repo_id": "id:repo_mjobs_123456",
        "run_id": "run_123456",
        "item_number": 59,
        "campaign_id": "campaign-1639",
        "coordinator_handle": "coordinator-123",
        "registrations": [{
            "issue_number": 1639,
            "task_id": "task_123456",
            "actor_id": "actor_123456",
            "sender_handle": "worker-123",
            "retry_limit": 2,
            "placement": {"kind": "existing", "workspace_id": "id:workspace-123"},
            "launch_settings": {"profile": "codex-gpt-6-luna-medium", "timeout_ms": 120000},
            "contract": {"pins": [{
                "id": "graph-source",
                "kind": "artifact",
                "producer_task_id": "task_234567",
                "producer_actor_id": "actor_234567",
                "content_sha256": "a" * 64,
                "depends_on": [],
            }]},
        }],
        "approved_verifiers": [{
            "pin_id": "graph-source",
            "task_id": "task_345678",
            "dispatch_id": "ctx_345678",
            "actor_id": "actor_345678",
            "run_id": "run_123456",
            "workspace_id": "id:workspace-verify",
        }],
        "evidence_sources": [{
            "pin_id": "graph-source",
            "kind": "artifact",
            "producer_task_id": "task_234567",
            "producer_dispatch_id": "ctx_234567",
            "workspace_id": "id:workspace-123",
            "verifier_id": "task_345678",
            "verifier_report_path": "reports/evidence-proof.json",
            "relative_path": "evidence/graph.json",
            "content_sha256": "a" * 64,
            "proof_type": "artifact_sha256",
        }],
        "remediation_rules": [{
            "blocker_class": "temporary_missing_evidence",
            "dependency_id": "graph-source",
            "target_issue_number": 1639,
            "target_task_id": "task_123456",
            "retry_limit": 1,
        }],
        "gate_policy": {
            "operator_hold": True,
            "native_hold": False,
            "host_hold": False,
            "policy_hold": False,
        },
    }


def ordinary_local_config():
    cfg = config()
    cfg["registrations"][0]["execution_class"] = "ordinary_local"
    cfg["gate_policy"] = {
        "operator_hold": False, "native_hold": False,
        "host_hold": False, "policy_hold": False,
    }
    return cfg


def approved_plan_config():
    cfg = config()
    cfg["approved_remediation_plans"] = [{
        "plan_id": "plan-graph-v1",
        "target_issue_number": 1640,
        "prerequisite_contract_fingerprint": "b" * 64,
        "approval_ref": "operator-registration:approval-1639-1640",
        "spec": "Implement the approved graph prerequisite with deterministic local evidence.",
        "registration": {
            "actor_id": "actor_456789",
            "placement": {"kind": "existing", "workspace_id": "id:workspace-remediation"},
            "launch_settings": {"profile": "codex-gpt-6-luna-medium", "timeout_ms": 120000},
            "contract": {"pins": []},
            "retry_limit": 1,
            "execution_class": "ordinary_local",
        },
    }]
    cfg["remediation_rules"] = [{
        "blocker_class": "temporary_missing_evidence",
        "dependency_id": "graph-source",
        "target_issue_number": 1640,
        "approved_plan_id": "plan-graph-v1",
        "retry_limit": 1,
    }]
    return cfg


class FakeOrcaRunner:
    def __init__(self, *, legacy=True, tasks=()):
        self.calls = []
        self.legacy = legacy
        self.tasks = list(tasks)

    def __call__(self, argv, *, input_bytes, timeout, env):
        self.calls.append((list(argv), input_bytes))
        assert argv[2] == "task-list"
        payload = {"ok": True, "result": {
            "runId": "run_123456", "legacyReadOnly": self.legacy,
            "tasks": self.tasks, "count": len(self.tasks),
        }}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload).encode("utf-8"), stderr=b"")


class EvidenceOrcaRunner:
    def __init__(self, *, run_id, tasks, dispatches, messages, create_row_mutation=None):
        self.run_id = run_id
        self.tasks = tasks
        self.dispatches = dispatches
        self.messages = messages
        self.create_row_mutation = create_row_mutation
        self.calls = []

    def __call__(self, argv, *, input_bytes, timeout, env):
        self.calls.append(list(argv))
        operation = argv[2]
        if operation == "task-list":
            result = {"runId": self.run_id, "legacyReadOnly": False,
                      "tasks": self.tasks, "count": len(self.tasks)}
        elif operation == "dispatch-show":
            task = argv[argv.index("--task") + 1]
            dispatch = self.dispatches.get(task)
            result = {"dispatch": ({
                "id": dispatch["id"], "run_id": self.run_id, "task_id": task,
                "status": dispatch.get("status", "completed"),
                "retry_of_dispatch_id": dispatch.get("retry_of_dispatch_id"),
            } if dispatch else None)}
        elif operation == "worker-show":
            dispatch_id = argv[argv.index("--dispatch") + 1]
            dispatch = next(value for value in self.dispatches.values() if value["id"] == dispatch_id)
            result = {
                "dispatch": {"id": dispatch_id, "runId": self.run_id,
                             "taskId": dispatch["task_id"],
                             "status": dispatch.get("status", "completed"),
                             "retryOfDispatchId": dispatch.get("retry_of_dispatch_id"),
                             "createdAt": "2026-12-16T06:00:00Z",
                             **({"assigneeHandle": dispatch["assignee_handle"]}
                                if dispatch.get("assignee_handle") is not None else {}),
                             **({"lastFailure": dispatch["last_failure"]}
                                if dispatch.get("last_failure") is not None else {})},
                "worker": {"dispatchId": dispatch_id,
                           "state": dispatch.get("worker_state", "succeeded"),
                           "worktreeId": dispatch["workspace"], "residualResources": [],
                           "startOptions": {}},
            }
        elif operation == "inbox":
            result = {"messages": self.messages, "count": len(self.messages)}
        elif operation == "worker-list":
            result = {"scope": {"source": "flag", "run": self.run_id},
                      "page": {"limit": 100, "total": 0, "hasMore": False, "nextCursor": None},
                      "workers": [], "counts": {}}
        elif operation == "worker-start":
            task_id = argv[argv.index("--task") + 1]
            dispatch_id = "ctx_987654"
            workspace = "workspace-remediation"
            self.dispatches[task_id] = {
                "id": dispatch_id, "task_id": task_id, "workspace": workspace,
                "assignee_handle": "worker-materialized", "status": "dispatched",
                "worker_state": "ready",
            }
            next(row for row in self.tasks if row["id"] == task_id)["status"] = "dispatched"
            result = {"dispatchId": dispatch_id, "taskId": task_id,
                      "runId": self.run_id, "state": "ready",
                      "effects": [{"kind": "worktree", "id": workspace}]}
        elif operation == "task-create":
            title = argv[argv.index("--task-title") + 1]
            spec = input_bytes.decode("utf-8")
            task = {"id": "task_987654", "run_id": self.run_id,
                    "status": "ready", "spec": spec, "task_title": title}
            if self.create_row_mutation is not None:
                self.create_row_mutation(task)
            self.tasks.append(task)
            result = {"task": {"id": task["id"]}}
        else:
            raise AssertionError(f"unexpected Orca operation: {operation}")
        body = {"ok": True, "result": result}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(body).encode("utf-8"), stderr=b"")


class LaunchOrcaRunner:
    def __init__(self, *, run_id="run_123456", task_id="task_123456", workspace="workspace-123"):
        self.run_id = run_id
        self.task_id = task_id
        self.workspace = workspace
        self.started = False
        self.calls = []

    def __call__(self, argv, *, input_bytes, timeout, env):
        self.calls.append(list(argv))
        operation = argv[2]
        if operation == "task-list":
            result = {"runId": self.run_id, "legacyReadOnly": False,
                      "tasks": [{"id": self.task_id, "run_id": self.run_id,
                                 "status": "ready", "spec": "registered fixture"}], "count": 1}
        elif operation == "dispatch-show":
            result = {"dispatch": ({"id": "ctx_765432", "run_id": self.run_id,
                                    "task_id": self.task_id, "status": "dispatched",
                                    "retry_of_dispatch_id": None} if self.started else None)}
        elif operation == "worker-list":
            result = {"scope": {"source": "flag", "run": self.run_id},
                      "page": {"limit": 100, "total": 0, "hasMore": False, "nextCursor": None},
                      "workers": [], "counts": {}}
        elif operation == "worker-start":
            self.started = True
            result = {"dispatchId": "ctx_765432", "taskId": self.task_id,
                      "runId": self.run_id, "state": "ready",
                      "effects": [{"kind": "worktree", "id": self.workspace}]}
        elif operation == "worker-show":
            dispatch_id = argv[argv.index("--dispatch") + 1]
            result = {
                "dispatch": {"id": dispatch_id, "runId": self.run_id,
                             "taskId": self.task_id, "status": "dispatched",
                             "retryOfDispatchId": None, "createdAt": "2026-12-16T06:00:00Z",
                             "assigneeHandle": "worker-123"},
                "worker": {"dispatchId": dispatch_id, "state": "ready",
                           "worktreeId": self.workspace, "residualResources": [], "startOptions": {}},
            }
        else:
            raise AssertionError(f"unexpected Orca operation: {operation}")
        body = {"ok": True, "result": result}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(body).encode("utf-8"), stderr=b"")


class RetryOrcaRunner:
    def __init__(self, *, run_id="run_123456", task_id="task_123456", last_failure=None):
        self.run_id = run_id
        self.task_id = task_id
        self.last_failure = last_failure
        self.started = False
        self.calls = []

    def __call__(self, argv, *, input_bytes, timeout, env):
        self.calls.append(list(argv))
        operation = argv[2]
        if operation == "task-list":
            result = {"runId": self.run_id, "legacyReadOnly": False,
                      "tasks": [{"id": self.task_id, "run_id": self.run_id,
                                 "status": "failed", "dispatchId": None,
                                 "spec": "registered fixture"}], "count": 1}
        elif operation == "dispatch-show":
            result = {"dispatch": {
                "id": "ctx_876543" if self.started else "ctx_765432",
                "run_id": self.run_id, "task_id": self.task_id,
                "status": "dispatched" if self.started else "failed",
                "retry_of_dispatch_id": "ctx_765432" if self.started else None,
            }}
        elif operation == "worker-list":
            result = {"scope": {"source": "flag", "run": self.run_id},
                      "page": {"limit": 100, "total": 0, "hasMore": False, "nextCursor": None},
                      "workers": [], "counts": {}}
        elif operation == "worker-show":
            dispatch_id = argv[argv.index("--dispatch") + 1]
            is_retry = dispatch_id == "ctx_876543"
            result = {
                "dispatch": {"id": dispatch_id, "runId": self.run_id,
                             "taskId": self.task_id,
                             "status": "dispatched" if is_retry else "failed",
                             "retryOfDispatchId": "ctx_765432" if is_retry else None,
                             "createdAt": "2026-12-16T06:00:00Z",
                             **({"assigneeHandle": "worker-123", "lastFailure": self.last_failure}
                                if not is_retry and self.last_failure is not None else {})},
                "worker": {"dispatchId": dispatch_id,
                           "state": "ready" if is_retry else ("failed" if self.last_failure else "stopped"),
                           "worktreeId": "workspace-123", "residualResources": [],
                           "startOptions": {}},
            }
        elif operation == "worker-start":
            self.started = True
            assert argv[argv.index("--retry-of") + 1] == "ctx_765432"
            result = {"dispatchId": "ctx_876543", "taskId": self.task_id,
                      "runId": self.run_id, "state": "ready",
                      "effects": [{"kind": "worktree", "id": "workspace-123"}]}
        elif operation == "inbox":
            result = {"messages": [], "count": 0}
        else:
            raise AssertionError(f"unexpected Orca operation: {operation}")
        body = {"ok": True, "result": result}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(body).encode("utf-8"), stderr=b"")


def init_mjobs_repo(path: Path):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin",
                    "https://github.com/MulattoTech/MJobs.git"], check=True, capture_output=True)
    (path / "README.md").write_text("fixture\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True)
    env = dict(os.environ, GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
               GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")
    subprocess.run(["git", "-C", str(path), "-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-m", "fixture"],
                   check=True, capture_output=True, env=env)


def attach_coordinator_mailbox(runtime, messages):
    snapshot = orca_adapter.CoordinatorInbox(
        tuple(messages[:runtime_module.MAX_COORDINATOR_INBOX_ROWS]),
        len(messages) >= runtime_module.MAX_COORDINATOR_INBOX_ROWS,
    )
    def read_coordinator_inbox(run_id, limit):
        assert run_id == runtime.run_id
        assert limit == runtime_module.MAX_COORDINATOR_INBOX_ROWS
        return snapshot
    runtime.transport.read_coordinator_inbox = read_coordinator_inbox


def worker_done_message(*, task_id="task_123456", dispatch_id="ctx_765432",
                        message_id="msg_123456789abc", sender="worker-123", outcome="succeeded"):
    return {
        "id": message_id, "run_id": "run_123456", "sequence": 7,
        "type": "worker_done", "from_handle": sender, "to_handle": "run:run_123456",
        "payload": json.dumps({"taskId": task_id, "dispatchId": dispatch_id,
                               "outcome": outcome,
                               "workerSettings": {"profile": "codex-gpt-6-luna-medium"},
                               "filesModified": ["evidence/result.json"]}),
    }


def test_v1_config_is_valid_and_fingerprint_is_canonical():
    original = config()
    validated = _validate_config(original)
    reordered = dict(reversed(list(original.items())))
    assert validated == original
    assert _config_fingerprint(validated) == _config_fingerprint(reordered)
    assert len(_config_fingerprint(validated)) == 64


def test_optional_approved_remediation_plan_is_strict_immutable_v1_config():
    original = approved_plan_config()
    original_spec = original["approved_remediation_plans"][0]["spec"]
    validated = _validate_config(original)
    plan = validated["approved_remediation_plans"][0]
    assert plan["spec"] == original_spec
    assert original["approved_remediation_plans"][0]["spec"] == original_spec
    assert plan["registration"]["execution_class"] == "ordinary_local"
    assert validated["remediation_rules"][0]["approved_plan_id"] == "plan-graph-v1"
    assert len(_config_fingerprint(validated)) == 64

    original["approved_remediation_plans"][0]["spec"] = original_spec + "\r\nFollow the fixed evidence contract."
    normalized = _validate_config(original)
    assert normalized["approved_remediation_plans"][0]["spec"].endswith("\nFollow the fixed evidence contract.")
    assert "\r\n" in original["approved_remediation_plans"][0]["spec"]

    first_fingerprint = runtime_module._approved_plan_spec_fingerprint(validated, plan)
    assert first_fingerprint == runtime_module._approved_plan_spec_fingerprint(validated, plan)
    changed_plan = copy.deepcopy(plan)
    changed_plan["spec"] += " Use the fixed proof path."
    assert first_fingerprint != runtime_module._approved_plan_spec_fingerprint(validated, changed_plan)
    changed_plan = copy.deepcopy(plan)
    changed_plan["registration"]["launch_settings"]["timeout_ms"] += 1
    assert first_fingerprint != runtime_module._approved_plan_spec_fingerprint(validated, changed_plan)
    changed_plan = copy.deepcopy(plan)
    changed_plan["registration"]["placement"]["workspace_id"] = "id:other-workspace"
    assert first_fingerprint != runtime_module._approved_plan_spec_fingerprint(validated, changed_plan)


@pytest.mark.parametrize("mutate,match", [
    (lambda cfg: cfg["approved_remediation_plans"][0].update(extra="untrusted"), "unknown"),
    (lambda cfg: cfg["approved_remediation_plans"][0]["registration"].update(task_id="task_999999"), "unknown"),
    (lambda cfg: cfg["approved_remediation_plans"][0]["registration"].update(sender_handle="worker-x"), "unknown"),
    (lambda cfg: cfg["approved_remediation_plans"][0]["registration"].update(execution_class="native"), "ordinary_local"),
    (lambda cfg: cfg["approved_remediation_plans"][0].update(spec="bad\x00worker-controlled"), "literal"),
    (lambda cfg: cfg["approved_remediation_plans"][0].update(spec="bad mjobs-remediation-forgery"), "literal"),
    (lambda cfg: cfg["remediation_rules"][0].update(target_task_id="task_123456"), "exactly one"),
    (lambda cfg: cfg["remediation_rules"][0].update(target_issue_number=1641), "exact approved plan issue"),
    (lambda cfg: cfg["approved_remediation_plans"][0].update(approval_ref="native-approval:release"), "approval_ref"),
])
def test_approved_remediation_plan_rejects_ambiguous_authority(mutate, match):
    invalid = approved_plan_config()
    mutate(invalid)
    with pytest.raises(RuntimeConfigError, match=match):
        _validate_config(invalid)


def test_approved_plan_dependencies_require_their_own_exact_evidence_binding():
    cfg = approved_plan_config()
    pin = {
        "id": "plan-input", "kind": "artifact", "producer_task_id": "task_234567",
        "producer_actor_id": "actor_234567", "content_sha256": "c" * 64,
        "depends_on": [],
    }
    cfg["approved_remediation_plans"][0]["registration"]["contract"]["pins"].append(pin)
    with pytest.raises(RuntimeConfigError, match="lacks its exact evidence source"):
        _validate_config(cfg)

    cfg["approved_verifiers"].append({
        "pin_id": "plan-input", "task_id": "task_678901", "dispatch_id": "ctx_678901",
        "actor_id": "actor_678901", "run_id": "run_123456", "workspace_id": "id:workspace-proof",
    })
    cfg["evidence_sources"].append({
        "pin_id": "plan-input", "kind": "artifact", "producer_task_id": "task_234567",
        "producer_dispatch_id": "ctx_234567", "workspace_id": "id:workspace-123",
        "verifier_id": "task_678901", "verifier_report_path": "reports/plan-proof.json",
        "relative_path": "evidence/plan-input.json", "content_sha256": "c" * 64,
        "proof_type": "artifact_sha256",
    })
    assert _validate_config(cfg)["approved_remediation_plans"][0]["registration"]["contract"]["pins"] == [pin]


def test_plan_prerequisite_fingerprint_matches_controller_canonical_pin_hash():
    from tools.verification.dependency_admission import DependencyContract, DependencyKind, DependencyPin
    from tools.verification.dependency_admission_controller import ScopeIdentity

    scope = ScopeIdentity("id:repo_mjobs_123456", "run_123456", "campaign-1639")
    pin = DependencyPin(
        id="graph-source", kind=DependencyKind.ARTIFACT,
        producer_task_id="task_234567", producer_actor_id="actor_234567",
        content_sha256="a" * 64,
    )
    assert runtime_module._dependency_pin_fingerprint(pin, scope) == controller._canonical_pin_fingerprint(
        controller.Registration(
            issue_number=1639, task_id="task_123456", actor_id="actor_123456",
            sender_handle="worker-123", contract=DependencyContract(pins=(pin,), scope=scope),
            campaign_fingerprint="f" * 64,
            launch_settings=orca_adapter.LaunchSettings("codex-gpt-6-luna-medium", 60000),
            placement=orca_adapter.Placement.existing("id:workspace-123"),
        ),
        pin.id,
    )


def test_plan_rule_conversion_fails_closed_until_controller_dto_is_pinned():
    api_fields = getattr(controller.RemediationRule, "__dataclass_fields__", {})
    if "approved_plan_id" in api_fields:
        normalized, api, _scope, _registrations, rules = runtime_module._typed_config_inputs(
            approved_plan_config(),
        )
        assert normalized["approved_remediation_plans"][0]["plan_id"] == "plan-graph-v1"
        assert isinstance(rules[0], api.RemediationRule)
        assert rules[0].approved_plan_id == "plan-graph-v1"
    else:
        with pytest.raises(RuntimeConfigError, match="does not yet support"):
            runtime_module._typed_config_inputs(approved_plan_config())


def _exact_ordinary_approved_plan_config():
    cfg = approved_plan_config()
    cfg["registrations"][0]["execution_class"] = "ordinary_local"
    cfg["gate_policy"] = {
        "operator_hold": False, "native_hold": False,
        "host_hold": False, "policy_hold": False,
    }
    _normalized, _api, scope, registrations, _rules = runtime_module._typed_config_inputs(cfg)
    cfg["approved_remediation_plans"][0]["prerequisite_contract_fingerprint"] = (
        runtime_module._dependency_pin_fingerprint(registrations[0].contract.pins[0], scope)
    )
    return cfg


def test_materialization_creates_exact_approved_plan_task_once_and_recovers_after_restart(tmp_path):
    from tools.verification.dependency_admission import DependencyState, PinResult

    cfg = _exact_ordinary_approved_plan_config()
    repo = tmp_path / "repo"
    init_mjobs_repo(repo)
    tasks = [{"id": "task_123456", "run_id": "run_123456", "status": "ready",
              "spec": "registered fixture"}]
    runner = EvidenceOrcaRunner(
        run_id="run_123456",
        tasks=tasks,
        dispatches={}, messages=[],
    )
    database = tmp_path / "state" / "admission.sqlite3"
    runtime = runtime_module._construct_runtime(
        cfg, database, runner=runner, repository_root=repo,
    )
    materialized = runtime.materialize_remediation(
        runtime.remediation_rules()[0], runtime._registrations[0],
        PinResult("graph-source", DependencyState.PENDING, "producer evidence pending"),
    )
    assert isinstance(materialized, controller.Registration)
    assert materialized.task_id == "task_987654"
    assert materialized.issue_number == 1640
    assert materialized.actor_id == "actor_456789"
    assert materialized.sender_handle is None
    create_calls = [call for call in runner.calls if call[2] == "task-create"]
    assert len(create_calls) == 1
    assert create_calls[0][create_calls[0].index("--run") + 1] == "run_123456"
    assert len([task for task in tasks if "mjobs-remediation-" in task["spec"]]) == 1
    assert "Implement the approved graph prerequisite" in tasks[-1]["spec"]
    assert runtime.materialize_remediation(
        runtime.remediation_rules()[0], runtime._registrations[0],
        PinResult("graph-source", DependencyState.PENDING, "producer evidence pending"),
    ) == materialized
    assert len([call for call in runner.calls if call[2] == "task-create"]) == 1

    restarted = runtime_module._construct_runtime(
        cfg, database, runner=runner, repository_root=repo,
    )
    bound = restarted.registrations("run_123456")
    recovered = next(row for row in bound if row.task_id == materialized.task_id)
    assert recovered.sender_handle is None
    again = restarted.materialize_remediation(
        restarted.remediation_rules()[0], restarted._registrations[0],
        PinResult("graph-source", DependencyState.PENDING, "producer evidence pending"),
    )
    assert again == recovered
    assert len([call for call in runner.calls if call[2] == "task-create"]) == 1


@pytest.mark.parametrize("mutation", [
    lambda row: row.update(run_id="run_999999"),
    lambda row: row.update(spec=row["spec"] + " forged"),
    lambda row: row.update(task_title="unapproved title"),
    lambda row: row.update(assigneeHandle="attacker-worker"),
])
def test_materialization_never_returns_registration_without_exact_task_trust(tmp_path, mutation):
    from tools.verification.dependency_admission import DependencyState, PinResult

    cfg = _exact_ordinary_approved_plan_config()
    repo = tmp_path / "repo"
    init_mjobs_repo(repo)
    runner = EvidenceOrcaRunner(
        run_id="run_123456",
        tasks=[{"id": "task_123456", "run_id": "run_123456", "status": "ready",
                "spec": "registered fixture"}],
        dispatches={}, messages=[], create_row_mutation=mutation,
    )
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    hold = runtime.materialize_remediation(
        runtime.remediation_rules()[0], runtime._registrations[0],
        PinResult("graph-source", DependencyState.PENDING, "producer evidence pending"),
    )
    assert isinstance(hold, controller.RemediationMaterializationHold)
    assert not any(row.task_id == "task_987654" for row in runtime._registrations)
    plan = runtime.config["approved_remediation_plans"][0]
    reservation = runtime.store.get_registration(
        approved_plan_id=plan["plan_id"], run_id=runtime.run_id,
        project_id=runtime.scope.project_id, campaign_id=runtime.scope.campaign_id,
        prerequisite_contract_fingerprint=plan["prerequisite_contract_fingerprint"],
        plan_spec_fingerprint=runtime_module._approved_plan_spec_fingerprint(
            runtime.config, plan, runtime.scope,
        ),
    )
    assert reservation.state == "UNKNOWN"
    assert len([call for call in runner.calls if call[2] == "task-create"]) == 1


class AmbiguousAbsentExternalOrcaProcess:
    """Run a local recording CLI process that never supplies a Task create receipt."""

    def __init__(self, directory: Path):
        self.log_path = directory / "orca-process.jsonl"
        self.script_path = directory / "fake_orca.py"
        self.process_calls = []
        self.script_path.write_text(r'''import hashlib, json, os, sys
args = sys.argv[1:]
operation = args[1]
with open(os.environ["ITEM59_ORCA_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"operation": operation,
                          "stdin_sha256": hashlib.sha256(sys.stdin.buffer.read()).hexdigest()}) + "\n")
if operation == "task-list":
    result = {"runId": "run_123456", "legacyReadOnly": False,
              "tasks": [{"id": "task_123456", "run_id": "run_123456",
                         "status": "ready", "spec": "registered fixture"}], "count": 1}
elif operation == "task-create":
    # The external operation may have taken effect, but returns no registered identity.
    result = {}
elif operation == "dispatch-show":
    result = {"dispatch": None}
elif operation == "worker-list":
    result = {"scope": {"source": "flag", "run": "run_123456"},
              "page": {"limit": 100, "total": 0, "hasMore": False, "nextCursor": None},
              "workers": [], "counts": {}}
elif operation == "inbox":
    result = {"messages": [], "count": 0}
else:
    raise SystemExit("unexpected stub operation: " + operation)
print(json.dumps({"ok": True, "result": result}))
''', encoding="utf-8")

    def __call__(self, argv, *, input_bytes, timeout, env):
        process_env = {key: env[key] for key in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
                       if key in env}
        process_env["ITEM59_ORCA_LOG"] = str(self.log_path)
        try:
            completed = subprocess.run(
                [sys.executable, str(self.script_path), *argv[1:]],
                input=input_bytes, capture_output=True, timeout=timeout, env=process_env,
                check=False,
            )
        except Exception as exc:
            self.process_calls.append((list(argv[1:]), type(exc).__name__, str(exc)))
            raise
        self.process_calls.append((list(argv[1:]), completed.returncode,
                                   completed.stdout.decode("utf-8", "replace"),
                                   completed.stderr.decode("utf-8", "replace")))
        return completed


def test_unknown_create_with_exact_absent_readback_holds_without_resend(tmp_path):
    from tools.verification.dependency_admission import DependencyState, PinResult

    cfg = _exact_ordinary_approved_plan_config()
    repo = tmp_path / "repo"
    init_mjobs_repo(repo)
    runner = AmbiguousAbsentExternalOrcaProcess(tmp_path)
    database = tmp_path / "state" / "admission.sqlite3"
    runtime = runtime_module._construct_runtime(
        cfg, database, runner=runner, repository_root=repo,
    )
    rule = runtime.remediation_rules()[0]
    source = runtime._registrations[0]
    unmet = PinResult("graph-source", DependencyState.PENDING, "producer evidence pending")

    first = runtime.materialize_remediation(rule, source, unmet)
    assert isinstance(first, controller.RemediationMaterializationHold)
    assert runner.log_path.exists(), (first, runner.process_calls)

    second = runtime.materialize_remediation(rule, source, unmet)
    assert isinstance(second, controller.RemediationMaterializationHold)
    calls = [json.loads(line) for line in runner.log_path.read_text(encoding="utf-8").splitlines()]
    assert [row["operation"] for row in calls].count("task-create") == 1
    assert [row["operation"] for row in calls].count("task-list") >= 3
    plan = runtime.config["approved_remediation_plans"][0]
    reservation = runtime.store.get_registration(
        approved_plan_id=plan["plan_id"], run_id=runtime.run_id,
        project_id=runtime.scope.project_id, campaign_id=runtime.scope.campaign_id,
        prerequisite_contract_fingerprint=plan["prerequisite_contract_fingerprint"],
        plan_spec_fingerprint=runtime_module._approved_plan_spec_fingerprint(
            runtime.config, plan, runtime.scope,
        ),
    )
    assert reservation.state == "UNKNOWN"


def test_strict_json_rejects_duplicate_keys_and_unknown_fields():
    with pytest.raises(RuntimeConfigError, match="duplicate"):
        _strict_json(b'{"schema_version":1,"schema_version":1}')
    invalid = config()
    invalid["import_path"] = "arbitrary.module:factory"
    with pytest.raises(RuntimeConfigError, match="unknown"):
        _validate_config(invalid)


@pytest.mark.parametrize("bad", [
    "../outside.json", "C:/outside.json", "/etc/passwd", "evidence\\..\\secret",
])
def test_evidence_paths_must_be_relative_and_contained(bad):
    invalid = config()
    invalid["evidence_sources"][0]["relative_path"] = bad
    with pytest.raises(RuntimeConfigError, match="relative"):
        _validate_config(invalid)


def test_contract_rejects_unbound_edges_duplicate_tasks_and_unknown_pin_fields():
    invalid = config()
    invalid["registrations"][0]["contract"]["pins"][0]["depends_on"] = ["missing"]
    with pytest.raises(RuntimeConfigError, match="unknown pin"):
        _validate_config(invalid)

    invalid = config()
    invalid["registrations"].append(copy.deepcopy(invalid["registrations"][0]))
    with pytest.raises(RuntimeConfigError, match="unique"):
        _validate_config(invalid)

    invalid = config()
    invalid["registrations"][0]["contract"]["pins"][0]["command"] = "pytest"
    with pytest.raises(RuntimeConfigError, match="unknown"):
        _validate_config(invalid)


def test_config_does_not_accept_release_authority_and_rejects_worker_paths():
    invalid = config()
    invalid["gate_policy"]["release_native_hold"] = True
    with pytest.raises(RuntimeConfigError, match="unknown"):
        _validate_config(invalid)

    invalid = config()
    invalid["evidence_sources"][0]["relative_path"] = "../../worker-report.json"
    with pytest.raises(RuntimeConfigError, match="relative"):
        _validate_config(invalid)


def test_content_pin_is_exact_sha256_and_size_is_bounded():
    invalid = config()
    invalid["evidence_sources"][0]["content_sha256"] = hashlib.sha256(b"different").hexdigest()
    with pytest.raises(RuntimeConfigError, match="differs"):
        _validate_config(invalid)

    with pytest.raises(RuntimeConfigError, match="size"):
        _strict_json(b" " * (512 * 1024 + 1))


def test_artifact_read_is_rooted_and_git_pin_checks_exact_object_and_blob(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    artifact = repo / "evidence" / "graph.json"
    artifact.parent.mkdir()
    payload = b'{"contract":"graph-v1","ready":true}\n'
    artifact.write_bytes(payload)
    subprocess.run(["git", "-C", str(repo), "add", "evidence/graph.json"], check=True, capture_output=True)
    env = dict(os.environ, GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
               GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-m", "fixture"],
                   check=True, capture_output=True, env=env)
    commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                            check=True, capture_output=True, text=True).stdout.strip()
    expected = hashlib.sha256(payload).hexdigest()
    assert _read_local_evidence(repo, "evidence/graph.json") == payload
    assert _verify_pinned_git_object(repo, commit=commit,
                                     relative_path="evidence/graph.json",
                                     expected_sha256=expected) == expected
    with pytest.raises(RuntimeConfigError, match="does not match"):
        _verify_pinned_git_object(repo, commit=commit,
                                  relative_path="evidence/graph.json",
                                  expected_sha256="b" * 64)


def test_artifact_reader_rejects_traversal_and_symbolic_links(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("private", encoding="utf-8")
    (root / "inside.txt").write_text("safe", encoding="utf-8")
    with pytest.raises(RuntimeConfigError, match="relative"):
        _read_local_evidence(root, "../outside.txt")
    link = root / "linked.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable in this test environment")
    with pytest.raises(RuntimeConfigError, match="symbolic link"):
        _read_local_evidence(root, "linked.txt")


def test_workspace_id_uses_portable_registered_git_metadata(tmp_path):
    workspace = tmp_path / "portable-workspace"
    init_mjobs_repo(workspace)
    roots = _registered_worktree_roots(workspace)
    assert workspace.resolve() in roots
    assert _workspace_root_from_metadata(workspace, "id:portable-workspace") == workspace.resolve()
    with pytest.raises(RuntimeConfigError, match="unique"):
        _workspace_root_from_metadata(workspace, "id:unknown-workspace")


def test_worktree_metadata_count_bound_covers_large_shared_checkout():
    # Runtime requires an absolute host path; a drive-letter root is absolute only on Windows.
    fixture_root = "C:/fixtures" if os.name == "nt" else "/fixtures"
    metadata = "".join(
        f"worktree {fixture_root}/worktree-{index}\nHEAD {'a' * 40}\ndetached\n\n"
        for index in range(513)
    )
    paths = _worktree_paths_from_metadata(metadata)
    assert len(paths) == 513
    assert paths[0] == Path(f"{fixture_root}/worktree-0")
    assert paths[-1] == Path(f"{fixture_root}/worktree-512")
    oversized = "".join(
        f"worktree {fixture_root}/worktree-{index}\n"
        for index in range(runtime_module.MAX_REGISTERED_WORKTREES + 1)
    )
    with pytest.raises(RuntimeConfigError, match="exceeds the bound"):
        _worktree_paths_from_metadata(oversized)


def test_typed_runtime_construction_uses_controller_dtos_and_fixture_store(tmp_path):
    cfg = config()
    repo = tmp_path / "runtime-repository"
    init_mjobs_repo(repo)
    database = tmp_path / "isolated" / "admission.sqlite3"
    runtime = runtime_module._construct_runtime(
        cfg, database, runner=FakeOrcaRunner(legacy=False, tasks=[{
            "id": "task_123456", "run_id": "run_123456", "status": "ready", "spec": "fixture",
        }]), repository_root=repo,
    )
    assert runtime.__class__.__name__ == "_FirstPartyCampaignRuntime"
    assert isinstance(runtime.scope, controller.ScopeIdentity)
    assert (runtime.scope.project_id, runtime.scope.run_id, runtime.scope.campaign_id) == (
        cfg["repo_id"], cfg["run_id"], cfg["campaign_id"],
    )
    assert len(runtime.registrations(cfg["run_id"])) == 1
    registration = runtime._registrations[0]
    assert isinstance(registration, controller.Registration)
    assert isinstance(registration.contract, controller.DependencyContract)
    assert registration.contract.scope == runtime.scope
    assert registration.contract.pins[0].producer_actor_id == "actor_234567"
    assert isinstance(registration.launch_settings, orca_adapter.LaunchSettings)
    assert isinstance(registration.placement, orca_adapter.Placement)
    assert runtime.store.path == database


def test_load_status_inputs_opens_existing_ledger_read_only_without_orca(tmp_path, monkeypatch):
    appdata = tmp_path / "appdata"
    config_dir = appdata / "MJobs"
    config_dir.mkdir(parents=True)
    config_path = config_dir / "campaign-admission.json"
    config_path.write_text(json.dumps(config()), encoding="utf-8")
    from tools.verification.dependency_admission_store import DependencyAdmissionStore
    ledger_path = config_dir / "dependency-admission.sqlite3"
    DependencyAdmissionStore(ledger_path)
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))
    monkeypatch.setattr(runtime_module, "_create_transport",
                        lambda **_: (_ for _ in ()).throw(AssertionError("Orca must not be constructed")))
    inputs = runtime_module.load_status_inputs()
    assert inputs.run_id == "run_123456"
    assert inputs.store.read_only is True
    assert isinstance(inputs.scope, controller.ScopeIdentity)
    assert len(inputs.registrations) == 1
    with pytest.raises(RuntimeError, match="read-only"):
        inputs.store.claim_delivery("not-an-intent", expected_version=0, attempt_id="attempt_123456")
    missing_appdata = tmp_path / "missing-ledger-appdata"
    missing_dir = missing_appdata / "MJobs"
    missing_dir.mkdir(parents=True)
    (missing_dir / "campaign-admission.json").write_text(json.dumps(config()), encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(missing_appdata))
    with pytest.raises(RuntimeConfigError, match="read-only admission ledger"):
        runtime_module.load_status_inputs()
    assert not (missing_dir / "dependency-admission.sqlite3").exists()


def test_explicit_admission_cli_constructs_runtime_from_temp_operator_config(tmp_path, monkeypatch, capsys):
    appdata = tmp_path / "appdata"
    config_dir = appdata / "MJobs"
    config_dir.mkdir(parents=True)
    config_path = config_dir / "campaign-admission.json"
    config_path.write_text(json.dumps(config()), encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))
    monkeypatch.setattr(runtime_module, "_default_config_path", lambda: config_path)
    fake = FakeOrcaRunner(legacy=True)
    monkeypatch.setattr(runtime_module, "_create_transport",
                        lambda **kwargs: orca_adapter.OrcaTransport(
                            coordinator_handle=kwargs["coordinator_handle"],
                            coordinator_workspace_ids=kwargs["coordinator_workspace_ids"],
                            runner=fake,
                        ))
    monkeypatch.setattr(queue_module, "live_snapshot", lambda **_: {"fixture": True})
    monkeypatch.setattr(queue_module, "evaluate",
                        lambda _snapshot, **_kwargs: {"state": "EMPTY", "candidates": []})
    assert queue_module.main(["--admission-reconcile"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["state"] == "READ_ONLY"
    assert [call[0][2] for call in fake.calls] == ["task-list"]
    assert (config_dir / "dependency-admission.sqlite3").is_file()


def test_gate_policy_requires_explicit_ordinary_local_registration_scope(tmp_path):
    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    cfg = ordinary_local_config()
    runner = LaunchOrcaRunner()
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "ordinary" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    assert runtime.gates(runtime.run_id, "task_123456").clear
    assert not runtime.gates("run_other", "task_123456").clear

    for required_class in ("native_required", "operator_required", "unrecognized_class"):
        required_cfg = ordinary_local_config()
        required_cfg["registrations"][0]["execution_class"] = required_class
        required = runtime_module._construct_runtime(
            required_cfg, tmp_path / required_class / "admission.sqlite3",
            runner=LaunchOrcaRunner(), repository_root=repo,
        )
        required_gates = required.gates(required.run_id, "task_123456")
        assert required_gates.operator_hold and required_gates.native_hold
        assert not required_gates.clear

    unknown_cfg = ordinary_local_config()
    unknown_cfg["registrations"][0].pop("execution_class")
    unknown = runtime_module._construct_runtime(
        unknown_cfg, tmp_path / "unknown" / "admission.sqlite3",
        runner=LaunchOrcaRunner(), repository_root=repo,
    )
    unknown_gates = unknown.gates(unknown.run_id, "task_123456")
    assert unknown_gates.operator_hold and unknown_gates.native_hold
    assert not unknown_gates.clear

    extra_hold_cfg = ordinary_local_config()
    extra_hold_cfg["gate_policy"]["operator_hold"] = True
    extra_hold = runtime_module._construct_runtime(
        extra_hold_cfg, tmp_path / "extra-hold" / "admission.sqlite3",
        runner=LaunchOrcaRunner(), repository_root=repo,
    )
    assert extra_hold.gates(extra_hold.run_id, "task_123456").operator_hold


def test_real_contract_evaluation_uses_authenticated_orca_receipts_and_git_worktree_roots(tmp_path):
    from tools.verification.dependency_admission import DependencyState, evaluate_contract

    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    producer_root = repo / "workspace-123"
    verifier_root = repo / "workspace-verify"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach",
                    str(producer_root), "HEAD"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach",
                    str(verifier_root), "HEAD"], check=True, capture_output=True)
    (producer_root / "evidence").mkdir()
    artifact = b'{"contract":"graph-v1","ready":true}\n'
    (producer_root / "evidence" / "graph.json").write_bytes(artifact)
    cfg = config()
    digest = hashlib.sha256(artifact).hexdigest()
    cfg["registrations"][0]["contract"]["pins"][0]["content_sha256"] = digest
    cfg["evidence_sources"][0]["content_sha256"] = digest
    _, _, _, registrations, _ = runtime_module._typed_config_inputs(cfg)
    registration = registrations[0]

    tasks = [
        {"id": "task_123456", "run_id": "run_123456", "status": "ready", "spec": "target"},
        {"id": "task_234567", "run_id": "run_123456", "status": "completed", "spec": "producer"},
        {"id": "task_345678", "run_id": "run_123456", "status": "completed", "spec": "verifier"},
    ]
    dispatches = {
        "task_234567": {"id": "ctx_234567", "task_id": "task_234567", "workspace": "workspace-123"},
        "task_345678": {"id": "ctx_345678", "task_id": "task_345678", "workspace": "workspace-verify"},
    }
    proof = {
        "schema": "mjobs.dependency_admission_evidence", "version": 1,
        "run_id": "run_123456", "task_id": "task_345678", "dispatch_id": "ctx_345678",
        "contract_fingerprint": registration.contract.fingerprint, "pin_id": "graph-source",
        "proof_type": "artifact_sha256", "producer_task_id": "task_234567",
        "producer_dispatch_id": "ctx_234567", "producer_actor_id": "actor_234567",
        "evidence_sha256": digest, "source_ref": None, "schema_id": None,
    }
    (verifier_root / "reports").mkdir()
    (verifier_root / "reports" / "evidence-proof.json").write_text(
        json.dumps(proof, sort_keys=True), encoding="utf-8",
    )
    messages = [
        {"id": "msg_123456789abc", "run_id": "run_123456", "sequence": 1,
         "type": "worker_done", "from_handle": "actor_234567", "to_handle": "run:run_123456",
         "payload": json.dumps({"taskId": "task_234567", "dispatchId": "ctx_234567",
                                "outcome": "succeeded", "reportPath": "evidence/graph.json",
                                "workerSettings": {"profile": "codex-gpt-6-luna-medium"},
                                "filesModified": ["evidence/graph.json"]})},
        {"id": "msg_23456789abcd", "run_id": "run_123456", "sequence": 2,
         "type": "worker_done", "from_handle": "actor_345678", "to_handle": "run:run_123456",
         "payload": json.dumps({"taskId": "task_345678", "dispatchId": "ctx_345678",
                                "outcome": "succeeded",
                                "workerSettings": {"profile": "codex-gpt-6-luna-medium"},
                                "filesModified": ["reports/evidence-proof.json"]})},
    ]
    # The exact coordinator mailbox is at its bounded limit, but both exact
    # authenticated positives are present. Unrelated rows do not wedge them.
    saturated_messages = messages + [
        {"id": f"msg_{index:012d}", "run_id": "run_123456", "sequence": index + 3,
         "type": "worker_done", "from_handle": "other-worker", "to_handle": "run:run_123456",
         "payload": "{}"}
        for index in range(runtime_module.MAX_COORDINATOR_INBOX_ROWS - len(messages))
    ]
    runner = EvidenceOrcaRunner(run_id="run_123456", tasks=tasks, dispatches=dispatches, messages=messages)
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    attach_coordinator_mailbox(runtime, saturated_messages)
    context = runtime.evidence(registration)
    result = evaluate_contract(registration.contract, context)
    assert result.state == DependencyState.READY
    assert "inbox" not in [argv[2] for argv in runner.calls]
    assert context.facts["graph-source"].producer_actor_id == "actor_234567"
    assert context.verifier_results["graph-source"].verifier_id == "task_345678"
    assert "worker-start" not in [argv[2] for argv in runner.calls]

    unrelated = [
        {"id": f"msg_{index:012d}", "run_id": "run_123456", "sequence": index,
         "type": "worker_done", "from_handle": "other-worker", "to_handle": "run:run_123456",
         "payload": "{}"}
        for index in range(runtime_module.MAX_COORDINATOR_INBOX_ROWS)
    ]
    saturated_runner = EvidenceOrcaRunner(
        run_id="run_123456", tasks=tasks, dispatches=dispatches, messages=unrelated,
    )
    saturated_runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state-saturated" / "admission.sqlite3",
        runner=saturated_runner, repository_root=repo,
    )
    attach_coordinator_mailbox(saturated_runtime, unrelated)
    from tools.verification.dependency_admission import DependencyState, FactState, evaluate_contract

    saturated_context = saturated_runtime.evidence(registration)
    saturated_result = evaluate_contract(registration.contract, saturated_context)
    assert saturated_result.state == DependencyState.PENDING
    assert saturated_context.facts["graph-source"].state == FactState.PENDING
    assert saturated_context.facts["graph-source"].evidence_id is None

    messages[1] = dict(messages[1], from_handle="untrusted-actor")
    runner = EvidenceOrcaRunner(run_id="run_123456", tasks=tasks, dispatches=dispatches, messages=messages)
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state2" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    attach_coordinator_mailbox(runtime, messages)
    with pytest.raises(RuntimeConfigError, match="report"):
        runtime.evidence(registration)

    for variant_name, mutate in (
        ("stale dispatch", lambda payload: payload.update(dispatchId="ctx_999999")),
        ("unconfigured report path", lambda payload: payload.update(reportPath="reports/other.json")),
        ("unknown metadata", lambda payload: payload.update(workerClaim="trusted")),
    ):
        variant_messages = [dict(row) for row in messages]
        variant_payload = json.loads(variant_messages[0]["payload"])
        mutate(variant_payload)
        variant_messages[0]["payload"] = json.dumps(variant_payload)
        variant_runner = EvidenceOrcaRunner(
            run_id="run_123456", tasks=tasks, dispatches=dispatches, messages=variant_messages,
        )
        variant_runtime = runtime_module._construct_runtime(
            cfg, tmp_path / f"state-{variant_name.replace(' ', '-')}-{len(variant_payload)}" / "admission.sqlite3",
            runner=variant_runner, repository_root=repo,
        )
        attach_coordinator_mailbox(variant_runtime, variant_messages)
        if variant_name == "stale dispatch":
            pending = variant_runtime.evidence(registration)
            assert pending.facts["graph-source"].state.value == "pending"
            assert pending.facts["graph-source"].evidence_id is None
        else:
            with pytest.raises(RuntimeConfigError, match="report"):
                variant_runtime.evidence(registration)


def test_aged_out_last_failure_is_not_rebuilt_as_inbox_mail(tmp_path):
    cfg = config()
    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    producer_root = repo / "workspace-123"
    verifier_root = repo / "workspace-verify"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach",
                    str(producer_root), "HEAD"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach",
                    str(verifier_root), "HEAD"], check=True, capture_output=True)
    (producer_root / "evidence").mkdir()
    (producer_root / "evidence" / "graph.json").write_text('{"contract":"v1"}', encoding="utf-8")
    dispatches = {
        "task_234567": {
            "id": "ctx_234567", "task_id": "task_234567", "workspace": "workspace-123",
            "last_failure": json.dumps({
                "provenance": "worker_report", "outcome": "failed",
                "messageId": "msg_23456789abcd", "reportedBy": "actor_234567",
                "reportPath": "evidence/graph.json", "completedAt": "2026-12-16T06:00:00Z",
            }),
        },
        "task_345678": {"id": "ctx_345678", "task_id": "task_345678", "workspace": "workspace-verify"},
    }
    tasks = [
        {"id": "task_123456", "run_id": "run_123456", "status": "ready", "spec": "target"},
        {"id": "task_234567", "run_id": "run_123456", "status": "completed", "spec": "producer"},
        {"id": "task_345678", "run_id": "run_123456", "status": "completed", "spec": "verifier"},
    ]
    runner = EvidenceOrcaRunner(run_id="run_123456", tasks=tasks, dispatches=dispatches, messages=[])
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    attach_coordinator_mailbox(runtime, [])
    assert runtime.report_messages(runtime.run_id) == ()
    assert "inbox" not in [argv[2] for argv in runner.calls]
    exact = runtime.transport.show_dispatch("ctx_234567", "run_123456", "task_234567")
    assert not hasattr(exact, "last_failure")
    from tools.verification.dependency_admission import DependencyState, FactState, evaluate_contract

    context = runtime.evidence(runtime._registrations[0])
    result = evaluate_contract(runtime._registrations[0].contract, context)
    assert result.state == DependencyState.PENDING
    fact = context.facts["graph-source"]
    assert fact.state == FactState.PENDING
    assert fact.producer_task_id == "task_234567"
    assert fact.producer_actor_id == "actor_234567"
    assert fact.evidence_id is None


def test_worker_done_wake_authenticates_registered_success_without_consuming_mail(tmp_path):
    cfg = ordinary_local_config()
    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    message = worker_done_message()
    tasks = [{"id": "task_123456", "run_id": "run_123456", "status": "completed",
              "spec": "registered fixture"}]
    dispatches = {"task_123456": {
        "id": "ctx_765432", "task_id": "task_123456", "workspace": "workspace-123",
        "assignee_handle": "worker-123", "status": "completed", "worker_state": "succeeded",
    }}
    runner = EvidenceOrcaRunner(run_id="run_123456", tasks=tasks,
                                dispatches=dispatches, messages=[message])
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    attach_coordinator_mailbox(runtime, [message])
    wake = runtime.verify_worker_done_wake(
        "run_123456", "task_123456", "ctx_765432", "msg_123456789abc",
    )
    assert isinstance(wake, controller.VerifiedWorkerDoneWake)
    assert (wake.run_id, wake.task_id, wake.dispatch_id, wake.message_id, wake.outcome) == (
        "run_123456", "task_123456", "ctx_765432", "msg_123456789abc", "succeeded",
    )
    assert wake.authenticated_ref.startswith("orca-worker-done:")
    assert not any(argv[2] in {"task-create", "worker-start"} for argv in runner.calls)


@pytest.mark.parametrize("message_mutation", [
    lambda row: row.update(id="msg_999999999999"),
    lambda row: row.update(from_handle="actor_123456"),
    lambda row: row.update(payload=json.dumps({"taskId": "task_123456", "dispatchId": "ctx_765432",
                                               "outcome": "succeeded", "workerClaim": "forged"})),
    lambda row: row.update(to_handle="run:run_999999"),
])
def test_worker_done_wake_rejects_unrelated_malformed_and_wrong_actor_rows(tmp_path, message_mutation):
    cfg = ordinary_local_config()
    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    message = worker_done_message()
    message_mutation(message)
    runner = EvidenceOrcaRunner(
        run_id="run_123456",
        tasks=[{"id": "task_123456", "run_id": "run_123456", "status": "completed",
                "spec": "registered fixture"}],
        dispatches={"task_123456": {
            "id": "ctx_765432", "task_id": "task_123456", "workspace": "workspace-123",
            "assignee_handle": "worker-123", "status": "completed", "worker_state": "succeeded",
        }},
        messages=[message],
    )
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    attach_coordinator_mailbox(runtime, [message])
    assert runtime.verify_worker_done_wake(
        "run_123456", "task_123456", "ctx_765432", "msg_123456789abc",
    ) is None


def test_worker_done_wake_accepts_exact_retained_failed_event(tmp_path):
    cfg = ordinary_local_config()
    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    failure = json.dumps({
        "provenance": "worker_report", "outcome": "failed",
        "messageId": "msg_123456789abc", "reportedBy": "worker-123",
        "subject": None, "body": None, "completedBy": None, "filesModified": [],
        "reportPath": None, "completedAt": "2026-12-16T06:00:00Z",
    })
    runner = EvidenceOrcaRunner(
        run_id="run_123456",
        tasks=[{"id": "task_123456", "run_id": "run_123456", "status": "failed",
                "spec": "registered fixture"}],
        dispatches={"task_123456": {
            "id": "ctx_765432", "task_id": "task_123456", "workspace": "workspace-123",
            "assignee_handle": "worker-123", "status": "failed", "worker_state": "failed",
            "last_failure": failure,
        }},
        messages=[],
    )
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    attach_coordinator_mailbox(runtime, [])
    wake = runtime.verify_worker_done_wake(
        "run_123456", "task_123456", "ctx_765432", "msg_123456789abc",
    )
    assert isinstance(wake, controller.VerifiedWorkerDoneWake)
    assert wake.outcome == "failed"


def test_worker_done_wake_accepts_approved_verifier_success_only(tmp_path):
    cfg = config()
    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    message = worker_done_message(
        task_id="task_345678", dispatch_id="ctx_345678", message_id="msg_345678901abc",
        sender="actor_345678",
    )
    tasks = [
        {"id": "task_123456", "run_id": "run_123456", "status": "ready", "spec": "target"},
        {"id": "task_345678", "run_id": "run_123456", "status": "completed", "spec": "verifier"},
    ]
    dispatches = {"task_345678": {
        "id": "ctx_345678", "task_id": "task_345678", "workspace": "workspace-verify",
        "assignee_handle": "actor_345678", "status": "completed", "worker_state": "succeeded",
    }}
    runner = EvidenceOrcaRunner(run_id="run_123456", tasks=tasks,
                                dispatches=dispatches, messages=[message])
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    attach_coordinator_mailbox(runtime, [message])
    wake = runtime.verify_worker_done_wake(
        "run_123456", "task_345678", "ctx_345678", "msg_345678901abc",
    )
    assert isinstance(wake, controller.VerifiedWorkerDoneWake)
    assert wake.outcome == "succeeded"


def test_worker_done_wake_rejects_verifier_sharing_producer_actor(tmp_path):
    cfg = config()
    cfg["approved_verifiers"][0]["actor_id"] = "actor_234567"
    with pytest.raises(RuntimeConfigError, match="actors must be distinct"):
        _validate_config(cfg)


def test_materialized_task_sender_is_none_until_exact_dispatch_then_callback_binds_assignee(tmp_path):
    from tools.verification.dependency_admission import DependencyState, PinResult

    cfg = _exact_ordinary_approved_plan_config()
    repo = tmp_path / "repo"
    init_mjobs_repo(repo)
    worktree = repo / "workspace-remediation"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach",
                    str(worktree), "HEAD"], check=True, capture_output=True)
    runner = EvidenceOrcaRunner(
        run_id="run_123456",
        tasks=[{"id": "task_123456", "run_id": "run_123456", "status": "ready",
                "spec": "registered fixture"}],
        dispatches={}, messages=[],
    )
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    materialized = runtime.materialize_remediation(
        runtime.remediation_rules()[0], runtime._registrations[0],
        PinResult("graph-source", DependencyState.PENDING, "producer evidence pending"),
    )
    assert isinstance(materialized, controller.Registration)
    assert materialized.sender_handle is None
    assert runtime.delivery_context("run_123456", (materialized,),
                                    worker_done_message(sender=None)) is None
    assert runtime.delivery_context("run_123456", (materialized,),
                                    worker_done_message(sender="worker-materialized")) is None

    intent_id = runtime._intent_ids(materialized)[-1]
    intent, _created = runtime.store.create_remediation(
        intent_id=intent_id, task_id=materialized.task_id, run_id=runtime.run_id,
        campaign_id=runtime.scope.campaign_id, prerequisite_key="graph-source",
        contract_fingerprint=materialized.contract.fingerprint,
        campaign_fingerprint=materialized.campaign_fingerprint, retry_limit=1,
    )
    claimed = runtime.store.claim_delivery(
        intent_id, expected_version=intent.version, attempt_id="attempt_123456",
    )
    outcome = runtime.launch(materialized, claimed.attempt_id)
    bound = runtime.bind_launch(intent_id, claimed.attempt_id, outcome)
    assert bound.dispatch_id == "ctx_987654"
    assert next(row for row in runtime._registrations if row.task_id == materialized.task_id).sender_handle \
        == "worker-materialized"

    message = worker_done_message(
        task_id=materialized.task_id, dispatch_id="ctx_987654",
        message_id="msg_987654321abc", sender="worker-materialized",
    )
    attach_coordinator_mailbox(runtime, [message])
    runner.tasks[-1]["status"] = "completed"
    runner.dispatches[materialized.task_id]["status"] = "completed"
    runner.dispatches[materialized.task_id]["worker_state"] = "succeeded"
    runner.messages.append(message)

    refreshed = next(row for row in runtime.registrations("run_123456")
                     if row.task_id == materialized.task_id)
    assert runtime.delivery_context("run_123456", (refreshed,),
                                    {**message, "from_handle": None}) is None
    assert runtime.delivery_context("run_123456", (refreshed,),
                                    {**message, "from_handle": ""}) is None
    assert runtime.delivery_context("run_123456", (refreshed,),
                                    {**message, "from_handle": "different-worker"}) is None
    context = runtime.delivery_context("run_123456", (refreshed,), message)
    assert context is not None
    assert context.registration.sender_handle == "worker-materialized"
    assert context.registration.task_id == materialized.task_id
    assert context.intent_id == intent_id
    assert context.attempt_id == claimed.attempt_id

    wake = runtime.verify_worker_done_wake(
        "run_123456", materialized.task_id, "ctx_987654", "msg_987654321abc",
    )
    assert isinstance(wake, controller.VerifiedWorkerDoneWake)
    refreshed = next(row for row in runtime._registrations if row.task_id == materialized.task_id)
    assert refreshed.sender_handle == "worker-materialized"

    runner.messages[0]["from_handle"] = None
    assert runtime.verify_worker_done_wake(
        "run_123456", materialized.task_id, "ctx_987654", "msg_987654321abc",
    ) is None
    runner.messages[0]["from_handle"] = "different-worker"
    assert runtime.verify_worker_done_wake(
        "run_123456", materialized.task_id, "ctx_987654", "msg_987654321abc",
    ) is None


def test_worktree_index_reads_once_per_pass_and_revalidates_selected_root(tmp_path, monkeypatch):
    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    workspace = repo / "workspace-123"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach",
                    str(workspace), "HEAD"], check=True, capture_output=True)

    original = runtime_module._git_read
    list_calls = 0

    def counted_git_read(path, *args):
        nonlocal list_calls
        if args == ("worktree", "list", "--porcelain"):
            list_calls += 1
        return original(path, *args)

    monkeypatch.setattr(runtime_module, "_git_read", counted_git_read)
    first_pass = _RegisteredWorktreeIndex(repo)
    for _ in range(64):
        assert first_pass.resolve("id:workspace-123") == workspace.resolve()
    assert list_calls == 1

    # A new pass gets a fresh authoritative roster rather than a process cache.
    second_pass = _RegisteredWorktreeIndex(repo)
    assert list_calls == 2
    assert second_pass.resolve("id:workspace-123") == workspace.resolve()

    moved = repo / "workspace-moved"
    workspace.rename(moved)
    workspace.mkdir()
    with pytest.raises(RuntimeConfigError, match="missing or symbolic|exact registered"):
        second_pass.resolve("id:workspace-123")


def test_schema_pin_and_input_conformance_positive_and_negative(tmp_path):
    from tools.verification.dependency_admission import DependencyState, FactState, evaluate_contract

    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    workspace_names = ("schema-source", "input-source", "schema-verifier", "input-verifier")
    roots = {}
    for name in workspace_names:
        root = repo / name
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach",
                        str(root), "HEAD"], check=True, capture_output=True)
        roots[name] = root

    schema_bytes = json.dumps({
        "schema_id": "graph-v1", "version": 1,
        "json_schema": {
            "type": "object", "required": ["contract", "ready"],
            "properties": {"contract": {"const": "input-v1"}, "ready": {"type": "boolean"}},
        },
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")
    input_bytes = b'{"contract":"input-v1","ready":true}'
    input_bad_bytes = b'{"contract":"wrong","ready":true}'
    schema_digest = hashlib.sha256(schema_bytes).hexdigest()

    def make_config(current_input_bytes):
        input_digest = hashlib.sha256(current_input_bytes).hexdigest()
        cfg = config()
        cfg["registrations"][0]["contract"]["pins"] = [
            {"id": "graph-schema", "kind": "schema", "producer_task_id": "task_234567",
             "producer_actor_id": "actor_234567", "content_sha256": schema_digest,
             "schema_id": "graph-v1", "depends_on": []},
            {"id": "graph-input", "kind": "input_contract", "producer_task_id": "task_456789",
             "producer_actor_id": "actor_456789", "content_sha256": input_digest,
             "schema_id": "graph-v1", "depends_on": ["graph-schema"]},
        ]
        cfg["approved_verifiers"] = [
            {"pin_id": "graph-schema", "task_id": "task_345678", "dispatch_id": "ctx_345678",
             "actor_id": "actor_345678", "run_id": "run_123456", "workspace_id": "id:schema-verifier"},
            {"pin_id": "graph-input", "task_id": "task_567890", "dispatch_id": "ctx_567890",
             "actor_id": "actor_567890", "run_id": "run_123456", "workspace_id": "id:input-verifier"},
        ]
        cfg["evidence_sources"] = [
            {"pin_id": "graph-schema", "kind": "schema", "producer_task_id": "task_234567",
             "producer_dispatch_id": "ctx_234567", "workspace_id": "id:schema-source",
             "verifier_id": "task_345678", "verifier_report_path": "reports/schema-proof.json",
             "relative_path": "evidence/schema.json", "content_sha256": schema_digest,
             "schema_id": "graph-v1", "proof_type": "schema_conformance"},
            {"pin_id": "graph-input", "kind": "input_contract", "producer_task_id": "task_456789",
             "producer_dispatch_id": "ctx_456789", "workspace_id": "id:input-source",
             "verifier_id": "task_567890", "verifier_report_path": "reports/input-proof.json",
             "relative_path": "evidence/input.json", "content_sha256": input_digest,
             "schema_id": "graph-v1", "proof_type": "input_conformance"},
        ]
        return cfg

    (roots["schema-source"] / "evidence").mkdir()
    (roots["schema-source"] / "evidence" / "schema.json").write_bytes(schema_bytes)
    (roots["input-source"] / "evidence").mkdir()
    (roots["input-source"] / "evidence" / "input.json").write_bytes(input_bytes)
    for name in ("schema-verifier", "input-verifier"):
        (roots[name] / "reports").mkdir()

    tasks = [
        {"id": "task_123456", "run_id": "run_123456", "status": "ready", "spec": "target"},
        {"id": "task_234567", "run_id": "run_123456", "status": "completed", "spec": "schema producer"},
        {"id": "task_456789", "run_id": "run_123456", "status": "completed", "spec": "input producer"},
        {"id": "task_345678", "run_id": "run_123456", "status": "completed", "spec": "schema verifier"},
        {"id": "task_567890", "run_id": "run_123456", "status": "completed", "spec": "input verifier"},
    ]
    dispatches = {
        "task_234567": {"id": "ctx_234567", "task_id": "task_234567", "workspace": "schema-source"},
        "task_456789": {"id": "ctx_456789", "task_id": "task_456789", "workspace": "input-source"},
        "task_345678": {"id": "ctx_345678", "task_id": "task_345678", "workspace": "schema-verifier"},
        "task_567890": {"id": "ctx_567890", "task_id": "task_567890", "workspace": "input-verifier"},
    }
    messages = [
        {"id": f"msg_{index:012d}", "run_id": "run_123456", "sequence": index,
         "type": "worker_done", "from_handle": actor, "to_handle": "run:run_123456",
         "payload": json.dumps({
             "taskId": task_id, "dispatchId": dispatch_id, "outcome": "succeeded",
             "workerSettings": {"profile": "codex-gpt-6-luna-medium"},
             "filesModified": [path],
             **({"reportPath": path} if index % 2 else {}),
         })}
        for index, (task_id, dispatch_id, actor, path) in enumerate([
            ("task_234567", "ctx_234567", "actor_234567", "evidence/schema.json"),
            ("task_456789", "ctx_456789", "actor_456789", "evidence/input.json"),
            ("task_345678", "ctx_345678", "actor_345678", "reports/schema-proof.json"),
            ("task_567890", "ctx_567890", "actor_567890", "reports/input-proof.json"),
        ], start=1)
    ]

    def write_proofs(cfg, current_input_bytes):
        _, _, _, registrations, _ = runtime_module._typed_config_inputs(cfg)
        registration = registrations[0]
        pins = {pin.id: pin for pin in registration.contract.pins}
        for pin_id, task_id, dispatch_id, actor_id, report_path, source_dispatch, digest in (
            ("graph-schema", "task_345678", "ctx_345678", "actor_345678",
             "reports/schema-proof.json", "ctx_234567", schema_digest),
            ("graph-input", "task_567890", "ctx_567890", "actor_567890",
             "reports/input-proof.json", "ctx_456789", hashlib.sha256(current_input_bytes).hexdigest()),
        ):
            pin = pins[pin_id]
            proof = {
                "schema": "mjobs.dependency_admission_evidence", "version": 1,
                "run_id": "run_123456", "task_id": task_id, "dispatch_id": dispatch_id,
                "contract_fingerprint": registration.contract.fingerprint, "pin_id": pin_id,
                "proof_type": "schema_conformance" if pin.kind.value == "schema" else "input_conformance",
                "producer_task_id": pin.producer_task_id, "producer_dispatch_id": source_dispatch,
                "producer_actor_id": pin.producer_actor_id, "evidence_sha256": digest,
                "source_ref": None, "schema_id": pin.schema_id,
            }
            workspace = "schema-verifier" if pin_id == "graph-schema" else "input-verifier"
            (roots[workspace] / report_path).write_text(
                json.dumps(proof, sort_keys=True), encoding="utf-8",
            )

    cfg = make_config(input_bytes)
    write_proofs(cfg, input_bytes)
    runner = EvidenceOrcaRunner(run_id="run_123456", tasks=tasks, dispatches=dispatches, messages=messages)
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    attach_coordinator_mailbox(runtime, messages)
    context = runtime.evidence(runtime._registrations[0])
    assert evaluate_contract(runtime._registrations[0].contract, context).state == DependencyState.READY

    input_path = roots["input-source"] / "evidence" / "input.json"
    input_path.unlink()
    missing_artifact = runtime_module._construct_runtime(
        cfg, tmp_path / "state-missing-artifact" / "admission.sqlite3",
        runner=EvidenceOrcaRunner(run_id="run_123456", tasks=tasks,
                                  dispatches=dispatches, messages=messages),
        repository_root=repo,
    )
    attach_coordinator_mailbox(missing_artifact, messages)
    missing_artifact_context = missing_artifact.evidence(missing_artifact._registrations[0])
    missing_artifact_result = evaluate_contract(
        missing_artifact._registrations[0].contract, missing_artifact_context,
    )
    assert missing_artifact_result.state == DependencyState.PENDING
    assert missing_artifact_context.facts["graph-input"].state == FactState.PENDING
    assert missing_artifact_context.facts["graph-input"].evidence_id is None
    input_path.write_bytes(input_bytes)

    input_proof_path = roots["input-verifier"] / "reports" / "input-proof.json"
    input_proof_path.unlink()
    missing_verifier = runtime_module._construct_runtime(
        cfg, tmp_path / "state-missing-verifier" / "admission.sqlite3",
        runner=EvidenceOrcaRunner(run_id="run_123456", tasks=tasks,
                                  dispatches=dispatches, messages=messages),
        repository_root=repo,
    )
    attach_coordinator_mailbox(missing_verifier, messages)
    missing_verifier_context = missing_verifier.evidence(missing_verifier._registrations[0])
    missing_verifier_result = evaluate_contract(
        missing_verifier._registrations[0].contract, missing_verifier_context,
    )
    assert missing_verifier_result.state == DependencyState.PENDING
    assert missing_verifier_context.facts["graph-input"].state == FactState.PENDING
    assert missing_verifier_context.facts["graph-input"].evidence_id is None
    write_proofs(cfg, input_bytes)

    (roots["input-source"] / "evidence" / "input.json").write_bytes(input_bad_bytes)
    negative_cfg = make_config(input_bad_bytes)
    write_proofs(negative_cfg, input_bad_bytes)
    negative_runner = EvidenceOrcaRunner(
        run_id="run_123456", tasks=tasks, dispatches=dispatches, messages=messages,
    )
    negative = runtime_module._construct_runtime(
        negative_cfg, tmp_path / "state-negative" / "admission.sqlite3",
        runner=negative_runner, repository_root=repo,
    )
    attach_coordinator_mailbox(negative, messages)
    with pytest.raises(RuntimeConfigError, match="pinned schema const"):
        negative.evidence(negative._registrations[0])


def test_launch_requires_owned_store_claim_and_bind_authenticates_exact_orca_receipt(tmp_path):
    cfg = ordinary_local_config()
    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    runner = LaunchOrcaRunner()
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    registration = runtime._registrations[0]
    gates = runtime.gates(runtime.run_id, registration.task_id)
    assert gates.clear
    intent_id = controller._identity(
        "intent", runtime.run_id, registration.task_id, runtime.scope.campaign_id,
        registration.contract.fingerprint,
    )
    intent = runtime.store.admit_intent(
        intent_id=intent_id, task_id=registration.task_id, run_id=runtime.run_id,
        campaign_id=runtime.scope.campaign_id,
        contract_fingerprint=registration.contract.fingerprint,
        campaign_fingerprint=registration.campaign_fingerprint,
        retry_limit=registration.retry_limit, expected_version=0,
    )
    claimed = runtime.store.claim_delivery(
        intent_id, expected_version=intent.version, attempt_id="attempt_123456",
    )
    observed = {}
    actual_start = runtime.transport.start_task_worker

    def capture_start(*args, **kwargs):
        observed.update(kwargs)
        observed["placement"] = args[3]
        return actual_start(*args, **kwargs)

    runtime.transport.start_task_worker = capture_start
    outcome = runtime.launch(registration, claimed.attempt_id)
    assert outcome.dispatch_id == "ctx_765432"
    assert observed["store_claim_id"].startswith("store-claim:")
    assert observed["item"] == cfg["item_number"]
    assert observed.get("retry_of") is None
    bound = runtime.bind_launch(intent_id, claimed.attempt_id, outcome)
    assert bound.dispatch_id == "ctx_765432"
    assert bound.state == "CLAIMED"


def test_launch_without_exact_durable_claim_never_calls_orca(tmp_path):
    cfg = config()
    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    runner = LaunchOrcaRunner()
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    with pytest.raises(RuntimeConfigError, match="durable claim"):
        runtime.launch(runtime._registrations[0], "attempt_123456")
    assert not runner.started
    assert not any(argv[2] == "worker-start" for argv in runner.calls)


def test_recovered_dispatch_absence_stays_unknown_not_no_effect(tmp_path):
    cfg = config()
    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    runner = LaunchOrcaRunner()
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    registration = runtime._registrations[0]
    intent_id = controller._identity(
        "intent", runtime.run_id, registration.task_id, runtime.scope.campaign_id,
        registration.contract.fingerprint,
    )
    intent = runtime.store.admit_intent(
        intent_id=intent_id, task_id=registration.task_id, run_id=runtime.run_id,
        campaign_id=runtime.scope.campaign_id,
        contract_fingerprint=registration.contract.fingerprint,
        campaign_fingerprint=registration.campaign_fingerprint,
        retry_limit=registration.retry_limit, expected_version=0,
    )
    claim = runtime.store.claim_delivery(
        intent_id, expected_version=intent.version, attempt_id="attempt_123456",
    )
    recovered = runtime.reconcile_launch(intent_id, registration, claim.attempt_id)
    assert recovered.state == "UNKNOWN"
    assert all(event["event_type"] != "NO_EFFECT" for event in runtime.store.events(intent_id))
    assert runtime.store.events(intent_id)[-1]["payload"]["observation"] == "UNKNOWN"


def test_settled_failure_receipt_and_retry_use_exact_durable_prior_and_claim(tmp_path):
    cfg = ordinary_local_config()
    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    runner = RetryOrcaRunner(last_failure=json.dumps({
        "provenance": "worker_report", "outcome": "failed",
        "messageId": "msg_23456789abcd", "reportedBy": "worker-123",
        "subject": None, "body": None, "completedBy": None, "filesModified": [],
        "reportPath": None, "completedAt": "2026-12-16T06:00:00Z",
    }))
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    registration = runtime._registrations[0]
    intent_id = controller._identity(
        "intent", runtime.run_id, registration.task_id, runtime.scope.campaign_id,
        registration.contract.fingerprint,
    )
    intent = runtime.store.admit_intent(
        intent_id=intent_id, task_id=registration.task_id, run_id=runtime.run_id,
        campaign_id=runtime.scope.campaign_id,
        contract_fingerprint=registration.contract.fingerprint,
        campaign_fingerprint=registration.campaign_fingerprint,
        retry_limit=registration.retry_limit, expected_version=0,
    )
    failed_claim = runtime.store.claim_delivery(
        intent_id, expected_version=intent.version, attempt_id="attempt_123456",
    )
    runtime.store.bind_dispatch(
        intent_id, expected_version=failed_claim.version, attempt_id=failed_claim.attempt_id,
        actual_dispatch_id="ctx_765432", authenticated_receipt_ref="orca-receipt:prior",
    )
    failed = runtime.store.get_intent(intent_id)
    receipt = runtime.settled_failure_receipt(runtime.run_id, registration.task_id, "ctx_765432")
    assert isinstance(receipt, controller.SettledFailureReceipt)
    assert receipt.observation == "FAILED" and receipt.authenticated_ref.startswith("orca-settled-failure:")
    retained_reports = runtime.report_messages(runtime.run_id)
    assert len(retained_reports) == 1 and retained_reports[0].report_path is None
    assert runtime.delivery_context(runtime.run_id, (registration,), retained_reports[0]) is None
    runtime.store.record_worker_result(
        intent_id, attempt_id=failed.attempt_id, dispatch_id="ctx_765432",
        result="FAILED", outcome="worker reported failure",
    )
    assert runtime.gates(runtime.run_id, registration.task_id).clear
    retry_clock = time.time() + 1000
    runtime.store.clock = lambda: retry_clock
    authorized = runtime.store.authorize_failed_retry(
        intent_id, expected_version=runtime.store.get_intent(intent_id).version,
        attempt_id=failed.attempt_id, failed_dispatch_id="ctx_765432",
        authenticated_settled_failure_ref=receipt.authenticated_ref,
        verified_prerequisite_ref="verified-prerequisite:current",
    )
    runtime.store.clock = lambda: retry_clock + 2
    claim = runtime.store.claim_delivery(
        intent_id, expected_version=authorized.version, attempt_id="attempt_234567",
    )
    observed = {}
    actual_start = runtime.transport.start_task_worker

    def capture_start(*args, **kwargs):
        observed.update(kwargs)
        observed["placement"] = args[3]
        return actual_start(*args, **kwargs)

    runtime.transport.start_task_worker = capture_start
    outcome = runtime.launch(registration, claim.attempt_id, retry_of="ctx_765432")
    assert outcome.dispatch_id == "ctx_876543"
    assert observed["retry_of"] == "ctx_765432"
    assert observed["store_claim_id"].startswith("store-claim:")
    assert observed["placement"].kind == "existing"
    assert observed["placement"].workspace_id == "id:workspace-123"


def test_aged_out_failure_uses_exact_retained_dispatch_and_shared_report_identity(tmp_path):
    from tools.verification.orca_blocker_report import parse_retained_failure, read_report_file

    cfg = ordinary_local_config()
    repo = tmp_path / "mjobs"
    init_mjobs_repo(repo)
    workspace = repo / "workspace-123"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach",
                    str(workspace), "HEAD"], check=True, capture_output=True)
    (workspace / "evidence").mkdir()
    report = {
        "schema": "mjobs.orca_blocker_report", "version": 1,
        "run_id": "run_123456", "task_id": "task_123456", "dispatch_id": "ctx_765432",
        "class": "temporary_missing_evidence", "missing_dependencies": ["graph-source"],
        "evidence_refs": [{"type": "sha256", "value": "a" * 64}],
        "recommended_action": "wait", "summary": "upstream evidence is not ready",
    }
    report_path = workspace / "evidence" / "blocker.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    retained_record = {
        "provenance": "worker_report", "outcome": "failed",
        "messageId": "msg_23456789abcd", "reportedBy": "worker-123",
        "subject": None, "body": None, "completedBy": None, "filesModified": [],
        "reportPath": "evidence/blocker.json", "completedAt": "2026-12-16T06:00:00Z",
    }
    runner = RetryOrcaRunner(last_failure=json.dumps(retained_record))
    runtime = runtime_module._construct_runtime(
        cfg, tmp_path / "state" / "admission.sqlite3", runner=runner, repository_root=repo,
    )
    registration = runtime._registrations[0]
    intent_id = controller._identity(
        "intent", runtime.run_id, registration.task_id, runtime.scope.campaign_id,
        registration.contract.fingerprint,
    )
    intent = runtime.store.admit_intent(
        intent_id=intent_id, task_id=registration.task_id, run_id=runtime.run_id,
        campaign_id=runtime.scope.campaign_id,
        contract_fingerprint=registration.contract.fingerprint,
        campaign_fingerprint=registration.campaign_fingerprint,
        retry_limit=registration.retry_limit, expected_version=0,
    )
    claim = runtime.store.claim_delivery(intent_id, expected_version=intent.version,
                                         attempt_id="attempt_123456")
    runtime.store.bind_dispatch(
        intent_id, expected_version=claim.version, attempt_id=claim.attempt_id,
        actual_dispatch_id="ctx_765432", authenticated_receipt_ref="orca-receipt:prior",
    )
    messages = runtime.report_messages(runtime.run_id)
    assert len(messages) == 1
    retained = messages[0]
    assert isinstance(retained, orca_adapter.RetainedWorkerFailure)
    assert retained.message_id == "msg_23456789abcd"
    context = runtime.delivery_context(runtime.run_id, (registration,), retained)
    assert context is not None
    parsed = parse_retained_failure(
        run_id=retained.run_id, task_id=retained.task_id, dispatch_id=retained.dispatch_id,
        message_id=retained.message_id, reported_by=retained.reported_by,
        report_path=retained.report_path, expected=context.expected,
        read_report=lambda path: read_report_file(path, context.report_root),
    )
    assert parsed.identity.key == "orca-msg:run_123456:msg_23456789abcd"
    assert parsed.identity.sequence is None
    assert not parsed.evidence_verified and not parsed.authorizes_remediation
    receipt = runtime.settled_failure_receipt(runtime.run_id, registration.task_id, "ctx_765432")
    assert isinstance(receipt, controller.SettledFailureReceipt)
    runtime.store.record_worker_result(
        intent_id, attempt_id=claim.attempt_id, dispatch_id="ctx_765432",
        result="FAILED", outcome="worker reported a blocker",
    )

    wrong_dispatch = orca_adapter.RetainedWorkerFailure(
        retained.run_id, retained.task_id, "ctx_999999", retained.message_id,
        retained.reported_by, retained.report_path, retained.completed_at,
    )
    assert runtime.delivery_context(runtime.run_id, (registration,), wrong_dispatch) is None
    wrong_sender = orca_adapter.RetainedWorkerFailure(
        retained.run_id, retained.task_id, retained.dispatch_id, retained.message_id,
        "worker-unregistered", retained.report_path, retained.completed_at,
    )
    assert runtime.delivery_context(runtime.run_id, (registration,), wrong_sender) is None
    live_row = {"id": "msg_34567890abcd", "run_id": runtime.run_id, "sequence": 9,
                "type": "worker_done", "from_handle": registration.sender_handle,
                "to_handle": f"run:{runtime.run_id}", "payload": "{}"}
    runtime.transport.read_coordinator_inbox = lambda run_id, limit: orca_adapter.CoordinatorInbox(
        (live_row,), truncated=True,
    )
    runtime.transport.read_retained_worker_failure = lambda *_args: (_ for _ in ()).throw(
        orca_adapter.AdapterError("uncertain retained lifecycle")
    )
    assert runtime.report_messages(runtime.run_id) == (live_row,)
