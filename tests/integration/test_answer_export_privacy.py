"""Application answers stay private through creation, crashes and recovery."""
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery.pipeline import discover
from services.documents import answers
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.private_storage_fixture import PrivateTemporaryDirectory


QUESTION = "What should the synthetic reviewer know?"
ANSWER = "Synthetic private application answer."
CONTENT = f"Question: {QUESTION}\nAnswer: {ANSWER}\n".encode("utf-8")


class AnswerExportPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.directory = PrivateTemporaryDirectory(prefix="mjobs-answer-privacy-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.url = f"sqlite:///{(self.root / 'workspace.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(PROFILE)
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        self.application_id = prepare(
            self.store, self.store.jobs()[0]["id"], "fixture", self.root)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root),
            raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        self.endpoint = f"/profiles/fixture/applications/{self.application_id}/answers/export"
        self.payload = {"profile_id": "fixture", "items": [{
            "question": QUESTION, "text": ANSWER, "reviewed": True,
        }]}
        document_id = identity(self.application_id, "application-answer-export", 1)
        digest = hashlib.sha256(CONTENT).hexdigest()
        self.path = (self.root / self.application_id / "answers" / "1"
                     / f"{document_id}-{digest}.txt")

    def export(self):
        return self.client.post(self.endpoint, json=self.payload)

    @unittest.skipUnless(os.name == "nt", "Windows ACL admission required")
    def test_windows_directory_acl_refusal_precedes_answer_staging(self):
        from services.documents.private_storage import PrivateStorageError

        with patch.object(answers, "create_private_directory",
                          side_effect=PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")):
            with self.assertRaisesRegex(ValueError, "ANSWER_EXPORT_STORAGE_UNAVAILABLE"):
                answers.export_answers(self.store, self.application_id, self.root,
                                       [SimpleNamespace(question=QUESTION, text=ANSWER,
                                                        answer_id=None)])
        self.assertEqual(self.rows(), [])
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.path.parent.glob(".*.tmp")), [])

    @unittest.skipUnless(os.name == "nt", "Windows ACL admission required")
    def test_windows_file_acl_refusal_precedes_answer_bytes_and_metadata(self):
        from services.documents.private_storage import PrivateStorageError

        with patch.object(answers, "require_private_file_descriptor",
                          side_effect=PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")):
            with self.assertRaisesRegex(ValueError, "ANSWER_EXPORT_STORAGE_UNAVAILABLE"):
                answers.export_answers(self.store, self.application_id, self.root,
                                       [SimpleNamespace(question=QUESTION, text=ANSWER,
                                                        answer_id=None)])
        self.assertEqual(self.rows(), [])
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.path.parent.glob(".*.tmp")), [])

    @unittest.skipUnless(os.name == "nt", "Windows ACL admission required")
    def test_prepare_creates_private_app_root_before_reviewed_export_under_broad_parent(self):
        from services.documents.private_storage import require_private_directory

        temporary = PrivateTemporaryDirectory(
            prefix="mjobs-answer-broad-parent-", broad_users_read=True)
        client = None
        try:
            profile_id = "fixture-broad-parent"
            self.store.save_profile(dict(
                PROFILE, id=profile_id, name="Private fixture",
                email="private-fixture@example.invalid"))
            application_id = prepare(
                self.store, self.store.jobs()[0]["id"], profile_id,
                Path(temporary.name))
            application_root = Path(temporary.name) / application_id
            require_private_directory(application_root)

            client = TestClient(create_app(
                self.store, "http://127.0.0.1:1", temporary.name),
                raise_server_exceptions=False)
            response = client.post(
                f"/profiles/{profile_id}/applications/{application_id}/answers/export",
                json={"profile_id": profile_id, "items": [{
                    "question": QUESTION, "text": ANSWER, "reviewed": True,
                }]},
            )
            self.assertEqual(response.status_code, 201, response.text)
            require_private_directory(application_root / "answers")
            require_private_directory(application_root / "answers" / "1")
        finally:
            if client is not None:
                client.close()
            temporary.cleanup()

    def rows(self):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == "application-answer-export")).mappings().all()

    def seed_interrupted_file(self, content=CONTENT):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(content)
        if os.name == "posix":
            self.path.chmod(0o666)

    @unittest.skipUnless(os.name == "posix", "POSIX permission semantics required")
    def test_temporary_and_published_bytes_are_private_under_permissive_umask(self):
        observed = []
        original_fsync = os.fsync

        def observe(descriptor):
            observed.append(stat.S_IMODE(os.fstat(descriptor).st_mode))
            return original_fsync(descriptor)

        previous_umask = os.umask(0)
        try:
            with patch.object(answers.os, "fsync", side_effect=observe):
                response = self.export()
        finally:
            os.umask(previous_umask)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertTrue(observed, "The actual export must fsync before publication")
        self.assertEqual(set(observed), {0o600})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(self.path.read_bytes(), CONTENT)
        self.assertEqual(len(self.rows()), 1)

    @unittest.skipUnless(os.name == "posix", "POSIX permission semantics required")
    def test_process_death_leaves_private_bytes_and_retry_remains_safe(self):
        script = """
import os, sys
from types import SimpleNamespace
from unittest.mock import patch
from packages.persistence.store import Store
from services.documents import answers
store = Store(sys.argv[1])
original = os.fsync
def crash(descriptor):
    original(descriptor)
    os._exit(73)
os.umask(0)
with patch.object(answers.os, "fsync", side_effect=crash):
    answers.export_answers(store, sys.argv[2], sys.argv[3], [
        SimpleNamespace(question=sys.argv[4], text=sys.argv[5], answer_id=None)])
"""
        result = subprocess.run(
            [sys.executable, "-c", script, self.url, self.application_id,
             str(self.root), QUESTION, ANSWER],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 73, result.stderr.decode("utf-8", "replace"))
        temporary = list(self.path.parent.glob(".*.tmp"))
        self.assertEqual(len(temporary), 1)
        self.assertEqual(temporary[0].read_bytes(), CONTENT)
        self.assertEqual(stat.S_IMODE(temporary[0].stat().st_mode), 0o600)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.rows(), [])
        response = self.export()
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(self.path.read_bytes(), CONTENT)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(temporary[0].read_bytes(), CONTENT)
        self.assertEqual(len(self.rows()), 1)

    @unittest.skipUnless(os.name == "posix", "POSIX permission semantics required")
    def test_recovery_restricts_matching_bytes_before_recording_document(self):
        self.seed_interrupted_file()
        before_inode = self.path.stat().st_ino
        observed = []
        original_upsert = answers.upsert

        def observe(*args, **kwargs):
            observed.append(stat.S_IMODE(self.path.stat().st_mode))
            return original_upsert(*args, **kwargs)

        with patch.object(answers, "upsert", side_effect=observe):
            response = self.export()
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(observed, [0o600])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(self.path.stat().st_ino, before_inode)
        self.assertEqual(self.path.read_bytes(), CONTENT)

    @unittest.skipUnless(os.name == "posix", "POSIX permission semantics required")
    def test_permission_failure_does_not_commit_an_export(self):
        self.seed_interrupted_file()
        with patch.object(answers.os, "fchmod", side_effect=PermissionError(
                "synthetic-private-storage-location")):
            response = self.export()
        self.assertEqual(response.status_code, 422, response.text)
        self.assertNotIn("synthetic-private-storage-location", response.text)
        self.assertEqual(response.json()["detail"], "ANSWER_EXPORT_STORAGE_UNAVAILABLE")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.path.read_bytes(), CONTENT)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o666)

    @unittest.skipUnless(os.name == "posix", "POSIX permission semantics required")
    def test_recovery_sync_failure_does_not_record_unconfirmed_permissions(self):
        self.seed_interrupted_file()
        with patch.object(answers.os, "fsync", side_effect=OSError(
                "synthetic-private-storage-location")):
            response = self.export()
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"], "ANSWER_EXPORT_STORAGE_UNAVAILABLE")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.path.read_bytes(), CONTENT)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_corrupt_recovery_file_is_not_reused_or_changed(self):
        self.seed_interrupted_file(b"synthetic conflicting bytes")
        before_mode = stat.S_IMODE(self.path.stat().st_mode)
        response = self.export()
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.path.read_bytes(), b"synthetic conflicting bytes")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), before_mode)

    @unittest.skipUnless(os.name == "posix", "POSIX hard-link semantics required")
    def test_hardlinked_recovery_file_cannot_change_an_unrelated_file(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        unrelated = self.root / "unrelated-synthetic-answer.txt"
        unrelated.write_bytes(CONTENT)
        unrelated.chmod(0o666)
        os.link(unrelated, self.path)
        response = self.export()
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"], "ANSWER_EXPORT_PATH_INVALID")
        self.assertEqual(self.rows(), [])
        self.assertEqual(unrelated.read_bytes(), CONTENT)
        self.assertEqual(stat.S_IMODE(unrelated.stat().st_mode), 0o666)
        self.assertEqual(unrelated.stat().st_nlink, 2)

    def test_failed_flush_removes_temporary_without_publishing_or_committing(self):
        with patch.object(answers.os, "fsync", side_effect=OSError(
                "synthetic-private-storage-location")):
            response = self.export()
        self.assertEqual(response.status_code, 422, response.text)
        self.assertNotIn("synthetic-private-storage-location", response.text)
        self.assertEqual(response.json()["detail"], "ANSWER_EXPORT_STORAGE_UNAVAILABLE")
        self.assertEqual(self.rows(), [])
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.path.parent.glob(".*.tmp")), [])

    def test_failed_flush_and_cleanup_keep_fixed_error_and_private_orphan(self):
        with patch.object(answers.os, "fsync", side_effect=OSError(
                "synthetic-private-storage-location")), \
                patch.object(Path, "unlink", side_effect=PermissionError(
                    "synthetic-private-cleanup-location")):
            response = self.export()
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"], "ANSWER_EXPORT_STORAGE_UNAVAILABLE")
        self.assertNotIn("synthetic-private", response.text)
        self.assertEqual(self.rows(), [])
        self.assertFalse(self.path.exists())
        temporary = list(self.path.parent.glob(".*.tmp"))
        self.assertEqual(len(temporary), 1)
        self.assertEqual(temporary[0].read_bytes(), CONTENT)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(temporary[0].stat().st_mode), 0o600)

    def test_directory_permission_failures_are_sanitized_without_metadata(self):
        original_mkdir = Path.mkdir
        original_create_private_directory = answers.create_private_directory
        from services.documents.private_storage import PrivateStorageCreationError
        for refused in (self.root / self.application_id,
                        self.root / self.application_id / "answers", self.path.parent):
            with self.subTest(directory=refused.name):
                def unavailable(path, *args, **kwargs):
                    if path == refused:
                        if os.name == "nt":
                            raise PrivateStorageCreationError(
                                "synthetic-private-directory-location")
                        raise PermissionError("synthetic-private-directory-location")
                    if os.name == "nt":
                        return original_create_private_directory(path, *args, **kwargs)
                    return original_mkdir(path, *args, **kwargs)

                if os.name == "nt":
                    with patch.object(answers, "create_private_directory", new=unavailable):
                        response = self.export()
                else:
                    with patch.object(Path, "mkdir", new=unavailable):
                        response = self.export()
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json()["detail"], "ANSWER_EXPORT_STORAGE_UNAVAILABLE")
                self.assertNotIn("synthetic-private", response.text)
                self.assertEqual(self.rows(), [])
                self.assertFalse(self.path.exists())

    def test_reopened_download_preserves_scope_hash_and_cache_policy(self):
        response = self.export()
        self.assertEqual(response.status_code, 201, response.text)
        document = self.rows()[0]
        self.assertEqual(document["sha256"]["txt"], hashlib.sha256(CONTENT).hexdigest())
        self.store.save_profile(dict(PROFILE, id="other", name="Other fixture",
                                     email="other@example.test"))
        self.client.close()
        self.store.engine.dispose()
        reopened = Store(self.url)
        self.addCleanup(reopened.engine.dispose)
        with TestClient(create_app(reopened, "http://127.0.0.1:1", self.root)) as client:
            download = f"/profiles/fixture/documents/{document['id']}/txt"
            owned = client.get(download)
            self.assertEqual(owned.status_code, 200, owned.text)
            self.assertEqual(owned.content, CONTENT)
            self.assertEqual(owned.headers.get("cache-control"), "no-store")
            self.assertEqual(owned.headers.get("content-type"), "text/plain; charset=utf-8")
            self.assertEqual(owned.headers.get("content-disposition"),
                             'attachment; filename="application-answer-export-v1.txt"')
            ranged = client.get(download, headers={"Range": "bytes=0-0"})
            self.assertEqual(ranged.status_code, 200)
            self.assertEqual(ranged.content, CONTENT)
            self.assertEqual(ranged.headers.get("content-length"), str(len(CONTENT)))
            self.assertIsNone(ranged.headers.get("accept-ranges"))
            denied = client.get(download.replace("/profiles/fixture/", "/profiles/other/"))
            self.assertEqual(denied.status_code, 404)
            self.assertNotIn(ANSWER, denied.text)

    @unittest.skipUnless(os.name == "nt", "Windows ACL admission required")
    def test_windows_answer_download_refuses_before_path_read_and_redacts_details(self):
        from services.documents.private_storage import PrivateStorageError

        exported = self.export()
        self.assertEqual(exported.status_code, 201, exported.text)
        document = self.rows()[0]
        endpoint = f"/profiles/fixture/documents/{document['id']}/txt"
        with patch("services.documents.private_storage.read_private_file_bytes",
                   side_effect=PrivateStorageError("SYNTHETIC_PRIVATE_ACL_PATH")) as reader:
            with patch.object(Path, "read_bytes",
                              side_effect=AssertionError("path read bypassed")):
                response = self.client.get(endpoint)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"],
                         "Document unavailable or path invalid; regenerate for review")
        self.assertNotIn(ANSWER, response.text)
        self.assertNotIn(str(self.root), response.text)
        self.assertNotIn("SYNTHETIC_PRIVATE_ACL_PATH", response.text)
        reader.assert_called_once()
