"""Owned HTTP wire proof for Discord read-only webhook metadata; no external request."""
import json
import logging
from pathlib import Path

from services.notifications.configuration import parse_config
from services.notifications.providers.discord import DiscordProvider, _Deadline
from tests.integration.test_slack_notification_live import HTTPPeer, LoopbackTransport
from tests.unit.test_discord_provider import config_data


TOKEN = "synthetic_readonly_token"
PRIVATE = "SYNTHETIC_PRIVATE_WEBHOOK_METADATA"


def test_actual_owned_wire_get_webhook_metadata_no_proxy_no_private_logs(
        tmp_path, monkeypatch, caplog):
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(key, "http://127.0.0.1:1")
    body = json.dumps({
        "id": "12345678901234567", "type": 1, "name": PRIVATE,
        "channel_id": "98765432109876543",
    }).encode("utf-8")
    config = parse_config(config_data(tmp_path, request_timeout=2))
    with HTTPPeer(method="GET", body=body, headers=[
            ("Content-Type", "application/json"), ("X-Private-Value", TOKEN)]) as peer, \
            LoopbackTransport(peer.port, "discord.com", _Deadline, method="GET") as transport:
        with caplog.at_level(logging.DEBUG):
            result = DiscordProvider(
                config, transport=transport,
                environ={"DISCORD_SYNTHETIC_TOKEN": TOKEN},
            ).validate()
        assert (result.status, result.code, result.retry_after) == (
            "VALIDATED", "NOTIFICATION_WEBHOOK_VALIDATED", 0)
        assert peer.connections == len(peer.requests) == transport.requests == 1
        request = peer.requests[0]
        assert request["target"] == (
            "/api/webhooks/12345678901234567/" + TOKEN).encode("ascii")
        assert request["body"] == b""
        assert request["headers"][b"accept-encoding"] == b"identity"
        assert b"authorization" not in request["headers"] and b"cookie" not in request["headers"]
        assert TOKEN not in caplog.text + repr(result)
        assert PRIVATE not in caplog.text + repr(result)
        assert not Path(config.state_path).exists()
    assert transport.closed and not peer.thread.is_alive() and peer.server.fileno() == -1


def test_actual_owned_wire_auth_rejection_is_sanitized_and_closes(tmp_path, caplog):
    with HTTPPeer(method="GET", status=401, body=b"PRIVATE_BODY",
                  headers=[("Content-Type", "application/json")]) as peer, \
            LoopbackTransport(peer.port, "discord.com", _Deadline, method="GET") as transport:
        with caplog.at_level(logging.DEBUG):
            result = DiscordProvider(
                parse_config(config_data(tmp_path, request_timeout=2)),
                transport=transport,
                environ={"DISCORD_SYNTHETIC_TOKEN": TOKEN},
            ).validate()
        assert (result.status, result.code) == (
            "REJECTED", "NOTIFICATION_AUTH_REJECTED")
        assert len(peer.requests) == 1
        assert "PRIVATE_BODY" not in repr(result) + caplog.text
        assert TOKEN not in repr(result) + caplog.text
    assert transport.closed and not peer.thread.is_alive()
