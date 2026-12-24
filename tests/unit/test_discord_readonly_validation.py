"""Bounded read-only Discord webhook validation contracts; no live Discord call."""
import json
import logging
from pathlib import Path

import httpx
import pytest

from cli.notifications import main
from services.notifications.configuration import parse_config
from services.notifications.contract import NotificationError, ValidationResult
from services.notifications.providers import (
    capability_descriptors, validate_provider,
)
from services.notifications.providers.discord import DiscordProvider
from tests.unit.test_discord_provider import config_data


TOKEN = "synthetic_discord_readonly_secret"
PRIVATE = "SYNTHETIC_PRIVATE_WEBHOOK_METADATA"


def metadata(**changes):
    return {
        "id": "12345678901234567", "type": 1, "name": PRIVATE,
        "channel_id": "98765432109876543", **changes,
    }


def validator(tmp_path, handler, **config):
    parsed = parse_config(config_data(tmp_path, **config))
    return DiscordProvider(
        parsed, transport=httpx.MockTransport(handler),
        environ={"DISCORD_SYNTHETIC_TOKEN": TOKEN},
    )


def test_validate_performs_one_bounded_readonly_get_without_state_or_secret_logs(
        tmp_path, caplog):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        assert str(request.url) == (
            "https://discord.com/api/webhooks/12345678901234567/" + TOKEN)
        assert request.content == b""
        assert "content-type" not in request.headers
        assert request.headers["accept"] == "application/json"
        assert request.headers["accept-encoding"] == "identity"
        assert request.headers["user-agent"] == "MJobs-Notifications/1.0"
        return httpx.Response(200, json=metadata())

    with caplog.at_level(logging.DEBUG):
        result = validator(tmp_path, handler).validate()
    assert result == ValidationResult("VALIDATED", "NOTIFICATION_WEBHOOK_VALIDATED", 0)
    assert len(requests) == 1
    assert not list(tmp_path.iterdir())
    assert TOKEN not in repr(result) + caplog.text
    assert PRIVATE not in repr(result) + caplog.text
    assert "/api/webhooks/" not in caplog.text


def test_validate_encodes_opaque_token_as_one_path_segment(tmp_path):
    secret = "fixture/+?#%\u96ea"
    encoded = "fixture%2F%2B%3F%23%25%E9%9B%AA"
    seen = []

    def handler(request):
        seen.append(request)
        assert request.url.raw_path == (
            "/api/webhooks/12345678901234567/" + encoded).encode("ascii")
        return httpx.Response(200, json=metadata())

    config = parse_config(config_data(tmp_path))
    result = DiscordProvider(
        config, transport=httpx.MockTransport(handler),
        environ={"DISCORD_SYNTHETIC_TOKEN": secret},
    ).validate()
    assert (result.status, result.code) == ("VALIDATED", "NOTIFICATION_WEBHOOK_VALIDATED")
    assert len(seen) == 1
    assert secret not in repr(result)


@pytest.mark.parametrize("status,expected_status,code", [
    (401, "REJECTED", "NOTIFICATION_AUTH_REJECTED"),
    (403, "REJECTED", "NOTIFICATION_AUTH_REJECTED"),
    (404, "REJECTED", "NOTIFICATION_DESTINATION_REJECTED"),
    (204, "UNKNOWN", "NOTIFICATION_VALIDATION_UNCONFIRMED"),
    (302, "UNKNOWN", "NOTIFICATION_VALIDATION_UNCONFIRMED"),
    (400, "UNKNOWN", "NOTIFICATION_VALIDATION_UNCONFIRMED"),
    (500, "UNKNOWN", "NOTIFICATION_VALIDATION_UNCONFIRMED"),
])
def test_validate_status_outcomes_are_bounded_and_sanitized(
        tmp_path, status, expected_status, code):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            status, headers={"Location": "https://attacker.invalid/"},
            content=b"PRIVATE_RESPONSE_BODY",
        )

    result = validator(tmp_path, handler).validate()
    assert (result.status, result.code) == (expected_status, code)
    assert len(requests) == 1
    assert "PRIVATE_RESPONSE_BODY" not in repr(result)


