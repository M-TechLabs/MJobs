"""MJ-REQ-153 per-queue pause/resume for preparation and AI Processing queues."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.ai.consumer import AIJobEvaluation
from services.discovery.matching import recalculate
from services.discovery.pipeline import discover
from services.operations.progress import operation_public_record
from tests.integration import test_durable_ai_evaluation as durable_ai
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers import tasks as worker_tasks
from workers.dispatch import _pending_operations, enqueue_operation
from workers.operations import claim


AI_OFF = "AUTOMATION_AI_PROCESSING_DISABLED"
APP_PREP_OFF = "AUTOMATION_APPLICATION_PREP_DISABLED"
DOC_GEN_OFF = "AUTOMATION_DOCUMENT_GENERATION_DISABLED"


class QueuePauseResumeAITests(unittest.TestCase):
    def setUp(self):
        self.ai = durable_ai.DurableAIEvaluationTests(methodName="runTest")
        self.ai.setUp()
        self.addCleanup(self.ai.doCleanups)
        self.store = self.ai.store
        self.client = self.ai.client

    def _set_switches(self, **overrides):
        current = self.client.get("/profiles/fixture/automation-switches")
        self.assertEqual(current.status_code, 200, current.text)
        current = current.json()
        saved = self.client.put("/profiles/fixture/automation-switches", json={
            "expected_version": current["version"],
            "switches": {**current["switches"], **overrides},
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        return saved.json()

    def _queue(self, request_id="queue-pause-ai-0001"):
        response = self.client.post(
            "/profiles/fixture/ai-cost-plan/evaluate/queued",
            json={"request_id": request_id},
        )
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["operation_id"]

    def _row(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())

    def _batch(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id)).mappings().one())

    def _pending(self):
        with self.store.engine.connect() as connection:
            return {row["id"] for row in _pending_operations(connection)}

    def _pause_ai_direct(self):
        profile = self.store.profile("fixture")
        profile["preferences"]["automation_switches"]["ai_processing_enabled"] = False
        self.store.save_profile(profile)

    def test_ai_queue_pause_before_dispatch_survives_restart_and_resumes_once(self):
        operation_id = self._queue()
        profile_version = self.store.profile("fixture")["version"]
        saved = self._set_switches(ai_processing_enabled=False)
        self.assertEqual(self.store.profile("fixture")["version"], profile_version)
        self.assertNotEqual(saved["switches"], {})

        self.assertNotIn(operation_id, self._pending())
        self.assertIsNone(claim(self.store, operation_id))
        result = self.ai.run_worker(operation_id)

        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], AI_OFF)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("QUEUED", None, 0))
        self.assertEqual(self.ai.calls, [])
        states = self._batch(operation_id)["candidate_states"]
        self.assertTrue(all(state == {"state": "PENDING"} for state in states.values()))

        reopened = Store(self.ai.url)
        try:
            profile = reopened.profile("fixture")
            self.assertIs(
                profile["preferences"]["automation_switches"]["ai_processing_enabled"],
                False,
            )
            with reopened.engine.connect() as connection:
                pending = {row["id"] for row in _pending_operations(connection)}
            self.assertNotIn(operation_id, pending)
        finally:
            reopened.engine.dispose()

        self._set_switches(ai_processing_enabled=True)
        self.assertIn(operation_id, self._pending())
        completed = self.ai.run_worker(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        self.assertEqual(len(self.ai.calls), 1)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("COMPLETED", None, 1))
        self.assertEqual(len(self.store.ai_evaluation_history("fixture")), 1)
        self.assertEqual(
            self.ai.run_worker(operation_id)["status"],
            "ALREADY_CLAIMED_OR_CAPACITY",
        )
        self.assertEqual(len(self.ai.calls), 1)
        self.assertEqual(len(self.store.ai_evaluation_history("fixture")), 1)

    def test_ai_queue_pause_after_claim_requeues_before_provider_call(self):
        operation_id = self._queue()
        original_claim = worker_tasks.claim
        paused_once = {"done": False}

        def claim_then_pause(store, requested_id, **kwargs):
            claimed = original_claim(store, requested_id, **kwargs)
            if claimed is not None and not paused_once["done"]:
                paused_once["done"] = True
                self._pause_ai_direct()
            return claimed

        with patch("workers.tasks.claim", side_effect=claim_then_pause):
            result = self.ai.run_worker(operation_id)

        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], AI_OFF)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("QUEUED", AI_OFF, 1))
        self.assertEqual(row["retry_count"], 0)
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})
        self.assertEqual(self.ai.calls, [])
        states = self._batch(operation_id)["candidate_states"]
        self.assertTrue(all(state == {"state": "PENDING"} for state in states.values()))

        self._set_switches(ai_processing_enabled=True)
        completed = self.ai.run_worker(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        self.assertEqual(len(self.ai.calls), 1)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("COMPLETED", 2))
        self.assertEqual(len(self.store.ai_evaluation_history("fixture")), 1)

    def test_ai_queue_pause_during_provider_call_resumes_without_duplicate_call(self):
        operation_id = self._queue()
        calls = self.ai.calls
        store = self.store

        class PausingRouter:
            def __init__(self, configuration):
                pass

            def generate_structured(self, **kwargs):
                calls.append(kwargs)
                profile = store.profile("fixture")
                profile["preferences"]["automation_switches"]["ai_processing_enabled"] = False
                store.save_profile(profile)
                return AIJobEvaluation(category="STRONG", rationale="Synthetic advisory result.")

        self.ai.router = PausingRouter
        paused = self.ai.run_worker(operation_id)

        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error_category"], AI_OFF)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("QUEUED", AI_OFF, 1))
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})
        self.assertEqual(len(calls), 1)
        candidate = next(iter(self._batch(operation_id)["candidate_states"].values()))
        self.assertEqual(candidate["state"], "COMPLETED")
        self.assertIn("result", candidate)
        self.assertEqual(self.store.ai_evaluation_history("fixture"), [])

        reopened = Store(self.ai.url)
        try:
            with reopened.engine.connect() as connection:
                persisted = connection.execute(select(
                    m.ai_evaluation_batches.c.candidate_states).where(
                    m.ai_evaluation_batches.c.id == operation_id,
                )).scalar_one()
            self.assertEqual(next(iter(persisted.values()))["state"], "COMPLETED")
        finally:
            reopened.engine.dispose()

        self._set_switches(ai_processing_enabled=True)
        completed = self.ai.run_worker(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        self.assertEqual(len(calls), 1)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("COMPLETED", 2))
        history = self.store.ai_evaluation_history("fixture")
        self.assertEqual(len(history), 1)
        self.assertEqual(len(history[0]["evaluations"]), 1)

    def test_ai_queue_pause_between_candidates_preserves_completed_peer(self):
        response = self.client.post("/jobs/manual", json={
            "request_id": "queue-pause-second-job",
            "title": "Platform engineer",
            "company": "Synthetic Company",
            "description": "Python SQL synthetic second role.",
            "reference_url": "https://jobs.example.test/queue-pause-second",
            "application_url": "https://apply.example.test/queue-pause-second",
            "source_details": {},
        })
        self.assertEqual(response.status_code, 201, response.text)
        recalculate(self.store, "fixture")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.matches).where(
                m.matches.c.profile_id == "fixture").values(score=99))
        operation_id = self._queue("queue-pause-ai-two-candidates")
        self.assertEqual(
            len(self._batch(operation_id)["snapshot"]["candidates"]), 2,
        )
        calls = self.ai.calls
        store = self.store

        class PauseAfterFirstRouter:
            def __init__(self, configuration):
                pass

            def generate_structured(self, **kwargs):
                calls.append(kwargs)
                profile = store.profile("fixture")
                profile["preferences"]["automation_switches"]["ai_processing_enabled"] = False
                store.save_profile(profile)
                return AIJobEvaluation(
                    category="STRONG", rationale="Synthetic first candidate result.",
                )

        self.ai.router = PauseAfterFirstRouter
        paused = self.ai.run_worker(operation_id)

        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error_category"], AI_OFF)
        self.assertEqual(len(calls), 1)
        states = list(self._batch(operation_id)["candidate_states"].values())
        self.assertEqual(sorted(state["state"] for state in states),
                         ["COMPLETED", "PENDING"])
        self.assertEqual(self.store.ai_evaluation_history("fixture"), [])

        self._set_switches(ai_processing_enabled=True)

        class RemainingRouter:
            def __init__(self, configuration):
                pass

            def generate_structured(self, **kwargs):
                calls.append(kwargs)
                return AIJobEvaluation(
                    category="STRONG", rationale="Synthetic second candidate result.",
                )

        self.ai.router = RemainingRouter
        completed = self.ai.run_worker(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        self.assertEqual(len(calls), 2)
        states = list(self._batch(operation_id)["candidate_states"].values())
        self.assertEqual([state["state"] for state in states], ["COMPLETED", "COMPLETED"])
        history = self.store.ai_evaluation_history("fixture")
        self.assertEqual(len(history), 1)
        self.assertEqual(len(history[0]["evaluations"]), 2)

    def test_ai_provider_unknown_outcome_while_switch_off_is_not_replayed(self):
        from services.ai.providers import AIProviderError

        operation_id = self._queue("queue-pause-ai-unknown-outcome")
        calls = self.ai.calls
        store = self.store

        class UnknownFailingRouter:
            def __init__(self, configuration):
                pass

            def generate_structured(self, **kwargs):
                calls.append(kwargs)
                profile = store.profile("fixture")
                profile["preferences"]["automation_switches"]["ai_processing_enabled"] = False
                store.save_profile(profile)
                raise AIProviderError("AI_PROVIDER_TIMEOUT")

        self.ai.router = UnknownFailingRouter
        result = self.ai.run_worker(operation_id)

        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "AI_ERROR")
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"]), ("BLOCKED", "AI_ERROR"))
        self.assertEqual(len(calls), 1)
        candidate = next(iter(self._batch(operation_id)["candidate_states"].values()))
        self.assertEqual(candidate, {"state": "CALL_STARTED"})
        self.assertEqual(self.store.ai_evaluation_history("fixture"), [])

        self._set_switches(ai_processing_enabled=True)
        replay = self.ai.run_worker(operation_id)
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            next(iter(self._batch(operation_id)["candidate_states"].values())),
            {"state": "CALL_STARTED"},
        )
        self.assertEqual(self.store.ai_evaluation_history("fixture"), [])

    def test_ai_queue_pause_is_isolated_to_the_selected_profile(self):
        fixture_operation = self._queue("queue-pause-ai-owner-isolation")
        self._set_switches(ai_processing_enabled=False)
        other_operation = enqueue_operation(
            self.store, "AI_EVALUATE_QUEUED", "other",
            {"profile_id": "other", "request_id": "queue-pause-ai-other-owner"},
        )

        pending = self._pending()
        self.assertNotIn(fixture_operation, pending)
        self.assertIn(other_operation, pending)
        self.assertIsNone(claim(self.store, fixture_operation))
        claimed = claim(self.store, other_operation)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], other_operation)


class QueuePauseResumePrepareTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-queue-pause-154-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'prepare.db').as_posix()}"
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.server = fixture_server()
        self.origin = self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)
        discover(self.store, self.origin, "fixture")
        verify_discovered_jobs(self.store)
        self.job_id = self.store.jobs("fixture")[0]["id"]
        self.client = TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def _set_switches(self, **overrides):
        current = self.client.get("/profiles/fixture/automation-switches")
        self.assertEqual(current.status_code, 200, current.text)
        current = current.json()
        saved = self.client.put("/profiles/fixture/automation-switches", json={
            "expected_version": current["version"],
            "switches": {**current["switches"], **overrides},
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        return saved.json()

    def _queue_prepare(self, request_id):
        response = self.client.post("/applications", json={
            "profile_id": "fixture",
            "job_id": self.job_id,
            "request_id": request_id,
        })
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def _execute(self, operation_id):
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_OPERATION_MODE": "FIXTURE",
        }):
            return worker_tasks.execute_operation(operation_id)

    def _row(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())

    def _pending(self):
        with self.store.engine.connect() as connection:
            return {row["id"] for row in _pending_operations(connection)}

    def _count(self, table):
        with self.store.engine.connect() as connection:
            return len(list(connection.execute(select(table.c.id))))

    def _assert_prepare_paused_before_dispatch(self, switch_name, error_code):
        queued = self._queue_prepare(f"queue-pause-prepare-{switch_name}")
        operation_id = queued["operation_id"]
        profile_version = self.store.profile("fixture")["version"]
        self._set_switches(**{switch_name: False})
        self.assertEqual(self.store.profile("fixture")["version"], profile_version)

        self.assertNotIn(operation_id, self._pending())
        self.assertIsNone(claim(self.store, operation_id))
        result = self._execute(operation_id)
        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], error_code)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("QUEUED", None, 0))
        self.assertEqual(self._count(m.applications), 0)
        self.assertEqual(self._count(m.documents), 0)

        reopened = Store(self.database_url)
        try:
            profile = reopened.profile("fixture")
            self.assertIs(
                profile["preferences"]["automation_switches"][switch_name],
                False,
            )
            with reopened.engine.connect() as connection:
                pending = {row["id"] for row in _pending_operations(connection)}
            self.assertNotIn(operation_id, pending)
        finally:
            reopened.engine.dispose()

        self._set_switches(**{switch_name: True})
        self.assertIn(operation_id, self._pending())
        completed = self._execute(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("COMPLETED", None, 1))
        self.assertEqual(self._count(m.applications), 1)
        self.assertEqual(self._count(m.documents), 2)
        self.assertEqual(
            self._execute(operation_id)["status"],
            "ALREADY_CLAIMED_OR_CAPACITY",
        )
        self.assertEqual(self._count(m.applications), 1)
        self.assertEqual(self._count(m.documents), 2)

    def test_prepare_queue_pause_before_dispatch_application_prep(self):
        self._assert_prepare_paused_before_dispatch(
            "application_prep_enabled", APP_PREP_OFF,
        )

    def test_prepare_queue_pause_before_dispatch_document_generation(self):
        self._assert_prepare_paused_before_dispatch(
            "document_generation_enabled", DOC_GEN_OFF,
        )

    def test_prepare_queue_pause_after_claim_requeues_before_prepare(self):
        queued = self._queue_prepare("queue-pause-prepare-after-claim")
        operation_id = queued["operation_id"]
        original_claim = worker_tasks.claim
        paused_once = {"done": False}

        def claim_then_pause(store, requested_id, **kwargs):
            claimed = original_claim(store, requested_id, **kwargs)
            if claimed is not None and not paused_once["done"]:
                paused_once["done"] = True
                profile = self.store.profile("fixture")
                profile["preferences"]["automation_switches"][
                    "application_prep_enabled"
                ] = False
                self.store.save_profile(profile)
            return claimed

        with patch("workers.tasks.claim", side_effect=claim_then_pause):
            result = self._execute(operation_id)
        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], APP_PREP_OFF)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("QUEUED", APP_PREP_OFF, 1))
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})
        self.assertEqual(self._count(m.applications), 0)
        self.assertEqual(self._count(m.documents), 0)

        self._set_switches(application_prep_enabled=True)
        completed = self._execute(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("COMPLETED", 2))
        self.assertEqual(self._count(m.applications), 1)
        self.assertEqual(self._count(m.documents), 2)

    def test_prepare_queue_pause_during_safe_execution_rolls_back_and_resumes_once(self):
        queued = self._queue_prepare("queue-pause-prepare-mid-run")
        operation_id = queued["operation_id"]
        application_id = queued["application_id"]
        original_prepare = worker_tasks.prepare
        paused_once = {"done": False}

        def pause_before_transaction(*args, **kwargs):
            if not paused_once["done"]:
                paused_once["done"] = True
                profile = self.store.profile("fixture")
                profile["preferences"]["automation_switches"][
                    "application_prep_enabled"
                ] = False
                self.store.save_profile(profile)
            return original_prepare(*args, **kwargs)

        with patch("workers.tasks.prepare",
                   side_effect=pause_before_transaction):
            paused = self._execute(operation_id)

        self.assertTrue(paused_once["done"])
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error_category"], APP_PREP_OFF)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("QUEUED", APP_PREP_OFF, 1))
        self.assertEqual(row["retry_count"], 0)
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})
        self.assertNotIn("resume_prepare_checkpoint", row["params"])
        self.assertEqual(self._count(m.applications), 0)
        self.assertEqual(self._count(m.documents), 0)
        self.assertFalse((self.root / application_id).exists())

        reopened = Store(self.database_url)
        try:
            with reopened.engine.connect() as connection:
                persisted = connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id)).mappings().one()
            self.assertEqual(persisted["state"], "QUEUED")
            self.assertEqual(persisted["attempt_count"], 1)
        finally:
            reopened.engine.dispose()

        self._set_switches(application_prep_enabled=True)
        completed = self._execute(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("COMPLETED", 2))
        self.assertEqual(self._count(m.applications), 1)
        self.assertEqual(self._count(m.documents), 2)
        self.assertTrue((self.root / application_id).is_dir())
        self.assertEqual(
            self._execute(operation_id)["status"],
            "ALREADY_CLAIMED_OR_CAPACITY",
        )
        self.assertEqual(self._count(m.applications), 1)
        self.assertEqual(self._count(m.documents), 2)

    def test_prepare_queue_pause_after_commit_skips_reprepare_on_resume(self):
        queued = self._queue_prepare("queue-pause-prepare-after-commit")
        operation_id = queued["operation_id"]
        original_prepare = worker_tasks.prepare
        paused_once = {"done": False}

        def prepare_then_pause(*args, **kwargs):
            result = original_prepare(*args, **kwargs)
            if not paused_once["done"]:
                paused_once["done"] = True
                profile = self.store.profile("fixture")
                profile["preferences"]["automation_switches"][
                    "application_prep_enabled"
                ] = False
                self.store.save_profile(profile)
            return result

        with patch("workers.tasks.prepare", side_effect=prepare_then_pause):
            paused = self._execute(operation_id)

        self.assertTrue(paused_once["done"])
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error_category"], APP_PREP_OFF)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("QUEUED", APP_PREP_OFF, 1))
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})
        checkpoint = row["params"].get("resume_prepare_checkpoint")
        self.assertEqual(checkpoint, {"application_id": queued["application_id"]})
        self.assertNotIn(
            "resume_prepare_checkpoint", operation_public_record(row)["params"],
        )
        self.assertEqual(self._count(m.applications), 1)
        self.assertEqual(self._count(m.documents), 2)
        with self.store.engine.connect() as connection:
            prepared_events = list(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == queued["application_id"],
                m.audit.c.action == "DOCUMENTS_PREPARED",
            )).scalars())
        self.assertEqual(len(prepared_events), 1)

        reopened = Store(self.database_url)
        try:
            with reopened.engine.connect() as connection:
                persisted = connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id)).mappings().one()
            self.assertIsInstance(
                persisted["params"].get("resume_prepare_checkpoint"), dict,
            )
        finally:
            reopened.engine.dispose()

        self._set_switches(application_prep_enabled=True)
        with patch("workers.tasks.prepare",
                   side_effect=AssertionError("committed preparation must not rerun")):
            completed = self._execute(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("COMPLETED", 2))
        self.assertNotIn("resume_prepare_checkpoint", row["params"])
        self.assertEqual(self._count(m.applications), 1)
        self.assertEqual(self._count(m.documents), 2)
        with self.store.engine.connect() as connection:
            prepared_events = list(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == queued["application_id"],
                m.audit.c.action == "DOCUMENTS_PREPARED",
            )).scalars())
        self.assertEqual(len(prepared_events), 1)

    def test_paused_prepare_does_not_starve_another_profile_candidate(self):
        other_id = "other-profile"
        self.store.save_profile({
            **PROFILE,
            "id": other_id,
            "name": "Synthetic Other Profile",
            "email": "other-profile@example.test",
        })
        paused = self._queue_prepare("queue-pause-starvation-a")
        response = self.client.post("/applications", json={
            "profile_id": other_id,
            "job_id": self.job_id,
            "request_id": "queue-pause-starvation-b",
        })
        self.assertEqual(response.status_code, 202, response.text)
        active = response.json()
        earlier = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == paused["operation_id"],
            ).values(updated_at=earlier))

        self._set_switches(application_prep_enabled=False)
        pending = self._pending()
        self.assertNotIn(paused["operation_id"], pending)
        self.assertIn(active["operation_id"], pending)
        from services.matching.preparation_priority import scheduling_key
        timestamp = datetime.now(timezone.utc).isoformat()
        with self.store.engine.connect() as connection:
            queued_rows = connection.execute(select(m.operations).where(
                m.operations.c.kind == "PREPARE",
                m.operations.c.state == "QUEUED",
            )).mappings().all()
        self.assertEqual(
            min(queued_rows, key=lambda row: scheduling_key(row, timestamp))["id"],
            paused["operation_id"],
        )
        claimed = claim(self.store, active["operation_id"])
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], active["operation_id"])
        self.assertEqual(claimed["entity_id"], other_id)
        self.assertIsNone(claim(self.store, paused["operation_id"]))
        row = self._row(paused["operation_id"])
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 0))

    def test_replayed_application_request_returns_post_commit_paused_operation(self):
        request_id = "queue-pause-prepare-replay"
        queued = self._queue_prepare(request_id)
        operation_id = queued["operation_id"]
        original_prepare = worker_tasks.prepare
        paused_once = {"done": False}

        def prepare_then_pause(*args, **kwargs):
            result = original_prepare(*args, **kwargs)
            if not paused_once["done"]:
                paused_once["done"] = True
                profile = self.store.profile("fixture")
                profile["preferences"]["automation_switches"][
                    "application_prep_enabled"
                ] = False
                self.store.save_profile(profile)
            return result

        with patch("workers.tasks.prepare", side_effect=prepare_then_pause):
            paused = self._execute(operation_id)
        self.assertEqual(paused["status"], "PAUSED", paused)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"]), ("QUEUED", APP_PREP_OFF))
        self.assertEqual(
            row["params"].get("resume_prepare_checkpoint"),
            {"application_id": queued["application_id"]},
        )
        self.assertEqual(self._count(m.applications), 1)
        self.assertEqual(self._count(m.documents), 2)
        self.assertEqual(self._count(m.operations), 1)

        self._set_switches(application_prep_enabled=True)
        replay_payload = {
            "profile_id": "fixture",
            "job_id": self.job_id,
            "request_id": request_id,
        }
        replay = self.client.post("/applications", json=replay_payload)
        self.assertEqual(replay.status_code, 202, replay.text)
        replayed = replay.json()
        self.assertEqual(replayed["operation_id"], operation_id)
        self.assertEqual(replayed["state"], "QUEUED")
        self.assertEqual(replayed["application_id"], queued["application_id"])
        self.assertEqual(self._count(m.operations), 1)
        self.assertEqual(self._count(m.applications), 1)
        self.assertEqual(self._count(m.documents), 2)

        with patch("workers.tasks.prepare",
                   side_effect=AssertionError("committed preparation must not rerun")):
            completed = self._execute(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("COMPLETED", 2))
        self.assertNotIn("resume_prepare_checkpoint", row["params"])
        self.assertEqual(self._count(m.operations), 1)
        self.assertEqual(self._count(m.applications), 1)
        self.assertEqual(self._count(m.documents), 2)

        replay_after = self.client.post("/applications", json=replay_payload)
        self.assertEqual(replay_after.status_code, 202, replay_after.text)
        replayed_after = replay_after.json()
        self.assertEqual(replayed_after["operation_id"], operation_id)
        self.assertEqual(replayed_after["state"], "COMPLETED")
        self.assertEqual(self._count(m.operations), 1)
        self.assertEqual(self._count(m.applications), 1)
        self.assertEqual(self._count(m.documents), 2)


if __name__ == "__main__":
    unittest.main()
