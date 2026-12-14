"""Exercise LinkedIn export review through the production app and migrations."""
import hashlib
import os
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity


CONTACTS_REVISION = "20261214pc01"
LINKEDIN_IMPORT_REVISION = "20261214le01"


def synthetic_export() -> bytes:
    """Build fixed, synthetic ZIP bytes so the request digest is reproducible."""
    output = BytesIO()
    member = ZipInfo("Skills.csv", date_time=(1980, 1, 1, 0, 0, 0))
    member.compress_type = ZIP_STORED
    with ZipFile(output, "w", compression=ZIP_STORED) as archive:
        archive.writestr(member, b"Name\nSynthetic systems testing\n")
    return output.getvalue()


class LinkedInProfileImportMountTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-linkedin-import-mount-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.database_url = f"sqlite:///{(self.root / 'app.sqlite').as_posix()}"
        self.output = self.root / "private-output"

        repository = Path(__file__).resolve().parents[2]
        config = Config(str(repository / "alembic.ini"))
        config.set_main_option("script_location", str(repository / "migrations"))
        config.set_main_option("sqlalchemy.url", self.database_url.replace("%", "%%"))
        graph = ScriptDirectory.from_config(config)
        contacts = graph.get_revision(CONTACTS_REVISION)
        importer = graph.get_revision(LINKEDIN_IMPORT_REVISION)
        self.assertEqual(importer.down_revision, contacts.revision)
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.database_url}):
            command.upgrade(config, CONTACTS_REVISION)
            command.upgrade(config, LINKEDIN_IMPORT_REVISION)

        self.store = Store(self.database_url)
        # create_app binds an empty migrated database before synthetic profiles
        # are written. The test never calls Store.migrate() or creates tables.
        self.app = create_app(
            self.store, "http://127.0.0.1:1", self.output,
            operation_mode="PERSONAL",
        )
        self.client = TestClient(self.app)
        self.addCleanup(self.store.engine.dispose)
        self.addCleanup(self.client.close)
        self.store.save_profile({
            "id": "linkedin-owner", "name": "Synthetic Owner",
            "email": "owner@example.test", "facts": [], "answers": [],
        })
        self.store.save_profile({
            "id": "linkedin-other", "name": "Synthetic Other",
            "email": "other@example.test", "facts": [], "answers": [],
        })
        self.raw = synthetic_export()
        self.input_sha256 = hashlib.sha256(self.raw).hexdigest()

    @staticmethod
    def _collection(profile_id):
        return f"/profiles/{profile_id}/linkedin-exports"

    def test_create_app_mounts_migrated_import_review_and_reopen(self):
        owner_collection = self._collection("linkedin-owner")
        upload_headers = {
            "content-type": "application/zip",
            "x-filename": "synthetic-profile.zip",
        }

        uploaded = self.client.post(owner_collection, content=self.raw, headers=upload_headers)
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        first = uploaded.json()
        self.assertEqual(first["import"]["sha256"], self.input_sha256)
        self.assertEqual(first["import"]["size_bytes"], len(self.raw))
        self.assertEqual(len(first["claims"]), 1)
        pending = first["claims"][0]
        self.assertEqual(pending["state"], "PENDING")
        self.assertIsNone(pending["fact_id"])
        self.assertEqual(pending["original_text"], "Synthetic systems testing")
        self.assertEqual(
            self.store.profile("linkedin-owner")["facts"], [],
            "staged pending text must not become a trusted CareerFact",
        )
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.facts).where(
                m.facts.c.profile_id == "linkedin-owner")).all(), [])

        replay_headers = {**upload_headers, "x-filename": "renamed-same-bytes.zip"}
        replayed = self.client.post(owner_collection, content=self.raw, headers=replay_headers)
        self.assertEqual(replayed.status_code, 201, replayed.text)
        replay = replayed.json()
        self.assertEqual(replay["import"]["sha256"], self.input_sha256)
        self.assertEqual(replay["import"]["id"], first["import"]["id"])
        self.assertEqual([row["id"] for row in replay["claims"]], [pending["id"]])
        self.assertEqual(len(self.client.get(owner_collection).json()["imports"]), 1)

        foreign_collection = self._collection("linkedin-other")
        foreign_read = self.client.get(f"{foreign_collection}/{first['import']['id']}")
        self.assertEqual(foreign_read.status_code, 404, foreign_read.text)
        foreign_review = self.client.post(
            f"{foreign_collection}/{first['import']['id']}/claims/{pending['id']}/review",
            json={"decision": "APPROVE", "expected_text_sha256": pending["text_sha256"]},
        )
        self.assertEqual(foreign_review.status_code, 404, foreign_review.text)
        self.assertEqual(self.store.profile("linkedin-other")["facts"], [])

        review_path = (
            f"{owner_collection}/{first['import']['id']}/claims/{pending['id']}/review"
        )
        approved = self.client.post(review_path, json={
            "decision": "APPROVE",
            "expected_text_sha256": pending["text_sha256"],
        })
        self.assertEqual(approved.status_code, 200, approved.text)
        receipt = approved.json()
        expected_fact_id = identity(
            "linkedin-profile-fact", first["import"]["id"], pending["id"],
        )
        self.assertEqual(receipt["state"], "APPROVED")
        self.assertEqual(receipt["fact_id"], expected_fact_id)

        self.client.close()
        self.store.engine.dispose()
        reopened_store = Store(self.database_url)
        try:
            reopened_app = create_app(
                reopened_store, "http://127.0.0.1:1", self.output,
                operation_mode="PERSONAL",
            )
            with TestClient(reopened_app) as reopened_client:
                readback = reopened_client.get(
                    f"{owner_collection}/{first['import']['id']}"
                )
                self.assertEqual(readback.status_code, 200, readback.text)
                durable_claim = readback.json()["claims"][0]
                self.assertEqual(durable_claim["state"], "APPROVED")
                self.assertEqual(durable_claim["fact_id"], receipt["fact_id"])
                self.assertEqual(durable_claim["original_text"], "Synthetic systems testing")
            saved = reopened_store.profile("linkedin-owner")["facts"]
            self.assertEqual(len(saved), 1)
            fact = saved[0]
            self.assertEqual(fact["fact_id"], receipt["fact_id"])
            self.assertEqual(fact["text"], "Synthetic systems testing")
            self.assertEqual(fact["kind"], "skill")
            self.assertTrue(fact["verified"])
            self.assertTrue(fact["user_approved"])
            self.assertIn("SHA-256 " + self.input_sha256, fact["source"])
        finally:
            reopened_store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
