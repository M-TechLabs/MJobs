"""Synthetic regressions for private notification identity and replay boundaries.

These tests use only in-memory transports, synthetic files and fixture journals.
An acknowledgement proves provider acceptance, never device or inbox delivery.
"""
from dataclasses import replace
import json
import os
import smtplib
import threading
from types import SimpleNamespace

import httpx
import pytest

from services.notifications import configuration
from services.notifications.configuration import parse_config, read_token
from services.notifications.contract import DeliveryResult, NotificationError
from services.notifications.events import event_from_row
from services.notifications.journal import DeliveryJournal
from services.notifications.providers import capability_descriptors, create_provider
from services.notifications.providers import email as email_module


def config_data(tmp_path, provider, **changes):
    raw = {
        "version": 1, "enabled": True, "provider": provider, "profile_id": "fixture",
        "state_path": str(tmp_path / (provider + ".sqlite3")),
    }
    if provider == "email":
        raw.update(smtp_host="smtp.example.test", smtp_sender="notify@example.test",
                   smtp_recipient="owner@example.test", smtp_username="fixture-user",
                   smtp_password_env="SYNTHETIC_PASSWORD")
    else:
        raw["token_env"] = "SYNTHETIC_TOKEN"
        if provider == "discord":
            raw["webhook_id"] = "12345678901234567"
        elif provider == "slack":
            raw.update(slack_team_id="T0123456789", slack_service_id="B0123456789")
        else:
            raw.update(server_url="https://ntfy.example.test", topic="fixture")
    return {**raw, **changes}


def event(identifier="fixture-operation"):
    return event_from_row({
        "id": identifier, "kind": "APPLICATION_DRY_RUN", "state": "COMPLETED",
        "updated_at": "2026-11-13T01:00:00+00:00", "attempt_count": 1,
    })


def sender(tmp_path, provider, response):
    config = parse_config(config_data(tmp_path, provider))
    return create_provider(config, transport=httpx.MockTransport(lambda _request: response()),
                           environ={"SYNTHETIC_TOKEN": "synthetic_token"})


def discord_ack(**changes):
    return {
        "id": "12345678901234568", "webhook_id": "12345678901234567",
        "content": event().message, "tts": False, "mention_everyone": False,
        "mentions": [], "mention_roles": [], "attachments": [], "embeds": [],
        **changes,
    }


@pytest.mark.parametrize("provider", ["discord", "slack", "email"])
@pytest.mark.parametrize("kind", ["control", "unc", "mixed-backslash-slash", "mixed-slash-backslash",
                                  "device", "mixed-device-backslash-slash", "mixed-device-slash-backslash",
                                  "drive-relative", "drive-missing", "alternate-stream", "reserved"])
def test_credential_selectors_reject_unsupported_paths_without_opening(tmp_path, monkeypatch,
                                                                    provider, kind):
    values = {
        "control": str(tmp_path / "private") + "\x01secret",
        "unc": "//fixture-server/private/secret",
        "mixed-backslash-slash": chr(92) + "/fixture-server/private/secret",
        "mixed-slash-backslash": "/" + chr(92) + "fixture-server/private/secret",
        "device": r"\\?\C:\private\secret",
        "mixed-device-backslash-slash": chr(92) + "/?/C:/private/secret",
        "mixed-device-slash-backslash": "/" + chr(92) + "./C:/private/secret",
        "drive-relative": "C:secret",
        "drive-missing": chr(92) + "private" + chr(92) + "secret",
        "alternate-stream": r"C:\private\secret:stream",
        "reserved": r"C:\private\CON",
    }
    raw = config_data(tmp_path, provider)
    prefix = "smtp_password" if provider == "email" else "token"
    raw.pop(prefix + "_env")
    raw[prefix + "_file"] = values[kind]
    calls = []
    monkeypatch.setattr(configuration.os, "open", lambda *_a, **_kw: calls.append(True))
    with pytest.raises(NotificationError, match="NOTIFICATION_CONFIG_INVALID"):
        parse_config(raw)
    assert calls == []


@pytest.mark.parametrize("provider", ["discord", "slack", "email"])
def test_local_absolute_credential_selector_remains_pure_and_supported(tmp_path, monkeypatch, provider):
    raw = config_data(tmp_path, provider)
    prefix = "smtp_password" if provider == "email" else "token"
    raw.pop(prefix + "_env")
    selected = str(tmp_path / "private" / "synthetic-credential")
    raw[prefix + "_file"] = selected
    calls = []
    monkeypatch.setattr(configuration.os, "open", lambda *_a, **_kw: calls.append(True))
    config = parse_config(raw)
    assert getattr(config, prefix + "_file") == selected
    assert calls == []


