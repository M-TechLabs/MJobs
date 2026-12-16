"""Sustain profile/provider-bound credential secrecy across public surfaces."""

import base64
from copy import deepcopy
from io import StringIO
import logging
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.credentials.vault import CredentialCipher, CredentialConfigurationError
from tests.integration.test_spine import PROFILE

WEB_BUNDLE_INDEX = Path(__file__).resolve().parents[2] / "apps" / "web" / "dist" / "index.html"


class SecretManagementSustainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-secret-management-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database = self.root / "credentials.db"
        self.database_url = f"sqlite:///{self.database.as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({
            **deepcopy(PROFILE),
            "id": "other-profile",
            "name": "Other Profile",
            "email": "other@example.test",
        })
        self.key = base64.urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
        self.wrong_key = base64.urlsafe_b64encode(b"abcdef0123456789abcdef0123456789").decode("ascii")
        self.environment = patch.dict(
            os.environ, {"MJOBS_CREDENTIAL_ENCRYPTION_KEY": self.key},
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)

        self.provider_probe_patch = patch(
            "services.credentials.connection.test_provider_connection",
            side_effect=AssertionError("provider network forbidden"),
        )
        self.provider_probe = self.provider_probe_patch.start()
        self.addCleanup(self.provider_probe_patch.stop)
        self.socket_boundary_patch = patch(
            "socket.create_connection",
            side_effect=AssertionError("socket network forbidden"),
        )
        self.socket_boundary = self.socket_boundary_patch.start()
        self.addCleanup(self.socket_boundary_patch.stop)

        self.logs = StringIO()
        self.log_handler = logging.StreamHandler(self.logs)
        self.root_logger = logging.getLogger()
        self.previous_root_level = self.root_logger.level
        self.root_logger.setLevel(logging.DEBUG)
        self.root_logger.addHandler(self.log_handler)

        def restore_logging():
            self.root_logger.removeHandler(self.log_handler)
            self.root_logger.setLevel(self.previous_root_level)

        self.addCleanup(restore_logging)

        self.client = TestClient(create_app(
            self.store,
            "http://127.0.0.1:1",
            self.root,
            "redis://127.0.0.1:1/0",
            operation_mode="PERSONAL",
        ))
        self.addCleanup(self.store.engine.dispose)
        self.addCleanup(self.client.close)

    def _save(self, profile_id="fixture", provider="openai", secret=None):
        secret = secret or "synthetic-secret-canary-never-return"
        response = self.client.put(
            f"/profiles/{profile_id}/provider-credentials/{provider}",
            json={"secret": secret},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return secret, response

    def _ciphertext(self, profile_id="fixture", provider="openai"):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.provider_credentials.c.encrypted_secret).where(
                m.provider_credentials.c.profile_id == profile_id,
                m.provider_credentials.c.provider == provider,
            )).scalar_one()

    def _assert_absent(self, corpus, *values):
        joined = "\n".join(str(item) for item in corpus)
        for value in values:
            with self.subTest(value=value[:24]):
                self.assertNotIn(value, joined)

    @unittest.skipUnless(
        WEB_BUNDLE_INDEX.is_file(),
        "NOT_RUN: apps/web/dist/index.html is absent; build apps/web to exercise the static root",
    )
    def test_static_root_html_is_served_and_redacted_across_reopen(self):
        secret, _ = self._save()
        ciphertext = self._ciphertext()
        encoded_ciphertext = base64.urlsafe_b64encode(ciphertext).decode("ascii")
        html = self.client.get("/")
        self.assertEqual(html.status_code, 200, html.text)
        self.assertIn("text/html", html.headers["content-type"])

        self.client.close()
        self.store.engine.dispose()
        reopened = Store(self.database_url)
        reopened_client = TestClient(create_app(
            reopened,
            "http://127.0.0.1:1",
            self.root,
            "redis://127.0.0.1:1/0",
            operation_mode="PERSONAL",
        ))
        try:
            reopened_html = reopened_client.get("/")
            self.assertEqual(reopened_html.status_code, 200, reopened_html.text)
            self._assert_absent(
                (html.text, reopened_html.text, self.logs.getvalue()),
                secret, encoded_ciphertext, ciphertext.hex(),
            )
        finally:
            reopened_client.close()
            reopened.engine.dispose()

    def test_log_capture_negative_control_observes_debug_records(self):
        marker = "SYNTHETIC_LOWER_LEVEL_CAPTURE_CONTROL"
        logging.getLogger("mjobs.secret-management.canary").debug(marker)
        self.log_handler.flush()
        self.assertIn(marker, self.logs.getvalue())

    def test_ciphertext_is_bound_and_redacted_from_reads_exports_html_logs_and_reopen(self):
        secret, created = self._save()
        ciphertext = self._ciphertext()
        encoded_ciphertext = base64.urlsafe_b64encode(ciphertext).decode("ascii")
        hex_ciphertext = ciphertext.hex()

        self.assertNotIn(secret.encode("utf-8"), ciphertext)
        self.assertNotIn(secret.encode("utf-8"), self.database.read_bytes())
        cipher = CredentialCipher.from_key_material(self.key)
        self.assertEqual(cipher.decrypt("fixture", "openai", ciphertext), secret)
        for profile_id, provider in (
                ("other-profile", "openai"), ("fixture", "anthropic")):
            with self.subTest(profile_id=profile_id, provider=provider), \
                    self.assertRaises(CredentialConfigurationError) as rejected:
                cipher.decrypt(profile_id, provider, ciphertext)
            self.assertEqual(rejected.exception.code, "CREDENTIAL_STORE_UNAVAILABLE")

        listed = self.client.get("/profiles/fixture/provider-credentials")
        other = self.client.get("/profiles/other-profile/provider-credentials")
        profile_export = self.client.get("/profiles/fixture/exports/profile.json")
        backup_export = self.client.get("/profiles/fixture/exports/backup.json")
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()["credentials"][0]["masked"], "********")
        self.assertEqual(other.json()["credentials"], [])
        self.assertEqual(profile_export.status_code, 200, profile_export.text)
        self.assertEqual(backup_export.status_code, 200, backup_export.text)

        self.client.close()
        self.store.engine.dispose()
        reopened = Store(self.database_url)
        reopened_client = TestClient(create_app(
            reopened,
            "http://127.0.0.1:1",
            self.root,
            "redis://127.0.0.1:1/0",
            operation_mode="PERSONAL",
        ))
        try:
            reopened_list = reopened_client.get("/profiles/fixture/provider-credentials")
            reopened_backup = reopened_client.get("/profiles/fixture/exports/backup.json")
            self.assertEqual(reopened_list.json()["credentials"][0]["masked"], "********")
            self.assertEqual(reopened_backup.status_code, 200, reopened_backup.text)
            self.assertEqual(reopened.encrypted_provider_credential("fixture", "openai"), ciphertext)
        finally:
            reopened_client.close()
            reopened.engine.dispose()

        corpus = (
            created.text, listed.text, other.text, profile_export.text, backup_export.text,
            reopened_list.text, reopened_backup.text, self.logs.getvalue(),
        )
        self._assert_absent(corpus, secret, encoded_ciphertext, hex_ciphertext)
        self.provider_probe.assert_not_called()
        self.socket_boundary.assert_not_called()

    def test_wrong_missing_key_and_malformed_fields_return_fixed_value_free_failures(self):
        secret, _ = self._save(secret="synthetic-error-canary-never-return")
        responses = []
        with patch.dict(os.environ, {"MJOBS_CREDENTIAL_ENCRYPTION_KEY": self.wrong_key}):
            responses.append(self.client.post(
                "/profiles/fixture/provider-credentials/openai/test"
            ))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MJOBS_CREDENTIAL_ENCRYPTION_KEY", None)
            responses.append(self.client.post(
                "/profiles/fixture/provider-credentials/openai/test"
            ))
        malformed_input = self.client.put(
            "/profiles/fixture/provider-credentials/openai",
            json={"secret": "", "extra": secret},
        )
        self.assertEqual(malformed_input.status_code, 422, malformed_input.text)
        self.assertEqual(malformed_input.json(), {
            "detail": {"code": "CREDENTIAL_INPUT_INVALID"},
        })
        responses.append(malformed_input)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.provider_credentials).where(
                m.provider_credentials.c.profile_id == "fixture",
                m.provider_credentials.c.provider == "openai",
            ).values(encrypted_secret=b"MJCR1-malformed-field"))
        responses.append(self.client.post(
            "/profiles/fixture/provider-credentials/openai/test"
        ))

        for response in (responses[0], responses[1], responses[3]):
            self.assertEqual(response.status_code, 503, response.text)
            self.assertEqual(response.json(), {
                "detail": {"code": "CREDENTIAL_STORE_UNAVAILABLE"},
            })
        self._assert_absent(
            [response.text for response in responses] + [self.logs.getvalue()],
            secret,
            "MJCR1-malformed-field",
        )
        self.provider_probe.assert_not_called()
        self.socket_boundary.assert_not_called()

    def test_cross_profile_or_provider_ciphertext_never_falls_back(self):
        secret, _ = self._save(secret="synthetic-scope-canary-never-return")
        ciphertext = self._ciphertext()
        self.store.save_provider_credential("other-profile", "openai", ciphertext)
        self.store.save_provider_credential("fixture", "anthropic", ciphertext)

        responses = [
            self.client.post("/profiles/other-profile/provider-credentials/openai/test"),
            self.client.post("/profiles/fixture/provider-credentials/anthropic/test"),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 503, response.text)
            self.assertEqual(response.json(), {
                "detail": {"code": "CREDENTIAL_STORE_UNAVAILABLE"},
            })
        metadata = self.client.get("/profiles/fixture/provider-credentials")
        backup = self.client.get("/profiles/fixture/exports/backup.json")
        self._assert_absent(
            [response.text for response in responses] + [metadata.text, backup.text,
                                                         self.logs.getvalue()],
            secret,
            base64.urlsafe_b64encode(ciphertext).decode("ascii"),
            ciphertext.hex(),
        )
        self.provider_probe.assert_not_called()
        self.socket_boundary.assert_not_called()


if __name__ == "__main__":
    unittest.main()
