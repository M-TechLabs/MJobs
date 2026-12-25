"""Deployed PostgreSQL/Redis/RQ verification for shared AI budgets and telemetry.

MJ-REF-015 (#385). Opt-in only via explicitly disposable loopback fixtures:
MJOBS_SHARED_ADMISSION_POSTGRES_URL (or MJOBS_TEST_POSTGRES_URL) and
MJOBS_AI_REDIS_TEST_URL. Each class creates and drops a private PostgreSQL
schema after running the real Alembic migration chain. Provider traffic uses
httpx.MockTransport only: no live provider, credential, prompt persistence, or
external network call is involved. Missing fixture variables skip as NOT_RUN.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from alembic import command
from alembic.config import Config
from redis import Redis
from rq import Queue
from rq.job import Job
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from cli import ai_budget_disposition as disposition_cli
from fixtures.postgres_ci_template import disposable_url
from services.ai.providers import AIProviderError, OpenAICompatibleProvider
from services.ai.shared_admission import (
    AdmissionBudget, AdmissionLimitScope, SharedBudgetRejected,
)
from services.ai.shared_admission_store import (
    SQLAlchemySharedAdmissionAuthority,
)
from services.ai.telemetry import LLMTelemetryEngine


ROOT = Path(__file__).resolve().parents[2]
POSTGRES_URL = (
    os.environ.get("MJOBS_SHARED_ADMISSION_POSTGRES_URL")
    or os.environ.get("MJOBS_TEST_POSTGRES_URL")
)
REDIS_URL = os.environ.get("MJOBS_AI_REDIS_TEST_URL")
WIDE = (
    AdmissionLimitScope("workspace", 8, None),
    AdmissionLimitScope("provider", 8, None),
)
TASK = "job_scoring"
PROVIDER = "openai-compatible"
MODEL = "gpt-4o"
SYNTHETIC_PROMPT = "synthetic private prompt for deployed fork verification"
TEN_USD = 10_000_000
TWO_USD = 2_000_000


def admit_redis_url(value: str) -> str:
    """Accept only a disposable loopback Redis database 15 URL without credentials."""
    if not isinstance(value, str) or not value:
        raise ValueError("Disposable loopback Redis database 15 required")
    target = urlsplit(value)
    try:
        port = target.port
    except ValueError:
        raise ValueError("Disposable loopback Redis database 15 required") from None
    if (
        target.scheme != "redis"
        or target.hostname not in {"127.0.0.1", "localhost", "::1"}
        or port is None
        or not 1 <= port <= 65535
        or target.path != "/15"
        or target.username
        or target.password
        or target.query
        or target.fragment
    ):
        raise ValueError("Disposable loopback Redis database 15 required")
    return value


def _safe_attempt(attempt: dict) -> dict:
    keys = (
        "task", "provider", "model", "status", "prompt_tokens",
        "completion_tokens", "total_tokens", "estimated_cost",
        "cost_provenance", "actual_billed_cost_usd",
        "actual_billed_cost_provenance", "budget_settlement_status",
        "reserved_liability_usd", "request_sent", "fallback_reason",
        "error_code", "usage_provenance", "provider_request_id",
    )
    return {key: attempt.get(key) for key in keys}


def _safe_scope(scope: dict) -> dict:
    return {
        key: scope.get(key)
        for key in (
            "budget_ceiling_usd", "budget_spend_usd",
            "budget_warning_triggered", "budget_cost_status",
        )
    }


def _safe_summary(summary: dict) -> dict:
    attempts = summary.get("recent_attempts") or []
    return {
        "total_calls": summary.get("total_calls"),
        "total_cost_usd": summary.get("total_cost_usd"),
        "actual_billed_cost_usd": summary.get("actual_billed_cost_usd"),
        "actual_billed_cost_provenance": summary.get("actual_billed_cost_provenance"),
        "budget_ceiling_usd": summary.get("budget_ceiling_usd"),
        "budget_remaining_usd": summary.get("budget_remaining_usd"),
        "budget_warning_triggered": summary.get("budget_warning_triggered"),
        "by_task": {
            key: _safe_scope(value)
            for key, value in (summary.get("by_task") or {}).items()
        },
        "by_provider": {
            key: _safe_scope(value)
            for key, value in (summary.get("by_provider") or {}).items()
        },
        "last_attempt": _safe_attempt(attempts[-1]) if attempts else None,
    }


def rq_budget_telemetry_job(mode: str) -> dict:
    """RQ job executed in a forked work horse against the deployed fixture.

    The return value is a bounded, sanitized receipt: no prompt text, response
    content, credentials, or fixture URLs.
    """
    from services.ai import telemetry

    engine_before = telemetry._DEFAULT_ENGINE
    result: dict[str, object] = {
        "mode": mode,
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "has_fork": hasattr(os, "fork"),
        "engine_reset_before_job": engine_before is None,
    }
    responses = []
    if mode == "settle_estimate":
        responses = [httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 10_000, "completion_tokens": 0},
        })]
    elif mode == "billed_warning":
        responses = [httpx.Response(200, json={
            "id": "chatcmpl-rq-385",
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cost": 0.02},
        })]
    elif mode == "unknown_cost":
        responses = [httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
        })]
    requests_sent: list[int] = []
    provider = OpenAICompatibleProvider(
        client_factory=lambda **kwargs: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: requests_sent.append(1) or responses.pop(0)
            ),
            **kwargs,
        )
    )
    if mode == "blocked":
        engine = telemetry.get_default_telemetry_engine()
        before = engine.get_summary()
        try:
            provider.generate(
                task=TASK, model=MODEL, prompt=SYNTHETIC_PROMPT, timeout_seconds=5,
            )
            result["blocked_code"] = None
        except AIProviderError as error:
            result["blocked_code"] = error.code
        after = engine.get_summary()
        result.update({
            "request_count": len(requests_sent),
            "summary_before": _safe_summary(before),
            "summary_after": _safe_summary(after),
        })
        return result

    response = provider.generate(
        task=TASK, model=MODEL, prompt=SYNTHETIC_PROMPT, timeout_seconds=5,
    )
    engine = telemetry.get_default_telemetry_engine()
    summary = engine.get_summary()
    result.update({
        "response": response,
        "request_count": len(requests_sent),
        "summary": _safe_summary(summary),
    })
    return result


WORKER_BOOTSTRAP = """
import os
from redis import Redis
from rq import SimpleWorker, Worker

