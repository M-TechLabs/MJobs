"""Restored profile tracking evidence stays durable and fail-closed (MJ-REQ-150)."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.profile_restore import (
    ProfileRestoreError as PersistenceProfileRestoreError,
    apply_profile_restore,
)
from packages.persistence.store import Store, identity
from services.applications.submission_admission import _duplicate_submission_exists
from services.data_export import export_profile_backup
from services.profile_restore import (
    ProfileRestoreError,
    build_restore_plan,
    preview_profile_restore,
)
from services.tracking.applications import (
    APPLIED_PIPELINE_STATUSES,
    has_applied_tracking_evidence,
    read_application_tracking,
    record_external_application_report,
    set_application_pipeline_status,
)
from tests.integration.test_spine import PROFILE


class RestoredTrackingEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-restored-tracking-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = self._new_store("source")
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.store.save_profile({
            **copy.deepcopy(PROFILE),
            "id": "other-profile",
            "name": "Other Synthetic",
            "email": "other@example.invalid",
        })
        self.apps = {}
        self._seed_application("applied-status", status="APPLIED",
                               request_id="request-applied")
        self._seed_application(
            "external-report", state="EXTERNALLY_APPLIED", target="EXTERNAL_REPORTED")
        self._seed_application("later-status", status="OFFER",
                               request_id="request-offer")
        self._seed_application("saved-status", status="SAVED",
                               request_id="request-saved")
        self._seed_application("alias-route", requisition="REQ-SHARED-3",
                               route_provider="fixture-alt", route_tenant="alias")
        self._seed_application("shared-route", requisition="REQ-SHARED-3",
                               status="OFFER", request_id="request-shared")
        self._seed_other_profile_tracking()
        self.backup = export_profile_backup(self.store, "fixture")

    def _new_store(self, name):
        store = Store(f"sqlite:///{(self.root / (name + '.db')).as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        self.addCleanup(store.engine.dispose)
        return store

    def _seed_application(self, key, *, state="PREPARED", target="MOCK",
                          requisition=None, route_provider="fixture",
                          route_tenant="synthetic", status=None, request_id=None):
        profile_version = self.store.profile("fixture")["version"]
        job_id = f"job-{key}"
        route_id = f"route-{key}"
        application_id = identity(job_id, "fixture")
        requisition = requisition or f"REQ-{key}"
        with self.store.engine.begin() as connection:
            if connection.execute(select(m.companies.c.id).where(
                    m.companies.c.id == "company-1")).first() is None:
                connection.execute(m.companies.insert().values(
                    id="company-1", name="Synthetic Employer", domain="",
                    parent_company_id=None, relationship_type=None,
                ))
            connection.execute(m.jobs.insert().values(
                id=job_id, company_id="company-1", requisition=requisition,
                title=f"Synthetic Role {key}", description="Synthetic description",
                skills=[], location="Remote", remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.routes.insert().values(
                id=route_id, job_id=job_id, company_id="company-1",
                provider=route_provider, tenant=route_tenant,
                requisition=requisition,
                url=f"https://jobs.example.test/apply/{key}",
            ))
            connection.execute(m.matches.insert().values(
                id=f"match-{key}", job_id=job_id, profile_id="fixture",
                profile_version=profile_version, score=91.0, missing=[],
                components={"synthetic": True},
            ))
            connection.execute(m.applications.insert().values(
                id=application_id, job_id=job_id, route_id=route_id,
                profile_id="fixture", profile_version=profile_version,
                state=state, target=target, fact_ids=[], trace=[],
                document_version=1, confirmation=None,
                created_at="2026-10-11T12:00:00+00:00", submitted_at=None,
            ))
        self.apps[key] = {
            "application_id": application_id, "job_id": job_id, "route_id": route_id,
            "requisition": requisition,
        }
        if key == "external-report":
            report = record_external_application_report(
                self.store, "fixture", application_id,
                "external:private-capture-2", "PRIVATE-CAPTURE-REQUEST-ID-2",
                "a" * 64, "REFERRAL", "2026-10-01T21:30:00Z",
                "https://jobs.example.test/apply/external-report?token="
                "SYNTHETIC_TRACKING_SECRET_URL",
                job_id, "APPLICATION_URL",
            )
            self.assertEqual(report["created"], True)
            with self.store.engine.begin() as connection:
                rows = list(connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == identity(
                        "application-tracking", "fixture", application_id),
                )).mappings())
                for row in rows:
                    payload = dict(row["payload"])
                    if row["action"] == "EXTERNAL_APPLICATION_REPORTED":
                        payload["token"] = "SYNTHETIC_TRACKING_SECRET_PAYLOAD"
                        connection.execute(update(m.audit).where(
                            m.audit.c.id == row["id"]).values(payload=payload))
        if status is not None:
            set_application_pipeline_status(
                self.store, "fixture", application_id, status, request_id)

    def _seed_other_profile_tracking(self):
        profile_version = self.store.profile("other-profile")["version"]
        job_id = "job-other"
        route_id = "route-other"
        application_id = identity(job_id, "other-profile")
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert().values(
                id=job_id, company_id="company-1", requisition="REQ-OTHER",
                title="Other role", description="Other", skills=[], location="Remote",
                remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.routes.insert().values(
                id=route_id, job_id=job_id, company_id="company-1",
                provider="fixture", tenant="other", requisition="REQ-OTHER",
                url="https://jobs.example.test/apply/other",
            ))
            connection.execute(m.matches.insert().values(
                id="match-other", job_id=job_id, profile_id="other-profile",
                profile_version=profile_version, score=50.0, missing=[],
                components={},
            ))
            connection.execute(m.applications.insert().values(
                id=application_id, job_id=job_id, route_id=route_id,
                profile_id="other-profile", profile_version=profile_version,
                state="PREPARED", target="MOCK", fact_ids=[], trace=[],
                document_version=1, confirmation=None,
                created_at="2026-10-11T12:00:00+00:00", submitted_at=None,
            ))
        set_application_pipeline_status(
            self.store, "other-profile", application_id, "APPLIED", "other-request")
        self.other_application_id = application_id

    def _restore(self, store, backup, profile_id, label):
        root = self.root / f"restore-{label}"
        root.mkdir()
        plan = build_restore_plan(backup, profile_id)
        apply_profile_restore(store, plan, root, f"restore-request-{label}")
        return profile_id

    def _restored_applications(self, store, profile_id):
        with store.engine.connect() as connection:
            rows = connection.execute(select(
                m.applications.c.id, m.applications.c.job_id,
                m.applications.c.route_id, m.applications.c.state,
                m.applications.c.target, m.applications.c.profile_id,
                m.jobs.c.requisition, m.jobs.c.title,
            ).select_from(m.applications.join(
                m.jobs, m.jobs.c.id == m.applications.c.job_id,
            )).where(
                m.applications.c.profile_id == profile_id,
            )).mappings().all()
        return {
            row["title"].removeprefix("Synthetic Role "): dict(row)
            for row in rows
        }

    def test_round_trip_preserves_durable_tracking_and_closes_duplicate_gate(self):
        backup = self.backup
        self.assertEqual(backup["schema_version"], 2)
        tracking = backup["application_tracking"]
        self.assertEqual(len(tracking), 6)
        expected_common = {"id", "application_id", "action", "sequence", "timestamp"}
        for event in tracking:
            if event["action"] == "APPLICATION_PIPELINE_STATUS":
                self.assertEqual(set(event), expected_common | {"status", "attribution"})
            else:
                self.assertEqual(set(event), expected_common | {
                    "source", "applied_at", "application_url",
                })
        serialized = json.dumps(backup)
        for marker in (
                "PRIVATE-CAPTURE-REQUEST-ID-2",
                "SYNTHETIC_TRACKING_SECRET_URL",
                "SYNTHETIC_TRACKING_SECRET_PAYLOAD",
                self.other_application_id):
            self.assertNotIn(marker, serialized)
        external = next(event for event in tracking
                        if event["action"] == "EXTERNAL_APPLICATION_REPORTED")
        self.assertEqual(external["source"], "REFERRAL")
        self.assertEqual(
            external["application_url"], "https://jobs.example.test/apply/external-report")
        self.assertNotIn("request_id", external)

        preview = preview_profile_restore(backup)
        self.assertEqual(preview["counts"]["application_tracking"], 6)

        target = self._new_store("restored")
        restored_profile = self._restore(target, backup, "restored-profile", "first")
        apps = self._restored_applications(target, restored_profile)
        applied = apps["applied-status"]
        external_app = apps["external-report"]
        later = apps["later-status"]
        saved = apps["saved-status"]
        alias = apps["alias-route"]
        self.assertEqual(applied["state"], "REVIEW_REQUIRED")
        self.assertEqual(external_app["target"], "EXTERNAL_REPORTED")
        self.assertEqual(external_app["state"], "REVIEW_REQUIRED")

        applied_tracking = read_application_tracking(
            target, restored_profile, applied["id"])
        self.assertEqual(applied_tracking["status"], "APPLIED")
        self.assertEqual(applied_tracking["attribution"], "USER_REPORTED")
        self.assertEqual(
            [(event["type"], event.get("status"))
             for event in applied_tracking["history"]],
            [("status", "APPLIED")],
        )

        external_tracking = read_application_tracking(
            target, restored_profile, external_app["id"])
        self.assertEqual(external_tracking["status"], "APPLIED")
        self.assertEqual(external_tracking["attribution"], "EXTERNAL_USER_REPORTED")
        report = external_tracking["external_reports"][0]
        self.assertEqual(report["source"], "REFERRAL")
        self.assertEqual(report["applied_at"], "2026-10-01T21:30:00.000000+00:00")
        self.assertEqual(
            report["application_url"], "https://jobs.example.test/apply/external-report")
        self.assertNotIn("PRIVATE-CAPTURE", json.dumps(external_tracking))

        self.assertEqual(read_application_tracking(
            target, restored_profile, later["id"])["status"], "OFFER")
        self.assertEqual(read_application_tracking(
            target, restored_profile, saved["id"])["status"], "SAVED")
        self.assertEqual(read_application_tracking(
            target, restored_profile, alias["id"])["history"], [])

        with target.engine.connect() as connection:
            rows = connection.execute(select(m.audit).where(
                m.audit.c.entity_id.in_([
                    identity("application-tracking", restored_profile, row["id"])
                    for row in apps.values()
                ]),
            )).mappings().all()
            actions = {(row["entity_id"], row["action"]) for row in rows}
            self.assertIn((
                identity("application-tracking", restored_profile, applied["id"]),
                "APPLICATION_PIPELINE_STATUS"), actions)
            self.assertIn((
                identity("application-tracking", restored_profile, external_app["id"]),
                "EXTERNAL_APPLICATION_REPORTED"), actions)
            self.assertNotIn("SYNTHETIC_TRACKING_SECRET", json.dumps(
                [dict(row) for row in rows], default=str))
            # The pending auto-submit facts query reads these canonical rows.
            statuses = {
                row["payload"].get("status")
                for row in rows
                if row["action"] == "APPLICATION_PIPELINE_STATUS"
            }
            self.assertTrue(statuses & APPLIED_PIPELINE_STATUSES)

            for key, expected in (
                    ("applied-status", True),
                    ("external-report", True),
                    ("later-status", True),
                    ("saved-status", False),
                    ("alias-route", True),
                    ("shared-route", True)):
                app = apps[key]
                job = dict(connection.execute(select(m.jobs).where(
                    m.jobs.c.id == app["job_id"])).mappings().one())
                self.assertEqual(
                    _duplicate_submission_exists(connection, app, job), expected, key)
            self.assertTrue(has_applied_tracking_evidence(
                connection, restored_profile, applied["id"]))
            self.assertFalse(has_applied_tracking_evidence(
                connection, restored_profile, saved["id"]))

        recovered = export_profile_backup(target, restored_profile)
        self.assertEqual(recovered["schema_version"], 2)
        self.assertEqual(len(recovered["application_tracking"]), 6)
        self.assertTrue({
            event["application_id"] for event in recovered["application_tracking"]
        }.isdisjoint({row["application_id"] for row in backup["application_tracking"]}))
        self.assertEqual(preview_profile_restore(recovered)["counts"]["application_tracking"], 6)

        second = self._new_store("restored-again")
        second_profile = self._restore(
            second, recovered, "restored-again-profile", "second")
        second_apps = self._restored_applications(second, second_profile)
        self.assertEqual(read_application_tracking(
            second, second_profile,
            second_apps["later-status"]["id"])["status"], "OFFER")
        self.assertEqual(read_application_tracking(
            second, second_profile,
            second_apps["external-report"]["id"])["attribution"],
            "EXTERNAL_USER_REPORTED")
        self.assertEqual(export_profile_backup(self.store, "fixture"), backup)

    def test_legacy_v1_backup_restores_without_tracking_evidence_and_stays_safe(self):
        old = copy.deepcopy(self.backup)
        old["schema_version"] = 1
        old.pop("application_tracking")
        preview = preview_profile_restore(old)
        self.assertEqual(preview["counts"]["application_tracking"], 0)
        self.assertIn("APPLICATION_TRACKING_NOT_RESTORED", preview["warnings"])
        self.assertIn("application_tracking_evidence", preview["omitted_sections"])

        target = self._new_store("legacy-v1")
        restored_profile = self._restore(
            target, old, "legacy-v1-profile", "legacy-v1")
        apps = self._restored_applications(target, restored_profile)
        self.assertEqual(
            {row["state"] for row in apps.values()}, {"SUBMISSION_UNCONFIRMED"})
        self.assertEqual(apps["external-report"]["target"], "EXTERNAL_REPORTED")
        self.assertEqual(read_application_tracking(
            target, restored_profile, apps["applied-status"]["id"])["history"], [])
        with target.engine.connect() as connection:
            for key in ("applied-status", "external-report", "saved-status",
                        "alias-route"):
                app = apps[key]
                job = dict(connection.execute(select(m.jobs).where(
                    m.jobs.c.id == app["job_id"])).mappings().one())
                self.assertTrue(
                    _duplicate_submission_exists(connection, app, job), key)
        recovered = export_profile_backup(target, restored_profile)
        self.assertEqual(recovered["schema_version"], 2)
        self.assertEqual(recovered["application_tracking"], [])
        self.assertTrue(all(
            row["state"] == "SUBMISSION_UNCONFIRMED"
            for row in recovered["applications"]))

    def test_unsupported_schema_and_missing_tracking_fail_closed(self):
        for version in (0, 3, True, "2"):
            payload = copy.deepcopy(self.backup)
            payload["schema_version"] = version
            with self.subTest(version=version), self.assertRaises(ProfileRestoreError):
                preview_profile_restore(payload)

        missing = copy.deepcopy(self.backup)
        missing.pop("application_tracking")
        with self.assertRaises(ProfileRestoreError) as caught:
            preview_profile_restore(missing)
        self.assertEqual(caught.exception.code, "RESTORE_TRACKING_INVALID")

        ambiguous = copy.deepcopy(self.backup)
        ambiguous["applications"][0]["state"] = "MYSTERY"
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(ambiguous)

        ambiguous_target = copy.deepcopy(self.backup)
        ambiguous_target["applications"][0]["target"] = "ELSEWHERE"
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(ambiguous_target)

        non_list = copy.deepcopy(self.backup)
        non_list["application_tracking"] = {}
        with self.assertRaises(ProfileRestoreError):
            preview_profile_restore(non_list)

    def test_forged_or_out_of_scope_tracking_evidence_is_rejected(self):
        status_index = next(
            index for index, event in enumerate(self.backup["application_tracking"])
            if event["action"] == "APPLICATION_PIPELINE_STATUS")
        external_index = next(
            index for index, event in enumerate(self.backup["application_tracking"])
            if event["action"] == "EXTERNAL_APPLICATION_REPORTED")
        mutations = []
        forged = copy.deepcopy(self.backup)
        forged["application_tracking"][status_index]["application_id"] = "missing-app"
        mutations.append(forged)
        forged = copy.deepcopy(self.backup)
        forged["application_tracking"][status_index]["profile_id"] = "foreign-profile"
        mutations.append(forged)
        forged = copy.deepcopy(self.backup)
        forged["application_tracking"][status_index]["action"] = "APPLICATION_NOTE"
        mutations.append(forged)
        forged = copy.deepcopy(self.backup)
        forged["application_tracking"][status_index]["status"] = "HIRED"
        mutations.append(forged)
        forged = copy.deepcopy(self.backup)
        forged["application_tracking"][status_index]["status"] = 1
        mutations.append(forged)
        forged = copy.deepcopy(self.backup)
        forged["application_tracking"][status_index]["attribution"] = "ROBOT"
        mutations.append(forged)
        for value in (["USER_REPORTED"], {"attribution": "USER_REPORTED"}):
            forged = copy.deepcopy(self.backup)
            forged["application_tracking"][status_index]["attribution"] = value
            mutations.append(forged)
        forged = copy.deepcopy(self.backup)
        forged["application_tracking"][external_index]["source"] = "EMAIL"
        mutations.append(forged)
        for value in (["MANUAL"], {"source": "MANUAL"}):
            forged = copy.deepcopy(self.backup)
            forged["application_tracking"][external_index]["source"] = value
            mutations.append(forged)
        for value in ("2026-10-01T21:30:00", "2999-01-01T00:00:00Z", 123):
            forged = copy.deepcopy(self.backup)
            forged["application_tracking"][external_index]["applied_at"] = value
            mutations.append(forged)
        forged = copy.deepcopy(self.backup)
        forged["application_tracking"][external_index]["timestamp"] = "2026-10-01T21:30:00"
        mutations.append(forged)
        forged = copy.deepcopy(self.backup)
        forged["application_tracking"][external_index]["application_url"] = (
            "https://jobs.example.test/apply/external-report?token=FORGED")
        mutations.append(forged)
        for value in (-1, True, 1_000_001):
            forged = copy.deepcopy(self.backup)
            forged["application_tracking"][external_index]["sequence"] = value
            mutations.append(forged)
        forged = copy.deepcopy(self.backup)
        forged["application_tracking"][external_index]["secret"] = "PRIVATE"
        mutations.append(forged)
        forged = copy.deepcopy(self.backup)
        forged["application_tracking"][external_index].pop("source")
        mutations.append(forged)
        forged = copy.deepcopy(self.backup)
        forged["application_tracking"][1]["id"] = (
            forged["application_tracking"][0]["id"])
        mutations.append(forged)
        forged = copy.deepcopy(self.backup)
        same_application = {}
        for event in forged["application_tracking"]:
            key = event["application_id"]
            if key in same_application:
                event["sequence"] = same_application[key]
                break
            same_application[key] = event["sequence"]
        mutations.append(forged)
        for forged in mutations:
            with self.subTest(evidence=forged["application_tracking"]):
                with self.assertRaises(ProfileRestoreError):
                    preview_profile_restore(forged)

        # The persistence restore path revalidates a caller-supplied plan.
        plan = build_restore_plan(self.backup, "forged-plan-target")
        target = self._new_store("forged-target")
        for action, field, value in (
                ("APPLICATION_PIPELINE_STATUS", "application_id", "missing-app"),
                ("APPLICATION_PIPELINE_STATUS", "status", "HIRED"),
                ("APPLICATION_PIPELINE_STATUS", "attribution", ["USER_REPORTED"]),
                ("APPLICATION_PIPELINE_STATUS", "attribution", {"bad": 1}),
                ("EXTERNAL_APPLICATION_REPORTED", "source", ["MANUAL"]),
                ("EXTERNAL_APPLICATION_REPORTED", "source", {"bad": 1})):
            forged_plan = copy.deepcopy(plan)
            event = next(
                row for row in forged_plan["history"]["application_tracking"]
                if row["action"] == action)
            event[field] = value
            with self.subTest(plan_action=action, plan_field=field):
                with self.assertRaises(PersistenceProfileRestoreError):
                    apply_profile_restore(
                        target, forged_plan, self.root / "forged-files",
                        f"forged-plan-{action}-{field}")
        self.assertEqual(target.profiles(), [])

    def test_filtered_unsafe_application_drops_its_tracking_as_omitted_history(self):
        backup = copy.deepcopy(self.backup)
        target_app = self.apps["saved-status"]
        unsafe = "https://jobs.example.test/session/private-placeholder"
        route = next(row for row in backup["application_routes"]
                     if row["id"] == target_app["route_id"])
        application = next(row for row in backup["applications"]
                           if row["id"] == target_app["application_id"])
        route["url"] = unsafe
        application["application_url"] = unsafe
        preview = preview_profile_restore(backup)
        self.assertEqual(preview["counts"]["application_tracking"], 5)
        self.assertIn(
            "application_tracking_without_safe_applications",
            preview["omitted_sections"])

    def test_submission_duplicate_check_fails_closed_on_malformed_tracking(self):
        target = self._new_store("malformed")
        restored_profile = self._restore(
            target, self.backup, "malformed-profile", "malformed")
        apps = self._restored_applications(target, restored_profile)
        app = apps["saved-status"]
        with target.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id="malformed-tracking-evidence",
                entity_id=identity(
                    "application-tracking", restored_profile, app["id"]),
                action="APPLICATION_PIPELINE_STATUS",
                payload={"sequence": 100, "status": "CORRUPT"},
                timestamp="2026-10-11T12:00:00+00:00",
            ))
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == app["job_id"])).mappings().one())
            self.assertTrue(_duplicate_submission_exists(connection, app, job))
            self.assertTrue(has_applied_tracking_evidence(
                connection, restored_profile, app["id"]))


if __name__ == "__main__":
    unittest.main()
