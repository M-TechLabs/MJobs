"""Collection refreshes and worker discovery preserve feedback scoring receipts."""
from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.matching_explanations import create_matching_explanations_router
from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.matching import build_explanation, recalculate
from services.discovery.manual_capture import capture_manual_job
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import collect_source, configure_source
from services.matching.feedback_scoring import validate_feedback_receipt
from services.matching.user_match_feedback import (
    apply_feedback_preference, list_feedback_preferences, record_feedback,
)
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation
from workers.tasks import execute_operation


PROFILE_WITH_SALARY_PREFERENCE = {
    **deepcopy(PROFILE),
    "preferences": {"salary_expectations": "$90,000-$110,000 per year"},
}

REMOTE_OK_PAYLOAD = [
    {"legal": "Remote OK API is free for personal use."},
    {
        "id": "2001",
        "slug": "backend-engineer-cloudscale-2001",
        "epoch": 1791205202,
        "date": "2026-10-05T13:00:02+00:00",
        "company": "CloudScale Inc",
        "position": "Backend Engineer",
        "tags": ["python"],
        "description": "<p>Build Python services for a remote team.</p>",
        "location": "Worldwide",
        "salary_min": 140000,
        "salary_max": 180000,
        "apply_url": "https://remoteok.com/remote-jobs/backend-engineer-cloudscale-2001",
        "url": "https://remoteok.com/remote-jobs/backend-engineer-cloudscale-2001",
    },
]


class FeedbackPreferenceCollectionRefreshTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-feedback-refresh-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'refresh.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE_WITH_SALARY_PREFERENCE))
        self.source_id = configure_source(
            self.store, "fixture", provider="remoteok", jitter_seconds=0,
            poll_interval=300, rate_limit=600,
        )
        self.transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json=REMOTE_OK_PAYLOAD),
        )
        collect_source(
            self.store, self.source_id, "fixture", transport=self.transport,
        )
        with self.store.engine.connect() as connection:
            self.job_id = connection.execute(select(m.jobs.c.id)).scalar_one()
        save_search_profile(self.store, {
            "id": "feedback-refresh-search", "profile_id": "fixture",
            "name": "feedback refresh search", "enabled": False,
            "include_titles": [], "exclude_titles": [], "required_keywords": [],
            "optional_keywords": [], "excluded_keywords": [], "exact_phrases": [],
            "technology_aliases": {}, "remote": "ANY",
            "employment_types": [], "source_ids": [],
        })
        app = FastAPI()
        app.include_router(create_matching_explanations_router(self.store))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.explanation_url = (
            "/profiles/fixture/search-profiles/feedback-refresh-search/jobs/"
            f"{self.job_id}/match-explanation"
        )

    def _match(self):
        profile = self.store.profile("fixture")
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.matches).where(
                m.matches.c.job_id == self.job_id,
                m.matches.c.profile_id == "fixture",
            )).mappings().one())

    def _make_source_due(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.source_id,
            ).values(
                last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None,
            ))

    def _apply_salary_preference(self):
        feedback = record_feedback(
            self.store, "fixture", self.job_id, "BAD_SALARY", "salary-feedback",
        )
        apply_feedback_preference(
            self.store, "fixture", feedback["feedback"]["id"],
            "salary", "increase", "salary-apply",
        )

    def test_collection_refresh_keeps_feedback_score_receipt_and_freshness(self):
        baseline = self._match()
        self.assertEqual(baseline["score"], 100.0)
        self._apply_salary_preference()
        recalculate(self.store, "fixture")
        rescored = self._match()
        self.assertEqual(rescored["score"], 86.96)
        receipt = rescored["components"]["feedback_preference_score"]
        self.assertEqual(receipt["scope"], "ordinary")
        self.assertEqual(receipt["score_before_feedback_preferences"], 100.0)
        self.assertEqual(validate_feedback_receipt(100.0, receipt), 86.96)

        # A default collect_source refresh (refresh_matches=True) must keep the
        # reviewed feedback factor and receipt instead of resetting to raw 100.
        self._make_source_due()
        collect_source(
            self.store, self.source_id, "fixture", transport=self.transport,
        )
        refreshed = self._match()
        self.assertEqual(refreshed["score"], 86.96)
        self.assertEqual(
            refreshed["components"]["feedback_preference_score"], receipt,
        )
        current = self.client.get(self.explanation_url)
        self.assertEqual(current.status_code, 200, current.text)
        self.assertEqual(current.json()["score"], 86.96)

        # A new applied preference without rescoring makes both readback and
        # comparison stale instead of serving the old score.
        feedback = record_feedback(
            self.store, "fixture", self.job_id, "WRONG_TECHNOLOGY",
            "technology-feedback",
        )
        apply_feedback_preference(
            self.store, "fixture", feedback["feedback"]["id"],
            "technology", "increase", "technology-apply",
        )
        stale = self.client.get(self.explanation_url)
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(
            stale.json()["detail"]["code"], "MATCH_EXPLANATION_STALE_CONTEXT",
        )
        self.assertEqual(self._match(), refreshed)

        # The next collection refresh incorporates all current reviewed
        # preferences deterministically.
        self._make_source_due()
        collect_source(
            self.store, self.source_id, "fixture", transport=self.transport,
        )
        updated = self._match()
        self.assertEqual(updated["score"], 88.46)
        updated_receipt = updated["components"]["feedback_preference_score"]
        self.assertEqual(
            validate_feedback_receipt(100.0, updated_receipt), 88.46,
        )
        refreshed_explanation = self.client.get(self.explanation_url)
        self.assertEqual(refreshed_explanation.status_code, 200,
                         refreshed_explanation.text)
        self.assertEqual(refreshed_explanation.json()["score"], 88.46)

    def test_legacy_match_without_receipt_fails_closed_when_preferences_exist(self):
        self._apply_salary_preference()
        profile = self.store.profile("fixture")
        with self.store.engine.connect() as connection:
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == self.job_id)).mappings().one())
        legacy = build_explanation(
            job, profile, scoring_method_version="weighted-skill-coverage-v0",
        )
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.update().where(
                m.matches.c.job_id == self.job_id,
                m.matches.c.profile_id == "fixture",
            ).values(score=legacy["score"], components=legacy["components"]))

        stale = self.client.get(self.explanation_url)
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(
            stale.json()["detail"]["code"], "MATCH_EXPLANATION_STALE_CONTEXT",
        )

        # A collection refresh replaces the stale legacy row with the current
        # feedback-adjusted score and receipt.
        self._make_source_due()
        collect_source(
            self.store, self.source_id, "fixture", transport=self.transport,
        )
        recovered = self._match()
        self.assertEqual(recovered["score"], 86.96)
        self.assertIn("feedback_preference_score", recovered["components"])
        fresh = self.client.get(self.explanation_url)
        self.assertEqual(fresh.status_code, 200, fresh.text)
        self.assertEqual(fresh.json()["score"], 86.96)

    def test_worker_source_discovery_refresh_preserves_feedback_receipt(self):
        self._apply_salary_preference()
        recalculate(self.store, "fixture")
        expected = self._match()
        self.assertEqual(expected["score"], 86.96)
        self._make_source_due()
        operation_id = enqueue_operation(self.store, "DISCOVER", "fixture", {
            "source_id": self.source_id, "profile_ids": ["fixture"],
        })
        calls = []
        recalculate_mock = Mock()

        def worker_collect(store, source_id, profile_id, profile_version=None,
                           check=None, transport=None, *, refresh_matches=True,
                           **kwargs):
            calls.append(refresh_matches)
            return collect_source(
                store, source_id, profile_id, profile_version,
                check=check, transport=self.transport,
                refresh_matches=refresh_matches, **kwargs,
            )

        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_OPERATION_MODE": "FIXTURE",
        }
        with patch.dict(os.environ, environment), \
                patch("workers.tasks.collect_source", side_effect=worker_collect), \
                patch("workers.tasks._record_supported_collection_candidates"), \
                patch("workers.tasks.recalculate", recalculate_mock):
            result = execute_operation(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(calls, [True])
        self.assertEqual(recalculate_mock.call_count, 0)
        refreshed = self._match()
        self.assertEqual(refreshed["score"], 86.96)
        self.assertEqual(
            refreshed["components"]["feedback_preference_score"],
            expected["components"]["feedback_preference_score"],
        )


class FeedbackPreparationAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-feedback-prep-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'prep.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE_WITH_SALARY_PREFERENCE))
        environment = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DOCUMENT_GENERATION_CONCURRENCY": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            operation_mode="FIXTURE",
        ))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_prepare_admission_freezes_feedback_adjusted_match_score(self):
        job = capture_manual_job(self.store, {
            "request_id": "feedback-prep-job",
            "title": "Synthetic Feedback Prep Role",
            "company": "Example Systems",
            "description": (
                "Responsibilities:\n- Build Python SQL services for this "
                "fictional employer. Salary $50,000-$60,000 per year."
            ),
            "profile_id": "fixture",
            "application_url": "https://boards.greenhouse.io/example/jobs/prep",
            "reference_url": "https://example.test/jobs/prep",
        })["job"]
        job_id = job["id"]
        with self.store.engine.begin() as connection:
            job_row = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == job_id,
            )).mappings().one())
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == job_id,
            ).values(attributes={
                **job_row["attributes"],
                "salary_min": 50000, "salary_max": 60000,
                "salary_currency": "USD", "salary_period": "YEAR",
                "salary_source": "EMPLOYER_PROVIDED",
            }))
        baseline = self.store.job(job_id, profile_id="fixture")["match"]
        self.assertEqual(baseline["score"], 100.0)
        feedback = record_feedback(
            self.store, "fixture", job_id, "BAD_SALARY", "prep-salary-feedback",
        )
        apply_feedback_preference(
            self.store, "fixture", feedback["feedback"]["id"],
            "salary", "increase", "prep-salary-apply",
        )
        recalculate(self.store, "fixture")
        rescored = self.store.job(job_id, profile_id="fixture")["match"]
        self.assertEqual(rescored["score"], 86.96)

        response = self.client.post("/applications", json={
            "profile_id": "fixture", "job_id": job_id,
            "request_id": "prep-with-feedback",
        })
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["operation_id"]
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
        snapshot = operation["params"]["preparation_priority"]
        self.assertEqual(snapshot["match_score"], 86.96)


if __name__ == "__main__":
    unittest.main()