@pytest.mark.parametrize("value", ["00000000000000000", "01234567890123456", "18446744073709551616"])
def test_discord_configuration_requires_canonical_nonzero_uint64(tmp_path, value):
    with pytest.raises(NotificationError, match="NOTIFICATION_CONFIG_INVALID"):
        parse_config(config_data(tmp_path, "discord", webhook_id=value))


@pytest.mark.parametrize("value", ["12345678901234567", "18446744073709551615"])
def test_discord_canonical_identity_boundaries_remain_valid(tmp_path, value):
    assert parse_config(config_data(tmp_path, "discord", webhook_id=value)).webhook_id == value


def private_file(path, data=b"synthetic_token\n"):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, data)
    finally:
        os.close(descriptor)
    return path


def test_slack_private_file_accepts_regular_file_and_rejects_hardlink(tmp_path):
    path = private_file(tmp_path / "credential")
    config = parse_config(config_data(tmp_path, "slack", token_env="", token_file=str(path)))
    assert read_token(config) == "synthetic_token"
    os.link(path, tmp_path / "second-name")
    with pytest.raises(NotificationError, match="NOTIFICATION_CREDENTIAL_UNAVAILABLE"):
        read_token(config)


def test_slack_private_file_rejects_identity_change_between_stat_and_open(tmp_path, monkeypatch):
    path = private_file(tmp_path / "credential")
    replacement = private_file(tmp_path / "replacement", b"other_synthetic_token")
    config = parse_config(config_data(tmp_path, "slack", token_env="", token_file=str(path)))
    real_open = os.open
    monkeypatch.setattr(configuration.os, "open", lambda _name, flags: real_open(replacement, flags))
    with pytest.raises(NotificationError, match="NOTIFICATION_CREDENTIAL_UNAVAILABLE"):
        read_token(config)


def test_slack_private_file_rejects_changes_during_read(tmp_path, monkeypatch):
    path = private_file(tmp_path / "credential")
    config = parse_config(config_data(tmp_path, "slack", token_env="", token_file=str(path)))
    real_read = os.read

    def changed_read(descriptor, size):
        data = real_read(descriptor, size)
        with path.open("ab") as output:
            output.write(b"changed")
        return data

    monkeypatch.setattr(configuration.os, "read", changed_read)
    with pytest.raises(NotificationError, match="NOTIFICATION_CREDENTIAL_UNAVAILABLE"):
        read_token(config)


def stat_with_ctime(info, value):
    fields = ("st_dev", "st_ino", "st_size", "st_mode", "st_nlink", "st_mtime_ns", "st_uid")
    return SimpleNamespace(**{name: getattr(info, name, None) for name in fields},
                           st_file_attributes=getattr(info, "st_file_attributes", 0),
                           st_ctime_ns=value)


def test_private_file_cross_api_clock_comparison_matches_platform_semantics(tmp_path, monkeypatch):
    path = private_file(tmp_path / "credential")
    config = parse_config(config_data(tmp_path, "slack", token_env="", token_file=str(path)))
    before = os.lstat(path)
    monkeypatch.setattr(configuration.os, "lstat", lambda _name: stat_with_ctime(before, 1))
    if os.name == "nt":
        # Windows path and handle APIs can report birth versus change time as
        # ctime. Identity/size/mtime still agree; handle snapshots stay stable.
        assert read_token(config) == "synthetic_token"
    else:
        with pytest.raises(NotificationError, match="NOTIFICATION_CREDENTIAL_UNAVAILABLE"):
            read_token(config)


def test_private_file_rejects_same_handle_ctime_change_even_when_content_is_unchanged(tmp_path, monkeypatch):
    path = private_file(tmp_path / "credential")
    config = parse_config(config_data(tmp_path, "slack", token_env="", token_file=str(path)))
    before = os.lstat(path)
    real_fstat = os.fstat
    calls = []

    def fstat_with_change(descriptor):
        calls.append(True)
        return stat_with_ctime(real_fstat(descriptor), before.st_ctime_ns + len(calls) - 1)

    monkeypatch.setattr(configuration.os, "fstat", fstat_with_change)
    with pytest.raises(NotificationError, match="NOTIFICATION_CREDENTIAL_UNAVAILABLE"):
        read_token(config)
    assert len(calls) == (3 if os.name == "nt" else 2)


