"""Issue #206 / MJ-REQ-205: company rediscovery API invalid-input failure contract.

The narrow rediscovery route is ``POST /company-sources/{source_id}/rediscover``
(``CompanyRediscoveryInput`` in ``apps/api/main.py``). Its successful admission,
replay, conflict and cooldown statuses are covered by
``tests/integration/test_monitored_source_replacement_297.py``. The missing case
is a synthetic malformed body: the route must reject it with HTTP 422 before any
operation row exists, and a well-formed body for an unknown source must still be
the documented 404. Both execute on a local SQLite migration with no network.
"""
import copy
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


class CompanyRediscoveryInvalidInputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'rediscovery-api.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_rediscover_rejects_malformed_input_without_queueing(self):
        client = TestClient(create_app(
            self.store, "https://rediscovery.example", self.root, operation_mode="PERSONAL"))
        valid = {
            "profile_id": "fixture",
            "source_version": "a" * 64,
            "monitoring_revision": 1,
            "request_id": "request-1",
        }
        cases = [
            ("missing_profile_id", {key: value for key, value in valid.items()
                                    if key != "profile_id"}),
            ("empty_profile_id", {**valid, "profile_id": ""}),
            ("short_source_version", {**valid, "source_version": "a" * 63}),
            ("non_hex_source_version", {**valid, "source_version": "g" * 64}),
            ("zero_monitoring_revision", {**valid, "monitoring_revision": 0}),
            ("non_integer_monitoring_revision", {**valid, "monitoring_revision": "1"}),
            ("missing_request_id", {key: value for key, value in valid.items()
                                    if key != "request_id"}),
            ("unknown_field", {**valid, "unexpected": True}),
        ]
        with client:
            for name, payload in cases:
                with self.subTest(case=name):
                    response = client.post(
                        "/company-sources/unknown-source/rediscover", json=payload)
                    self.assertEqual(response.status_code, 422, response.text)
                    # The API deliberately masks concrete field names in
                    # validation locations, so only the envelope is asserted.
                    detail = response.json()["detail"]
                    self.assertTrue(detail, f"{name}: expected a validation error")
                    self.assertTrue(all(error["loc"] == ["body", "[field]"] for error in detail))

            # Well-formed input passes validation and reaches the documented
            # not-found branch of the same route.
            missing = client.post(
                "/company-sources/unknown-source/rediscover", json=valid)
            self.assertEqual(missing.status_code, 404, missing.text)
            self.assertEqual(missing.json()["detail"], "COMPANY_SOURCE_NOT_FOUND")

        self.assertEqual(self.store.count("worker_operations"), 0)


if __name__ == "__main__":
    unittest.main()