from services.ai import telemetry

redis = Redis.from_url(
    os.environ["MJOBS_AI_REDIS_TEST_URL"],
    socket_connect_timeout=2,
    socket_timeout=5,
)
# Open the default engine and PostgreSQL pool in the worker parent so a real
# RQ fork must demonstrably reset the child's inherited process state.
engine = telemetry.get_default_telemetry_engine()
engine.shared_admission.read_budget_totals(
    workspace_id=engine.workspace_id,
    provider="openai-compatible",
    task="job_scoring",
)
worker_type = Worker if hasattr(os, "fork") else SimpleWorker
worker = worker_type([os.environ["TEST_RQ_BUDGET_QUEUE"]], connection=redis)
worker.work(burst=True, logging_level="WARNING")
"""


@unittest.skipUnless(
    POSTGRES_URL,
    "NOT_RUN: disposable loopback MJOBS_SHARED_ADMISSION_POSTGRES_URL or "
    "MJOBS_TEST_POSTGRES_URL absent",
)
class _DeployedPostgresCase(unittest.TestCase):
    """Shared private-schema PostgreSQL fixture and pure helpers."""

    @classmethod
    def setUpClass(cls):
        cls.base_url = disposable_url(POSTGRES_URL)
        cls.schema = "mjobs_ai_ref015_" + uuid4().hex
        cls.admin = create_engine(
            cls.base_url, hide_parameters=True, pool_pre_ping=True,
        )
        with cls.admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{cls.schema}"'))
        cls.scoped_url = cls.base_url.update_query_dict({
            "options": (
                f"-csearch_path={cls.schema} -clock_timeout=5000 "
                "-cstatement_timeout=30000"
            ),
            "connect_timeout": "3",
        }).render_as_string(hide_password=False)
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "migrations"))
        config.set_main_option("sqlalchemy.url", cls.scoped_url.replace("%", "%%"))
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": cls.scoped_url}):
            command.upgrade(config, "head")
        cls.engine = create_engine(
            cls.scoped_url, hide_parameters=True, pool_pre_ping=True,
        )
        cls.authority = SQLAlchemySharedAdmissionAuthority(cls.engine)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.engine.dispose()
        finally:
            try:
                with cls.admin.begin() as connection:
                    connection.execute(text(f'DROP SCHEMA "{cls.schema}" CASCADE'))
            finally:
                cls.admin.dispose()

    def _extra_engine(self):
        engine = create_engine(
            self.scoped_url, hide_parameters=True, pool_pre_ping=True,
        )
        self.addCleanup(engine.dispose)
        return engine

    @staticmethod
    def _workspace(label: str) -> str:
        return f"{label}-{uuid4().hex}"

    @staticmethod
    def _budget(
        *, liability=TWO_USD, workspace_ceiling=TEN_USD,
        provider_ceiling=TEN_USD, task_ceiling=TEN_USD,
    ):
        return AdmissionBudget(
            liability_micros=liability,
            workspace_ceiling_micros=workspace_ceiling,
            provider_ceiling_micros=provider_ceiling,
            task=TASK,
            task_ceiling_micros=task_ceiling,
        )

    def _acquire(self, authority, token, *, workspace, budget, timeout=0.0):
        return authority.acquire(
            workspace_id=workspace, provider=PROVIDER, owner_token=token,
            timeout_seconds=timeout, lease_seconds=30,
            limits=WIDE, rate_window_seconds=60,
            cancellation_event=None, budget=budget,
        )

    def _totals(self, authority_engine=None):
        with (authority_engine or self.engine).connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT settled_micros, held_micros FROM ai_budget_scope_totals "
                    "ORDER BY scope_key"
                )
            ).all()
        return sorted(tuple(row) for row in rows)

    def _holds(self, authority_engine=None):
        with (authority_engine or self.engine).connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT owner_token, state, liability_micros, settled_micros "
                    "FROM ai_budget_holds ORDER BY owner_token, scope_key"
                )
            ).all()
        return [tuple(row) for row in rows]

    def _provider(self, responses):
        requests = []
        provider = OpenAICompatibleProvider(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: requests.append(request) or responses.pop(0)
                ),
                **kwargs,
            )
        )
        return provider, requests


class SharedBudgetTelemetryDeployedPostgresTests(_DeployedPostgresCase):
    """Private-schema PostgreSQL proofs for budget disposition and telemetry."""

    def test_postgres_disposition_cli_and_ledger_are_atomic_and_sanitized(self):
        workspace = self._workspace("disposition")
        owner = uuid4().hex
        lease = self._acquire(
            self.authority, owner, workspace=workspace, budget=self._budget(),
        )
        lease.mark_dispatched()
        lease.release()

        with self.assertRaises(SharedBudgetRejected) as blocked:
            self._acquire(
                self.authority, uuid4().hex,
                workspace=workspace, budget=self._budget(),
            )
        self.assertIn(blocked.exception.scope, {"workspace", "provider", "task"})

        with self.engine.connect() as connection:
            holds = connection.execute(text(
                "SELECT state, liability_micros FROM ai_budget_holds "
                "WHERE owner_token = :owner"
            ), {"owner": owner}).mappings().all()
        self.assertEqual({row["state"] for row in holds}, {"uncertain"})
        self.assertEqual({int(row["liability_micros"]) for row in holds}, {TWO_USD})
        with self.engine.connect() as connection:
            scope_count = connection.execute(text(
                "SELECT count(*) FROM ai_budget_scope_totals"
            )).scalar_one()
        self.assertEqual(scope_count, 3)

        base = [
            "--workspace-id", workspace, "--provider", PROVIDER, "--task", TASK,
        ]
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.scoped_url}):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(disposition_cli.main(["list"] + base), 0)
            listed = json.loads(output.getvalue())
            self.assertEqual(
                [row["owner_token"] for row in listed["blocked_holds"]], [owner],
            )
            self.assertEqual(
                listed["scopes"]["task"]["blocked_state"], "uncertain",
            )
            self.assertNotIn("synthetic", json.dumps(listed).casefold())

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(disposition_cli.main(
                    ["settle"] + base + [
                        "--owner-token", owner,
                        "--verified-cost-usd", "0.75",
                    ]
                ), 0)
            settled = json.loads(output.getvalue())

        self.assertEqual(settled["action"], "settle_verified_cost")
        self.assertEqual(
            {row["state"] for row in settled["holds"]}, {"settled"},
        )
        for scope in ("workspace", "provider", "task"):
            self.assertEqual(settled["scopes"][scope]["settled_micros"], 750_000)
            self.assertEqual(settled["scopes"][scope]["held_micros"], 0)
            self.assertFalse(settled["scopes"][scope]["blocked"])
        totals_after = self._totals()
        self.assertTrue(all(row == (750_000, 0) for row in totals_after))

        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.scoped_url}):
            errors = io.StringIO()
            with redirect_stderr(errors):
                self.assertEqual(disposition_cli.main(
                    ["settle"] + base + [
                        "--owner-token", owner,
                        "--verified-cost-usd", "0.75",
                    ]
                ), 1)
        self.assertEqual(
            json.loads(errors.getvalue())["code"], "AI_BUDGET_HOLD_NOT_ACTIONABLE",
        )
        self.assertEqual(self._totals(), totals_after)

        next_lease = self._acquire(
            self.authority, uuid4().hex,
            workspace=workspace, budget=self._budget(),
        )
        next_lease.release()

        over_workspace = self._workspace("over")
        over_owner = uuid4().hex
        over_lease = self._acquire(
            self.authority, over_owner,
            workspace=over_workspace, budget=self._budget(),
        )
        over_lease.mark_dispatched()
        over_lease.settle(3_000_000)
        listed_over = self.authority.list_blocked_budget_holds(
            workspace_id=over_workspace, provider=PROVIDER, task=TASK,
        )
        self.assertEqual(
            listed_over["scopes"]["task"]["blocked_state"], "over_liability",
        )
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.scoped_url}):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(disposition_cli.main(
                    ["acknowledge", "--workspace-id", over_workspace,
                     "--provider", PROVIDER, "--task", TASK,
                     "--owner-token", over_owner]
                ), 0)
            acknowledged = json.loads(output.getvalue())
        self.assertEqual(
            {row["state"] for row in acknowledged["holds"]}, {"acknowledged"},
        )
        self.assertEqual(
            {row["settled_micros"] for row in acknowledged["holds"]}, {3_000_000},
        )
        self.assertFalse(acknowledged["scopes"]["task"]["blocked"])

    def test_postgres_telemetry_settles_warns_and_blocks_independent_engine(self):
        workspace = self._workspace("telemetry")
        events = []
        engine = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            task_budget_ceilings_usd={TASK: 0.05},
            provider_budget_ceilings_usd={PROVIDER: 0.05},
            budget_warning_threshold=0.3,
            shared_admission=self.authority,
            workspace_id=workspace,
            budget_warning_listener=events.append,
        )
        provider, requests = self._provider([httpx.Response(200, json={
            "id": "chatcmpl-pg-385",
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cost": 0.02},
        })])
        with patch(
            "services.ai.providers.openai_compatible.get_default_telemetry_engine",
            return_value=engine,
        ):
            self.assertEqual(provider.generate(
                task=TASK, model=MODEL, prompt=SYNTHETIC_PROMPT, timeout_seconds=5,
            ), "ok")
        self.assertEqual(len(requests), 1)
        attempt = engine.get_summary()["recent_attempts"][-1]
        self.assertEqual(attempt["actual_billed_cost_usd"], 0.02)
        self.assertEqual(
            attempt["actual_billed_cost_provenance"], "PROVIDER_REPORTED_USAGE_COST",
        )
        self.assertEqual(attempt["provider_request_id"], "chatcmpl-pg-385")
        self.assertEqual(attempt["budget_settlement_status"], "SETTLED")
        self.assertTrue(any(
            event.get("event") == "AI_BUDGET_WARNING"
            and event.get("scope") == "task"
            and event.get("spend_usd") == 0.02
            for event in events
        ))
        self.assertNotIn("synthetic private", repr(events))
        self.assertNotIn(MODEL, repr(events))

        second_engine = self._extra_engine()
        second_authority = SQLAlchemySharedAdmissionAuthority(second_engine)
        fresh = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            task_budget_ceilings_usd={TASK: 0.05},
            provider_budget_ceilings_usd={PROVIDER: 0.05},
            budget_warning_threshold=0.3,
            shared_admission=second_authority,
            workspace_id=workspace,
        )
        summary = fresh.get_summary()
        self.assertEqual(summary["total_calls"], 0)
        self.assertEqual(summary["by_task"][TASK]["budget_spend_usd"], 0.02)
        self.assertTrue(summary["by_task"][TASK]["budget_warning_triggered"])
        self.assertEqual(
            summary["by_provider"][PROVIDER]["budget_spend_usd"], 0.02,
        )
        self.assertTrue(
            summary["by_provider"][PROVIDER]["budget_warning_triggered"],
        )
        self.assertTrue(fresh.budget_warning_triggered_for(task=TASK, provider=PROVIDER))

        totals = second_authority.read_budget_totals(
            workspace_id=workspace, provider=PROVIDER, task=TASK,
        )
        self.assertEqual(totals["task"]["settled_micros"], 20_000)
        self.assertEqual(totals["task"]["held_micros"], 0)
        self.assertFalse(totals["task"]["blocked"])

        blocked_provider, blocked_requests = self._provider([
            httpx.Response(200, json={"choices": [{"message": {"content": "unused"}}]}),
        ])
        with patch(
            "services.ai.providers.openai_compatible.get_default_telemetry_engine",
            return_value=fresh,
        ):
            with self.assertRaises(AIProviderError) as blocked:
                blocked_provider.generate(
                    task=TASK, model=MODEL,
                    prompt=SYNTHETIC_PROMPT, timeout_seconds=5,
                )
        self.assertEqual(blocked.exception.code, "AI_PROVIDER_BUDGET_EXCEEDED")
        self.assertEqual(len(blocked_requests), 0)
        second_totals = second_authority.read_budget_totals(
            workspace_id=workspace, provider=PROVIDER, task=TASK,
        )
        self.assertEqual(second_totals["task"]["settled_micros"], 20_000)
        self.assertEqual(second_totals["task"]["held_micros"], 0)


@unittest.skipUnless(
    POSTGRES_URL and REDIS_URL,
    "NOT_RUN: disposable PostgreSQL and Redis fixture URLs absent",
)
class SharedBudgetTelemetryDeployedRedisRqTests(_DeployedPostgresCase):
    """Real Redis/RQ worker execution against the deployed PostgreSQL ledger."""

    @classmethod
    def setUpClass(cls):
        if not (POSTGRES_URL and REDIS_URL):
            raise unittest.SkipTest(
                "NOT_RUN: disposable PostgreSQL and Redis fixture URLs absent"
            )
        super().setUpClass()

    def setUp(self):
        self.redis_url = admit_redis_url(REDIS_URL)
        self.redis = Redis.from_url(
            self.redis_url, socket_connect_timeout=2, socket_timeout=5,
        )
        self.addCleanup(self.redis.close)
        self.redis.ping()
        # Each RQ test starts from an empty ledger in this class-owned schema.
        with self.engine.begin() as connection:
            for table in (
                "ai_budget_holds",
                "ai_budget_scope_totals",
                "ai_admission_lease_scopes",
                "ai_admission_leases",
                "ai_admission_rate_windows",
                "ai_admission_scope_locks",
            ):
                connection.execute(text(f"DELETE FROM {table}"))

    def _worker_environment(self, queue_name, *, budget_usd, threshold):
        env = {
            key: os.environ[key]
            for key in (
                "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR",
                "COMSPEC", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
                "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
                "PROGRAMFILES", "PROGRAMW6432", "PROGRAMDATA",
                "COMMONPROGRAMFILES", "LANG", "LC_ALL", "LC_CTYPE",
            )
            if key in os.environ
        }
        env.update({
            "PYTHONPATH": str(ROOT),
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "MJOBS_DATABASE_URL": self.scoped_url,
            "MJOBS_AI_SHARED_ADMISSION_REQUIRED": "true",
            "MJOBS_AI_TASK_BUDGETS_USD": json.dumps({TASK: budget_usd}),
            "MJOBS_AI_PROVIDER_BUDGETS_USD": json.dumps({PROVIDER: budget_usd}),
            "MJOBS_AI_BUDGET_WARNING_THRESHOLD": str(threshold),
            "MJOBS_AI_REDIS_TEST_URL": self.redis_url,
            "TEST_RQ_BUDGET_QUEUE": queue_name,
        })
        return env

    def _run_jobs(self, modes, *, budget_usd, threshold):
        queue_name = "mjobs-ai-ref015-" + uuid4().hex
        queue = Queue(queue_name, connection=self.redis)
        queued = [queue.enqueue(rq_budget_telemetry_job, mode) for mode in modes]
        job_ids = [job.id for job in queued]
        self.addCleanup(self._cleanup_jobs, job_ids)

        worker_env = self._worker_environment(
            queue_name, budget_usd=budget_usd, threshold=threshold,
        )
        password = make_url(self.scoped_url).password or ""
        process = subprocess.Popen(
            [sys.executable, "-c", WORKER_BOOTSTRAP],
            cwd=ROOT, env=worker_env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        )
        try:
            stdout, stderr = process.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
            self.fail("RQ worker subprocess exceeded the 60-second bound")
        if process.returncode != 0:
            tail = ((stderr or "") + "\n" + (stdout or ""))[-1500:]
            if password:
                tail = tail.replace(password, "[redacted]")
            self.fail(f"RQ worker exited {process.returncode}: {tail}")

        results = []
        for identifier in job_ids:
            job = Job.fetch(identifier, connection=self.redis)
            status = job.get_status(refresh=True)
            if status != "finished":
                detail = str(job.exc_info or "")[-1500:]
                if password:
                    detail = detail.replace(password, "[redacted]")
                self.fail(f"RQ job ended as {status}: {detail}")
            result = job.return_value()
            self.assertIsInstance(result, dict)
            results.append(result)
        return results, process.pid

    def _cleanup_jobs(self, job_ids):
        for identifier in job_ids:
            try:
                job = Job.fetch(identifier, connection=self.redis)
                job.delete()
            except Exception:
                try:
                    self.redis.delete(f"rq:job:{identifier}")
                except Exception:
                    pass

    def test_rq_fork_settles_budget_warns_and_blocks_next_job(self):
        results, worker_pid = self._run_jobs(
            ["settle_estimate", "blocked"], budget_usd=0.05, threshold=0.4,
        )
        settle, blocked = results
        self.assertEqual(settle["mode"], "settle_estimate")
        self.assertEqual(settle["response"], "ok")
        self.assertEqual(settle["request_count"], 1)
        attempt = settle["summary"]["last_attempt"]
        self.assertEqual(attempt["status"], "SUCCESS")
        self.assertEqual(attempt["budget_settlement_status"], "SETTLED")
        self.assertEqual(attempt["estimated_cost"], 0.025)
        self.assertIsNone(attempt["actual_billed_cost_usd"])
        self.assertEqual(attempt["actual_billed_cost_provenance"], "UNAVAILABLE")
        self.assertEqual(settle["summary"]["by_task"][TASK]["budget_spend_usd"], 0.025)
        self.assertTrue(settle["summary"]["by_task"][TASK]["budget_warning_triggered"])
        self.assertEqual(
            settle["summary"]["by_provider"][PROVIDER]["budget_spend_usd"], 0.025,
        )

        self.assertEqual(blocked["mode"], "blocked")
        self.assertEqual(blocked["blocked_code"], "AI_PROVIDER_BUDGET_EXCEEDED")
        self.assertEqual(blocked["request_count"], 0)
        self.assertEqual(
            blocked["summary_before"]["total_calls"],
            0 if hasattr(os, "fork") else 1,
        )
        self.assertEqual(
            blocked["summary_before"]["by_task"][TASK]["budget_spend_usd"], 0.025,
        )
        self.assertTrue(
            blocked["summary_before"]["by_task"][TASK]["budget_warning_triggered"],
        )
        self.assertEqual(
            blocked["summary_before"]["by_provider"][PROVIDER]["budget_spend_usd"],
            0.025,
        )
        self.assertTrue(
            blocked["summary_before"]["by_provider"][PROVIDER]["budget_warning_triggered"],
        )

        for result in results:
            self.assertEqual(result["has_fork"], hasattr(os, "fork"))
            if hasattr(os, "fork"):
                self.assertTrue(result["engine_reset_before_job"])
                self.assertNotEqual(result["pid"], worker_pid)
                self.assertEqual(result["ppid"], worker_pid)
            else:
                self.assertFalse(result["engine_reset_before_job"])
                self.assertEqual(result["pid"], worker_pid)
        serialized = json.dumps(results)
        self.assertNotIn(SYNTHETIC_PROMPT, serialized)
        self.assertNotIn("synthetic private prompt", serialized)

        totals = self.authority.read_budget_totals(
            workspace_id="workspace", provider=PROVIDER, task=TASK,
        )
        self.assertEqual(totals["task"]["settled_micros"], 25_000)
        self.assertEqual(totals["task"]["held_micros"], 0)
        self.assertEqual(totals["provider"]["settled_micros"], 25_000)
        self.assertFalse(totals["task"]["blocked"])
        self.assertEqual(
            {row[1] for row in self._holds()}, {"settled"},
        )

    def test_rq_unknown_cost_blocks_then_operator_disposition_unblocks(self):
        results, _worker_pid = self._run_jobs(
            ["unknown_cost", "blocked"], budget_usd=0.05, threshold=0.4,
        )
        unknown, blocked = results
        self.assertEqual(unknown["mode"], "unknown_cost")
        attempt = unknown["summary"]["last_attempt"]
        self.assertEqual(attempt["budget_settlement_status"], "UNCERTAIN")
        self.assertEqual(attempt["cost_provenance"], "UNAVAILABLE")
        self.assertIsNone(attempt["estimated_cost"])
        self.assertEqual(blocked["blocked_code"], "AI_PROVIDER_BUDGET_EXCEEDED")
        self.assertEqual(blocked["request_count"], 0)

        listed = self.authority.list_blocked_budget_holds(
            workspace_id="workspace", provider=PROVIDER, task=TASK,
        )
        self.assertEqual(len(listed["blocked_holds"]), 1)
        owner = listed["blocked_holds"][0]["owner_token"]
        self.assertEqual(
            {hold["state"] for hold in listed["blocked_holds"][0]["holds"]},
            {"uncertain"},
        )
        disposed = self.authority.dispose_blocked_budget_hold(
            workspace_id="workspace", provider=PROVIDER, task=TASK,
            owner_token=owner, action="settle_verified_cost",
            verified_cost_micros=1_000,
        )
        self.assertFalse(disposed["scopes"]["task"]["blocked"])
        self.assertEqual(disposed["scopes"]["task"]["settled_micros"], 1_000)

        # A fresh RQ job is admitted only after the durable operator disposition.
        follow_up, _ = self._run_jobs(
            ["settle_estimate"], budget_usd=0.05, threshold=0.4,
        )
        self.assertEqual(follow_up[0]["summary"]["last_attempt"]["budget_settlement_status"],
                         "SETTLED")
        totals = self.authority.read_budget_totals(
            workspace_id="workspace", provider=PROVIDER, task=TASK,
        )
        self.assertEqual(totals["task"]["settled_micros"], 26_000)
        self.assertEqual(totals["task"]["held_micros"], 0)

    def test_rq_provider_billed_cost_and_warning_are_privacy_safe(self):
        results, _worker_pid = self._run_jobs(
            ["billed_warning"], budget_usd=0.5, threshold=0.01,
        )
        result = results[0]
        self.assertEqual(result["request_count"], 1)
        attempt = result["summary"]["last_attempt"]
        self.assertEqual(attempt["actual_billed_cost_usd"], 0.02)
        self.assertEqual(
            attempt["actual_billed_cost_provenance"],
            "PROVIDER_REPORTED_USAGE_COST",
        )
        self.assertEqual(attempt["provider_request_id"], "chatcmpl-rq-385")
        self.assertEqual(attempt["budget_settlement_status"], "SETTLED")
        self.assertEqual(
            result["summary"]["by_task"][TASK]["budget_spend_usd"], 0.02,
        )
        self.assertTrue(
            result["summary"]["by_task"][TASK]["budget_warning_triggered"],
        )
        self.assertEqual(
            result["summary"]["by_provider"][PROVIDER]["budget_spend_usd"], 0.02,
        )
        self.assertTrue(
            result["summary"]["by_provider"][PROVIDER]["budget_warning_triggered"],
        )
        self.assertNotIn(SYNTHETIC_PROMPT, json.dumps(result))
        totals = self.authority.read_budget_totals(
            workspace_id="workspace", provider=PROVIDER, task=TASK,
        )
        self.assertEqual(totals["task"]["settled_micros"], 20_000)
        self.assertEqual(totals["task"]["held_micros"], 0)
        self.assertFalse(totals["task"]["blocked"])


if __name__ == "__main__":
    unittest.main()