@pytest.mark.parametrize("explicit_factory", [False, True])
def test_email_registry_rejects_incompatible_transport_without_selecting_a_default(
        tmp_path, monkeypatch, explicit_factory):
    calls = []

    def forbidden(*_args, **_kwargs):
        calls.append(True)
        raise AssertionError("no default SMTP construction")

    monkeypatch.setattr(email_module, "_DeadlineSMTP_SSL", forbidden)
    config = parse_config(config_data(tmp_path, "email"))
    with pytest.raises(NotificationError, match="NOTIFICATION_TRANSPORT_UNSUPPORTED"):
        create_provider(config, transport=object(),
                        smtp_factory=forbidden if explicit_factory else None)
    assert calls == []


def test_email_falsey_factory_is_preserved_and_cancellation_is_forwarded(tmp_path, monkeypatch):
    class FalseyFactory:
        def __bool__(self):
            return False

        def __call__(self, *_args, **_kwargs):
            raise AssertionError("constructing a provider must not send")

    factory = FalseyFactory()
    cancellation = threading.Event()
    config = parse_config(config_data(tmp_path, "email"))
    provider = create_provider(config, smtp_factory=factory, cancellation_event=cancellation)
    assert provider.smtp_factory is factory
    assert provider.cancellation_event is cancellation
    assert create_provider(replace(config, enabled=False), transport=object()) is None
    assert {value["provider"] for value in capability_descriptors()} == {"ntfy", "discord", "slack", "email"}


@pytest.mark.parametrize("change", [
    {"webhook_id": "12345678901234569"}, {"content": "different generic content"},
    {"tts": True}, {"mention_everyone": True}, {"mentions": [{"id": "fixture"}]},
    {"mention_roles": ["fixture"]}, {"attachments": [{"id": "fixture"}]},
    {"embeds": [{}]}, {"components": [{}]}, {"mention_channels": [{}]},
    {"id": "00000000000000000"}, {"id": "18446744073709551616"},
])
def test_discord_acknowledgement_must_match_safe_message_identity(tmp_path, change):
    result = sender(tmp_path, "discord", lambda: httpx.Response(200, json=discord_ack(**change))).send(event())
    assert result == DeliveryResult("UNKNOWN", "NOTIFICATION_ACK_INVALID")


@pytest.mark.parametrize("response", [
    lambda: httpx.Response(200, json={"id": "12345678901234568"}),
    lambda: httpx.Response(204),
    lambda: httpx.Response(200, content=(json.dumps(discord_ack())[:-1]
                                        + ', "id": "12345678901234568"}').encode(),
                          headers={"Content-Type": "application/json"}),
    lambda: httpx.Response(200, content=(json.dumps(discord_ack())[:-1] + ', "extra": NaN}').encode(),
                          headers={"Content-Type": "application/json"}),
])
def test_discord_partial_duplicate_or_nonfinite_acknowledgement_is_unknown(tmp_path, response):
    result = sender(tmp_path, "discord", response).send(event())
    assert result.status == "UNKNOWN"


def test_discord_matching_acknowledgement_preserves_message_id(tmp_path):
    result = sender(tmp_path, "discord", lambda: httpx.Response(200, json=discord_ack())).send(event())
    assert result.status == "DELIVERED"
    assert result.message_id == discord_ack()["id"]


@pytest.mark.parametrize("headers,body,expected", [
    ({"Retry-After": "120"}, {}, 120),
    ({}, {"retry_after": 900.25}, 901),
    ({"Retry-After": "1", "X-RateLimit-Reset-After": "120.5"}, {"retry_after": 240.25}, 241),
    ({"Retry-After": "1.1"}, {}, 2),
    ({}, {}, 60),
])
def test_discord_cooldown_uses_all_supported_hints_and_rounds_up(tmp_path, headers, body, expected):
    result = sender(tmp_path, "discord", lambda: httpx.Response(429, headers=headers, json=body)).send(event())
    assert result == DeliveryResult("REJECTED", "NOTIFICATION_RATE_LIMITED", retry_after=expected)