@pytest.mark.parametrize("response,code", [
    (httpx.Response(200, json=metadata(id="22345678901234567")),
     "NOTIFICATION_VALIDATION_INVALID"),
    (httpx.Response(200, json=metadata(type=2)),
     "NOTIFICATION_VALIDATION_INVALID"),
    (httpx.Response(200, json=metadata(type=True)),
     "NOTIFICATION_VALIDATION_INVALID"),
    (httpx.Response(200, json={"id": "12345678901234567"}),
     "NOTIFICATION_VALIDATION_INVALID"),
    (httpx.Response(200, json=[]),
     "NOTIFICATION_VALIDATION_INVALID"),
    (httpx.Response(200, content=b"not-json",
                    headers={"Content-Type": "application/json"}),
     "NOTIFICATION_VALIDATION_INVALID"),
    (httpx.Response(200, json=metadata(),
                    headers={"Content-Type": "text/html"}),
     "NOTIFICATION_VALIDATION_INVALID"),
    (httpx.Response(200, content=b"x" * 65537,
                    headers={"Content-Type": "application/json"}),
     "NOTIFICATION_VALIDATION_TOO_LARGE"),
])
def test_validate_rejects_mismatched_or_malformed_metadata(tmp_path, response, code):
    result = validator(tmp_path, lambda _request: response).validate()
    assert (result.status, result.code) == ("UNKNOWN", code)
    assert PRIVATE not in repr(result)


def test_validate_never_decodes_compressed_metadata(tmp_path):
    class ForbiddenStream(httpx.SyncByteStream):
        def __iter__(self):
            raise AssertionError("Compressed validation body must not be decoded")
        def close(self):
            pass

    response = httpx.Response(
        200, headers={"Content-Type": "application/json",
                      "Content-Encoding": "gzip"},
        stream=ForbiddenStream(),
    )
    result = validator(tmp_path, lambda _request: response).validate()
    assert (result.status, result.code) == (
        "UNKNOWN", "NOTIFICATION_VALIDATION_ENCODING_UNSUPPORTED")


@pytest.mark.parametrize("body,headers,code,delay", [
    (b'{"retry_after":740.1}', [("Retry-After", "60"),
                                ("X-RateLimit-Reset-After", "200.01")],
     "NOTIFICATION_RATE_LIMITED", 741),
    (b'{"retry_after":1}', [("Retry-After", "1"), ("Retry-After", "2")],
     "NOTIFICATION_RATE_LIMIT_UNSUPPORTED", 0),
    (b'{"retry_after":1,"retry_after":1000}', [("Retry-After", "1")],
     "NOTIFICATION_RATE_LIMIT_UNSUPPORTED", 0),
    (b'{"retry_after":"1000"}', [], "NOTIFICATION_RATE_LIMIT_UNSUPPORTED", 0),
])
def test_validate_rate_limit_preserves_supported_delay_or_stops(
        tmp_path, body, headers, code, delay):
    def handler(_request):
        return httpx.Response(
            429, headers=[("Content-Type", "application/json"), *headers],
            content=body,
        )
    result = validator(tmp_path, handler).validate()
    assert (result.status, result.code, result.retry_after) == ("REJECTED", code, delay)


@pytest.mark.parametrize("error,code", [
    (httpx.ReadTimeout, "NOTIFICATION_VALIDATION_TIMEOUT"),
    (httpx.WriteTimeout, "NOTIFICATION_VALIDATION_TIMEOUT"),
    (httpx.ReadError, "NOTIFICATION_VALIDATION_UNCERTAIN"),
    (httpx.RemoteProtocolError, "NOTIFICATION_VALIDATION_UNCERTAIN"),
])
def test_validate_transport_errors_are_sanitized(tmp_path, error, code):
    def handler(request):
        raise error("PRIVATE_TRANSPORT_DETAIL", request=request)
    result = validator(tmp_path, handler).validate()
    assert (result.status, result.code) == ("UNKNOWN", code)
    assert "PRIVATE_TRANSPORT_DETAIL" not in repr(result)
    assert TOKEN not in repr(result)


def test_validate_confirm_rejection_survives_cleanup_failure(tmp_path):
    class FailingCloseStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b""
        def close(self):
            raise RuntimeError("PRIVATE_CLEANUP")

    class Transport(httpx.BaseTransport):
        def __init__(self):
            self.requests = 0
        def handle_request(self, request):
            self.requests += 1
            return httpx.Response(401, stream=FailingCloseStream())
        def close(self):
            pass

    config = parse_config(config_data(tmp_path))
    transport = Transport()
    result = DiscordProvider(
        config, transport=transport,
        environ={"DISCORD_SYNTHETIC_TOKEN": TOKEN},
    ).validate()
    assert (result.status, result.code) == ("REJECTED", "NOTIFICATION_AUTH_REJECTED")
    assert transport.requests == 1
    assert "PRIVATE_CLEANUP" not in repr(result)


