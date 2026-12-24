"""Synthetic resume outcome history survives profile backup and fresh restore."""

import copy
import unittest

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.profile_restore import apply_profile_restore
from packages.persistence.resume_outcomes import bindings, events
from packages.persistence.store import Store, identity
from services.data_export import export_profile_backup
from services.profile_restore import (
    ProfileRestoreError,
    build_restore_plan,
    preview_profile_restore,
)
from services.tracking.resume_outcomes import (
    analyze_resume_outcomes,
    correct_submitted_resume_version,
    read_resume_outcome_record,
    record_observed_outcome,
    report_submitted_resume_version,
    retract_observed_outcome,
)
from tests.integration import test_document_generation_audit as fixture


class ResumeOutcomeBackupRestoreTests(unittest.TestCase):
    _client = fixture.DocumentGenerationAuditTests._client
    _new_store = fixture.DocumentGenerationAuditTests._new_store

    def setUp(self):
        self.restored_stores = []
        fixture.DocumentGenerationAuditTests.setUp(self)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id).values(target="REAL"))
        with self.store.engine.connect() as connection:
            self.document = dict(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == "resume",
            )).mappings().one())
        self.binding = report_submitted_resume_version(
            self.store, "fixture", self.application_id, self.document["id"],
            "2026-11-01T10:00:00+00:00", "restore-binding",
        )
        for kind, observed_at, request_id in (
            ("RESPONSE", "2026-11-02T10:00:00+00:00", "restore-response"),
            ("SCREEN", "2026-11-03T10:00:00+00:00", "restore-screen"),
            ("OFFER", "2026-11-04T10:00:00+00:00", "restore-offer"),
        ):
            record_observed_outcome(
                self.store, "fixture", self.application_id, kind, observed_at, request_id)

    def tearDown(self):
        for store in self.restored_stores:
            store.engine.dispose()
        fixture.DocumentGenerationAuditTests.tearDown(self)

    def _restore(self, backup, label):
        root = self.root / f"restored-{label}"
        root.mkdir()
        database_path = root / "restored.db"
        target = Store(f"sqlite:///{database_path.as_posix()}")
        target.migrate()
        target.bind_workspace_mode("FIXTURE")
        try:
            plan = build_restore_plan(backup, f"restored-{label}-profile")
            apply_profile_restore(target, plan, root, f"restore-request-{label}")
        finally:
            target.engine.dispose()
        reopened = Store(f"sqlite:///{database_path.as_posix()}")
        self.restored_stores.append(reopened)
        return reopened, f"restored-{label}-profile"

    def _restored_graph(self, store, profile_id):
        with store.engine.connect() as connection:
            applications = connection.execute(select(m.applications).where(
                m.applications.c.profile_id == profile_id)).mappings().all()
            documents = connection.execute(select(m.documents).where(
                m.documents.c.application_id.in_([row["id"] for row in applications])
            )).mappings().all()
            binding_rows = connection.execute(select(bindings).where(
                bindings.c.profile_id == profile_id)).mappings().all()
            event_rows = connection.execute(select(events).where(
                events.c.binding_id.in_([row["id"] for row in binding_rows]))).mappings().all()
        return applications, documents, binding_rows, event_rows

    def test_backup_restore_preserves_lineage_observations_and_analytics(self):
        backup = export_profile_backup(
            self.store, "fixture", output_dir=self.root)
        self.assertEqual(len(backup["resume_outcome_bindings"]), 1)
        self.assertEqual(len(backup["resume_outcome_events"]), 3)
        self.assertEqual(
            {row["application_id"] for row in backup["resume_outcome_bindings"]},
            {self.application_id},
        )
        self.assertNotIn("request_id", backup["resume_outcome_bindings"][0])
        self.assertNotIn("request_id", backup["resume_outcome_events"][0])
        self.assertNotIn("sha256", backup["resume_outcome_events"][0])

        window = ("2026-11-01T00:00:00+00:00", "2026-11-05T00:00:00+00:00")
        source_analysis = analyze_resume_outcomes(self.store, "fixture", *window)
        preview = preview_profile_restore(backup)
        self.assertEqual(preview["counts"]["resume_outcome_bindings"], 1)
        self.assertEqual(preview["counts"]["resume_outcome_events"], 3)
        self.assertNotIn(
            "resume_outcome_history_without_safe_applications_or_documents",
            preview["omitted_sections"],
        )

        restored_store, profile_id = self._restore(backup, "full")
        applications, documents, binding_rows, event_rows = self._restored_graph(
            restored_store, profile_id)
        self.assertEqual(len(applications), 1)
        self.assertEqual(applications[0]["target"], "REAL")
        restored_app_id = applications[0]["id"]
        self.assertNotEqual(restored_app_id, self.application_id)
        self.assertEqual(len(documents), 2)
        restored_document = next(
            row for row in documents if row["kind"] == "resume")
        self.assertNotEqual(restored_document["id"], self.document["id"])
        self.assertEqual(len(binding_rows), 1)
        self.assertEqual(len(event_rows), 3)
        restored_binding = binding_rows[0]
        self.assertEqual(restored_binding["application_id"], restored_app_id)
        self.assertEqual(restored_binding["document_id"], restored_document["id"])
        self.assertEqual(restored_binding["document_version"], self.document["version"])
        self.assertEqual(restored_binding["document_sha256"], self.document["sha256"])
        self.assertEqual(restored_binding["reported_at"], self.binding["reported_at"])
        self.assertNotEqual(
            restored_binding["id"],
            identity("resume-outcome-binding", "fixture", self.application_id),
        )
        self.assertEqual(
            {row["kind"] for row in event_rows},
            {"RESPONSE", "SCREEN", "OFFER"},
        )

        restored_analysis = analyze_resume_outcomes(restored_store, profile_id, *window)
        self.assertEqual(restored_analysis["sample_size"], source_analysis["sample_size"])
        self.assertEqual(restored_analysis["totals"], source_analysis["totals"])
        self.assertEqual(restored_analysis["warnings"], source_analysis["warnings"])
        self.assertEqual(
            restored_analysis["interpretation"], source_analysis["interpretation"])
        self.assertEqual(
            restored_analysis["minimum_rate_sample_size"],
            source_analysis["minimum_rate_sample_size"],
        )
        source_version = source_analysis["versions"][0]
        restored_version = restored_analysis["versions"][0]
        for field in ("variant_identity", "document_versions", "sample_size",
                      "counts", "unknown", "rates", "warnings"):
            self.assertEqual(restored_version[field], source_version[field], field)
        self.assertNotEqual(restored_version["variant_id"], source_version["variant_id"])

        record = read_resume_outcome_record(restored_store, profile_id, restored_app_id)
        self.assertEqual(record["binding"]["document_id"], restored_document["id"])
        self.assertEqual(record["binding"]["attribution"], "USER_REPORTED")
        self.assertEqual(
            [(item["kind"], item["observed_at"]) for item in record["events"]],
            [
                ("RESPONSE", "2026-11-02T10:00:00.000000+00:00"),
                ("SCREEN", "2026-11-03T10:00:00.000000+00:00"),
                ("OFFER", "2026-11-04T10:00:00.000000+00:00"),
            ],
        )
        self.assertNotIn("sha256", str(record))
        self.assertNotIn("request_id", str(record))

        added_event = record_observed_outcome(
            restored_store, profile_id, restored_app_id, "INTERVIEW",
            "2026-11-04T12:00:00+00:00", "after-restore-interview",
        )
        replayed_event = record_observed_outcome(
            restored_store, profile_id, restored_app_id, "INTERVIEW",
            "2026-11-04T12:00:00+00:00", "after-restore-interview",
        )
        self.assertEqual(replayed_event, added_event)
        self.assertEqual(added_event["document_id"], restored_document["id"])
        self.assertEqual(added_event["variant_id"], restored_version["variant_id"])
        with restored_store.engine.connect() as connection:
            rows = connection.execute(select(events).where(
                events.c.binding_id == restored_binding["id"])).mappings().all()
            self.assertEqual(len(rows), 4)
        updated_analysis = analyze_resume_outcomes(
            restored_store, profile_id, *window)
        self.assertEqual(updated_analysis["totals"]["counts"]["interview"], 1)

        self.assertEqual(
            analyze_resume_outcomes(self.store, "fixture", *window),
            source_analysis,
        )

    def test_forged_outcome_links_and_timestamps_are_rejected_before_restore(self):
        backup = export_profile_backup(self.store, "fixture", output_dir=self.root)
        mutations = []
        forged = copy.deepcopy(backup)
        forged["resume_outcome_bindings"][0]["application_id"] = "missing-application"
        mutations.append(forged)
        forged = copy.deepcopy(backup)
        forged["resume_outcome_events"][0]["binding_id"] = "missing-binding"
        mutations.append(forged)
        forged = copy.deepcopy(backup)
        forged["resume_outcome_bindings"][0]["document_sha256"] = {"txt": "0" * 64}
        mutations.append(forged)
        forged = copy.deepcopy(backup)
        forged["resume_outcome_events"][0]["observed_at"] = "2026-11-02T10:00:00"
        mutations.append(forged)
        forged = copy.deepcopy(backup)
        forged["resume_outcome_events"][0]["kind"] = "PROVIDER_CONFIRMED"
        mutations.append(forged)
        forged = copy.deepcopy(backup)
        cover_letter = next(
            row for row in forged["documents"] if row["kind"] == "cover-letter")
        forged["resume_outcome_bindings"][0]["document_id"] = cover_letter["id"]
        mutations.append(forged)
        forged = copy.deepcopy(backup)
        forged["resume_outcome_bindings"][0]["document_version"] += 1
        mutations.append(forged)
        forged = copy.deepcopy(backup)
        forged["resume_outcome_bindings"][0]["reported_at"] = (
            "2999-01-01T00:00:00+00:00")
        mutations.append(forged)
        forged = copy.deepcopy(backup)
        forged["resume_outcome_bindings"][0]["applied_on"] = "2999-01-01"
        mutations.append(forged)
        forged = copy.deepcopy(backup)
        forged["resume_outcome_bindings"][0]["applied_on"] = "not-a-day"
        mutations.append(forged)
        forged = copy.deepcopy(backup)
        forged["resume_outcome_bindings"][0]["applied_on"] = None
        mutations.append(forged)
        forged = copy.deepcopy(backup)
        forged["resume_outcome_events"][0]["observed_at"] = (
            "2999-01-01T00:00:00+00:00")
        mutations.append(forged)
        forged = copy.deepcopy(backup)
        duplicate = copy.deepcopy(forged["resume_outcome_bindings"][0])
        duplicate["id"] = "duplicate-outcome-binding"
        forged["resume_outcome_bindings"].append(duplicate)
        mutations.append(forged)
        for index, forged in enumerate(mutations):
            with self.subTest(mutation=index):
                with self.assertRaises(ProfileRestoreError):
                    preview_profile_restore(forged)

    def test_metadata_only_backup_preserves_outcome_history_without_document_bytes(self):
        backup = export_profile_backup(self.store, "fixture")
        self.assertEqual(backup["document_files"], [])
        preview = preview_profile_restore(backup)
        self.assertEqual(preview["counts"]["resume_outcome_bindings"], 1)
        self.assertEqual(preview["counts"]["resume_outcome_events"], 3)
        self.assertNotIn(
            "resume_outcome_history_without_safe_applications_or_documents",
            preview["omitted_sections"],
        )
        restored_store, profile_id = self._restore(backup, "metadata")
        analysis = analyze_resume_outcomes(
            restored_store, profile_id, "2026-11-01T00:00:00+00:00",
            "2026-11-05T00:00:00+00:00",
        )
        self.assertEqual(analysis["sample_size"], 1)
        self.assertEqual(analysis["totals"]["counts"]["response"], 1)
        applications, documents, binding_rows, event_rows = self._restored_graph(
            restored_store, profile_id)
        self.assertEqual(documents, [])
        self.assertEqual(len(applications), 1)
        self.assertEqual(len(binding_rows), 1)
        self.assertEqual(len(event_rows), 3)
        self.assertEqual(
            binding_rows[0]["document_id"],
            identity("restored-document-reference", profile_id,
                     preview["fingerprint"], self.document["id"]),
        )

    def test_binding_with_missing_document_row_is_rejected_before_restore(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.documents.delete().where(
                m.documents.c.id == self.document["id"]))
        backup = export_profile_backup(self.store, "fixture", output_dir=self.root)
        self.assertEqual(len(backup["resume_outcome_bindings"]), 1)
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(backup)

    def test_retracted_outcomes_are_not_resurrected_by_backup_restore(self):
        record = read_resume_outcome_record(self.store, "fixture", self.application_id)
        retracted_id = next(event["event_id"] for event in record["events"]
                            if event["kind"] == "OFFER")
        retract_observed_outcome(
            self.store, "fixture", self.application_id, retracted_id)
        backup = export_profile_backup(
            self.store, "fixture", output_dir=self.root)
        self.assertEqual(len(backup["resume_outcome_events"]), 2)
        self.assertNotIn(retracted_id, {
            event["id"] for event in backup["resume_outcome_events"]})
        source_analysis = analyze_resume_outcomes(
            self.store, "fixture", "2026-11-01T00:00:00+00:00",
            "2026-11-05T00:00:00+00:00")
        self.assertEqual(source_analysis["totals"]["counts"]["offer"], 0)

        restored_store, profile_id = self._restore(backup, "retracted")
        with restored_store.engine.connect() as connection:
            restored_application = connection.execute(select(
                m.applications.c.id).where(
                    m.applications.c.profile_id == profile_id)).scalar_one()
        restored_analysis = analyze_resume_outcomes(
            restored_store, profile_id, "2026-11-01T00:00:00+00:00",
            "2026-11-05T00:00:00+00:00")
        self.assertEqual(restored_analysis["totals"], source_analysis["totals"])
        restored_record = read_resume_outcome_record(
            restored_store, profile_id, restored_application)
        self.assertEqual([event["kind"] for event in restored_record["events"]],
                         ["RESPONSE", "SCREEN"])
        with restored_store.engine.connect() as connection:
            self.assertEqual(len(list(connection.execute(select(events)).mappings())), 2)
        with self.store.engine.connect() as connection:
            self.assertEqual(len(list(connection.execute(select(events)).mappings())), 3)
            self.assertIsNotNone(connection.execute(select(events.c.retracted_at).where(
                events.c.id == retracted_id)).scalar_one())

    def test_applied_on_day_and_analytics_window_survive_backup_restore(self):
        corrected = correct_submitted_resume_version(
            self.store, "fixture", self.application_id, applied_on="2026-11-03")
        self.assertEqual(corrected["applied_on"], "2026-11-03")
        self.assertEqual(corrected["reported_at"],
                         "2026-11-01T10:00:00.000000+00:00")
        backup = export_profile_backup(
            self.store, "fixture", output_dir=self.root)
        self.assertEqual(backup["resume_outcome_bindings"][0]["applied_on"], "2026-11-03")

        restored_store, profile_id = self._restore(backup, "applied-on")
        applications, _documents, binding_rows, _event_rows = self._restored_graph(
            restored_store, profile_id)
        self.assertEqual(len(binding_rows), 1)
        self.assertEqual(binding_rows[0]["applied_on"], "2026-11-03")
        self.assertEqual(binding_rows[0]["reported_at"], corrected["reported_at"])
        restored_application = applications[0]["id"]
        self.assertEqual(restored_application,
                         binding_rows[0]["application_id"])
        in_window = analyze_resume_outcomes(
            restored_store, profile_id, "2026-11-03T00:00:00+00:00",
            "2026-11-03T23:59:59+00:00")
        self.assertEqual(in_window["sample_size"], 1)
        self.assertEqual(in_window["totals"]["counts"]["screen"], 1)
        outside_window = analyze_resume_outcomes(
            restored_store, profile_id, "2026-11-01T00:00:00+00:00",
            "2026-11-01T23:59:59+00:00")
        self.assertEqual(outside_window["sample_size"], 0)

    def test_schema2_backup_without_applied_on_restores_derived_day(self):
        backup = export_profile_backup(
            self.store, "fixture", output_dir=self.root)
        self.assertEqual(backup["schema_version"], 2)
        binding = backup["resume_outcome_bindings"][0]
        reported_day = binding["reported_at"][:10]
        self.assertEqual(reported_day, "2026-11-01")
        binding.pop("applied_on")
        self.assertNotIn("applied_on", binding)

        preview = preview_profile_restore(backup)
        self.assertEqual(preview["counts"]["resume_outcome_bindings"], 1)
        restored_store, profile_id = self._restore(backup, "legacy-schema2")
        applications, _documents, binding_rows, _event_rows = self._restored_graph(
            restored_store, profile_id)
        self.assertEqual(len(binding_rows), 1)
        self.assertEqual(binding_rows[0]["applied_on"], reported_day)
        self.assertEqual(binding_rows[0]["reported_at"],
                         self.binding["reported_at"])
        record = read_resume_outcome_record(
            restored_store, profile_id, applications[0]["id"])
        self.assertEqual(record["binding"]["applied_on"], reported_day)
        analysis = analyze_resume_outcomes(
            restored_store, profile_id, "2026-11-01T00:00:00+00:00",
            "2026-11-05T00:00:00+00:00")
        self.assertEqual(analysis["sample_size"], 1)
        self.assertEqual(analysis["totals"]["counts"]["response"], 1)


if __name__ == "__main__":
    unittest.main()
