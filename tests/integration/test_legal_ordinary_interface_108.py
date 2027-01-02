"""MJ-REQ-107/#108: queued legal refusal and legal/ordinary interface criteria.

Synthetic SQLite, mock ATS, public HTTP, and worker fixtures only.  No browser,
provider, PostgreSQL, Redis, or external submission is started.  This file is
disjoint from held #2019/#2205/#2167 paths and merged #2336.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.applications.attempt_history import AttemptConflict
from services.applications.preflight import build_preflight_result
from services.applications.run_requests import (
    queue_mock_run,
    read_mock_run,
    validate_run_operation,
)
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


PROFILE_ID = "fixture"
APPLICATION_ID = "synthetic-legal-ordinary-interface-application"
ROUTE_ID = "synthetic-legal-ordinary-interface-route"
QUESTION_ID = "legal-ordinary-interface-question"
LEGAL_QUESTION = "Have you ever been convicted of a felony?"
ORDINARY_QUESTION = "Can you work weekends?"
LEGAL_MARKER = "SYNTHETIC_LEGAL_PROFILE_VALUE_DO_NOT_ECHO"
LEGAL_ANSWER_ID = "synthetic-legal-answer"
LEGAL_ANSWER_MARKER = "SYNTHETIC_LEGAL_ANSWER_DO_NOT_ECHO"
ORDINARY_ANSWER_ID = "synthetic-ordinary-answer"
ORDINARY_ANSWER_MARKER = "SYNTHETIC_ORDINARY_ANSWER_DO_NOT_ECHO"
FORM_FINGERPRINT = "b" * 64

# field, canonical label, explicit value, different explicit value, withdrawal
LEGAL_FIELDS = (
    (
        "work_authorization",
        "Are you legally authorized to work in the United States?",
        "SYNTHETIC_WORK_AUTHORIZATION_EXPLICIT_A",
        "SYNTHETIC_WORK_AUTHORIZATION_EXPLICIT_B",
        "",
    ),
    (
        "sponsorship_needs",
        "Will you require sponsorship?",
        "NOT_REQUIRED",
        "REQUIRED",
        "NOT_SPECIFIED",
    ),
    (
        "salary_expectations",
        "What are your salary expectations?",
        "SYNTHETIC_SALARY_EXPECTATIONS_EXPLICIT_A",
        "SYNTHETIC_SALARY_EXPECTATIONS_EXPLICIT_B",
        "",
    ),
    (
        "criminal_history_attestation",
        "Have you ever been convicted of a felony?",
        "SYNTHETIC_CRIMINAL_HISTORY_EXPLICIT_A",
        "SYNTHETIC_CRIMINAL_HISTORY_EXPLICIT_B",
        "",
    ),
    (
        "minimum_age_attestation",
        "Are you at least 18 years old?",
        "SYNTHETIC_MINIMUM_AGE_EXPLICIT_A",
        "SYNTHETIC_MINIMUM_AGE_EXPLICIT_B",
        "",
    ),
    (
        "conflict_of_interest_disclosure",
        "Do you have any conflicts of interest?",
        "SYNTHETIC_CONFLICT_OF_INTEREST_EXPLICIT_A",
        "SYNTHETIC_CONFLICT_OF_INTEREST_EXPLICIT_B",
        "",
    ),
    (
        "legal_certifications",
        "Do you certify that the information provided is true and complete?",
        "SYNTHETIC_LEGAL_CERTIFICATIONS_EXPLICIT_A",
        "SYNTHETIC_LEGAL_CERTIFICATIONS_EXPLICIT_B",
        "",
    ),
    (
        "non_compete_obligations",
        "Are you currently subject to a non-compete agreement?",
        "SYNTHETIC_NON_COMPETE_OBLIGATIONS_EXPLICIT_A",
        "SYNTHETIC_NON_COMPETE_OBLIGATIONS_EXPLICIT_B",
        "",
    ),
)

ROUTE = {
    "id": ROUTE_ID,
    "provider": "mock-ats",
    "tenant": "example",
    "requisition": "B",
    "url": "http://127.0.0.1:1/ats/apply/B",
}


def questionnaire(label, *, question_id=QUESTION_ID, path=None, answer_id=None):
    if path is not None:
        requirements = {"profile_paths": [path]}
    else:
        requirements = {"answer_ids": [answer_id]}
    return {
        "provider": "mock-ats",
        "tenant": "example",
        "requisition": "B",
        "revision": 1,
        "questions": [{
            "id": question_id,
            "label": label,
            "required": True,
            "requirements": requirements,
        }],
    }


def seed_application(store, profile_version, *, application_id=APPLICATION_ID,
                     route_id=ROUTE_ID, job_id="job-fixture"):
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {
            "id": "company-fixture",
            "name": "Fictional employer",
            "domain": "fictional.example",
        })
        upsert(connection, m.jobs, {
            "id": job_id,
            "company_id": "company-fixture",
            "requisition": job_id,
            "title": "Systems Administrator",
            "description": "Synthetic unit-test fixture.",
            "skills": [],
            "location": "Remote",
            "remote_type": "REMOTE",
            "attributes": {},
        })
        upsert(connection, m.routes, {
            "id": route_id,
            "job_id": job_id,
            "company_id": "company-fixture",
            "provider": "mock-ats",
            "tenant": "example",
            "requisition": "B",
            "url": ROUTE["url"],
        })
        upsert(connection, m.applications, {
            "id": application_id,
            "job_id": job_id,
            "route_id": route_id,
            "profile_id": PROFILE_ID,
            "profile_version": profile_version,
            "state": "PREPARED",
            "target": "MOCK",
            "fact_ids": [],
            "trace": {},
            "document_version": 1,
            "confirmation": None,
            "created_at": "2026-12-27T00:00:00+00:00",
            "submitted_at": None,
        })


def profile_payload(profile):
    payload = {
        key: profile[key]
        for key in ("id", "name", "email", "contact", "preferences")
    }
    payload["facts"] = [{
        "id": row.get("fact_id", row["id"]),
        "kind": row["kind"],
        "text": row["text"],
        "source": row["source"],
        "confidence": row["confidence"],
        "verified": row["verified"],
        "user_approved": row["user_approved"],
    } for row in profile["facts"]]
    payload["answers"] = profile["answers"]
    payload["expected_version"] = profile["version"]
    return payload


def table_rows(store, table, identifier=None):
    with store.engine.connect() as connection:
        statement = select(table)
        if identifier is not None:
            statement = statement.where(table.c.id == identifier)
        return [dict(row) for row in connection.execute(statement).mappings()]


class QueuedLegalFieldChangeTests(unittest.TestCase):
    def make_store(self, prefix):
        temporary = tempfile.TemporaryDirectory(prefix=prefix)
        self.addCleanup(temporary.cleanup)
        store = Store(
            f"sqlite:///{(Path(temporary.name) / 'legal-interface.db').as_posix()}",
        )
        store.migrate()
        self.addCleanup(store.engine.dispose)
        store.bind_workspace_mode("FIXTURE")
        return store

    def save_profile(self, store, preferences):
        store.save_profile({
            "id": PROFILE_ID,
            "name": "Alex Fixture",
            "email": "alex@example.test",
            "answers": [],
            "facts": [],
            "preferences": preferences,
        })
        return store.profile(PROFILE_ID)

    def test_each_explicit_legal_field_change_or_withdrawal_refuses_after_reopen(self):
        for field, label, explicit, replacement, withdrawn in LEGAL_FIELDS:
            path = f"preferences.{field}"
            for case, value in (("changed", replacement), ("withdrawn", withdrawn)):
                with self.subTest(field=field, case=case):
                    store = self.make_store(
                        f"mjobs-legal-field-{field}-{case}-",
                    )
                    before = self.save_profile(store, {field: explicit})
                    baseline = build_preflight_result(
                        before,
                        ROUTE,
                        questionnaire(label, path=path),
                        {"resume", "cover-letter"},
                        application_id=APPLICATION_ID,
                    )
                    self.assertEqual(baseline["result"], "PASS", baseline)
                    self.assertEqual(
                        baseline["mappings"][0]["profile_paths"], [path],
                    )
                    self.assertNotIn(explicit, str(baseline))
                    seed_application(store, before["version"])
                    queued = queue_mock_run(
                        store, PROFILE_ID, APPLICATION_ID, submit=False,
                        request_id=f"legal-interface-{field}-{case}",
                    )
                    self.assertEqual(queued["state"], "QUEUED")

                    current = store.profile(PROFILE_ID)
                    updated = deepcopy(current)
                    updated["preferences"][field] = value
                    store.save_profile(updated)
                    after = store.profile(PROFILE_ID)
                    self.assertNotEqual(after["version"], before["version"])
                    self.assertEqual(after["preferences"][field], value)
                    self.assertNotIn(explicit, json.dumps(after))
                    store.engine.dispose()

                    reopened = Store(store.url)
                    try:
                        operation = table_rows(
                            reopened, m.operations, queued["operation_id"],
                        )[0]
                        with self.assertRaises(AttemptConflict) as error:
                            validate_run_operation(reopened, operation)
                        self.assertEqual(
                            error.exception.code,
                            "APPLICATION_RUN_INPUT_CHANGED",
                        )
                        self.assertEqual(
                            reopened.count("worker_operations"), 1,
                        )
                        self.assertEqual(
                            reopened.count("application_attempts"), 0,
                        )
                        audit = table_rows(reopened, m.audit)
                        self.assertNotIn(
                            explicit,
                            json.dumps([operation, audit], default=str),
                        )
                    finally:
                        reopened.engine.dispose()

    def test_malformed_or_missing_profile_versions_refuse_queued_run(self):
        cases = (
            "current_preferences_none",
            "current_legal_field_non_string",
            "current_sponsorship_invalid",
            "current_contact_not_mapping",
            "pinned_contact_not_mapping",
            "missing_pinned_version",
            "missing_current_version",
        )
        explicit = LEGAL_MARKER
        field = "criminal_history_attestation"
        path = f"preferences.{field}"
        for case in cases:
            with self.subTest(case=case):
                store = self.make_store(f"mjobs-legal-malformed-{case}-")
                before = self.save_profile(store, {field: explicit})
                seed_application(store, before["version"])
                queued = queue_mock_run(
                    store, PROFILE_ID, APPLICATION_ID, submit=False,
                    request_id=f"legal-malformed-{case}",
                )
                self.assertEqual(queued["state"], "QUEUED")
                current = store.profile(PROFILE_ID)
                current["name"] = "Synthetic nonlegal edit"
                store.save_profile(current)
                after = store.profile(PROFILE_ID)
                pinned_version = before["version"]
                current_version = after["version"]
                with store.engine.begin() as connection:
                    if case == "current_preferences_none":
                        row = connection.execute(
                            select(m.profile_versions.c.contact).where(
                                m.profile_versions.c.profile_id == PROFILE_ID,
                                m.profile_versions.c.version == current_version,
                            )
                        ).scalar_one()
                        changed = dict(row)
                        changed["preferences"] = None
                        connection.execute(update(m.profile_versions).where(
                            m.profile_versions.c.profile_id == PROFILE_ID,
                            m.profile_versions.c.version == current_version,
                        ).values(contact=changed))
                    elif case == "current_legal_field_non_string":
                        row = connection.execute(
                            select(m.profile_versions.c.contact).where(
                                m.profile_versions.c.profile_id == PROFILE_ID,
                                m.profile_versions.c.version == current_version,
                            )
                        ).scalar_one()
                        changed = dict(row)
                        changed["preferences"] = {
                            **changed["preferences"], field: True,
                        }
                        connection.execute(update(m.profile_versions).where(
                            m.profile_versions.c.profile_id == PROFILE_ID,
                            m.profile_versions.c.version == current_version,
                        ).values(contact=changed))
                    elif case == "current_sponsorship_invalid":
                        row = connection.execute(
                            select(m.profile_versions.c.contact).where(
                                m.profile_versions.c.profile_id == PROFILE_ID,
                                m.profile_versions.c.version == current_version,
                            )
                        ).scalar_one()
                        changed = dict(row)
                        changed["preferences"] = {
                            **changed["preferences"],
                            "sponsorship_needs": "MAYBE",
                        }
                        connection.execute(update(m.profile_versions).where(
                            m.profile_versions.c.profile_id == PROFILE_ID,
                            m.profile_versions.c.version == current_version,
                        ).values(contact=changed))
                    elif case in {
                        "current_contact_not_mapping", "pinned_contact_not_mapping",
                    }:
                        target = (
                            current_version
                            if case == "current_contact_not_mapping"
                            else pinned_version
                        )
                        connection.execute(update(m.profile_versions).where(
                            m.profile_versions.c.profile_id == PROFILE_ID,
                            m.profile_versions.c.version == target,
                        ).values(contact=["not", "a", "mapping"]))
                    elif case == "missing_pinned_version":
                        connection.execute(delete(m.profile_versions).where(
                            m.profile_versions.c.profile_id == PROFILE_ID,
                            m.profile_versions.c.version == pinned_version,
                        ))
                    elif case == "missing_current_version":
                        connection.execute(delete(m.profile_versions).where(
                            m.profile_versions.c.profile_id == PROFILE_ID,
                            m.profile_versions.c.version == current_version,
                        ))
                store.engine.dispose()
                reopened = Store(store.url)
                try:
                    operation = table_rows(
                        reopened, m.operations, queued["operation_id"],
                    )[0]
                    with self.assertRaises(AttemptConflict) as error:
                        validate_run_operation(reopened, operation)
                    self.assertEqual(
                        error.exception.code,
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    self.assertEqual(reopened.count("worker_operations"), 1)
                    self.assertEqual(reopened.count("application_attempts"), 0)
                    audit = table_rows(reopened, m.audit)
                    self.assertNotIn(
                        explicit,
                        json.dumps([operation, audit], default=str),
                    )
                finally:
                    reopened.engine.dispose()

    def test_nonlegal_edit_with_all_explicit_legal_values_survives_reopen_replay(self):
        explicit_values = {
            field: explicit
            for field, _label, explicit, _replacement, _withdrawn in LEGAL_FIELDS
        }
        store = self.make_store("mjobs-legal-ordinary-control-")
        before = self.save_profile(store, explicit_values)
        seed_application(store, before["version"])
        queued = queue_mock_run(
            store, PROFILE_ID, APPLICATION_ID, submit=False,
            request_id="legal-ordinary-replay",
        )
        self.assertEqual(queued["state"], "QUEUED")
        current = store.profile(PROFILE_ID)
        current["name"] = "Synthetic ordinary profile edit"
        current["preferences"]["travel_preference"] = "Occasional"
        store.save_profile(current)
        after = store.profile(PROFILE_ID)
        self.assertNotEqual(after["version"], before["version"])
        self.assertEqual(
            {field: after["preferences"][field] for field in explicit_values},
            explicit_values,
        )
        store.engine.dispose()
        reopened = Store(store.url)
        try:
            operation = table_rows(
                reopened, m.operations, queued["operation_id"],
            )[0]
            validate_run_operation(reopened, operation)
            replay = queue_mock_run(
                reopened, PROFILE_ID, APPLICATION_ID, submit=False,
                request_id="legal-ordinary-replay",
            )
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["operation_id"], queued["operation_id"])
            self.assertEqual(replay["state"], "QUEUED")
            self.assertEqual(reopened.count("worker_operations"), 1)
            receipt = read_mock_run(
                reopened, PROFILE_ID, APPLICATION_ID, "legal-ordinary-replay",
            )
            self.assertEqual(receipt["state"], "QUEUED")
            self.assertIsNone(receipt["error_code"])
            self.assertNotIn(
                LEGAL_MARKER,
                json.dumps([operation, replay, receipt], default=str),
            )
        finally:
            reopened.engine.dispose()

    def test_all_eight_legal_classes_reject_ordinary_requirement_sources(self):
        explicit_values = {
            field: explicit
            for field, _label, explicit, _replacement, _withdrawn in LEGAL_FIELDS
        }
        store = self.make_store("mjobs-legal-ordinary-sources-")
        self.save_profile(store, explicit_values)
        profile = store.profile(PROFILE_ID)
        ordinary_sources = (
            {"answer_ids": ["fixture_question"]},
            {"fact_ids": ["fixture_fact"]},
            {"document_kinds": ["resume"]},
            {"application_context": ["application_id"]},
        )
        for field, label, _explicit, _replacement, _withdrawn in LEGAL_FIELDS:
            path = f"preferences.{field}"
            for requirements in ordinary_sources:
                item = questionnaire(label, path=path)
                item["questions"][0]["requirements"] = requirements
                with self.subTest(field=field, requirements=requirements):
                    result = build_preflight_result(
                        profile,
                        ROUTE,
                        item,
                        {"resume", "cover-letter"},
                        application_id=APPLICATION_ID,
                    )
                    self.assertEqual(result["result"], "UNKNOWN", result)
                    self.assertIn(result["reason"], {
                        "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                        "UNMAPPED_REQUIRED_QUESTION",
                    })
                    self.assertEqual(result["mappings"], [])
                    self.assertNotIn(explicit_values[field], str(result))
            incompatible = questionnaire(label, path=path)
            incompatible["questions"][0].update({
                "tag": "select",
                "input_type": "select-one",
                "options": ["Yes", "No"],
            })
            with self.subTest(field=field, case="incompatible_control"):
                result = build_preflight_result(
                    profile,
                    ROUTE,
                    incompatible,
                    {"resume", "cover-letter"},
                    application_id=APPLICATION_ID,
                )
                self.assertEqual(result["result"], "UNKNOWN", result)
                self.assertEqual(
                    result["reason"], "UNMAPPED_REQUIRED_QUESTION",
                )
                self.assertEqual(result["mappings"], [])
                self.assertNotIn(explicit_values[field], str(result))

    def test_all_eight_explicit_values_read_back_after_store_reopen_without_echo(self):
        store = self.make_store("mjobs-legal-profile-readback-")
        store.save_profile({
            "id": PROFILE_ID,
            "name": "Alex Fixture",
            "email": "alex@example.test",
            "contact": {},
            "answers": [],
            "facts": [],
            "preferences": {},
        })
        explicit_values = {
            field: explicit
            for field, _label, explicit, _replacement, _withdrawn in LEGAL_FIELDS
        }
        root_context = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-profile-root-",
        )
        self.addCleanup(root_context.cleanup)
        root = Path(root_context.name)
        with TestClient(create_app(
            store, "http://127.0.0.1:1", root, operation_mode="FIXTURE",
        )) as client:
            profile = client.get("/profiles/fixture").json()
            payload = profile_payload(profile)
            payload["preferences"] = {
                **profile["preferences"], **explicit_values,
            }
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
            saved = client.get("/profiles/fixture").json()
            self.assertEqual(
                {field: saved["preferences"][field] for field in explicit_values},
                explicit_values,
            )
        store.engine.dispose()
        reopened = Store(store.url)
        try:
            with TestClient(create_app(
                reopened, "http://127.0.0.1:1", root,
                operation_mode="FIXTURE",
            )) as client:
                read = client.get("/profiles/fixture")
                self.assertEqual(read.status_code, 200, read.text)
                body = read.json()
                self.assertEqual(
                    {field: body["preferences"][field]
                     for field in explicit_values},
                    explicit_values,
                )
            audit = table_rows(reopened, m.audit)
            serialized = json.dumps(audit, default=str)
            for explicit in explicit_values.values():
                self.assertNotIn(explicit, serialized)
        finally:
            reopened.engine.dispose()


class PublicLegalReplayTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-public-replay-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'public-replay.db').as_posix()}",
        )
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.fixture_context = fixture_server(close_connections=True)
        self.origin = self.fixture_context.__enter__()
        self.addCleanup(lambda: self.fixture_context.__exit__(None, None, None))
        profile = deepcopy(PROFILE)
        for row in profile["answers"]:
            row["question"] = {
                "country": "Country",
                "remote": "Remote role",
                "fixture_question": "Approved fixture answer",
            }[row["id"]]
        profile["preferences"] = {
            **profile.get("preferences", {}),
            "criminal_history_attestation": LEGAL_MARKER,
        }
        self.store.save_profile(profile)
        discover(self.store, self.origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs("fixture")
                   if row["requisition"] == "B")
        self.application_id = prepare(
            self.store, job["id"], "fixture", self.root,
        )

    def test_public_mock_run_refusal_replays_same_blocked_receipt_after_reopen(self):
        endpoint = (
            f"/profiles/fixture/applications/{self.application_id}/mock-run"
        )
        request_id = "legal-public-replay"
        with TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            queued = client.post(endpoint, json={
                "submit": False,
                "request_id": request_id,
            })
            self.assertEqual(queued.status_code, 202, queued.text)
            queued_body = queued.json()
            self.assertEqual(queued_body["state"], "QUEUED")
            self.assertNotIn(LEGAL_MARKER, queued.text)
            operation_id = queued_body["operation_id"]
            profile = client.get("/profiles/fixture").json()
            self.assertEqual(
                profile["preferences"]["criminal_history_attestation"],
                LEGAL_MARKER,
            )
            withdrawn = deepcopy(profile)
            withdrawn["preferences"]["criminal_history_attestation"] = "   "
            put = client.put("/profiles", json=profile_payload(withdrawn))
            self.assertEqual(put.status_code, 200, put.text)
            self.assertEqual(
                client.get("/profiles/fixture").json()["preferences"][
                    "criminal_history_attestation"
                ],
                "",
            )

        self.store.engine.dispose()
        reopened = Store(self.store.url)
        try:
            before_application = reopened.application(self.application_id)
            with patch.dict(os.environ, {
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_DATABASE_URL": reopened.url,
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_MOCK_ORIGIN": self.origin,
                "MJOBS_OUTPUT_DIR": str(self.root),
            }), patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("adapter must not start"),
            ) as adapter, patch(
                "services.applications.mock_adapter.sync_playwright",
                side_effect=AssertionError("browser must not start"),
            ) as browser:
                result = execute_operation(operation_id)
            adapter.assert_not_called()
            browser.assert_not_called()
            self.assertEqual(result["status"], "BLOCKED", result)
            self.assertEqual(reopened.count("worker_operations"), 1)
            self.assertEqual(reopened.count("application_attempts"), 0)
            self.assertEqual(
                reopened.application(self.application_id), before_application,
            )

            with TestClient(create_app(
                reopened, self.origin, self.root, operation_mode="FIXTURE",
            )) as client:
                replay = client.post(endpoint, json={
                    "submit": False,
                    "request_id": request_id,
                })
                self.assertEqual(replay.status_code, 202, replay.text)
                replay_body = replay.json()
                self.assertEqual(replay_body["operation_id"], operation_id)
                self.assertEqual(replay_body["state"], "BLOCKED")
                self.assertTrue(replay_body["replayed"])
                self.assertFalse(replay_body["external_submission_enabled"])
                self.assertNotIn(LEGAL_MARKER, replay.text)
                read = client.get(
                    f"/profiles/fixture/applications/{self.application_id}"
                    f"/mock-runs/{request_id}",
                )
                self.assertEqual(read.status_code, 200, read.text)
                receipt = read.json()
                self.assertEqual(receipt["operation_id"], operation_id)
                self.assertEqual(receipt["state"], "BLOCKED")
                self.assertEqual(
                    receipt["error_code"], "APPLICATION_RUN_INPUT_CHANGED",
                )
                self.assertFalse(receipt["external_submission_enabled"])
                self.assertNotIn(LEGAL_MARKER, read.text)
            self.assertEqual(reopened.count("worker_operations"), 1)
            self.assertEqual(reopened.count("application_attempts"), 0)
            audit = table_rows(reopened, m.audit)
            self.assertNotIn(LEGAL_MARKER, json.dumps(audit, default=str))
        finally:
            reopened.engine.dispose()


class LegalOrdinaryReviewInterfaceTests(unittest.TestCase):
    def make_store(self):
        temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-ordinary-review-",
        )
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        store = Store(f"sqlite:///{(root / 'review.db').as_posix()}")
        store.migrate()
        self.addCleanup(store.engine.dispose)
        store.bind_workspace_mode("PERSONAL")
        return root, store

    def seed(self, store):
        store.save_profile({
            "id": PROFILE_ID,
            "name": "Alex Fixture",
            "email": "alex@example.test",
            "contact": {},
            "preferences": {
                "criminal_history_attestation": LEGAL_MARKER,
            },
            "facts": [],
            "answers": [
                {
                    "id": LEGAL_ANSWER_ID,
                    "question": LEGAL_QUESTION,
                    "text": LEGAL_ANSWER_MARKER,
                    "source": "Synthetic unit fixture",
                    "verified": True,
                    "user_approved": True,
                    "confidence": 100,
                },
                {
                    "id": ORDINARY_ANSWER_ID,
                    "question": ORDINARY_QUESTION,
                    "text": ORDINARY_ANSWER_MARKER,
                    "source": "Synthetic unit fixture",
                    "verified": True,
                    "user_approved": True,
                    "confidence": 100,
                },
            ],
        })
        profile = store.profile(PROFILE_ID)
        seed_application(store, profile["version"])
        return profile

    def test_legal_answer_review_refused_ordinary_review_accepted_after_reopen(self):
        root, store = self.make_store()
        self.seed(store)
        base = (
            f"/profiles/fixture/applications/{APPLICATION_ID}"
            "/answers/review"
        )
        legal_review = {
            "question_id": QUESTION_ID,
            "question": LEGAL_QUESTION,
            "answer_id": LEGAL_ANSWER_ID,
            "form_fingerprint": FORM_FINGERPRINT,
        }
        ordinary_question_id = "ordinary-interface-question"
        ordinary_review = {
            "question_id": ordinary_question_id,
            "question": ORDINARY_QUESTION,
            "answer_id": ORDINARY_ANSWER_ID,
            "form_fingerprint": FORM_FINGERPRINT,
        }
        with TestClient(create_app(
            store, "http://127.0.0.1:1", root, operation_mode="PERSONAL",
        )) as client:
            refused = client.post(base, json=legal_review)
            self.assertEqual(refused.status_code, 422, refused.text)
            self.assertNotIn(LEGAL_ANSWER_MARKER, refused.text)
            self.assertNotIn(LEGAL_MARKER, refused.text)
            listed = client.get(
                f"/profiles/fixture/applications/{APPLICATION_ID}"
                "/answers/reviews",
            )
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual(listed.json()["reviews"], [])

        store.engine.dispose()
        reopened = Store(store.url)
        try:
            with TestClient(create_app(
                reopened, "http://127.0.0.1:1", root,
                operation_mode="PERSONAL",
            )) as client:
                refused = client.post(base, json=legal_review)
                self.assertEqual(refused.status_code, 422, refused.text)
                accepted = client.post(base, json=ordinary_review)
                self.assertEqual(accepted.status_code, 201, accepted.text)
                body = accepted.json()
                self.assertEqual(body["question_id"], ordinary_question_id)
                self.assertEqual(body["answer_id"], ORDINARY_ANSWER_ID)
                self.assertNotIn(LEGAL_ANSWER_MARKER, accepted.text)
                self.assertNotIn(ORDINARY_ANSWER_MARKER, accepted.text)
                listed = client.get(
                    f"/profiles/fixture/applications/{APPLICATION_ID}"
                    "/answers/reviews",
                )
                self.assertEqual(listed.status_code, 200, listed.text)
                reviews = listed.json()["reviews"]
                self.assertEqual(
                    [row["question_id"] for row in reviews],
                    [ordinary_question_id],
                )
            profile = reopened.profile(PROFILE_ID)
            legal_result = build_preflight_result(
                profile,
                ROUTE,
                questionnaire(LEGAL_QUESTION, answer_id=LEGAL_ANSWER_ID),
                {"resume", "cover-letter"},
                application_id=APPLICATION_ID,
            )
            self.assertEqual(legal_result["result"], "UNKNOWN", legal_result)
            self.assertEqual(
                legal_result["reason"],
                "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
            )
            self.assertEqual(legal_result["mappings"], [])
            self.assertNotIn(LEGAL_ANSWER_MARKER, str(legal_result))
            self.assertNotIn(LEGAL_MARKER, str(legal_result))
            ordinary_result = build_preflight_result(
                profile,
                ROUTE,
                questionnaire(ORDINARY_QUESTION, path="email"),
                {"resume", "cover-letter"},
                application_id=APPLICATION_ID,
            )
            self.assertEqual(ordinary_result["result"], "PASS", ordinary_result)
            self.assertEqual(
                ordinary_result["mappings"][0]["profile_paths"], ["email"],
            )
            self.assertNotIn(LEGAL_ANSWER_MARKER, str(ordinary_result))
            self.assertNotIn(ORDINARY_ANSWER_MARKER, str(ordinary_result))
            audit = table_rows(reopened, m.audit)
            self.assertNotIn(LEGAL_ANSWER_MARKER, json.dumps(audit, default=str))
            self.assertNotIn(LEGAL_MARKER, json.dumps(audit, default=str))
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
