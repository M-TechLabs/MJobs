"""Role-lens selection is a minimal, profile-scoped projection of accepted facts."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from tests.integration.test_spine import PROFILE


class ProfileProjectionPrivacyTests(unittest.TestCase):
    JOB_ID = "profile-projection-job"
    FIXTURE_NAME = "Fixture Projection Owner"
    FIXTURE_EMAIL = "fixture-projection-private@example.test"
    FIXTURE_ANSWER = "FIXTURE_PRIVATE_ANSWER_MARKER"
    FIXTURE_ONLY_TEXT = "FIXTURE_ONLY_ACCEPTED_TEXT_MARKER"
    SHARED_FIXTURE_TEXT = "SHARED_FIXTURE_ACCEPTED_TEXT_MARKER"
    FIXTURE_PENDING_TEXT = "FIXTURE_PENDING_REVIEW_TEXT_MARKER"
    FIXTURE_UNVERIFIED_TEXT = "FIXTURE_UNVERIFIED_TEXT_MARKER"
    OTHER_NAME = "Other Projection Owner"
    OTHER_EMAIL = "other-projection-private@example.test"
    OTHER_ANSWER = "OTHER_PRIVATE_ANSWER_MARKER"
    OTHER_ONLY_TEXT = "OTHER_ONLY_ACCEPTED_TEXT_MARKER"
    SHARED_OTHER_TEXT = "SHARED_OTHER_ACCEPTED_TEXT_MARKER"
    OTHER_PENDING_TEXT = "OTHER_PENDING_REVIEW_TEXT_MARKER"

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-profile-projection-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'projection.sqlite').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(self.profile(
            "fixture", self.FIXTURE_NAME, self.FIXTURE_EMAIL, self.FIXTURE_ANSWER,
            acceptance="fixture",
        ))
        self.store.save_profile(self.profile(
            "other", self.OTHER_NAME, self.OTHER_EMAIL, self.OTHER_ANSWER,
            acceptance="other",
        ))
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "profile-projection-company", "name": "Synthetic Systems",
                "domain": "example.test",
            })
            upsert(connection, m.jobs, {
                "id": self.JOB_ID, "company_id": "profile-projection-company",
                "requisition": self.JOB_ID, "title": "Synthetic Support Engineer",
                "description": "Synthetic saved job for profile projection privacy.",
                "skills": ["Support"], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "profile-projection-route", "job_id": self.JOB_ID,
                "company_id": "profile-projection-company", "provider": "fixture",
                "tenant": "profile-projection", "requisition": self.JOB_ID,
                "url": "https://jobs.example.test/profile-projection",
            })
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def profile(self, profile_id, name, email, answer_text, *, acceptance):
        if acceptance == "fixture":
            facts = [
                self.fact("shared-fact", self.SHARED_FIXTURE_TEXT, "skill"),
                self.fact("fixture-only-fact", self.FIXTURE_ONLY_TEXT, "responsibility"),
                self.fact("pending-fact", self.FIXTURE_PENDING_TEXT, "skill",
                          user_approved=False),
                self.fact("unverified-fact", self.FIXTURE_UNVERIFIED_TEXT, "skill",
                          verified=False),
            ]
        else:
            facts = [
                self.fact("shared-fact", self.SHARED_OTHER_TEXT, "skill"),
                self.fact("other-only-fact", self.OTHER_ONLY_TEXT, "responsibility"),
                self.fact("pending-fact", self.OTHER_PENDING_TEXT, "skill",
                          user_approved=False),
            ]
        return {
            **PROFILE,
            "id": profile_id,
            "name": name,
            "email": email,
            "answers": [{
                "id": f"{profile_id}-answer", "text": answer_text,
                "source": "synthetic-projection-test", "verified": True,
                "user_approved": True, "confidence": 100,
            }],
            "facts": facts,
        }

    @staticmethod
    def fact(fact_id, text, kind, *, verified=True, user_approved=True):
        return {
            "id": fact_id, "text": text, "kind": kind,
            "source": "synthetic-projection-test", "verified": verified,
            "user_approved": user_approved, "confidence": 100,
        }

    def selection(self, profile_id, job_id=None):
        return self.client.get(
            f"/profiles/{profile_id}/jobs/{job_id or self.JOB_ID}"
            "/role-lenses/selection"
        )

    def assert_private(self, response, *markers):
        for marker in markers:
            self.assertNotIn(marker, response.text)

    def test_normal_projection_returns_only_accepted_identifiers_without_profile_values(self):
        before = self.store.profile("fixture")
        response = self.selection("fixture")

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        selection = body["selection"]
        self.assertEqual(body["profile_id"], "fixture")
        self.assertEqual(body["profile_version"], before["version"])
        self.assertEqual(selection["profile_id"], "fixture")
        self.assertEqual(selection["profile_version"], before["version"])
        self.assertEqual(selection["fact_ids"], ["fixture-only-fact", "shared-fact"])
        self.assertEqual(selection["emphasized_fact_ids"], [])
        self.assertEqual(selection["story_ids"], [])
        self.assertEqual(selection["stories"], [])

        references = selection["source_refs"]["facts"]
        self.assertEqual([row["fact_id"] for row in references], selection["fact_ids"])
        for row in references:
            self.assertEqual(set(row), {"fact_id", "fingerprint"})
            self.assertRegex(row["fingerprint"], r"^[0-9a-f]{64}$")
        self.assertEqual(len({row["fingerprint"] for row in references}), 2)

        self.assertNotIn("pending-fact", selection["fact_ids"])
        self.assertNotIn("unverified-fact", selection["fact_ids"])
        self.assert_private(
            response, self.FIXTURE_ONLY_TEXT, self.SHARED_FIXTURE_TEXT,
            self.FIXTURE_PENDING_TEXT, self.FIXTURE_UNVERIFIED_TEXT,
            self.FIXTURE_NAME, self.FIXTURE_EMAIL, self.FIXTURE_ANSWER,
        )
        self.assertEqual(self.store.profile("fixture"), before)

    def test_route_identity_isolates_same_named_fact_ids_and_fails_closed_when_missing(self):
        fixture = self.selection("fixture")
        other = self.selection("other")
        self.assertEqual(fixture.status_code, 200, fixture.text)
        self.assertEqual(other.status_code, 200, other.text)

        fixture_references = {
            row["fact_id"]: row["fingerprint"]
            for row in fixture.json()["selection"]["source_refs"]["facts"]
        }
        other_references = {
            row["fact_id"]: row["fingerprint"]
            for row in other.json()["selection"]["source_refs"]["facts"]
        }
        self.assertEqual(set(fixture_references), {"fixture-only-fact", "shared-fact"})
        self.assertEqual(set(other_references), {"other-only-fact", "shared-fact"})
        self.assertIn("shared-fact", fixture_references)
        self.assertIn("shared-fact", other_references)
        self.assertNotEqual(
            fixture_references["shared-fact"], other_references["shared-fact"],
        )
        self.assertNotIn("other-only-fact", fixture_references)
        self.assertNotIn("fixture-only-fact", other_references)

        self.assert_private(
            fixture, self.OTHER_ONLY_TEXT, self.SHARED_OTHER_TEXT,
            self.OTHER_PENDING_TEXT, self.OTHER_NAME, self.OTHER_EMAIL,
            self.OTHER_ANSWER,
        )
        self.assert_private(
            other, self.FIXTURE_ONLY_TEXT, self.SHARED_FIXTURE_TEXT,
            self.FIXTURE_PENDING_TEXT, self.FIXTURE_UNVERIFIED_TEXT,
            self.FIXTURE_NAME, self.FIXTURE_EMAIL, self.FIXTURE_ANSWER,
        )

        missing_profile = self.selection("missing")
        self.assertEqual(missing_profile.status_code, 404)
        self.assertEqual(missing_profile.json(), {
            "detail": {"code": "ROLE_LENS_PROFILE_NOT_FOUND"},
        })
        self.assert_private(
            missing_profile, self.FIXTURE_ONLY_TEXT, self.SHARED_FIXTURE_TEXT,
            self.OTHER_ONLY_TEXT, self.SHARED_OTHER_TEXT,
            self.FIXTURE_EMAIL, self.OTHER_EMAIL,
        )

        missing_job = self.selection("fixture", "missing-job")
        self.assertEqual(missing_job.status_code, 404)
        self.assertEqual(missing_job.json(), {
            "detail": {"code": "ROLE_LENS_JOB_NOT_FOUND"},
        })
        self.assert_private(
            missing_job, self.FIXTURE_ONLY_TEXT, self.SHARED_FIXTURE_TEXT,
            self.OTHER_ONLY_TEXT, self.SHARED_OTHER_TEXT,
            self.FIXTURE_EMAIL, self.OTHER_EMAIL,
        )


if __name__ == "__main__":
    unittest.main()
