"""Fictional SQLite persistence and profile-router proof for #455."""
from pathlib import Path
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select

from apps.api.profile_section_recommendations import create_profile_section_recommendations_router
from packages.persistence.models import profiles
from packages.persistence.profile_section_recommendations import profile_section_recommendation_revisions
from services.career_profile.section_recommendations import SECTIONS


PROFILE_VERSION = "a" * 64
PROFILE = {
    "id": "fictional-profile", "version": PROFILE_VERSION,
    "preferences": {"desired_roles": ["Systems Administrator"], "career_goals": ""},
    "facts": [{"id": "fact-linux", "kind": "skill", "text": "Linux systems administration",
               "source": "fictional-record", "verified": True, "user_approved": True,
               "confidence": 90}],
}
BEFORE = {section: f"Old {section}" for section in SECTIONS}


class FictionalStore:
    def __init__(self, engine):
        self.engine = engine

    def profile(self, profile_id, **_kwargs):
        if profile_id == PROFILE["id"]:
            return dict(PROFILE)
        raise KeyError(profile_id)


class ProfileSectionRecommendationsApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-section-recs-")
        self.addCleanup(self.directory.cleanup)
        path = Path(self.directory.name) / "fictional.sqlite"
        self.engine = create_engine(f"sqlite:///{path.as_posix()}")
        self.addCleanup(self.engine.dispose)
        # Explicit minimal fixture schema; no application migration or user data.
        profiles.create(self.engine)
        profile_section_recommendation_revisions.create(self.engine)
        with self.engine.begin() as connection:
            connection.execute(profiles.insert().values(
                id=PROFILE["id"], name="Fictional Candidate", email="fictional@example.test",
                version=PROFILE_VERSION,
            ))
        app = FastAPI()
        app.include_router(create_profile_section_recommendations_router(FictionalStore(self.engine)))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    @staticmethod
    def create_payload(expected_version=0, request_id="create-1"):
        return {"expected_version": expected_version, "expected_profile_version": PROFILE_VERSION,
                "selected_goals": ["Systems Administrator"],
                "sections": [{"section": section, "before_text": BEFORE[section]}
                             for section in SECTIONS], "request_id": request_id}

    def test_profile_router_persists_idempotent_grounded_revision_and_reopens(self):
        url = f"/profiles/{PROFILE['id']}/section-recommendations"
        first = self.client.post(url, json=self.create_payload())
        retry = self.client.post(url, json=self.create_payload())
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(retry.status_code, 201, retry.text)
        self.assertEqual(retry.json()["id"], first.json()["id"])
        recs = first.json()["recommendations"]
        self.assertTrue(any(row["fact_ids"] == ["fact-linux"] for row in recs))
        for row in recs:
            self.assertTrue(set(row["fact_ids"]).issubset({"fact-linux"}))
            self.assertEqual(row["after_text"], "\n".join(
                fact["text"] for fact in row["supporting_facts"]))
        self.assertEqual(self.client.get(url).json()["current"]["version"], 1)

        # Reopen the durable SQLite database through a fresh engine and router.
        self.engine.dispose()
        reopened = create_engine(f"sqlite:///{(Path(self.directory.name) / 'fictional.sqlite').as_posix()}")
        app = FastAPI()
        app.include_router(create_profile_section_recommendations_router(FictionalStore(reopened)))
        with TestClient(app) as client:
            read = client.get(url)
        reopened.dispose()
        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(read.json()["versions"][0]["id"], first.json()["id"])

    def test_wrong_profile_stale_revision_and_invalid_approval_do_not_append(self):
        url = f"/profiles/{PROFILE['id']}/section-recommendations"
        wrong = self.client.get("/profiles/other-profile/section-recommendations")
        self.assertEqual(wrong.status_code, 404)
        first = self.client.post(url, json=self.create_payload())
        self.assertEqual(first.status_code, 201, first.text)
        stale = self.client.post(url, json=self.create_payload(expected_version=0, request_id="stale"))
        invalid = self.client.post(url + "/decisions", json={
            "expected_version": 1, "request_id": "invalid-approval",
            "changes": [{"recommendation_id": "experience-" + __import__("hashlib").sha256(
                b"fictional-profile\0" + PROFILE_VERSION.encode() + b"\0experience\0"
                + BEFORE["experience"].encode()).hexdigest()[:24],
                "decision": "ACCEPTED", "edited_text": None}],
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(invalid.status_code, 422, invalid.text)
        read = self.client.get(url)
        self.assertEqual(read.json()["current"]["version"], 1)
        with self.engine.connect() as connection:
            count = connection.execute(select(profile_section_recommendation_revisions.c.id)).all()
        self.assertEqual(len(count), 1)


if __name__ == "__main__":
    unittest.main()
