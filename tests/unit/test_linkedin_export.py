"""Bounded parser checks for synthetic LinkedIn profile exports."""
from __future__ import annotations

import csv
from io import BytesIO, StringIO
import os
from pathlib import Path
import threading
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZIP_DEFLATED

from sqlalchemy import CheckConstraint, Column, ForeignKey, Integer, String, Text, UniqueConstraint
from fastapi import FastAPI
from fastapi.testclient import TestClient

from packages.persistence import models as m
from packages.persistence.store import Store
from services.documents.errors import PreparationError
from services.documents.validation import validate_assertions
from services.documents.uploads import UploadIntegrityError

from services.career_profile.linkedin_export import (
    MAX_CLAIMS, MAX_IMPORT_BYTES, LinkedInExportError, parse_linkedin_export,
    import_linkedin_export, list_linkedin_imports, read_linkedin_import,
    review_linkedin_claim,
)
from apps.api.linkedin_profile_import import create_linkedin_profile_import_router


def export_zip(files: dict[str, str]) -> bytes:
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content.encode("utf-8"))
    return output.getvalue()


class LinkedInExportParserTests(unittest.TestCase):
    def test_supported_sections_keep_field_lineage_and_skip_contact_data(self):
        raw = export_zip({
            "Profile.csv": "First Name,Last Name,Headline,Summary,Email Address\nSynthetic,Person,Platform Engineer,Builds reliable systems,private@example.test\n",
            "Positions.csv": "Company Name,Title,Description,Started On,Finished On,URL\nSynthetic Co,Engineer,Improved reliability,2020,2024,https://example.test\n",
            "Education.csv": "School Name,Degree Name,Field Of Study\nExample University,BSc,Computer Science\n",
            "Skills.csv": "Name\nPython\n",
        })
        claims = parse_linkedin_export(raw)
        self.assertEqual([(item.section, item.source_file, item.source_field, item.source_row)
                          for item in claims], [
            ("profile", "profile.csv", "Headline", 2),
            ("profile", "profile.csv", "Summary", 2),
            ("positions", "positions.csv", "Company Name", 2),
            ("positions", "positions.csv", "Title", 2),
            ("positions", "positions.csv", "Description", 2),
            ("positions", "positions.csv", "Started On", 2),
            ("positions", "positions.csv", "Finished On", 2),
            ("education", "education.csv", "School Name", 2),
            ("education", "education.csv", "Degree Name", 2),
            ("education", "education.csv", "Field Of Study", 2),
            ("skills", "skills.csv", "Name", 2),
        ])
        self.assertEqual([item.original_text for item in claims[:3]],
                         ["Platform Engineer", "Builds reliable systems", "Synthetic Co"])
        self.assertNotIn("Synthetic", [item.original_text for item in claims])
        self.assertNotIn("private@example.test", [item.original_text for item in claims])
        self.assertNotIn("https://example.test", [item.original_text for item in claims])

    def test_bom_and_multiline_claim_are_preserved_as_review_text(self):
        raw = export_zip({"Profile.csv": "\ufeffHeadline,Summary\nEngineer,\"Line one\nLine two\"\n"})
        claims = parse_linkedin_export(raw)
        self.assertEqual(claims[1].original_text, "Line one\nLine two")

    def test_rejects_malformed_and_unsupported_archives(self):
        for raw in (b"not a zip", export_zip({"unrelated.csv": "Name\nvalue\n"}),
                    export_zip({"Skills.csv": "Name,Name\nPython,SQL\n"}),
                    export_zip({"Skills.csv": "Name\n\"unclosed\n"}),
                    export_zip({"Skills.csv": "Name\nPython,extra\n"})):
            with self.subTest(raw_size=len(raw)), self.assertRaises(LinkedInExportError):
                parse_linkedin_export(raw)

    def test_rejects_oversized_input_and_claim_text(self):
        with self.assertRaises(LinkedInExportError) as error:
            parse_linkedin_export(b"x" * (MAX_IMPORT_BYTES + 1))
        self.assertEqual(error.exception.status_code, 413)
        too_long = "x" * 4001
        raw = export_zip({"Skills.csv": "Name\n" + too_long + "\n"})
        with self.assertRaises(LinkedInExportError) as error:
            parse_linkedin_export(raw)
        self.assertEqual(error.exception.code, "CLAIM_TOO_LARGE")

    def test_rejects_oversized_archives_and_excessive_claim_counts(self):
        archive = BytesIO()
        rows = StringIO(newline="")
        writer = csv.writer(rows)
        writer.writerow(["Company Name", "Title", "Description", "Started On", "Finished On"])
        for index in range(101):
            writer.writerow([f"Company {index}", "Engineer", "Built systems", "2020", "2024"])
        with ZipFile(archive, "w", ZIP_DEFLATED) as target:
            target.writestr("Positions.csv", rows.getvalue())
        with self.assertRaises(LinkedInExportError) as error:
            parse_linkedin_export(archive.getvalue())
        self.assertEqual(error.exception.code, "TOO_MANY_CLAIMS")

        output = BytesIO()
        with ZipFile(output, "w", ZIP_DEFLATED) as target:
            target.writestr("Skills.csv", "Name\n" + ("x" * 1_500_000) + "\n")
        with self.assertRaises(LinkedInExportError) as error:
            parse_linkedin_export(output.getvalue())
        self.assertEqual(error.exception.code, "ARCHIVE_LIMIT_EXCEEDED")

    def test_rejects_unsafe_and_duplicate_members(self):
        output = BytesIO()
        with ZipFile(output, "w", ZIP_DEFLATED) as target:
            target.writestr("../Skills.csv", "Name\nPython\n")
        with self.assertRaises(LinkedInExportError) as error:
            parse_linkedin_export(output.getvalue())
        self.assertEqual(error.exception.code, "INVALID_ARCHIVE_MEMBER")

        output = BytesIO()
        with ZipFile(output, "w", ZIP_DEFLATED) as target:
            target.writestr("Skills.csv", "Name\nPython\n")
            target.writestr("Skills.csv", "Name\nSQL\n")
        with self.assertRaises(LinkedInExportError) as error:
            parse_linkedin_export(output.getvalue())
        self.assertEqual(error.exception.code, "DUPLICATE_ARCHIVE_MEMBER")