@pytest.mark.parametrize("headers,body", [
    ({"Retry-After": "invalid"}, {}),
    ([("Retry-After", "1"), ("Retry-After", "120")], {}),
    ({"X-RateLimit-Reset-After": "-1"}, {}),
    ({}, {"retry_after": True}),
    ({}, {"retry_after": -1}),
    ({}, {"retry_after": 31_536_001}),
])
def test_discord_unsupported_cooldown_hints_fail_closed(tmp_path, headers, body):
    result = sender(tmp_path, "discord", lambda: httpx.Response(429, headers=headers, json=body)).send(event())
    assert result == DeliveryResult("REJECTED", "NOTIFICATION_RATE_LIMIT_UNSUPPORTED")


@pytest.mark.parametrize("headers", [
    {}, {"Retry-After": "bad"}, {"Retry-After": "1.5"}, {"Retry-After": "31536001"},
    [("Retry-After", "1"), ("Retry-After", "120")],
])
def test_slack_unsupported_cooldown_hints_fail_closed(tmp_path, headers):
    result = sender(tmp_path, "slack", lambda: httpx.Response(429, headers=headers)).send(event())
    assert result == DeliveryResult("REJECTED", "NOTIFICATION_RATE_LIMIT_UNSUPPORTED")


def test_slack_supported_retry_after_and_exact_ack_remain_valid(tmp_path):
    limited = sender(tmp_path, "slack", lambda: httpx.Response(429, headers={"Retry-After": "120"})).send(event())
    assert limited == DeliveryResult("REJECTED", "NOTIFICATION_RATE_LIMITED", retry_after=120)
    assert sender(tmp_path, "slack", lambda: httpx.Response(200, text="ok")).send(event()).status == "DELIVERED"


@pytest.mark.parametrize("body", [b" ok", b"ok\n", b"\tok\r\n"])
def test_slack_acknowledgement_does_not_trim_unconfirmed_framing(tmp_path, body):
    result = sender(tmp_path, "slack", lambda: httpx.Response(
        200, content=body, headers={"Content-Type": "text/plain"})).send(event())
    assert result == DeliveryResult("UNKNOWN", "NOTIFICATION_ACK_INVALID")


def journal_with_two_events(tmp_path, provider, clock):
    config = parse_config(config_data(tmp_path, provider))
    journal = DeliveryJournal(config, clock=clock)
    _, cursor = journal.scan_position()
    values = [event(), event("fixture-second-operation")]
    journal.enqueue_page(values, expected_cursor=cursor, next_cursor="fixture-cursor")
    return journal


def test_discord_longer_hint_reaches_durable_journal_and_blocks_later_event(tmp_path):
    result = sender(tmp_path, "discord", lambda: httpx.Response(429, headers={"Retry-After": "1"},
                                                                json={"retry_after": 240.25})).send(event())
    clock = [1_800_000_000.0]
    journal = journal_with_two_events(tmp_path, "discord", lambda: clock[0])
    first, token = journal.claim_next()
    journal.finish(first.event_key, token, result)
    clock[0] += 2
    assert journal.claim_next() is None
    clock[0] += 240
    assert journal.claim_next() is not None


@pytest.mark.parametrize("provider", ["discord", "slack"])
def test_unsupported_hint_stops_later_events_after_journal_reopen(tmp_path, provider):
    response = (lambda: httpx.Response(429, headers={"Retry-After": "bad"}, json={}))
    result = sender(tmp_path, provider, response).send(event())
    clock = [1_800_000_000.0]
    journal = journal_with_two_events(tmp_path, provider, lambda: clock[0])
    first, token = journal.claim_next()
    journal.finish(first.event_key, token, result)
    clock[0] += 86_400
    reopened = DeliveryJournal(parse_config(config_data(tmp_path, provider)), clock=lambda: clock[0])
    assert reopened.claim_next() is None
    with pytest.raises(NotificationError):
        reopened.retry(first.event_key)


@pytest.mark.parametrize("provider", ["discord", "slack"])
def test_post_response_connect_error_stays_unknown_and_cannot_be_retried(tmp_path, provider):
    class UncertainStream(httpx.SyncByteStream):
        def __iter__(self):
            raise httpx.ConnectError("synthetic private transport detail")
            yield b""

    media = "application/json" if provider == "discord" else "text/plain"
    result = sender(tmp_path, provider, lambda: httpx.Response(
        200, headers={"Content-Type": media}, stream=UncertainStream())).send(event())
    assert result == DeliveryResult("UNKNOWN", "NOTIFICATION_TRANSPORT_UNCERTAIN")
    journal = journal_with_two_events(tmp_path, provider, lambda: 1_800_000_000.0)
    first, token = journal.claim_next()
    journal.finish(first.event_key, token, result)
    with pytest.raises(NotificationError, match="NOTIFICATION_RETRY_UNSAFE"):
        journal.retry(first.event_key)


