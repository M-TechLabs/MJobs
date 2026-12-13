"""Repeated DISCOVER history is read back from private synthetic SQLite."""
from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from apps.api.search_history import create_search_history_router
from packages.domain.operation_errors import source_collection_error_category
from services.discovery.sources.collect import SourceCollectionBoundaryError, _public_collection_failure
from services.discovery.sources.errors import SourceError
from services.discovery.search_history import list_search_history
from services.discovery.search_history import record_search_history
from services.discovery.search_history_events import build_search_history_record
from services.discovery.sources.collect import configure_source
from services.discovery.sources.greenhouse import Greenhouse
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation
from workers.tasks import FixtureOperationDisabled, _classify_unexpected_failure, execute_operation


class SearchHistoryRepeatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-search-history-repeat-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database = self.root / "history.sqlite"
        self.url = f"sqlite:///{self.database.as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({**deepcopy(PROFILE), "id": "other-profile",
                                 "email": "other@example.test"})
        self.source_id = configure_source(self.store, "acme", provider="greenhouse")
        self.requests = []
        self.jobs = [{
            "id": 1001,
            "internal_job_id": 5678,
            "title": "Python Engineer",
            "absolute_url": "https://boards.greenhouse.io/acme/jobs/1001",
            "content": "<p>Build services with Python and SQL.</p>",
            "location": {"name": "Remote - United States"},
            "updated_at": "2026-12-12T10:00:00Z",
        }]
        self.env = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:18700",
            "MJOBS_OUTPUT_DIR": str(self.root),
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _greenhouse_response(self, suffix, params=None):
        self.requests.append((suffix, params))
        if not suffix:
            return {"name": "Acme"}
        return {"jobs": list(self.jobs)}

    def _discover(self, attempt):
        if attempt > 1:
            with self.store.engine.begin() as connection:
                connection.execute(update(m.job_sources).where(
                    m.job_sources.c.id == self.source_id,
                ).values(last_attempt=None))
        operation_id = enqueue_operation(
            self.store, "DISCOVER", "fixture", {
                "source_id": self.source_id,
                "profile_ids": ["fixture"],
                "query": "Python Engineer",
                "filters": {"remote": True},
            }, task_key=f"search-history-repeat-{attempt}",
        )
        return operation_id, execute_operation(operation_id)

    def test_repeated_source_observations_keep_unchanged_zero_and_unknown_distinct(self):
        with patch.object(Greenhouse, "_get", lambda _adapter, suffix, params=None:
                          self._greenhouse_response(suffix, params)):
            # A repeated exact provider identity is countable; the collector
            # persists one posting identity and reports the extra observation.
            self.jobs = [self.jobs[0], dict(self.jobs[0])]
            first_id, first = self._discover(1)
            self.jobs = [self.jobs[0]]
            second_id, second = self._discover(2)
            self.jobs = []
            zero_id, zero = self._discover(3)
            self.jobs = [
                {
                    "id": 1001, "title": "Python Engineer",
                    "absolute_url": "https://boards.greenhouse.io/acme/jobs/1001",
                    "content": "Build services with Python and SQL.",
                    "location": {"name": "Remote - United States"},
                    "updated_at": "2026-12-12T10:00:00Z",
                },
                {
                    "id": 1002, "title": "Python Engineer",
                    "absolute_url": "https://boards.greenhouse.io/acme/jobs/1002",
                    "content": "Build services with Python and SQL.",
                    "location": {"name": "Remote - United States"},
                    "updated_at": "2026-12-12T10:00:00Z",
                },
            ]
            alias_id, alias = self._discover(4)
        self.assertEqual(first["status"], "COMPLETED")
        self.assertEqual(second["status"], "COMPLETED")
        self.assertEqual(zero["status"], "COMPLETED")
        self.assertEqual(len(self.requests), 8)
        self.assertTrue(all(suffix in {"", "/jobs"} for suffix, _ in self.requests))

        reopened = Store(self.url)
        try:
            history = list_search_history(reopened, "fixture")["runs"]
            by_id = {row["run_id"]: row for row in history}
            first_run = by_id[f"{first_id}:1"]
            second_run = by_id[f"{second_id}:1"]
            zero_run = by_id[f"{zero_id}:1"]
            alias_run = by_id[f"{alias_id}:1"]
            self.assertEqual(first_run["source"], "greenhouse:acme")
            self.assertEqual(first_run["query"], "Python Engineer")
            self.assertEqual(first_run["filters"], {"remote": True})
            self.assertEqual(first_run["profile_id"], "fixture")
            self.assertLessEqual(first_run["started_at"], first_run["finished_at"])
            self.assertEqual(first_run["errors"], [])
            self.assertEqual((first_run["results"], first_run["new_jobs"], first_run["duplicates"]), (2, 1, 1))
            self.assertEqual(first_run["posting_activity"], {
                "new": 1, "unchanged": 1, "updated": 0,
            })
            self.assertEqual((second_run["results"], second_run["new_jobs"], second_run["duplicates"]), (1, 0, 0))
            self.assertEqual(second_run["posting_activity"], {
                "new": 0, "unchanged": 1, "updated": 0,
            })
            # Re-observation across runs is not a duplicate; an empty complete
            # batch is a measured zero, while omitted evidence remains unknown.
            self.assertEqual((zero_run["results"], zero_run["new_jobs"], zero_run["duplicates"]),
                             (0, 0, 0))
            self.assertEqual(zero_run["posting_activity"], {
                "new": 0, "unchanged": 0, "updated": 0,
            })
            self.assertEqual((alias_run["results"], alias_run["duplicates"]), (2, 0))
            self.assertEqual(reopened.count("job_postings"), 2)
            self.assertEqual(reopened.count("canonical_jobs"), 2)

            with reopened.engine.connect() as connection:
                operations = connection.execute(select(m.operations).where(
                    m.operations.c.id.in_([first_id, second_id]),
                )).mappings().all()
                self.assertEqual({operation["kind"] for operation in operations}, {"DISCOVER"})
                self.assertEqual({operation["entity_id"] for operation in operations}, {"fixture"})
            legacy = build_search_history_record({
                "id": "historic-missing-evidence", "kind": "DISCOVER", "entity_id": "fixture",
                "params": {"source_id": self.source_id, "query": "Python Engineer",
                           "filters": {"remote": True}},
                "attempt_count": 1, "state": "COMPLETED",
                "last_attempt_at": "2026-12-11T10:00:00Z", "updated_at": "2026-12-11T10:01:00Z",
            })
            self.assertIsNotNone(legacy)
            record_search_history(reopened, legacy)
            historic_run = next(row for row in list_search_history(reopened, "fixture")["runs"]
                                if row["run_id"] == "historic-missing-evidence:1")
            self.assertIsNone(historic_run["results"])
            self.assertIsNone(historic_run["new_jobs"])
            self.assertIsNone(historic_run["duplicates"])

            def persist_explicit_run(run_id, *, results, new_jobs, duplicates, activity, errors):
                record_search_history(reopened, {
                    "run_id": f"synthetic-count-fixture:{run_id}", "profile_id": "fixture",
                    "source": "synthetic-independent-source", "query": "Explicit count fixture",
                    "filters": {"remote": True}, "started_at": "2026-12-10T10:00:00Z",
                    "finished_at": "2026-12-10T10:01:00Z", "status": "COMPLETED",
                    "results": results, "new_jobs": new_jobs, "duplicates": duplicates,
                    "posting_activity": activity, "errors": errors,
                })

            private_marker = "private-diagnostic-canary-237"
            control_failure = SourceError("SOURCE_HTTP_500")
            control_public, control_category = _public_collection_failure(control_failure)
            self.assertEqual(source_collection_error_category(control_failure.code), "NETWORK_ERROR")
            self.assertEqual(control_category, "NETWORK_ERROR")
            self.assertEqual(control_public.code, "SOURCE_HTTP_500")

            private_failure = SourceError(f"SOURCE_HTTP_500 {private_marker} stack frame")
            private_public, private_category = _public_collection_failure(private_failure)
            self.assertIsInstance(private_public, SourceCollectionBoundaryError)
            self.assertEqual(str(private_public), "SOURCE_COLLECTION_FAILED")
            self.assertIsNone(private_category)
            self.assertNotIn(private_marker, str(private_public))
            # execute_operation's generic exception branch classifies this
            # sanitized boundary by type; SourceCollectionBoundaryError has
            # no .code attribute, and the original private diagnostic is gone.
            private_worker_error = _classify_unexpected_failure(private_public)
            self.assertEqual(private_worker_error, "SourceCollectionBoundaryError")

            def persist_provider_error(run_id, code):
                record = build_search_history_record({
                    "id": run_id, "kind": "DISCOVER", "entity_id": "fixture",
                    "params": {"source_id": "synthetic-provider-error", "query": "Synthetic error",
                               "filters": {}},
                    "attempt_count": 1, "state": "DEAD_LETTERED", "error": code,
                    "last_attempt_at": "2026-12-09T10:00:00Z",
                    "updated_at": "2026-12-09T10:01:00Z",
                })
                self.assertIsNotNone(record)
                record_search_history(reopened, record)

            persist_provider_error("provider-error-positive-control", control_public.code)
            persist_provider_error("provider-error-redacted", private_worker_error)
            sanitized_failure_code = private_worker_error

            persist_explicit_run("synthetic-independent-duplicates", results=4, new_jobs=2,
                                 duplicates=2,
                                 activity={"new": 2, "unchanged": 1, "updated": 1},
                                 errors=[sanitized_failure_code])
            persist_explicit_run("synthetic-measured-zero", results=0, new_jobs=0,
                                 duplicates=0,
                                 activity={"new": 0, "unchanged": 0, "updated": 0},
                                 errors=[])

            app = FastAPI()
            app.include_router(create_search_history_router(reopened))
            with TestClient(app) as client:
                response = client.get("/profiles/fixture/search-history")
                self.assertEqual(response.status_code, 200, response.text)
                api_rows = {row["id"]: row for row in response.json()["items"]}
                self.assertEqual(api_rows[f"{first_id}:1"]["duplicates"], 1)
                self.assertEqual(api_rows[f"{second_id}:1"]["duplicates"], 0)
                self.assertEqual(api_rows[f"{second_id}:1"]["posting_activity"], {
                    "new": 0, "unchanged": 1, "updated": 0,
                })
                self.assertEqual((api_rows[f"{zero_id}:1"]["results"],
                                  api_rows[f"{zero_id}:1"]["new_jobs"],
                                  api_rows[f"{zero_id}:1"]["duplicates"]), (0, 0, 0))
                self.assertEqual(api_rows[f"{alias_id}:1"]["duplicates"], 0)
                self.assertIsNone(api_rows["historic-missing-evidence:1"]["duplicates"])
                explicit_counts = api_rows["synthetic-count-fixture:synthetic-independent-duplicates"]
                self.assertEqual(explicit_counts["duplicates"], 2)
                self.assertEqual(explicit_counts["posting_activity"]["unchanged"], 1)
                self.assertEqual(explicit_counts["errors"], [sanitized_failure_code])
                self.assertEqual((api_rows["synthetic-count-fixture:synthetic-measured-zero"]["results"],
                                  api_rows["synthetic-count-fixture:synthetic-measured-zero"]["new_jobs"],
                                  api_rows["synthetic-count-fixture:synthetic-measured-zero"]["duplicates"]), (0, 0, 0))
                self.assertNotIn(private_marker, response.text)
                self.assertEqual(api_rows["provider-error-positive-control:1"]["errors"],
                                 ["SOURCE_HTTP_500"])
                self.assertEqual(api_rows["provider-error-redacted:1"]["errors"],
                                 ["SourceCollectionBoundaryError"])
                self.assertEqual(client.get("/profiles/other-profile/search-history").json()["items"], [])

            malformed = dict(api_rows[f"{second_id}:1"], posting_activity={
                "new": 0, "unchanged": 0, "updated": 0,
            })
            invalid_app = FastAPI()
            invalid_app.include_router(create_search_history_router(
                reopened,
                history_lister=lambda _store, profile_id, **_kwargs: {
                    "profile_id": profile_id, "runs": [malformed], "next_cursor": None,
                },
            ))
            with TestClient(invalid_app) as client:
                invalid = client.get("/profiles/fixture/search-history")
                self.assertEqual(invalid.status_code, 500)
                self.assertEqual(invalid.json(), {
                    "detail": {"code": "SEARCH_HISTORY_RESPONSE_INVALID"},
                })
        finally:
            reopened.engine.dispose()

    def test_measured_duplicate_count_survives_error_after_collection(self):
        self.jobs = [self.jobs[0], dict(self.jobs[0])]
        with patch.object(Greenhouse, "_get", lambda _adapter, suffix, params=None:
                          self._greenhouse_response(suffix, params)), \
                patch("workers.tasks._record_supported_collection_candidates",
                      side_effect=FixtureOperationDisabled()):
            operation_id, result = self._discover(1)

        self.assertEqual(result["status"], "BLOCKED")
        reopened = Store(self.url)
        try:
            history = list_search_history(reopened, "fixture")["runs"]
            run = next(row for row in history if row["run_id"] == f"{operation_id}:1")
            self.assertEqual(run["status"], "FAILED")
            self.assertEqual((run["results"], run["duplicates"]), (2, 1))
            self.assertEqual(run["errors"], ["FIXTURE_OPERATION_DISABLED"])
        finally:
            reopened.engine.dispose()
