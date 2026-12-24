"""Historical lazy dispatch and injection guards using the current provider schema."""
import builtins
from dataclasses import asdict
import importlib
import json
from pathlib import Path

import httpx
import pytest

from cli import notifications as cli
from services.notifications.configuration import NotificationConfig, parse_config
from services.notifications.contract import NotificationError
from services.notifications.providers import capability_descriptors, create_provider


PROVIDERS = ("ntfy", "discord", "slack", "email")


def forbidden(*_args, **_kwargs):
    raise AssertionError("Unexpected credential, client, or state side effect")


def guard_imports(monkeypatch, allowed=None):
    original = builtins.__import__
    names = {"services.notifications.providers." + name for name in PROVIDERS}
    def guarded(name, *args, **kwargs):
        if name in names and name != allowed:
            raise AssertionError("Unselected provider imported")
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", guarded)


def config_data(tmp_path, provider, **changes):
    value = {"version": 1, "enabled": True, "provider": provider, "profile_id": "fixture",
             "state_path": str(tmp_path / (provider + ".sqlite3"))}
    if provider == "ntfy":
        value.update(server_url="https://notifications.example.test", topic="synthetic-topic")
    elif provider == "discord":
        value.update(webhook_id="123456789012345678", token_env="DISCORD_SYNTHETIC_TOKEN")
    elif provider == "slack":
        value.update(slack_team_id="T0123456789", slack_service_id="B0123456789",
                     token_env="SLACK_SYNTHETIC_TOKEN")
    else:
        value.update(smtp_host="SMTP.Example.Test", smtp_sender="notify@example.test",
                     smtp_recipient="owner@example.test", smtp_username="synthetic-user",
                     smtp_password_env="SMTP_SYNTHETIC_PASSWORD")
    value.update(changes)
    return value


@pytest.mark.parametrize("provider", (*PROVIDERS, "unknown"))
def test_disabled_factory_imports_no_provider_and_creates_no_state(tmp_path, monkeypatch, provider):
    guard_imports(monkeypatch)
    config = NotificationConfig(enabled=False, provider=provider,
                                state_path=str(tmp_path / "unused.sqlite3"))
    assert create_provider(config, transport=object(), smtp_factory=forbidden, environ={}) is None
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("provider,class_name", [
    ("ntfy", "NtfyProvider"), ("discord", "DiscordProvider"),
    ("slack", "SlackProvider"), ("email", "EmailProvider"),
])
def test_selected_factory_preserves_current_injections_without_opening_credentials(
        tmp_path, monkeypatch, provider, class_name):
    module_name = "services.notifications.providers." + provider
    module = importlib.import_module(module_name)
    expected = getattr(module, class_name)
    secret = tmp_path / "unopened.secret"
    changes = ({"smtp_password_env": "", "smtp_password_file": str(secret)}
               if provider == "email" else {"token_env": "", "token_file": str(secret)})
    config = parse_config(config_data(tmp_path, provider, **changes))
    environment = {}
    guard_imports(monkeypatch, module_name)
    original_open = Path.open
    def guarded_open(path, *args, **kwargs):
        if path == secret:
            forbidden()
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", guarded_open)
    if provider == "email":
        cancellation = object()
        instance = create_provider(config, smtp_factory=forbidden,
                                   environ=environment, cancellation_event=cancellation)
        assert instance.smtp_factory is forbidden
        assert instance.cancellation_event is cancellation
        assert instance.config.smtp_host == "smtp.example.test"
    else:
        transport = httpx.MockTransport(forbidden)
        instance = create_provider(config, transport=transport, environ=environment)
        assert instance.transport is transport
    assert type(instance) is expected
    assert instance.config is config and instance.environ is environment
    assert not secret.exists() and not Path(config.state_path).exists()


@pytest.mark.parametrize("transport", [object(), httpx.MockTransport(forbidden), False])
def test_email_never_silently_discards_http_transport_injection(tmp_path, monkeypatch, transport):
    guard_imports(monkeypatch)
    config = parse_config(config_data(tmp_path, "email"))
    with pytest.raises(NotificationError, match="^NOTIFICATION_TRANSPORT_UNSUPPORTED$"):
        create_provider(config, transport=transport, smtp_factory=forbidden, environ={})
    assert not list(tmp_path.iterdir())


def test_unknown_enabled_provider_imports_nothing(monkeypatch):
    guard_imports(monkeypatch)
    with pytest.raises(NotificationError, match="^NOTIFICATION_PROVIDER_UNSUPPORTED$"):
        create_provider(NotificationConfig(enabled=True, provider="unknown"))


def test_capabilities_use_actual_classes_without_constructing_or_reading_credentials(
        monkeypatch, capsys):
    modules = [importlib.import_module("services.notifications.providers." + name)
               for name in PROVIDERS]
    classes = [getattr(module, name) for module, name in zip(
        modules, ("NtfyProvider", "DiscordProvider", "SlackProvider", "EmailProvider"))]
    expected = tuple(asdict(cls.capabilities()) for cls in classes)
    for cls in classes:
        monkeypatch.setattr(cls, "__init__", forbidden)
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(httpx, "Client", forbidden)
    assert capability_descriptors() == expected
    assert {value["provider"] for value in expected} == set(PROVIDERS)
    assert len(expected) == len({value["provider"] for value in expected})
    assert cli.main(["capabilities"]) == 0
    assert json.loads(capsys.readouterr().out) == json.loads(json.dumps({"providers": expected}))


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("command", [
    ["run", "--once"], ["status"], ["health"], ["retry", "a" * 64], ["validate"],
])
def test_disabled_cli_never_imports_providers_or_creates_journal(
        tmp_path, monkeypatch, capsys, provider, command):
    data = config_data(tmp_path, provider, enabled=False)
    path = tmp_path / "disabled.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    guard_imports(monkeypatch)
    monkeypatch.setattr(cli, "create_provider", forbidden)
    monkeypatch.setattr(cli, "DeliveryJournal", forbidden)
    monkeypatch.setattr(cli, "validate_provider", forbidden)
    assert cli.main(["--config", str(path), *command]) == 0
    assert json.loads(capsys.readouterr().out) == {"enabled": False, "result": "DISABLED"}
    assert not Path(data["state_path"]).exists()
