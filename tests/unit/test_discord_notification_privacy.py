"""Discord N03 disabled-by-default, secret handling and non-export contracts."""
import json
import logging
from pathlib import Path

import httpx
import pytest

from cli.notifications import main
from services.notifications.configuration import NotificationConfig, parse_config
from services.notifications.contract import DeliveryResult, NotificationError
from services.notifications.journal import DeliveryJournal
from services.notifications.providers import create_provider, validate_provider
from services.notifications.providers import discord as discord_provider
from services.notifications.providers.discord import DiscordProvider
from tests.unit.test_discord_provider import config_data, event


TOKEN = "synthetic_discord_privacy_secret"
PRIVATE = "SYNTHETIC_PRIVATE_DISCORD_METADATA"


def forbidden(*_args, **_kwargs):
    raise AssertionError("Disabled or invalid Discord configuration touched credentials or network")


@pytest.mark.parametrize("webhook_id", [
    "", "0", "1", "9999999999999999", "00000000000000000",
    "18446744073709551616", "9" * 21, "../channels/123/messages",
    "12345678901234567/token", "12345678901234567?", " 12345678901234567",
    "12345678901234567\n", "١٢٣٤٥٦٧٨٩٠١٢٣٤٥٦٧", 12345678901234567, True, None,
])
def test_direct_provider_rejects_noncanonical_webhook_id_before_secret_or_route(
        tmp_path, monkeypatch, webhook_id):
    monkeypatch.setattr(discord_provider, "read_token", forbidden)
    monkeypatch.setattr(discord_provider.httpx, "Client", forbidden)
    monkeypatch.setattr(discord_provider, "SourceTransport", forbidden)
    config = NotificationConfig(
        enabled=True, provider="discord", profile_id="fixture",
        webhook_id=webhook_id, token_env="DISCORD_SYNTHETIC_TOKEN",
        state_path=str(tmp_path / "never-created.db"),
    )
    for build in (
        lambda: DiscordProvider(config, environ={"DISCORD_SYNTHETIC_TOKEN": TOKEN}),
        lambda: create_provider(config, transport=object(), environ={"DISCORD_SYNTHETIC_TOKEN": TOKEN}),
        lambda: validate_provider(config, transport=object(), environ={"DISCORD_SYNTHETIC_TOKEN": TOKEN}),
    ):
        with pytest.raises(NotificationError, match=r"^NOTIFICATION_CONFIG_INVALID$"):
            build()
    assert not list(tmp_path.iterdir())


def test_default_and_disabled_configuration_never_reads_discord_secret_or_state(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(discord_provider, "read_token", forbidden)
    default = NotificationConfig()
    assert default.enabled is False and create_provider(default) is None
    assert validate_provider(default) is None
    disabled = parse_config({
        **config_data(tmp_path),
        "enabled": False,
        "webhook_id": "../not-used",
        "token_env": "DISCORD_SYNTHETIC_TOKEN",
    })
    assert disabled.enabled is False
    assert create_provider(disabled, environ={"DISCORD_SYNTHETIC_TOKEN": TOKEN}) is None
    assert validate_provider(disabled, environ={"DISCORD_SYNTHETIC_TOKEN": TOKEN}) is None
    assert not list(tmp_path.iterdir())


def test_discord_config_repr_omits_destination_credential_references_and_paths(tmp_path):
    environment = {"DISCORD_SYNTHETIC_TOKEN": TOKEN}
    config = parse_config(config_data(tmp_path, request_timeout=3))
    token_file = tmp_path / "private-discord-token"
    file_config = parse_config(config_data(
        tmp_path, token_env="", token_file=str(token_file),
    ))
    rendered = repr(config) + str(config) + repr(file_config) + str(file_config)
    for value in (
        TOKEN, config.webhook_id, "DISCORD_SYNTHETIC_TOKEN", str(token_file),
        config.state_path, "discord.com",
    ):
        assert value not in rendered
    assert "provider='discord'" in rendered
    assert "fixture" in rendered
    assert config.webhook_id == "12345678901234567"
    assert file_config.token_file == str(token_file)
    assert "DISCORD_SYNTHETIC_TOKEN" in environment


def test_cli_status_and_capabilities_never_export_webhook_secret_or_destination(
        tmp_path, monkeypatch, capsys):
    raw = config_data(tmp_path, webhook_id="98765432109876543")
    path = tmp_path / "discord-private-config.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    config = parse_config(raw)
    journal = DeliveryJournal(config)
    queued = event()
    assert journal.enqueue_page([queued], expected_cursor="", next_cursor="") == 1
    claimed = journal.claim_next()
    assert claimed is not None
    stored_event, token = claimed
    journal.finish(stored_event.event_key, token, DeliveryResult(
        "DELIVERED", "NOTIFICATION_SERVER_ACCEPTED", "234567890123456789"))

    assert main(["--config", str(path), "status"]) == 0
    status_text = capsys.readouterr().out
    status = json.loads(status_text)
    assert status["provider"] == "discord"
    assert status["deliveries"][0]["message_id"] == "234567890123456789"
    for value in (
        TOKEN, config.webhook_id, "DISCORD_SYNTHETIC_TOKEN", config.state_path,
        "/api/webhooks/", "discord.com",
    ):
        assert value not in status_text
    assert main(["capabilities"]) == 0
    capabilities_text = capsys.readouterr().out
    for value in (TOKEN, config.webhook_id, "DISCORD_SYNTHETIC_TOKEN", config.state_path):
        assert value not in capabilities_text


def test_real_cli_validate_uses_mock_wire_and_exports_no_secret_or_metadata(
        tmp_path, monkeypatch, capsys, caplog):
    raw = config_data(tmp_path)
    path = tmp_path / "discord-private-config.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.delenv("MJOBS_DATABASE_URL", raising=False)
    monkeypatch.setenv("DISCORD_SYNTHETIC_TOKEN", TOKEN)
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
        return httpx.Response(200, json={
            "id": "12345678901234567", "type": 1, "name": PRIVATE,
            "channel_id": "98765432109876543",
        })

    monkeypatch.setattr(
        discord_provider, "SourceTransport",
        lambda _deadline: httpx.MockTransport(handler),
    )
    with caplog.at_level(logging.DEBUG):
        assert main(["--config", str(path), "validate"]) == 0
    output = capsys.readouterr().out
    assert json.loads(output) == {
        "provider": "discord", "result": "VALIDATED",
        "code": "NOTIFICATION_WEBHOOK_VALIDATED", "retry_after": 0,
    }
    assert len(requests) == 1
    assert not Path(raw["state_path"]).exists()
    for value in (TOKEN, PRIVATE, raw["webhook_id"], "DISCORD_SYNTHETIC_TOKEN", "/api/webhooks/"):
        assert value not in output + caplog.text
