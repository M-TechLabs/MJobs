"""Profile-scoped Gmail verification reads remain read-only and value-private."""
import base64
from pathlib import Path
import tempfile
from unittest.mock import patch
from urllib.parse import parse_qs
import unittest

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.gmail_verification import create_gmail_verification_router
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.documents.generate import prepare
from services.discovery.pipeline import discover
from services.tracking.applications import read_application_tracking
from tests.integration.test_spine import PROFILE


_TOKEN = "PRIVATE_GMAIL_REFRESH_TOKEN"
_CODE = "PRIVATE_VERIFICATION_CODE_738214"
_LINK = "https://boards.greenhouse.io/verify?token=PRIVATE_LINK_TOKEN"


def _encoded(content):
    return base64.urlsafe_b64encode(content.encode()).decode().rstrip("=")


class GmailVerificationApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-gmail-verification-")
        self.root = Path(self.directory.name)
        self.url = f"sqlite:///{(self.root / 'gmail.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Fixture",
                                 "email": "other@example.test"})
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        job = self.store.jobs("fixture")[0]
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        self.foreign_application_id = prepare(self.store, job["id"], "other", self.root)
        self.requests = []
        self.granted_scope = "https://www.googleapis.com/auth/gmail.readonly"
        self.handler = self._gmail_response
        self.app = FastAPI()
        self.app.include_router(create_gmail_verification_router(
            self.store, client_factory=self._client_factory,
        ))
        self.client = TestClient(self.app)
        self.base = "/profiles/fixture/gmail-verification"
        self.environment = patch.dict("os.environ", {
            "MJOBS_GMAIL_OAUTH_CLIENT_ID": "synthetic-client-id",
            "MJOBS_GMAIL_OAUTH_CLIENT_SECRET": "PRIVATE_CLIENT_SECRET",
            "MJOBS_CREDENTIAL_ENCRYPTION_KEY": base64.urlsafe_b64encode(b"k" * 32).decode(),
        })
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def _client_factory(self, **kwargs):
        return httpx.Client(transport=httpx.MockTransport(self.handler), **kwargs)

    def _gmail_response(self, request):
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            if request.url.path.endswith("/revoke"):
                return httpx.Response(200)
            fields = parse_qs(request.content.decode())
            self.assertEqual(fields["grant_type"], ["refresh_token"])
            self.assertEqual(fields["refresh_token"], [_TOKEN])
            return httpx.Response(200, json={"access_token": "PRIVATE_ACCESS_TOKEN",
                                             "token_type": "Bearer",
                                             "scope": self.granted_scope})
        self.assertEqual(request.url.host, "gmail.googleapis.com")
        self.assertEqual(request.headers["authorization"], "Bearer PRIVATE_ACCESS_TOKEN")
        if request.url.path.endswith("/messages"):
            self.assertEqual(request.method, "GET")
            return httpx.Response(200, json={"messages": [{"id": "msg-1"}]})
        if request.url.params.get("format") == "metadata":
            self.assertEqual(request.method, "GET")
            return httpx.Response(200, json={
                "id": "msg-1", "internalDate": "1796128200000",
                "payload": {"headers": [
                    {"name": "From", "value": "Hiring Team <jobs@greenhouse.io>"},
                    {"name": "Subject", "value": "Verification code for application"},
                    {"name": "Date", "value": "Tue, 01 Dec 2026 12:30:00 +0000"},
                ]},
            })
        self.assertEqual(request.url.params.get("format"), "full")
        self.assertEqual(request.method, "GET")
        return httpx.Response(200, json={
            "id": "msg-1", "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "Hiring Team <jobs@greenhouse.io>"},
                    {"name": "Subject", "value": "Verification code for application"},
                    {"name": "Date", "value": "Tue, 01 Dec 2026 12:30:00 +0000"},
                ],
                "body": {"data": _encoded(
                    f"Use verification code 738214. {_LINK}\n{_CODE}"
                )},
            },
        })

    def _save(self, profile="fixture", token=_TOKEN):
        return self.client.put(f"/profiles/{profile}/gmail-verification",
                               json={"refresh_token": token})

    def _scan(self, profile="fixture", application_id=None):
        app_id = application_id or self.application_id
        return self.client.post(
            f"/profiles/{profile}/applications/{app_id}/gmail-verification/scan"
        )

    def test_scan_is_profile_scoped_header_first_transient_and_does_not_change_app_state(self):
        before_application = self.store.application(self.application_id)
        before_tracking = read_application_tracking(self.store, "fixture", self.application_id)
        saved = self._save()
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["masked"], "********")
        self.assertNotIn(_TOKEN, saved.text)
        with self.store.engine.connect() as connection:
            encrypted = connection.execute(select(
                m.profile_gmail_credentials.c.encrypted_refresh_token,
            )).scalar_one()
        self.assertNotIn(_TOKEN.encode(), encrypted)

        other = self.client.get("/profiles/other/gmail-verification")
        self.assertFalse(other.json()["configured"])
        self.assertEqual(len(self.requests), 0)

        scanned = self._scan()
        self.assertEqual(scanned.status_code, 200, scanned.text)
        payload = scanned.json()
        self.assertEqual(payload["headers_scanned"], 1)
        self.assertEqual(len(payload["candidates"]), 1)
        self.assertEqual(payload["candidates"][0]["code"], "738214")
        self.assertEqual(payload["candidates"][0]["link"], _LINK)
        self.assertNotIn("body", payload)
        self.assertNotIn(_TOKEN, scanned.text)
        self.assertNotIn("PRIVATE_ACCESS_TOKEN", scanned.text)

        methods = [(request.method, request.url.host, request.url.path,
                    request.url.params.get("format")) for request in self.requests]
        self.assertEqual([entry[3] for entry in methods if entry[2].endswith("/msg-1")],
                         ["metadata", "full"])
        self.assertTrue(all(entry[0] in {"GET", "POST"} for entry in methods))
        self.assertFalse(any(request.url.path.endswith(("/modify", "/send", "/messages/batchModify"))
                             for request in self.requests))

        after_application = self.store.application(self.application_id)
        after_tracking = read_application_tracking(self.store, "fixture", self.application_id)
        self.assertEqual(after_application["state"], before_application["state"])
        self.assertEqual(after_application["confirmation"], before_application["confirmation"])
        self.assertEqual(after_tracking, before_tracking)
        audits = self._scan_audits()
        self.assertEqual(len(audits), 1)
        audit_text = str(audits[0]["payload"])
        for private_value in (_TOKEN, "PRIVATE_ACCESS_TOKEN", _CODE, _LINK,
                              "jobs@greenhouse.io", "Verification code for application"):
            self.assertNotIn(private_value, audit_text)
        self.assertEqual(audits[0]["payload"], {
            "provider": "gmail", "headers_scanned": 1, "candidates_found": 1,
        })

    def test_wrong_profile_application_is_refused_before_provider_egress(self):
        self._save()
        response = self._scan(application_id=self.foreign_application_id)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.requests, [])
        self.assertEqual(self._scan_audits(), [])

    def test_broader_mailbox_scope_is_refused_before_message_listing(self):
        self._save()
        self.granted_scope = "https://www.googleapis.com/auth/gmail.modify"
        response = self._scan()
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()["detail"]["code"], "GMAIL_SCOPE_NOT_READ_ONLY")
        self.assertEqual([request.url.host for request in self.requests], ["oauth2.googleapis.com"])
        self.assertEqual(self._scan_audits(), [])

    def test_disconnect_removes_local_token_and_other_profile_connection(self):
        self._save()
        self._save(profile="other", token="OTHER_PRIVATE_REFRESH_TOKEN")
        response = self.client.delete(self.base)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["configured"], False)
        self.assertEqual(response.json()["revocation_status"], "REVOKED")
        self.assertFalse(self.client.get("/profiles/fixture/gmail-verification").json()["configured"])
        self.assertTrue(self.client.get("/profiles/other/gmail-verification").json()["configured"])
        revoke = [request for request in self.requests if request.url.path.endswith("/revoke")]
        self.assertEqual(len(revoke), 1)
        self.assertIn(_TOKEN.encode(), revoke[0].content)

    def test_disconnect_still_removes_ciphertext_when_encryption_key_is_unavailable(self):
        self.assertEqual(self._save().status_code, 200)
        with patch.dict("os.environ", {"MJOBS_CREDENTIAL_ENCRYPTION_KEY": ""}):
            response = self.client.delete(self.base)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["revocation_status"], "NOT_CONFIRMED")
        self.assertFalse(self.client.get(self.base).json()["configured"])
        self.assertEqual(self.requests, [])

    def test_api_scan_enforces_exact_scope_ten_message_cap_and_link_guard(self):
        self._save()
        self.granted_scope = (
            "https://www.googleapis.com/auth/gmail.readonly "
            "https://www.googleapis.com/auth/gmail.send"
        )
        superset = self._scan()
        self.assertEqual(superset.status_code, 403, superset.text)
        self.assertEqual([request.url.host for request in self.requests], ["oauth2.googleapis.com"])
        self.assertEqual(self._scan_audits(), [])

        self.granted_scope = "https://www.googleapis.com/auth/gmail.readonly"
        self.requests.clear()
        metadata_ids, full_ids = [], []

        def capped_handler(request):
            self.requests.append(request)
            if request.url.host == "oauth2.googleapis.com":
                return httpx.Response(200, json={
                    "access_token": "PRIVATE_ACCESS_TOKEN", "token_type": "Bearer", "scope": self.granted_scope,
                })
            if request.url.path.endswith("/messages"):
                return httpx.Response(200, json={
                    "messages": [{"id": f"msg-{i}"} for i in range(12)], "nextPageToken": "PAGE_2",
                })
            message_id = request.url.path.rsplit("/", 1)[-1]
            if request.url.params.get("format") == "metadata":
                metadata_ids.append(message_id)
                hdrs = (
                    [{"name": "From", "value": "Hiring Team <jobs@greenhouse.io>"},
                     {"name": "Subject", "value": "Your application verification"},
                     {"name": "Date", "value": "Mon, 01 Jan 2001 00:00:00 +0000"}]
                    if message_id in {"msg-0", "msg-1", "msg-10", "msg-11"} else
                    [{"name": "From", "value": "store@example.net"}, {"name": "Subject", "value": "Receipt"}]
                )
                return httpx.Response(200, json={"id": message_id, "internalDate": "1796128200000", "payload": {"headers": hdrs}})
            full_ids.append(message_id)
            body = (
                '<html><body><a href="https://boards.greenhouse.io/help?next=verify">Help</a>'
                f'<a href="{_LINK}">Verify email</a></body></html>'
                if message_id == "msg-0" else
                '<html><body><p>Your application verification update.</p>'
                '<footer><a href="https://boards.greenhouse.io/privacy">Privacy</a></footer></body></html>'
            )
            return httpx.Response(200, json={"id": message_id, "payload": {"mimeType": "text/html", "body": {"data": _encoded(body)}}})

        self.handler = capped_handler
        response = self._scan()
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["headers_scanned"], 10)
        self.assertEqual(len(payload["candidates"]), 1)
        self.assertEqual(payload["candidates"][0]["link"], _LINK)
        self.assertEqual(payload["candidates"][0]["received_at"], "2026-12-01T12:30:00+00:00")
        self.assertEqual(metadata_ids, [f"msg-{i}" for i in range(10)])
        self.assertEqual(full_ids, ["msg-0", "msg-1"])
        self.assertEqual(self._scan_audits()[0]["payload"], {
            "provider": "gmail", "headers_scanned": 10, "candidates_found": 1,
        })

    def _scan_audits(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.action == "GMAIL_VERIFICATION_SCAN")).mappings()]


if __name__ == "__main__":
    unittest.main()
