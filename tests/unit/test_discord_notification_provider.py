"""Historical Discord failure boundaries adapted to the current private HTTP client."""
import json
import logging

import httpx
import pytest

from services.notifications.configuration import parse_config
from services.notifications.providers.discord import DiscordProvider
from tests.unit.test_discord_provider import acknowledgement, config_data, event


PRIVATE = "SYNTHETIC_PRIVATE_DISCORD_FAILURE"
TOKEN = "synthetic_discord_webhook_secret"


class ReplyStream(httpx.SyncByteStream):
    def __init__(self, *, read_error=None, close_error=None):
        self.read_error, self.close_error = read_error, close_error
        self.closed = 0

    def __iter__(self):
        yield json.dumps(acknowledgement()).encode("utf-8")
        if self.read_error is not None:
            logging.getLogger("httpcore.http11").warning(PRIVATE)
            raise self.read_error

    def close(self):
        self.closed += 1
        if self.close_error is not None:
            logging.getLogger("httpcore.http11").warning(PRIVATE)
            raise self.close_error


class RecordingTransport(httpx.BaseTransport):
    def __init__(self, stream, *, request_error=None, close_error=None):
        self.stream = stream
        self.request_error, self.close_error = request_error, close_error
        self.requests = []
        self.closed = 0

    def handle_request(self, request):
        self.requests.append(request)
        if self.request_error is not None:
            logging.getLogger("httpx").warning(PRIVATE)
            raise self.request_error
        return httpx.Response(200, headers={"Content-Type": "application/json"}, stream=self.stream)

    def close(self):
        self.closed += 1
        if self.close_error is not None:
            logging.getLogger("httpcore.connection").warning(PRIVATE)
            raise self.close_error


def sender(tmp_path, transport):
    return DiscordProvider(
        parse_config(config_data(tmp_path)), transport=transport,
        environ={"DISCORD_SYNTHETIC_TOKEN": TOKEN},
    )


def assert_private(result, caplog):
    if result.status != "DELIVERED":
        assert result.message_id is None
    assert PRIVATE not in repr(result) + caplog.text
    assert TOKEN not in repr(result) + caplog.text


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout, RuntimeError])
def test_response_phase_failure_never_reports_not_connected(tmp_path, caplog, error):
    stream = ReplyStream(read_error=error(PRIVATE))
    transport = RecordingTransport(stream)
    result = sender(tmp_path, transport).send(event())
    assert result.status == "UNKNOWN"
    assert result.code != "NOTIFICATION_NOT_CONNECTED"
    assert len(transport.requests) == 1
    assert stream.closed == transport.closed == 1
    assert_private(result, caplog)


@pytest.mark.parametrize("response_fails,transport_fails", [
    (True, False), (False, True), (True, True),
])
def test_each_cleanup_runs_and_secret_bearing_failure_is_sanitized(
        tmp_path, caplog, response_fails, transport_fails):
    stream = ReplyStream(close_error=RuntimeError(PRIVATE) if response_fails else None)
    transport = RecordingTransport(
        stream, close_error=RuntimeError(PRIVATE) if transport_fails else None,
    )
    result = sender(tmp_path, transport).send(event())
    assert result.status == "UNKNOWN"
    assert result.code == "NOTIFICATION_TRANSPORT_UNCERTAIN"
    assert stream.closed == transport.closed == 1
    assert len(transport.requests) == 1
    assert_private(result, caplog)


@pytest.mark.parametrize("stage", ["response-close", "transport-close"])
@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout])
def test_connection_named_cleanup_failure_stays_uncertain(tmp_path, caplog, stage, error):
    stream = ReplyStream(close_error=error(PRIVATE) if stage == "response-close" else None)
    transport = RecordingTransport(
        stream, close_error=error(PRIVATE) if stage == "transport-close" else None,
    )
    result = sender(tmp_path, transport).send(event())
    assert result.status == "UNKNOWN"
    assert result.code != "NOTIFICATION_NOT_CONNECTED"
    assert stream.closed == transport.closed == 1
    assert_private(result, caplog)