def _register_test_contract_tables():
    added = []
    if not hasattr(m, "linkedin_profile_imports"):
        m.linkedin_profile_imports = m.table(
            "linkedin_profile_imports",
            Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
            Column("filename", String(200), nullable=False), Column("size_bytes", Integer, nullable=False),
            Column("sha256", String(64), nullable=False), Column("storage_key", String(128), nullable=False),
            Column("created_at", String(64), nullable=False),
            constraints=(UniqueConstraint("profile_id", "sha256"),))
        added.append("linkedin_profile_imports")
    if not hasattr(m, "linkedin_profile_import_claims"):
        m.linkedin_profile_import_claims = m.table(
            "linkedin_profile_import_claims",
            Column("import_id", ForeignKey("linkedin_profile_imports.id", ondelete="CASCADE"), nullable=False),
            Column("section", String(64), nullable=False), Column("source_file", String(200), nullable=False),
            Column("source_field", String(128), nullable=False), Column("source_row", Integer, nullable=False),
            Column("kind", String(32), nullable=False), Column("original_text", Text, nullable=False),
            Column("reviewed_text", Text), Column("state", String(16), nullable=False),
            Column("fact_id", String(128)), Column("decision_token", String(64)),
            Column("expected_profile_version", String(64)), Column("created_at", String(64), nullable=False),
            Column("reviewed_at", String(64)),
            constraints=(
                UniqueConstraint("import_id", "source_file", "source_row", "source_field"),
                CheckConstraint("source_row >= 2", name="ck_linkedin_claim_source_row"),
                CheckConstraint("length(original_text) BETWEEN 1 AND 4000", name="ck_linkedin_claim_text"),
                CheckConstraint(
                    "(state = 'PENDING' AND fact_id IS NULL AND decision_token IS NULL AND "
                    "expected_profile_version IS NULL AND reviewed_at IS NULL) OR "
                    "(state = 'APPROVING' AND fact_id IS NOT NULL AND decision_token IS NOT NULL AND "
                    "expected_profile_version IS NOT NULL AND reviewed_at IS NULL) OR "
                    "(state = 'APPROVED' AND fact_id IS NOT NULL AND decision_token IS NOT NULL AND "
                    "expected_profile_version IS NOT NULL AND reviewed_at IS NOT NULL) OR "
                    "(state = 'REJECTED' AND fact_id IS NULL AND decision_token IS NULL AND "
                    "expected_profile_version IS NULL AND reviewed_at IS NOT NULL)",
                    name="ck_linkedin_claim_state_consistency"),
            ))
        added.append("linkedin_profile_import_claims")
    return added


