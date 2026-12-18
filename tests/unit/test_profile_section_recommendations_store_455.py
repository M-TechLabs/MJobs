"""Store-level revision immutability, stale-profile, request-conflict and API 422 proof for #455 (synthetic profiles only)."""
from pathlib import Path
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.profile_section_recommendations import create_profile_section_recommendations_router
from packages.persistence.profile_section_recommendations import (
    ProfileSectionRecommendationStoreError,
    create_profile_section_recommendations,
    list_profile_section_recommendations,
    profile_section_recommendation_revisions,
    record_profile_section_decisions,
)
from packages.persistence.store import Store


def synthetic_profile(profile_id="profile-a"):
    return {
        "id": profile_id,
        "name": "Synthetic Candidate",
        "email": f"{profile_id}@example.test",
        "preferences": {
            "desired_roles": ["Systems Administrator"],
            "career_goals": "Improve reliable systems operations\nLead a small platform team",
        },
        "facts": [
            {"id": "fact-summary", "kind": "summary", "text": "Systems Administrator focused on reliable operations.",
             "source": "synthetic-work-record", "verified": True, "user_approved": True, "confidence": 95},
            {"id": "fact-skill", "kind": "skill", "text": "Linux systems administration", "source": "synthetic-skills-record",
             "verified": True, "user_approved": True, "confidence": 90},
            {"id": "fact-experience", "kind": "experience", "text": "Maintained Linux systems for a synthetic team.",
             "source": "synthetic-role-record", "verified": True, "user_approved": True, "confidence": 92},
            {"id": "fact-pending", "kind": "experience", "text": "Managed an enterprise platform team.",
             "source": "synthetic-pending-record", "verified": False, "user_approved": False, "confidence": 100},
            {"id": "fact-low", "kind": "skill", "text": "Kubernetes", "source": "synthetic-low-confidence-record",
             "verified": True, "user_approved": True, "confidence": 79},
            {"id": "fact-unsourced", "kind": "accomplishment", "text": "Cut downtime by 90%.", "source": " ",
             "verified": True, "user_approved": True, "confidence": 100},
        ],
        "answers": [],
    }


BEFORE = {"headline": "Old headline", "about": "Old about", "experience": "Old experience", "skills": "Old skills"}
GOALS = ["Systems Administrator"]


class ProfileSectionRecommendationStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-profile-section-recommendations-")
        path = Path(self.temporary.name) / "profile.sqlite"
        self.store = Store(f"sqlite:///{path.as_posix()}")
        self.store.migrate()
        profile_section_recommendation_revisions.create(self.store.engine, checkfirst=True)
        self.profile_version = self.store.save_profile(synthetic_profile())
        self.other_profile_version = self.store.save_profile(synthetic_profile("profile-b"))

    def tearDown(self):
        self.store.engine.dispose()
        self.temporary.cleanup()

    def _create(self, *, profile_id="profile-a", expected_version=0, profile_version=None,
                request_id="generate-1", selected_goals=None, before=None):
        return create_profile_section_recommendations(
            self.store, profile_id=profile_id, expected_version=expected_version,
            expected_profile_version=profile_version or (self.profile_version if profile_id == "profile-a" else self.other_profile_version),
            selected_goals=selected_goals or GOALS, before=BEFORE if before is None else before,
            request_id=request_id,
        )

    def test_revision_round_trip_records_decisions_without_mutating_prior_revision(self):
        first = self._create()
        rec = next(item for item in first["recommendations"] if item["section"] == "experience")
        edited = record_profile_section_decisions(
            self.store, profile_id="profile-a", expected_version=1,
            changes=[{"recommendation_id": rec["recommendation_id"], "decision": "EDITED",
                      "edited_text": "Synthetic user edit, not validated."}], request_id="decision-1",
        )

        rows = list_profile_section_recommendations(self.store, "profile-a")
        self.assertEqual([row["version"] for row in rows], [1, 2])
        self.assertEqual(rows[0]["decisions"][rec["recommendation_id"]]["decision"], "PENDING")
        self.assertEqual(rows[1]["decisions"][rec["recommendation_id"]], {
            "decision": "EDITED", "edited_text": "Synthetic user edit, not validated.",
            "edited_text_validation": "USER_AUTHORED_UNVALIDATED",
        })
        self.assertEqual(edited["version"], 2)
        self.assertEqual(rows[0]["recommendations"], rows[1]["recommendations"])
        self.assertEqual(self.store.profile("profile-a")["version"], self.profile_version)

    def test_stale_revision_and_stale_profile_changes_fail_without_appending(self):
        first = self._create()
        rec = first["recommendations"][0]
        record_profile_section_decisions(
            self.store, profile_id="profile-a", expected_version=1,
            changes=[{"recommendation_id": rec["recommendation_id"], "decision": "REJECTED",
                      "edited_text": None}], request_id="decision-1",
        )
        with self.assertRaises(ProfileSectionRecommendationStoreError) as stale:
            record_profile_section_decisions(
                self.store, profile_id="profile-a", expected_version=1,
                changes=[{"recommendation_id": rec["recommendation_id"], "decision": "ACCEPTED",
                          "edited_text": None}], request_id="decision-stale",
            )
        self.assertEqual(stale.exception.code, "STALE_REVISION")
        self.assertEqual(len(list_profile_section_recommendations(self.store, "profile-a")), 2)

        changed_profile = synthetic_profile()
        changed_profile["facts"] = changed_profile["facts"] + [
            {"id": "new-fact", "kind": "skill", "text": "New synthetic skill", "source": "synthetic-update",
             "verified": True, "user_approved": True, "confidence": 100},
        ]
        new_version = self.store.save_profile(changed_profile)
        with self.assertRaises(ProfileSectionRecommendationStoreError) as stale_profile:
            self._create(expected_version=2, profile_version=self.profile_version,
                         request_id="generate-stale")
        self.assertEqual(stale_profile.exception.code, "STALE_PROFILE")
        latest = list_profile_section_recommendations(self.store, "profile-a")[-1]
        with self.assertRaises(ProfileSectionRecommendationStoreError) as stale_decision:
            record_profile_section_decisions(
                self.store, profile_id="profile-a", expected_version=latest["version"],
                changes=[{"recommendation_id": latest["recommendations"][0]["recommendation_id"],
                          "decision": "REJECTED", "edited_text": None}], request_id="decision-stale-profile",
            )
        self.assertEqual(stale_decision.exception.code, "STALE_PROFILE")
        self.assertNotEqual(new_version, self.profile_version)
        self.assertEqual(len(list_profile_section_recommendations(self.store, "profile-a")), 2)

    def test_idempotent_retry_and_profile_isolation(self):
        first = self._create()
        retry = self._create()
        other = self._create(profile_id="profile-b", request_id="other-profile-generate")

        self.assertEqual(first["id"], retry["id"])
        self.assertEqual(first["version"], retry["version"])
        self.assertEqual(other["profile_id"], "profile-b")
        self.assertEqual([row["profile_id"] for row in list_profile_section_recommendations(self.store, "profile-a")], ["profile-a"])
        self.assertEqual([row["profile_id"] for row in list_profile_section_recommendations(self.store, "profile-b")], ["profile-b"])
        with self.assertRaises(ProfileSectionRecommendationStoreError) as conflict:
            self._create(before=dict(BEFORE, about="different retry"))
        self.assertEqual(conflict.exception.code, "REQUEST_CONFLICT")

    def test_api_rejects_missing_goals_and_conflicting_edits_and_reads_durable_history(self):
        app = FastAPI()
        app.include_router(create_profile_section_recommendations_router(self.store))
        client = TestClient(app)
        path = "/profiles/profile-a/section-recommendations"
        payload = {
            "expected_version": 0, "expected_profile_version": self.profile_version,
            "selected_goals": GOALS,
            "sections": [{"section": key, "before_text": BEFORE[key]}
                         for key in ("headline", "about", "experience", "skills")],
            "request_id": "api-generate-1",
        }
        created = client.post(path, json=payload)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["version"], 1)
        readback = client.get(path)
        self.assertEqual(readback.status_code, 200)
        self.assertEqual(readback.json()["current"]["id"], created.json()["id"])

        missing_goal = client.post(path, json={**payload, "request_id": "api-no-goal", "selected_goals": []})
        self.assertEqual(missing_goal.status_code, 422)
        rec = created.json()["recommendations"][0]
        invalid_edit = client.post(path + "/decisions", json={
            "expected_version": 1, "request_id": "api-empty-edit", "changes":[
                {"recommendation_id": rec["recommendation_id"], "decision": "EDITED", "edited_text": " "},
            ],
        })
        self.assertEqual(invalid_edit.status_code, 422)
        self.assertEqual(len(client.get(path).json()["versions"]), 1)


if __name__ == "__main__":
    unittest.main()