def test_arbitrary_injected_request_exception_is_bounded_and_sanitized(tmp_path, caplog):
    transport = RecordingTransport(ReplyStream(), request_error=RuntimeError(PRIVATE))
    result = sender(tmp_path, transport).send(event())
    assert result.status == "UNKNOWN"
    assert result.code == "NOTIFICATION_TRANSPORT_UNCERTAIN"
    assert len(transport.requests) == 1 and transport.closed == 1
    assert transport.stream.closed == 0
    assert_private(result, caplog)


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout])
def test_injected_pre_response_connect_failure_cannot_establish_rejection(tmp_path, caplog, error):
    transport = RecordingTransport(ReplyStream(), request_error=error(PRIVATE))
    result = sender(tmp_path, transport).send(event())
    assert result.status == "UNKNOWN" and result.code == "NOTIFICATION_TRANSPORT_UNCERTAIN"
    assert len(transport.requests) == 1 and transport.closed == 1
    assert_private(result, caplog)


@pytest.mark.parametrize("signal", [KeyboardInterrupt, SystemExit])
def test_control_signals_propagate_after_owned_cleanup(tmp_path, signal):
    stream = ReplyStream(read_error=signal())
    transport = RecordingTransport(stream)
    with pytest.raises(signal):
        sender(tmp_path, transport).send(event())
    assert stream.closed == transport.closed == 1


def test_success_preserves_current_client_ownership_and_private_scope(tmp_path, caplog):
    stream = ReplyStream()
    transport = RecordingTransport(stream)
    result = sender(tmp_path, transport).send(event())
    assert result.status == "DELIVERED"
    assert result.message_id == "123456789012345678"
    assert stream.closed == transport.closed == 1
    assert len(transport.requests) == 1
    assert_private(result, caplog)


def test_credential_mapping_exception_is_rejected_without_secret_or_send(tmp_path, caplog):
    class ExplodingEnvironment:
        def get(self, *_args):
            raise RuntimeError(PRIVATE)
    transport = RecordingTransport(ReplyStream())
    provider = sender(tmp_path, transport)
    provider.environ = ExplodingEnvironment()
    result = provider.send(event())
    assert result.status == "REJECTED"
    assert result.code == "NOTIFICATION_CREDENTIAL_UNAVAILABLE"
    assert transport.requests == [] and transport.closed == 0
    assert_private(result, caplog)


def test_transport_setup_exception_is_sanitized_inside_private_scope(
        tmp_path, monkeypatch, caplog):
    def fail_setup(_deadline):
        logging.getLogger("httpcore.connection").warning(PRIVATE)
        raise RuntimeError(PRIVATE)
    monkeypatch.setattr(
        "services.notifications.providers.discord.SourceTransport", fail_setup,
    )
    result = sender(tmp_path, None).send(event())
    assert result.status == "UNKNOWN"
    assert result.code == "NOTIFICATION_TRANSPORT_UNCERTAIN"
    assert_private(result, caplog)


def test_repeated_conflicting_retry_after_hint_keeps_rate_limit_stop_without_resend(
        tmp_path, caplog):
    # Conflicting duplicate headers must not turn an unsupported 429 into a retry.
    class RateLimitedTransport(httpx.BaseTransport):
        def __init__(self):
            self.requests = []
            self.closed = 0

        def handle_request(self, request):
            self.requests.append(request)
            return httpx.Response(
                429,
                headers=[("Content-Type", "application/json"),
                         ("Retry-After", "1"), ("Retry-After", "2")],
                content=b'{"retry_after": 1}',
            )

        def close(self):
            self.closed += 1

    transport = RateLimitedTransport()
    result = sender(tmp_path, transport).send(event())
    assert result.status == "REJECTED"
    assert result.code == "NOTIFICATION_RATE_LIMIT_UNSUPPORTED"
    assert result.retry_after == 0
    assert len(transport.requests) == 1
    assert transport.closed == 1
    assert_private(result, caplog)
