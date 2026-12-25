"""Synthetic resume-version outcome observations retain exact reported lineage."""

import os
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import delete, inspect, select, text, update

from packages.persistence import models as m
from packages.persistence.resume_outcomes import bindings, events, revisions
from packages.persistence.store import Store
from services.tracking.resume_outcomes import (
    ResumeOutcomeNotReal,
    analyze_resume_outcomes,
    read_resume_outcome_record,
    record_observed_outcome,
    report_submitted_resume_version,
)
from tests.integration import test_document_generation_audit as fixture


class ResumeOutcomeObservationTests(unittest.TestCase):
    _client = fixture.DocumentGenerationAuditTests._client
    tearDown = fixture.DocumentGenerationAuditTests.tearDown

    def setUp(self):
        fixture.DocumentGenerationAuditTests.setUp(self)
        # Outcomes are recorded only for real applications; the fixture starts as practice.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id).values(target="REAL"))

    def _new_store(self):
        """Exercise the deployed migration path, not metadata.create_all."""
        self.database_url = f"sqlite:///{(self.root / 'history.db').as_posix()}"
        config = Config("alembic.ini")
        config.set_main_option("sqlalchemy.url", self.database_url.replace("%", "%%"))
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.database_url}):
            command.upgrade(config, "head")
        return Store(self.database_url)

    def resume_document(self):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == "resume",
            )).mappings().one()

    def bind(self, request_id="bind-1"):
        return report_submitted_resume_version(
            self.store, "fixture", self.application_id,
            self.resume_document()["id"], "2026-11-01T10:00:00+00:00", request_id,
        )

    def second_application_resume_document(self, label="second"):
        """Copy one immutable resume artifact into a distinct application scope."""
        second_application_id = f"resume-outcome-{label}-application"
        second_job_id = f"resume-outcome-{label}-job"
        second_document_id = f"resume-outcome-{label}-document"
        base_document_id = self.resume_document()["id"]
        with self.store.engine.begin() as connection:
            application = dict(connection.execute(select(m.applications).where(
                m.applications.c.id == self.application_id)).mappings().one())
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == application["job_id"])).mappings().one())
            job["id"] = second_job_id
            job["requisition"] = f"{job['requisition']}-{label}"
            connection.execute(m.jobs.insert().values(**job))

            application["id"] = second_application_id
            application["job_id"] = second_job_id
            application["document_version"] = 2
            connection.execute(m.applications.insert().values(**application))

            document = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == base_document_id)).mappings().one())
            document["id"] = second_document_id
            document["application_id"] = second_application_id
            document["version"] = 2
            document["sha256"] = {
                **document["sha256"], "docx": "b" * 64, "pdf": "c" * 64,
            }
            connection.execute(m.documents.insert().values(**document))
        return second_application_id, second_document_id

    def alternative_resume_document(self, label="alternative"):
        """Add a distinct immutable resume revision to the same application."""
        document = dict(self.resume_document())
        document["id"] = f"resume-outcome-{label}-resume"
        document["version"] = document["version"] + 1
        document["sha256"] = {**document["sha256"], "txt": "d" * 64}
        with self.store.engine.begin() as connection:
            connection.execute(m.documents.insert().values(**document))
        return document

    def test_same_resume_variant_aggregates_across_applications(self):
        first = self.bind()
        second_application_id, second_document_id = self.second_application_resume_document()
        second = report_submitted_resume_version(
            self.store, "fixture", second_application_id, second_document_id,
            "2026-11-01T10:00:00+00:00", "bind-second",
        )
        self.assertNotEqual(first["document_id"], second["document_id"])
        self.assertEqual(first["variant_id"], second["variant_id"])
        record_observed_outcome(self.store, "fixture", self.application_id,
                                "RESPONSE", "2026-11-02T10:00:00+00:00", "response-first")
        record_observed_outcome(self.store, "fixture", second_application_id,
                                "SCREEN", "2026-11-03T10:00:00+00:00", "screen-second")

        analysis = analyze_resume_outcomes(self.store, "fixture")
        self.assertEqual(len(analysis["versions"]), 1)
        variant = analysis["versions"][0]
        self.assertEqual(variant["variant_id"], first["variant_id"])
        self.assertTrue(variant["label"].startswith("Resume variant "))
        self.assertEqual(variant["variant_identity"], "TEXT_SHA256")
        self.assertEqual(variant["sample_size"], 2)
        self.assertEqual(variant["counts"]["response"], 1)
        self.assertEqual(variant["counts"]["screen"], 1)
        self.assertEqual(variant["document_versions"], [1, 2])
        self.assertEqual(analysis["sample_size"], 2)

    def test_distinct_resume_text_variants_have_distinct_labels(self):
        first = self.bind()
        second_application_id, second_document_id = self.second_application_resume_document("distinct")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == second_document_id).values(
                    sha256={"txt": "e" * 64}))
        second = report_submitted_resume_version(
            self.store, "fixture", second_application_id, second_document_id,
            "2026-11-01T10:00:00+00:00", "bind-distinct",
        )
        self.assertNotEqual(first["variant_id"], second["variant_id"])
        analysis = analyze_resume_outcomes(self.store, "fixture")
        self.assertEqual(len(analysis["versions"]), 2)
        labels = [variant["label"] for variant in analysis["versions"]]
        self.assertEqual(len(set(labels)), 2)
        self.assertTrue(all(label.startswith("Resume variant ") for label in labels))
        self.assertNotIn("e" * 64, str(analysis))

    def test_exact_version_and_observations_survive_reprepare_and_restart(self):
        original = self.resume_document()
        bound = self.bind()
        self.assertEqual(bound["document_id"], original["id"])
        self.assertEqual(bound["document_version"], original["version"])
        self.assertEqual(self.bind(), bound)

        record_observed_outcome(self.store, "fixture", self.application_id,
                                "RESPONSE", "2026-11-02T10:00:00+00:00", "response-1")
        record_observed_outcome(self.store, "fixture", self.application_id,
                                "SCREEN", "2026-11-03T10:00:00+00:00", "screen-1")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id).values(document_version=99))
            connection.execute(update(m.documents).where(
                m.documents.c.id == original["id"]).values(version=99))
            connection.execute(delete(m.documents).where(m.documents.c.id == original["id"]))

        before = analyze_resume_outcomes(self.store, "fixture",
                                         "2026-11-01T00:00:00+00:00",
                                         "2026-11-04T00:00:00+00:00")
        self.assertEqual(before["sample_size"], 1)
        self.assertEqual(before["versions"][0]["document_versions"], [original["version"]])
        self.assertEqual(before["versions"][0]["counts"], {
            "response": 1, "screen": 1, "interview": 0,
            "offer": 0, "rejected": 0, "withdrawn": 0,
        })
        self.assertEqual(before["versions"][0]["unknown"], {
            "response": 0, "screen": 0, "interview": 1,
            "offer": 1, "rejected": 1, "withdrawn": 1,
        })
        self.assertEqual(before["totals"]["counts"], before["versions"][0]["counts"])
        self.assertEqual(before["totals"]["rates"],
                         {"response": None, "screen": None, "interview": None,
                          "offer": None, "rejected": None, "withdrawn": None})
        self.assertEqual(before["interpretation"], "OBSERVATIONAL")
        self.assertEqual(before["warnings"], ["SELECTION_BIAS", "SPARSE_SAMPLE"])
        self.assertEqual(before["versions"][0]["warnings"], ["SPARSE_SAMPLE"])

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.store.bind_workspace_mode("FIXTURE")
        self.client = self._client()
        self.assertEqual(analyze_resume_outcomes(self.store, "fixture",
                         "2026-11-01T00:00:00+00:00", "2026-11-04T00:00:00+00:00"), before)

    def test_duplicate_outcome_is_idempotent_and_conflicts_on_changed_content(self):
        self.bind()
        first = record_observed_outcome(self.store, "fixture", self.application_id,
                                        "INTERVIEW", "2026-11-03T10:00:00+00:00", "event-1")
        self.assertEqual(record_observed_outcome(self.store, "fixture", self.application_id,
                         "INTERVIEW", "2026-11-03T10:00:00+00:00", "event-1"), first)
        with self.assertRaises(ValueError):
            record_observed_outcome(self.store, "fixture", self.application_id,
                                    "REJECTED", "2026-11-03T10:00:00+00:00", "event-1")
        with self.assertRaises(ValueError):
            report_submitted_resume_version(self.store, "fixture", self.application_id,
                                            self.resume_document()["id"],
                                            "2026-11-02T10:00:00+00:00", "bind-2")
        summary = analyze_resume_outcomes(self.store, "fixture")
        self.assertEqual(summary["versions"][0]["counts"]["interview"], 1)

    def test_utc_spellings_are_canonical_at_inclusive_microsecond_window_edges(self):
        binding = report_submitted_resume_version(
            self.store, "fixture", self.application_id, self.resume_document()["id"],
            "2026-11-01T10:00:00Z", "binding-utc-z",
        )
        self.assertEqual(binding["reported_at"], "2026-11-01T10:00:00.000000+00:00")
        event = record_observed_outcome(
            self.store, "fixture", self.application_id, "RESPONSE",
            "2026-11-02T10:00:00.000001Z", "response-utc-z",
        )
        self.assertEqual(event["observed_at"], "2026-11-02T10:00:00.000001+00:00")

        exact = analyze_resume_outcomes(
            self.store, "fixture", "2026-11-01T10:00:00Z",
            "2026-11-02T10:00:00.000001Z",
        )
        self.assertEqual(exact["sample_size"], 1)
        self.assertEqual(exact["totals"]["counts"]["response"], 1)
        before = analyze_resume_outcomes(
            self.store, "fixture", until="2026-11-02T10:00:00Z",
        )
        self.assertEqual(before["totals"]["counts"]["response"], 0)

    def test_rates_need_a_minimum_sample_and_at_least_one_report(self):
        self.bind()
        record_observed_outcome(self.store, "fixture", self.application_id,
                                "RESPONSE", "2026-11-02T10:00:00+00:00", "response")
        for number in range(2, 6):
            sparse = analyze_resume_outcomes(self.store, "fixture")
            self.assertIsNone(sparse["totals"]["rates"]["response"])
            self.assertIsNone(sparse["versions"][0]["rates"]["response"])
            application_id, document_id = self.second_application_resume_document(str(number))
            report_submitted_resume_version(
                self.store, "fixture", application_id, document_id,
                "2026-11-01T10:00:00+00:00", f"bind-{number}")

        eligible = analyze_resume_outcomes(self.store, "fixture")
        self.assertEqual(eligible["sample_size"], 5)
        self.assertEqual(eligible["minimum_rate_sample_size"], 5)
        self.assertEqual(eligible["warnings"], ["SELECTION_BIAS"])
        for metrics in (eligible["totals"], eligible["versions"][0]):
            self.assertEqual(metrics["rates"], {
                "response": 0.2, "screen": None, "interview": None,
                "offer": None, "rejected": None, "withdrawn": None,
            })

    def test_offer_rejection_and_withdrawal_are_counted_separately(self):
        self.bind()
        second_application_id, second_document_id = self.second_application_resume_document()
        report_submitted_resume_version(
            self.store, "fixture", second_application_id, second_document_id,
            "2026-11-01T10:00:00+00:00", "bind-second",
        )
        record_observed_outcome(self.store, "fixture", self.application_id,
                                "OFFER", "2026-11-02T10:00:00+00:00", "offer")
        record_observed_outcome(self.store, "fixture", self.application_id,
                                "REJECTED", "2026-11-03T10:00:00+00:00", "rejected")
        record_observed_outcome(self.store, "fixture", second_application_id,
                                "WITHDRAWN", "2026-11-04T10:00:00+00:00", "withdrawn")

        analysis = analyze_resume_outcomes(self.store, "fixture")
        expected_categories = {
            "response", "screen", "interview", "offer", "rejected", "withdrawn",
        }
        self.assertEqual(set(analysis["totals"]["counts"]), expected_categories)
        self.assertNotIn("outcome", analysis["totals"]["counts"])
        self.assertEqual(analysis["sample_size"], 2)
        self.assertEqual(analysis["totals"]["counts"], {
            "response": 0, "screen": 0, "interview": 0,
            "offer": 1, "rejected": 1, "withdrawn": 1,
        })
        self.assertEqual(analysis["totals"]["unknown"], {
            "response": 2, "screen": 2, "interview": 2,
            "offer": 1, "rejected": 1, "withdrawn": 1,
        })
        self.assertEqual(analysis["totals"]["rates"], {
            "response": None, "screen": None, "interview": None,
            "offer": None, "rejected": None, "withdrawn": None,
        })
        variant = analysis["versions"][0]
        self.assertEqual(variant["sample_size"], 2)
        self.assertEqual(variant["counts"], analysis["totals"]["counts"])
        self.assertEqual(variant["unknown"], analysis["totals"]["unknown"])

        response = self.client.get("/profiles/fixture/resume-outcomes")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["totals"]["counts"], {
            "response": 0, "screen": 0, "interview": 0,
            "offer": 1, "rejected": 1, "withdrawn": 1,
        })
        self.assertEqual(response.json()["interpretation"], "OBSERVATIONAL")
        self.assertEqual(response.json()["warnings"], ["SELECTION_BIAS", "SPARSE_SAMPLE"])

    def test_future_observations_are_rejected_without_history(self):
        base = f"/profiles/fixture/applications/{self.application_id}/resume-outcomes"
        future = "2999-01-01T00:00:00+00:00"
        rejected = self.client.post(base + "/binding", json={
            "document_id": self.resume_document()["id"],
            "reported_at": future, "request_id": "future-binding"})
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(analyze_resume_outcomes(self.store, "fixture")["sample_size"], 0)

        self.bind()
        rejected = self.client.post(base + "/events", json={
            "kind": "OFFER", "observed_at": future, "request_id": "future-offer"})
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(analyze_resume_outcomes(self.store, "fixture")
                         ["totals"]["counts"]["offer"], 0)

    def test_rows_stored_without_microseconds_still_replay_and_meet_inclusive_bounds(self):
        bound = self.bind()
        observed = record_observed_outcome(self.store, "fixture", self.application_id,
                                           "RESPONSE", "2026-11-02T10:00:00+00:00", "legacy")
        with self.store.engine.begin() as connection:
            connection.execute(update(bindings).values(reported_at="2026-11-01T10:00:00+00:00"))
            connection.execute(update(events).values(observed_at="2026-11-02T10:00:00+00:00"))

        replayed = self.bind()
        self.assertEqual(replayed["document_id"], bound["document_id"])
        self.assertEqual(replayed["reported_at"], "2026-11-01T10:00:00.000000+00:00")
        self.assertEqual(record_observed_outcome(
            self.store, "fixture", self.application_id, "RESPONSE",
            "2026-11-02T10:00:00Z", "legacy"), observed)
        exact = analyze_resume_outcomes(self.store, "fixture",
                                        "2026-11-01T10:00:00Z", "2026-11-02T10:00:00Z")
        self.assertEqual(exact["sample_size"], 1)
        self.assertEqual(exact["totals"]["counts"]["response"], 1)
        at_event = analyze_resume_outcomes(self.store, "fixture", since="2026-11-01T10:00:00Z")
        self.assertEqual(at_event["sample_size"], 1)

    def test_saved_reports_read_back_per_application_without_crossing_profiles(self):
        base = f"/profiles/fixture/applications/{self.application_id}/resume-outcomes"
        unreported = self.client.get(base)
        self.assertEqual(unreported.status_code, 200, unreported.text)
        self.assertIsNone(unreported.json()["binding"])
        self.assertEqual(unreported.json()["events"], [])

        bound = self.bind()
        self.assertEqual(self.client.get(base).json()["events"], [])
        for kind, observed_at, request_id in (
            ("SCREEN", "2026-11-03T10:00:00Z", "screen"),
            ("RESPONSE", "2026-11-02T10:00:00Z", "response"),
        ):
            record_observed_outcome(self.store, "fixture", self.application_id,
                                    kind, observed_at, request_id)
        saved = self.client.get(base).json()
        self.assertEqual(saved["binding"]["document_id"], bound["document_id"])
        self.assertEqual(saved["binding"]["attribution"], "USER_REPORTED")
        self.assertEqual([event["kind"] for event in saved["events"]], ["RESPONSE", "SCREEN"])
        self.assertNotIn("sha256", str(saved))
        self.assertNotIn("request_id", str(saved))

        foreign = self.client.get(base.replace("/fixture/", "/other/", 1))
        self.assertEqual(foreign.status_code, 404)
        self.assertNotIn(bound["document_id"], foreign.text)
        missing = self.client.get("/profiles/fixture/applications/absent/resume-outcomes")
        self.assertEqual(missing.status_code, 404)

    def test_foreign_profile_and_nonresume_document_cannot_be_bound_or_read(self):
        with self.store.engine.connect() as connection:
            cover_letter = connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == "cover-letter",
            )).mappings().one()
        for profile_id, document_id in (
            ("other", self.resume_document()["id"]),
            ("fixture", cover_letter["id"]),
        ):
            with self.assertRaises((LookupError, ValueError)):
                report_submitted_resume_version(self.store, profile_id,
                    self.application_id, document_id, "2026-11-01T10:00:00+00:00", "bad")
        self.bind()
        self.assertEqual(analyze_resume_outcomes(self.store, "other")["sample_size"], 0)
        with self.assertRaises((LookupError, ValueError)):
            record_observed_outcome(self.store, "other", self.application_id,
                                    "OFFER", "2026-11-03T10:00:00+00:00", "foreign")

    def test_unbound_and_invalid_observations_leave_no_history(self):
        with self.assertRaises(LookupError):
            record_observed_outcome(self.store, "fixture", self.application_id,
                                    "RESPONSE", "2026-11-02T10:00:00+00:00", "early")
        for kind, timestamp in (
            ("PROVIDER_CONFIRMED", "2026-11-02T10:00:00+00:00"),
            ("RESPONSE", "2026-11-02T10:00:00"),
        ):
            with self.assertRaises(ValueError):
                record_observed_outcome(self.store, "fixture", self.application_id,
                                        kind, timestamp, "invalid")
        self.assertEqual(analyze_resume_outcomes(self.store, "fixture")["sample_size"], 0)

    def test_empty_aggregation_is_distinct_from_a_bound_zero_outcome_sample(self):
        """No reported version has no denominator; a reported version has a zero-count sample."""
        empty = self.client.get("/profiles/fixture/resume-outcomes")
        self.assertEqual(empty.status_code, 200, empty.text)
        self.assertEqual(empty.json(), analyze_resume_outcomes(self.store, "fixture"))
        self.assertEqual(empty.json()["sample_size"], 0)
        self.assertEqual(empty.json()["versions"], [])
        self.assertEqual(empty.json()["totals"]["counts"],
                         {"response": 0, "screen": 0, "interview": 0,
                          "offer": 0, "rejected": 0, "withdrawn": 0})
        self.assertEqual(empty.json()["totals"]["unknown"],
                         {"response": 0, "screen": 0, "interview": 0,
                          "offer": 0, "rejected": 0, "withdrawn": 0})
        self.assertEqual(empty.json()["totals"]["rates"],
                         {"response": None, "screen": None, "interview": None,
                          "offer": None, "rejected": None, "withdrawn": None})

        self.bind()
        zero_outcomes = self.client.get("/profiles/fixture/resume-outcomes").json()
        self.assertEqual(zero_outcomes["sample_size"], 1)
        self.assertEqual(len(zero_outcomes["versions"]), 1)
        self.assertEqual(zero_outcomes["totals"]["counts"], empty.json()["totals"]["counts"])
        self.assertEqual(zero_outcomes["totals"]["unknown"],
                         {"response": 1, "screen": 1, "interview": 1,
                          "offer": 1, "rejected": 1, "withdrawn": 1})
        self.assertEqual(zero_outcomes["totals"]["rates"], empty.json()["totals"]["rates"])
        self.assertNotEqual(zero_outcomes, empty.json())

    def test_windows_exclude_other_submissions_and_late_outcomes(self):
        self.bind()
        record_observed_outcome(self.store, "fixture", self.application_id,
                                "RESPONSE", "2026-11-05T10:00:00+00:00", "late")
        early = analyze_resume_outcomes(self.store, "fixture",
                                        "2026-11-01T00:00:00+00:00",
                                        "2026-11-04T00:00:00+00:00")
        self.assertEqual(early["versions"][0]["counts"]["response"], 0)
        self.assertEqual(early["versions"][0]["unknown"]["response"], 1)
        self.assertEqual(analyze_resume_outcomes(self.store, "fixture",
                         "2026-11-02T00:00:00+00:00")["sample_size"], 0)

    def test_api_binding_event_and_windowed_readback_are_observational(self):
        state_before = self.store.application(self.application_id)["state"]
        base = f"/profiles/fixture/applications/{self.application_id}/resume-outcomes"
        binding = {"document_id": self.resume_document()["id"],
                   "reported_at": "2026-11-01T10:00:00+00:00", "request_id": "binding-api"}
        created = self.client.post(base + "/binding", json=binding)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["document_id"], binding["document_id"])
        self.assertRegex(created.json()["variant_id"], r"^[a-f0-9]{64}$")
        self.assertEqual(created.json()["attribution"], "USER_REPORTED")
        self.assertEqual(self.client.post(base + "/binding", json=binding).json(), created.json())

        event = {"kind": "RESPONSE", "observed_at": "2026-11-02T10:00:00+00:00",
                 "request_id": "response-api"}
        observed = self.client.post(base + "/events", json=event)
        self.assertEqual(observed.status_code, 200, observed.text)
        self.assertEqual(observed.json()["kind"], "RESPONSE")
        self.assertEqual(self.client.post(base + "/events", json=event).json(), observed.json())
        self.assertEqual(self.client.post(base + "/events", json={
            **event, "kind": "SCREEN",
        }).status_code, 409)
        result = self.client.get("/profiles/fixture/resume-outcomes", params={
            "since": "2026-11-01T00:00:00+00:00",
            "until": "2026-11-03T00:00:00+00:00",
        })
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["sample_size"], 1)
        self.assertEqual(result.json()["totals"]["counts"]["response"], 1)
        self.assertEqual(result.json()["totals"]["unknown"]["interview"], 1)
        self.assertEqual(result.json()["interpretation"], "OBSERVATIONAL")
        self.assertEqual(self.store.application(self.application_id)["state"], state_before)

    def test_api_rejects_foreign_invalid_and_conflicting_observations(self):
        base = f"/profiles/fixture/applications/{self.application_id}/resume-outcomes"
        binding = {"document_id": self.resume_document()["id"],
                   "reported_at": "2026-11-01T10:00:00+00:00", "request_id": "binding-api"}
        before_binding = self.client.post(base + "/events", json={
            "kind": "RESPONSE", "observed_at": "2026-11-02T10:00:00+00:00",
            "request_id": "too-early",
        })
        self.assertEqual(before_binding.status_code, 404)
        foreign = self.client.post(base.replace("/fixture/", "/other/", 1) + "/binding",
                                   json=binding)
        self.assertEqual(foreign.status_code, 404)
        with self.store.engine.connect() as connection:
            cover_letter = connection.execute(select(m.documents.c.id).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == "cover-letter",
            )).scalar_one()
        invalid_document = self.client.post(base + "/binding", json={
            **binding, "document_id": cover_letter,
        })
        self.assertEqual(invalid_document.status_code, 422)
        self.assertEqual(self.client.post(base + "/binding", json=binding).status_code, 200)
        conflict = self.client.post(base + "/binding", json={
            **binding, "reported_at": "2026-11-01T11:00:00+00:00",
        })
        self.assertEqual(conflict.status_code, 409)
        invalid_kind = self.client.post(base + "/events", json={
            "kind": "PROVIDER_CONFIRMED", "observed_at": "2026-11-02T10:00:00+00:00",
            "request_id": "invalid-kind",
        })
        self.assertEqual(invalid_kind.status_code, 422)
        invalid_time = self.client.get("/profiles/fixture/resume-outcomes",
                                       params={"since": "2026-11-01T00:00:00"})
        self.assertEqual(invalid_time.status_code, 422)
        invalid_request = self.client.post(base + "/events", json={
            "kind": "SCREEN", "observed_at": "2026-11-02T10:00:00+00:00",
            "request_id": " padded ",
        })
        self.assertEqual(invalid_request.status_code, 422)
        self.assertEqual(self.client.get("/profiles/other/resume-outcomes").json()["sample_size"], 0)
        self.assertEqual(self.client.get("/profiles/fixture/resume-outcomes").json()["sample_size"], 1)

    def _set_target(self, target):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id).values(target=target))

    def test_practice_and_external_applications_are_refused_by_the_service(self):
        for target in ("MOCK", "EXTERNAL_REPORTED"):
            with self.subTest(target=target):
                self._set_target(target)
                document_id = self.resume_document()["id"]
                with self.assertRaises(ResumeOutcomeNotReal):
                    report_submitted_resume_version(
                        self.store, "fixture", self.application_id, document_id,
                        "2026-11-01T10:00:00+00:00", f"refused-{target}")
                with self.assertRaises(ResumeOutcomeNotReal):
                    record_observed_outcome(self.store, "fixture", self.application_id,
                                            "RESPONSE", "2026-11-02T10:00:00+00:00",
                                            f"refused-event-{target}")
                with self.assertRaises(ResumeOutcomeNotReal):
                    read_resume_outcome_record(self.store, "fixture", self.application_id)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(bindings)).mappings().all(), [])
            self.assertEqual(connection.execute(select(events)).mappings().all(), [])

    def test_reports_stored_before_an_application_became_practice_never_count(self):
        self.bind()
        record_observed_outcome(self.store, "fixture", self.application_id,
                                "RESPONSE", "2026-11-02T10:00:00+00:00", "before-practice")
        self._set_target("MOCK")
        analysis = analyze_resume_outcomes(self.store, "fixture")
        self.assertEqual(analysis["sample_size"], 0)
        self.assertEqual(analysis["totals"]["counts"]["response"], 0)
        self.assertEqual(analysis["versions"], [])

    def test_api_refuses_practice_applications_with_a_distinct_code(self):
        self._set_target("MOCK")
        base = f"/profiles/fixture/applications/{self.application_id}/resume-outcomes"
        responses = [
            self.client.post(base + "/binding", json={
                "document_id": self.resume_document()["id"],
                "reported_at": "2026-11-01T10:00:00+00:00", "request_id": "api-mock-binding"}),
            self.client.post(base + "/events", json={
                "kind": "RESPONSE", "observed_at": "2026-11-02T10:00:00+00:00",
                "request_id": "api-mock-event"}),
            self.client.get(base),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual(response.json()["detail"]["code"], "RESUME_OUTCOME_NOT_REAL")
        self.assertEqual(self.client.get("/profiles/fixture/resume-outcomes").json()["sample_size"], 0)

    def test_reports_can_be_corrected_and_retracted_preserving_history(self):
        original = self.resume_document()
        base = f"/profiles/fixture/applications/{self.application_id}/resume-outcomes"
        bound = self.bind()
        alternative = self.alternative_resume_document()
        self.assertEqual(bound["applied_on"], "2026-11-01")
        self.assertEqual(self.client.get(base).json()["binding"]["applied_on"], "2026-11-01")
        with self.store.engine.connect() as connection:
            binding_id = connection.execute(select(bindings.c.id).where(
                bindings.c.application_id == self.application_id)).scalar_one()

        observed = record_observed_outcome(
            self.store, "fixture", self.application_id, "INTERVIEW",
            "2026-11-03T10:00:00+00:00", "correctable-interview")
        self.assertRegex(observed["event_id"], r"^[a-f0-9]{64}$")
        event_id = observed["event_id"]
        saved = self.client.get(base).json()
        self.assertEqual([event["event_id"] for event in saved["events"]],
                         [observed["event_id"]])

        # Correcting the applied date moves the version between time windows.
        corrected_binding = self.client.patch(base + "/binding", json={
            "document_id": alternative["id"],
            "reported_at": "2026-11-02T00:00:00+00:00",
        })
        self.assertEqual(corrected_binding.status_code, 200, corrected_binding.text)
        payload = corrected_binding.json()
        self.assertEqual(payload["document_id"], alternative["id"])
        self.assertEqual(payload["document_version"], alternative["version"])
        self.assertEqual(payload["applied_on"], "2026-11-02")
        self.assertEqual(payload["reported_at"], "2026-11-02T00:00:00.000000+00:00")
        self.assertNotEqual(payload["variant_id"], bound["variant_id"])
        self.assertNotEqual(alternative["id"], original["id"])
        self.assertEqual(analyze_resume_outcomes(
            self.store, "fixture", "2026-11-01T00:00:00Z", "2026-11-01T23:59:59Z"
        )["sample_size"], 0)
        self.assertEqual(analyze_resume_outcomes(
            self.store, "fixture", "2026-11-02T00:00:00Z", "2026-11-03T23:59:59Z"
        )["sample_size"], 1)
        with self.store.engine.connect() as connection:
            binding_row = connection.execute(select(bindings).where(
                bindings.c.id == binding_id)).mappings().one()
            self.assertEqual(binding_row["revision"], 2)
            self.assertIsNone(binding_row["retracted_at"])
            revision_rows = list(connection.execute(select(revisions).order_by(
                revisions.c.record_kind, revisions.c.revision)).mappings())
            self.assertEqual(len(revision_rows), 1)
            self.assertEqual(revision_rows[0]["record_kind"], "binding")
            self.assertEqual(revision_rows[0]["record_id"], binding_id)
            self.assertEqual(revision_rows[0]["revision"], 1)
            self.assertEqual(revision_rows[0]["action"], "CORRECTED")
            self.assertEqual(revision_rows[0]["snapshot"]["document_id"], original["id"])
            self.assertEqual(revision_rows[0]["snapshot"]["applied_on"], "2026-11-01")

        # Correcting only the observation time keeps the existing kind.
        corrected_event = self.client.patch(base + f"/events/{event_id}", json={
            "observed_at": "2026-11-04T10:00:00+00:00",
        })
        self.assertEqual(corrected_event.status_code, 200, corrected_event.text)
        self.assertEqual(corrected_event.json()["kind"], "INTERVIEW")
        self.assertEqual(corrected_event.json()["event_id"], event_id)
        excluded = analyze_resume_outcomes(
            self.store, "fixture", "2026-11-02T00:00:00Z", "2026-11-03T23:59:59Z")
        self.assertEqual(excluded["totals"]["counts"]["interview"], 0)
        self.assertEqual(excluded["totals"]["unknown"]["interview"], 1)
        included = analyze_resume_outcomes(
            self.store, "fixture", "2026-11-02T00:00:00Z", "2026-11-04T23:59:59Z")
        self.assertEqual(included["totals"]["counts"]["interview"], 1)

        # Correcting the kind keeps the corrected observation time.
        corrected_kind = self.client.patch(base + f"/events/{event_id}", json={
            "kind": "OFFER",
        })
        self.assertEqual(corrected_kind.status_code, 200, corrected_kind.text)
        self.assertEqual(corrected_kind.json()["kind"], "OFFER")
        self.assertEqual(corrected_kind.json()["observed_at"],
                         "2026-11-04T10:00:00.000000+00:00")
        after_kind = analyze_resume_outcomes(self.store, "fixture")
        self.assertEqual(after_kind["totals"]["counts"]["offer"], 1)
        self.assertEqual(after_kind["totals"]["counts"]["interview"], 0)
        with self.store.engine.connect() as connection:
            event_revisions = list(connection.execute(select(revisions).where(
                revisions.c.record_kind == "event").order_by(
                    revisions.c.revision)).mappings())
            self.assertEqual([(row["revision"], row["action"]) for row in event_revisions],
                             [(1, "CORRECTED"), (2, "CORRECTED")])
            self.assertEqual(event_revisions[0]["snapshot"]["observed_at"],
                             "2026-11-03T10:00:00.000000+00:00")
            self.assertEqual(event_revisions[1]["snapshot"]["kind"], "INTERVIEW")
            self.assertEqual(event_revisions[1]["snapshot"]["observed_at"],
                             "2026-11-04T10:00:00.000000+00:00")

        # Retracting an outcome hides it from readback/counts but preserves its tombstone.
        retracted_event = self.client.delete(base + f"/events/{event_id}")
        self.assertEqual(retracted_event.status_code, 200, retracted_event.text)
        self.assertTrue(retracted_event.json()["retracted"])
        after_event_retraction = self.client.get(base).json()
        self.assertEqual(after_event_retraction["events"], [])
        self.assertEqual(after_event_retraction["binding"]["document_id"], alternative["id"])
        self.assertEqual(self.client.delete(base + f"/events/{event_id}").status_code, 404)
        with self.store.engine.connect() as connection:
            event_row = connection.execute(select(events).where(
                events.c.id == event_id)).mappings().one()
            self.assertIsNotNone(event_row["retracted_at"])
            self.assertEqual(event_row["kind"], "OFFER")
            self.assertEqual(event_row["revision"], 4)
            event_revisions = list(connection.execute(select(revisions).where(
                revisions.c.record_kind == "event").order_by(
                    revisions.c.revision)).mappings())
            self.assertEqual([(row["revision"], row["action"]) for row in event_revisions],
                             [(1, "CORRECTED"), (2, "CORRECTED"), (3, "RETRACTED")])
            self.assertEqual(event_revisions[2]["snapshot"]["kind"], "OFFER")
            self.assertEqual(event_revisions[2]["snapshot"]["observed_at"],
                             "2026-11-04T10:00:00.000000+00:00")

        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == original["id"]).values(version=99))
        self.assertEqual(analyze_resume_outcomes(
            self.store, "fixture")["versions"][0]["document_versions"],
            [alternative["version"]])

        # Retracting the resume report removes its bound outcome history too.
        retracted_binding = self.client.delete(base + "/binding")
        self.assertEqual(retracted_binding.status_code, 200, retracted_binding.text)
        self.assertTrue(retracted_binding.json()["retracted"])
        empty = self.client.get(base).json()
        self.assertIsNone(empty["binding"])
        self.assertEqual(empty["events"], [])
        self.assertEqual(analyze_resume_outcomes(self.store, "fixture")["sample_size"], 0)
        self.assertEqual(self.client.delete(base + "/binding").status_code, 404)
        with self.store.engine.connect() as connection:
            binding_row = connection.execute(select(bindings).where(
                bindings.c.id == binding_id)).mappings().one()
            self.assertIsNotNone(binding_row["retracted_at"])
            self.assertEqual(binding_row["revision"], 3)
            event_row = connection.execute(select(events).where(
                events.c.id == event_id)).mappings().one()
            self.assertIsNotNone(event_row["retracted_at"])
            binding_revisions = list(connection.execute(select(revisions).where(
                revisions.c.record_kind == "binding").order_by(
                    revisions.c.revision)).mappings())
            self.assertEqual([(row["revision"], row["action"]) for row in binding_revisions],
                             [(1, "CORRECTED"), (2, "RETRACTED")])
            self.assertEqual(binding_revisions[1]["snapshot"]["document_id"], alternative["id"])
            self.assertEqual(binding_revisions[1]["snapshot"]["applied_on"], "2026-11-02")

            # Correction and retraction create value-free audit events without private values.
            audit_rows = list(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action.like("RESUME_OUTCOME_%")).order_by(
                    m.audit.c.action, m.audit.c.timestamp)).mappings())
            actions = [row["action"] for row in audit_rows]
            self.assertEqual(actions.count("RESUME_OUTCOME_BINDING_CORRECTED"), 1)
            self.assertEqual(actions.count("RESUME_OUTCOME_BINDING_RETRACTED"), 1)
            self.assertEqual(actions.count("RESUME_OUTCOME_EVENT_CORRECTED"), 2)
            self.assertEqual(actions.count("RESUME_OUTCOME_EVENT_RETRACTED"), 1)
            for row in audit_rows:
                payload = row["payload"]
                self.assertTrue({"schema_version", "record_kind", "revision"} <= set(payload))
                self.assertEqual(set(payload) & {
                    "document_id", "kind", "observed_at", "applied_on", "reported_at",
                    "request_id", "sha256", "snapshot",
                }, set())
                serialized = json.dumps(payload, sort_keys=True)
                for private in (original["id"], alternative["id"], "2026-11-0",
                                "INTERVIEW", "OFFER", "correctable-interview", "d" * 64):
                    self.assertNotIn(private, serialized)
        history = self.client.get("/profiles/fixture/audit-history")
        self.assertEqual(history.status_code, 200, history.text)
        summaries = {event["summary"] for event in history.json()["events"]}
        self.assertTrue({
            "Resume version report corrected", "Resume version report retracted",
            "Reported outcome corrected", "Reported outcome retracted",
        } <= summaries)
        for private in (alternative["id"], "correctable-interview", "2026-11-04T10:00"):
            self.assertNotIn(private, history.text)

        # A fresh report after retraction keeps the old tombstone/revisions for history.
        recreated = self.client.post(base + "/binding", json={
            "document_id": alternative["id"],
            "reported_at": "2026-11-05T00:00:00+00:00",
            "request_id": "after-retraction-binding",
        })
        self.assertEqual(recreated.status_code, 200, recreated.text)
        self.assertEqual(recreated.json()["applied_on"], "2026-11-05")
        recreated_event = self.client.post(base + "/events", json={
            "kind": "RESPONSE",
            "observed_at": "2026-11-06T10:00:00+00:00",
            "request_id": "after-retraction-response",
        })
        self.assertEqual(recreated_event.status_code, 200, recreated_event.text)
        self.assertEqual(analyze_resume_outcomes(self.store, "fixture")["sample_size"], 1)
        self.assertEqual(analyze_resume_outcomes(
            self.store, "fixture")["totals"]["counts"]["response"], 1)
        restored_record = self.client.get(base).json()
        self.assertEqual(restored_record["binding"]["applied_on"], "2026-11-05")
        self.assertEqual([item["kind"] for item in restored_record["events"]], ["RESPONSE"])
        with self.store.engine.connect() as connection:
            rows = list(connection.execute(select(revisions).where(
                revisions.c.record_kind == "binding").order_by(
                    revisions.c.revision)).mappings())
            self.assertEqual(len(rows), 3)
            self.assertEqual([(row["revision"], row["action"]) for row in rows],
                             [(1, "CORRECTED"), (2, "RETRACTED"), (3, "RETRACTED")])
            self.assertEqual(rows[2]["snapshot"]["applied_on"], "2026-11-02")
            self.assertIsNotNone(rows[2]["snapshot"]["retracted_at"])
            self.assertEqual(list(connection.execute(select(events).where(
                events.c.id == event_id)).mappings())[0]["retracted_at"] is not None, True)

    def test_event_revival_archives_tombstoned_event_revision(self):
        self.bind()
        base = f"/profiles/fixture/applications/{self.application_id}/resume-outcomes"
        observed = record_observed_outcome(
            self.store, "fixture", self.application_id, "SCREEN",
            "2026-11-03T10:00:00+00:00", "revived-event")
        event_id = observed["event_id"]
        self.assertEqual(self.client.delete(base + f"/events/{event_id}").status_code, 200)
        revived = record_observed_outcome(
            self.store, "fixture", self.application_id, "OFFER",
            "2026-11-05T10:00:00+00:00", "revived-event")
        self.assertEqual(revived["event_id"], event_id)
        with self.store.engine.connect() as connection:
            event_row = connection.execute(select(events).where(
                events.c.id == event_id)).mappings().one()
            self.assertEqual(event_row["kind"], "OFFER")
            self.assertEqual(event_row["revision"], 3)
            self.assertIsNone(event_row["retracted_at"])
            rows = list(connection.execute(select(revisions).where(
                revisions.c.record_kind == "event",
                revisions.c.record_id == event_id).order_by(
                    revisions.c.revision)).mappings())
            self.assertEqual([(row["revision"], row["action"]) for row in rows],
                             [(1, "RETRACTED"), (2, "RETRACTED")])
            self.assertEqual(rows[1]["snapshot"]["kind"], "SCREEN")
            self.assertIsNotNone(rows[1]["snapshot"]["retracted_at"])
        analysis = analyze_resume_outcomes(self.store, "fixture")
        self.assertEqual(analysis["totals"]["counts"]["offer"], 1)
        self.assertEqual(analysis["totals"]["counts"]["screen"], 0)

    def test_negative_timezone_offset_without_applied_on_accepts_current_utc_day(self):
        base = f"/profiles/fixture/applications/{self.application_id}/resume-outcomes"
        now = datetime.now(timezone.utc)
        response = self.client.post(base + "/binding", json={
            "document_id": self.resume_document()["id"],
            "reported_at": now.isoformat(),
            "request_id": "negative-offset-omitted-day",
            "timezone_offset_minutes": -840,
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["applied_on"], now.date().isoformat())
        corrected = self.client.patch(base + "/binding", json={
            "reported_at": now.isoformat(),
            "timezone_offset_minutes": -840,
        })
        self.assertEqual(corrected.status_code, 200, corrected.text)
        self.assertEqual(corrected.json()["applied_on"], now.date().isoformat())

    def test_report_corrections_validate_profile_scope_documents_and_timestamps(self):
        base = f"/profiles/fixture/applications/{self.application_id}/resume-outcomes"
        self.bind()
        event = record_observed_outcome(
            self.store, "fixture", self.application_id, "RESPONSE",
            "2026-11-02T10:00:00+00:00", "correctable-response")
        event_id = event["event_id"]
        with self.store.engine.connect() as connection:
            cover_letter = connection.execute(select(m.documents.c.id).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == "cover-letter",
            )).scalar_one()

        self.assertEqual(self.client.patch(base + "/binding", json={}).status_code, 422)
        self.assertEqual(self.client.patch(base + "/events/" + event_id, json={}).status_code, 422)
        self.assertEqual(self.client.patch(base + "/binding", json={
            "reported_at": "2999-01-01T00:00:00+00:00"}).status_code, 422)
        self.assertEqual(self.client.patch(base + "/binding", json={
            "document_id": cover_letter}).status_code, 422)
        self.assertEqual(self.client.patch(base + "/events/" + event_id, json={
            "observed_at": "2999-01-01T00:00:00+00:00"}).status_code, 422)
        foreign = base.replace("/fixture/", "/other/", 1)
        self.assertEqual(self.client.patch(foreign + "/binding", json={
            "reported_at": "2026-11-02T00:00:00+00:00"}).status_code, 404)
        self.assertEqual(self.client.patch(foreign + f"/events/{event_id}", json={
            "kind": "OFFER"}).status_code, 404)
        self.assertEqual(self.client.delete(foreign + "/binding").status_code, 404)
        self.assertEqual(self.client.delete(foreign + f"/events/{event_id}").status_code, 404)
        self.assertEqual(self.client.patch(base + "/events/absent", json={
            "kind": "OFFER"}).status_code, 404)
        self.assertEqual(self.client.delete(base + "/events/absent").status_code, 404)

        # Nothing invalid changed the saved history.
        saved = self.client.get(base).json()
        self.assertEqual(saved["binding"]["applied_on"], "2026-11-01")
        self.assertEqual(saved["events"][0]["kind"], "RESPONSE")
        self.assertEqual(saved["events"][0]["observed_at"],
                         "2026-11-02T10:00:00.000000+00:00")

    def test_applied_date_accepts_local_today_ahead_of_utc_and_rejects_future_dates(self):
        base = f"/profiles/fixture/applications/{self.application_id}/resume-outcomes"
        now = datetime.now(timezone.utc)
        local_today = (now + timedelta(minutes=840)).date()
        local_tomorrow = local_today + timedelta(days=1)
        response = self.client.post(base + "/binding", json={
            "document_id": self.resume_document()["id"],
            "reported_at": now.isoformat(),
            "request_id": "ahead-of-utc-today",
            "applied_on": local_today.isoformat(),
            "timezone_offset_minutes": 840,
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["applied_on"], local_today.isoformat())
        future = self.client.post(base + "/binding", json={
            "document_id": self.resume_document()["id"],
            "reported_at": now.isoformat(),
            "request_id": "ahead-of-utc-tomorrow",
            "applied_on": local_tomorrow.isoformat(),
            "timezone_offset_minutes": 840,
        })
        self.assertEqual(future.status_code, 422)
        self.assertEqual(future.json()["detail"]["code"], "RESUME_OUTCOME_INVALID")
        # A legacy client that sent local today as next-day UTC midnight is accepted,
        # while a genuinely future day remains rejected.
        second_application_id, second_document_id = self.second_application_resume_document(
            "ahead-legacy")
        next_midnight = (now + timedelta(days=1)).date().isoformat() + "T00:00:00+00:00"
        legacy = report_submitted_resume_version(
            self.store, "fixture", second_application_id, second_document_id,
            next_midnight, "ahead-legacy-binding",
        )
        self.assertEqual(legacy["applied_on"], (now + timedelta(days=1)).date().isoformat())
        third_application_id, third_document_id = self.second_application_resume_document(
            "ahead-future")
        future_midnight = (now + timedelta(days=2)).date().isoformat() + "T00:00:00+00:00"
        with self.assertRaises(ValueError):
            report_submitted_resume_version(
                self.store, "fixture", third_application_id, third_document_id,
                future_midnight, "ahead-future-binding",
            )

    def test_existing_reports_can_be_retracted_after_application_becomes_non_real(self):
        base = f"/profiles/fixture/applications/{self.application_id}/resume-outcomes"
        for target in ("MOCK", "EXTERNAL_REPORTED"):
            with self.subTest(target=target):
                self._set_target("REAL")
                binding = self.client.post(base + "/binding", json={
                    "document_id": self.resume_document()["id"],
                    "reported_at": "2026-11-01T10:00:00+00:00",
                    "request_id": f"non-real-bind-{target}",
                })
                self.assertEqual(binding.status_code, 200, binding.text)
                observed = self.client.post(base + "/events", json={
                    "kind": "RESPONSE",
                    "observed_at": "2026-11-02T10:00:00+00:00",
                    "request_id": f"non-real-event-{target}",
                })
                self.assertEqual(observed.status_code, 200, observed.text)
                event_id = observed.json()["event_id"]
                self._set_target(target)
                # Existing reports remain readable only through owner-scope rules, but
                # retraction must succeed after the application's target changes.
                self.assertEqual(self.client.get(base).status_code, 422)
                refused_correction = self.client.patch(base + "/binding", json={
                    "applied_on": "2026-11-02"})
                self.assertEqual(refused_correction.status_code, 422)
                self.assertEqual(refused_correction.json()["detail"]["code"],
                                 "RESUME_OUTCOME_NOT_REAL")
                refused_event_correction = self.client.patch(
                    base + f"/events/{event_id}", json={"kind": "OFFER"})
                self.assertEqual(refused_event_correction.status_code, 422)
                self.assertEqual(refused_event_correction.json()["detail"]["code"],
                                 "RESUME_OUTCOME_NOT_REAL")
                retracted_event = self.client.delete(base + f"/events/{event_id}")
                self.assertEqual(retracted_event.status_code, 200, retracted_event.text)
                retracted_binding = self.client.delete(base + "/binding")
                self.assertEqual(retracted_binding.status_code, 200, retracted_binding.text)
                self.assertEqual(self.client.delete(base + "/binding").status_code, 404)
                with self.store.engine.connect() as connection:
                    self.assertIsNotNone(connection.execute(select(bindings.c.retracted_at).where(
                        bindings.c.application_id == self.application_id)).scalar_one())
                    self.assertIsNotNone(connection.execute(select(events.c.retracted_at).where(
                        events.c.id == event_id)).scalar_one())
                    audit_actions = set(connection.execute(select(m.audit.c.action).where(
                        m.audit.c.entity_id == self.application_id,
                        m.audit.c.action.like("RESUME_OUTCOME_%"))).scalars())
                    self.assertTrue({"RESUME_OUTCOME_BINDING_RETRACTED",
                                     "RESUME_OUTCOME_EVENT_RETRACTED"} <= audit_actions)
                refused = self.client.post(base + "/binding", json={
                    "document_id": self.resume_document()["id"],
                    "reported_at": "2026-11-01T10:00:00+00:00",
                    "request_id": f"non-real-new-{target}",
                })
                self.assertEqual(refused.status_code, 422)
                self.assertEqual(refused.json()["detail"]["code"], "RESUME_OUTCOME_NOT_REAL")


class ResumeOutcomeMigrationTests(unittest.TestCase):
    def test_populated_predecessor_upgrade_preserves_history(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-resume-outcomes-upgrade-") as directory:
            url = f"sqlite:///{(Path(directory) / 'upgrade.db').as_posix()}"
            config = Config("alembic.ini")
            config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
            script = ScriptDirectory.from_config(config)
            heads = script.get_heads()
            self.assertEqual(len(heads), 1)
            self.assertIn("20261106ro01", {revision.revision for revision in script.walk_revisions(base="base", head=heads[0])})
            store = Store(url)
            try:
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, "20261104rv01")
                    self.assertFalse(inspect(store.engine).has_table("resume_outcome_bindings"))
                    with store.engine.begin() as connection:
                        connection.execute(m.profiles.insert().values(
                            id="retained-profile", name="Synthetic", email="synthetic@example.invalid",
                            version="retained-v1"))
                        connection.execute(m.profile_job_views.insert().values(
                            id="retained-view", profile_id="retained-profile", job_id="retained-job",
                            viewed_at="2026-11-04T00:00:00+00:00", visit_order=7))
                        before = {
                            table.name: list(connection.execute(select(table)).mappings())
                            for table in (m.profiles, m.profile_job_views)
                        }
                    command.upgrade(config, "head")
                    command.upgrade(config, "head")
                    with store.engine.connect() as connection:
                        self.assertEqual(connection.execute(text(
                            "SELECT version_num FROM alembic_version")).scalars().all(),
                            heads)
                        self.assertTrue({"profile_job_views", "resume_outcome_bindings",
                                         "resume_outcome_events"}.issubset(
                                             inspect(connection).get_table_names()))
                        for table in (m.profiles, m.profile_job_views):
                            self.assertEqual(list(connection.execute(select(table)).mappings()),
                                             before[table.name])
                        for table_name in ("resume_outcome_bindings", "resume_outcome_events"):
                            self.assertEqual(connection.execute(text(
                                "SELECT COUNT(*) FROM " + table_name)).scalar_one(), 0)
            finally:
                store.engine.dispose()

    def test_upgrade_and_empty_downgrade(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-resume-outcomes-schema-") as directory:
            url = f"sqlite:///{(Path(directory) / 'schema.db').as_posix()}"
            config = Config("alembic.ini")
            config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
            with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                command.upgrade(config, "head")
                store = Store(url)
                try:
                    inspector = inspect(store.engine)
                    self.assertTrue(inspector.has_table("resume_outcome_bindings"))
                    self.assertTrue(inspector.has_table("resume_outcome_events"))
                    command.downgrade(config, "20261104rv01")
                    self.assertFalse(inspect(store.engine).has_table("resume_outcome_bindings"))
                    self.assertTrue(inspect(store.engine).has_table("profile_job_views"))
                    command.upgrade(config, "head")
                    with store.engine.begin() as connection:
                        connection.execute(text("INSERT INTO career_profiles (id, name, email, version) "
                                                "VALUES ('synthetic', 'Synthetic', 'synthetic@example.invalid', 'v1')"))
                        connection.execute(text("INSERT INTO resume_outcome_bindings "
                            "(id, profile_id, application_id, document_id, document_version, "
                            "document_sha256, variant_id, reported_at, request_id, created_at) VALUES "
                            "('binding-1', 'synthetic', 'application-1', 'document-1', 1, "
                            "'{}', 'variant-1', '2026-11-01T00:00:00+00:00', 'report-1', "
                            "'2026-11-01T00:00:00+00:00')"))
                    with self.assertRaisesRegex(RuntimeError, "Refusing to discard resume outcome history"):
                        command.downgrade(config, "20261104rv01")
                    self.assertTrue(inspect(store.engine).has_table("resume_outcome_bindings"))
                finally:
                    store.engine.dispose()

    def test_downgrade_refuses_user_chosen_applied_date_differing_from_reported_day(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-resume-outcomes-applied-on-") as directory:
            url = f"sqlite:///{(Path(directory) / 'applied-on.db').as_posix()}"
            config = Config("alembic.ini")
            config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
            with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                command.upgrade(config, "head")
                store = Store(url)
                try:
                    with store.engine.begin() as connection:
                        connection.execute(m.profiles.insert().values(
                            id="synthetic", name="Synthetic",
                            email="synthetic@example.invalid", version="v1"))
                        connection.execute(text(
                            "INSERT INTO resume_outcome_bindings "
                            "(id, profile_id, application_id, document_id, document_version, "
                            "document_sha256, variant_id, reported_at, applied_on, request_id, "
                            "created_at, revision) VALUES "
                            "('binding-applied', 'synthetic', 'application-applied', "
                            "'document-applied', 1, '{}', 'variant-applied', "
                            "'2026-11-01T10:00:00+00:00', '2026-11-02', 'report-applied', "
                            "'2026-11-01T10:00:00+00:00', 1)"
                        ))
                    with self.assertRaisesRegex(
                            RuntimeError, "Refusing to discard user-chosen applied dates"):
                        command.downgrade(config, "20261223ak01")
                    self.assertIn("applied_on", {
                        column["name"] for column in
                        inspect(store.engine).get_columns("resume_outcome_bindings")})
                    self.assertTrue(inspect(store.engine).has_table("resume_outcome_revisions"))
                    with store.engine.connect() as connection:
                        self.assertEqual(tuple(connection.execute(text(
                            "SELECT reported_at, applied_on FROM resume_outcome_bindings "
                            "WHERE id = 'binding-applied'")).one()),
                            ("2026-11-01T10:00:00+00:00", "2026-11-02"))
                    # When applied_on is redundant with the reported UTC day, the
                    # predecessor schema can be restored without losing a choice.
                    with store.engine.begin() as connection:
                        connection.execute(text(
                            "UPDATE resume_outcome_bindings SET applied_on = '2026-11-01' "
                            "WHERE id = 'binding-applied'"))
                    command.downgrade(config, "20261223ak01")
                    self.assertNotIn("applied_on", {
                        column["name"] for column in
                        inspect(store.engine).get_columns("resume_outcome_bindings")})
                    self.assertFalse(inspect(store.engine).has_table("resume_outcome_revisions"))
                    with store.engine.connect() as connection:
                        self.assertEqual(
                            connection.execute(text(
                                "SELECT version_num FROM alembic_version")).scalar_one(),
                            "20261223ak01")
                        self.assertEqual(connection.execute(text(
                            "SELECT COUNT(*) FROM resume_outcome_bindings "
                            "WHERE id = 'binding-applied'")).scalar_one(), 1)
                finally:
                    store.engine.dispose()
