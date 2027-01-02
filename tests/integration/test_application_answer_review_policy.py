"""Owner policy: always review per application, then fill through that review."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import select, update
import httpx

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.answer_review_gate import (
    ACTION,
    record_application_answer_review,
)
from services.applications.mock_adapter import apply_mock
from services.applications.preflight import latest_preflight
from services.applications.mock_answer_bindings import (
    MOCK_ANSWER_SLOTS, slot_candidate_ids,
)
from services.company_discovery.company_context_refresh import (
    refresh_company_context, review_generated_company_context,
)
from services.company_discovery.domains import confirm_company_name, record_company_domain
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ANSWERS = [
    {"id": "synthetic-country", "question": "Country",
     "text": "United States", "source": "User-reviewed fixture",
     "verified": True, "user_approved": True, "confidence": 95},
    {"id": "synthetic-remote", "question": "Remote role",
     "text": "yes", "source": "User-reviewed fixture",
     "verified": True, "user_approved": True, "confidence": 95},
    {"id": "synthetic-fixture-answer", "question": "Approved fixture answer",
     "text": "Controlled fictional test application.",
     "source": "User-reviewed fixture", "verified": True,
     "user_approved": True, "confidence": 95},
]


class SyntheticCompanyClient:
    def get(self, url):
        return httpx.Response(
            200,
            text="<p>Example Systems provides synthetic fixture services.</p>",
            headers={"content-type": "text/html"},
            request=httpx.Request("GET", url),
        )


class ApplicationAnswerReviewPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-answer-policy-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'policy.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile["answers"] = deepcopy(ANSWERS)
        self.store.save_profile(profile)
        other = deepcopy(profile)
        other.update(id="other-profile", email="other@example.invalid")
        self.store.save_profile(other)
        self.fixture = fixture_server()
        self.origin = self.fixture.__enter__()
        applications = {}
        for profile_id in ("fixture", "other-profile"):
            discover(self.store, self.origin, profile_id)
        domain = "answer-review-fixture.example"
        job = next(row for row in self.store.jobs("fixture")
                   if row["requisition"] == "B")
        career_url = f"https://careers.{domain}/jobs"
        source = upsert_company_job_source(
            self.store, company_id=job["company_id"], provider="rss",
            tenant_identifier="answer-review-fixture",
            career_url=career_url, feed_url=career_url + ".xml",
            collection_strategy="RSS", confidence=0.90,
        )
        record_company_domain(
            self.store, job["company_id"], domain,
            "VERIFIED_EXISTING_DOMAIN", ["synthetic local answer-review fixture"],
        )
        with self.store.engine.begin() as connection:
            posting = connection.execute(select(m.postings).where(
                m.postings.c.job_id == job["id"])).mappings().one()
            connection.execute(update(m.postings).where(
                m.postings.c.id == posting["id"]).values(
                    source="company-feed:" + source["id"],
                    source_url=career_url + ".xml",
                ))
        for profile_id in ("fixture", "other-profile"):
            confirm_company_name(
                self.store, job["company_id"], job["company"],
                profile_id=profile_id, job_id=job["id"],
            )
            profile_version = self.store.profile(profile_id)["version"]
            context = refresh_company_context(
                self.store, source["id"], profile_id=profile_id,
                expected_profile_version=profile_version, expected_revision=0,
                request_id=f"answer-review-{profile_id}",
                source_url=f"https://careers.{domain}/about",
                summarize=lambda _evidence: {
                    "company_name": job["company"],
                    "industry": "synthetic fixture services",
                    "summary": "provides synthetic fixture services",
                    "key_signals": [],
                },
                client=SyntheticCompanyClient(),
            )
            review_generated_company_context(
                self.store, context["id"], profile_id=profile_id,
                company_source_id=source["id"], approved=True,
                content_sha256=context["content_sha256"],
            )
            applications[profile_id] = prepare(
                self.store, job["id"], profile_id, self.root,
            )
        self.app_a = applications["fixture"]
        self.app_b = applications["other-profile"]

    def tearDown(self):
        self.fixture.__exit__(None, None, None)
        self.store.engine.dispose()
        self.temp.cleanup()

    def approve_required_answers(self, profile_id, application_id):
        profile = self.store.profile(profile_id)
        preflight = latest_preflight(self.store, application_id)
        if preflight is None:
            with patch("services.applications.mock_adapter.sync_playwright") as browser:
                blocked = apply_mock(
                    self.store, application_id, self.origin, self.root,
                )
                browser.assert_not_called()
            self.assertEqual(blocked["state"], "REVIEW_REQUIRED")
            preflight = latest_preflight(self.store, application_id)
        self.assertIsNotNone(preflight)
        fingerprint = preflight["metadata_fingerprint"]
        for row in preflight.get("mappings", []):
            question_id = row.get("question_id")
            if question_id not in MOCK_ANSWER_SLOTS:
                continue
            candidates = slot_candidate_ids(
                profile["answers"], question_id,
                MOCK_ANSWER_SLOTS[question_id],
            )
            if len(candidates) != 1:
                continue
            record_application_answer_review(
                self.store, profile_id, application_id,
                question_id=question_id, question=row["question"],
                answer_id=candidates[0], form_fingerprint=fingerprint,
            )

    def test_verified_profile_answers_do_not_auto_fill_without_application_review(self):
        with patch("services.applications.mock_adapter.sync_playwright") as browser:
            result = apply_mock(
                self.store, self.app_a, self.origin, self.root,
            )
            browser.assert_not_called()
        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        preflight = latest_preflight(self.store, self.app_a)
        self.assertEqual(preflight["result"], "UNKNOWN")
        self.assertTrue(all(
            row.get("review_required") is True
            or row.get("question_id") not in ("country", "remote", "fixture_question")
            for row in preflight.get("answer_review", [])
        ))

    def test_explicit_application_review_enables_fill_and_remains_application_scoped(self):
        self.approve_required_answers("fixture", self.app_a)
        result = apply_mock(self.store, self.app_a, self.origin, self.root)
        self.assertEqual(result["state"], "DRY_RUN_COMPLETE")
        self.assertIn("VALIDATE", result["trace"])
        self.assertIn("STOP_BEFORE_SUBMIT", result["trace"])
        counts = self.fixture_origin_counts()
        self.assertEqual(counts["submit"], 0)

        # The same saved profile answers on another application still require
        # their own explicit review.
        with patch("services.applications.mock_adapter.sync_playwright") as browser:
            other = apply_mock(
                self.store, self.app_b, self.origin, self.root,
            )
            browser.assert_not_called()
        self.assertEqual(other["state"], "REVIEW_REQUIRED")

        # The durable review event stores exact digests and no answer text/source.
        with self.store.engine.connect() as connection:
            payloads = list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.app_a,
                m.audit.c.action == ACTION,
            )).scalars())
        self.assertGreaterEqual(len(payloads), 3)
        serialized = json.dumps(payloads, sort_keys=True)
        for marker in (
                "United States", "User-reviewed fixture", "yes",
                "Controlled fictional test application."):
            self.assertNotIn(marker, serialized)
        self.assertTrue(any(row.get("answer_sha256") for row in payloads))

    def test_changed_answer_invalidates_review_and_sensitive_prompt_is_rejected(self):
        self.approve_required_answers("other-profile", self.app_b)
        current = self.store.profile("other-profile")
        changed = deepcopy(current)
        next(row for row in changed["answers"]
             if row["id"] == "synthetic-country")["text"] = "Canada"
        changed_version = self.store.save_profile(changed)
        application = self.store.application(self.app_b)
        job = self.store.job(application["job_id"], "other-profile")
        with self.store.engine.connect() as connection:
            posting = connection.execute(select(m.postings).where(
                m.postings.c.job_id == job["id"])).mappings().one()
        source_id = posting["source"].removeprefix("company-feed:")
        context = refresh_company_context(
            self.store, source_id, profile_id="other-profile",
            expected_profile_version=changed_version, expected_revision=1,
            request_id="answer-review-other-profile-after-answer-change",
            source_url="https://careers.answer-review-fixture.example/other-profile/about",
            summarize=lambda _evidence: {
                "company_name": job["company"],
                "industry": "synthetic fixture services",
                "summary": "provides synthetic fixture services",
                "key_signals": [],
            },
            client=SyntheticCompanyClient(),
        )
        review_generated_company_context(
            self.store, context["id"], profile_id="other-profile",
            company_source_id=source_id, approved=True,
            content_sha256=context["content_sha256"],
        )
        prepare(self.store, job["id"], "other-profile", self.root)
        with patch("services.applications.mock_adapter.sync_playwright") as browser:
            result = apply_mock(
                self.store, self.app_b, self.origin, self.root,
            )
            browser.assert_not_called()
        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        with self.assertRaisesRegex(ValueError, "APPLICATION_ANSWER_NOT_APPROVED"):
            record_application_answer_review(
                self.store, "fixture", self.app_a,
                question_id="legal-authorization",
                question="Are you legally authorized to work in the United States?",
                answer_id="synthetic-country",
                form_fingerprint="a" * 64,
            )

    def fixture_origin_counts(self):
        import httpx
        return httpx.get(
            self.origin + "/_test/request-counts", trust_env=False,
        ).json()


if __name__ == "__main__":
    unittest.main()
