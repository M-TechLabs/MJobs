"""Native Discord ACK through current factory and durable synthetic journal."""
import json
import sqlite3
import httpx
import pytest
from sqlalchemy import select
from packages.persistence import models as m
from services.notifications.configuration import parse_config
from services.notifications.contract import NotificationError
from services.notifications.journal import DeliveryJournal
from services.notifications.providers import create_provider
from services.notifications.runner import run_once
from tests.integration.test_notification_delivery import Clock, add_operation, make_store
from tests.unit.test_discord_provider import config_data, acknowledgement

TOKEN = "synthetic_webhook_token"


def _application_rows(store):
    """Snapshot the same four application tables protected by the original test."""
    with store.engine.connect() as connection:
        return {
            table.name: [
                dict(row)
                for row in connection.execute(
                    select(table).order_by(*table.primary_key.columns)
                ).mappings()
            ]
            for table in (m.operations, m.profiles, m.jobs, m.applications)
        }


def test_factory_run_once_ack_reopen_dedup_and_private_persistence(tmp_path):
    clock = Clock(); store = make_store(tmp_path); calls = []
    def receive(request):
        calls.append(request)
        body = acknowledgement(webhook_id="98765432109876543")
        body["content"] = json.loads(request.content)["content"]
        return httpx.Response(200, json=body)
    config = parse_config(config_data(tmp_path, webhook_id="98765432109876543"))
    journal = DeliveryJournal(config, clock=clock)
    provider = create_provider(config, transport=httpx.MockTransport(receive), environ={"DISCORD_SYNTHETIC_TOKEN": TOKEN})
    try:
        add_operation(store, clock, params={"private": "PRIVATE_DETAILS"})
        before = _application_rows(store)
        assert run_once(store, config, journal, provider)["outcome"] == "NOTIFICATION_SERVER_ACCEPTED"
        row = journal.status()["deliveries"][0]
        assert row["status"] == "DELIVERED" and row["message_id"] == "123456789012345678"
        status_output = json.dumps(journal.status(), sort_keys=True)
        for value in (TOKEN, config.webhook_id, "DISCORD_SYNTHETIC_TOKEN"):
            assert value not in status_output
        assert _application_rows(store) == before, "Notification delivery changed application state"
        clock.advance(); reopened = DeliveryJournal(config, clock=clock)
        assert run_once(store, config, reopened, provider)["attempted"] == 0
        assert len(calls) == 1
        with sqlite3.connect(config.state_path) as db:
            persisted = "\n".join(db.iterdump())
        for value in (TOKEN, config.webhook_id, "DISCORD_SYNTHETIC_TOKEN", "PRIVATE_DETAILS", "discord.com"):
            assert value not in persisted
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("failure", ["204", "malformed", "read-timeout"])
def test_unknown_delivery_never_replays_after_restart_or_explicit_retry(tmp_path, failure):
    clock = Clock(); store = make_store(tmp_path); calls = []
    def receive(request):
        calls.append(request)
        if failure == "read-timeout":
            raise httpx.ReadTimeout("PRIVATE_DETAIL")
        return httpx.Response(204) if failure == "204" else httpx.Response(200, json={"id": TOKEN})
    config = parse_config(config_data(tmp_path)); journal = DeliveryJournal(config, clock=clock)
    provider = create_provider(config, transport=httpx.MockTransport(receive), environ={"DISCORD_SYNTHETIC_TOKEN": TOKEN})
    try:
        add_operation(store, clock)
        assert run_once(store, config, journal, provider)["attempted"] == 1
        row = journal.status()["deliveries"][0]
        assert row["status"] == "UNKNOWN" and row["message_id"] is None
        clock.advance(100); reopened = DeliveryJournal(config, clock=clock)
        assert run_once(store, config, reopened, provider)["attempted"] == 0
        with pytest.raises(NotificationError, match="NOTIFICATION_RETRY_UNSAFE"):
            reopened.retry(row["event_key"])
        assert len(calls) == 1
    finally:
        store.engine.dispose()


def test_secret_rotation_keeps_binding_destination_and_profile_changes_do_not(tmp_path):
    config = parse_config(config_data(tmp_path)); DeliveryJournal(config)
    rotated = parse_config(config_data(tmp_path, token_env="ROTATED_SYNTHETIC_TOKEN"))
    assert config.binding == rotated.binding
    assert DeliveryJournal(rotated).status()["counts"] == {}
    for changes in ({"webhook_id": "22345678901234567"}, {"profile_id": "other"}):
        changed = parse_config(config_data(tmp_path, **changes))
        with pytest.raises(NotificationError, match="NOTIFICATION_STATE_BINDING_MISMATCH"):
            DeliveryJournal(changed)


def test_disabled_config_neither_constructs_provider_nor_opens_store_or_journal():
    config = parse_config({"version": 1, "enabled": False, "provider": "discord"})
    assert create_provider(config) is None
    assert run_once(None, config, None, None) == {"enabled": False, "queued": 0, "attempted": 0}
