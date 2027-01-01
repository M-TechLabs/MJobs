"""Synthetic provider replies and malformed CLI inputs must stay out of diagnostics."""
import logging
import sys
from unittest.mock import MagicMock, Mock

import httpx
import pytest

from cli import local_backup, notifications, protected_config_backup
from services.credentials import connection
from services.credentials.private_http import private_credential_http
from services.mailbox import gmail_verification as gmail
from tests.unit import test_ntfy_provider as ntfy
from tests.unit.test_webhook_private_http import capture, drain, payload

CANARY = "synthetic_private_127_echo"


@pytest.mark.parametrize("operation", ["openai", "anthropic", "scan", "revoke", "ntfy"])
def test_provider_echo_cannot_reach_http_handlers(tmp_path, operation, capsys):
    requests = []

    def reply(request):
        requests.append(request)
        return httpx.Response(401, extensions={"reason_phrase": CANARY.encode()},
                              headers={"Set-Cookie": "session=" + CANARY})

    def factory(**kwargs):
        return httpx.Client(transport=httpx.MockTransport(reply), **kwargs)

    with capture() as (direct, ancestor, queued):
        # Actual HTTPX INFO output includes the server-controlled reason phrase.
        with factory() as client:
            client.get("https://synthetic.invalid/")
        for records in (direct.records, ancestor.records, drain(queued)):
            assert CANARY in payload(records)
        direct.records.clear()
        ancestor.records.clear()
        requests.clear()

        if operation in {"openai", "anthropic"}:
            result = connection.test_provider_connection(operation, CANARY, factory)
            assert result == {"status": "FAILED", "code": "CREDENTIAL_REJECTED"}
        elif operation == "scan":
            mailbox = gmail.GmailReadonlyMailbox(
                client_id="fixture", client_secret=CANARY, refresh_token=CANARY,
                client_factory=factory,
            )
            with pytest.raises(gmail.GmailMailboxError, match="GMAIL_CREDENTIAL_REJECTED"):
                mailbox.scan()
        elif operation == "revoke":
            assert not gmail.revoke_gmail_refresh_token(CANARY, factory)
        else:
            provider = ntfy.provider(tmp_path, reply, token_env="MJOBS_TEST_TOKEN")
            provider.environ = {"MJOBS_TEST_TOKEN": CANARY}
            assert provider.send(ntfy.event()).code == "NOTIFICATION_AUTH_REJECTED"
        assert len(requests) == 1
        assert CANARY in str(requests[0].headers.raw) or CANARY.encode() in requests[0].content
        logging.getLogger("httpcore.connection").debug("unrelated-after-request")
        for records in (direct.records, ancestor.records, drain(queued)):
            assert "unrelated-after-request" in payload(records)
            assert f"{requests[0].method} HTTP/1.1 401 Unauthorized" in payload(records)
            assert "gmail.googleapis.com" not in payload(records)
            assert CANARY not in payload(records)
    output = capsys.readouterr()
    assert CANARY not in output.out + output.err


