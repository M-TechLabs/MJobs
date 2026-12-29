"""Mailbox tokens and SMTP passwords stay out of ordinary logs, including on errors.

Every value is a synthetic canary. Provider traffic uses an in-process transport.
"""
import logging
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from services.credentials.vault import CredentialCipher
from tests.unit import test_email_provider as email_fixture

_ROTATED = "PRIVATE_ROTATED_REFRESH_TOKEN"
_SMTP_PASSWORD = "synthetic-mj127-smtp-password-91ab"
_BASE = "/profiles/fixture/gmail-verification"


def _records(caplog):
    formatter = logging.Formatter()
    return "\n".join(formatter.format(record) for record in caplog.records)


def _logged_provider_hosts(caplog):
    """Exact provider hostnames from logged URLs or an explicit provider= marker."""
    hosts = set()
    for record in caplog.records:
        for token in record.getMessage().split():
            if token.startswith("provider="):
                hosts.add(token.partition("=")[2])
                continue
            token = token.strip("\"'")
            if "://" not in token:
                continue
            try:
                parsed = urlsplit(token)
            except ValueError:
                continue
            if parsed.scheme in {"http", "https"} and parsed.hostname:
                hosts.add(parsed.hostname)
    return hosts


@pytest.fixture
def gmail_api():
    from tests.integration import test_gmail_verification_api as source

    api = source.GmailVerificationApiTests()
    api.setUp()
    try:
        yield api, source
    finally:
        api.tearDown()


def _canaries(source):
    return (source._TOKEN, _ROTATED, "PRIVATE_ACCESS_TOKEN", "PRIVATE_CLIENT_SECRET",
            source._CODE, "PRIVATE_LINK_TOKEN")


def test_gmail_token_lifecycle_keeps_all_records_value_free(caplog, gmail_api):
    api, source = gmail_api
    caplog.set_level(logging.DEBUG)
    # Negative control: the all-record oracle detects a synthetic application leak.
    logging.getLogger("apps.api.gmail").error("synthetic leak %s", source._TOKEN)
    assert source._TOKEN in _records(caplog)
    caplog.clear()

    assert api._save().status_code == 200
    assert api._scan().status_code == 200
    assert api._save(token=_ROTATED).status_code == 200
    deleted = api.client.delete(_BASE)
    assert deleted.status_code == 200
    assert deleted.json()["revocation_status"] == "REVOKED"
    revoked = [request for request in api.requests if request.url.path.endswith("/revoke")]
    assert [_ROTATED.encode() in request.content for request in revoked] == [True]
    assert api._scan().status_code == 404

    records = _records(caplog)
    # Provider requests were in the captured logs; compare parsed hostnames exactly.
    hosts = _logged_provider_hosts(caplog)
    assert any(host == "gmail.googleapis.com" for host in hosts)
    for canary in _canaries(source):
        assert canary not in records


@pytest.mark.parametrize("target,name,operation", [
    ("cipher", "encrypt", "save"),
    ("store", "save_gmail_refresh_token", "save"),
    ("store", "encrypted_gmail_refresh_token", "scan"),
    ("cipher", "decrypt", "scan"),
    ("store", "delete_gmail_refresh_token", "delete"),
    ("store", "gmail_credential", "status"),
])
def test_unexpected_gmail_failure_is_fixed_and_carries_no_exception_text(
        caplog, gmail_api, target, name, operation):
    api, source = gmail_api
    assert api._save().status_code == 200
    before = api.store.encrypted_gmail_refresh_token("fixture")
    api.requests.clear()
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    leaked = " ".join(_canaries(source))
    owner = CredentialCipher if target == "cipher" else api.store
    with patch.object(owner, name, side_effect=RuntimeError(leaked)):
        # TestClient re-raises anything that escapes the app, which is what an
        # ASGI server would log with its traceback.
        response = {
            "save": lambda: api._save(token=_ROTATED),
            "scan": api._scan,
            "delete": lambda: api.client.delete(_BASE),
            "status": lambda: api.client.get(_BASE),
        }[operation]()

    assert response.status_code == 503
    assert response.json() == {"detail": {"code": "GMAIL_CREDENTIAL_STORE_UNAVAILABLE"}}
    assert api.store.encrypted_gmail_refresh_token("fixture") == before
    records = _records(caplog)
    assert "GMAIL_ROUTE_FAILED type=RuntimeError" in records
    for canary in _canaries(source):
        assert canary not in records
    if operation != "delete":
        # Failed delete may already have revoked the grant; the others fail closed
        # before any provider egress.
        assert api.requests == []


def test_invalid_gmail_input_keeps_its_validation_status(gmail_api):
    api, source = gmail_api
    response = api.client.put(_BASE, json={"refresh_token": source._TOKEN, "extra": True})
    assert response.status_code == 422


def test_database_write_failure_logs_no_token_or_ciphertext(caplog, gmail_api):
    api, source = gmail_api
    with api.store.engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER mj127_refuse BEFORE INSERT ON profile_gmail_credentials "
            "BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END")
    caplog.set_level(logging.DEBUG)
    caplog.clear()

    response = api._save()

    assert response.status_code == 503
    assert api.store.encrypted_gmail_refresh_token("fixture") is None
    records = _records(caplog)
    assert source._TOKEN not in records
    assert "MJCR1" not in records


@pytest.mark.parametrize("stage", ["login_error", "send_error", "exit_error"])
def test_smtp_password_is_absent_from_results_and_logs_on_failure(tmp_path, caplog, stage):
    provider = email_fixture.make_provider(
        tmp_path, environ={"SMTP_SYNTHETIC_PASSWORD": _SMTP_PASSWORD})
    setattr(email_fixture.FakeSMTP, stage, RuntimeError(_SMTP_PASSWORD))
    caplog.set_level(logging.DEBUG)
    try:
        result = provider.send(email_fixture.event())
    finally:
        setattr(email_fixture.FakeSMTP, stage, None)

    assert email_fixture.FakeSMTP.instances[0].login_args == ("mjobs-app", _SMTP_PASSWORD)
    assert _SMTP_PASSWORD not in repr(result)
    assert _SMTP_PASSWORD not in _records(caplog)
