"""Crash recovery coverage for immutable generated document revisions."""
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.artifacts import (
    list_quarantined,
    purge_expired_quarantine,
    quarantine_artifact,
    restore_quarantined,
    scan_artifacts,
)
from services.documents.generate import prepare
from services.documents.history import application_documents
from services.documents.uploads import save_resume
from tests.integration.test_spine import PROFILE
from fixtures.mock_server import fixture_server
from tests.integration.verified_company_fixture import verify_discovered_jobs


class GeneratedDocumentCrashTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-artifact-crash-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'trial.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def test_crash_during_revision_write_preserves_previous_revision_and_hides_partial_next(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
            job = self.store.jobs()[0]
            application_id = prepare(self.store, job["id"], "fixture", self.root)
            previous = application_documents(self.store, application_id)
            previous_history = copy.deepcopy(previous)
            previous_bytes = {
                relative: (self.root / application_id / relative).read_bytes()
                for document in previous for relative in document["files"].values()
            }
            profile_version = self.store.application(application_id)["profile_version"]
            next_revision = self.root / application_id / profile_version / "2"
            script = r"""
import os
from pathlib import Path
import docx.document
from packages.persistence.store import Store
from services.documents.generate import prepare

def interrupt(self, path, *args, **kwargs):
    Path(path).write_bytes(b"partial docx after abrupt worker exit")
    os._exit(73)

docx.document.Document.save = interrupt
store = Store(os.environ["MJOBS_TEST_DATABASE_URL"])
prepare(store, os.environ["MJOBS_TEST_JOB_ID"], "fixture",
        os.environ["MJOBS_TEST_OUTPUT_DIR"], cover_letter_length="concise")
"""
            env = dict(os.environ)
            env.update({
                "MJOBS_TEST_DATABASE_URL": str(self.store.engine.url),
                "MJOBS_TEST_JOB_ID": job["id"],
                "MJOBS_TEST_OUTPUT_DIR": str(self.root),
            })
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=Path(__file__).resolve().parents[2], env=env,
                capture_output=True, timeout=20, check=False,
            )

            self.assertEqual(result.returncode, 73, result.stderr.decode("utf-8", "replace"))
            for relative, payload in previous_bytes.items():
                self.assertEqual((self.root / application_id / relative).read_bytes(), payload)
            self.assertFalse(next_revision.exists(), "partial revision became visible at its final path")
            self.assertEqual(application_documents(self.store, application_id), previous_history)

    def _old_orphan(self, name: str, *, now: datetime) -> Path:
        revision = self.root / f"orphan-{name}" / "profile-v1" / "9"
        revision.mkdir(parents=True)
        (revision / "resume.txt").write_bytes(f"synthetic orphan {name}".encode())
        old = now - timedelta(days=3)
        timestamp = old.timestamp()
        os.utime(revision / "resume.txt", (timestamp, timestamp))
        os.utime(revision, (timestamp, timestamp))
        return revision

    def _old_reviewed_orphan(self, application_id: str, document_id: str, *,
                             now: datetime, unknown_file: bool = False) -> Path:
        profile_version = "f" * 64
        relative = f"{profile_version}/reviewed-{document_id}"
        revision = self.root / application_id / relative
        revision.mkdir(parents=True)
        payloads = {
            "docx": b"synthetic reviewed docx",
            "pdf": b"%PDF- synthetic reviewed pdf",
            "txt": b"synthetic reviewed text\n",
        }
        files = {}
        digests = {}
        for extension, payload in payloads.items():
            name = f"cover-letter.{extension}"
            (revision / name).write_bytes(payload)
            files[extension] = f"{relative}/{name}"
            digests[extension] = hashlib.sha256(payload).hexdigest()
        marker = {
            "schema_version": 1,
            "document_id": document_id,
            "application_id": application_id,
            "version": 2,
            "profile_version": profile_version,
            "preview_sha256": "b" * 64,
            "request_id": "synthetic-review",
            "files": files,
            "sha256": digests,
        }
        (revision / ".reviewed-cover-letter.json").write_text(
            json.dumps(marker, sort_keys=True), encoding="utf-8",
        )
        if unknown_file:
            (revision / "operator-note.md").write_text(
                "unknown content must remain protected", encoding="utf-8",
            )
        old = now - timedelta(days=3)
        for path in [*revision.iterdir(), revision]:
            os.utime(path, (old.timestamp(), old.timestamp()))
        return revision

    def test_scan_protects_referenced_uploads_and_unknown_or_debug_files(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
            job = self.store.jobs()[0]
            application_id = prepare(self.store, job["id"], "fixture", self.root)
            save_resume(self.store, self.root, "fixture", "original.txt", "text/plain", b"private synthetic resume")
            (self.root / "debug").mkdir()
            (self.root / "debug" / "capture.html").write_text("synthetic debug", encoding="utf-8")
            (self.root / "operator-note.txt").write_text("preserve unknown local file", encoding="utf-8")
            mixed_revision = self._old_orphan("mixed", now=datetime.now(timezone.utc))
            (mixed_revision / "operator-note.md").write_text(
                "preserve unknown file beside generated output", encoding="utf-8")
            old = datetime.now(timezone.utc) - timedelta(days=3)
            staging = self.root / "stale" / "profile-v2" / ".2.staging-crashed"
            staging.mkdir(parents=True)
            staged_temp = staging / ".resume.docx.worker.tmp"
            staged_temp.write_bytes(b"partial staged document")
            temp_file = self.root / "stale" / "profile-v3" / "7" / ".cover-letter.pdf.worker.tmp"
            temp_file.parent.mkdir(parents=True)
            temp_file.write_bytes(b"partial generated file")
            for path in (staged_temp, staging, temp_file.parent, temp_file):
                os.utime(path, (old.timestamp(), old.timestamp()))
            now = datetime.now(timezone.utc)

            inventory = scan_artifacts(self.store, self.root, now=now)
            by_path = {item["path"]: item for item in inventory}
            documents = application_documents(self.store, application_id)
            for document in documents:
                for relative in document["files"].values():
                    path = f"{application_id}/{relative}"
                    self.assertEqual(by_path[path]["classification"], "REFERENCED_ARTIFACT")
                    self.assertFalse(by_path[path]["eligible"])
            upload = next(row for row in inventory if row["path"].startswith("uploads/")
                          and row["path"].endswith(".txt"))
            self.assertEqual(upload["classification"], "REFERENCED_ARTIFACT")
            self.assertFalse(upload["eligible"])
            self.assertEqual(by_path["debug/capture.html"]["classification"], "DEBUG_ARTIFACT_PROTECTED")
            self.assertFalse(by_path["debug/capture.html"]["eligible"])
            self.assertEqual(by_path["operator-note.txt"]["classification"], "UNCLASSIFIED_PROTECTED")
            self.assertFalse(by_path["operator-note.txt"]["eligible"])
            mixed_entry = by_path[mixed_revision.relative_to(self.root).as_posix()]
            self.assertEqual(mixed_entry["classification"], "UNCLASSIFIED_PROTECTED")
            self.assertFalse(mixed_entry["eligible"])
            staging_entry = by_path[staging.relative_to(self.root).as_posix()]
            self.assertEqual(staging_entry["classification"], "FAILED_GENERATION_STAGING")
            self.assertTrue(staging_entry["eligible"])
            temp_entry = by_path[temp_file.relative_to(self.root).as_posix()]
            self.assertEqual(temp_entry["classification"], "INCOMPLETE_TEMPORARY_FILE")
            self.assertTrue(temp_entry["eligible"])

    def test_unmanaged_nested_files_cannot_be_quarantined_as_generated_artifacts(self):
        now = datetime.now(timezone.utc)
        old = (now - timedelta(days=3)).timestamp()
        relatives = (
            "unknown/project/reports/notes.txt",
            "unknown/project/reports/manual.pdf",
            "unknown/project/reports/template.docx",
            "unknown/project/reports/.notes.worker.tmp",
            "unknown/project/7/nested/notes.txt",
            "unknown/project/7/nested/.notes.worker.tmp",
        )
        original_bytes = b"synthetic operator content outside a managed artifact path"
        for relative in relatives:
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(original_bytes)
            os.utime(path, (old, old))

        inventory = {item["path"]: item for item in scan_artifacts(
            self.store, self.root, now=now,
        )}
        for relative in relatives:
            with self.subTest(path=relative):
                entry = inventory[relative]
                self.assertEqual(entry["classification"], "UNCLASSIFIED_PROTECTED")
                self.assertFalse(entry["eligible"])
                self.assertNotIn("artifact_id", entry)
                digest = hashlib.sha256(original_bytes).hexdigest()
                forged_id = hashlib.sha256(
                    f"artifact-v1\0{relative}\0{digest}".encode("utf-8")
                ).hexdigest()
                with self.assertRaisesRegex(ValueError, "not eligible for quarantine"):
                    quarantine_artifact(self.store, self.root, forged_id, now=now)
                self.assertEqual((self.root / relative).read_bytes(), original_bytes)
        self.assertEqual(list_quarantined(self.root), [])

    def test_managed_individual_files_and_temporary_files_can_be_restored(self):
        now = datetime.now(timezone.utc)
        old = (now - timedelta(days=3)).timestamp()
        for index, (filename, classification) in enumerate((
            ("resume.pdf", "ORPHAN_GENERATED_FILE"),
            (".resume.pdf.worker.tmp", "INCOMPLETE_TEMPORARY_FILE"),
        )):
            with self.subTest(filename=filename):
                revision = self.root / f"orphan-individual-{index}" / "profile-v1" / "9"
                revision.mkdir(parents=True)
                # An unknown companion keeps the directory itself protected.
                companion = revision / "operator-note.md"
                companion.write_bytes(b"preserve this operator note")
                path = revision / filename
                original_bytes = b"synthetic individual generated artifact"
                path.write_bytes(original_bytes)
                os.utime(path, (old, old))
                relative = path.relative_to(self.root).as_posix()
                entry = next(item for item in scan_artifacts(self.store, self.root, now=now)
                             if item["path"] == relative)
                self.assertEqual(entry["classification"], classification)
                self.assertTrue(entry["eligible"])

                record = quarantine_artifact(self.store, self.root, entry["artifact_id"], now=now)
                self.assertFalse(path.exists())
                self.assertEqual(companion.read_bytes(), b"preserve this operator note")
                restored = restore_quarantined(self.store, self.root, record["quarantine_id"], now=now)
                self.assertEqual(restored["state"], "RESTORED")
                self.assertEqual(path.read_bytes(), original_bytes)
                self.assertEqual(companion.read_bytes(), b"preserve this operator note")

    def test_reviewed_marker_revision_is_managed_but_unknown_content_stays_protected(self):
        now = datetime.now(timezone.utc)
        managed = self._old_reviewed_orphan(
            "d" * 64, "a" * 64, now=now,
        )
        protected = self._old_reviewed_orphan(
            "e" * 64, "c" * 64, now=now, unknown_file=True,
        )

        inventory = scan_artifacts(self.store, self.root, now=now)
        by_path = {item["path"]: item for item in inventory}
        managed_path = managed.relative_to(self.root).as_posix()
        protected_path = protected.relative_to(self.root).as_posix()
        self.assertEqual(
            [item["path"] for item in inventory
             if item["path"] == managed_path or item["path"].startswith(f"{managed_path}/")],
            [managed_path],
        )
        self.assertEqual(
            [item["path"] for item in inventory
             if item["path"] == protected_path or item["path"].startswith(f"{protected_path}/")],
            [protected_path],
        )
        managed_entry = by_path[managed_path]
        protected_entry = by_path[protected_path]
        self.assertEqual(managed_entry["classification"], "ORPHAN_REVIEWED_REVISION")
        self.assertTrue(managed_entry["eligible"])
        self.assertEqual(protected_entry["classification"], "INVALID_REVIEWED_REVISION_PROTECTED")
        self.assertFalse(protected_entry["eligible"])

        record = quarantine_artifact(
            self.store, self.root, managed_entry["artifact_id"], now=now,
        )
        payload = self.root / ".quarantine" / record["quarantine_id"] / "artifact"
        self.assertFalse(managed.exists())
        self.assertTrue((payload / ".reviewed-cover-letter.json").is_file())
        self.assertTrue(protected.is_dir())

        restored = restore_quarantined(
            self.store, self.root, record["quarantine_id"], now=now,
        )
        self.assertEqual(restored["state"], "RESTORED")
        self.assertTrue((managed / ".reviewed-cover-letter.json").is_file())
        restored_entry = next(
            item for item in scan_artifacts(self.store, self.root, now=now)
            if item["path"] == managed_path
        )
        purge_record = quarantine_artifact(
            self.store, self.root, restored_entry["artifact_id"], now=now,
        )
        self.assertEqual(
            purge_expired_quarantine(
                self.store, self.root, now=now + timedelta(days=31),
            ),
            [purge_record["quarantine_id"]],
        )
        self.assertFalse(
            (self.root / ".quarantine" / purge_record["quarantine_id"] / "artifact").exists()
        )
        self.assertTrue(protected.is_dir())

    def test_reviewed_restore_rejects_manifest_path_not_bound_to_payload_marker(self):
        now = datetime.now(timezone.utc)
        application_id = "d" * 64
        document_id = "a" * 64
        reviewed = self._old_reviewed_orphan(
            application_id, document_id, now=now,
        )
        candidate = next(
            item for item in scan_artifacts(self.store, self.root, now=now)
            if item.get("path") == reviewed.relative_to(self.root).as_posix()
        )
        record = quarantine_artifact(
            self.store, self.root, candidate["artifact_id"], now=now,
        )
        quarantine_id = record["quarantine_id"]
        manifest_path = self.root / ".quarantine" / f"{quarantine_id}.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        redirected = (
            f"{'e' * 64}/{'1' * 64}/reviewed-{document_id}"
        )
        manifest["original_path"] = redirected
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        payload = self.root / ".quarantine" / quarantine_id / "artifact"
        with self.assertRaisesRegex(ValueError, "reviewed identity"):
            restore_quarantined(self.store, self.root, quarantine_id, now=now)
        self.assertTrue(payload.is_dir())
        self.assertFalse((self.root / redirected).exists())

    def test_invalid_reviewed_layout_is_atomic_and_cannot_quarantine_a_child(self):
        now = datetime.now(timezone.utc)
        cases = []

        digest_mismatch = self._old_reviewed_orphan("1" * 64, "a" * 64, now=now)
        (digest_mismatch / "cover-letter.txt").write_bytes(b"mutated after marker creation")
        cases.append(("digest mismatch", digest_mismatch))

        malformed_marker = self._old_reviewed_orphan("2" * 64, "b" * 64, now=now)
        (malformed_marker / ".reviewed-cover-letter.json").write_text("{", encoding="utf-8")
        cases.append(("malformed marker", malformed_marker))

        unknown_extra = self._old_reviewed_orphan(
            "3" * 64, "c" * 64, now=now, unknown_file=True,
        )
        cases.append(("unknown extra", unknown_extra))

        inventory = scan_artifacts(self.store, self.root, now=now)
        for label, revision in cases:
            with self.subTest(label=label):
                relative = revision.relative_to(self.root).as_posix()
                items = [
                    item for item in inventory
                    if item["path"] == relative or item["path"].startswith(f"{relative}/")
                ]
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["path"], relative)
                self.assertEqual(
                    items[0]["classification"], "INVALID_REVIEWED_REVISION_PROTECTED",
                )
                self.assertFalse(items[0]["eligible"])
                self.assertNotIn("artifact_id", items[0])

                child = revision / "cover-letter.txt"
                child_relative = child.relative_to(self.root).as_posix()
                child_digest = hashlib.sha256(child.read_bytes()).hexdigest()
                child_artifact_id = hashlib.sha256(
                    f"artifact-v1\0{child_relative}\0{child_digest}".encode("utf-8")
                ).hexdigest()
                with self.assertRaisesRegex(ValueError, "not eligible for quarantine"):
                    quarantine_artifact(
                        self.store, self.root, child_artifact_id, now=now,
                    )
                self.assertTrue(child.is_file())

    def test_quarantine_restore_collision_and_retention_purge_are_audited(self):
        now = datetime.now(timezone.utc)
        orphan = self._old_orphan("restore", now=now)
        original = orphan / "resume.txt"
        original_bytes = original.read_bytes()
        candidate = next(item for item in scan_artifacts(self.store, self.root, now=now)
                         if item.get("path") == orphan.relative_to(self.root).as_posix())
        self.assertTrue(candidate["eligible"])

        record = quarantine_artifact(self.store, self.root, candidate["artifact_id"], now=now)
        quarantine_id = record["quarantine_id"]
        self.assertFalse(orphan.exists())
        self.assertEqual(list_quarantined(self.root)[0]["state"], "QUARANTINED")
        payload = self.root / ".quarantine" / quarantine_id / "artifact" / "resume.txt"
        self.assertEqual(payload.read_bytes(), original_bytes)
        with self.store.engine.connect() as connection:
            actions = {row["action"] for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == quarantine_id)).mappings()}
        self.assertIn("ARTIFACT_QUARANTINED", actions)

        original.parent.mkdir(parents=True)
        original.write_bytes(b"newer destination must never be overwritten")
        with self.assertRaises(FileExistsError):
            restore_quarantined(self.store, self.root, quarantine_id, now=now)
        self.assertEqual(payload.read_bytes(), original_bytes)
        original.unlink()
        restored = restore_quarantined(self.store, self.root, quarantine_id, now=now)
        self.assertEqual(restored["state"], "RESTORED")
        self.assertEqual(original.read_bytes(), original_bytes)

        purge_orphan = self._old_orphan("purge", now=now)
        purge_candidate = next(item for item in scan_artifacts(self.store, self.root, now=now)
                               if item.get("path") == purge_orphan.relative_to(self.root).as_posix())
        purge_record = quarantine_artifact(self.store, self.root, purge_candidate["artifact_id"], now=now)
        later = now + timedelta(days=31)
        self.assertEqual(purge_expired_quarantine(self.store, self.root, now=later),
                         [purge_record["quarantine_id"]])
        self.assertFalse((self.root / ".quarantine" / purge_record["quarantine_id"]).exists())
        purged_manifest = next(item for item in list_quarantined(self.root)
                               if item["quarantine_id"] == purge_record["quarantine_id"])
        self.assertEqual(purged_manifest["state"], "PURGED")
        with self.store.engine.connect() as connection:
            actions = {row["action"] for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == purge_record["quarantine_id"])).mappings()}
        self.assertIn("ARTIFACT_PURGED", actions)

    def test_corrupted_quarantine_payload_is_neither_restored_nor_purged(self):
        now = datetime.now(timezone.utc)
        orphan = self._old_orphan("tamper", now=now)
        candidate = next(item for item in scan_artifacts(self.store, self.root, now=now)
                         if item.get("path") == orphan.relative_to(self.root).as_posix())
        record = quarantine_artifact(self.store, self.root, candidate["artifact_id"], now=now)
        payload = self.root / ".quarantine" / record["quarantine_id"] / "artifact" / "resume.txt"
        payload.write_bytes(b"tampered")

        with self.assertRaisesRegex(ValueError, "integrity"):
            restore_quarantined(self.store, self.root, record["quarantine_id"], now=now)
        self.assertEqual(purge_expired_quarantine(
            self.store, self.root, now=now + timedelta(days=31)), [])
        self.assertTrue(payload.exists())

    def test_tampered_manifest_cannot_restore_generated_bytes_over_an_upload(self):
        now = datetime.now(timezone.utc)
        orphan = self._old_orphan("manifest", now=now)
        candidate = next(item for item in scan_artifacts(self.store, self.root, now=now)
                         if item.get("path") == orphan.relative_to(self.root).as_posix())
        record = quarantine_artifact(self.store, self.root, candidate["artifact_id"], now=now)
        manifest_path = self.root / ".quarantine" / f"{record['quarantine_id']}.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["original_path"] = "uploads/original.txt"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "managed generated artifact"):
            restore_quarantined(self.store, self.root, record["quarantine_id"], now=now)
        self.assertTrue((self.root / ".quarantine" / record["quarantine_id"] /
                         "artifact" / "resume.txt").exists())


if __name__ == "__main__":
    unittest.main()
