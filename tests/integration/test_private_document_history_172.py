"""Synthetic answer-export history reads stay bounded and private."""
import hashlib
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from sqlalchemy import insert

from packages.persistence import models as m
from packages.persistence.store import Store
from services.documents import history
from services.documents import private_storage
from services.documents.private_storage import (
    PrivateStorageError,
    read_private_file_bytes,
)
from tests.integration.private_storage_fixture import PrivateTemporaryDirectory


@unittest.skipUnless(os.name == "nt", "Windows native private-storage admission required")
class PrivateDocumentHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = PrivateTemporaryDirectory(prefix="mjobs-private-history-172-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'workspace.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile({
            "id": "fixture-profile", "name": "Synthetic Reviewer",
            "email": "reviewer@example.invalid", "answers": [], "facts": [],
            "preferences": {"avoid_terms": ["synthetic-block"]},
        })
        self.profile_version = self.store.profile("fixture-profile")["version"]
        self.application_id = "fixture-application"
        self.content = b"Question: Synthetic question\nAnswer: Safe synthetic response.\n"
        self.document_id = "fixture-answer-export"
        self.relative = "answers/1/fixture.txt"
        self.path = self.root / self.application_id / self.relative
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(self.content)
        with self.store.engine.begin() as connection:
            connection.execute(insert(m.companies), {
                "id": "fixture-company", "name": "Synthetic Company", "domain": "example.invalid",
            })
            connection.execute(insert(m.jobs), {
                "id": "fixture-job", "company_id": "fixture-company",
                "requisition": "fixture-requisition", "title": "Synthetic role",
                "description": "Synthetic description", "skills": [], "location": "Remote",
                "remote_type": "REMOTE",
            })
            connection.execute(insert(m.routes), {
                "id": "fixture-route", "job_id": "fixture-job", "company_id": "fixture-company",
                "provider": "MANUAL", "tenant": "fixture", "requisition": "fixture-requisition",
                "url": "https://example.invalid/apply",
            })
            connection.execute(insert(m.applications), {
                "id": self.application_id, "job_id": "fixture-job", "route_id": "fixture-route",
                "profile_id": "fixture-profile", "profile_version": self.profile_version,
                "state": "PREPARED", "target": "MANUAL", "fact_ids": [], "trace": {},
                "created_at": "2026-12-13T00:00:00+00:00",
            })
            connection.execute(insert(m.documents), {
                "id": self.document_id, "application_id": self.application_id,
                "kind": "application-answer-export", "version": 1,
                "profile_version": self.profile_version,
                "files": {"txt": self.relative}, "fact_ids": [],
                "sha256": {"txt": hashlib.sha256(self.content).hexdigest()},
                "template": "reviewed-application-answers-v1",
                "created_at": "2026-12-13T00:00:00+00:00",
                "generation_model": "manual-reviewed-answers-v1",
                "generation_context": {},
            })

    def history_row(self):
        rows = history.application_documents(self.store, self.application_id, self.root)
        self.assertEqual([row["id"] for row in rows], [self.document_id])
        return rows[0]

    def test_answer_history_uses_digest_verified_private_snapshot(self):
        with (patch.object(Path, "read_bytes", side_effect=AssertionError("path read bypassed")),
              patch.object(Path, "is_file", side_effect=AssertionError("path stat bypassed"))):
            row = self.history_row()
        self.assertIsNone(row["avoid_list_error"])

    def test_answer_history_keeps_row_and_sets_refusal_after_private_read_denial(self):
        with patch.object(history, "read_private_file_bytes",
                          side_effect=PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")):
            row = self.history_row()
        self.assertEqual(row["avoid_list_error"], history.ANSWER_EXPORT_STORAGE_REFUSAL)
        self.assertNotIn(b"Safe synthetic response", repr(row).encode("utf-8"))

    def test_answer_history_preserves_avoid_list_block_on_valid_snapshot(self):
        blocked = b"Question: Synthetic question\nAnswer: synthetic-block\n"
        self.path.write_bytes(blocked)
        with self.store.engine.begin() as connection:
            connection.execute(m.documents.update().where(
                m.documents.c.id == self.document_id).values(
                    sha256={"txt": hashlib.sha256(blocked).hexdigest()}))
        row = self.history_row()
        self.assertEqual(
            row["avoid_list_error"],
            'Configured avoid term "synthetic-block" blocks generated application answer content',
        )

    def test_reader_rejects_oversized_and_digest_mismatched_snapshots(self):
        digest = hashlib.sha256(self.content).hexdigest()
        with self.assertRaisesRegex(PrivateStorageError, "DOCUMENT_STORAGE_NOT_PRIVATE"):
            read_private_file_bytes(self.path, expected_root=self.root,
                                    max_bytes=len(self.content) - 1, expected_sha256=digest)
        with self.assertRaisesRegex(PrivateStorageError, "DOCUMENT_STORAGE_NOT_PRIVATE"):
            read_private_file_bytes(self.path, expected_root=self.root,
                                    max_bytes=len(self.content), expected_sha256="0" * 64)

    @unittest.skipUnless(os.name == "nt", "Windows native ACL admission required")
    def test_windows_acl_oracle_refuses_before_file_read(self):
        with patch.object(private_storage, "_check_acl",
                          side_effect=PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")):
            with self.assertRaisesRegex(PrivateStorageError, "DOCUMENT_STORAGE_NOT_PRIVATE"):
                read_private_file_bytes(
                    self.path, expected_root=self.root,
                    max_bytes=len(self.content),
                    expected_sha256=hashlib.sha256(self.content).hexdigest(),
                )


if __name__ == "__main__":
    unittest.main()