@pytest.mark.parametrize("secret", [None, "", "bad token"])
def test_missing_or_invalid_credential_makes_no_request(tmp_path, monkeypatch, secret):
    def forbidden(_request):
        raise AssertionError("Validation requested Discord without a valid credential")

    config = parse_config(config_data(tmp_path))
    if secret is not None:
        # Bypass constructor validation only to exercise DiscordProvider's own check.
        monkeypatch.setattr(
            "services.notifications.providers.discord.read_token",
            lambda *_args, **_kwargs: secret,
        )
    provider = DiscordProvider(
        config, transport=httpx.MockTransport(forbidden),
        environ={} if secret is None else None,
    )
    result = provider.validate()
    assert (result.status, result.code) == (
        "REJECTED", "NOTIFICATION_CREDENTIAL_UNAVAILABLE")
    assert not list(tmp_path.iterdir())


def test_validate_provider_dispatches_only_supported_readonly_surface(tmp_path):
    assert validate_provider(parse_config({"version": 1, "enabled": False})) is None
    ntfy = parse_config({
        "version": 1, "enabled": True, "provider": "ntfy", "profile_id": "fixture",
        "server_url": "https://notifications.example.test", "topic": "synthetic-topic",
        "state_path": str(tmp_path / "ntfy.db"),
    })
    with pytest.raises(NotificationError, match="^NOTIFICATION_READONLY_VALIDATION_UNSUPPORTED$"):
        validate_provider(ntfy)
    assert not list(tmp_path.iterdir())


def test_capabilities_declare_readonly_validation_and_exact_unsupported_surfaces():
    discord, = (item for item in capability_descriptors() if item["provider"] == "discord")
    assert "read_only_webhook_validation" in discord["guarantees"]
    assert {
        "channel_follower_webhooks", "message_readback",
        "message_edit_or_delete", "webhook_metadata_mutation",
    } <= set(discord["unsupported"])


def test_cli_validate_prints_sanitized_result_without_journal_or_database(
        tmp_path, monkeypatch, capsys):
    path = tmp_path / "discord.json"
    raw = config_data(tmp_path)
    path.write_text(json.dumps(raw), encoding="utf-8")
    state_path = Path(raw["state_path"])
    monkeypatch.delenv("MJOBS_DATABASE_URL", raising=False)
    monkeypatch.setattr(
        "cli.notifications.validate_provider",
        lambda config: ValidationResult(
            "VALIDATED", "NOTIFICATION_WEBHOOK_VALIDATED", 0),
    )
    assert main(["--config", str(path), "validate"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "provider": "discord", "result": "VALIDATED",
        "code": "NOTIFICATION_WEBHOOK_VALIDATED", "retry_after": 0,
    }
    assert not state_path.exists()


def test_cli_validate_rejection_exit_and_disabled_no_network(
        tmp_path, monkeypatch, capsys):
    path = tmp_path / "discord.json"
    raw = config_data(tmp_path)
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr(
        "cli.notifications.validate_provider",
        lambda config: ValidationResult(
            "REJECTED", "NOTIFICATION_RATE_LIMITED", 17),
    )
    assert main(["--config", str(path), "validate"]) == 1
    assert json.loads(capsys.readouterr().out) == {
        "provider": "discord", "result": "REJECTED",
        "code": "NOTIFICATION_RATE_LIMITED", "retry_after": 17,
    }
    disabled = tmp_path / "disabled.json"
    disabled.write_text(json.dumps({"version": 1, "enabled": False}), encoding="utf-8")
    monkeypatch.setattr(
        "cli.notifications.validate_provider",
        lambda config: (_ for _ in ()).throw(AssertionError("must not validate disabled config")),
    )
    assert main(["--config", str(disabled), "validate"]) == 0
    assert json.loads(capsys.readouterr().out)["result"] == "DISABLED"
    assert not list(tmp_path.glob("*.db*"))


def test_cli_validate_missing_credential_and_unsupported_provider_fail_closed(
        tmp_path, monkeypatch, capsys):
    raw = config_data(tmp_path)
    path = tmp_path / "discord.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.delenv("DISCORD_SYNTHETIC_TOKEN", raising=False)
    monkeypatch.delenv("MJOBS_DATABASE_URL", raising=False)
    assert main(["--config", str(path), "validate"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert (output["result"], output["code"]) == (
        "REJECTED", "NOTIFICATION_CREDENTIAL_UNAVAILABLE")
    assert not Path(raw["state_path"]).exists()

    ntfy = tmp_path / "ntfy.json"
    ntfy.write_text(json.dumps({
        "version": 1, "enabled": True, "provider": "ntfy", "profile_id": "fixture",
        "server_url": "https://notifications.example.test", "topic": "synthetic-topic",
        "state_path": str(tmp_path / "ntfy.db"),
    }), encoding="utf-8")
    assert main(["--config", str(ntfy), "validate"]) == 2
    output = json.loads(capsys.readouterr().out)
    assert (output["result"], output["code"]) == (
        "ERROR", "NOTIFICATION_READONLY_VALIDATION_UNSUPPORTED")
    assert not list(tmp_path.glob("*.db*"))