@pytest.mark.parametrize("provider", ["discord", "slack"])
def test_injected_connect_exception_does_not_prove_no_send(tmp_path, provider):
    def failed():
        raise httpx.ConnectError("synthetic injected failure")

    assert sender(tmp_path, provider, failed).send(event()) == DeliveryResult(
        "UNKNOWN", "NOTIFICATION_TRANSPORT_UNCERTAIN")


@pytest.mark.parametrize("provider", ["discord", "slack"])
def test_owned_default_connect_failure_remains_safe_rejection(tmp_path, provider, monkeypatch):
    class FailedConnection(httpx.BaseTransport):
        def handle_request(self, _request):
            raise httpx.ConnectError("synthetic default connect failure")

    module = __import__("services.notifications.providers." + provider, fromlist=["SourceTransport"])
    monkeypatch.setattr(module, "SourceTransport", lambda _deadline: FailedConnection())
    config = parse_config(config_data(tmp_path, provider))
    result = create_provider(config, environ={"SYNTHETIC_TOKEN": "synthetic_token"}).send(event())
    assert result == DeliveryResult("REJECTED", "NOTIFICATION_NOT_CONNECTED")


@pytest.mark.parametrize("provider", ["discord", "slack"])
def test_cleanup_failure_does_not_erase_a_confirmed_cooldown(tmp_path, provider):
    class CleanupFailureTransport(httpx.BaseTransport):
        calls = 0

        def handle_request(self, _request):
            self.calls += 1
            return httpx.Response(429, headers={"Retry-After": "241"}, json={"retry_after": 241})

        def close(self):
            raise httpx.ConnectError("synthetic cleanup failure after confirmed rejection")

    transport = CleanupFailureTransport()
    config = parse_config(config_data(tmp_path, provider))
    result = create_provider(config, transport=transport,
                             environ={"SYNTHETIC_TOKEN": "synthetic_token"}).send(event())
    assert result == DeliveryResult("REJECTED", "NOTIFICATION_RATE_LIMITED", retry_after=241)
    clock = [1_800_000_000.0]
    journal = journal_with_two_events(tmp_path, provider, lambda: clock[0])
    first, token = journal.claim_next()
    journal.finish(first.event_key, token, result)
    clock[0] += 2
    assert journal.claim_next() is None
    assert transport.calls == 1


class ReplySocket:
    def __init__(self, data):
        self.data = bytearray(data)
        self.closed = False

    def recv(self, size):
        data = bytes(self.data[:size])
        del self.data[:size]
        return data

    def settimeout(self, _timeout):
        pass

    def close(self):
        self.closed = True


def smtp_reply(data):
    smtp = object.__new__(email_module._DeadlineSMTP_SSL)
    smtp.sock = ReplySocket(data)
    smtp.file = None
    smtp.debuglevel = 0
    smtp._deadline = email_module._Deadline(5)
    return smtp


@pytest.mark.parametrize("data", [
    b"250?bad\r\n", b"250 bare-lf\n", b"220-first\r\n250 done\r\n",
    b"250-continue\r\n" * 64 + b"250 done\r\n",
    b"250 " + b"x" * 507 + b"\r\n", b"250 \x01private\r\n",
    b"999 unsupported\r\n", b"250 \xff\r\n",
])
def test_smtp_invalid_or_oversized_reply_is_rejected_and_closed(data):
    smtp = smtp_reply(data)
    sock = smtp.sock
    with pytest.raises(smtplib.SMTPException):
        smtp.getreply()
    assert sock.closed


@pytest.mark.parametrize("data,expected", [
    (b"250 OK\r\n", b"OK"),
    (b"250-first\r\n250 final\r\n", b"first\nfinal"),
    (b"250\r\n", b""),
    (b"250 " + b"x" * 506 + b"\r\n", b"x" * 506),
    (b"250-first\r\n" * 63 + b"250 final\r\n", b"\n".join([b"first"] * 63 + [b"final"])),
])
def test_smtp_valid_reply_boundaries_preserve_standard_shape(data, expected):
    smtp = smtp_reply(data)
    assert smtp.getreply() == (250, expected)
    assert not smtp.sock.closed
