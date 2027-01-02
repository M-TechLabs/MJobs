"""#108: ordinary dead-letter retry after legal profile revision or withdrawal.

Synthetic SQLite, loopback mock ATS and public HTTP only. A queued APPLY_MOCK
operation is dead-lettered, the explicit legal declaration is revised or
withdrawn through the public profile API, and the ordinary
POST /operations/{id}/retry path must fail closed with
APPLICATION_RUN_INPUT_CHANGED. The dead-letter readback must report the same
legal refusal only after that revision, no answer is synthesized, no override
is accepted, and no attempt or operation is created. A nonlegal profile
revision that keeps the same legal value still allows the ordinary retry.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.applications import run_requests
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


PROFILE_ID = "fixture"
REQUEST_ID = "legal-retry-ordinary"
FIELD = "criminal_history_attestation"
EXPLICIT = "SYNTHETIC_RETRY_LEGAL_EXPLICIT_DO_NOT_ECHO"
REPLACEMENT = "SYNTHETIC_RETRY_LEGAL_REVISED_DO_NOT_ECHO"
ANSWER_LABELS = {
    "country": "Country",
    "remote": "Remote role",
    "fixture_question": "Approved fixture answer",
}
FACT_KEYS = ("fact_id", "kind", "text", "source", "confidence", "verified",
             "user_approved")
ANSWER_KEYS = ("id", "question", "text", "source", "confidence", "verified",
               "user_approved")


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


def operation_row(store, operation_id):
    with store.engine.connect() as connection:
        return dict(connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id,
        )).mappings().one())


def audit_payloads(store):
    with store.engine.connect() as connection:
        return [row["payload"] for row in connection.execute(select(m.audit)).mappings()]


def semantic_rows(rows, keys):
    return [{key: row.get(key) for key in keys} for row in rows]


class OrdinaryLegalRetryTests(unittest.TestCase):
    def seed(self, root, *, record_reviews=False, queue=True):
        store = Store(f"sqlite:///{(root / 'retry.db').as_posix()}")
        store.migrate()
        self.addCleanup(store.engine.dispose)
        store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        for row in profile["answers"]:
            row["question"] = ANSWER_LABELS[row["id"]]
        profile["preferences"] = {
            **profile.get("preferences", {}), FIELD: EXPLICIT,
        }
        store.save_profile(profile)
        fixture_context = fixture_server(close_connections=True)
        origin = fixture_context.__enter__()
        self.addCleanup(lambda: fixture_context.__exit__(None, None, None))
        discover(store, origin, PROFILE_ID)
        verify_discovered_jobs(store)
        job = next(row for row in store.jobs(PROFILE_ID) if row["requisition"] == "B")
        application_id = prepare(store, job["id"], PROFILE_ID, root)
        if record_reviews:
            record_mock_slot_reviews(store, application_id, origin)
        operation_id = None
        if queue:
            with TestClient(create_app(
                store, origin, root, operation_mode="FIXTURE",
            )) as client:
                queued = client.post(
                    f"/profiles/{PROFILE_ID}/applications/{application_id}/mock-run",
                    json={"submit": False, "request_id": REQUEST_ID},
                )
                self.assertEqual(queued.status_code, 202, queued.text)
                self.assertEqual(queued.json()["state"], "QUEUED")
                operation_id = queued.json()["operation_id"]
                with store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == operation_id,
                    ).values(
                        state="DEAD_LETTERED", error="RETRY_LIMIT", attempt_count=3,
                        last_attempt_at="2026-12-28T00:00:00Z",
                        dead_lettered_at="2026-12-28T00:01:00Z",
                    ))
        return store, origin, application_id, operation_id

    def test_withdrawal_after_worker_freshness_check_blocks_attempt_reservation(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-reservation-withdrawal-race-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, _, operation_id = self.seed(root, record_reviews=True)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            retried = client.post(f"/operations/{operation_id}/retry")
            self.assertEqual(retried.status_code, 202, retried.text)
        from services.applications import attempt_history
        actual_start_attempt = attempt_history.start_attempt

        def withdraw_before_reservation(target, application, route, documents,
                                        **kwargs):
            current = target.profile(PROFILE_ID)
            new_version = "synthetic-withdrawal-before-attempt-reservation"
            contact = dict(current["contact"])
            preferences = dict(contact.get("preferences") or {})
            preferences[FIELD] = ""
            contact["preferences"] = preferences
            with target.engine.begin() as connection:
                connection.execute(update(m.profiles).where(
                    m.profiles.c.id == PROFILE_ID,
                ).values(version=new_version))
                connection.execute(m.profile_versions.insert().values(
                    id=identity(PROFILE_ID, new_version),
                    profile_id=PROFILE_ID,
                    version=new_version,
                    contact=contact,
                    answers=current["answers"],
                ))
            return actual_start_attempt(
                target, application, route, documents, **kwargs,
            )

        with patch.dict(os.environ, {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": store.url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": origin,
            "MJOBS_OUTPUT_DIR": str(root),
        }), patch(
            "services.applications.attempt_history.start_attempt",
            side_effect=withdraw_before_reservation,
        ), patch(
            "services.applications.mock_adapter.sync_playwright",
            side_effect=AssertionError("browser must not start"),
        ) as browser:
            result = execute_operation(operation_id)
        browser.assert_not_called()
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(
            result["failure"]["code"], "APPLICATION_RUN_INPUT_CHANGED",
        )
        self.assertEqual(store.count("application_attempts"), 0)

    def dead_letter_item(self, client, operation_id):
        listed = client.get(
            "/operations/dead-letter-queue",
            params={"profile_id": PROFILE_ID},
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertNotIn(EXPLICIT, listed.text)
        self.assertNotIn(REPLACEMENT, listed.text)
        item = next(
            row for row in listed.json()["operations"]
            if row["id"] == operation_id
        )
        self.assertNotIn("override", json.dumps(item).lower())
        self.assertNotIn("manager", json.dumps(item).lower())
        return item

    def revise(self, store, origin, root, operation_id, *, value, expect_retry):
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        before_facts = semantic_rows(before_profile["facts"], FACT_KEYS)
        before_operation = operation_row(store, operation_id)
        before_application = store.application(before_operation["entity_id"])
        before_operations = store.count("worker_operations")
        before_attempts = store.count("application_attempts")
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            # Before any legal revision the dead-letter readback must match
            # the actual ordinary retry admission.
            self.assertTrue(self.dead_letter_item(client, operation_id)["retryable"])
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            if value is None:
                payload["name"] = "Synthetic revised name"
            else:
                payload["preferences"][FIELD] = value
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
            self.assertNotIn(EXPLICIT, put.text)
            store_url = store.url
        store.engine.dispose()
        reopened = Store(store_url)
        try:
            with TestClient(create_app(
                reopened, origin, root, operation_mode="FIXTURE",
            )) as retry_client:
                    item = self.dead_letter_item(retry_client, operation_id)
                    retried = retry_client.post(f"/operations/{operation_id}/retry")
                    self.assertNotIn(EXPLICIT, retried.text)
                    self.assertNotIn(REPLACEMENT, retried.text)
                    self.assertNotIn("override", json.dumps(retried.json()).lower())
                    self.assertNotIn("manager", json.dumps(retried.json()).lower())
                    if expect_retry:
                        self.assertEqual(retried.status_code, 202, retried.text)
                        self.assertEqual(retried.json()["state"], "QUEUED")
                        self.assertTrue(item["retryable"], item)
                        self.assertNotIn("retry_blocked_reason", item)
                    else:
                        self.assertEqual(retried.status_code, 409, retried.text)
                        self.assertEqual(
                            retried.json()["detail"]["code"],
                            "APPLICATION_RUN_INPUT_CHANGED",
                        )
                        self.assertFalse(item["retryable"], item)
                        self.assertEqual(
                            item["retry_blocked_reason"],
                            "APPLICATION_RUN_INPUT_CHANGED",
                        )
                    after_operation = operation_row(reopened, operation_id)
                    after_profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        semantic_rows(after_profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    self.assertEqual(
                        semantic_rows(after_profile["facts"], FACT_KEYS),
                        before_facts,
                    )
                    if not expect_retry:
                        self.assertEqual(after_operation["state"], "DEAD_LETTERED")
                        self.assertEqual(after_operation["attempt_count"], 3)
                        self.assertEqual(after_operation["retry_count"], 0)
                        self.assertEqual(
                            after_operation["params"], before_operation["params"],
                        )
                        self.assertEqual(
                            reopened.application(before_application["id"]),
                            before_application,
                        )
                        self.assertEqual(
                            reopened.count("worker_operations"), before_operations,
                        )
                        self.assertEqual(
                            reopened.count("application_attempts"), before_attempts,
                        )
                        self.assertNotIn(EXPLICIT, str(audit_payloads(reopened)))
                        self.assertNotIn(REPLACEMENT, str(audit_payloads(reopened)))
        finally:
            reopened.engine.dispose()

    def test_ordinary_retry_blocks_after_revised_and_withdrawn_legal_value(self):
        for case, value in (("revised", REPLACEMENT), ("withdrawn", "")):
            with self.subTest(case=case):
                directory = tempfile.TemporaryDirectory(
                    prefix=f"mjobs-legal-retry-ordinary-{case}-",
                )
                self.addCleanup(directory.cleanup)
                root = Path(directory.name)
                store, origin, _application_id, operation_id = self.seed(root)
                self.revise(
                    store, origin, root, operation_id,
                    value=value, expect_retry=False,
                )

    def test_ordinary_retry_allows_nonlegal_revision_with_same_legal_value(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-ordinary-control-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, _application_id, operation_id = self.seed(root)
        self.revise(
            store, origin, root, operation_id,
            value=None, expect_retry=True,
        )

    def test_revoked_legal_value_reinstated_with_changed_receipt_allows_retry(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-reinstated-receipt-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            revoked = client.get(f"/profiles/{PROFILE_ID}").json()
            revoked_payload = profile_payload(revoked)
            revoked_payload["preferences"][FIELD] = ""
            put = client.put("/profiles", json=revoked_payload)
            self.assertEqual(put.status_code, 200, put.text)
            refused = client.post(f"/operations/{operation_id}/retry")
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertFalse(
                self.dead_letter_item(client, operation_id)["retryable"],
            )
            reinstated = client.get(f"/profiles/{PROFILE_ID}").json()
            reinstated_payload = profile_payload(reinstated)
            reinstated_payload["preferences"][FIELD] = EXPLICIT
            reinstated_payload["facts"] = [
                {
                    **row,
                    "source": "SYNTHETIC_REAPPROVED_FACT_SOURCE",
                    "confidence": 95,
                    "verified": True,
                    "user_approved": True,
                } if row["id"] == "python" else row
                for row in reinstated_payload["facts"]
            ]
            put = client.put("/profiles", json=reinstated_payload)
            self.assertEqual(put.status_code, 200, put.text)
            self.assertNotIn(EXPLICIT, put.text)
            item = self.dead_letter_item(client, operation_id)
            self.assertTrue(item["retryable"], item)
            self.assertNotIn("retry_blocked_reason", item)
            retried = client.post(f"/operations/{operation_id}/retry")
            self.assertEqual(retried.status_code, 202, retried.text)
            self.assertEqual(retried.json()["state"], "QUEUED")
            self.assertNotIn(EXPLICIT, retried.text)
            self.assertNotIn("override", json.dumps(retried.json()).lower())
            self.assertNotIn("manager", json.dumps(retried.json()).lower())
            after_profile = client.get(f"/profiles/{PROFILE_ID}").json()
            self.assertEqual(after_profile["preferences"][FIELD], EXPLICIT)
            self.assertEqual(
                semantic_rows(after_profile["answers"], ANSWER_KEYS),
                before_answers,
            )
            facts = {row["fact_id"]: row for row in after_profile["facts"]}
            self.assertEqual(facts["python"]["text"], "Python")
            self.assertEqual(
                facts["python"]["source"], "SYNTHETIC_REAPPROVED_FACT_SOURCE",
            )
            self.assertEqual(facts["python"]["confidence"], 95)
            self.assertIs(facts["python"]["user_approved"], True)
            self.assertEqual(facts["sql"]["source"], "fictional-test-profile")
            operation = operation_row(store, operation_id)
            self.assertEqual(operation["state"], "QUEUED")
            self.assertEqual(operation["retry_count"], 1)
            self.assertNotIn(EXPLICIT, str(audit_payloads(store)))
        store.engine.dispose()
        reopened = Store(f"sqlite:///{(root / 'retry.db').as_posix()}")
        try:
            self.assertEqual(reopened.application(application_id)["state"], "PREPARED")
            self.assertEqual(
                reopened.profile(PROFILE_ID)["preferences"][FIELD], EXPLICIT,
            )
            self.assertEqual(
                semantic_rows(reopened.profile(PROFILE_ID)["answers"], ANSWER_KEYS),
                before_answers,
            )
        finally:
            reopened.engine.dispose()

    def test_dead_letter_readback_rechecks_when_profile_version_advances(self):
        for case, legal_value in (("revoked", ""), ("approved", EXPLICIT)):
            with self.subTest(case=case):
                directory = tempfile.TemporaryDirectory(
                    prefix=f"mjobs-legal-retry-version-advance-{case}-",
                )
                self.addCleanup(directory.cleanup)
                root = Path(directory.name)
                store, origin, _application_id, operation_id = self.seed(root)
                store_url = store.url
                original_version = store.profile(PROFILE_ID)["version"]
                original_legal_check = run_requests._legal_profile_changed
                advanced = {"done": False}
                new_version = "synthetic-version-advanced-during-readback-108"

                def advance(connection, application, *args, **kwargs):
                    result = original_legal_check(
                        connection, application, *args, **kwargs,
                    )
                    if not advanced["done"]:
                        advanced["done"] = True
                        pinned = application["profile_version"]
                        row = connection.execute(select(
                            m.profile_versions.c.contact,
                            m.profile_versions.c.answers,
                        ).where(
                            m.profile_versions.c.profile_id == PROFILE_ID,
                            m.profile_versions.c.version == pinned,
                        )).mappings().one()
                        contact = deepcopy(dict(row["contact"]))
                        contact["preferences"][FIELD] = legal_value
                        connection.execute(update(m.profiles).where(
                            m.profiles.c.id == PROFILE_ID,
                        ).values(version=new_version))
                        connection.execute(m.profile_versions.insert().values(
                            id=identity(PROFILE_ID, new_version),
                            profile_id=PROFILE_ID,
                            version=new_version,
                            contact=contact,
                            answers=list(row["answers"]),
                        ))
                        for fact in connection.execute(select(m.facts).where(
                            m.facts.c.profile_id == PROFILE_ID,
                            m.facts.c.version == pinned,
                        )).mappings():
                            data = dict(fact)
                            data["id"] = f"advanced-{fact['id']}"
                            data["version"] = new_version
                            connection.execute(m.facts.insert().values(**data))
                    return result

                with patch.object(
                    run_requests, "_legal_profile_changed", advance,
                ):
                    with TestClient(create_app(
                        store, origin, root, operation_mode="FIXTURE",
                    )) as client:
                        item = self.dead_letter_item(client, operation_id)
                self.assertTrue(advanced["done"])
                if legal_value:
                    self.assertTrue(item["retryable"], item)
                    self.assertNotIn("retry_blocked_reason", item)
                else:
                    self.assertFalse(item["retryable"], item)
                    self.assertEqual(
                        item["retry_blocked_reason"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                store.engine.dispose()
                reopened = Store(store_url)
                try:
                    self.assertEqual(
                        reopened.profile(PROFILE_ID)["version"], original_version,
                    )
                    self.assertEqual(
                        reopened.profile(PROFILE_ID)["preferences"][FIELD],
                        EXPLICIT,
                    )
                    with TestClient(create_app(
                        reopened, origin, root, operation_mode="FIXTURE",
                    )) as client:
                        stable = self.dead_letter_item(client, operation_id)
                        self.assertTrue(stable["retryable"], stable)
                        retried = client.post(f"/operations/{operation_id}/retry")
                        self.assertEqual(retried.status_code, 202, retried.text)
                finally:
                    reopened.engine.dispose()

    def test_identical_text_copy_does_not_replace_unapproved_source_fact(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-duplicate-fact-text-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        before_facts = semantic_rows(before_profile["facts"], FACT_KEYS)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["facts"] = [
                {
                    **row,
                    "user_approved": False,
                } if row["id"] == "python" else row
                for row in payload["facts"]
            ] + [{
                "id": "python-copy",
                "kind": "skill",
                "text": "Python",
                "source": "SYNTHETIC_IDENTICAL_TEXT_COPY",
                "confidence": 100,
                "verified": True,
                "user_approved": True,
            }]
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
            store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    listed = client.get(
                        "/operations/dead-letter-queue",
                        params={"profile_id": PROFILE_ID},
                    )
                    self.assertEqual(listed.status_code, 200, listed.text)
                    item = next(
                        row for row in listed.json()["operations"]
                        if row["id"] == operation_id
                    )
                    self.assertFalse(item["retryable"], item)
                    self.assertEqual(
                        item["retry_blocked_reason"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    refusals = []
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        retried = client.post(
                            f"/operations/{operation_id}/retry",
                        )
                        refusals.append(retried)
                    adapter.assert_not_called()
                    browser.assert_not_called()
                    self.assertEqual(retried.status_code, 409, retried.text)
                    self.assertEqual(
                        retried.json()["detail"]["code"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    self.assertNotIn(EXPLICIT, listed.text)
                    self.assertNotIn(EXPLICIT, retried.text)
                    self.assertNotIn("override", json.dumps(retried.json()).lower())
                    self.assertNotIn("manager", json.dumps(retried.json()).lower())
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "DEAD_LETTERED")
                    self.assertEqual(operation["attempt_count"], 3)
                    self.assertEqual(operation["retry_count"], 0)
                    self.assertEqual(reopened.count("worker_operations"), 1)
                    self.assertEqual(reopened.count("application_attempts"), 0)
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(profile["preferences"][FIELD], EXPLICIT)
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    facts = {row["fact_id"]: row for row in profile["facts"]}
                    self.assertIs(facts["python"]["user_approved"], False)
                    self.assertEqual(facts["python"]["text"], "Python")
                    self.assertIs(facts["python-copy"]["user_approved"], True)
                    self.assertEqual(facts["python-copy"]["text"], "Python")
                    pinned = reopened.profile(
                        PROFILE_ID, before_profile["version"],
                    )
                    self.assertEqual(
                        semantic_rows(pinned["facts"], FACT_KEYS),
                        before_facts,
                    )
                    self.assertEqual(
                        reopened.application(application_id)["fact_ids"],
                        ["python", "sql"],
                    )
            finally:
                reopened.engine.dispose()

    def test_legacy_row_id_replacement_cannot_mask_unapproved_logical_source(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-legacy-row-id-mask-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        pinned_python_row_id = next(
            row["id"] for row in before_profile["facts"]
            if row["fact_id"] == "python"
        )
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["facts"] = [
                {**row, "user_approved": False}
                if row["id"] == "python" else row
                for row in payload["facts"]
            ] + [{
                "id": pinned_python_row_id,
                "kind": "skill",
                "text": "Python",
                "source": "SYNTHETIC_LEGACY_ROW_ID_REPLACEMENT",
                "confidence": 100,
                "verified": True,
                "user_approved": True,
            }]
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
            store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    listed = client.get(
                        "/operations/dead-letter-queue",
                        params={"profile_id": PROFILE_ID},
                    )
                    self.assertEqual(listed.status_code, 200, listed.text)
                    item = next(
                        row for row in listed.json()["operations"]
                        if row["id"] == operation_id
                    )
                    self.assertFalse(item["retryable"], item)
                    self.assertEqual(
                        item["retry_blocked_reason"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        retried = client.post(
                            f"/operations/{operation_id}/retry",
                        )
                    adapter.assert_not_called()
                    browser.assert_not_called()
                    self.assertEqual(retried.status_code, 409, retried.text)
                    self.assertEqual(
                        retried.json()["detail"]["code"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "DEAD_LETTERED")
                    self.assertEqual(reopened.count("application_attempts"), 0)
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    facts = {row["fact_id"]: row for row in profile["facts"]}
                    self.assertIs(facts["python"]["user_approved"], False)
                    self.assertIs(
                        facts[pinned_python_row_id]["user_approved"], True,
                    )
                    self.assertEqual(
                        reopened.application(application_id)["fact_ids"],
                        ["python", "sql"],
                    )
            finally:
                reopened.engine.dispose()

    def test_legacy_row_id_same_source_replay_is_stable_across_reopen(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-legacy-row-id-replay-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        current = store.profile(PROFILE_ID)
        current["name"] = "Synthetic legacy row-id roundtrip"
        store.save_profile(current)
        legacy_profile = store.profile(PROFILE_ID)
        legacy_fact_ids = sorted(
            row["fact_id"] for row in legacy_profile["facts"]
        )
        pinned_row_ids = sorted(
            row["id"] for row in before_profile["facts"]
        )
        self.assertEqual(legacy_fact_ids, pinned_row_ids)
        store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    if not replay:
                        item = self.dead_letter_item(client, operation_id)
                        self.assertTrue(item["retryable"], item)
                        self.assertNotIn("retry_blocked_reason", item)
                        retried = client.post(
                            f"/operations/{operation_id}/retry",
                        )
                        self.assertEqual(retried.status_code, 202, retried.text)
                        self.assertEqual(retried.json()["state"], "QUEUED")
                    else:
                        queued = client.get(f"/operations/{operation_id}")
                        self.assertEqual(queued.status_code, 200, queued.text)
                        self.assertEqual(queued.json()["state"], "QUEUED")
                    replayed = client.post(
                        f"/profiles/{PROFILE_ID}/applications/"
                        f"{application_id}/mock-run",
                        json={"submit": False, "request_id": REQUEST_ID},
                    )
                    self.assertEqual(replayed.status_code, 202, replayed.text)
                    self.assertEqual(
                        replayed.json()["operation_id"], operation_id,
                    )
                    self.assertEqual(replayed.json()["state"], "QUEUED")
                    if replay:
                        self.assertTrue(replayed.json()["replayed"])
                    self.assertEqual(reopened.count("worker_operations"), 1)
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        sorted(row["fact_id"] for row in profile["facts"]),
                        pinned_row_ids,
                    )
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "QUEUED")
                    self.assertEqual(operation["retry_count"], 1)
            finally:
                reopened.engine.dispose()

    def test_retry_admission_then_legacy_row_id_replacement_withholds_unsafe_write(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-legacy-row-id-write-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(
            root, record_reviews=True,
        )
        before_profile = store.profile(PROFILE_ID)
        before_facts = semantic_rows(before_profile["facts"], FACT_KEYS)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        pinned_python_row_id = next(
            row["id"] for row in before_profile["facts"]
            if row["fact_id"] == "python"
        )
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            retried = client.post(f"/operations/{operation_id}/retry")
            self.assertEqual(retried.status_code, 202, retried.text)
            self.assertEqual(retried.json()["state"], "QUEUED")
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["facts"] = [
                {**row, "user_approved": False}
                if row["id"] == "python" else row
                for row in payload["facts"]
            ] + [{
                "id": pinned_python_row_id,
                "kind": "skill",
                "text": "Python",
                "source": "SYNTHETIC_LEGACY_ROW_ID_REPLACEMENT",
                "confidence": 100,
                "verified": True,
                "user_approved": True,
            }]
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
            before_operation = operation_row(store, operation_id)
            before_application = store.application(application_id)
            before_operations = store.count("worker_operations")
            before_attempts = store.count("application_attempts")
            store_url = store.url
        store.engine.dispose()
        reopened = Store(store_url)
        try:
            with patch.dict(os.environ, {
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_DATABASE_URL": reopened.url,
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_MOCK_ORIGIN": origin,
                "MJOBS_OUTPUT_DIR": str(root),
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
            self.assertEqual(
                result["failure"]["code"], "APPLICATION_RUN_INPUT_CHANGED",
            )
            after_operation = operation_row(reopened, operation_id)
            self.assertEqual(after_operation["state"], "BLOCKED")
            self.assertEqual(
                after_operation["error"], "APPLICATION_RUN_INPUT_CHANGED",
            )
            self.assertEqual(
                after_operation["params"], before_operation["params"],
            )
            self.assertEqual(
                after_operation["retry_count"], before_operation["retry_count"],
            )
            self.assertEqual(
                reopened.application(application_id), before_application,
            )
            self.assertEqual(
                reopened.count("worker_operations"), before_operations,
            )
            self.assertEqual(
                reopened.count("application_attempts"), before_attempts,
            )
            current_profile = reopened.profile(PROFILE_ID)
            facts = {
                row["fact_id"]: row for row in current_profile["facts"]
            }
            self.assertIs(facts["python"]["user_approved"], False)
            self.assertIs(
                facts[pinned_python_row_id]["user_approved"], True,
            )
            self.assertEqual(
                semantic_rows(current_profile["answers"], ANSWER_KEYS),
                before_answers,
            )
            pinned = reopened.profile(
                PROFILE_ID, before_application["profile_version"],
            )
            self.assertEqual(
                semantic_rows(pinned["facts"], FACT_KEYS), before_facts,
            )
            self.assertNotIn("override", json.dumps(result).lower())
            self.assertNotIn("manager", json.dumps(result).lower())
        finally:
            reopened.engine.dispose()

    def test_retry_admission_then_revoked_approved_fact_withholds_unsafe_write(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-approved-fact-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(
            root, record_reviews=True,
        )
        before_profile = store.profile(PROFILE_ID)
        before_facts = semantic_rows(before_profile["facts"], FACT_KEYS)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            retried = client.post(f"/operations/{operation_id}/retry")
            self.assertEqual(retried.status_code, 202, retried.text)
            self.assertEqual(retried.json()["state"], "QUEUED")
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["facts"] = [
                {**row, "user_approved": False} if row["id"] == "python" else row
                for row in payload["facts"]
            ]
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
            before_operation = operation_row(store, operation_id)
            before_application = store.application(application_id)
            before_operations = store.count("worker_operations")
            before_attempts = store.count("application_attempts")
            store_url = store.url
        store.engine.dispose()
        reopened = Store(store_url)
        try:
            with patch.dict(os.environ, {
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_DATABASE_URL": reopened.url,
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_MOCK_ORIGIN": origin,
                "MJOBS_OUTPUT_DIR": str(root),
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
            self.assertEqual(
                result["failure"]["code"], "APPLICATION_RUN_INPUT_CHANGED",
            )
            after_operation = operation_row(reopened, operation_id)
            self.assertEqual(after_operation["state"], "BLOCKED")
            self.assertEqual(
                after_operation["error"], "APPLICATION_RUN_INPUT_CHANGED",
            )
            self.assertEqual(after_operation["params"], before_operation["params"])
            self.assertEqual(
                after_operation["retry_count"], before_operation["retry_count"],
            )
            self.assertEqual(
                reopened.application(application_id), before_application,
            )
            self.assertEqual(
                reopened.count("worker_operations"), before_operations,
            )
            self.assertEqual(
                reopened.count("application_attempts"), before_attempts,
            )
            current_profile = reopened.profile(PROFILE_ID)
            current_facts = {
                row["fact_id"]: row for row in current_profile["facts"]
            }
            self.assertEqual(set(current_facts), {"python", "sql"})
            self.assertIs(current_facts["python"]["user_approved"], False)
            self.assertIs(current_facts["sql"]["user_approved"], True)
            self.assertEqual(
                semantic_rows(current_profile["answers"], ANSWER_KEYS),
                before_answers,
            )
            pinned = reopened.profile(
                PROFILE_ID, before_application["profile_version"],
            )
            self.assertEqual(
                semantic_rows(pinned["facts"], FACT_KEYS), before_facts,
            )
            self.assertNotIn("override", json.dumps(result).lower())
            self.assertNotIn("manager", json.dumps(result).lower())
        finally:
            reopened.engine.dispose()

    def test_retry_admission_then_withdrawn_legal_value_withholds_unsafe_write(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-admitted-withdrawal-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_facts = semantic_rows(before_profile["facts"], FACT_KEYS)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            retried = client.post(f"/operations/{operation_id}/retry")
            self.assertEqual(retried.status_code, 202, retried.text)
            self.assertEqual(retried.json()["state"], "QUEUED")
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["preferences"][FIELD] = ""
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
            self.assertNotIn(EXPLICIT, put.text)
            before_operation = operation_row(store, operation_id)
            before_application = store.application(application_id)
            before_operations = store.count("worker_operations")
            before_attempts = store.count("application_attempts")
            store_url = store.url
        store.engine.dispose()
        reopened = Store(store_url)
        try:
            with patch.dict(os.environ, {
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_DATABASE_URL": reopened.url,
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_MOCK_ORIGIN": origin,
                "MJOBS_OUTPUT_DIR": str(root),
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
            self.assertEqual(
                result["failure"]["code"], "APPLICATION_RUN_INPUT_CHANGED",
            )
            after_operation = operation_row(reopened, operation_id)
            self.assertEqual(after_operation["state"], "BLOCKED")
            self.assertEqual(
                after_operation["error"], "APPLICATION_RUN_INPUT_CHANGED",
            )
            self.assertEqual(after_operation["params"], before_operation["params"])
            self.assertEqual(
                after_operation["retry_count"], before_operation["retry_count"],
            )
            self.assertEqual(
                reopened.application(application_id), before_application,
            )
            self.assertEqual(
                reopened.count("worker_operations"), before_operations,
            )
            self.assertEqual(
                reopened.count("application_attempts"), before_attempts,
            )
            current_profile = reopened.profile(PROFILE_ID)
            self.assertEqual(current_profile["preferences"][FIELD], "")
            self.assertEqual(
                semantic_rows(current_profile["answers"], ANSWER_KEYS),
                before_answers,
            )
            self.assertEqual(
                semantic_rows(current_profile["facts"], FACT_KEYS),
                before_facts,
            )
            self.assertNotIn(EXPLICIT, str(audit_payloads(reopened)))
            self.assertNotIn("override", json.dumps(result).lower())
            self.assertNotIn("manager", json.dumps(result).lower())
        finally:
            reopened.engine.dispose()

    def queue_dead_letter(self, store, origin, root, application_id,
                          request_id):
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            queued = client.post(
                f"/profiles/{PROFILE_ID}/applications/{application_id}/mock-run",
                json={"submit": False, "request_id": request_id},
            )
            self.assertEqual(queued.status_code, 202, queued.text)
            self.assertEqual(queued.json()["state"], "QUEUED")
            operation_id = queued.json()["operation_id"]
            with store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == operation_id,
                ).values(
                    state="DEAD_LETTERED", error="RETRY_LIMIT", attempt_count=3,
                    last_attempt_at="2026-12-28T00:00:00Z",
                    dead_lettered_at="2026-12-28T00:01:00Z",
                ))
        return operation_id

    def legacy_restore_and_reprepare(self, root, *, name):
        store, origin, _application_id, _ = self.seed(root, queue=False)
        before = store.profile(PROFILE_ID)
        before_facts = semantic_rows(before["facts"], FACT_KEYS)
        before_answers = semantic_rows(before["answers"], ANSWER_KEYS)
        logical_ids = {row["text"]: row["fact_id"] for row in before["facts"]}
        pinned_row_ids = sorted(row["id"] for row in before["facts"])
        legacy = store.profile(PROFILE_ID)
        legacy["name"] = name
        store.save_profile(legacy)
        legacy_profile = store.profile(PROFILE_ID)
        self.assertEqual(
            sorted(row["fact_id"] for row in legacy_profile["facts"]),
            pinned_row_ids,
        )
        job = next(
            row for row in store.jobs(PROFILE_ID) if row["requisition"] == "B"
        )
        application_id = prepare(store, job["id"], PROFILE_ID, root)
        self.assertEqual(
            store.application(application_id)["profile_version"],
            legacy_profile["version"],
        )
        self.assertEqual(
            sorted(store.application(application_id)["fact_ids"]),
            pinned_row_ids,
        )
        return (
            store, origin, application_id, before_facts, before_answers,
            logical_ids, legacy_profile,
        )

    def test_repeated_legacy_restore_same_source_chain_allows_retry_across_reopen(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-legacy-chain-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, _application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        pinned_row_ids = sorted(row["id"] for row in before_profile["facts"])
        logical_fact_ids = sorted(
            row["fact_id"] for row in before_profile["facts"]
        )
        first = store.profile(PROFILE_ID)
        first["name"] = "Synthetic legacy restore one"
        store.save_profile(first)
        first_restore = store.profile(PROFILE_ID)
        self.assertEqual(
            sorted(row["fact_id"] for row in first_restore["facts"]),
            pinned_row_ids,
        )
        first_restore_row_ids = sorted(
            row["id"] for row in first_restore["facts"]
        )
        second = store.profile(PROFILE_ID)
        second["name"] = "Synthetic legacy restore two"
        store.save_profile(second)
        current = store.profile(PROFILE_ID)
        current_fact_ids = sorted(
            row["fact_id"] for row in current["facts"]
        )
        self.assertEqual(current_fact_ids, first_restore_row_ids)
        self.assertNotEqual(current_fact_ids, pinned_row_ids)
        self.assertNotEqual(current_fact_ids, logical_fact_ids)
        self.assertTrue(all(row["user_approved"] for row in current["facts"]))
        store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        if not replay:
                            item = self.dead_letter_item(client, operation_id)
                            self.assertTrue(item["retryable"], item)
                            self.assertNotIn("retry_blocked_reason", item)
                            retried = client.post(
                                f"/operations/{operation_id}/retry",
                            )
                            self.assertEqual(
                                retried.status_code, 202, retried.text,
                            )
                            self.assertEqual(retried.json()["state"], "QUEUED")
                        else:
                            queued = client.get(f"/operations/{operation_id}")
                            self.assertEqual(queued.status_code, 200, queued.text)
                            self.assertEqual(queued.json()["state"], "QUEUED")
                        replayed = client.post(
                            f"/profiles/{PROFILE_ID}/applications/"
                            f"{_application_id}/mock-run",
                            json={"submit": False, "request_id": REQUEST_ID},
                        )
                        adapter.assert_not_called()
                        browser.assert_not_called()
                    self.assertEqual(
                        replayed.status_code, 202, replayed.text,
                    )
                    self.assertEqual(
                        replayed.json()["operation_id"], operation_id,
                    )
                    self.assertEqual(replayed.json()["state"], "QUEUED")
                    if replay:
                        self.assertTrue(replayed.json()["replayed"])
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        sorted(row["fact_id"] for row in profile["facts"]),
                        current_fact_ids,
                    )
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "QUEUED")
                    self.assertEqual(operation["retry_count"], 1)
            finally:
                reopened.engine.dispose()

    def test_legacy_restore_then_logical_reidentification_allows_retry_across_reopen(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-legacy-reidentify-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (
            store, origin, application_id, _before_facts, before_answers,
            logical_ids, _legacy_profile,
        ) = self.legacy_restore_and_reprepare(
            root, name="Synthetic legacy restore before reidentification",
        )
        request_id = "legal-retry-legacy-reidentify"
        operation_id = self.queue_dead_letter(
            store, origin, root, application_id, request_id,
        )
        logical_fact_ids = sorted(logical_ids.values())
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            for row in payload["facts"]:
                row["id"] = logical_ids[row["text"]]
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        current_profile = store.profile(PROFILE_ID)
        self.assertEqual(
            sorted(row["fact_id"] for row in current_profile["facts"]),
            logical_fact_ids,
        )
        self.assertTrue(
            all(row["user_approved"] for row in current_profile["facts"])
        )
        store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        if not replay:
                            item = self.dead_letter_item(client, operation_id)
                            self.assertTrue(item["retryable"], item)
                            self.assertNotIn("retry_blocked_reason", item)
                            retried = client.post(
                                f"/operations/{operation_id}/retry",
                            )
                            self.assertEqual(
                                retried.status_code, 202, retried.text,
                            )
                            self.assertEqual(retried.json()["state"], "QUEUED")
                        else:
                            queued = client.get(f"/operations/{operation_id}")
                            self.assertEqual(queued.status_code, 200, queued.text)
                            self.assertEqual(queued.json()["state"], "QUEUED")
                        replayed = client.post(
                            f"/profiles/{PROFILE_ID}/applications/"
                            f"{application_id}/mock-run",
                            json={"submit": False, "request_id": request_id},
                        )
                        adapter.assert_not_called()
                        browser.assert_not_called()
                    self.assertEqual(
                        replayed.status_code, 202, replayed.text,
                    )
                    self.assertEqual(
                        replayed.json()["operation_id"], operation_id,
                    )
                    self.assertEqual(replayed.json()["state"], "QUEUED")
                    if replay:
                        self.assertTrue(replayed.json()["replayed"])
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        sorted(row["fact_id"] for row in profile["facts"]),
                        logical_fact_ids,
                    )
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "QUEUED")
                    self.assertEqual(operation["retry_count"], 1)
            finally:
                reopened.engine.dispose()

    def test_archived_approved_same_text_copy_does_not_rescue_withdrawn_reidentified_source(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-archived-copy-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (
            store, origin, application_id, before_facts, before_answers,
            logical_ids, _legacy_profile,
        ) = self.legacy_restore_and_reprepare(
            root, name="Synthetic legacy restore before withdrawal",
        )
        request_id = "legal-retry-legacy-archived-copy"
        operation_id = self.queue_dead_letter(
            store, origin, root, application_id, request_id,
        )
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            for row in payload["facts"]:
                row["id"] = logical_ids[row["text"]]
                if row["text"] == "Python":
                    row["user_approved"] = False
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        current_profile = store.profile(PROFILE_ID)
        current_version = current_profile["version"]
        facts = {row["fact_id"]: row for row in current_profile["facts"]}
        self.assertIs(facts["python"]["user_approved"], False)
        with store.engine.connect() as connection:
            archived = [
                dict(row) for row in connection.execute(select(m.facts).where(
                    m.facts.c.profile_id == PROFILE_ID,
                    m.facts.c.version != current_version,
                    m.facts.c.fact_id == "python",
                    m.facts.c.user_approved.is_(True),
                )).mappings()
            ]
        self.assertTrue(archived)
        store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    listed = client.get(
                        "/operations/dead-letter-queue",
                        params={"profile_id": PROFILE_ID},
                    )
                    self.assertEqual(listed.status_code, 200, listed.text)
                    item = next(
                        row for row in listed.json()["operations"]
                        if row["id"] == operation_id
                    )
                    self.assertFalse(item["retryable"], item)
                    self.assertEqual(
                        item["retry_blocked_reason"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        retried = client.post(
                            f"/operations/{operation_id}/retry",
                        )
                    adapter.assert_not_called()
                    browser.assert_not_called()
                    self.assertEqual(retried.status_code, 409, retried.text)
                    self.assertEqual(
                        retried.json()["detail"]["code"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "DEAD_LETTERED")
                    self.assertEqual(operation["retry_count"], 0)
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    self.assertEqual(
                        reopened.count("application_attempts"), 0,
                    )
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    facts = {
                        row["fact_id"]: row for row in profile["facts"]
                    }
                    self.assertIs(facts["python"]["user_approved"], False)
                    self.assertEqual(facts["python"]["text"], "Python")
                    pinned = reopened.profile(
                        PROFILE_ID,
                        reopened.application(application_id)["profile_version"],
                    )
                    self.assertTrue(
                        all(row["user_approved"] for row in pinned["facts"])
                    )
            finally:
                reopened.engine.dispose()

    def test_duplicate_persisted_current_fact_identifier_blocks_retry(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-duplicate-identifier-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic duplicate persisted identifier"
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        current_version = store.profile(PROFILE_ID)["version"]
        with store.engine.begin() as connection:
            connection.execute(update(m.facts).where(
                m.facts.c.profile_id == PROFILE_ID,
                m.facts.c.version == current_version,
                m.facts.c.fact_id == "python",
            ).values(user_approved=False))
            connection.execute(m.facts.insert().values(
                id="synthetic-duplicate-python-row",
                profile_id=PROFILE_ID, version=current_version,
                fact_id="python", kind="skill", text="Python",
                source="SYNTHETIC_DUPLICATE_IDENTIFIER",
                verified=True, user_approved=True, confidence=100,
            ))
        store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    listed = client.get(
                        "/operations/dead-letter-queue",
                        params={"profile_id": PROFILE_ID},
                    )
                    self.assertEqual(listed.status_code, 200, listed.text)
                    item = next(
                        row for row in listed.json()["operations"]
                        if row["id"] == operation_id
                    )
                    self.assertFalse(item["retryable"], item)
                    self.assertEqual(
                        item["retry_blocked_reason"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        retried = client.post(
                            f"/operations/{operation_id}/retry",
                        )
                    adapter.assert_not_called()
                    browser.assert_not_called()
                    self.assertEqual(retried.status_code, 409, retried.text)
                    self.assertEqual(
                        retried.json()["detail"]["code"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "DEAD_LETTERED")
                    self.assertEqual(operation["retry_count"], 0)
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    self.assertEqual(
                        reopened.count("application_attempts"), 0,
                    )
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    python_rows = [
                        row for row in profile["facts"]
                        if row["fact_id"] == "python"
                    ]
                    self.assertEqual(len(python_rows), 2)
                    self.assertEqual(
                        sorted(row["user_approved"] for row in python_rows),
                        [False, True],
                    )
                    self.assertTrue(all(
                        row["text"] == "Python" for row in python_rows
                    ))
            finally:
                reopened.engine.dispose()

    def test_noop_legacy_restore_duplicates_preserve_same_source_retry(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-noop-legacy-duplicates-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        logical_fact_ids = sorted(
            row["fact_id"] for row in before_profile["facts"]
        )
        pinned_row_ids = sorted(row["id"] for row in before_profile["facts"])
        store.save_profile(store.profile(PROFILE_ID))
        noop_profile = store.profile(PROFILE_ID)
        self.assertEqual(noop_profile["version"], before_profile["version"])
        self.assertEqual(len(noop_profile["facts"]), 4)
        self.assertEqual(
            sorted(row["fact_id"] for row in noop_profile["facts"]),
            sorted([*logical_fact_ids, *pinned_row_ids]),
        )
        store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        if not replay:
                            item = self.dead_letter_item(client, operation_id)
                            self.assertTrue(item["retryable"], item)
                            current = client.get(
                                f"/profiles/{PROFILE_ID}",
                            ).json()
                            payload = profile_payload(current)
                            payload["name"] = (
                                "Synthetic no-op legacy restore then edit"
                            )
                            put = client.put("/profiles", json=payload)
                            self.assertEqual(put.status_code, 200, put.text)
                            item = self.dead_letter_item(client, operation_id)
                            self.assertTrue(item["retryable"], item)
                            self.assertNotIn("retry_blocked_reason", item)
                            retried = client.post(
                                f"/operations/{operation_id}/retry",
                            )
                            self.assertEqual(
                                retried.status_code, 202, retried.text,
                            )
                            self.assertEqual(retried.json()["state"], "QUEUED")
                        else:
                            queued = client.get(f"/operations/{operation_id}")
                            self.assertEqual(queued.status_code, 200, queued.text)
                            self.assertEqual(queued.json()["state"], "QUEUED")
                        replayed = client.post(
                            f"/profiles/{PROFILE_ID}/applications/"
                            f"{application_id}/mock-run",
                            json={"submit": False, "request_id": REQUEST_ID},
                        )
                        adapter.assert_not_called()
                        browser.assert_not_called()
                    self.assertEqual(
                        replayed.status_code, 202, replayed.text,
                    )
                    self.assertEqual(
                        replayed.json()["operation_id"], operation_id,
                    )
                    self.assertEqual(replayed.json()["state"], "QUEUED")
                    if replay:
                        self.assertTrue(replayed.json()["replayed"])
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(len(profile["facts"]), 4)
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "QUEUED")
                    self.assertEqual(operation["retry_count"], 1)
            finally:
                reopened.engine.dispose()

    def test_historical_alias_withdrawn_keeps_explicit_logical_approval_retryable(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-withdrawn-alias-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        pinned_row_ids = sorted(row["id"] for row in before_profile["facts"])
        pinned_python_row_id = next(
            row["id"] for row in before_profile["facts"]
            if row["fact_id"] == "python"
        )
        legacy = store.profile(PROFILE_ID)
        legacy["name"] = "Synthetic legacy restore before fork"
        store.save_profile(legacy)
        self.assertEqual(
            sorted(row["fact_id"] for row in store.profile(PROFILE_ID)["facts"]),
            pinned_row_ids,
        )
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic intermediate logical fork"
            payload["facts"].append({
                "id": "python",
                "kind": "skill",
                "text": "Python",
                "source": "SYNTHETIC_INTERMEDIATE_FORK",
                "confidence": 100,
                "verified": True,
                "user_approved": True,
            })
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic later approval withdraws legacy branch"
            for row in payload["facts"]:
                if row["id"] == pinned_python_row_id:
                    row["user_approved"] = False
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        withdrawn_profile = store.profile(PROFILE_ID)
        withdrawn_facts = {
            row["fact_id"]: row for row in withdrawn_profile["facts"]
        }
        self.assertIs(withdrawn_facts["python"]["user_approved"], True)
        self.assertIs(
            withdrawn_facts[pinned_python_row_id]["user_approved"], False,
        )
        store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        if not replay:
                            item = self.dead_letter_item(client, operation_id)
                            self.assertTrue(item["retryable"], item)
                            self.assertNotIn("retry_blocked_reason", item)
                            retried = client.post(
                                f"/operations/{operation_id}/retry",
                            )
                            self.assertEqual(
                                retried.status_code, 202, retried.text,
                            )
                            self.assertEqual(retried.json()["state"], "QUEUED")
                        else:
                            queued = client.get(f"/operations/{operation_id}")
                            self.assertEqual(queued.status_code, 200, queued.text)
                            self.assertEqual(queued.json()["state"], "QUEUED")
                        replayed = client.post(
                            f"/profiles/{PROFILE_ID}/applications/"
                            f"{application_id}/mock-run",
                            json={"submit": False, "request_id": REQUEST_ID},
                        )
                        adapter.assert_not_called()
                        browser.assert_not_called()
                    self.assertEqual(
                        replayed.status_code, 202, replayed.text,
                    )
                    self.assertEqual(
                        replayed.json()["operation_id"], operation_id,
                    )
                    self.assertEqual(replayed.json()["state"], "QUEUED")
                    if replay:
                        self.assertTrue(replayed.json()["replayed"])
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    current_facts = {
                        row["fact_id"]: row for row in profile["facts"]
                    }
                    self.assertIs(
                        current_facts["python"]["user_approved"], True,
                    )
                    self.assertIs(
                        current_facts[pinned_python_row_id]["user_approved"],
                        False,
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "QUEUED")
                    self.assertEqual(operation["retry_count"], 1)
            finally:
                reopened.engine.dispose()
        reopened = Store(store_url)
        try:
            with TestClient(create_app(
                reopened, origin, root, operation_mode="FIXTURE",
            )) as client:
                current = client.get(f"/profiles/{PROFILE_ID}").json()
                payload = profile_payload(current)
                payload["name"] = "Synthetic later explicit logical value change"
                for row in payload["facts"]:
                    if row["id"] == "python":
                        row["text"] = "Python-Later-Changed"
                put = client.put("/profiles", json=payload)
                self.assertEqual(put.status_code, 200, put.text)
            with patch.dict(os.environ, {
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_DATABASE_URL": reopened.url,
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_MOCK_ORIGIN": origin,
                "MJOBS_OUTPUT_DIR": str(root),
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
            self.assertEqual(
                result["failure"]["code"], "APPLICATION_RUN_INPUT_CHANGED",
            )
            operation = operation_row(reopened, operation_id)
            self.assertEqual(operation["state"], "BLOCKED")
            self.assertEqual(
                operation["error"], "APPLICATION_RUN_INPUT_CHANGED",
            )
            self.assertEqual(reopened.count("worker_operations"), 1)
            self.assertEqual(reopened.count("application_attempts"), 0)
            profile = reopened.profile(PROFILE_ID)
            self.assertEqual(
                semantic_rows(profile["answers"], ANSWER_KEYS),
                before_answers,
            )
            current_facts = {
                row["fact_id"]: row for row in profile["facts"]
            }
            self.assertEqual(
                current_facts["python"]["text"], "Python-Later-Changed",
            )
        finally:
            reopened.engine.dispose()

    def test_historical_alias_retired_keeps_explicit_logical_approval_retryable(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-retired-alias-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        pinned_row_ids = sorted(row["id"] for row in before_profile["facts"])
        pinned_python_row_id = next(
            row["id"] for row in before_profile["facts"]
            if row["fact_id"] == "python"
        )
        legacy = store.profile(PROFILE_ID)
        legacy["name"] = "Synthetic legacy restore before retirement"
        store.save_profile(legacy)
        self.assertEqual(
            sorted(row["fact_id"] for row in store.profile(PROFILE_ID)["facts"]),
            pinned_row_ids,
        )
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic intermediate logical fork"
            payload["facts"].append({
                "id": "python",
                "kind": "skill",
                "text": "Python",
                "source": "SYNTHETIC_INTERMEDIATE_FORK",
                "confidence": 100,
                "verified": True,
                "user_approved": True,
            })
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic later approval retires legacy alias"
            payload["facts"] = [
                row for row in payload["facts"]
                if row["id"] != pinned_python_row_id
            ]
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        final_profile = store.profile(PROFILE_ID)
        final_fact_ids = sorted(
            row["fact_id"] for row in final_profile["facts"]
        )
        self.assertIn("python", final_fact_ids)
        self.assertNotIn(pinned_python_row_id, final_fact_ids)
        store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        if not replay:
                            item = self.dead_letter_item(client, operation_id)
                            self.assertTrue(item["retryable"], item)
                            self.assertNotIn("retry_blocked_reason", item)
                            retried = client.post(
                                f"/operations/{operation_id}/retry",
                            )
                            self.assertEqual(
                                retried.status_code, 202, retried.text,
                            )
                            self.assertEqual(retried.json()["state"], "QUEUED")
                        else:
                            queued = client.get(f"/operations/{operation_id}")
                            self.assertEqual(queued.status_code, 200, queued.text)
                            self.assertEqual(queued.json()["state"], "QUEUED")
                        replayed = client.post(
                            f"/profiles/{PROFILE_ID}/applications/"
                            f"{application_id}/mock-run",
                            json={"submit": False, "request_id": REQUEST_ID},
                        )
                        adapter.assert_not_called()
                        browser.assert_not_called()
                    self.assertEqual(
                        replayed.status_code, 202, replayed.text,
                    )
                    self.assertEqual(
                        replayed.json()["operation_id"], operation_id,
                    )
                    self.assertEqual(replayed.json()["state"], "QUEUED")
                    if replay:
                        self.assertTrue(replayed.json()["replayed"])
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    current_facts = {
                        row["fact_id"]: row for row in profile["facts"]
                    }
                    self.assertIs(
                        current_facts["python"]["user_approved"], True,
                    )
                    self.assertNotIn(pinned_python_row_id, current_facts)
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "QUEUED")
                    self.assertEqual(operation["retry_count"], 1)
            finally:
                reopened.engine.dispose()

    def test_unresolved_approved_fork_blocks_explicit_logical_retry(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-unresolved-approved-fork-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, _application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        pinned_python_row_id = next(
            row["id"] for row in before_profile["facts"]
            if row["fact_id"] == "python"
        )
        legacy = store.profile(PROFILE_ID)
        legacy["name"] = "Synthetic legacy restore before unresolved fork"
        store.save_profile(legacy)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic unresolved approved fork"
            payload["facts"] = [
                row for row in payload["facts"]
                if row["text"] != "Python"
            ] + [{
                "id": "python",
                "kind": "skill",
                "text": "Python",
                "source": "SYNTHETIC_EXPLICIT_LOGICAL_APPROVAL",
                "confidence": 100,
                "verified": True,
                "user_approved": True,
            }, {
                "id": pinned_python_row_id,
                "kind": "skill",
                "text": "Python-Conflicting-Approved-Alias",
                "source": "SYNTHETIC_CONFLICTING_APPROVED_ALIAS",
                "confidence": 100,
                "verified": True,
                "user_approved": True,
            }]
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        store_url = store.url
        store.engine.dispose()
        for _ in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    listed = client.get(
                        "/operations/dead-letter-queue",
                        params={"profile_id": PROFILE_ID},
                    )
                    self.assertEqual(listed.status_code, 200, listed.text)
                    item = next(
                        row for row in listed.json()["operations"]
                        if row["id"] == operation_id
                    )
                    self.assertFalse(item["retryable"], item)
                    self.assertEqual(
                        item["retry_blocked_reason"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        retried = client.post(
                            f"/operations/{operation_id}/retry",
                        )
                    adapter.assert_not_called()
                    browser.assert_not_called()
                    self.assertEqual(retried.status_code, 409, retried.text)
                    self.assertEqual(
                        retried.json()["detail"]["code"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "DEAD_LETTERED")
                    self.assertEqual(operation["retry_count"], 0)
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    self.assertEqual(
                        reopened.count("application_attempts"), 0,
                    )
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
            finally:
                reopened.engine.dispose()

    def test_linear_restore_explicit_logical_approval_with_conflicting_alias_allows_retry(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-linear-restore-alias-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        pinned_row_ids = sorted(row["id"] for row in before_profile["facts"])
        pinned_python_row_id = next(
            row["id"] for row in before_profile["facts"]
            if row["fact_id"] == "python"
        )
        legacy = store.profile(PROFILE_ID)
        legacy["name"] = "Synthetic linear restore"
        store.save_profile(legacy)
        legacy_profile = store.profile(PROFILE_ID)
        self.assertEqual(
            sorted(row["fact_id"] for row in legacy_profile["facts"]),
            pinned_row_ids,
        )
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic explicit logical approval"
            payload["facts"] = [
                row for row in payload["facts"]
                if row["text"] != "Python"
            ] + [{
                "id": "python",
                "kind": "skill",
                "text": "Python",
                "source": "SYNTHETIC_EXPLICIT_LOGICAL_APPROVAL",
                "confidence": 100,
                "verified": True,
                "user_approved": True,
            }, {
                "id": pinned_python_row_id,
                "kind": "skill",
                "text": "Python",
                "source": "SYNTHETIC_CONFLICTING_LEGACY_ALIAS",
                "confidence": 100,
                "verified": True,
                "user_approved": False,
            }]
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        current_profile = store.profile(PROFILE_ID)
        facts = {row["fact_id"]: row for row in current_profile["facts"]}
        self.assertIs(facts["python"]["user_approved"], True)
        self.assertIs(facts[pinned_python_row_id]["user_approved"], False)
        self.assertEqual(facts["python"]["text"], "Python")
        store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        if not replay:
                            item = self.dead_letter_item(client, operation_id)
                            self.assertTrue(item["retryable"], item)
                            self.assertNotIn("retry_blocked_reason", item)
                            retried = client.post(
                                f"/operations/{operation_id}/retry",
                            )
                            self.assertEqual(
                                retried.status_code, 202, retried.text,
                            )
                            self.assertEqual(retried.json()["state"], "QUEUED")
                        else:
                            queued = client.get(f"/operations/{operation_id}")
                            self.assertEqual(queued.status_code, 200, queued.text)
                            self.assertEqual(queued.json()["state"], "QUEUED")
                        replayed = client.post(
                            f"/profiles/{PROFILE_ID}/applications/"
                            f"{application_id}/mock-run",
                            json={"submit": False, "request_id": REQUEST_ID},
                        )
                        adapter.assert_not_called()
                        browser.assert_not_called()
                    self.assertEqual(
                        replayed.status_code, 202, replayed.text,
                    )
                    self.assertEqual(
                        replayed.json()["operation_id"], operation_id,
                    )
                    self.assertEqual(replayed.json()["state"], "QUEUED")
                    if replay:
                        self.assertTrue(replayed.json()["replayed"])
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    current_facts = {
                        row["fact_id"]: row for row in profile["facts"]
                    }
                    self.assertIs(
                        current_facts["python"]["user_approved"], True,
                    )
                    self.assertIs(
                        current_facts[pinned_python_row_id]["user_approved"],
                        False,
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "QUEUED")
                    self.assertEqual(operation["retry_count"], 1)
            finally:
                reopened.engine.dispose()

    def test_linear_restore_unapproved_conflicting_source_lineage_refuses_retry(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-linear-restore-unapproved-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        pinned_python_row_id = next(
            row["id"] for row in before_profile["facts"]
            if row["fact_id"] == "python"
        )
        legacy = store.profile(PROFILE_ID)
        legacy["name"] = "Synthetic linear restore"
        store.save_profile(legacy)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic unapproved logical with approved alias"
            payload["facts"] = [
                row for row in payload["facts"]
                if row["text"] != "Python"
            ] + [{
                "id": "python",
                "kind": "skill",
                "text": "Python",
                "source": "SYNTHETIC_UNAPPROVED_LOGICAL_SOURCE",
                "confidence": 100,
                "verified": True,
                "user_approved": False,
            }, {
                "id": pinned_python_row_id,
                "kind": "skill",
                "text": "Python",
                "source": "SYNTHETIC_APPROVED_LEGACY_ALIAS",
                "confidence": 100,
                "verified": True,
                "user_approved": True,
            }]
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        store_url = store.url
        store.engine.dispose()
        for _ in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    item = self.dead_letter_item(client, operation_id)
                    self.assertFalse(item["retryable"], item)
                    self.assertEqual(
                        item["retry_blocked_reason"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        retried = client.post(
                            f"/operations/{operation_id}/retry",
                        )
                    adapter.assert_not_called()
                    browser.assert_not_called()
                    self.assertEqual(retried.status_code, 409, retried.text)
                    self.assertEqual(
                        retried.json()["detail"]["code"],
                        "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "DEAD_LETTERED")
                    self.assertEqual(operation["retry_count"], 0)
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    self.assertEqual(
                        reopened.count("application_attempts"), 0,
                    )
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
            finally:
                reopened.engine.dispose()

    def test_restored_alias_duplicates_reapproval_keeps_same_source_retry(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-restored-alias-reapproval-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        pinned_row_ids = sorted(row["id"] for row in before_profile["facts"])
        store.save_profile(store.profile(PROFILE_ID))
        noop_profile = store.profile(PROFILE_ID)
        self.assertEqual(noop_profile["version"], before_profile["version"])
        self.assertEqual(len(noop_profile["facts"]), 4)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic owner reapproval of restored alias facts"
            payload["facts"] = [
                {**row, "user_approved": True}
                for row in payload["facts"]
                if row["id"] in pinned_row_ids
            ]
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        current_profile = store.profile(PROFILE_ID)
        self.assertEqual(
            sorted(row["fact_id"] for row in current_profile["facts"]),
            pinned_row_ids,
        )
        self.assertTrue(
            all(row["user_approved"] for row in current_profile["facts"])
        )
        store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        if not replay:
                            item = self.dead_letter_item(client, operation_id)
                            self.assertTrue(item["retryable"], item)
                            self.assertNotIn("retry_blocked_reason", item)
                            retried = client.post(
                                f"/operations/{operation_id}/retry",
                            )
                            self.assertEqual(
                                retried.status_code, 202, retried.text,
                            )
                            self.assertEqual(retried.json()["state"], "QUEUED")
                        else:
                            queued = client.get(f"/operations/{operation_id}")
                            self.assertEqual(queued.status_code, 200, queued.text)
                            self.assertEqual(queued.json()["state"], "QUEUED")
                        replayed = client.post(
                            f"/profiles/{PROFILE_ID}/applications/"
                            f"{application_id}/mock-run",
                            json={"submit": False, "request_id": REQUEST_ID},
                        )
                        adapter.assert_not_called()
                        browser.assert_not_called()
                    self.assertEqual(
                        replayed.status_code, 202, replayed.text,
                    )
                    self.assertEqual(
                        replayed.json()["operation_id"], operation_id,
                    )
                    self.assertEqual(replayed.json()["state"], "QUEUED")
                    if replay:
                        self.assertTrue(replayed.json()["replayed"])
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        sorted(row["fact_id"] for row in profile["facts"]),
                        pinned_row_ids,
                    )
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "QUEUED")
                    self.assertEqual(operation["retry_count"], 1)
            finally:
                reopened.engine.dispose()

    def test_fallback_alias_linked_source_withdrawn_before_lease_blocks_execution(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-fallback-stale-linked-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_version = before_profile["version"]
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        pinned_row_ids = sorted(row["id"] for row in before_profile["facts"])
        pinned_python_row_id = next(
            row["id"] for row in before_profile["facts"]
            if row["fact_id"] == "python"
        )
        store.save_profile(store.profile(PROFILE_ID))
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic fallback alias reapproval before withdrawal"
            payload["facts"] = [
                {**row, "user_approved": True}
                for row in payload["facts"]
                if row["id"] in pinned_row_ids
            ]
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        with store.engine.connect() as connection:
            alias_rows = list(connection.execute(select(m.facts).where(
                m.facts.c.profile_id == PROFILE_ID,
                m.facts.c.version == before_version,
                m.facts.c.fact_id == pinned_python_row_id,
            )).mappings())
        self.assertEqual(len(alias_rows), 1)
        store_url = store.url
        store.engine.dispose()
        reopened = Store(store_url)
        try:
            with TestClient(create_app(
                reopened, origin, root, operation_mode="FIXTURE",
            )) as client:
                item = self.dead_letter_item(client, operation_id)
                self.assertTrue(item["retryable"], item)
                retried = client.post(f"/operations/{operation_id}/retry")
                self.assertEqual(retried.status_code, 202, retried.text)
                self.assertEqual(retried.json()["state"], "QUEUED")
            with reopened.engine.begin() as connection:
                changed = connection.execute(update(m.facts).where(
                    m.facts.c.profile_id == PROFILE_ID,
                    m.facts.c.version == before_version,
                    m.facts.c.fact_id == pinned_python_row_id,
                ).values(user_approved=False))
                self.assertEqual(changed.rowcount, 1)
            with patch.dict(os.environ, {
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_DATABASE_URL": reopened.url,
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_MOCK_ORIGIN": origin,
                "MJOBS_OUTPUT_DIR": str(root),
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
            self.assertEqual(
                result["failure"]["code"], "APPLICATION_RUN_INPUT_CHANGED",
            )
            operation = operation_row(reopened, operation_id)
            self.assertEqual(operation["state"], "BLOCKED")
            self.assertEqual(
                operation["error"], "APPLICATION_RUN_INPUT_CHANGED",
            )
            self.assertEqual(reopened.count("worker_operations"), 1)
            self.assertEqual(reopened.count("application_attempts"), 0)
            profile = reopened.profile(PROFILE_ID)
            self.assertEqual(
                semantic_rows(profile["answers"], ANSWER_KEYS),
                before_answers,
            )
            self.assertEqual(
                sorted(row["fact_id"] for row in profile["facts"]),
                pinned_row_ids,
            )
            self.assertTrue(
                all(row["user_approved"] for row in profile["facts"])
            )
            with reopened.engine.connect() as connection:
                rows = list(connection.execute(select(m.facts.c.id).where(
                    m.facts.c.profile_id == PROFILE_ID,
                )).mappings())
            self.assertEqual(len(rows), 6)
        finally:
            reopened.engine.dispose()

    def test_pinned_source_withdrawn_before_lease_blocks_execution(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-pinned-source-withdrawn-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        pinned_version = before_profile["version"]
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic pinned source withdrawal race"
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        store_url = store.url
        store.engine.dispose()
        reopened = Store(store_url)
        try:
            with TestClient(create_app(
                reopened, origin, root, operation_mode="FIXTURE",
            )) as client:
                item = self.dead_letter_item(client, operation_id)
                self.assertTrue(item["retryable"], item)
                retried = client.post(f"/operations/{operation_id}/retry")
                self.assertEqual(retried.status_code, 202, retried.text)
                self.assertEqual(retried.json()["state"], "QUEUED")
            with reopened.engine.begin() as connection:
                changed = connection.execute(update(m.facts).where(
                    m.facts.c.profile_id == PROFILE_ID,
                    m.facts.c.version == pinned_version,
                    m.facts.c.fact_id == "python",
                ).values(user_approved=False))
                self.assertEqual(changed.rowcount, 1)
            with patch.dict(os.environ, {
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_DATABASE_URL": reopened.url,
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_MOCK_ORIGIN": origin,
                "MJOBS_OUTPUT_DIR": str(root),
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
            self.assertEqual(
                result["failure"]["code"], "APPLICATION_RUN_INPUT_CHANGED",
            )
            operation = operation_row(reopened, operation_id)
            self.assertEqual(operation["state"], "BLOCKED")
            self.assertEqual(
                operation["error"], "APPLICATION_RUN_INPUT_CHANGED",
            )
            self.assertEqual(reopened.count("worker_operations"), 1)
            self.assertEqual(reopened.count("application_attempts"), 0)
            profile = reopened.profile(PROFILE_ID)
            self.assertEqual(
                semantic_rows(profile["answers"], ANSWER_KEYS),
                before_answers,
            )
        finally:
            reopened.engine.dispose()

    def test_retired_pinned_alias_reapproved_after_historical_withdrawal_allows_retry(self):
        directory = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-retry-retired-alias-reapproval-",
        )
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store, origin, application_id, operation_id = self.seed(root)
        before_profile = store.profile(PROFILE_ID)
        before_answers = semantic_rows(before_profile["answers"], ANSWER_KEYS)
        pinned_row_ids = sorted(row["id"] for row in before_profile["facts"])
        legacy = store.profile(PROFILE_ID)
        legacy["name"] = "Synthetic legitimate restoration"
        store.save_profile(legacy)
        self.assertEqual(
            sorted(row["fact_id"] for row in store.profile(PROFILE_ID)["facts"]),
            pinned_row_ids,
        )
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic owner withdraws restored aliases"
            for row in payload["facts"]:
                row["user_approved"] = False
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        with TestClient(create_app(
            store, origin, root, operation_mode="FIXTURE",
        )) as client:
            current = client.get(f"/profiles/{PROFILE_ID}").json()
            payload = profile_payload(current)
            payload["name"] = "Synthetic owner reapproves unchanged alias value"
            for row in payload["facts"]:
                row["user_approved"] = True
            put = client.put("/profiles", json=payload)
            self.assertEqual(put.status_code, 200, put.text)
        current_profile = store.profile(PROFILE_ID)
        self.assertEqual(
            sorted(row["fact_id"] for row in current_profile["facts"]),
            pinned_row_ids,
        )
        self.assertTrue(
            all(row["user_approved"] for row in current_profile["facts"])
        )
        with store.engine.connect() as connection:
            receipt_count = len(list(connection.execute(select(m.facts.c.id).where(
                m.facts.c.profile_id == PROFILE_ID,
                m.facts.c.fact_id == pinned_row_ids[0],
            )).mappings()))
        self.assertGreaterEqual(receipt_count, 2)
        store_url = store.url
        store.engine.dispose()
        for replay in (False, True):
            reopened = Store(store_url)
            try:
                with TestClient(create_app(
                    reopened, origin, root, operation_mode="FIXTURE",
                )) as client:
                    with patch(
                        "workers.tasks.apply_mock",
                        side_effect=AssertionError("adapter must not start"),
                    ) as adapter, patch(
                        "services.applications.mock_adapter.sync_playwright",
                        side_effect=AssertionError("browser must not start"),
                    ) as browser:
                        if not replay:
                            item = self.dead_letter_item(client, operation_id)
                            self.assertTrue(item["retryable"], item)
                            self.assertNotIn("retry_blocked_reason", item)
                            retried = client.post(
                                f"/operations/{operation_id}/retry",
                            )
                            self.assertEqual(
                                retried.status_code, 202, retried.text,
                            )
                            self.assertEqual(retried.json()["state"], "QUEUED")
                        else:
                            queued = client.get(f"/operations/{operation_id}")
                            self.assertEqual(queued.status_code, 200, queued.text)
                            self.assertEqual(queued.json()["state"], "QUEUED")
                        replayed = client.post(
                            f"/profiles/{PROFILE_ID}/applications/"
                            f"{application_id}/mock-run",
                            json={"submit": False, "request_id": REQUEST_ID},
                        )
                        adapter.assert_not_called()
                        browser.assert_not_called()
                    self.assertEqual(
                        replayed.status_code, 202, replayed.text,
                    )
                    self.assertEqual(
                        replayed.json()["operation_id"], operation_id,
                    )
                    self.assertEqual(replayed.json()["state"], "QUEUED")
                    if replay:
                        self.assertTrue(replayed.json()["replayed"])
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    profile = reopened.profile(PROFILE_ID)
                    self.assertEqual(
                        sorted(row["fact_id"] for row in profile["facts"]),
                        pinned_row_ids,
                    )
                    self.assertEqual(
                        semantic_rows(profile["answers"], ANSWER_KEYS),
                        before_answers,
                    )
                    operation = operation_row(reopened, operation_id)
                    self.assertEqual(operation["state"], "QUEUED")
                    self.assertEqual(operation["retry_count"], 1)
            finally:
                reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