_ADDED_CONTRACT_TABLES = _register_test_contract_tables()


class LinkedInExportStagingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.directory.name) / "staging.sqlite"
        self.store = Store(f"sqlite:///{self.database_path.as_posix()}")
        self.store.migrate()
        self.output = Path(self.directory.name) / "private-data"
        self.owner = self.store.save_profile({
            "id": "linkedin-owner", "name": "Synthetic Owner", "email": "owner@example.test",
            "facts": [], "answers": [],
        })
        self.other = self.store.save_profile({
            "id": "linkedin-other", "name": "Synthetic Other", "email": "other@example.test",
            "facts": [], "answers": [],
        })
        self.raw = export_zip({"Skills.csv": "Name\nPython\n"})

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    @classmethod
    def tearDownClass(cls):
        for name in reversed(_ADDED_CONTRACT_TABLES):
            table = getattr(m, name)
            m.metadata.remove(table)
            delattr(m, name)

    def test_import_is_profile_scoped_idempotent_and_keeps_pending_claims_out_of_facts(self):
        first = import_linkedin_export(self.store, self.output, "linkedin-owner", "profile.zip", self.raw)
        repeated = import_linkedin_export(self.store, self.output, "linkedin-owner", "renamed.zip", self.raw)
        self.assertEqual(first["import"]["id"], repeated["import"]["id"])
        self.assertEqual(len(first["claims"]), 1)
        self.assertEqual(len(repeated["claims"]), 1)
        self.assertEqual(first["claims"][0]["state"], "PENDING")
        self.assertEqual(self.store.profile("linkedin-owner")["facts"], [])
        with self.assertRaises(PreparationError):
            validate_assertions("resume", ["Python"], self.store.profile("linkedin-owner"),
                                [first["claims"][0]["id"]])
        owner_path = self.output / "uploads" / (first["import"]["id"] + ".zip")
        self.assertTrue(owner_path.is_file())
        self.assertEqual(owner_path.read_bytes(), self.raw)
        if os.name == "posix":
            self.assertEqual(owner_path.stat().st_mode & 0o077, 0)

        other = import_linkedin_export(self.store, self.output, "linkedin-other", "profile.zip", self.raw)
        self.assertNotEqual(first["import"]["id"], other["import"]["id"])
        self.assertEqual([item["id"] for item in list_linkedin_imports(self.store, "linkedin-owner")],
                         [first["import"]["id"]])
        with self.assertRaises(LinkedInExportError) as error:
            read_linkedin_import(self.store, self.output, "linkedin-other", first["import"]["id"])
        self.assertEqual(error.exception.code, "IMPORT_NOT_FOUND")
        with self.assertRaises(LinkedInExportError) as error:
            review_linkedin_claim(self.store, "linkedin-other", first["import"]["id"],
                                  first["claims"][0]["id"], decision="APPROVE",
                                  expected_sha256=first["claims"][0]["text_sha256"])
        self.assertEqual(error.exception.code, "CLAIM_NOT_FOUND")

    def test_import_and_review_readback_survive_store_reopen_and_edit_requires_approval(self):
        imported = import_linkedin_export(self.store, self.output, "linkedin-owner", "profile.zip", self.raw)
        claim = imported["claims"][0]
        edited = review_linkedin_claim(self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
            decision="EDIT", expected_sha256=claim["text_sha256"], edited_text="Python and testing")
        self.assertEqual(edited["state"], "PENDING")
        self.assertEqual(self.store.profile("linkedin-owner")["facts"], [])
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database_path.as_posix()}")
        self.store.migrate()
        reopened = read_linkedin_import(self.store, self.output, "linkedin-owner", imported["import"]["id"])
        self.assertEqual(reopened["sha256"], imported["import"]["sha256"])
        self.assertEqual(reopened["claims"][0]["reviewed_text"], "Python and testing")
        self.assertEqual(reopened["claims"][0]["state"], "PENDING")
        result = review_linkedin_claim(self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
            decision="APPROVE", expected_sha256=edited["text_sha256"])
        self.assertEqual(result["state"], "APPROVED")
        profile = self.store.profile("linkedin-owner")
        fact = next(fact for fact in profile["facts"] if fact["fact_id"] == result["fact_id"])
        self.assertEqual(fact["text"], "Python and testing")
        self.assertTrue(fact["verified"] and fact["user_approved"])
        self.assertIn("skills.csv row 2 field Name", fact["source"])
        readback = read_linkedin_import(self.store, self.output, "linkedin-owner", imported["import"]["id"])
        self.assertEqual(readback["claims"][0]["state"], "APPROVED")
        self.assertEqual(readback["claims"][0]["fact_id"], result["fact_id"])
        later_edit = self.store.profile("linkedin-owner")
        later_edit["facts"][0]["text"] = "Python and automated testing"
        self.store.save_profile(later_edit, expected_version=later_edit["version"],
                                require_expected_version=True)
        historical_receipt = review_linkedin_claim(
            self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
            decision="APPROVE", expected_sha256=edited["text_sha256"])
        self.assertEqual(historical_receipt, result)
        self.assertEqual(read_linkedin_import(
            self.store, self.output, "linkedin-owner", imported["import"]["id"])["claims"][0]["state"],
            "APPROVED")

    def test_reject_does_not_create_fact_and_stale_or_duplicate_reviews_fail_closed(self):
        imported = import_linkedin_export(self.store, self.output, "linkedin-owner", "profile.zip", self.raw)
        claim = imported["claims"][0]
        with self.assertRaises(LinkedInExportError) as error:
            review_linkedin_claim(self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
                decision="APPROVE", expected_sha256="0" * 64)
        self.assertEqual(error.exception.code, "CLAIM_CONTENT_CHANGED")
        result = review_linkedin_claim(self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
            decision="REJECT", expected_sha256=claim["text_sha256"])
        self.assertEqual(result["state"], "REJECTED")
        self.assertEqual(self.store.profile("linkedin-owner")["facts"], [])
        with self.assertRaises(LinkedInExportError) as error:
            review_linkedin_claim(self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
                decision="APPROVE", expected_sha256=claim["text_sha256"])
        self.assertEqual(error.exception.code, "CLAIM_ALREADY_REVIEWED")

    def test_approval_intent_fences_concurrent_rejection_and_recovers_crash_before_fact_write(self):
        imported = import_linkedin_export(self.store, self.output, "linkedin-owner", "profile.zip", self.raw)
        claim = imported["claims"][0]
        started = threading.Event()
        release = threading.Event()
        result = {}
        from services.career_profile import linkedin_export as module
        original_save = module._append_approved_fact

        def pause_before_fact_write(store, profile, fact):
            started.set()
            if not release.wait(5):
                raise RuntimeError("synthetic approval pause expired")
            original_save(store, profile, fact)

        def approve():
            try:
                result["value"] = review_linkedin_claim(self.store, "linkedin-owner",
                    imported["import"]["id"], claim["id"], decision="APPROVE",
                    expected_sha256=claim["text_sha256"])
            except Exception as error:  # Captured for assertion on the test thread.
                result["error"] = error

        with patch("services.career_profile.linkedin_export._append_approved_fact", pause_before_fact_write):
            worker = threading.Thread(target=approve)
            worker.start()
            self.assertTrue(started.wait(5))
            with self.assertRaises(LinkedInExportError) as error:
                review_linkedin_claim(self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
                    decision="REJECT", expected_sha256=claim["text_sha256"])
            self.assertEqual(error.exception.code, "CLAIM_ALREADY_REVIEWED")
            release.set()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertNotIn("error", result)
        self.assertEqual(result["value"]["state"], "APPROVED")

        second = import_linkedin_export(self.store, self.output, "linkedin-owner", "other.zip",
                                        export_zip({"Skills.csv": "Name\nGo\n"}))
        second_claim = second["claims"][0]
        with patch("services.career_profile.linkedin_export._append_approved_fact",
                   side_effect=RuntimeError("synthetic crash before profile save")):
            with self.assertRaisesRegex(RuntimeError, "synthetic crash"):
                review_linkedin_claim(self.store, "linkedin-owner", second["import"]["id"], second_claim["id"],
                    decision="APPROVE", expected_sha256=second_claim["text_sha256"])
        pending = read_linkedin_import(self.store, self.output, "linkedin-owner", second["import"]["id"])
        self.assertEqual(pending["claims"][0]["state"], "APPROVING")
        self.assertEqual(len(self.store.profile("linkedin-owner")["facts"]), 1)
        completed = review_linkedin_claim(self.store, "linkedin-owner", second["import"]["id"], second_claim["id"],
            decision="APPROVE", expected_sha256=pending["claims"][0]["text_sha256"])
        self.assertEqual(completed["state"], "APPROVED")
        self.assertEqual(len(self.store.profile("linkedin-owner")["facts"]), 2)

    def test_concurrent_pending_edit_wins_before_approval_claim_cas(self):
        imported = import_linkedin_export(self.store, self.output, "linkedin-owner", "profile.zip", self.raw)
        claim = imported["claims"][0]
        profile_loaded = threading.Event()
        continue_approval = threading.Event()
        outcome = {}
        original_profile = self.store.profile

        def pause_after_profile_read(profile_id, *args, **kwargs):
            value = original_profile(profile_id, *args, **kwargs)
            if threading.current_thread().name == "approval-cas":
                profile_loaded.set()
                if not continue_approval.wait(5):
                    raise RuntimeError("synthetic approval pause expired")
            return value

        def approve():
            try:
                outcome["value"] = review_linkedin_claim(self.store, "linkedin-owner",
                    imported["import"]["id"], claim["id"], decision="APPROVE",
                    expected_sha256=claim["text_sha256"])
            except Exception as error:
                outcome["error"] = error

        with patch.object(self.store, "profile", side_effect=pause_after_profile_read):
            worker = threading.Thread(target=approve, name="approval-cas")
            worker.start()
            self.assertTrue(profile_loaded.wait(5))
            edit = review_linkedin_claim(self.store, "linkedin-owner", imported["import"]["id"],
                claim["id"], decision="EDIT", expected_sha256=claim["text_sha256"],
                edited_text="Intervening pending edit")
            continue_approval.set()
            worker.join(10)

        self.assertFalse(worker.is_alive())
        self.assertNotIn("value", outcome)
        self.assertIsInstance(outcome.get("error"), LinkedInExportError)
        self.assertEqual(outcome["error"].code, "CLAIM_CONTENT_CHANGED")
        self.assertEqual(edit["state"], "PENDING")
        readback = read_linkedin_import(self.store, self.output, "linkedin-owner", imported["import"]["id"])
        self.assertEqual(readback["claims"][0]["state"], "PENDING")
        self.assertEqual(readback["claims"][0]["reviewed_text"], "Intervening pending edit")
        self.assertEqual(self.store.profile("linkedin-owner")["facts"], [])

    def test_retry_after_fact_write_before_receipt_proves_exact_history_without_duplicate(self):
        imported = import_linkedin_export(self.store, self.output, "linkedin-owner", "profile.zip", self.raw)
        claim = imported["claims"][0]
        base_version = self.store.profile("linkedin-owner")["version"]
        from services.career_profile import linkedin_export as module
        original_save = module._append_approved_fact

        def save_then_crash(store, profile, fact):
            original_save(store, profile, fact)
            raise RuntimeError("synthetic crash after profile commit")

        with patch("services.career_profile.linkedin_export._append_approved_fact", save_then_crash):
            with self.assertRaisesRegex(RuntimeError, "after profile commit"):
                review_linkedin_claim(self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
                    decision="APPROVE", expected_sha256=claim["text_sha256"])
        self.assertEqual(len(self.store.profile("linkedin-owner")["facts"]), 1)
        pending = read_linkedin_import(self.store, self.output, "linkedin-owner", imported["import"]["id"])
        self.assertEqual(pending["claims"][0]["state"], "APPROVING")
        approving = pending["claims"][0]
        self.assertEqual(approving["expected_profile_version"], base_version)
        changed_profile = self.store.profile("linkedin-owner")
        changed_profile["facts"][0]["id"] = changed_profile["facts"][0]["fact_id"]
        changed_profile["facts"][0]["text"] = "Python, edited after approval write"
        current_version = self.store.save_profile(
            changed_profile, expected_version=changed_profile["version"],
            require_expected_version=True)
        current_profile = self.store.profile("linkedin-owner")
        before_wrong_token = (
            list_linkedin_imports(self.store, "linkedin-owner"),
            read_linkedin_import(self.store, self.output, "linkedin-owner", imported["import"]["id"]),
            current_profile,
        )
        with self.assertRaises(LinkedInExportError) as error:
            review_linkedin_claim(
                self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
                decision="APPROVE", expected_sha256=approving["text_sha256"], confirm_retry=True,
                retry_decision_token="0" * 64,
                expected_current_profile_version=current_version)
        self.assertEqual(error.exception.code, "APPROVAL_INTENT_CONFLICT")
        self.assertEqual((
            list_linkedin_imports(self.store, "linkedin-owner"),
            read_linkedin_import(self.store, self.output, "linkedin-owner", imported["import"]["id"]),
            self.store.profile("linkedin-owner"),
        ), before_wrong_token)

        owner_before_foreign = (
            list_linkedin_imports(self.store, "linkedin-owner"),
            read_linkedin_import(self.store, self.output, "linkedin-owner", imported["import"]["id"]),
            self.store.profile("linkedin-owner"),
        )
        foreign_before = self.store.profile("linkedin-other")
        with self.assertRaises(LinkedInExportError) as error:
            review_linkedin_claim(
                self.store, "linkedin-other", imported["import"]["id"], claim["id"],
                decision="APPROVE", expected_sha256=approving["text_sha256"], confirm_retry=True,
                retry_decision_token=approving["decision_token"],
                expected_current_profile_version=foreign_before["version"])
        self.assertEqual(error.exception.code, "CLAIM_NOT_FOUND")
        self.assertEqual(self.store.profile("linkedin-other"), foreign_before)
        self.assertEqual(list_linkedin_imports(self.store, "linkedin-other"), [])
        self.assertEqual((
            list_linkedin_imports(self.store, "linkedin-owner"),
            read_linkedin_import(self.store, self.output, "linkedin-owner", imported["import"]["id"]),
            self.store.profile("linkedin-owner"),
        ), owner_before_foreign)

        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database_path.as_posix()}")
        self.store.migrate()
        reopened = read_linkedin_import(self.store, self.output, "linkedin-owner", imported["import"]["id"])
        self.assertEqual(reopened["claims"][0]["state"], "APPROVING")
        self.assertEqual(reopened["claims"][0]["expected_profile_version"], base_version)
        self.assertEqual(self.store.profile("linkedin-owner")["version"], current_version)

        result = review_linkedin_claim(
            self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
            decision="APPROVE", expected_sha256=reopened["claims"][0]["text_sha256"],
            confirm_retry=True, retry_decision_token=approving["decision_token"],
            expected_current_profile_version=current_version)
        self.assertEqual(result["state"], "APPROVED")
        self.assertEqual(len(self.store.profile("linkedin-owner")["facts"]), 1)
        current_fact = self.store.profile("linkedin-owner")["facts"][0]
        self.assertEqual(current_fact["fact_id"], approving["fact_id"])
        self.assertEqual(current_fact["text"], "Python, edited after approval write")
        receipt = read_linkedin_import(self.store, self.output, "linkedin-owner", imported["import"]["id"])
        self.assertEqual(receipt["claims"][0]["state"], "APPROVED")
        self.assertEqual(receipt["claims"][0]["decision_token"], approving["decision_token"])
        self.assertEqual(receipt["claims"][0]["expected_profile_version"], base_version)
        repeated = review_linkedin_claim(self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
            decision="APPROVE", expected_sha256=receipt["claims"][0]["text_sha256"])
        self.assertEqual(repeated, result)

    def test_retry_fields_on_pending_claim_refuse_without_any_write(self):
        imported = import_linkedin_export(self.store, self.output, "linkedin-owner", "profile.zip", self.raw)
        claim = imported["claims"][0]

        def snapshot():
            return (
                list_linkedin_imports(self.store, "linkedin-owner"),
                read_linkedin_import(self.store, self.output, "linkedin-owner", imported["import"]["id"]),
                self.store.profile("linkedin-owner"),
            )

        before = snapshot()
        with self.assertRaises(LinkedInExportError) as error:
            review_linkedin_claim(
                self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
                decision="APPROVE", expected_sha256=claim["text_sha256"], confirm_retry=True,
                retry_decision_token="0" * 64,
                expected_current_profile_version=self.store.profile("linkedin-owner")["version"])
        self.assertEqual(error.exception.code, "APPROVAL_RETRY_STATE_INVALID")
        after = snapshot()
        self.assertEqual(after, before)
        unchanged_claim = after[1]["claims"][0]
        self.assertEqual(unchanged_claim["state"], "PENDING")
        self.assertIsNone(unchanged_claim["decision_token"])
        self.assertIsNone(unchanged_claim["expected_profile_version"])
        self.assertIsNone(unchanged_claim["reviewed_at"])
        self.assertEqual(after[2]["facts"], [])

    def test_explicit_retry_rebinds_only_current_confirmed_version_and_fences_conflicts(self):
        imported = import_linkedin_export(self.store, self.output, "linkedin-owner", "profile.zip", self.raw)
        claim = imported["claims"][0]
        started = threading.Event()
        release = threading.Event()
        outcome = {}
        from services.career_profile import linkedin_export as module
        original_save = module._append_approved_fact

        def pause_before_fact_write(store, profile, fact):
            started.set()
            if not release.wait(5):
                raise RuntimeError("synthetic approval pause expired")
            original_save(store, profile, fact)

        def approve():
            try:
                outcome["value"] = review_linkedin_claim(
                    self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
                    decision="APPROVE", expected_sha256=claim["text_sha256"])
            except Exception as error:  # Assert the worker result on the test thread.
                outcome["error"] = error

        with patch("services.career_profile.linkedin_export._append_approved_fact", pause_before_fact_write):
            worker = threading.Thread(target=approve, name="stale-linkedin-approval")
            worker.start()
            self.assertTrue(started.wait(5))
            approving = read_linkedin_import(
                self.store, self.output, "linkedin-owner", imported["import"]["id"])["claims"][0]
            old_version = approving["expected_profile_version"]
            self.assertEqual(approving["state"], "APPROVING")

            changed = self.store.profile("linkedin-owner")
            changed["name"] = "Synthetic Owner Updated"
            current_version = self.store.save_profile(
                changed, expected_version=old_version, require_expected_version=True)
            release.set()
            worker.join(10)

        self.assertFalse(worker.is_alive())
        self.assertNotIn("value", outcome)
        self.assertIsInstance(outcome.get("error"), LinkedInExportError)
        self.assertEqual(outcome["error"].code, "PROFILE_VERSION_CHANGED")
        self.assertEqual(self.store.profile("linkedin-owner")["facts"], [])

        unchanged_read = read_linkedin_import(
            self.store, self.output, "linkedin-owner", imported["import"]["id"])["claims"][0]
        self.assertEqual(unchanged_read["state"], "APPROVING")
        self.assertEqual(unchanged_read["expected_profile_version"], old_version)
        with self.assertRaises(LinkedInExportError) as error:
            review_linkedin_claim(
                self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
                decision="APPROVE", expected_sha256=claim["text_sha256"], confirm_retry=True,
                retry_decision_token=unchanged_read["decision_token"],
                expected_current_profile_version=old_version)
        self.assertEqual(error.exception.code, "PROFILE_VERSION_CHANGED")
        self.assertEqual(read_linkedin_import(
            self.store, self.output, "linkedin-owner", imported["import"]["id"])["claims"][0]
            ["expected_profile_version"], old_version)

        result = review_linkedin_claim(
            self.store, "linkedin-owner", imported["import"]["id"], claim["id"],
            decision="APPROVE", expected_sha256=claim["text_sha256"], confirm_retry=True,
            retry_decision_token=unchanged_read["decision_token"],
            expected_current_profile_version=current_version)
        profile = self.store.profile("linkedin-owner")
        self.assertEqual(result["state"], "APPROVED")
        self.assertEqual(len(profile["facts"]), 1)
        fact = profile["facts"][0]
        self.assertEqual(fact["fact_id"], unchanged_read["fact_id"])
        self.assertEqual(fact["text"], "Python")
        self.assertTrue(fact["verified"] and fact["user_approved"])
        receipt = read_linkedin_import(
            self.store, self.output, "linkedin-owner", imported["import"]["id"])["claims"][0]
        self.assertEqual(receipt["state"], "APPROVED")
        self.assertEqual(receipt["decision_token"], unchanged_read["decision_token"])
        self.assertEqual(receipt["expected_profile_version"], current_version)

        conflicted = import_linkedin_export(
            self.store, self.output, "linkedin-owner", "conflict.zip",
            export_zip({"Skills.csv": "Name\nRust\n"}))
        conflicted_claim = conflicted["claims"][0]
        with patch("services.career_profile.linkedin_export._append_approved_fact",
                   side_effect=RuntimeError("synthetic crash before fact write")):
            with self.assertRaisesRegex(RuntimeError, "before fact write"):
                review_linkedin_claim(
                    self.store, "linkedin-owner", conflicted["import"]["id"],
                    conflicted_claim["id"], decision="APPROVE",
                    expected_sha256=conflicted_claim["text_sha256"])
        pending = read_linkedin_import(
            self.store, self.output, "linkedin-owner", conflicted["import"]["id"])["claims"][0]
        profile = self.store.profile("linkedin-owner")
        profile["facts"].append({
            "id": pending["fact_id"], "fact_id": pending["fact_id"], "kind": "skill",
            "text": "Different content using this identity", "source": "synthetic conflict",
            "verified": True, "user_approved": True, "confidence": 100,
        })
        conflict_version = self.store.save_profile(
            profile, expected_version=profile["version"], require_expected_version=True)
        with self.assertRaises(LinkedInExportError) as error:
            review_linkedin_claim(
                self.store, "linkedin-owner", conflicted["import"]["id"], conflicted_claim["id"],
                decision="APPROVE", expected_sha256=pending["text_sha256"], confirm_retry=True,
                retry_decision_token=pending["decision_token"],
                expected_current_profile_version=conflict_version)
        self.assertEqual(error.exception.code, "FACT_IDENTITY_CONFLICT")
        final_pending = read_linkedin_import(
            self.store, self.output, "linkedin-owner", conflicted["import"]["id"])["claims"][0]
        self.assertEqual(final_pending["state"], "APPROVING")
        self.assertEqual(final_pending["expected_profile_version"], pending["expected_profile_version"])

    def test_readback_detects_modified_private_original_bytes(self):
        imported = import_linkedin_export(self.store, self.output, "linkedin-owner", "profile.zip", self.raw)
        storage_path = self.output / "uploads" / (imported["import"]["id"] + ".zip")
        storage_path.write_bytes(b"tampered")
        with self.assertRaises(UploadIntegrityError):
            read_linkedin_import(self.store, self.output, "linkedin-owner", imported["import"]["id"])

    def test_api_rejects_bad_uploads_and_scopes_read_and_review_routes(self):
        app = FastAPI()
        app.include_router(create_linkedin_profile_import_router(self.store, self.output))
        with TestClient(app) as client:
            unsupported = client.post("/profiles/linkedin-owner/linkedin-exports",
                content=self.raw, headers={"content-type": "application/json", "x-filename": "profile.zip"})
            self.assertEqual(unsupported.status_code, 415)
            malformed = client.post("/profiles/linkedin-owner/linkedin-exports",
                content=b"bad zip", headers={"content-type": "application/zip", "x-filename": "profile.zip"})
            self.assertEqual(malformed.status_code, 422)
            self.assertEqual(malformed.json()["detail"]["code"], "INVALID_ZIP")
            oversized = client.post("/profiles/linkedin-owner/linkedin-exports",
                content=b"x" * (MAX_IMPORT_BYTES + 1),
                headers={"content-type": "application/zip", "x-filename": "profile.zip"})
            self.assertEqual(oversized.status_code, 413)
            created = client.post("/profiles/linkedin-owner/linkedin-exports",
                content=self.raw, headers={"content-type": "application/zip", "x-filename": "profile.zip"})
            self.assertEqual(created.status_code, 201)
            imported = created.json()
            self.assertEqual(imported["claims"][0]["state"], "PENDING")
            readback = client.get(f"/profiles/linkedin-owner/linkedin-exports/{imported['import']['id']}")
            self.assertEqual(readback.status_code, 200)
            self.assertEqual(readback.json()["sha256"], imported["import"]["sha256"])
            cross_profile = client.get(f"/profiles/linkedin-other/linkedin-exports/{imported['import']['id']}")
            self.assertEqual(cross_profile.status_code, 404)
            claim = imported["claims"][0]
            review = client.post(
                f"/profiles/linkedin-owner/linkedin-exports/{imported['import']['id']}/claims/{claim['id']}/review",
                json={"decision": "APPROVE", "expected_text_sha256": claim["text_sha256"]})
            self.assertEqual(review.status_code, 200)
            self.assertEqual(review.json()["state"], "APPROVED")


if __name__ == "__main__":
    unittest.main()
