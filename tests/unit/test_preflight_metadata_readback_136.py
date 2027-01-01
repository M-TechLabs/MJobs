"""Issue #136: durable readback and invalid review-policy preflight gates."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import update

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.applications.preflight import (
    build_preflight_result,
    latest_preflight,
    persist_preflight,
)


PROFILE_ID = "fixture"
APPLICATION_ID = "synthetic-preflight-readback-136"
ROUTE_ID = "route-synthetic-136"
SENTINEL = "SYNTHETIC_ANSWER_VALUE_MUST_NOT_BE_ECHOED"
ROUTE = {
    "id": ROUTE_ID,
    "provider": "mock-ats",
    "tenant": "example",
    "requisition": "SYNTHETIC-136",
    "url": "http://127.0.0.1:1/ats/apply/SYNTHETIC-136",
}


def base_profile():
    return {
        "id": PROFILE_ID,
        "name": "Alex Example",
        "email": "alex@example.test",
        "facts": [],
        "answers": [{
            "id": "synthetic-answer",
            "question": "Synthetic validation question",
            "text": SENTINEL,
            "source": "Synthetic unit fixture",
            "confidence": 100,
            "verified": True,
            "user_approved": True,
        }],
        "preferences": {},
    }


def valid_questionnaire():
    return {
        "provider": "mock-ats",
        "tenant": "example",
        "requisition": "SYNTHETIC-136",
        "revision": 1,
        "questions": [{
            "id": "synthetic-question",
            "label": "Synthetic validation question",
            "required": True,
            "requirements": {"answer_ids": ["synthetic-answer"]},
        }],
    }


class PreflightMetadataReadback136Tests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-preflight-readback-136-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.db_url = f"sqlite:///{(Path(self.temporary.name) / 'preflight.db').as_posix()}"
        self.store = Store(self.db_url)
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")

    def reopen_store(self):
        reopened = Store(self.db_url)
        self.addCleanup(reopened.engine.dispose)
        return reopened

    def seed_application(self, profile_version, *, document_version=1):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "company-fixture-136",
                "name": "Fictional employer",
                "domain": "fictional.example",
            })
            upsert(connection, m.jobs, {
                "id": "job-fixture-136",
                "company_id": "company-fixture-136",
                "requisition": "SYNTHETIC-136",
                "title": "Systems Administrator",
                "description": "Synthetic unit-test fixture.",
                "skills": [],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": ROUTE_ID,
                "job_id": "job-fixture-136",
                "company_id": "company-fixture-136",
                "provider": "mock-ats",
                "tenant": "example",
                "requisition": "SYNTHETIC-136",
                "url": ROUTE["url"],
            })
            upsert(connection, m.applications, {
                "id": APPLICATION_ID,
                "job_id": "job-fixture-136",
                "route_id": ROUTE_ID,
                "profile_id": PROFILE_ID,
                "profile_version": profile_version,
                "state": "PREPARED",
                "target": "MOCK",
                "fact_ids": [],
                "trace": {},
                "document_version": document_version,
                "confirmation": None,
                "created_at": "2026-12-27T00:00:00+00:00",
                "submitted_at": None,
            })

    def save_and_load_profile(self, data):
        version = self.store.save_profile(data)
        return self.store.profile(PROFILE_ID, version)

    def test_invalid_question_metadata_persists_and_reads_back_without_sentinel(self):
        profile = self.save_and_load_profile(base_profile())
        self.seed_application(profile["version"], document_version=2)

        malformed = valid_questionnaire()
        malformed["extra"] = {"unserializable": set()}
        result = build_preflight_result(
            profile, ROUTE, malformed, {"resume", "cover-letter"},
        )
        result["document_version"] = 2

        persist_preflight(self.store, APPLICATION_ID, result)
        stored = latest_preflight(self.reopen_store(), APPLICATION_ID)

        self.assertIsNotNone(stored)
        self.assertEqual(stored["result"], "UNKNOWN")
        self.assertEqual(stored["reason"], "INVALID_QUESTION_METADATA")
        self.assertIsNone(stored["metadata_fingerprint"])
        self.assertEqual(stored["mappings"], [])
        self.assertEqual(stored["missing"], [])
        self.assertNotIn("answer_review", stored)
        self.assertTrue(stored["is_current"])
        self.assertEqual(stored["profile_version"], profile["version"])
        self.assertEqual(stored["document_version"], 2)
        self.assertEqual(stored["route_id"], ROUTE_ID)
        self.assertNotIn(SENTINEL, str(stored))

    def test_invalid_answer_review_policy_fails_closed_and_reads_back(self):
        profile = self.save_and_load_profile(base_profile())
        self.seed_application(profile["version"], document_version=1)
        questionnaire = valid_questionnaire()

        invalid_policies = {
            "not_a_dict": ["minimum_saved_answer_confidence"],
            "missing_key": {"minimum_saved_answer_confidence": 80},
            "unexpected_key": {
                "minimum_saved_answer_confidence": 80,
                "minimum_question_match_confidence": 0.8,
                "extra": True,
            },
            "answer_confidence_below_floor": {
                "minimum_saved_answer_confidence": 79,
                "minimum_question_match_confidence": 0.8,
            },
            "answer_confidence_bool": {
                "minimum_saved_answer_confidence": True,
                "minimum_question_match_confidence": 0.8,
            },
            "match_confidence_below_floor": {
                "minimum_saved_answer_confidence": 80,
                "minimum_question_match_confidence": 0.74,
            },
            "match_confidence_bool": {
                "minimum_saved_answer_confidence": 80,
                "minimum_question_match_confidence": True,
            },
        }
        for name, policy in invalid_policies.items():
            with self.subTest(name=name):
                result = build_preflight_result(
                    profile, ROUTE, questionnaire, {"resume", "cover-letter"},
                    answer_confidence_policy=policy,
                )
                result["document_version"] = 1
                self.assertEqual(result["result"], "UNKNOWN")
                self.assertEqual(result["reason"], "INVALID_ANSWER_REVIEW_POLICY")
                self.assertEqual(result["mappings"], [])
                self.assertEqual(result["missing"], [])
                self.assertNotIn("answer_review", result)
                self.assertNotIn(SENTINEL, str(result))

                persist_preflight(self.store, APPLICATION_ID, result)
                stored = latest_preflight(self.reopen_store(), APPLICATION_ID)
                self.assertEqual(stored["result"], "UNKNOWN")
                self.assertEqual(stored["reason"], "INVALID_ANSWER_REVIEW_POLICY")
                self.assertEqual(stored["mappings"], [])
                self.assertEqual(stored["missing"], [])
                self.assertNotIn("answer_review", stored)
                self.assertTrue(stored["is_current"])
                self.assertNotIn(SENTINEL, str(stored))

    def test_legacy_readback_without_application_reports_unknown_currentness(self):
        profile = self.save_and_load_profile(base_profile())
        result = build_preflight_result(
            profile, ROUTE, valid_questionnaire(), {"resume", "cover-letter"},
            answer_confidence_policy={},
        )
        persist_preflight(self.store, "orphan-synthetic-application-136", result)

        stored = latest_preflight(self.reopen_store(), "orphan-synthetic-application-136")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["result"], "UNKNOWN")
        self.assertEqual(stored["reason"], "INVALID_ANSWER_REVIEW_POLICY")
        self.assertIsNone(stored["is_current"])
        self.assertNotIn(SENTINEL, str(stored))

    def test_reopened_readback_marks_stale_on_version_or_route_drift(self):
        profile = self.save_and_load_profile(base_profile())
        self.seed_application(profile["version"], document_version=1)
        malformed = valid_questionnaire()
        malformed["revision"] = 0

        for label, overrides in {
            "document_version_drift": {"document_version": 99},
            "route_id_drift": {"route_id": "other-route-136"},
            "profile_version_drift": {"profile_version": "0" * 64},
        }.items():
            with self.subTest(case=label):
                result = build_preflight_result(
                    profile, ROUTE, malformed, {"resume", "cover-letter"},
                )
                result["document_version"] = 1
                result.update(overrides)
                persist_preflight(self.store, APPLICATION_ID, result)
                stored = latest_preflight(self.reopen_store(), APPLICATION_ID)
                self.assertEqual(stored["result"], "UNKNOWN")
                self.assertEqual(stored["reason"], "INVALID_QUESTION_METADATA")
                self.assertFalse(stored["is_current"])
                self.assertNotIn(SENTINEL, str(stored))

        # Saving a newer profile revision also invalidates currentness when the
        # application still references the previous profile version.
        updated = deepcopy(base_profile())
        updated["name"] = "Alex Updated"
        newer_profile = self.save_and_load_profile(updated)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == APPLICATION_ID,
            ).values(profile_version=newer_profile["version"]))
        matching_old = build_preflight_result(
            profile, ROUTE, malformed, {"resume", "cover-letter"},
        )
        matching_old["document_version"] = 1
        persist_preflight(self.store, APPLICATION_ID, matching_old)
        stored = latest_preflight(self.reopen_store(), APPLICATION_ID)
        self.assertFalse(stored["is_current"])


if __name__ == "__main__":
    unittest.main()
