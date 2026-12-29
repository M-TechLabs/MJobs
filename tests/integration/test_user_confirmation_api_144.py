"""Headless API integration tests for user-reported confirmation (#144)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from apps.api.application_confirmation_recovery import create_application_confirmation_recovery_router
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.user_confirmation import _application_row
from services.applications.user_confirmation import ACTION as USER_CONFIRMATION_ACTION
from services.analytics.dashboard_metrics import dashboard_metrics
from services.analytics.report import build_analytics_report
from services.data_export import export_applications_csv, export_profile_backup, export_profile_json
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class UserConfirmationApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-user-confirm-")
        self.root = Path(self.temp.name)
        self.db_url = f"sqlite:///{(self.root / 'test.db').as_posix()}"
        self.store = Store(self.db_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.fixture = fixture_server()
        self.origin = self.fixture.__enter__()
        discover(self.store, self.origin, "fixture")
        self.app_id = prepare(self.store, self.store.jobs("fixture")[0]["id"], "fixture", self.root)
        self.store.transition(self.app_id, ["PREPARED"], "FILLING", "NAVIGATE")
        self.store.transition(self.app_id, ["FILLING"], "READY_TO_SUBMIT", "VALIDATE")
        self.store.transition(self.app_id, ["READY_TO_SUBMIT"], "SUBMITTING")
        self.store.transition(self.app_id, ["SUBMITTING"], "SUBMISSION_UNCONFIRMED")

        app = FastAPI()
        app.include_router(create_application_confirmation_recovery_router(self.store, self.origin, "FIXTURE"))
        self.client = TestClient(app)
        self.path = f"/profiles/fixture/applications/{self.app_id}/user-confirmation"

    def tearDown(self):
        self.client.close()
        self.fixture.__exit__(None, None, None)
        self.store.engine.dispose()
        self.temp.cleanup()

    def _payload(self, **overrides):
        data = {
            "request_id": "confirm-req-1",
            "confirmed_at": "2026-12-25T12:30:00Z",
            "confirmation_url": "https://careers.example.com/applied/confirm",
            "confirmation_text": "Saw confirmation page after submitting manually.",
            "reference_number": "EXT-REF-1001",
        }
        data.update(overrides)
        return data

    def test_record_readback_reopen_and_preserves_mock_state(self):
        initial = self.client.get(f"{self.path}/latest")
        self.assertEqual(initial.status_code, 200)
        self.assertEqual(initial.json(), {"result": None})

        get_post = self.client.get(self.path)
        self.assertEqual(get_post.status_code, 405)

        created = self.client.post(self.path, json=self._payload())
        self.assertEqual(created.status_code, 200)
        body = created.json()
        self.assertEqual(body["attribution"], "USER_REPORTED")
        self.assertEqual(body["source"], "USER_REPORTED")
        self.assertFalse(body["detected"])
        self.assertFalse(body["provider_receipt_verified"])
        self.assertFalse(body["replayed"])
        self.assertEqual(body["confirmed_at"], "2026-12-25T12:30:00Z")
        self.assertEqual(body["confirmation_url"], "https://careers.example.com/applied/confirm")
        self.assertEqual(body["confirmation_text"], "Saw confirmation page after submitting manually.")
        self.assertEqual(body["reference_number"], "EXT-REF-1001")

        # Existing application state and mock confirmation column stay untouched.
        app_row = self.store.application(self.app_id)
        self.assertEqual(app_row["state"], "SUBMISSION_UNCONFIRMED")
        self.assertIsNone(app_row["confirmation"])

        # Idempotent replay returns same confirmation_id with replayed=True.
        replay = self.client.post(self.path, json=self._payload())
        self.assertEqual(replay.status_code, 200)
        replay_body = replay.json()
        self.assertTrue(replay_body["replayed"])
        self.assertEqual(replay_body["confirmation_id"], body["confirmation_id"])

        # Conflicting replay with same request_id returns 409.
        conflict = self.client.post(self.path, json=self._payload(reference_number="DIFFERENT-REF"))
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["detail"]["code"], "USER_CONFIRMATION_REQUEST_CONFLICT")

        # Reopen SQLite store and verify durable readback.
        reopened = Store(self.db_url)
        try:
            app2 = FastAPI()
            app2.include_router(create_application_confirmation_recovery_router(reopened, self.origin, "FIXTURE"))
            with TestClient(app2) as client2:
                latest = client2.get(f"{self.path}/latest")
                self.assertEqual(latest.status_code, 200)
                latest_record = latest.json()["result"]
                self.assertEqual(latest_record["confirmation_id"], body["confirmation_id"])
                self.assertEqual(latest_record["attribution"], "USER_REPORTED")
                self.assertFalse(latest_record["detected"])
                self.assertFalse(latest_record["provider_receipt_verified"])
                self.assertFalse(latest_record["replayed"])
        finally:
            reopened.engine.dispose()

    def test_correct_and_undo_are_scoped_local_reports_only(self):
        original = self.store.application(self.app_id)
        attempts = self.store.count(m.attempts.name)
        baseline = build_analytics_report(self.store, "fixture")["ats_success_rate"]

        def check_projection(active):
            metrics = dashboard_metrics(self.store, "fixture")["metrics"]
            self.assertEqual(metrics["confirmations_reported_by_you"], int(active))
            self.assertEqual(metrics["applications_submitted"], 0)
            report = build_analytics_report(self.store, "fixture")
            self.assertEqual(report["confirmations_reported_by_you"], int(active))
            self.assertEqual(report["ats_success_rate"], baseline)
            exports = [
                next(csv.DictReader(export_applications_csv(self.store, "fixture").splitlines())),
                export_profile_backup(self.store, "fixture")["applications"][0],
                json.loads(export_profile_json(self.store, "fixture"))["applications"][0],
            ]
            for row in exports:
                self.assertEqual(row.get("receipt_attribution") or None, "reported by you" if active else None)
                self.assertEqual(row["state"], "SUBMISSION_UNCONFIRMED")
                self.assertNotIn("PRIVATE", str(row))
            self.assertEqual(self.store.application(self.app_id), original)
            self.assertEqual(self.store.count(m.attempts.name), attempts)

        first = self._payload(reference_number="PRIVATE-FIRST")
        created = self.client.post(self.path, json=first).json()
        self.assertEqual(created["label"], "reported by you")
        with self.store.engine.connect() as connection:
            stored = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.id == created["confirmation_id"])).scalar_one()
        self.assertEqual(stored["label"], "reported by you")
        self.assertEqual(stored["source"], "USER_REPORTED")
        self.assertFalse(stored["detected"] or stored["provider_receipt_verified"])
        check_projection(True)
        correction = self._payload(request_id="edit", replaces_confirmation_id=created["confirmation_id"],
                                   reference_number="PRIVATE-CORRECTED")
        corrected = self.client.post(self.path, json=correction)
        self.assertEqual(corrected.status_code, 200, corrected.text)
        self.assertTrue(self.client.post(self.path, json=correction).json()["replayed"])
        self.store.engine.dispose()
        latest = self.client.get(f"{self.path}/latest").json()["result"]
        self.assertEqual(latest["reference_number"], "PRIVATE-CORRECTED")
        self.assertEqual(latest["attribution"], "USER_REPORTED")
        self.assertFalse(latest["detected"] or latest["provider_receipt_verified"])
        check_projection(True)
        stale = {"request_id": "undo", "undo_confirmation_id": created["confirmation_id"]}
        for payload in (stale, first, dict(correction, request_id="stale"), self._payload(request_id="overwrite")):
            self.assertEqual(self.client.post(self.path, json=payload).status_code, 409)
        undo = dict(stale, undo_confirmation_id=latest["confirmation_id"])
        self.assertEqual(self.client.post(self.path.replace("/fixture/", "/other/"), json=undo).status_code, 404)
        self.assertEqual(self.client.post(self.path, json=dict(undo, detected=True)).status_code, 422)
        self.assertEqual(self.client.post(self.path, json=undo).status_code, 200)
        self.assertTrue(self.client.post(self.path, json=undo).json()["replayed"])
        self.assertEqual(self.client.post(self.path, json=correction).status_code, 409)
        self.store.engine.dispose()
        self.assertEqual(self.client.get(f"{self.path}/latest").json(), {"result": None})
        check_projection(False)
        self.assertEqual(self.client.post(self.path, json=self._payload(request_id="new")).status_code, 200)
        self.assertEqual(self.client.post(self.path, json=undo).status_code, 409)
        check_projection(True)

    def test_competing_corrections_only_replace_the_expected_report_even_at_same_time(self):
        with patch("services.applications.user_confirmation.now", return_value="2026-12-25T12:00:00+00:00"):
            first = self.client.post(self.path, json=self._payload()).json()

            def correct(index):
                return self.client.post(self.path, json=self._payload(
                    request_id=f"edit-{index}", replaces_confirmation_id=first["confirmation_id"],
                    reference_number=f"REF-{index}",
                ))

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(correct, range(2)))
            self.assertEqual(sorted(result.status_code for result in results), [200, 409])
            winner = next(result.json() for result in results if result.status_code == 200)
            self.assertEqual(self.client.get(f"{self.path}/latest").json()["result"], winner)

    def test_refuses_prepared_application(self):
        jobs = self.store.jobs("fixture")
        if len(jobs) > 1:
            prepared_app_id = prepare(self.store, jobs[1]["id"], "fixture", self.root)
        else:
            prepared_app_id = "app-prepared-144"
            with self.store.engine.begin() as connection:
                row = dict(connection.execute(
                    select(m.applications).where(m.applications.c.id == self.app_id)
                ).mappings().one())
                row.update(id=prepared_app_id, state="PREPARED", confirmation=None)
                connection.execute(m.applications.insert().values(**row))
        self.assertEqual(self.store.application(prepared_app_id)["state"], "PREPARED")
        response = self.client.post(
            f"/profiles/fixture/applications/{prepared_app_id}/user-confirmation",
            json=self._payload(request_id="prepared-req-1"),
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "USER_CONFIRMATION_STATE_NOT_ELIGIBLE")

    def test_concurrent_duplicate_request_id_and_postgres_for_update_lock(self):
        payload = self._payload(request_id="concurrent-req-1")

        def send():
            return self.client.post(self.path, json=payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: send(), range(2)))
        self.assertEqual([r.status_code for r in responses], [200, 200])
        bodies = [r.json() for r in responses]
        self.assertEqual(bodies[0]["confirmation_id"], bodies[1]["confirmation_id"])
        self.assertEqual(sorted(b["replayed"] for b in bodies), [False, True])

        captured_sql = []

        class _FakeResult:
            def mappings(self):
                return self

            def one_or_none(self):
                return {"id": self.app_id, "state": "SUBMISSION_UNCONFIRMED"}

        class _FakeConnection:
            def __init__(self, app_id):
                self.app_id = app_id

            def execute(self, statement):
                captured_sql.append(str(statement.compile(dialect=postgresql.dialect())))
                result = _FakeResult()
                result.app_id = self.app_id
                return result

        _application_row(_FakeConnection(self.app_id), "fixture", self.app_id, lock=True)
        self.assertEqual(len(captured_sql), 1)
        self.assertIn("FOR UPDATE", captured_sql[0])

    def test_validation_and_missing_application(self):
        missing = self.client.post(
            "/profiles/fixture/applications/does-not-exist/user-confirmation",
            json=self._payload(),
        )
        self.assertEqual(missing.status_code, 404)

        wrong_keys = self.client.post(self.path, json={"request_id": "x"})
        self.assertEqual(wrong_keys.status_code, 422)

        naive_ts = self.client.post(self.path, json=self._payload(confirmed_at="2026-12-25T12:30:00"))
        self.assertEqual(naive_ts.status_code, 422)
        self.assertEqual(naive_ts.json()["detail"]["code"], "USER_CONFIRMATION_TIMESTAMP_INVALID")

        bad_url = self.client.post(self.path, json=self._payload(confirmation_url="https://user:pw@example.com"))
        self.assertEqual(bad_url.status_code, 422)
        self.assertEqual(bad_url.json()["detail"]["code"], "USER_CONFIRMATION_URL_INVALID")

        bad_port = self.client.post(self.path, json=self._payload(confirmation_url="https://example.com:99999/confirm"))
        self.assertEqual(bad_port.status_code, 422)
        self.assertEqual(bad_port.json()["detail"]["code"], "USER_CONFIRMATION_URL_INVALID")

        dot_host = self.client.post(self.path, json=self._payload(confirmation_url="https://../confirm"))
        self.assertEqual(dot_host.status_code, 422)
        self.assertEqual(dot_host.json()["detail"]["code"], "USER_CONFIRMATION_URL_INVALID")

        ctrl_text = self.client.post(self.path, json=self._payload(confirmation_text="ok\x07bad"))
        self.assertEqual(ctrl_text.status_code, 422)
        self.assertEqual(ctrl_text.json()["detail"]["code"], "USER_CONFIRMATION_TEXT_INVALID")

        trailing_nl_ref = self.client.post(self.path, json=self._payload(reference_number="REF-1\n"))
        self.assertEqual(trailing_nl_ref.status_code, 422)
        self.assertEqual(trailing_nl_ref.json()["detail"]["code"], "USER_CONFIRMATION_REFERENCE_INVALID")

        bidi_text = self.client.post(self.path, json=self._payload(confirmation_text="ok\u202ebad"))
        self.assertEqual(bidi_text.status_code, 422)
        self.assertEqual(bidi_text.json()["detail"]["code"], "USER_CONFIRMATION_TEXT_INVALID")

        c1_url = self.client.post(self.path, json=self._payload(confirmation_url="https://example.com/a\x85b"))
        self.assertEqual(c1_url.status_code, 422)
        self.assertEqual(c1_url.json()["detail"]["code"], "USER_CONFIRMATION_URL_INVALID")

    def test_rejects_malformed_urls_and_lone_surrogates_without_writing_audit_rows(self):
        invalid_values = [
            ("confirmation_text", "text\ud800value", "USER_CONFIRMATION_TEXT_INVALID"),
            ("reference_number", "REF\ud8001", "USER_CONFIRMATION_REFERENCE_INVALID"),
            ("confirmation_url", "https://example.com/\ud800", "USER_CONFIRMATION_URL_INVALID"),
            ("confirmation_url", "https://[abc", "USER_CONFIRMATION_URL_INVALID"),
            ("confirmation_url", "https://[zzz]/x", "USER_CONFIRMATION_URL_INVALID"),
            ("confirmation_url", "https://example.com\uff03host/x", "USER_CONFIRMATION_URL_INVALID"),
        ]
        for index, (field, value, code) in enumerate(invalid_values):
            with self.subTest(field=field, value=repr(value)):
                response = self.client.post(
                    self.path,
                    content=json.dumps(
                        self._payload(request_id=f"invalid-unicode-{index}", **{field: value}),
                        ensure_ascii=True,
                    ),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json()["detail"]["code"], code)
                with self.store.engine.connect() as connection:
                    rows = connection.execute(
                        select(m.audit.c.id).where(m.audit.c.action == USER_CONFIRMATION_ACTION)
                    ).all()
                self.assertEqual(rows, [])

    def test_invalid_timestamp_cannot_poison_replay_or_latest(self):
        payload = self._payload(confirmed_at="2026-12-25\ud80012:30:00Z")
        with TestClient(self.client.app, raise_server_exceptions=False) as client:
            attempts = [
                client.post(self.path, content=json.dumps(payload), headers={"Content-Type": "application/json"})
                for _ in range(2)
            ]
            latest = client.get(f"{self.path}/latest")
        with self.store.engine.connect() as connection:
            rows = connection.execute(
                select(m.audit.c.id).where(m.audit.c.action == USER_CONFIRMATION_ACTION)
            ).all()
        self.assertEqual(([r.status_code for r in attempts], latest.status_code, len(rows)), ([422, 422], 200, 0))
        for response in attempts:
            self.assertEqual(response.json()["detail"]["code"], "USER_CONFIRMATION_TIMESTAMP_INVALID")
        self.assertEqual(latest.json(), {"result": None})

    def test_latest_rejects_a_stored_surrogate_record_without_server_error(self):
        created = self.client.post(self.path, json=self._payload())
        self.assertEqual(created.status_code, 200)
        confirmation_id = created.json()["confirmation_id"]
        with self.store.engine.begin() as connection:
            row = connection.execute(
                select(m.audit.c.payload).where(m.audit.c.id == confirmation_id)
            ).scalar_one()
        for field, value in (
            ("confirmation_text", "stored\ud800value"),
            ("confirmed_at", "2026-12-25\ud80012:30:00Z"),
            ("recorded_at", "2026-12-25\udfff12:30:00Z"),
        ):
            with self.subTest(field=field):
                with self.store.engine.begin() as connection:
                    connection.execute(
                        m.audit.update().where(m.audit.c.id == confirmation_id).values(payload={**row, field: value})
                    )
                latest = self.client.get(f"{self.path}/latest")
                self.assertEqual(latest.status_code, 409)
                self.assertEqual(latest.json()["detail"]["code"], "USER_CONFIRMATION_RECORD_INVALID")
                if field == "recorded_at":
                    replay = self.client.post(self.path, json=self._payload())
                    self.assertEqual(replay.status_code, 409)
                    self.assertEqual(replay.json()["detail"]["code"], "USER_CONFIRMATION_RECORD_INVALID")

    def test_real_externally_applied_application_records_user_confirmation(self):
        with self.store.engine.begin() as connection:
            connection.execute(
                m.applications.update()
                .where(m.applications.c.id == self.app_id)
                .values(target="REAL", state="EXTERNALLY_APPLIED", confirmation=None)
            )

        real_path = f"/profiles/fixture/applications/{self.app_id}/user-confirmation"
        created = self.client.post(
            real_path,
            json=self._payload(request_id="real-ext-req-1", confirmed_at="2026-12-25T12:30:00z"),
        )
        self.assertEqual(created.status_code, 200)
        body = created.json()
        self.assertEqual(body["attribution"], "USER_REPORTED")
        self.assertEqual(body["source"], "USER_REPORTED")
        self.assertFalse(body["detected"])
        self.assertFalse(body["provider_receipt_verified"])
        self.assertEqual(body["confirmed_at"], "2026-12-25T12:30:00z")

        latest = self.client.get(f"{real_path}/latest")
        self.assertEqual(latest.status_code, 200)
        self.assertEqual(latest.json()["result"]["confirmation_id"], body["confirmation_id"])
        self.assertFalse(latest.json()["result"]["replayed"])

        app_row = self.store.application(self.app_id)
        self.assertEqual(app_row["state"], "EXTERNALLY_APPLIED")
        self.assertEqual(app_row["target"], "REAL")
        self.assertIsNone(app_row["confirmation"])


if __name__ == "__main__":
    unittest.main()
