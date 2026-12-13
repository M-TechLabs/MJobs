"""MJ-REF-033 (#403): bounded read-only BrowserCollection diagnostic child reruns."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from rq.exceptions import NoSuchJobError
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.discovery.search_profiles import delete_search_profile, save_search_profile
from services.discovery.sources.browser import BrowserCollection
from services.discovery.sources.collect import configure_source
from services.discovery.sources.contract import (
    SearchBatch,
    SourceCompany,
    SourceItem,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import SourceAdapterRegistry
from tests.integration.test_spine import PROFILE
from workers.dispatch import dispatch_pending, enqueue_operation
from workers.operations import (
    MAX_ATTEMPTS,
    OperationActionError,
    claim,
    recover_expired,
    retry_dead_letter,
)
from workers.retries import discovery_retry_plan
from workers.tasks import execute_operation

ORIGIN = "https://synthetic-browser.invalid"


class _SyntheticBrowserAdapter(BrowserCollection):
    """In-memory synthetic BrowserCollection subclass; zero Playwright or network I/O."""

    def __init__(self, tenant, *, check=None, trusted_origin=ORIGIN, state=None, **kwargs):
        super().__init__(tenant, check=check, trusted_origin=trusted_origin, **kwargs)
        self._state = state if state is not None else {}

    def search(self):
        self._state["search_calls"] = self._state.get("search_calls", 0) + 1
        pages = self._state.get("pages", 2)
        for _ in range(pages):
            self.check()
            self.check.consume_page()
        if self._state.get("escape"):
            raise SourceError(self._state["escape"])
        return SearchBatch(
            endpoint=self.origin + "/",
            items=tuple(self._state.get("items", ())),
            source_company=self._state.get("company"),
            complete_inventory=self._state.get("complete_inventory", True),
        )


class BrowserDiagnosticRerunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-diag-403-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'diag.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({
            **deepcopy(PROFILE),
            "id": "other",
            "name": "Other Profile",
            "email": "other@example.test",
        })
        self.addCleanup(lambda: self.store.engine.dispose())

        self.company = SourceCompany(
            identity_parts=("synthetic-browser", "example-co"),
            name="Example Co",
            domain=ORIGIN,
        )
        self.items = (
            SourceItem({
                "id": "job-403-1",
                "position": "Systems Engineer",
                "company": "Example Co",
                "location": "Remote",
                "description": "Synthetic systems engineering role.",
                "url": f"{ORIGIN}/jobs/1",
            }, self.company),
            SourceItem({
                "id": "job-403-2",
                "position": "Platform Engineer",
                "company": "Example Co",
                "location": "Remote",
                "description": "Synthetic platform engineering role.",
                "url": f"{ORIGIN}/jobs/2",
            }, self.company),
        )
        self.adapter_state = {
            "origin": ORIGIN,
            "pages": 2,
            "items": self.items,
            "company": self.company,
            "complete_inventory": True,
            "search_calls": 0,
            "escape": None,
        }

        def factory(source, *, transport=None, check=None):
            self.assertIsNone(transport)
            return _SyntheticBrowserAdapter(
                source["tenant"],
                check=check,
                trusted_origin=self.adapter_state["origin"],
                request_timeout=source.get("request_timeout", 10),
                rate_limit=source.get("rate_limit", 60),
                state=self.adapter_state,
            )

        self.registry = SourceAdapterRegistry((("browser_synthetic", factory),))
        self.source_id = configure_source(
            self.store,
            "synthetic-board",
            provider="browser_synthetic",
            registry=self.registry,
        )
        self.environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root / "outputs"),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
        }

    def _client(self):
        return TestClient(create_app(
            self.store,
            "http://127.0.0.1:1",
            self.root,
            operation_mode="FIXTURE",
            source_registry=self.registry,
        ))

    def _admit_parent(self, *, profile_id="fixture", max_pages=2, expected_count=2, expected_tail="job-403-2", search_profile_id=None):
        body = {
            "profile_id": profile_id,
            "source_id": self.source_id,
            "max_pages": max_pages,
            "collection_contract": {
                "expected_count": expected_count,
                "tail_key": "id",
                "expected_tail": expected_tail,
                "required_item_fields": ["id", "position", "company"],
            },
        }
        if search_profile_id is not None:
            body["search_profile_id"] = search_profile_id
        with self._client() as client:
            response = client.post("/discovery", json=body)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["operation_id"]

    def _execute(self, operation_id):
        with patch.dict(os.environ, self.environment):
            return execute_operation(operation_id, source_registry=self.registry)

    def _reopen(self):
        self.store.engine.dispose()
        self.store = Store(self.database_url)

    def _snapshot_provider_and_history_state(self):
        with self.store.engine.connect() as connection:
            source = dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == self.source_id)).mappings().one())
            jobs = list(connection.execute(select(m.jobs).order_by(m.jobs.c.id)).mappings())
            postings = list(connection.execute(select(m.postings).order_by(m.postings.c.id)).mappings())
            snapshots = list(connection.execute(select(m.posting_snapshots).order_by(m.posting_snapshots.c.id)).mappings())
            matches = list(connection.execute(select(m.matches).order_by(m.matches.c.id)).mappings())
            observations = list(connection.execute(select(m.source_quality_observations).order_by(
                m.source_quality_observations.c.id)).mappings())
            search_history = list(connection.execute(select(m.audit).where(
                m.audit.c.action == "SEARCH_HISTORY_RECORDED").order_by(m.audit.c.id)).mappings())
            search_profiles = list(connection.execute(select(m.search_profiles).order_by(
                m.search_profiles.c.id)).mappings())
        return {
            "source": source,
            "jobs": [dict(r) for r in jobs],
            "postings": [dict(r) for r in postings],
            "snapshots": [dict(r) for r in snapshots],
            "matches": [dict(r) for r in matches],
            "observations": [dict(r) for r in observations],
            "search_history": [dict(r) for r in search_history],
            "search_profiles": [dict(r) for r in search_profiles],
        }

    def test_end_to_end_diagnostic_rerun_via_queue_preserves_parent_and_provider_state(self):
        parent_id = self._admit_parent()
        with self.store.engine.connect() as connection:
            parent_queued = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == parent_id)).mappings().one())
        binding = parent_queued["params"]["browser_admission_binding"]
        self.assertEqual(binding["version"], 1)
        self.assertEqual(len(binding["digest"]), 64)
        self.assertNotIn(ORIGIN, repr(parent_queued["params"]))

        parent_result = self._execute(parent_id)
        self.assertEqual(parent_result["status"], "COMPLETED", parent_result)
        self.assertEqual(self.adapter_state["search_calls"], 1)

        with self.store.engine.connect() as connection:
            parent_before = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == parent_id)).mappings().one())
        state_before = self._snapshot_provider_and_history_state()

        with self._client() as client:
            first = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "diag-req-001"},
            )
            self.assertEqual(first.status_code, 202, first.text)
            payload = first.json()
            self.assertFalse(payload["deduplicated"])
            child_id = payload["operation_id"]
            self.assertNotEqual(child_id, parent_id)

            duplicate = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "diag-req-001"},
            )
            self.assertEqual(duplicate.status_code, 202, duplicate.text)
            self.assertEqual(duplicate.json()["operation_id"], child_id)
            self.assertTrue(duplicate.json()["deduplicated"])

            conflicting = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "diag-req-001", "max_pages": 1},
            )
            self.assertEqual(conflicting.status_code, 409)

            concurrent = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "diag-req-002"},
            )
            self.assertEqual(concurrent.status_code, 409)

            exceeds = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "diag-req-003", "max_pages": 3},
            )
            self.assertEqual(exceeds.status_code, 422)

            arbitrary_url = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"url": "https://evil.invalid"},
            )
            self.assertEqual(arbitrary_url.status_code, 422)

        redis = Mock()
        redis.ping.return_value = True
        queue = Mock()
        with patch("workers.dispatch.Redis.from_url", return_value=redis), \
                patch("workers.dispatch.Job.fetch", side_effect=NoSuchJobError), \
                patch("workers.dispatch.Queue", return_value=queue) as queue_type:
            dispatched = dispatch_pending(self.store, "redis://unused/0")
        self.assertEqual(dispatched, {"status": "DISPATCHED", "count": 1})
        queue_type.assert_called_once_with("mjobs-discovery", connection=redis)
        self.assertEqual(queue.enqueue.call_args.args[:2], ("workers.tasks.execute_operation", child_id))

        diag_exec = self._execute(child_id)
        self.assertEqual(diag_exec["status"], "COMPLETED", diag_exec)
        self.assertEqual(self.adapter_state["search_calls"], 2)

        self._reopen()
        with self._client() as client:
            duplicate_after = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "diag-req-001"},
            )
            self.assertEqual(duplicate_after.status_code, 202)
            self.assertEqual(duplicate_after.json()["operation_id"], child_id)
            self.assertTrue(duplicate_after.json()["deduplicated"])

            different_id_after_terminal = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "diag-req-004"},
            )
            self.assertEqual(different_id_after_terminal.status_code, 409)
            self.assertEqual(different_id_after_terminal.json()["detail"]["code"], "BROWSER_DIAGNOSTIC_REQUEST_CONFLICT")

            different_budget_after_terminal = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "diag-req-001", "max_pages": 1},
            )
            self.assertEqual(different_budget_after_terminal.status_code, 409)
            self.assertEqual(different_budget_after_terminal.json()["detail"]["code"], "BROWSER_DIAGNOSTIC_REQUEST_CONFLICT")

            self.assertEqual(self.adapter_state["search_calls"], 2)

            read_resp = client.get(f"/profiles/fixture/diagnostic-reruns/{child_id}")
            self.assertEqual(read_resp.status_code, 200, read_resp.text)
            body = read_resp.json()
            self.assertEqual(body["operation_id"], child_id)
            self.assertEqual(body["operation_type"], "BROWSER_COLLECTION_DIAGNOSTIC")
            self.assertEqual(body["parent_operation_id"], parent_id)
            self.assertEqual(body["state"], "COMPLETED")
            self.assertEqual(body["correctness"], "NOT_ESTABLISHED")
            self.assertEqual(body["interpretation"], "AGREEMENT_IS_NOT_CORRECTNESS")
            diag = body["diagnostic_result"]
            self.assertEqual(diag["stop_reason"], "SUCCESS_ARTIFACT_VERIFIED")
            self.assertEqual(diag["budget"]["max_pages"], 2)
            self.assertEqual(diag["budget"]["pages_consumed"], 2)
            self.assertEqual(diag["collection_result"], {
                "code": "OUTPUT_VALID", "observed_count": 2, "tail_matches": True,
            })
            self.assertEqual(diag["counts"], {
                "items_observed": 2,
                "normalized_valid": 2,
                "rejected": 0,
                "quarantined": 0,
                "complete_inventory": True,
            })
            self.assertEqual(diag["parent_comparison"], {
                "parent_state": "COMPLETED",
                "parent_stop_reason": "SUCCESS_ARTIFACT_VERIFIED",
                "parent_collection_result": {
                    "code": "OUTPUT_VALID", "observed_count": 2, "tail_matches": True,
                },
                "outcome_matches_parent": True,
            })

            list_resp = client.get(f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns")
            self.assertEqual(list_resp.status_code, 200)
            self.assertEqual(len(list_resp.json()["diagnostics"]), 1)

            self.assertNotIn("Synthetic systems engineering role", repr(body))
            self.assertNotIn(ORIGIN, repr(body))

        with self.store.engine.connect() as connection:
            parent_after = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == parent_id)).mappings().one())
            recorded = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == child_id,
                m.audit.c.action == "BROWSER_COLLECTION_DIAGNOSTIC_RECORDED",
            )).mappings().all()
        self.assertEqual(parent_after, parent_before)
        self.assertEqual(len(recorded), 1)
        self.assertNotIn("Synthetic systems engineering role", repr(dict(recorded[0])))
        self.assertEqual(self._snapshot_provider_and_history_state(), state_before)

    def test_diagnostic_of_failed_parent_with_tighter_page_budget_and_no_request_id_dedupe(self):
        self.adapter_state.update(items=self.items[:1], pages=1)
        parent_id = self._admit_parent(max_pages=2, expected_count=2, expected_tail="job-403-2")
        parent_result = self._execute(parent_id)
        self.assertEqual(parent_result["status"], "BLOCKED")
        state_before = self._snapshot_provider_and_history_state()

        with self._client() as client:
            r1 = client.post(f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns", json={"max_pages": 1})
            r2 = client.post(f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns", json={"max_pages": 1})
        self.assertEqual(r1.status_code, 202, r1.text)
        self.assertEqual(r2.status_code, 202, r2.text)
        self.assertFalse(r1.json()["deduplicated"])
        self.assertTrue(r2.json()["deduplicated"])
        child_id = r1.json()["operation_id"]
        self.assertEqual(r2.json()["operation_id"], child_id)

        diag_result = self._execute(child_id)
        self.assertEqual(diag_result["status"], "BLOCKED")
        with self._client() as client:
            detail = client.get(f"/profiles/fixture/diagnostic-reruns/{child_id}").json()
        self.assertEqual(detail["diagnostic_result"]["stop_reason"], "COUNT_MISMATCH")
        self.assertTrue(detail["diagnostic_result"]["parent_comparison"]["outcome_matches_parent"])
        self.assertEqual(detail["correctness"], "NOT_ESTABLISHED")
        self.assertEqual(self._snapshot_provider_and_history_state(), state_before)

    def test_cross_profile_non_terminal_and_legacy_parent_fail_closed_before_collector(self):
        parent_id = self._admit_parent()

        with self._client() as client:
            non_terminal = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "non-terminal"},
            )
            self.assertEqual(non_terminal.status_code, 409)

            cross = client.post(
                f"/profiles/other/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "cross-profile"},
            )
            self.assertEqual(cross.status_code, 404)

        self.assertEqual(self._execute(parent_id)["status"], "COMPLETED")
        with self._client() as client:
            cross_after = client.post(
                f"/profiles/other/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "cross-profile"},
            )
            self.assertEqual(cross_after.status_code, 404)

            child_id = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "owned-diag"},
            ).json()["operation_id"]
            self.assertEqual(client.get(f"/profiles/other/diagnostic-reruns/{child_id}").status_code, 404)
            self.assertEqual(client.get(f"/profiles/other/collections/{parent_id}/diagnostic-reruns").status_code, 404)

        legacy_parent_id = enqueue_operation(self.store, "DISCOVER", "fixture", {
            "source_id": self.source_id,
            "profile_version": self.store.profile("fixture")["version"],
            "max_pages": 2,
            "collection_contract": {
                "expected_count": 2,
                "tail_key": "id",
                "expected_tail": "job-403-2",
                "required_item_fields": ["id", "position", "company"],
            },
            "request_id": "legacy-unbound",
        })
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == legacy_parent_id
            ).values(state="COMPLETED", attempt_count=1, completed_at=now()))

        with self._client() as client:
            legacy_req = client.post(
                f"/profiles/fixture/collections/{legacy_parent_id}/diagnostic-reruns",
                json={"request_id": "legacy-diag"},
            )
            self.assertEqual(legacy_req.status_code, 409)

        # Even if a child targeting a legacy parent exists directly in DB, claim refuses before read.
        forged_child = enqueue_operation(
            self.store,
            "BROWSER_COLLECTION_DIAGNOSTIC",
            "fixture",
            {
                "parent_operation_id": legacy_parent_id,
                "parent_attempt_count": 1,
                "source_id": self.source_id,
                "profile_version": self.store.profile("fixture")["version"],
                "max_pages": 1,
                "parent_max_pages": 2,
                "collection_contract": {
                    "expected_count": 2,
                    "tail_key": "id",
                    "expected_tail": "job-403-2",
                    "required_item_fields": ["id", "position", "company"],
                },
                "admission_digest": "0" * 64,
                "db_scope_digest": "0" * 64,
                "request_id": "forged-legacy",
            },
            task_key="forged-legacy-child",
        )
        before_calls = self.adapter_state["search_calls"]
        self.assertIsNone(claim(self.store, forged_child))
        self.assertEqual(self.adapter_state["search_calls"], before_calls)
        with self.store.engine.connect() as connection:
            row = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == forged_child)).mappings().one())
        self.assertEqual(row["state"], "BLOCKED")
        self.assertEqual(row["attempt_count"], 0)
        self.assertEqual(row["error"], "BROWSER_DIAGNOSTIC_LEGACY_PARENT_UNSUPPORTED")

    def test_cloned_valid_child_params_under_different_id_refuse_before_collection(self):
        parent_id = self._admit_parent()
        self.assertEqual(self._execute(parent_id)["status"], "COMPLETED")
        with self._client() as client:
            response = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "canonical"},
            )
        self.assertEqual(response.status_code, 202, response.text)
        canonical_child_id = response.json()["operation_id"]
        with self.store.engine.connect() as connection:
            canonical = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == canonical_child_id
            )).mappings().one())
        forged_id = enqueue_operation(
            self.store,
            canonical["kind"],
            canonical["entity_id"],
            deepcopy(canonical["params"]),
            task_key="otherwise-valid-noncanonical-child",
        )
        before_history = self._snapshot_provider_and_history_state()
        with self.store.engine.connect() as connection:
            parent_before = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == parent_id
            )).mappings().one())
        search_calls_before = self.adapter_state["search_calls"]

        self.assertIsNone(claim(self.store, forged_id))

        self.assertEqual(self.adapter_state["search_calls"], search_calls_before)
        self.assertEqual(self._snapshot_provider_and_history_state(), before_history)
        with self.store.engine.connect() as connection:
            parent_after = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == parent_id
            )).mappings().one())
            forged_after = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == forged_id
            )).mappings().one())
        self.assertEqual(parent_after, parent_before)
        self.assertEqual(forged_after["state"], "BLOCKED")
        self.assertEqual(forged_after["attempt_count"], 0)
        self.assertEqual(forged_after["error"], "BROWSER_DIAGNOSTIC_BINDING_INVALID")

    def test_changed_source_profile_origin_and_saved_search_refuse_before_collector(self):
        save_search_profile(self.store, {
            "id": "search-403",
            "profile_id": "fixture",
            "name": "Bounded Search",
            "enabled": True,
            "source_ids": [self.source_id],
            "include_titles": ["Engineer"],
        })
        # Case 1: Saved search mutated before original DISCOVER executes -> fails closed before collector.
        scoped_parent = self._admit_parent(search_profile_id="search-403")
        save_search_profile(self.store, {
            "id": "search-403",
            "profile_id": "fixture",
            "name": "Bounded Search",
            "enabled": True,
            "source_ids": [self.source_id],
            "include_titles": ["Manager"],
        })
        orig_blocked = self._execute(scoped_parent)
        self.assertEqual(orig_blocked["status"], "BLOCKED")
        self.assertEqual(self.adapter_state["search_calls"], 0)

        # Case 2: Valid scoped parent completes, then diagnostic child queued, then each mutation fails before collector.
        valid_parent = self._admit_parent(search_profile_id="search-403")
        self.assertEqual(self._execute(valid_parent)["status"], "COMPLETED")
        self.assertEqual(self.adapter_state["search_calls"], 1)

        mutations = ("source_disabled", "source_rate_limit", "profile_version", "search_deleted", "origin_changed")
        for idx, mutation in enumerate(mutations):
            with self.subTest(mutation=mutation):
                # Re-seed clean state in a sub-store or restore after each mutation.
                self._run_mutation_refusal_case(mutation, idx)

    def _run_mutation_refusal_case(self, mutation, idx):
        with tempfile.TemporaryDirectory(prefix=f"mjobs-mut-{mutation}-") as tmp:
            root = Path(tmp)
            store = Store(f"sqlite:///{(root / 'mut.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(deepcopy(PROFILE))
            state = {
                "origin": ORIGIN,
                "pages": 2,
                "items": self.items,
                "company": self.company,
                "complete_inventory": True,
                "search_calls": 0,
            }
            registry = SourceAdapterRegistry((("browser_synthetic", lambda s, *, transport=None, check=None: _SyntheticBrowserAdapter(
                s["tenant"], check=check, trusted_origin=state["origin"],
                request_timeout=s.get("request_timeout", 10), rate_limit=s.get("rate_limit", 60), state=state,
            )),))
            source_id = configure_source(store, f"mut-{idx}", provider="browser_synthetic", registry=registry)
            save_search_profile(store, {
                "id": "mut-search",
                "profile_id": "fixture",
                "name": "Mut Search",
                "enabled": True,
                "source_ids": [source_id],
                "include_titles": ["Engineer"],
            })
            env = {
                "MJOBS_DATABASE_URL": store.url,
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_OUTPUT_DIR": str(root / "outputs"),
                "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            }
            try:
                with TestClient(create_app(store, "http://127.0.0.1:1", root, operation_mode="FIXTURE", source_registry=registry)) as client:
                    parent_id = client.post("/discovery", json={
                        "profile_id": "fixture",
                        "source_id": source_id,
                        "search_profile_id": "mut-search",
                        "max_pages": 2,
                        "collection_contract": {
                            "expected_count": 2,
                            "tail_key": "id",
                            "expected_tail": "job-403-2",
                            "required_item_fields": ["id", "position", "company"],
                        },
                    }).json()["operation_id"]
                    with patch.dict(os.environ, env):
                        self.assertEqual(execute_operation(parent_id, source_registry=registry)["status"], "COMPLETED")
                    self.assertEqual(state["search_calls"], 1)

                    child_id = client.post(
                        f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                        json={"request_id": f"mut-{idx}"},
                    ).json()["operation_id"]

                if mutation == "source_disabled":
                    with store.engine.begin() as connection:
                        connection.execute(update(m.job_sources).where(
                            m.job_sources.c.id == source_id).values(enabled=False))
                elif mutation == "source_rate_limit":
                    with store.engine.begin() as connection:
                        connection.execute(update(m.job_sources).where(
                            m.job_sources.c.id == source_id).values(rate_limit=120))
                elif mutation == "profile_version":
                    store.save_profile({**deepcopy(PROFILE), "name": "Mutated Name"})
                elif mutation == "search_deleted":
                    delete_search_profile(store, "mut-search", "fixture")
                elif mutation == "origin_changed":
                    state["origin"] = "https://changed-origin.invalid"

                with patch.dict(os.environ, env):
                    refused = execute_operation(child_id, source_registry=registry)
                    duplicate_delivery = execute_operation(child_id, source_registry=registry)
                self.assertEqual(refused["status"], "BLOCKED", refused)
                self.assertEqual(duplicate_delivery["status"], "ALREADY_CLAIMED_OR_CAPACITY")
                self.assertEqual(state["search_calls"], 1)
                with store.engine.connect() as connection:
                    child = dict(connection.execute(select(m.operations).where(
                        m.operations.c.id == child_id)).mappings().one())
                self.assertEqual(child["state"], "BLOCKED")
                if mutation != "origin_changed":
                    self.assertEqual(child["attempt_count"], 0)
            finally:
                store.engine.dispose()

    def test_generic_and_auto_retries_do_not_reuse_diagnostic_while_discover_retry_intact(self):
        parent_id = self._admit_parent()
        self.assertEqual(self._execute(parent_id)["status"], "COMPLETED")
        with self._client() as client:
            child_id = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "retry-check"},
            ).json()["operation_id"]

        # 1. Auto-retry policy ignores diagnostic kind.
        self.assertIsNone(discovery_retry_plan(
            Mock(),
            {"kind": "BROWSER_COLLECTION_DIAGNOSTIC", "params": {}, "attempt_count": 1},
            SourceError("SOURCE_TIMEOUT"),
            now(),
        ))

        # 2. Lease expiration dead-letters diagnostic instead of requeueing it.
        claimed = claim(self.store, child_id)
        self.assertIsNotNone(claimed)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == child_id
            ).values(lease_expires_at=(datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()))
        self.assertEqual(recover_expired(self.store), 1)
        with self.store.engine.connect() as connection:
            dead_child = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == child_id)).mappings().one())
        self.assertEqual(dead_child["state"], "DEAD_LETTERED")
        self.assertEqual(dead_child["error"], "LEASE_EXPIRED")

        # 3. Generic retry API and helper refuse diagnostic child; DLQ marks it non-retryable.
        with self.assertRaises(OperationActionError) as exc:
            retry_dead_letter(self.store, child_id)
        self.assertEqual(exc.exception.code, "OPERATION_NOT_RETRYABLE")
        with self._client() as client:
            dlq = client.get("/operations/dead-letter-queue?profile_id=fixture").json()
            entry = next(item for item in dlq["operations"] if item["id"] == child_id)
            self.assertFalse(entry["retryable"])
            self.assertEqual(entry["retry_blocked_reason"], "OPERATION_NOT_RETRYABLE")
            retry_resp = client.post(f"/operations/{child_id}/retry")
            self.assertEqual(retry_resp.status_code, 409)
            self.assertEqual(retry_resp.json()["detail"]["code"], "OPERATION_NOT_RETRYABLE")

        # 4. Ordinary DISCOVER retry remains intact and does not reuse diagnostic child.
        ordinary_id = enqueue_operation(self.store, "DISCOVER", "fixture", {
            "source_id": self.source_id,
            "request_id": "ordinary-dlq",
        })
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == ordinary_id
            ).values(
                state="DEAD_LETTERED",
                error="SOURCE_TIMEOUT",
                attempt_count=MAX_ATTEMPTS,
                dead_lettered_at=now(),
                completed_at=now(),
            ))
        with self._client() as client:
            ordinary_retry = client.post(f"/operations/{ordinary_id}/retry")
            self.assertEqual(ordinary_retry.status_code, 202, ordinary_retry.text)
            self.assertEqual(ordinary_retry.json()["operation_id"], ordinary_id)
            self.assertEqual(ordinary_retry.json()["state"], "QUEUED")

    def test_diagnostic_page_budget_exhaustion(self):
        parent_budget_id = self._admit_parent(max_pages=2)
        self.assertEqual(self._execute(parent_budget_id)["status"], "COMPLETED")
        self.assertEqual(self.adapter_state["search_calls"], 1)

        with self._client() as client:
            budget_child = client.post(
                f"/profiles/fixture/collections/{parent_budget_id}/diagnostic-reruns",
                json={"request_id": "budget-exhaust", "max_pages": 1},
            ).json()["operation_id"]
        budget_res = self._execute(budget_child)
        self.assertEqual(budget_res["status"], "BLOCKED", budget_res)
        self.assertEqual(self.adapter_state["search_calls"], 2)
        with self._client() as client:
            detail = client.get(f"/profiles/fixture/diagnostic-reruns/{budget_child}").json()
        self.assertEqual(detail["diagnostic_result"]["stop_reason"], "PAGE_BUDGET_EXHAUSTED")
        self.assertEqual(detail["diagnostic_result"]["budget"]["max_pages"], 1)
        self.assertEqual(detail["diagnostic_result"]["budget"]["pages_consumed"], 1)

    def test_diagnostic_cancellation(self):
        parent_cancel_id = self._admit_parent(max_pages=2)
        self.assertEqual(self._execute(parent_cancel_id)["status"], "COMPLETED")
        self.assertEqual(self.adapter_state["search_calls"], 1)

        with self._client() as client:
            cancel_child = client.post(
                f"/profiles/fixture/collections/{parent_cancel_id}/diagnostic-reruns",
                json={"request_id": "cancel-diag"},
            ).json()["operation_id"]
            cancel_resp = client.post(f"/operations/{cancel_child}/cancel")
            self.assertEqual(cancel_resp.status_code, 202)
            self.assertEqual(cancel_resp.json()["state"], "CANCELLED")
        self.assertEqual(self._execute(cancel_child)["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        self.assertEqual(self.adapter_state["search_calls"], 1)

    def test_unbound_normal_browser_discover_runs_while_malformed_binding_and_unbound_diagnostic_refuse(self):
        unbound_id = enqueue_operation(self.store, "DISCOVER", "fixture", {
            "source_id": self.source_id,
            "max_pages": 2,
            "collection_contract": {
                "expected_count": 2,
                "tail_key": "id",
                "expected_tail": "job-403-2",
                "required_item_fields": ["id", "position", "company"],
            },
            "request_id": "existing-unbound-normal",
        })
        redis = Mock()
        redis.ping.return_value = True
        queue = Mock()
        with patch("workers.dispatch.Redis.from_url", return_value=redis), \
                patch("workers.dispatch.Job.fetch", side_effect=NoSuchJobError), \
                patch("workers.dispatch.Queue", return_value=queue):
            dispatched = dispatch_pending(self.store, "redis://unused/0")
        self.assertEqual(dispatched, {"status": "DISPATCHED", "count": 1})
        self.assertEqual(queue.enqueue.call_args.args[:2], ("workers.tasks.execute_operation", unbound_id))

        unbound_res = self._execute(unbound_id)
        self.assertEqual(unbound_res["status"], "COMPLETED", unbound_res)
        self.assertEqual(self.adapter_state["search_calls"], 1)

        with self._client() as client:
            diag_unbound = client.post(
                f"/profiles/fixture/collections/{unbound_id}/diagnostic-reruns",
                json={"request_id": "diag-unbound"},
            )
            self.assertEqual(diag_unbound.status_code, 409)
            self.assertEqual(diag_unbound.json()["detail"]["code"], "BROWSER_DIAGNOSTIC_LEGACY_PARENT_UNSUPPORTED")
        self.assertEqual(self.adapter_state["search_calls"], 1)

        for label, malformed in (
            ("none", None),
            ("missing_keys", {"version": 1}),
            ("bad_hex", {"version": 1, "digest": "bad", "db_scope_digest": "0" * 64}),
        ):
            with self.subTest(malformed=label):
                bad_id = enqueue_operation(self.store, "DISCOVER", "fixture", {
                    "source_id": self.source_id,
                    "max_pages": 2,
                    "collection_contract": {
                        "expected_count": 2,
                        "tail_key": "id",
                        "expected_tail": "job-403-2",
                        "required_item_fields": ["id", "position", "company"],
                    },
                    "browser_admission_binding": malformed,
                    "request_id": f"malformed-{label}",
                })
                res = self._execute(bad_id)
                self.assertEqual(res["status"], "BLOCKED", res)
                self.assertEqual(res["error_category"], "BROWSER_COLLECTION_ADMISSION_INVALID")
                self.assertEqual(self.adapter_state["search_calls"], 1)

    def test_diagnostic_attempt_conflict_refuses_without_new_child_or_fetch(self):
        parent_id = self._admit_parent()
        self.assertEqual(self._execute(parent_id)["status"], "COMPLETED")
        self.assertEqual(self.adapter_state["search_calls"], 1)

        with self._client() as client:
            created = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "attempt-scope-1", "attempt": 1},
            )
            self.assertEqual(created.status_code, 202, created.text)
            child_id = created.json()["operation_id"]

        self.assertEqual(self._execute(child_id)["status"], "COMPLETED")
        self.assertEqual(self.adapter_state["search_calls"], 2)

        # Simulate parent having an incremented attempt_count after retry.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == parent_id).values(attempt_count=2))

        with self._client() as client:
            stale_attempt = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "attempt-scope-1", "attempt": 1},
            )
            self.assertEqual(stale_attempt.status_code, 409)
            self.assertEqual(stale_attempt.json()["detail"]["code"], "BROWSER_DIAGNOSTIC_PARENT_ATTEMPT_MISMATCH")

            new_attempt_scope = client.post(
                f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                json={"request_id": "attempt-scope-1", "attempt": 2},
            )
            self.assertEqual(new_attempt_scope.status_code, 409)
            self.assertEqual(new_attempt_scope.json()["detail"]["code"], "BROWSER_DIAGNOSTIC_REQUEST_CONFLICT")

        with self.store.engine.connect() as connection:
            children = connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "BROWSER_COLLECTION_DIAGNOSTIC")).scalars().all()
        self.assertEqual(children, [child_id])
        self.assertEqual(self.adapter_state["search_calls"], 2)


if __name__ == "__main__":
    unittest.main()
