"""Public settings expose independently bounded application worker limits."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store


VALID_LIMITS = {
    "MJOBS_SOURCE_COLLECTION_CONCURRENCY": "4",
    "MJOBS_COMPANY_DISCOVERY_CONCURRENCY": "2",
    "MJOBS_AI_CONCURRENCY": "2",
    "MJOBS_DOCUMENT_GENERATION_CONCURRENCY": "2",
    "MJOBS_APPLICATION_AUTOMATION_CONCURRENCY": "1",
}

# BROWSER_COLLECTION_DIAGNOSTIC joined QUEUES in #403 (commit 5ce99bbd9) and shares
# the source_collection category with DISCOVER, so it tracks the same bounded limit.
EXPECTED_WORKER_LIMITS = {
    "DISCOVER": 4,
    "BROWSER_COLLECTION_DIAGNOSTIC": 4,
    "COMPANY_DISCOVER": 2,
    "AI_EVALUATE_QUEUED": 2,
    "COMPANY_SOURCE_REFRESH": 2,
    "PREPARE": 2,
    "RESUME_EXTRACT_QUEUED": 2,
    "UPLOADED_RESUME_COMPARE_QUEUED": 2,
    "APPLY_MOCK": 1,
    "APPLICATION_FORM_REVIEW": 1,
    "APPLICATION_DRY_RUN": 1,
}

DEFAULT_WORKER_LIMITS = {
    "DISCOVER": 2,
    "BROWSER_COLLECTION_DIAGNOSTIC": 2,
    "COMPANY_DISCOVER": 1,
    "AI_EVALUATE_QUEUED": 1,
    "COMPANY_SOURCE_REFRESH": 1,
    "PREPARE": 1,
    "RESUME_EXTRACT_QUEUED": 1,
    "UPLOADED_RESUME_COMPARE_QUEUED": 1,
    "APPLY_MOCK": 1,
    "APPLICATION_FORM_REVIEW": 1,
    "APPLICATION_DRY_RUN": 1,
}


class ConfigurationApplicationLimitsSustain276Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.database_url = f"sqlite:///{(self.root / 'settings.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def settings_client(self, *, raise_server_exceptions=True):
        app = create_app(
            self.store,
            "http://127.0.0.1:1",
            self.root,
            operation_mode="PERSONAL",
        )
        return TestClient(app, raise_server_exceptions=raise_server_exceptions)

    def assert_personal_limits(self, settings, expected_worker_limits):
        self.assertEqual(settings["operation_mode"], "PERSONAL")
        self.assertFalse(settings["external_submission_enabled"])
        self.assertEqual(settings["browser_workers"], 0)
        self.assertEqual(settings["worker_limits"], expected_worker_limits)

    def test_valid_limits_are_public_bounded_independent_and_stable_after_reopen(self):
        with patch.dict(os.environ, VALID_LIMITS, clear=True):
            with self.settings_client() as client:
                response = client.get("/settings")
                self.assertEqual(response.status_code, 200, response.text)
                first = response.json()
                self.assert_personal_limits(first, EXPECTED_WORKER_LIMITS)

                changed_limits = dict(EXPECTED_WORKER_LIMITS, DISCOVER=3,
                                      BROWSER_COLLECTION_DIAGNOSTIC=3)
                with patch.dict(os.environ, {"MJOBS_SOURCE_COLLECTION_CONCURRENCY": "3"}):
                    changed = client.get("/settings")
                self.assertEqual(changed.status_code, 200, changed.text)
                self.assert_personal_limits(changed.json(), changed_limits)

            self.store.engine.dispose()
            self.store = Store(self.database_url)
            self.store.migrate()
            with self.settings_client() as reopened_client:
                reopened = reopened_client.get("/settings")

        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(reopened.json(), first)
        self.assert_personal_limits(reopened.json(), EXPECTED_WORKER_LIMITS)

    def test_missing_values_fall_back_only_to_conservative_bounded_defaults(self):
        with patch.dict(os.environ, {}, clear=True), self.settings_client() as client:
            response = client.get("/settings")

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_personal_limits(response.json(), DEFAULT_WORKER_LIMITS)

    def test_empty_malformed_and_out_of_range_values_fail_value_free(self):
        invalid_values = (
            ("MJOBS_SOURCE_COLLECTION_CONCURRENCY", "", "empty"),
            ("MJOBS_SOURCE_COLLECTION_CONCURRENCY", "5", "above maximum"),
            ("MJOBS_COMPANY_DISCOVERY_CONCURRENCY", "not-a-number", "malformed"),
            ("MJOBS_AI_CONCURRENCY", "0", "below minimum"),
            ("MJOBS_DOCUMENT_GENERATION_CONCURRENCY", "3", "above maximum"),
            ("MJOBS_APPLICATION_AUTOMATION_CONCURRENCY", "999999", "above maximum"),
        )

        with patch.dict(os.environ, VALID_LIMITS, clear=True), \
                self.settings_client(raise_server_exceptions=False) as client:
            baseline = client.get("/settings")
            self.assertEqual(baseline.status_code, 200, baseline.text)
            expected = baseline.json()
            self.assert_personal_limits(expected, EXPECTED_WORKER_LIMITS)

            for name, value, reason in invalid_values:
                with self.subTest(name=name, reason=reason):
                    with patch.dict(os.environ, {name: value}):
                        response = client.get("/settings")
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertNotIn(name, response.text)
                    if value:
                        self.assertNotIn(value, response.text)
                    restored = client.get("/settings")
                    self.assertEqual(restored.status_code, 200, restored.text)
                    self.assertEqual(restored.json(), expected)


if __name__ == "__main__":
    unittest.main()
