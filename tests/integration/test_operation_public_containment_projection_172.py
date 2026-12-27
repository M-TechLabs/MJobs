"""Synthetic public containment fields and digest contract on operation readback."""
from pathlib import Path
import json
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from cli.acceptance_containment import ContainmentError, OwnedPublicContainment
from cli.acceptance_native_employer import COMPANY_ID
from cli.acceptance_source_containment import OwnedPublicSourceContainment
from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.aggregator_bootstrap import canonical_digest


class OperationPublicContainmentProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-operation-containment-projection-172-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'operations.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile({
            "id": "fixture", "name": "Synthetic Containment Owner",
            "email": "synthetic-containment-172@example.test",
            "answers": [], "facts": [],
        })
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def _insert(self, identifier, kind, entity_id, params, *, state="RUNNING",
                attempt_count=1, retry_count=0, cancel_requested=False):
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=identifier, kind=kind, entity_id=entity_id, params=params,
                state=state, error=None, updated_at="2026-12-27T00:00:00Z",
                attempt_count=attempt_count, retry_count=retry_count,
                cancel_requested=cancel_requested,
            ))

    def _rows(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.operations).order_by(
                m.operations.c.id,
            )).mappings()]

    def test_public_operations_preserve_typed_containment_fields_and_digests_without_private_payloads(self):
        sentinel = "SYNTHETIC_PRIVATE_CONTAINMENT_PAYLOAD_172"
        native_raw = {
            "source_id": "source-172",
            "request_id": "native-request-172",
            "profile_version": "v1",
            "native_posting_id": 6042172,
            "candidate": {"company_name": sentinel + "_CANDIDATE"},
            "native_job_link": {"private": sentinel + "_LINK"},
            "api_token": sentinel + "_TOKEN",
            "resume_result": {"private": sentinel + "_RESUME"},
        }
        child_raw = {
            "discovery_request_id": "request-172",
            "discovery_request_revision": 3,
            "profile_id": "fixture",
            "profile_version": "v1",
            "native_job_link": {"native_job_id": "6042172", "private": sentinel + "_LINK"},
            "candidate": {"company_name": sentinel + "_CANDIDATE"},
            "fetch_mode": "PUBLIC_HTTPS",
            "fixture_native_acquisition": {"private": sentinel + "_FIXTURE"},
        }
        self._insert("native-operation-172", "DISCOVER", "fixture", native_raw)
        self._insert("child-operation-172", "COMPANY_DISCOVER", COMPANY_ID, child_raw)
        before = self._rows()

        native_expected = {
            "source_id": "source-172",
            "request_id": "native-request-172",
            "profile_version": "v1",
            "native_posting_id": 6042172,
        }
        child_expected = {
            "discovery_request_id": "request-172",
            "discovery_request_revision": 3,
            "profile_id": "fixture",
            "profile_version": "v1",
            "fetch_mode": "PUBLIC_HTTPS",
        }
        for public_path, raw, expected in (
            ("/operations/native-operation-172", native_raw, native_expected),
            ("/operations/child-operation-172", child_raw, child_expected),
        ):
            with self.subTest(path=public_path):
                response = self.client.get(public_path)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn(sentinel, response.text)
                body = response.json()
                self.assertEqual(body["params"], expected)
                self.assertNotIn("params_sha256", body)
                self.assertNotIn(canonical_digest(raw), response.text)
                self.assertEqual(body["public_params_sha256"], canonical_digest(expected))
                self.assertRegex(body["public_params_sha256"], r"^[0-9a-f]{64}$")
        self.assertIs(type(self.client.get(
            "/operations/native-operation-172").json()["params"]["native_posting_id"]), int)
        self.assertIs(type(self.client.get(
            "/operations/child-operation-172").json()["params"]["discovery_request_revision"]), int)

        listing = self.client.get("/operations", params={"profile_id": "fixture"})
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertNotIn(sentinel, listing.text)
        self.assertEqual(self._rows(), before)

    def test_invalid_containment_scalar_types_are_omitted_without_coercion(self):
        sentinel = "SYNTHETIC_NESTED_CONTAINMENT_VALUE_172"
        raw = {
            "discovery_request_id": {"private": sentinel},
            "discovery_request_revision": True,
            "native_posting_id": "6042172",
            "source_id": "source-172",
            "profile_version": "v1",
        }
        self._insert("invalid-containment-172", "DISCOVER", "fixture", raw)
        response = self.client.get("/operations/invalid-containment-172")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(sentinel, response.text)
        body = response.json()
        self.assertEqual(body["params"], {
            "source_id": "source-172", "profile_version": "v1",
        })
        self.assertNotIn("params_sha256", body)
        self.assertEqual(
            body["public_params_sha256"], canonical_digest(body["params"]),
        )

    def test_every_ordinary_operation_readback_omits_internal_raw_digest(self):
        sentinel = "SYNTHETIC_PRIVATE_RAW_PARAM_172"
        raw = {
            "request_id": "request-172",
            "source_id": "source-172",
            "profile_version": "v1",
            "native_posting_id": 6042172,
            "private_note": sentinel,
        }
        raw_digest = canonical_digest(raw)
        self._insert("readback-operation-172", "DISCOVER", "fixture", raw,
                     state="DEAD_LETTERED")
        self._insert("cancel-operation-172", "DISCOVER", "fixture", {
            **raw, "request_id": "request-cancel-172",
        }, state="QUEUED", attempt_count=0)
        for path in (
            "/operations?profile_id=fixture",
            "/operations/readback-operation-172",
            "/operations?profile_id=fixture&request_id=request-172",
            "/operations/dead-letter-queue?profile_id=fixture",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn('"params_sha256"', response.text)
                self.assertNotIn(raw_digest, response.text)
                self.assertNotIn(sentinel, response.text)
        cancelled = self.client.post("/operations/cancel-operation-172/cancel")
        self.assertEqual(cancelled.status_code, 202, cancelled.text)
        self.assertNotIn('"params_sha256"', cancelled.text)
        self.assertNotIn(raw_digest, cancelled.text)
        self.assertNotIn(sentinel, cancelled.text)

    def test_containment_consumers_use_typed_fields_and_explicit_public_digests(self):
        sentinel = "SYNTHETIC_PRIVATE_STRIPE_LINK_172"
        native_raw = {
            "source_id": "source-172",
            "request_id": "native-request-172",
            "profile_version": "v1",
            "native_posting_id": 6042172,
        }
        child_raw = {
            "discovery_request_id": "request-172",
            "discovery_request_revision": 3,
            "profile_id": "fixture",
            "profile_version": "v1",
            "native_job_link": {"private": sentinel},
            "candidate": {"private": sentinel},
            "fixture_native_acquisition": {"private": sentinel},
        }
        self._insert("native-operation-172", "DISCOVER", "fixture", native_raw)
        self._insert("child-operation-172", "COMPANY_DISCOVER", COMPANY_ID, child_raw)
        native_row = self.client.get("/operations/native-operation-172").json()
        child_row = self.client.get("/operations/child-operation-172").json()
        self.assertNotIn("params_sha256", child_row)
        expected_public_params = {
            "discovery_request_id": "request-172",
            "discovery_request_revision": 3,
            "profile_id": "fixture",
            "profile_version": "v1",
        }
        self.assertEqual(child_row["params"], expected_public_params)

        stripe_probe = object.__new__(OwnedPublicSourceContainment)
        stripe_probe._native_employer_collection = {"operation_id": "child-operation-172"}
        stripe_probe._initial_company_operation_ids = set()
        stripe_probe._stripe_child_binding = {
            "state": "BOUND", "operation_id": "child-operation-172",
            "public_params": expected_public_params,
        }
        stripe_probe._stripe_child_progress = None
        stripe_probe._native_employer_cleanup = None
        self.assertEqual(
            stripe_probe._frozen_stripe_child([child_row], set()),
            "child-operation-172",
        )
        tampered_with_recomputed_digest = {
            **child_row,
            "params": {**child_row["params"], "discovery_request_revision": 4},
        }
        tampered_with_recomputed_digest["public_params_sha256"] = canonical_digest(
            tampered_with_recomputed_digest["params"])
        raw_legacy_row = {
            **child_row,
            "params": {**child_raw},
        }
        raw_legacy_row["public_params_sha256"] = canonical_digest(raw_legacy_row["params"])
        for mutated in (
            {**child_row, "params": {**child_row["params"], "discovery_request_revision": 4}},
            tampered_with_recomputed_digest,
            raw_legacy_row,
            {**child_row, "public_params_sha256": "0" * 64},
            {key: value for key, value in child_row.items()
             if key != "public_params_sha256"},
        ):
            with self.subTest(mutation=sorted(set(mutated) ^ set(child_row)) or "params"):
                with self.assertRaisesRegex(ContainmentError, "NATIVE_EMPLOYER_CHILD_SCOPE_CHANGED"):
                    stripe_probe._frozen_stripe_child([mutated], set())

        active_probe = object.__new__(OwnedPublicContainment)
        active_probe._api_get = lambda path: {"operations": [native_row]}
        active_probe._own_operation_id = None
        active_probe._own_profile_id = None
        active_probe._own_source_id = None
        active_probe._own_request_id = None
        active_probe.baseline = {"profile_id": "fixture"}
        active_probe._native_employer_collection = {
            "operation_id": "native-operation-172", "source_id": "source-172",
            "request_id": "native-request-172", "posting_id": 6042172,
        }
        self.assertEqual(active_probe._active_discoveries(), [])
        active_probe._native_employer_collection = {
            **active_probe._native_employer_collection, "posting_id": 6042173,
        }
        self.assertEqual(
            [row["id"] for row in active_probe._active_discoveries()],
            ["native-operation-172"],
        )
        self.assertNotIn(sentinel, json.dumps(native_row, sort_keys=True))
        self.assertNotIn(sentinel, json.dumps(child_row, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
