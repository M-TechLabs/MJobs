"""MJ-REQ-107/#108: all-eight public-caller legal refusal after Store reopen.

The ordinary public profile and mock-run APIs queue a reviewed synthetic run,
change or withdraw each explicit legal/salary declaration, dispose and reopen
the SQLite Store, and execute the worker.  The worker must block before any
adapter or browser starts, the blocked receipt must replay, and no declaration
value may be echoed in API, operation or audit output.

The same-version legal path is also covered through the ordinary caller: when
the pinned and current profile versions match but the persisted legal contact
is unreadable, the worker refuses after Store reopen; valid explicit and
legacy contacts at the same version remain usable.

Synthetic SQLite, loopback mock ATS and worker fixtures only.  No browser,
provider, PostgreSQL, Redis or external submission is started.  This file is
disjoint from held #2019/#2205/#2167 write/approval/projection paths.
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
from packages.persistence.store import Store
from services.applications.run_requests import validate_run_operation
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


PROFILE_ID = "fixture"
REQUEST_PREFIX = "legal-all-eight-ordinary"
SAME_VERSION_MARKER = "SYNTHETIC_SAME_VERSION_LEGAL_DO_NOT_ECHO"
SAME_VERSION_MALFORMED_CASES = (
    "missing_version_row",
    "contact_not_mapping",
    "preferences_none",
    "criminal_history_not_string",
    "sponsorship_invalid",
)
ANSWER_LABELS = {
    "country": "Country",
    "remote": "Remote role",
    "fixture_question": "Approved fixture answer",
}

# field, explicit value, changed value, withdrawal input, withdrawal readback.
# Text fields use explicit empty-string withdrawal here; whitespace/control
# normalization for work_authorization and salary_expectations is absent from
# LEGAL_DECLARATION_FIELDS and remains in held #2019/#2205/#2167 write paths.
LEGAL_FIELDS = (
    (
        "work_authorization",
        "SYNTHETIC_ALL_EIGHT_WORK_AUTHORIZATION_A",
        "SYNTHETIC_ALL_EIGHT_WORK_AUTHORIZATION_B",
        "",
        "",
    ),
    (
        "sponsorship_needs",
        "NOT_REQUIRED",
        "REQUIRED",
        "NOT_SPECIFIED",
        "NOT_SPECIFIED",
    ),
    (
        "salary_expectations",
        "SYNTHETIC_ALL_EIGHT_SALARY_EXPECTATIONS_A",
        "SYNTHETIC_ALL_EIGHT_SALARY_EXPECTATIONS_B",
        "",
        "",
    ),
    (
        "criminal_history_attestation",
        "SYNTHETIC_ALL_EIGHT_CRIMINAL_HISTORY_A",
        "SYNTHETIC_ALL_EIGHT_CRIMINAL_HISTORY_B",
        "",
        "",
    ),
    (
        "minimum_age_attestation",
        "SYNTHETIC_ALL_EIGHT_MINIMUM_AGE_A",
        "SYNTHETIC_ALL_EIGHT_MINIMUM_AGE_B",
        "",
        "",
    ),
    (
        "conflict_of_interest_disclosure",
        "SYNTHETIC_ALL_EIGHT_CONFLICT_OF_INTEREST_A",
        "SYNTHETIC_ALL_EIGHT_CONFLICT_OF_INTEREST_B",
        "",
        "",
    ),
    (
        "legal_certifications",
        "SYNTHETIC_ALL_EIGHT_LEGAL_CERTIFICATIONS_A",
        "SYNTHETIC_ALL_EIGHT_LEGAL_CERTIFICATIONS_B",
        "",
        "",
    ),
    (
        "non_compete_obligations",
        "SYNTHETIC_ALL_EIGHT_NON_COMPETE_A",
        "SYNTHETIC_ALL_EIGHT_NON_COMPETE_B",
        "",
        "",
    ),
)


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


def markers_for(rows):
    markers = set()
    for row in rows:
        for value in row:
            if isinstance(value, str) and "SYNTHETIC_ALL_EIGHT_" in value:
                markers.add(value)
    return markers


def corrupt_same_version_contact(store, version, case):
    """Persist an unreadable same-version legal contact for a queued run."""
    with store.engine.begin() as connection:
        if case == "missing_version_row":
            connection.execute(delete(m.profile_versions).where(
                m.profile_versions.c.profile_id == PROFILE_ID,
                m.profile_versions.c.version == version,
            ))
            return
        contact = connection.execute(select(m.profile_versions.c.contact).where(
            m.profile_versions.c.profile_id == PROFILE_ID,
            m.profile_versions.c.version == version,
        )).scalar_one()
        if case == "contact_not_mapping":
            changed = ["not", "a", "mapping"]
        else:
            changed = dict(contact)
            if case == "preferences_none":
                changed["preferences"] = None
            elif case == "criminal_history_not_string":
                changed["preferences"] = {
                    **changed["preferences"],
                    "criminal_history_attestation": [],
                }
            elif case == "sponsorship_invalid":
                changed["preferences"] = {
                    **changed["preferences"],
                    "sponsorship_needs": "MAYBE",
                }
            else:
                raise AssertionError(case)
        connection.execute(update(m.profile_versions).where(
            m.profile_versions.c.profile_id == PROFILE_ID,
            m.profile_versions.c.version == version,
        ).values(contact=changed))


class AllEightOrdinaryCallerLegalRefusalTests(unittest.TestCase):
    def setUp(self):
        self.fixture_context = fixture_server(close_connections=True)
        self.origin = self.fixture_context.__enter__()
        self.addCleanup(
            lambda: self.fixture_context.__exit__(None, None, None),
        )

    def run_public_case(
        self,
        field,
        explicit,
        replacement,
        withdrawal_input,
        withdrawal_readback,
        *,
        case,
    ):
        with tempfile.TemporaryDirectory(
            prefix=f"mjobs-legal-all-eight-{field}-{case}-",
        ) as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'ordinary.db').as_posix()}")
            store.migrate()
            try:
                store.bind_workspace_mode("FIXTURE")
                profile = deepcopy(PROFILE)
                for row in profile["answers"]:
                    row["question"] = ANSWER_LABELS[row["id"]]
                profile["preferences"] = {
                    **profile.get("preferences", {}),
                    field: explicit,
                }
                store.save_profile(profile)
                discover(store, self.origin, PROFILE_ID)
                verify_discovered_jobs(store)
                job = next(
                    row for row in store.jobs(PROFILE_ID)
                    if row["requisition"] == "B"
                )
                application_id = prepare(
                    store, job["id"], PROFILE_ID, root,
                )
                endpoint = (
                    f"/profiles/{PROFILE_ID}/applications/{application_id}"
                    "/mock-run"
                )
                request_id = f"{REQUEST_PREFIX}-{field}-{case}"
                markers = markers_for(((explicit, replacement),))
                with TestClient(create_app(
                    store, self.origin, root, operation_mode="FIXTURE",
                )) as client:
                    queued = client.post(endpoint, json={
                        "submit": False,
                        "request_id": request_id,
                    })
                    self.assertEqual(queued.status_code, 202, queued.text)
                    queued_body = queued.json()
                    self.assertEqual(queued_body["state"], "QUEUED")
                    operation_id = queued_body["operation_id"]
                    self.assertFalse(
                        queued_body["external_submission_enabled"],
                    )
                    for marker in markers:
                        self.assertNotIn(marker, queued.text)

                    read = client.get(f"/profiles/{PROFILE_ID}")
                    self.assertEqual(read.status_code, 200, read.text)
                    current = read.json()
                    self.assertEqual(
                        current["preferences"][field], explicit,
                    )
                    updated = profile_payload(current)
                    value = (
                        replacement if case == "changed"
                        else withdrawal_input
                    )
                    expected = (
                        replacement if case == "changed"
                        else withdrawal_readback
                    )
                    updated["preferences"][field] = value
                    put = client.put("/profiles", json=updated)
                    self.assertEqual(put.status_code, 200, put.text)
                    for marker in markers:
                        self.assertNotIn(marker, put.text)

                    after_read = client.get(f"/profiles/{PROFILE_ID}")
                    self.assertEqual(
                        after_read.status_code, 200, after_read.text,
                    )
                    after = after_read.json()
                    self.assertNotEqual(
                        after["version"], current["version"],
                    )
                    self.assertEqual(after["preferences"][field], expected)
                    # The owner's profile readback keeps the current saved
                    # value; only the replaced/withdrawn prior value must not
                    # remain. Operation and audit outputs checked below must
                    # not echo either synthetic value.
                    if explicit.startswith("SYNTHETIC_ALL_EIGHT_"):
                        self.assertNotIn(explicit, after_read.text)

                store.engine.dispose()
                reopened = Store(store.url)
                try:
                    before_application = reopened.application(application_id)
                    with patch.dict(os.environ, {
                        "MJOBS_OPERATION_MODE": "FIXTURE",
                        "MJOBS_DATABASE_URL": reopened.url,
                        "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                        "MJOBS_MOCK_ORIGIN": self.origin,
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
                        reopened.count("worker_operations"), 1,
                    )
                    self.assertEqual(
                        reopened.count("application_attempts"), 0,
                    )
                    self.assertEqual(
                        reopened.application(application_id),
                        before_application,
                    )
                    operation = table_rows(
                        reopened, m.operations, operation_id,
                    )[0]
                    self.assertEqual(operation["state"], "BLOCKED")
                    self.assertEqual(
                        operation["error"], "APPLICATION_RUN_INPUT_CHANGED",
                    )
                    audit = table_rows(reopened, m.audit)
                    serialized = json.dumps(
                        [operation, audit, result], default=str,
                    )
                    for marker in markers:
                        self.assertNotIn(marker, serialized)

                    with TestClient(create_app(
                        reopened, self.origin, root,
                        operation_mode="FIXTURE",
                    )) as client:
                        replay = client.post(endpoint, json={
                            "submit": False,
                            "request_id": request_id,
                        })
                        self.assertEqual(
                            replay.status_code, 202, replay.text,
                        )
                        replay_body = replay.json()
                        self.assertEqual(
                            replay_body["operation_id"], operation_id,
                        )
                        self.assertEqual(replay_body["state"], "BLOCKED")
                        self.assertTrue(replay_body["replayed"])
                        self.assertFalse(
                            replay_body["external_submission_enabled"],
                        )
                        for marker in markers:
                            self.assertNotIn(marker, replay.text)

                        receipt = client.get(
                            f"/profiles/{PROFILE_ID}/applications/"
                            f"{application_id}/mock-runs/{request_id}",
                        )
                        self.assertEqual(
                            receipt.status_code, 200, receipt.text,
                        )
                        receipt_body = receipt.json()
                        self.assertEqual(
                            receipt_body["operation_id"], operation_id,
                        )
                        self.assertEqual(
                            receipt_body["state"], "BLOCKED",
                        )
                        self.assertEqual(
                            receipt_body["error_code"],
                            "APPLICATION_RUN_INPUT_CHANGED",
                        )
                        self.assertFalse(
                            receipt_body["external_submission_enabled"],
                        )
                        for marker in markers:
                            self.assertNotIn(marker, receipt.text)
                    self.assertEqual(
                        reopened.count("worker_operations"), 1,
                    )
                    self.assertEqual(
                        reopened.count("application_attempts"), 0,
                    )
                finally:
                    reopened.engine.dispose()
            finally:
                store.engine.dispose()

    def test_all_eight_public_caller_changes_refuse_worker_after_reopen(self):
        for field, explicit, replacement, _withdraw_input, _withdraw_expected in LEGAL_FIELDS:
            with self.subTest(field=field, case="changed"):
                self.run_public_case(
                    field, explicit, replacement, "", "", case="changed",
                )

    def test_all_eight_public_caller_withdrawals_refuse_worker_after_reopen(self):
        for field, explicit, _replacement, withdraw_input, withdraw_expected in LEGAL_FIELDS:
            with self.subTest(field=field, case="withdrawn"):
                self.run_public_case(
                    field, explicit, explicit, withdraw_input,
                    withdraw_expected, case="withdrawn",
                )

    def seed_same_version_run(self, root):
        store = Store(f"sqlite:///{(root / 'same-version.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        for row in profile["answers"]:
            row["question"] = ANSWER_LABELS[row["id"]]
        profile["preferences"] = {
            **profile.get("preferences", {}),
            "criminal_history_attestation": SAME_VERSION_MARKER,
        }
        store.save_profile(profile)
        discover(store, self.origin, PROFILE_ID)
        verify_discovered_jobs(store)
        job = next(
            row for row in store.jobs(PROFILE_ID)
            if row["requisition"] == "B"
        )
        application_id = prepare(store, job["id"], PROFILE_ID, root)
        endpoint = (
            f"/profiles/{PROFILE_ID}/applications/{application_id}/mock-run"
        )
        return store, application_id, endpoint

    def test_same_version_malformed_legal_inputs_refuse_worker_after_reopen(self):
        marker = SAME_VERSION_MARKER
        for case in SAME_VERSION_MALFORMED_CASES:
            with self.subTest(case=case), tempfile.TemporaryDirectory(
                prefix=f"mjobs-legal-same-version-{case}-",
            ) as directory:
                root = Path(directory)
                store, application_id, endpoint = self.seed_same_version_run(root)
                try:
                    request_id = f"legal-same-version-{case}"
                    with TestClient(create_app(
                        store, self.origin, root, operation_mode="FIXTURE",
                    )) as client:
                        queued = client.post(endpoint, json={
                            "submit": False,
                            "request_id": request_id,
                        })
                        self.assertEqual(queued.status_code, 202, queued.text)
                        queued_body = queued.json()
                        self.assertEqual(queued_body["state"], "QUEUED")
                        operation_id = queued_body["operation_id"]
                        self.assertNotIn(marker, queued.text)
                    version = store.application(application_id)["profile_version"]
                    self.assertEqual(
                        store.profile(PROFILE_ID)["version"], version,
                    )
                    corrupt_same_version_contact(store, version, case)
                    with store.engine.connect() as connection:
                        self.assertEqual(
                            connection.execute(select(m.profiles.c.version).where(
                                m.profiles.c.id == PROFILE_ID,
                            )).scalar_one(),
                            version,
                        )
                    store.engine.dispose()
                    reopened = Store(store.url)
                    try:
                        before_application = reopened.application(application_id)
                        with patch.dict(os.environ, {
                            "MJOBS_OPERATION_MODE": "FIXTURE",
                            "MJOBS_DATABASE_URL": reopened.url,
                            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                            "MJOBS_MOCK_ORIGIN": self.origin,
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
                            reopened.count("worker_operations"), 1,
                        )
                        self.assertEqual(
                            reopened.count("application_attempts"), 0,
                        )
                        self.assertEqual(
                            reopened.application(application_id),
                            before_application,
                        )
                        operation = table_rows(
                            reopened, m.operations, operation_id,
                        )[0]
                        self.assertEqual(operation["state"], "BLOCKED")
                        self.assertEqual(
                            operation["error"],
                            "APPLICATION_RUN_INPUT_CHANGED",
                        )
                        audit = table_rows(reopened, m.audit)
                        serialized = json.dumps(
                            [operation, audit, result], default=str,
                        )
                        self.assertNotIn(marker, serialized)
                        with TestClient(create_app(
                            reopened, self.origin, root,
                            operation_mode="FIXTURE",
                        )) as client:
                            replay = client.post(endpoint, json={
                                "submit": False,
                                "request_id": request_id,
                            })
                            self.assertEqual(
                                replay.status_code, 202, replay.text,
                            )
                            replay_body = replay.json()
                            self.assertEqual(
                                replay_body["operation_id"], operation_id,
                            )
                            self.assertEqual(replay_body["state"], "BLOCKED")
                            self.assertTrue(replay_body["replayed"])
                            self.assertFalse(
                                replay_body["external_submission_enabled"],
                            )
                            self.assertNotIn(marker, replay.text)
                            receipt = client.get(
                                f"/profiles/{PROFILE_ID}/applications/"
                                f"{application_id}/mock-runs/{request_id}",
                            )
                            self.assertEqual(
                                receipt.status_code, 200, receipt.text,
                            )
                            receipt_body = receipt.json()
                            self.assertEqual(
                                receipt_body["operation_id"], operation_id,
                            )
                            self.assertEqual(
                                receipt_body["error_code"],
                                "APPLICATION_RUN_INPUT_CHANGED",
                            )
                            self.assertEqual(
                                receipt_body["state"], "BLOCKED",
                            )
                            self.assertFalse(
                                receipt_body["external_submission_enabled"],
                            )
                            self.assertNotIn(marker, receipt.text)
                        self.assertEqual(
                            reopened.count("worker_operations"), 1,
                        )
                        self.assertEqual(
                            reopened.count("application_attempts"), 0,
                        )
                    finally:
                        reopened.engine.dispose()
                finally:
                    store.engine.dispose()

    def test_same_version_valid_legal_inputs_remain_usable(self):
        marker = SAME_VERSION_MARKER
        for case in ("valid_explicit", "legacy_without_preferences"):
            with self.subTest(case=case), tempfile.TemporaryDirectory(
                prefix=f"mjobs-legal-same-version-valid-{case}-",
            ) as directory:
                root = Path(directory)
                store, application_id, endpoint = self.seed_same_version_run(root)
                try:
                    version = store.application(application_id)["profile_version"]
                    if case == "legacy_without_preferences":
                        with store.engine.begin() as connection:
                            row = connection.execute(select(
                                m.profile_versions.c.contact,
                            ).where(
                                m.profile_versions.c.profile_id == PROFILE_ID,
                                m.profile_versions.c.version == version,
                            )).scalar_one()
                            legacy = dict(row)
                            legacy.pop("preferences")
                            connection.execute(update(
                                m.profile_versions,
                            ).where(
                                m.profile_versions.c.profile_id == PROFILE_ID,
                                m.profile_versions.c.version == version,
                            ).values(contact=legacy))
                    request_id = f"legal-same-version-valid-{case}"
                    with TestClient(create_app(
                        store, self.origin, root, operation_mode="FIXTURE",
                    )) as client:
                        queued = client.post(endpoint, json={
                            "submit": False,
                            "request_id": request_id,
                        })
                        self.assertEqual(queued.status_code, 202, queued.text)
                        queued_body = queued.json()
                        self.assertEqual(queued_body["state"], "QUEUED")
                        operation_id = queued_body["operation_id"]
                    self.assertEqual(
                        store.profile(PROFILE_ID)["version"], version,
                    )
                    self.assertEqual(
                        store.application(application_id)["profile_version"],
                        version,
                    )
                    store.engine.dispose()
                    reopened = Store(store.url)
                    try:
                        operation = table_rows(
                            reopened, m.operations, operation_id,
                        )[0]
                        validate_run_operation(reopened, operation)
                        self.assertEqual(
                            reopened.count("worker_operations"), 1,
                        )
                        self.assertEqual(
                            reopened.count("application_attempts"), 0,
                        )
                        with TestClient(create_app(
                            reopened, self.origin, root,
                            operation_mode="FIXTURE",
                        )) as client:
                            replay = client.post(endpoint, json={
                                "submit": False,
                                "request_id": request_id,
                            })
                            self.assertEqual(
                                replay.status_code, 202, replay.text,
                            )
                            replay_body = replay.json()
                            self.assertEqual(
                                replay_body["operation_id"], operation_id,
                            )
                            self.assertEqual(replay_body["state"], "QUEUED")
                            self.assertTrue(replay_body["replayed"])
                            receipt = client.get(
                                f"/profiles/{PROFILE_ID}/applications/"
                                f"{application_id}/mock-runs/{request_id}",
                            )
                            self.assertEqual(
                                receipt.status_code, 200, receipt.text,
                            )
                            self.assertEqual(
                                receipt.json()["state"], "QUEUED",
                            )
                            self.assertIsNone(
                                receipt.json()["error_code"],
                            )
                            self.assertFalse(
                                receipt.json()["external_submission_enabled"],
                            )
                        audit = table_rows(reopened, m.audit)
                        serialized = json.dumps(
                            [operation, replay_body, receipt.json(), audit],
                            default=str,
                        )
                        self.assertNotIn(marker, serialized)
                    finally:
                        reopened.engine.dispose()
                finally:
                    store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
