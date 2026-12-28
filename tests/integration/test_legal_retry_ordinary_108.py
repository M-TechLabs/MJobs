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
from packages.persistence.store import Store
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
    def seed(self, root, *, record_reviews=False):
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
                            id="advanced-profile-version-row",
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


if __name__ == "__main__":
    unittest.main()
