"""Operator disposition workflow for blocked shared AI budget holds (MJ-REF-015)."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import create_engine, select

from cli import ai_budget_disposition as disposition_cli
from services.ai.providers import AIProviderError, OpenAICompatibleProvider
from services.ai.shared_admission import (
    AdmissionBudget, AdmissionLimitScope, MAX_BUDGET_MICROS,
    SharedBudgetDispositionError, SharedBudgetRejected,
)
from services.ai.shared_admission_store import (
    SQLAlchemySharedAdmissionAuthority, _budget_holds, _budget_totals,
)
from services.ai.telemetry import LLMTelemetryEngine


WIDE = (AdmissionLimitScope("workspace", 8, None), AdmissionLimitScope("provider", 8, None))
WORKSPACE = "workspace-fixture"
PROVIDER = "openai-compatible"
TASK = "job_scoring"


class SharedBudgetDisposition385Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "disposition-385.sqlite3"
        self.url = "sqlite:///" + self.path.as_posix()
        self.engine = create_engine(self.url, connect_args={"timeout": 5})
        self.addCleanup(self.engine.dispose)
        SQLAlchemySharedAdmissionAuthority.create_test_schema(self.engine)
        self.authority = SQLAlchemySharedAdmissionAuthority(self.engine)

    def _budget(self, **overrides):
        values = dict(
            liability_micros=2_000_000,
            workspace_ceiling_micros=10_000_000,
            provider_ceiling_micros=10_000_000,
            task=TASK,
            task_ceiling_micros=10_000_000,
        )
        values.update(overrides)
        return AdmissionBudget(**values)

    def _acquire(self, token, *, budget=None, workspace=WORKSPACE, provider=PROVIDER):
        return self.authority.acquire(
            workspace_id=workspace, provider=provider, owner_token=token,
            timeout_seconds=0, lease_seconds=30, limits=WIDE, rate_window_seconds=60,
            cancellation_event=None, budget=budget,
        )

    def _totals(self):
        with self.engine.connect() as connection:
            rows = connection.execute(select(_budget_totals)).mappings().all()
        return {row["scope_key"]: (row["settled_micros"], row["held_micros"]) for row in rows}

    def _holds(self):
        with self.engine.connect() as connection:
            rows = connection.execute(select(_budget_holds)).mappings().all()
        return sorted((row["owner_token"], row["state"], row["liability_micros"],
                       row["settled_micros"]) for row in rows)

    def _uncertain(self, token="owner-uncertain", **budget):
        lease = self._acquire(token, budget=self._budget(**budget))
        lease.mark_dispatched()
        lease.release()
        return token

    def _dispose(self, token, action, cost=None, **scope):
        options = dict(workspace_id=WORKSPACE, provider=PROVIDER, task=TASK)
        options.update(scope)
        return self.authority.dispose_blocked_budget_hold(
            **options, owner_token=token, action=action,
            verified_cost_micros=cost,
        )

    def test_list_reports_only_blocked_holds_and_scope_totals(self):
        empty = self.authority.list_blocked_budget_holds(
            workspace_id=WORKSPACE, provider=PROVIDER, task=TASK)
        self.assertEqual(empty["blocked_holds"], [])
        self.assertFalse(empty["scopes"]["task"]["blocked"])

        settled = self._acquire("owner-settled", budget=self._budget())
        settled.mark_dispatched()
        settled.settle(1_000_000)
        self._uncertain("owner-uncertain")

        result = self.authority.list_blocked_budget_holds(
            workspace_id=WORKSPACE, provider=PROVIDER, task=TASK)
        self.assertTrue(result["scopes"]["workspace"]["blocked"])
        self.assertEqual(result["scopes"]["task"]["blocked_state"], "uncertain")
        self.assertEqual(result["scopes"]["task"]["settled_micros"], 1_000_000)
        self.assertEqual(result["scopes"]["task"]["held_micros"], 2_000_000)
        self.assertEqual(result["scopes"]["task"]["committed_micros"], 3_000_000)
        owners = [row["owner_token"] for row in result["blocked_holds"]]
        self.assertEqual(owners, ["owner-uncertain"])
        by_owner = {row["owner_token"]: row["holds"] for row in result["blocked_holds"]}
        self.assertEqual(
            {row["state"] for row in by_owner["owner-uncertain"]}, {"uncertain"})
        self.assertEqual(
            {row["scope"] for row in by_owner["owner-uncertain"]},
            {"workspace", "provider", "task"},
        )
        self.assertNotIn("owner-settled", owners)
        serialized = json.dumps(result)
        self.assertNotIn("prompt", serialized.lower())

    def test_list_reports_over_liability_state_and_blocked_scopes(self):
        lease = self._acquire("owner-over", budget=self._budget())
        lease.mark_dispatched()
        lease.settle(3_000_000)
        result = self.authority.list_blocked_budget_holds(
            workspace_id=WORKSPACE, provider=PROVIDER, task=TASK)
        self.assertEqual(result["scopes"]["task"]["blocked_state"], "over_liability")
        self.assertEqual(result["scopes"]["task"]["settled_micros"], 3_000_000)
        self.assertEqual(result["scopes"]["task"]["held_micros"], 0)
        self.assertEqual(
            [row["owner_token"] for row in result["blocked_holds"]], ["owner-over"])
        holds = result["blocked_holds"][0]["holds"]
        self.assertEqual({row["state"] for row in holds}, {"over_liability"})
        self.assertEqual({row["settled_micros"] for row in holds}, {3_000_000})

    def test_settle_uncertain_hold_with_verified_cost_clears_all_scopes_and_blocks_retry(self):
        token = self._uncertain()
        with self.assertRaises(SharedBudgetRejected):
            self._acquire("owner-blocked", budget=self._budget())

        result = self._dispose(token, "settle_verified_cost", cost=500_000)
        self.assertEqual(result["action"], "settle_verified_cost")
        self.assertEqual({row["state"] for row in result["holds"]}, {"settled"})
        self.assertEqual({row["settled_micros"] for row in result["holds"]}, {500_000})
        self.assertEqual(
            {row["scope"] for row in result["holds"]}, {"workspace", "provider", "task"})
        for scope in ("workspace", "provider", "task"):
            self.assertEqual(result["scopes"][scope]["settled_micros"], 500_000)
            self.assertEqual(result["scopes"][scope]["held_micros"], 0)
            self.assertFalse(result["scopes"][scope]["blocked"])
        self.assertTrue(all(value == (500_000, 0) for value in self._totals().values()))
        self.assertEqual({row[1] for row in self._holds()}, {"settled"})

        blocked_before = self._totals()
        with self.assertRaises(SharedBudgetDispositionError) as repeated:
            self._dispose(token, "settle_verified_cost", cost=500_000)
        self.assertEqual(repeated.exception.code, "AI_BUDGET_HOLD_NOT_ACTIONABLE")
        self.assertEqual(self._totals(), blocked_before)

        next_lease = self._acquire("owner-next", budget=self._budget())
        next_lease.release()
        self.assertTrue(all(value == (500_000, 0) for value in self._totals().values()))

    def test_settle_verified_cost_above_liability_reblocks_then_acknowledge_clears(self):
        token = self._uncertain()
        result = self._dispose(token, "settle_verified_cost", cost=3_000_000)
        self.assertEqual({row["state"] for row in result["holds"]}, {"over_liability"})
        self.assertEqual({row["settled_micros"] for row in result["holds"]}, {3_000_000})
        self.assertTrue(all(value == (3_000_000, 0) for value in self._totals().values()))
        self.assertTrue(result["scopes"]["task"]["blocked"])
        self.assertEqual(result["scopes"]["task"]["blocked_state"], "over_liability")
        with self.assertRaises(SharedBudgetRejected):
            self._acquire("owner-blocked", budget=self._budget())

        acknowledged = self._dispose(token, "acknowledge_over_liability")
        self.assertEqual({row["state"] for row in acknowledged["holds"]}, {"acknowledged"})
        self.assertEqual(
            {row["settled_micros"] for row in acknowledged["holds"]}, {3_000_000})
        self.assertTrue(all(value == (3_000_000, 0) for value in self._totals().values()))
        for scope in ("workspace", "provider", "task"):
            self.assertFalse(acknowledged["scopes"][scope]["blocked"])
        with self.assertRaises(SharedBudgetDispositionError) as repeated:
            self._dispose(token, "acknowledge_over_liability")
        self.assertEqual(repeated.exception.code, "AI_BUDGET_HOLD_NOT_ACTIONABLE")

        next_lease = self._acquire("owner-next", budget=self._budget(liability_micros=2_000_000))
        next_lease.release()
        self.assertTrue(all(value == (3_000_000, 0) for value in self._totals().values()))

    def test_over_liability_requires_acknowledge_and_preserves_full_settled_cost(self):
        lease = self._acquire("owner-over", budget=self._budget())
        lease.mark_dispatched()
        lease.settle(3_000_000)
        totals = self._totals()

        with self.assertRaises(SharedBudgetDispositionError) as wrong_action:
            self._dispose("owner-over", "settle_verified_cost", cost=500_000)
        self.assertEqual(wrong_action.exception.code, "AI_BUDGET_HOLD_NOT_ACTIONABLE")
        self.assertEqual(self._totals(), totals)

        result = self._dispose("owner-over", "acknowledge_over_liability")
        self.assertEqual({row["state"] for row in result["holds"]}, {"acknowledged"})
        self.assertEqual(self._totals(), totals)
        self.assertFalse(result["scopes"]["task"]["blocked"])
        listed = self.authority.list_blocked_budget_holds(
            workspace_id=WORKSPACE, provider=PROVIDER, task=TASK)
        self.assertEqual(listed["blocked_holds"], [])
        next_lease = self._acquire("owner-next", budget=self._budget())
        next_lease.release()

    def test_zero_cost_verified_settlement_clears_block(self):
        token = self._uncertain()
        result = self._dispose(token, "settle_verified_cost", cost=0)
        self.assertEqual({row["state"] for row in result["holds"]}, {"settled"})
        self.assertEqual({row["settled_micros"] for row in result["holds"]}, {0})
        self.assertTrue(all(value == (0, 0) for value in self._totals().values()))
        self.assertFalse(result["scopes"]["task"]["blocked"])
        lease = self._acquire("owner-next", budget=self._budget())
        lease.release()

    def test_disposition_scope_guard_and_input_validation(self):
        token = self._uncertain()
        before = self._totals()
        for scope in ({"workspace_id": "other-workspace"},
                      {"provider": "other-provider"},
                      {"task": "resume_tailoring"}):
            with self.subTest(scope=scope):
                with self.assertRaises(SharedBudgetDispositionError) as rejected:
                    self._dispose(token, "settle_verified_cost", cost=1, **scope)
                self.assertEqual(rejected.exception.code, "AI_BUDGET_HOLD_NOT_FOUND")
        with self.assertRaises(SharedBudgetDispositionError) as missing:
            self._dispose("owner-missing", "acknowledge_over_liability")
        self.assertEqual(missing.exception.code, "AI_BUDGET_HOLD_NOT_FOUND")
        with self.assertRaises(SharedBudgetDispositionError) as wrong_ack:
            self._dispose(token, "acknowledge_over_liability")
        self.assertEqual(wrong_ack.exception.code, "AI_BUDGET_HOLD_NOT_ACTIONABLE")

        for action, cost in (
            ("bogus", 1),
            ("settle_verified_cost", None),
            ("settle_verified_cost", True),
            ("settle_verified_cost", 1.5),
            ("settle_verified_cost", -1),
            ("settle_verified_cost", MAX_BUDGET_MICROS + 1),
            ("acknowledge_over_liability", 1),
        ):
            with self.subTest(action=action, cost=cost):
                with self.assertRaises(SharedBudgetDispositionError) as invalid:
                    self._dispose(token, action, cost=cost)
                self.assertEqual(invalid.exception.code, "AI_BUDGET_DISPOSITION_INVALID")
        with self.assertRaises(SharedBudgetDispositionError) as bad_owner:
            self._dispose("", "settle_verified_cost", cost=1)
        self.assertEqual(bad_owner.exception.code, "AI_BUDGET_DISPOSITION_INVALID")
        self.assertEqual(self._totals(), before)

    def test_task_only_hold_requires_task_scope_for_disposition(self):
        lease = self._acquire(
            "owner-task", budget=self._budget(workspace_ceiling_micros=None,
                                              provider_ceiling_micros=None))
        lease.mark_dispatched()
        lease.release()
        self.assertEqual(len(self._totals()), 1)
        listed = self.authority.list_blocked_budget_holds(
            workspace_id=WORKSPACE, provider=PROVIDER)
        self.assertEqual(listed["blocked_holds"], [])
        with self.assertRaises(SharedBudgetDispositionError) as unscoped:
            self.authority.dispose_blocked_budget_hold(
                workspace_id=WORKSPACE, provider=PROVIDER, task=None,
                owner_token="owner-task", action="settle_verified_cost",
                verified_cost_micros=1_000)
        self.assertEqual(unscoped.exception.code, "AI_BUDGET_HOLD_NOT_FOUND")

        scoped = self.authority.list_blocked_budget_holds(
            workspace_id=WORKSPACE, provider=PROVIDER, task=TASK)
        self.assertEqual(len(scoped["blocked_holds"]), 1)
        self.assertEqual(scoped["blocked_holds"][0]["owner_token"], "owner-task")
        result = self._dispose("owner-task", "settle_verified_cost", cost=1_000)
        self.assertEqual(len(result["holds"]), 1)
        self.assertEqual(result["holds"][0]["scope"], "task")
        self.assertEqual(result["scopes"]["task"]["settled_micros"], 1_000)
        self.assertFalse(result["scopes"]["task"]["blocked"])

    def test_engine_unknown_cost_hold_unblocks_after_operator_settlement(self):
        events = []
        engine = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            task_budget_ceilings_usd={TASK: 1.0},
            shared_admission=self.authority,
            budget_warning_listener=events.append,
        )
        requests = []
        provider = OpenAICompatibleProvider(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: requests.append(request) or responses.pop(0)
                ),
                **kwargs,
            )
        )
        responses = [
            httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}),
            httpx.Response(200, json={
                "choices": [{"message": {"content": "after-disposition"}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cost": 0.001},
            }),
        ]
        with patch(
            "services.ai.providers.openai_compatible.get_default_telemetry_engine",
            return_value=engine,
        ):
            self.assertEqual(provider.generate(
                task=TASK, model="gpt-4o", prompt="synthetic private prompt",
                timeout_seconds=1,
            ), "ok")
            self.assertEqual(
                engine.get_summary()["recent_attempts"][-1]["budget_settlement_status"],
                "UNCERTAIN",
            )
            with self.assertRaises(AIProviderError) as blocked:
                provider.generate(
                    task=TASK, model="gpt-4o", prompt="synthetic private prompt",
                    timeout_seconds=1,
                )
            self.assertEqual(blocked.exception.code, "AI_PROVIDER_BUDGET_EXCEEDED")
            listed = self.authority.list_blocked_budget_holds(
                workspace_id="workspace", provider=PROVIDER, task=TASK)
            self.assertEqual(len(listed["blocked_holds"]), 1)
            owner_token = listed["blocked_holds"][0]["owner_token"]
            self.authority.dispose_blocked_budget_hold(
                workspace_id="workspace", provider=PROVIDER, task=TASK,
                owner_token=owner_token, action="settle_verified_cost",
                verified_cost_micros=1_000,
            )
            self.assertEqual(provider.generate(
                task=TASK, model="gpt-4o", prompt="synthetic private prompt",
                timeout_seconds=1,
            ), "after-disposition")
        self.assertEqual(len(requests), 2)
        self.assertEqual(
            engine.get_summary()["recent_attempts"][-1]["budget_settlement_status"],
            "SETTLED",
        )
        self.assertEqual(
            self.authority.read_budget_totals(
                workspace_id="workspace", provider=PROVIDER, task=TASK,
            )["task"]["settled_micros"],
            2_000,
        )
        self.assertNotIn("synthetic private prompt", json.dumps(listed))

    def test_cli_list_settle_acknowledge_and_errors_are_sanitized(self):
        token = self._uncertain()
        env = {"MJOBS_DATABASE_URL": self.url}
        base = ["--workspace-id", WORKSPACE, "--provider", PROVIDER, "--task", TASK]

        with patch.dict(os.environ, env, clear=False):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(disposition_cli.main(["list"] + base), 0)
            listed = json.loads(output.getvalue())
            self.assertEqual(
                [row["owner_token"] for row in listed["blocked_holds"]], [token])

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(disposition_cli.main(
                    ["settle"] + base + [
                        "--owner-token", token, "--verified-cost-usd", "0.75",
                    ]), 0)
            settled = json.loads(output.getvalue())
            self.assertEqual(settled["action"], "settle_verified_cost")
            self.assertEqual(settled["scopes"]["task"]["settled_micros"], 750_000)
            self.assertFalse(settled["scopes"]["task"]["blocked"])

            over = self._acquire("owner-over", budget=self._budget())
            over.mark_dispatched()
            over.settle(3_000_000)
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(disposition_cli.main(
                    ["acknowledge"] + base + ["--owner-token", "owner-over"]), 0)
            acknowledged = json.loads(output.getvalue())
            self.assertEqual(
                {row["state"] for row in acknowledged["holds"]}, {"acknowledged"})
            self.assertEqual(acknowledged["scopes"]["task"]["settled_micros"], 3_750_000)

            before = self._totals()
            errors = io.StringIO()
            with redirect_stderr(errors):
                self.assertEqual(disposition_cli.main(
                    ["settle", "--workspace-id", WORKSPACE, "--provider", PROVIDER,
                     "--task", TASK, "--owner-token", token,
                     "--verified-cost-usd", "0.0000001"]), 1)
            self.assertEqual(
                json.loads(errors.getvalue())["code"], "AI_BUDGET_DISPOSITION_INVALID")
            self.assertEqual(self._totals(), before)

            errors = io.StringIO()
            with redirect_stderr(errors):
                self.assertEqual(disposition_cli.main(
                    ["acknowledge"] + base + ["--owner-token", "owner-missing"]), 1)
            self.assertEqual(
                json.loads(errors.getvalue())["code"], "AI_BUDGET_HOLD_NOT_FOUND")

            empty_url = "sqlite:///" + (Path(self.directory.name) / "empty.sqlite3").as_posix()
            with patch.dict(os.environ, {"MJOBS_DATABASE_URL": empty_url}, clear=False):
                errors = io.StringIO()
                with redirect_stderr(errors):
                    self.assertEqual(disposition_cli.main(["list"] + base), 1)
                self.assertEqual(
                    json.loads(errors.getvalue())["code"],
                    "AI_SHARED_ADMISSION_UNAVAILABLE",
                )


if __name__ == "__main__":
    unittest.main()
