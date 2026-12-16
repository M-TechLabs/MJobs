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
        heads = graph.get_heads()
        self.assertEqual(len(heads), 1, f"expected one Alembic head, found {heads}")
        current_head = heads[0]
        ancestors = set()
        pending = [current_head]
        while pending:
            revision_id = pending.pop()
            if revision_id is None or revision_id in ancestors:
                continue
            ancestors.add(revision_id)
            parents = graph.get_revision(revision_id).down_revision
            pending.extend((parents,) if isinstance(parents, str) else parents or ())
        self.assertIn(CONTACTS_REVISION, ancestors)
        self.assertIn(LINKEDIN_IMPORT_REVISION, ancestors)
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.database_url}):
            command.upgrade(config, CONTACTS_REVISION)
            command.upgrade(config, LINKEDIN_IMPORT_REVISION)
            command.upgrade(config, current_head)

        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        # create_app binds an empty migrated database before synthetic profiles
        # are written. The test never calls Store.migrate() or creates tables.
        self.app = create_app(
            self.store, "http://127.0.0.1:1", self.output,
            operation_mode="PERSONAL",
        )
        self.client = TestClient(self.app)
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

    def test_mounted_explicit_retry_recovers_crash_after_fact_save_without_overwriting_edit(self):
        """The mounted retry finalizes only the exact saved fact after reopen."""
        from services.career_profile import linkedin_export as importer

        owner_collection = self._collection("linkedin-owner")
        uploaded = self.client.post(
            owner_collection, content=self.raw,
            headers={"content-type": "application/zip", "x-filename": "synthetic-profile.zip"},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        imported = uploaded.json()
        claim = imported["claims"][0]
        review_path = (
            f"{owner_collection}/{imported['import']['id']}/claims/{claim['id']}/review"
        )
        base_version = self.store.profile("linkedin-owner")["version"]
        original_append = importer._append_approved_fact

        def save_then_crash(store, profile, fact):
            original_append(store, profile, fact)
            raise RuntimeError("synthetic crash after profile fact save")

        with patch.object(importer, "_append_approved_fact", save_then_crash):
            with self.assertRaisesRegex(RuntimeError, "after profile fact save"):
                self.client.post(review_path, json={
                    "decision": "APPROVE",
                    "expected_text_sha256": claim["text_sha256"],
                })

        after_crash = self.client.get(
            f"{owner_collection}/{imported['import']['id']}"
        )
        self.assertEqual(after_crash.status_code, 200, after_crash.text)
        approving = after_crash.json()["claims"][0]
        self.assertEqual(approving["state"], "APPROVING")
        self.assertEqual(approving["expected_profile_version"], base_version)
        self.assertEqual(len(self.store.profile("linkedin-owner")["facts"]), 1)

        # A later user edit creates a newer immutable fact version. Retry may
        # close the historical approval receipt, but must not rewrite this row.
        edited_profile = self.store.profile("linkedin-owner")
        edited_profile["facts"][0]["id"] = edited_profile["facts"][0]["fact_id"]
        edited_profile["facts"][0]["text"] = "Synthetic systems testing, edited later"
        current_version = self.store.save_profile(
            edited_profile, expected_version=edited_profile["version"],
            require_expected_version=True,
        )

        def durable_snapshot():
            listed = self.client.get(owner_collection)
            readback = self.client.get(f"{owner_collection}/{imported['import']['id']}")
            return (
                listed.status_code, listed.json(), readback.status_code, readback.json(),
                self.store.profile("linkedin-owner"),
            )

        before_refusal = durable_snapshot()
        refused = self.client.post(review_path, json={
            "decision": "APPROVE",
            "expected_text_sha256": approving["text_sha256"],
            "confirm_retry": True,
            "decision_token": "0" * 64,
            "expected_current_profile_version": current_version,
        })
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(refused.json()["detail"]["code"], "APPROVAL_INTENT_CONFLICT")
        self.assertEqual(durable_snapshot(), before_refusal)

        self.client.close()
        self.store.engine.dispose()
        reopened_store = Store(self.database_url)
        self.store = reopened_store
        self.addCleanup(reopened_store.engine.dispose)
        reopened_app = create_app(
            reopened_store, "http://127.0.0.1:1", self.output,
            operation_mode="PERSONAL",
        )
        with TestClient(reopened_app) as reopened_client:
            self.client = reopened_client
            readback = reopened_client.get(f"{owner_collection}/{imported['import']['id']}")
            self.assertEqual(readback.status_code, 200, readback.text)
            reopened_claim = readback.json()["claims"][0]
            self.assertEqual(reopened_claim["state"], "APPROVING")
            self.assertEqual(reopened_claim["decision_token"], approving["decision_token"])
            self.assertEqual(reopened_claim["expected_profile_version"], base_version)

            recovered = reopened_client.post(review_path, json={
                "decision": "APPROVE",
                "expected_text_sha256": reopened_claim["text_sha256"],
                "confirm_retry": True,
                "decision_token": reopened_claim["decision_token"],
                "expected_current_profile_version": current_version,
            })
            self.assertEqual(recovered.status_code, 200, recovered.text)
            receipt = recovered.json()
            expected_fact_id = identity(
                "linkedin-profile-fact", imported["import"]["id"], claim["id"],
            )
            self.assertEqual(receipt, {
                "claim_id": claim["id"], "state": "APPROVED", "fact_id": expected_fact_id,
            })

            durable = reopened_client.get(f"{owner_collection}/{imported['import']['id']}")
            self.assertEqual(durable.status_code, 200, durable.text)
            approved = durable.json()["claims"][0]
            self.assertEqual(approved["state"], "APPROVED")
            self.assertEqual(approved["fact_id"], expected_fact_id)
            self.assertEqual(approved["expected_profile_version"], base_version)
            self.assertIsNotNone(approved["reviewed_at"])
            saved_profile = reopened_store.profile("linkedin-owner")
            self.assertEqual(saved_profile["version"], current_version)
            self.assertEqual(len(saved_profile["facts"]), 1)
            self.assertEqual(saved_profile["facts"][0]["fact_id"], expected_fact_id)
            self.assertEqual(saved_profile["facts"][0]["text"],
                             "Synthetic systems testing, edited later")
            self.assertEqual(reopened_client.get(self._collection("linkedin-other")).json()["imports"], [])

    def test_pending_linkedin_claim_is_excluded_from_trusted_document_preparation(self):
        """Pending import text stays out of documents made from approved profile facts."""
        from services.documents.generate import prepare
        from services.documents.errors import PreparationError

        from tests.integration.test_spine import PROFILE

        owner_collection = self._collection("linkedin-owner")
        uploaded = self.client.post(
            owner_collection, content=self.raw,
            headers={"content-type": "application/zip", "x-filename": "synthetic-profile.zip"},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        imported = uploaded.json()
        pending = imported["claims"][0]
        self.assertEqual(pending["state"], "PENDING")
        self.assertEqual(pending["original_text"], "Synthetic systems testing")
        self.assertNotIn(
            pending["original_text"],
            "\n".join(row["text"] for row in self.store.profile("linkedin-owner")["facts"]),
        )

        captured = self.client.post("/jobs/manual", json={
            "request_id": "linkedin-pending-document-fixture",
            "title": "Synthetic Python Engineer",
            "company": "Synthetic Employer",
            "description": "Maintain Python systems with documented quality checks.",
            "application_url": "https://employer.example.test/jobs/synthetic-python",
            "profile_id": "linkedin-owner",
        })
        self.assertEqual(captured.status_code, 201, captured.text)
        job_id = captured.json()["job"]["id"]

        # With no saved approved facts, a pending import is insufficient for
        # document generation; refusal is the normal named preparation result.
        with self.assertRaises(PreparationError) as refusal:
            prepare(self.store, job_id, "linkedin-owner", self.output)
        self.assertEqual(refusal.exception.code, "DOCUMENT_NO_APPROVED_FACTS")
        self.assertEqual(self.store.count("applications"), 0)

        # Add the repository's known-good synthetic approved-fact fixture, then
        # exercise the production deterministic generator and signed read path.
        owner_profile = dict(PROFILE, id="linkedin-owner",
                             facts=[dict(PROFILE["facts"][0])])
        current = self.store.profile("linkedin-owner")
        self.store.save_profile(
            owner_profile, expected_version=current["version"],
            require_expected_version=True,
        )
        # create_app validates documents under self.output, so generation and
        # the mounted integrity-checked read must share that exact root.
        application_id = prepare(self.store, job_id, "linkedin-owner", self.output)
        documents_response = self.client.get(
            f"/profiles/linkedin-owner/applications/{application_id}/documents"
        )
        self.assertEqual(documents_response.status_code, 200, documents_response.text)
        documents = documents_response.json()["documents"]
        self.assertTrue(documents)
        approved_fact_id = self.store.profile("linkedin-owner")["facts"][0]["fact_id"]
        resume = next(row for row in documents if row["kind"] == "resume")
        self.assertEqual(resume["fact_ids"], [approved_fact_id])
        self.assertEqual([fact["fact_id"] for fact in resume["facts_used"]], [approved_fact_id])
        self.assertEqual([fact["text"] for fact in resume["facts_used"]], ["Python"])
        text_response = self.client.get(
            f"/profiles/linkedin-owner/documents/{resume['id']}/txt"
        )
        self.assertEqual(text_response.status_code, 200, text_response.text)
        generated_text = text_response.content.decode("utf-8")
        self.assertIn("Python", generated_text)
        self.assertNotIn(pending["original_text"], generated_text)

        durable_import = self.client.get(
            f"{owner_collection}/{imported['import']['id']}"
        )
        self.assertEqual(durable_import.status_code, 200, durable_import.text)
        self.assertEqual(durable_import.json()["claims"][0]["state"], "PENDING")
        self.assertEqual(
            self.store.profile("linkedin-owner")["facts"][0]["fact_id"], approved_fact_id,
        )


if __name__ == "__main__":
    unittest.main()