@pytest.mark.parametrize("change", [
    {}, {"scheme": "http"}, {"port": 8443}, {"username": CANARY},
    {"host": "gmail.googleapis.com.synthetic.invalid"},
    {"path": "/" + CANARY}, {"query": CANARY.encode()}, {"fragment": CANARY},
])
def test_gmail_marker_requires_unmodified_message_listing(caplog, change):
    seen = []

    def reply(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(200, json={
                "access_token": CANARY, "token_type": "Bearer", "scope": gmail.GMAIL_READONLY_SCOPE,
            })
        return httpx.Response(200, json={"messages": [], "private": CANARY},
                              headers={"Set-Cookie": "session=" + CANARY},
                              extensions={"reason_phrase": CANARY.encode()})

    def rewrite(request):
        if request.method == "GET":
            request.url = request.url.copy_with(**change)

    def factory(**kwargs):
        return httpx.Client(transport=httpx.MockTransport(reply),
                            event_hooks={"request": [rewrite]}, **kwargs)

    mailbox = gmail.GmailReadonlyMailbox(
        client_id=CANARY, client_secret=CANARY, refresh_token=CANARY, client_factory=factory,
    )
    unrelated_message = "unrelated gmail.googleapis.com probe"
    with caplog.at_level(logging.DEBUG):
        assert mailbox.scan() == {"headers_scanned": 0, "candidates": []}
        logging.getLogger("synthetic.unrelated").info(unrelated_message)
    assert len(seen) == 2 and seen[1].method == "GET"
    assert seen[1].headers["Authorization"] == "Bearer " + CANARY
    expected_url = httpx.URL(
        "https://gmail.googleapis.com/gmail/v1/users/me/messages",
        params={"q": "newer_than:1d", "maxResults": gmail.MAX_MESSAGES_PER_SCAN},
    ).copy_with(**change)
    request_url = seen[1].url
    assert (request_url.scheme, request_url.host, request_url.port,
            request_url.username, request_url.password, request_url.path,
            request_url.query, request_url.fragment) == (
        expected_url.scheme, expected_url.host, expected_url.port,
        expected_url.username, expected_url.password, expected_url.path,
        expected_url.query, expected_url.fragment,
    )
    records = payload(caplog.records)
    assert "GET HTTP/1.1 200 OK" in records
    assert CANARY not in records
    for part in ("synthetic.invalid", "oauth2.googleapis.com", "/gmail/v1", "maxResults", "newer_than"):
        assert part not in records
    marker = "Gmail message listing provider=gmail.googleapis.com"
    marker_records = [
        r for r in caplog.records if r.name == gmail.__name__ and r.msg == marker
    ]
    assert [
        (r.name, r.levelno, r.msg, r.args) for r in marker_records
    ] == ([] if change else [
        (gmail.__name__, logging.INFO, marker, ()),
    ])
    expected_messages = [
        "Private HTTP POST HTTP/1.1 200 OK",
        "Private HTTP GET HTTP/1.1 200 OK",
    ] + ([] if change else [marker]) + [unrelated_message]
    assert sorted(record.getMessage() for record in caplog.records) == sorted(expected_messages)


@pytest.mark.parametrize("method,version,status,expected", [
    ("GET", "HTTP/2", 503, "GET HTTP/2 503 Service Unavailable"),
    (CANARY, CANARY, 599, "request HTTP 599"),
    ("POST", "HTTP/1.1", CANARY, "Private HTTP activity"),
    ("POST", "HTTP/1.1", 999999, "Private HTTP activity"),
])
def test_request_summary_accepts_only_bounded_diagnostics(method, version, status, expected):
    with capture() as (direct, ancestor, queued), private_credential_http():
        logging.getLogger("httpx").info(
            'HTTP Request: %s %s "%s %d %s"', method, "https://synthetic.invalid/" + CANARY,
            version, status, CANARY, extra={"cookie": CANARY},
        )
        for records in (direct.records, ancestor.records, drain(queued)):
            assert expected in payload(records)
            assert CANARY not in payload(records)


def test_failed_transport_drops_wire_debug_extras_and_tracebacks():
    def fail(request):
        try:
            raise httpx.ReadError(CANARY, request=request)
        except httpx.ReadError:
            logging.getLogger("httpcore.http11").debug(
                "receive_response_headers.failed %s", CANARY, exc_info=True,
                extra={"headers": {"Set-Cookie": "session=" + CANARY}},
            )
            logging.getLogger("httpx").info("retry %s", CANARY, exc_info=True,
                                            extra={"api_key": CANARY})
            raise

    def factory(**kwargs):
        return httpx.Client(transport=httpx.MockTransport(fail), **kwargs)

    with capture() as (direct, ancestor, queued):
        result = connection.test_provider_connection("openai", CANARY, factory)
        assert result == {"status": "FAILED", "code": "CREDENTIAL_PROVIDER_UNAVAILABLE"}
        logging.getLogger("httpcore.http11").debug("ordinary-after-failure")
        for records in (direct.records, ancestor.records, drain(queued)):
            assert "Private HTTP activity" in payload(records)
            assert "ordinary-after-failure" in payload(records)
            assert CANARY not in payload(records)


@pytest.mark.parametrize("command,argv", [
    (protected_config_backup, ["keygen", "--key-file", "unused", "--token=" + CANARY]),
    (notifications, ["status", "--limit", CANARY]),
    (local_backup, ["restore", "--port", CANARY]),
])
def test_invalid_cli_values_do_not_reach_stderr(monkeypatch, capsys, command, argv):
    monkeypatch.setattr(sys, "argv", ["fixture", *argv])
    with pytest.raises(SystemExit) as failure:
        command.main()
    assert failure.value.code == 2
    output = capsys.readouterr()
    assert output.out == "" and "usage:" in output.err
    assert CANARY not in output.err


@pytest.mark.parametrize("stage", ["init", "connect", "query", "dispose"])
def test_restore_verification_never_prints_driver_errors(monkeypatch, capsys, caplog, stage):
    store = MagicMock()
    engine = store.return_value.engine
    session = engine.connect.return_value.__enter__.return_value
    session.execute.return_value = []
    operations = {"init": store, "connect": engine.connect, "query": session.execute,
                  "dispose": engine.dispose}
    operations[stage].side_effect = RuntimeError("password=" + CANARY)
    monkeypatch.setattr(local_backup, "Store", store)
    monkeypatch.setattr(local_backup.CredentialCipher, "from_environment", Mock())
    monkeypatch.setenv("MJOBS_DATABASE_URL", "synthetic://" + CANARY)
    monkeypatch.setattr(sys, "argv", ["fixture", "verify-credentials"])
    with pytest.raises(SystemExit) as failure:
        local_backup.main()
    assert failure.value.code == 2
    operations[stage].assert_called_once()
    if stage != "init":
        engine.dispose.assert_called_once()
    output = capsys.readouterr()
    assert output.out == "" and "Credential verification failed" in output.err
    assert CANARY not in output.err + caplog.text
