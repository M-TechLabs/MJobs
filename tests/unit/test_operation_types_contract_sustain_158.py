"""Sustain the bounded public queued-operation type contract."""

import ast
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import inspect
import json
import os
from pathlib import Path
import tempfile
import textwrap
import unittest
from unittest.mock import Mock, patch

from rq.exceptions import NoSuchJobError
from sqlalchemy import func, select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.discovery.browser_diagnostic import bind_browser_collection_admission
from services.discovery.sources.collect import configure_source
from tests.ai_processing_fixture import with_ai_processing
from tests.integration.test_spine import PROFILE
from workers.dispatch import dispatch_pending, enqueue_operation
from workers.operations import (
    MAX_ATTEMPTS,
    OPERATION_CATEGORIES,
    OperationActionError,
    QUEUES,
    claim,
    recover_expired,
    request_cancel,
    retry_dead_letter,
)
from workers.tasks import execute_operation


# These are the durable public queue kinds. Historical requirement examples
# such as PARSE_JOB and SCORE_JOB are bounded stages inside DISCOVER, while
# document generation stages are bounded inside PREPARE. BACKUP is a separate
# synchronous export/operator workflow and must not become replayable queue work.
PUBLIC_QUEUED_WORKFLOWS = {
    "DISCOVER": {
        "queue": "mjobs-discovery",
        "equivalents": ("SEARCH_SOURCE", "PARSE_JOB", "DEDUPE_JOB", "SCORE_JOB"),
    },
    "BROWSER_COLLECTION_DIAGNOSTIC": {
        "queue": "mjobs-discovery",
        "equivalents": ("DIAGNOSE_BROWSER_COLLECTION",),
    },
    "COMPANY_DISCOVER": {
        "queue": "mjobs-company-discovery",
        "equivalents": ("DISCOVER_COMPANY", "VALIDATE_COMPANY_SOURCE", "ENUMERATE_COMPANY"),
    },
    "COMPANY_SOURCE_REFRESH": {
        "queue": "mjobs-company-discovery",
        "equivalents": ("VALIDATE_COMPANY_SOURCE", "ENUMERATE_COMPANY"),
    },
    "AI_EVALUATE_QUEUED": {
        "queue": "mjobs-ai",
        "equivalents": ("AI_EVALUATE",),
    },
    "PREPARE": {
        "queue": "mjobs-document",
        "equivalents": ("GENERATE_RESUME", "GENERATE_COVER_LETTER", "PREPARE_APPLICATION"),
    },
    "RESUME_EXTRACT_QUEUED": {
        "queue": "mjobs-document",
        "equivalents": ("RESUME_EXTRACT",),
    },
    "UPLOADED_RESUME_COMPARE_QUEUED": {
        "queue": "mjobs-document",
        "equivalents": ("UPLOADED_RESUME_COMPARE",),
    },
    "APPLY_MOCK": {
        "queue": "mjobs-application",
        "equivalents": ("SUBMIT_APPLICATION_FIXTURE",),
    },
    "APPLICATION_FORM_REVIEW": {
        "queue": "mjobs-application",
        "equivalents": ("REVIEW_APPLICATION_FORM",),
    },
    "APPLICATION_DRY_RUN": {
        "queue": "mjobs-application",
        "equivalents": ("VERIFY_APPLICATION_DRY_RUN",),
    },
}


class OperationTypesContractSustainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-operation-types-")
        self.addCleanup(self.temp.cleanup)
        database = Path(self.temp.name) / "operations.db"
        self.database_url = f"sqlite:///{database.as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(with_ai_processing(deepcopy(PROFILE)))
        self.addCleanup(self.store.engine.dispose)
        env_patch = patch.dict(os.environ, {
            "MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({"diag-contract": "https://synthetic.invalid"}),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self._seed_application()

    def _seed_application(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="company", name="Synthetic Employer", domain="example.test",
            ))
            connection.execute(m.jobs.insert().values(
                id="job", company_id="company", requisition="REQ-1",
                title="Synthetic Role", description="Synthetic fixture",
                skills=[], location="Remote", remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.routes.insert().values(
                id="route", job_id="job", company_id="company", provider="mock",
                tenant="fixture", requisition="REQ-1", url="https://example.test/apply",
            ))
            connection.execute(m.applications.insert().values(
                id="application", job_id="job", route_id="route", profile_id="fixture",
                profile_version="v1", state="PREPARED", target="MOCK",
                fact_ids=[], trace={}, document_version=1, confirmation=None,
                created_at="2026-10-24T12:00:00Z", submitted_at=None,
            ))

    def _entity_for(self, kind):
        return "application" if kind.startswith("APPLICATION_") or kind == "APPLY_MOCK" else "fixture"

    def _enqueue_every_kind(self, store=None, *, suffix="initial"):
        store = store or self.store
        source_id = configure_source(store, "diag-contract", provider="browser")
        with store.engine.connect() as connection:
            source = dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == source_id)).mappings().one())
        profile = store.profile("fixture")
        contract = {
            "expected_count": 1,
            "tail_key": "id",
            "expected_tail": "job-1",
            "required_item_fields": ["id", "position", "company"],
        }
        binding = bind_browser_collection_admission(
            profile=profile,
            source=source,
            max_pages=1,
            collection_contract=contract,
            search_profile=None,
            source_registry=__import__(
                "services.discovery.sources.registry", fromlist=["DEFAULT_SOURCE_ADAPTER_REGISTRY"]
            ).DEFAULT_SOURCE_ADAPTER_REGISTRY,
        )
        parent_id = identity("diag-parent", suffix)
        with store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=parent_id,
                kind="DISCOVER",
                entity_id="fixture",
                params={
                    "profile_version": profile["version"],
                    "source_id": source_id,
                    "max_pages": 1,
                    "collection_contract": contract,
                    "browser_admission_binding": binding,
                    "request_id": f"parent-{suffix}",
                },
                state="COMPLETED",
                error=None,
                updated_at=now(),
                attempt_count=1,
                current_step="COMPLETED",
                progress=100,
                started_at=now(),
                completed_at=now(),
            ))
        result = {}
        for kind in PUBLIC_QUEUED_WORKFLOWS:
            params = {"request_id": f"request-{suffix}-{kind.casefold()}"}
            if kind == "BROWSER_COLLECTION_DIAGNOSTIC":
                params.update({
                    "parent_operation_id": parent_id,
                    "parent_attempt_count": 1,
                    "source_id": source_id,
                    "profile_version": profile["version"],
                    "max_pages": 1,
                    "parent_max_pages": 1,
                    "collection_contract": contract,
                    "admission_digest": binding["digest"],
                    "db_scope_digest": binding["db_scope_digest"],
                })
            result[kind] = enqueue_operation(
                store,
                kind,
                self._entity_for(kind),
                params,
                task_key=(
                    identity("browser-diagnostic-v1", "fixture", parent_id)
                    if kind == "BROWSER_COLLECTION_DIAGNOSTIC"
                    else f"task-{suffix}-{kind.casefold()}"
                ),
            )
        return result

    def _read(self, store, operation_id):
        with store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id
            )).mappings().one())

    def test_public_queue_inventory_is_exhaustive_and_canonically_bounded(self):
        expected_queues = {
            kind: contract["queue"] for kind, contract in PUBLIC_QUEUED_WORKFLOWS.items()
        }
        self.assertEqual(QUEUES, expected_queues)
        self.assertTrue(set(QUEUES).issubset(OPERATION_CATEGORIES))
        self.assertNotIn("BACKUP", QUEUES)
        self.assertNotIn("SUBMIT_APPLICATION", QUEUES)
        for kind, contract in PUBLIC_QUEUED_WORKFLOWS.items():
            with self.subTest(kind=kind):
                self.assertTrue(contract["equivalents"])
                self.assertTrue(all(value.isascii() and value.isupper()
                                    for value in contract["equivalents"]))

        source = textwrap.dedent(inspect.getsource(execute_operation))
        tree = ast.parse(source)
        handled_kinds = set()
        for comparison in (node for node in ast.walk(tree) if isinstance(node, ast.Compare)):
            expression = ast.get_source_segment(source, comparison) or ""
            if "operation" not in expression or "kind" not in expression:
                continue
            for comparator in comparison.comparators:
                if isinstance(comparator, ast.Constant) and isinstance(comparator.value, str):
                    handled_kinds.add(comparator.value)
                elif isinstance(comparator, ast.Name):
                    value = execute_operation.__globals__.get(comparator.id)
                    if isinstance(value, str):
                        handled_kinds.add(value)
        self.assertEqual(handled_kinds.intersection(QUEUES), set(QUEUES))

    def test_dispatch_uses_the_registered_queue_for_every_persisted_kind(self):
        operation_ids = self._enqueue_every_kind()
        redis = Mock()
        redis.ping.return_value = True
        queue = Mock()

        with patch("workers.dispatch.Redis.from_url", return_value=redis), \
                patch("workers.dispatch.Job.fetch", side_effect=NoSuchJobError), \
                patch("workers.dispatch.Queue", return_value=queue) as queue_type:
            result = dispatch_pending(self.store, "redis://unused/0")

        self.assertEqual(result, {"status": "DISPATCHED", "count": len(QUEUES)})
        self.assertEqual(queue_type.call_count, len(QUEUES))
        self.assertEqual(queue.enqueue.call_count, len(QUEUES))
        dispatched = {}
        for queue_call, enqueue_call in zip(queue_type.call_args_list, queue.enqueue.call_args_list):
            dispatched[enqueue_call.args[1]] = queue_call.args[0]
            self.assertEqual(enqueue_call.args[0], "workers.tasks.execute_operation")
            self.assertEqual(enqueue_call.kwargs["job_id"], enqueue_call.args[1])
        self.assertEqual(dispatched, {
            operation_ids[kind]: contract["queue"]
            for kind, contract in PUBLIC_QUEUED_WORKFLOWS.items()
        })
        redis.close.assert_called_once_with()

    def test_reopen_preserves_request_identity_and_bounded_terminal_ownership(self):
        operation_ids = self._enqueue_every_kind()
        self.store.engine.dispose()
        reopened = Store(self.database_url)
        self.addCleanup(reopened.engine.dispose)

        for kind, operation_id in operation_ids.items():
            with self.subTest(kind=kind):
                queued = self._read(reopened, operation_id)
                self.assertEqual(queued["id"], operation_id)
                self.assertEqual(queued["kind"], kind)
                self.assertEqual(queued["entity_id"], self._entity_for(kind))
                self.assertEqual(queued["params"]["request_id"],
                                 f"request-initial-{kind.casefold()}")
                self.assertEqual(QUEUES[queued["kind"]],
                                 PUBLIC_QUEUED_WORKFLOWS[kind]["queue"])

                owned = claim(reopened, operation_id)
                self.assertIsNotNone(owned)
                self.assertEqual(owned["attempt_count"], 1)
                self.assertEqual(owned["state"], "RUNNING")
                self.assertIsNotNone(owned["lease_expires_at"])
                cancellation = request_cancel(reopened, operation_id)
                self.assertTrue(cancellation["cancel_requested"])
                with reopened.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == operation_id
                    ).values(lease_expires_at=(
                        datetime.now(timezone.utc) - timedelta(seconds=1)
                    ).isoformat()))
                self.assertEqual(recover_expired(reopened), 1)
                terminal = self._read(reopened, operation_id)
                self.assertEqual(terminal["state"], "CANCELLED")
                self.assertEqual(terminal["error"], "CANCEL_REQUESTED")
                self.assertEqual(terminal["attempt_count"], 1)
                self.assertIsNotNone(terminal["completed_at"])
                self.assertIsNone(claim(reopened, operation_id))

    def test_unknown_kinds_and_dead_letter_retries_fail_closed(self):
        marker = "PRIVATE_PAYLOAD_MUST_NOT_ECHO"
        with self.assertRaises(ValueError) as rejected:
            enqueue_operation(
                self.store, "UNKNOWN_OPERATION", "fixture",
                {"request_id": "unknown", "private": marker},
            )
        self.assertEqual(str(rejected.exception), "OPERATION_TYPE_INVALID")
        self.assertNotIn(marker, str(rejected.exception))
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(func.count()).select_from(
                m.operations
            )).scalar_one(), 0)

        operation_ids = self._enqueue_every_kind(suffix="retry")
        for kind, operation_id in operation_ids.items():
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == operation_id
                ).values(
                    state="DEAD_LETTERED", error="SYNTHETIC_FAILURE",
                    attempt_count=MAX_ATTEMPTS, dead_lettered_at=now(),
                    completed_at=now(), current_step="FINALIZING",
                    recovery_metadata={"action": "MANUAL_REVIEW"},
                ))
            if kind == "BROWSER_COLLECTION_DIAGNOSTIC":
                with self.assertRaises(OperationActionError) as blocked:
                    retry_dead_letter(self.store, operation_id)
                self.assertEqual(blocked.exception.code, "OPERATION_NOT_RETRYABLE")
                unchanged = self._read(self.store, operation_id)
                self.assertEqual(unchanged["state"], "DEAD_LETTERED")
                self.assertEqual(unchanged["retry_count"], 0)
                continue
            result = retry_dead_letter(self.store, operation_id)
            self.assertEqual(result, {"operation_id": operation_id, "state": "QUEUED"})
            retried = self._read(self.store, operation_id)
            self.assertEqual(retried["id"], operation_id)
            self.assertEqual(retried["kind"], kind)
            self.assertEqual(retried["retry_count"], 1)
            self.assertEqual(retried["recovery_metadata"], {"action": "RETRY"})


if __name__ == "__main__":
    unittest.main()
