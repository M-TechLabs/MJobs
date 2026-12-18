"""Fictional SQLite persistence and profile-router proof for #455."""
from pathlib import Path
from copy import deepcopy
from datetime import datetime, timezone
import os
import tempfile
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text

from apps.api.main import create_app
from apps.api.profile_section_recommendations import create_profile_section_recommendations_router
from packages.persistence.models import profiles
from packages.persistence.profile_section_recommendations import profile_section_recommendation_revisions
from packages.persistence.store import Store
from services.career_profile.section_recommendations import SECTIONS
from tests.integration.test_spine import PROFILE as SPINE_PROFILE


ROOT = Path(__file__).resolve().parents[2]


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

    def test_normal_app_mounts_scoped_durable_decisions_and_typed_stale_refusals(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-section-recs-app-") as directory:
            root = Path(directory)
            url = f"sqlite:///{(root / 'fictional.sqlite').as_posix()}"
            store = Store(url)
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            profile = deepcopy(SPINE_PROFILE)
            profile.update(id="fictional-profile", name="Fictional Candidate",
                           email="fictional@example.test")
            profile["preferences"] = {"desired_roles": ["Systems Administrator"],
                                       "career_goals": ""}
            profile["facts"].append({
                "id": "unapproved-experience", "kind": "experience",
                "text": "Led a fictional systems migration.",
                "source": "fictional-pending-record", "verified": False,
                "user_approved": False, "confidence": 99,
            })
            saved_profile_version = store.save_profile(profile)
            store.save_profile(deepcopy(SPINE_PROFILE))
            app = create_app(store, "http://127.0.0.1:1", root,
                             operation_mode="PERSONAL")
            url_path = "/profiles/fictional-profile/section-recommendations"
            other_path = "/profiles/fixture/section-recommendations"
            try:
                with TestClient(app) as client:
                    initial = client.get(url_path)
                    other = client.get(other_path)
                    self.assertEqual(initial.status_code, 200, initial.text)
                    self.assertEqual(initial.json(), {
                        "profile_id": "fictional-profile", "current": None, "versions": [],
                    })
                    self.assertEqual(other.status_code, 200, other.text)
                    self.assertEqual(other.json()["versions"], [])

                    payload = {
                        "expected_version": 0,
                        "expected_profile_version": saved_profile_version,
                        "selected_goals": ["Systems Administrator"],
                        "sections": [{"section": section, "before_text": BEFORE[section]}
                                     for section in SECTIONS],
                        "request_id": "normal-create-1",
                    }
                    created = client.post(url_path, json=payload)
                    self.assertEqual(created.status_code, 201, created.text)
                    first = created.json()
                    self.assertEqual(first["profile_id"], "fictional-profile")
                    self.assertEqual(first["profile_version"], saved_profile_version)
                    by_section = {row["section"]: row for row in first["recommendations"]}
                    self.assertEqual(by_section["skills"]["fact_ids"], ["python", "sql"])
                    self.assertNotIn("unapproved-experience", {
                        fact_id for row in first["recommendations"] for fact_id in row["fact_ids"]
                    })
                    self.assertEqual(by_section["experience"]["fact_ids"], [])
                    self.assertIn("NO_APPROVED_FACTS_FOR_SECTION",
                                  by_section["experience"]["missing_evidence"])
                    self.assertEqual(store.profile("fictional-profile")["version"],
                                     saved_profile_version)

                    skill_id = by_section["skills"]["recommendation_id"]
                    experience_id = by_section["experience"]["recommendation_id"]
                    decisions = client.post(url_path + "/decisions", json={
                        "expected_version": 1, "request_id": "normal-decisions-1",
                        "changes": [
                            {"recommendation_id": skill_id, "decision": "ACCEPTED",
                             "edited_text": None},
                            {"recommendation_id": experience_id, "decision": "EDITED",
                             "edited_text": "My fictional, user-authored wording."},
                        ],
                    })
                    self.assertEqual(decisions.status_code, 201, decisions.text)
                    self.assertEqual(decisions.json()["decisions"][skill_id]["decision"], "ACCEPTED")
                    self.assertEqual(decisions.json()["decisions"][experience_id], {
                        "decision": "EDITED",
                        "edited_text": "My fictional, user-authored wording.",
                        "edited_text_validation": "USER_AUTHORED_UNVALIDATED",
                    })
                    self.assertEqual(store.profile("fictional-profile")["version"],
                                     saved_profile_version)
                    stale_revision = client.post(url_path + "/decisions", json={
                        "expected_version": 1, "request_id": "stale-revision",
                        "changes": [{"recommendation_id": skill_id, "decision": "REJECTED",
                                     "edited_text": None}],
                    })
                    self.assertEqual(stale_revision.status_code, 409)
                    self.assertEqual(stale_revision.json(), {"detail": {"code": "STALE_REVISION"}})
            finally:
                store.engine.dispose()

            # A fresh Store and app prove that decisions are durable and profile-scoped.
            reopened = Store(url)
            reopened.migrate()
            current_profile = reopened.profile("fictional-profile")
            current_profile["name"] = "Fictional Candidate Updated"
            reopened.save_profile(current_profile, expected_version=current_profile["version"])
            app = create_app(reopened, "http://127.0.0.1:1", root,
                             operation_mode="PERSONAL")
            try:
                with TestClient(app) as client:
                    read = client.get(url_path)
                    self.assertEqual(read.status_code, 200, read.text)
                    self.assertEqual([row["version"] for row in read.json()["versions"]], [1, 2])
                    durable = read.json()["current"]
                    self.assertEqual(durable["decisions"][skill_id]["decision"], "ACCEPTED")
                    self.assertEqual(durable["decisions"][experience_id]["edited_text_validation"],
                                     "USER_AUTHORED_UNVALIDATED")
                    stale_profile = client.post(url_path + "/decisions", json={
                        "expected_version": 2, "request_id": "stale-profile",
                        "changes": [{"recommendation_id": skill_id, "decision": "REJECTED",
                                     "edited_text": None}],
                    })
                    self.assertEqual(stale_profile.status_code, 409, stale_profile.text)
                    self.assertEqual(stale_profile.json(), {"detail": {"code": "STALE_PROFILE"}})
            finally:
                reopened.engine.dispose()

    def test_alembic_upgrade_preserves_old_profile_and_downgrade_refuses_history_loss(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-section-recs-migration-") as directory:
            url = f"sqlite:///{(Path(directory) / 'migration.sqlite').as_posix()}"
            config = Config(str(ROOT / "alembic.ini"))
            config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
            with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                command.upgrade(config, "20261216cc01")
                engine = create_engine(url)
                with engine.begin() as connection:
                    connection.execute(text(
                        "INSERT INTO career_profiles(id,name,email,version) "
                        "VALUES (:id,:name,:email,:version)"
                    ), {"id": "old-fictional-profile", "name": "Before Upgrade",
                        "email": "old@example.test", "version": "old-profile-version"})

                command.upgrade(config, "head")
                script = ScriptDirectory.from_config(config)
                heads = script.get_heads()
                # Later migrations may extend the chain; this one must stay on it, below a single head.
                self.assertEqual(len(heads), 1)
                self.assertIn("20261216sr01", {
                    revision.revision for revision in script.iterate_revisions(heads[0], "20261216cc01")
                })
                self.assertTrue(inspect(engine).has_table("profile_section_recommendation_revisions"))
                with engine.connect() as connection:
                    old_profile = connection.execute(text(
                        "SELECT id,name,email,version FROM career_profiles "
                        "WHERE id='old-fictional-profile'"
                    )).mappings().one()
                self.assertEqual(dict(old_profile), {
                    "id": "old-fictional-profile", "name": "Before Upgrade",
                    "email": "old@example.test", "version": "old-profile-version",
                })

                with engine.begin() as connection:
                    connection.execute(profile_section_recommendation_revisions.insert().values(
                        id="synthetic-revision", profile_id="old-fictional-profile", version=1,
                        profile_version="old-profile-version", goal_snapshot=["Fictional goal"],
                        recommendations=[], decisions={}, request_id="synthetic-request",
                        payload_fingerprint="a" * 64,
                        created_at=datetime.now(timezone.utc),
                    ))
                with self.assertRaisesRegex(RuntimeError, "Refusing to discard"):
                    command.downgrade(config, "20261216cc01")
                self.assertTrue(inspect(engine).has_table("profile_section_recommendation_revisions"))
                with engine.begin() as connection:
                    connection.execute(profile_section_recommendation_revisions.delete().where(
                        profile_section_recommendation_revisions.c.id == "synthetic-revision"))
                command.downgrade(config, "20261216cc01")
                self.assertFalse(inspect(engine).has_table("profile_section_recommendation_revisions"))
                with engine.connect() as connection:
                    self.assertEqual(connection.execute(text(
                        "SELECT name FROM career_profiles WHERE id='old-fictional-profile'"
                    )).scalar_one(), "Before Upgrade")
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
