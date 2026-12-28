"""Company pause/resume proof for a staged aggregator company import (MJ-REQ-153, Refs #154)."""
from __future__ import annotations

import types
import unittest
from copy import deepcopy

from sqlalchemy import func, select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.sources import set_company_source_enabled
from services.discovery.pause import (
    COMPANY_PAUSED_CODE,
    company_pause_state,
    is_company_paused,
    pause_company,
    resume_company,
)
from workers.dispatch import _pending_operations
from workers.operations import claim


class CompanyPauseStagedImport154Tests(unittest.TestCase):
    """Paused mid-run staged company import preserves identity and retry across restart."""

    def setUp(self):
        from tests.integration.test_aggregator_bootstrap_worker import (
            AggregatorBootstrapWorkerTests,
        )

        self.worker = AggregatorBootstrapWorkerTests(
            "test_v2_actual_worker_completes_without_changing_listing_policy",
        )
        self.worker.setUp()
        self.addCleanup(self.worker.doCleanups)
        self.worker._fresh_v2_family()
        self.store = self.worker.case.store
        self.request = deepcopy(self.worker.request)
        self.operation = deepcopy(self.worker.operation)
        self.company_id = self.request["company_id"]
        self.operation_id = self.request["operation_id"]

    def _snapshot(self, store=None):
        with (store or self.store).engine.connect() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == self.operation_id,
            )).mappings().one())
            request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == self.request["id"],
            )).mappings().one())
            counts = {
                name: int(connection.execute(
                    select(func.count()).select_from(table),
                ).scalar_one())
                for name, table in {
                    "companies": m.companies,
                    "domains": m.company_domains,
                    "sources": m.company_sources,
                    "jobs": m.jobs,
                    "postings": m.postings,
                    "observations": m.source_quality_observations,
                }.items()
            }
        return operation, request, counts

    def test_paused_staged_import_requeues_and_resumes_after_restart(self):
        before_op, before_request, before_counts = self._snapshot()
        identity = {
            "operation_id": before_op["id"],
            "params": deepcopy(before_op["params"]),
            "request_id": before_request["id"],
            "request_company_id": before_request["company_id"],
            "request_operation_id": before_request["operation_id"],
            "request_revision": before_request["revision"],
            "pending_intent": deepcopy(before_request["domain_evidence"][0]),
        }
        self.assertEqual(before_request["authorization"], "AGGREGATOR_BOOTSTRAP_PENDING")

        original_board = self.worker._greenhouse_board
        paused = {"done": False, "revision": None}

        def pause_during_import(worker, suffix, params=None):
            response = original_board(suffix, params)
            if not paused["done"]:
                paused["done"] = True
                paused["revision"] = pause_company(
                    self.store, self.company_id,
                    reason="Pause staged company import", expected_revision=0,
                )["revision"]
            return response

        self.worker._greenhouse_board = types.MethodType(pause_during_import, self.worker)
        self.addCleanup(setattr, self.worker, "_greenhouse_board", original_board)
        outcome = self.worker._execute()
        self.assertTrue(paused["done"], outcome)
        self.assertEqual(outcome["status"], "PAUSED", outcome)
        self.assertEqual(outcome["error_category"], COMPANY_PAUSED_CODE)

        operation, request, counts = self._snapshot()
        self.assertEqual(
            (operation["state"], operation["error"], operation["attempt_count"],
             operation["retry_count"]),
            ("QUEUED", COMPANY_PAUSED_CODE, 1, 0),
        )
        self.assertIsNone(operation["next_attempt_at"])
        self.assertIsNone(operation["lease_expires_at"])
        self.assertIsNone(operation["completed_at"])
        self.assertEqual(operation["recovery_metadata"], {"action": "RESUME"})
        self.assertEqual(operation["params"], identity["params"])
        self.assertEqual(request["id"], identity["request_id"])
        self.assertEqual(request["company_id"], identity["request_company_id"])
        self.assertEqual(request["operation_id"], identity["request_operation_id"])
        self.assertEqual(request["revision"], identity["request_revision"])
        # The proof, domain and enrollment stages that committed before the
        # import fetch remain staged; no import writes or failure observations land.
        self.assertEqual(request["authorization"], "AGGREGATOR_BOOTSTRAP_VERIFIED")
        self.assertEqual(request["domain_evidence"][0], identity["pending_intent"])
        self.assertEqual(counts["domains"], before_counts["domains"] + 1)
        self.assertEqual(counts["sources"], before_counts["sources"] + 1)
        self.assertEqual(counts["jobs"], before_counts["jobs"])
        self.assertEqual(counts["postings"], before_counts["postings"])
        self.assertEqual(counts["observations"], before_counts["observations"])
        staged_evidence = deepcopy(request["domain_evidence"])
        staged_counts = deepcopy(counts)
        with self.store.engine.connect() as connection:
            staged_source_id = connection.execute(select(m.company_sources.c.id).where(
                m.company_sources.c.company_id == self.company_id,
                m.company_sources.c.provider == "greenhouse",
            )).scalar_one()
        with self.store.engine.connect() as connection:
            self.assertTrue(is_company_paused(connection, self.company_id))
            self.assertNotIn(self.operation_id, {
                row["id"] for row in _pending_operations(connection)
            })
            audits = list(connection.execute(select(m.audit.c.action).where(
                m.audit.c.entity_id == self.operation_id,
            )).scalars())
        self.assertIn("COMPANY_DISCOVER_PAUSED", audits)
        self.assertNotIn("OPERATION_DEAD_LETTERED", audits)
        self.assertIsNone(claim(self.store, self.operation_id))

        # A process restart retains the durable pause and the staged operation identity.
        url = self.store.url
        self.store.engine.dispose()
        reopened = Store(url)
        self.worker.case.store = reopened
        self.store = reopened
        with reopened.engine.connect() as connection:
            state = company_pause_state(connection, self.company_id)
            restarted_operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == self.operation_id,
            )).mappings().one())
            restarted_request = dict(connection.execute(
                select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == self.request["id"],
                )
            ).mappings().one())
        self.assertEqual(
            (state["paused"], state["revision"], state["reason"]),
            (True, paused["revision"], "Pause staged company import"),
        )
        self.assertEqual(restarted_operation["state"], "QUEUED")
        self.assertEqual(restarted_operation["params"], identity["params"])
        self.assertEqual(restarted_operation["recovery_metadata"], {"action": "RESUME"})
        self.assertEqual(restarted_request["id"], identity["request_id"])
        self.assertEqual(restarted_request["authorization"], "AGGREGATOR_BOOTSTRAP_VERIFIED")
        self.assertEqual(restarted_request["domain_evidence"], staged_evidence)

        resume_company(
            reopened, self.company_id,
            reason="Resume staged company import", expected_revision=state["revision"],
        )
        with reopened.engine.connect() as connection:
            self.assertIn(self.operation_id, {
                row["id"] for row in _pending_operations(connection)
            })
        completed = self.worker._execute()
        self.assertEqual(completed["status"], "COMPLETED", completed)
        final_op, final_request, final_counts = self._snapshot(reopened)
        self.assertEqual(
            (final_op["state"], final_op["error"], final_op["attempt_count"],
             final_op["retry_count"]),
            ("COMPLETED", None, 2, 0),
        )
        self.assertIsNone(final_op["next_attempt_at"])
        self.assertEqual(final_op["id"], identity["operation_id"])
        self.assertEqual(final_op["params"], identity["params"])
        self.assertEqual(final_request["id"], identity["request_id"])
        self.assertEqual(final_request["company_id"], identity["request_company_id"])
        self.assertEqual(final_request["operation_id"], identity["request_operation_id"])
        self.assertEqual(final_request["authorization"], "AGGREGATOR_BOOTSTRAP_VERIFIED")
        self.assertEqual(final_request["domain_evidence"][0], identity["pending_intent"])
        self.assertEqual(final_request["domain_evidence"], staged_evidence)
        self.assertEqual(final_counts["domains"], staged_counts["domains"])
        self.assertEqual(final_counts["sources"], staged_counts["sources"])
        self.assertEqual(final_counts["jobs"], staged_counts["jobs"])
        self.assertEqual(final_counts["postings"], staged_counts["postings"] + 1)
        self.assertEqual(final_counts["observations"], staged_counts["observations"] + 1)
        with reopened.engine.connect() as connection:
            domain = connection.execute(select(m.company_domains).where(
                m.company_domains.c.company_id == self.company_id,
            )).mappings().one()
            source = connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == self.company_id,
                m.company_sources.c.provider == "greenhouse",
            )).mappings().one()
            jobs = list(connection.execute(select(m.jobs.c.company_id).where(
                m.jobs.c.company_id == self.company_id,
            )).scalars())
        self.assertEqual(domain["domain"], "acme.example")
        self.assertEqual(source["id"], staged_source_id)
        self.assertEqual(source["tenant"], "acme")
        self.assertTrue(jobs)
        replay = self.worker._execute()
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        _, _, replay_counts = self._snapshot(reopened)
        self.assertEqual(replay_counts, final_counts)

    def test_resumed_staged_import_refuses_paused_source_and_preserves_identity(self):
        before_op, before_request, _ = self._snapshot()
        identity = {
            "operation_id": before_op["id"],
            "params": deepcopy(before_op["params"]),
            "request_id": before_request["id"],
            "request_company_id": before_request["company_id"],
            "request_operation_id": before_request["operation_id"],
            "request_revision": before_request["revision"],
            "pending_intent": deepcopy(before_request["domain_evidence"][0]),
        }
        original_board = self.worker._greenhouse_board
        paused = {"done": False, "revision": None}

        def pause_during_import(worker, suffix, params=None):
            response = original_board(suffix, params)
            if not paused["done"]:
                paused["done"] = True
                paused["revision"] = pause_company(
                    self.store, self.company_id,
                    reason="Pause staged company import", expected_revision=0,
                )["revision"]
            return response

        self.worker._greenhouse_board = types.MethodType(pause_during_import, self.worker)
        self.addCleanup(setattr, self.worker, "_greenhouse_board", original_board)
        first = self.worker._execute()
        self.assertTrue(paused["done"], first)
        self.assertEqual(first["status"], "PAUSED", first)

        staged_op, staged_request, staged_counts = self._snapshot()
        self.assertEqual(staged_op["state"], "QUEUED")
        self.assertEqual(staged_op["attempt_count"], 1)
        self.assertEqual(staged_op["retry_count"], 0)
        self.assertEqual(staged_request["authorization"], "AGGREGATOR_BOOTSTRAP_VERIFIED")
        staged_evidence = deepcopy(staged_request["domain_evidence"])
        with self.store.engine.connect() as connection:
            staged_source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == self.company_id,
                m.company_sources.c.provider == "greenhouse",
            )).mappings().one())
        self.assertTrue(staged_source["enabled"])
        origin_source_id = identity["pending_intent"]["binding"]["company_source_id"]
        self.assertNotEqual(staged_source["id"], origin_source_id)

        # Restart, apply an explicit source pause independent of the company pause,
        # then resume the company. The ordinary staged-import resume must still refuse.
        url = self.store.url
        self.store.engine.dispose()
        reopened = Store(url)
        self.worker.case.store = reopened
        self.store = reopened
        set_company_source_enabled(reopened, staged_source["id"], enabled=False)
        with reopened.engine.connect() as connection:
            state = company_pause_state(connection, self.company_id)
        resume_company(
            reopened, self.company_id,
            reason="Resume company with paused source", expected_revision=state["revision"],
        )
        # The originating source pause also refuses ordinary resume without
        # consuming an attempt or changing request/source/retry identity.
        set_company_source_enabled(reopened, origin_source_id, enabled=False)
        origin_refused = self.worker._execute()
        self.assertEqual(origin_refused["status"], "PAUSED", origin_refused)
        self.assertEqual(origin_refused["error"], "SOURCE_PAUSED", origin_refused)
        origin_op, origin_request, origin_counts = self._snapshot(reopened)
        self.assertEqual(
            (origin_op["state"], origin_op["error"], origin_op["attempt_count"],
             origin_op["retry_count"]),
            ("QUEUED", COMPANY_PAUSED_CODE, 1, 0),
        )
        self.assertEqual(origin_op["params"], identity["params"])
        self.assertEqual(origin_request["domain_evidence"], staged_evidence)
        self.assertEqual(origin_counts, staged_counts)
        self.assertIsNone(claim(reopened, self.operation_id))
        set_company_source_enabled(reopened, origin_source_id, enabled=True)

        # An explicit pause on the staged enrolled source refuses the same way.
        set_company_source_enabled(reopened, staged_source["id"], enabled=False)
        refused = self.worker._execute()
        self.assertEqual(refused["status"], "PAUSED", refused)
        self.assertEqual(refused["error"], "SOURCE_PAUSED", refused)
        refused_op, refused_request, refused_counts = self._snapshot(reopened)
        self.assertEqual(
            (refused_op["state"], refused_op["error"], refused_op["attempt_count"],
             refused_op["retry_count"]),
            ("QUEUED", COMPANY_PAUSED_CODE, 1, 0),
        )
        self.assertEqual(refused_op["recovery_metadata"], {"action": "RESUME"})
        self.assertIsNone(refused_op["next_attempt_at"])
        self.assertIsNone(refused_op["lease_expires_at"])
        self.assertEqual(refused_op["params"], identity["params"])
        self.assertEqual(refused_request["id"], identity["request_id"])
        self.assertEqual(refused_request["company_id"], identity["request_company_id"])
        self.assertEqual(refused_request["operation_id"], identity["request_operation_id"])
        self.assertEqual(refused_request["revision"], identity["request_revision"])
        self.assertEqual(refused_request["authorization"], "AGGREGATOR_BOOTSTRAP_VERIFIED")
        self.assertEqual(refused_request["domain_evidence"], staged_evidence)
        self.assertEqual(refused_counts, staged_counts)
        with reopened.engine.connect() as connection:
            source_after_refusal = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == staged_source["id"],
            )).mappings().one())
        self.assertFalse(source_after_refusal["enabled"])
        self.assertIsNone(claim(reopened, self.operation_id))

        # A second restart keeps the refused operation, request and retry identity.
        reopened.engine.dispose()
        restarted = Store(url)
        self.worker.case.store = restarted
        self.store = restarted
        restarted_op, restarted_request, restarted_counts = self._snapshot(restarted)
        self.assertEqual(restarted_op["params"], identity["params"])
        self.assertEqual(restarted_op["state"], "QUEUED")
        self.assertEqual(restarted_op["attempt_count"], 1)
        self.assertEqual(restarted_op["retry_count"], 0)
        self.assertEqual(restarted_request["domain_evidence"], staged_evidence)
        self.assertEqual(restarted_counts, staged_counts)

        # Source resume releases the ordinary resume with the same identity.
        set_company_source_enabled(restarted, staged_source["id"], enabled=True)
        completed = self.worker._execute()
        self.assertEqual(completed["status"], "COMPLETED", completed)
        final_op, final_request, final_counts = self._snapshot(restarted)
        self.assertEqual(
            (final_op["state"], final_op["error"], final_op["attempt_count"],
             final_op["retry_count"]),
            ("COMPLETED", None, 2, 0),
        )
        self.assertEqual(final_op["params"], identity["params"])
        self.assertEqual(final_request["id"], identity["request_id"])
        self.assertEqual(final_request["company_id"], identity["request_company_id"])
        self.assertEqual(final_request["operation_id"], identity["request_operation_id"])
        self.assertEqual(final_request["authorization"], "AGGREGATOR_BOOTSTRAP_VERIFIED")
        self.assertEqual(final_request["domain_evidence"][0], identity["pending_intent"])
        self.assertEqual(final_counts["domains"], staged_counts["domains"])
        self.assertEqual(final_counts["sources"], staged_counts["sources"])
        self.assertEqual(final_counts["jobs"], staged_counts["jobs"])
        self.assertEqual(final_counts["postings"], staged_counts["postings"] + 1)
        self.assertEqual(final_counts["observations"], staged_counts["observations"] + 1)
        with restarted.engine.connect() as connection:
            resumed_source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == staged_source["id"],
            )).mappings().one())
        self.assertTrue(resumed_source["enabled"])
        self.assertEqual(resumed_source["tenant"], "acme")
        replay = self.worker._execute()
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        _, _, replay_counts = self._snapshot(restarted)
        self.assertEqual(replay_counts, final_counts)

    def test_ordered_origin_and_staged_source_pause_clears_import_once(self):
        from tests.integration.test_aggregator_bootstrap_worker import (
            AggregatorBootstrapWorkerTests,
        )

        for index, order in enumerate((("origin", "staged"), ("staged", "origin"))):
            with self.subTest(order=order):
                if index == 0:
                    worker = self.worker
                else:
                    worker = AggregatorBootstrapWorkerTests(
                        "test_v2_actual_worker_completes_without_changing_listing_policy",
                    )
                    worker.setUp()
                    self.addCleanup(worker.doCleanups)
                    worker._fresh_v2_family()
                store = worker.case.store
                request = deepcopy(worker.request)
                company_id = request["company_id"]
                operation_id = request["operation_id"]
                original_board = worker._greenhouse_board
                paused = {"done": False}

                def pause_during_import(
                    worker_self, suffix, params=None,
                    *, _original_board=original_board, _paused=paused,
                    _store=store, _company_id=company_id,
                ):
                    response = _original_board(suffix, params)
                    if not _paused["done"]:
                        _paused["done"] = True
                        pause_company(
                            _store, _company_id,
                            reason="Pause staged company import", expected_revision=0,
                        )
                    return response

                worker._greenhouse_board = types.MethodType(pause_during_import, worker)
                first = worker._execute()
                self.assertEqual(first["status"], "PAUSED", first)
                with store.engine.connect() as connection:
                    staged_op = dict(connection.execute(select(m.operations).where(
                        m.operations.c.id == operation_id,
                    )).mappings().one())
                    staged_request = dict(connection.execute(
                        select(m.company_discovery_requests).where(
                            m.company_discovery_requests.c.id == request["id"],
                        )
                    ).mappings().one())
                    staged_source = dict(connection.execute(select(m.company_sources).where(
                        m.company_sources.c.company_id == company_id,
                        m.company_sources.c.provider == "greenhouse",
                    )).mappings().one())
                    staged_counts = {
                        name: int(connection.execute(
                            select(func.count()).select_from(table),
                        ).scalar_one())
                        for name, table in {
                            "domains": m.company_domains,
                            "sources": m.company_sources,
                            "jobs": m.jobs,
                            "postings": m.postings,
                            "observations": m.source_quality_observations,
                        }.items()
                    }
                origin_source_id = staged_request["domain_evidence"][0]["binding"]["company_source_id"]
                staged_evidence = deepcopy(staged_request["domain_evidence"])

                url = store.url
                store.engine.dispose()
                reopened = Store(url)
                worker.case.store = reopened
                set_company_source_enabled(reopened, origin_source_id, enabled=False)
                set_company_source_enabled(reopened, staged_source["id"], enabled=False)
                with reopened.engine.connect() as connection:
                    state = company_pause_state(connection, company_id)
                resume_company(
                    reopened, company_id,
                    reason="Resume company", expected_revision=state["revision"],
                )
                for cleared in order:
                    if cleared == "origin":
                        set_company_source_enabled(reopened, origin_source_id, enabled=True)
                    else:
                        set_company_source_enabled(reopened, staged_source["id"], enabled=True)
                    result = worker._execute()
                    retried = worker._execute() if cleared == order[0] else None
                    with reopened.engine.connect() as connection:
                        operation = dict(connection.execute(select(m.operations).where(
                            m.operations.c.id == operation_id,
                        )).mappings().one())
                        row_request = dict(connection.execute(
                            select(m.company_discovery_requests).where(
                                m.company_discovery_requests.c.id == request["id"],
                            )
                        ).mappings().one())
                        counts = {
                            name: int(connection.execute(
                                select(func.count()).select_from(table),
                            ).scalar_one())
                            for name, table in {
                                "domains": m.company_domains,
                                "sources": m.company_sources,
                                "jobs": m.jobs,
                                "postings": m.postings,
                                "observations": m.source_quality_observations,
                            }.items()
                        }
                    if cleared == order[0]:
                        self.assertEqual(result["status"], "PAUSED", result)
                        self.assertEqual(result["error"], "SOURCE_PAUSED", result)
                        self.assertEqual(retried["status"], "PAUSED", retried)
                        self.assertEqual(retried["error"], "SOURCE_PAUSED", retried)
                        self.assertEqual(
                            (operation["state"], operation["error"],
                             operation["attempt_count"], operation["retry_count"]),
                            ("QUEUED", COMPANY_PAUSED_CODE, 1, 0),
                        )
                        self.assertEqual(operation["recovery_metadata"], {"action": "RESUME"})
                        self.assertEqual(operation["params"], staged_op["params"])
                        self.assertEqual(row_request["domain_evidence"], staged_evidence)
                        self.assertEqual(counts, staged_counts)
                        self.assertIsNone(claim(reopened, operation_id))
                        reopened.engine.dispose()
                        reopened = Store(url)
                        worker.case.store = reopened
                    else:
                        self.assertEqual(result["status"], "COMPLETED", result)
                        self.assertEqual(
                            (operation["state"], operation["error"],
                             operation["attempt_count"], operation["retry_count"]),
                            ("COMPLETED", None, 2, 0),
                        )
                        self.assertEqual(operation["params"], staged_op["params"])
                        self.assertEqual(row_request["domain_evidence"], staged_evidence)
                        self.assertEqual(counts["postings"], staged_counts["postings"] + 1)
                        self.assertEqual(counts["observations"], staged_counts["observations"] + 1)
                reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
