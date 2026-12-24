"""Bounded Discord webhook delivery of generic MJobs activity summaries."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_CEILING
import json
import re
import time
from urllib.parse import quote

import httpx

from services.discovery.sources.http_transport import SourceTransport
from services.discovery.sources.retry_after import retry_after_seconds
from services.notifications.configuration import _discord_id, _valid_discord_token, read_token
from services.notifications.contract import (
    DeliveryResult, NotificationError, ProviderCapabilities, ValidationResult,
)
from services.notifications.providers.private_http import private_webhook_http


class _DeadlineExpired(RuntimeError):
    pass


class _Deadline:
    def __init__(self, seconds):
        self.ends = time.monotonic() + seconds

    def __call__(self):
        if time.monotonic() >= self.ends:
            raise _DeadlineExpired()


class _InvalidAcknowledgement(ValueError):
    pass


class _AcknowledgementTooLarge(ValueError):
    pass


def _invalid_constant(_value):
    raise ValueError()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def _response_json(response, deadline):
    if (response.headers.get("content-encoding", "").strip().lower() not in ("", "identity")
            or response.headers.get("content-type", "").partition(";")[0].strip().lower()
            != "application/json"):
        raise _InvalidAcknowledgement()
    length = response.headers.get("content-length", "")
    if length.isascii() and length.isdigit() and (len(length) > 10 or int(length) > 65536):
        raise _AcknowledgementTooLarge()
    body = bytearray()
    for chunk in response.iter_bytes(chunk_size=4096):
        deadline()
        if len(body) + len(chunk) > 65536:
            raise _AcknowledgementTooLarge()
        body.extend(chunk)
    deadline()
    try:
        value = json.loads(body.decode("utf-8"), parse_constant=_invalid_constant,
                           parse_float=Decimal, object_pairs_hook=_unique_object)
    except (ValueError, UnicodeError, RecursionError, InvalidOperation):
        raise _InvalidAcknowledgement() from None
    deadline()
    return value


def _delay(value):
    if type(value) is int:
        if not 0 <= value <= 31_536_000:
            raise ValueError()
        return max(1, value)
    if (not isinstance(value, Decimal) or not value.is_finite()
            or not 0 <= value <= 31_536_000):
        raise ValueError()
    return max(1, int(value.to_integral_value(rounding=ROUND_CEILING)))


def _header_delay(value):
    if not isinstance(value, str) or not value or len(value) > 128:
        raise ValueError()
    value = value.strip(" \t")
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        return _delay(Decimal(value))
    return _delay(retry_after_seconds(value, default=-1, invalid_default=-1, minimum=-1))


def _rate_limit(response, deadline):
    try:
        deadline()
        delays = []
        for name in ("retry-after", "x-ratelimit-reset-after"):
            values = response.headers.get_list(name)
            if len(values) > 1:
                raise ValueError()
            if values:
                delays.append(_header_delay(values[0]))
        body = _response_json(response, deadline)
        if type(body) is not dict:
            raise ValueError()
        if "retry_after" in body:
            delays.append(_delay(body["retry_after"]))
        return DeliveryResult("REJECTED", "NOTIFICATION_RATE_LIMITED",
                              retry_after=max(delays, default=60))
    except Exception:
        # A confirmed 429 cannot be retried earlier merely because a longer
        # hint is unreadable. The journal persists this destination stop.
        return DeliveryResult("REJECTED", "NOTIFICATION_RATE_LIMIT_UNSUPPORTED")


def _canonical_message_id(value):
    return (isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value)
            is not None and int(value) <= 18446744073709551615)


def _matching_ack(acknowledgement, webhook_id, message):
    if (type(acknowledgement) is not dict or not _canonical_message_id(acknowledgement.get("id"))
            or acknowledgement.get("webhook_id") != webhook_id
            or acknowledgement.get("content") != message
            or acknowledgement.get("tts") is not False
            or acknowledgement.get("mention_everyone") is not False):
        return False
    if any(type(acknowledgement.get(name)) is not list or acknowledgement[name]
           for name in ("mentions", "mention_roles", "attachments", "embeds")):
        return False
    return all(name not in acknowledgement or (type(acknowledgement[name]) is list
                                               and not acknowledgement[name])
               for name in ("mention_channels", "components"))


def _matching_webhook_metadata(metadata, webhook_id):
    return (type(metadata) is dict
            and metadata.get("id") == webhook_id
            and type(metadata.get("type")) is int
            and metadata.get("type") == 1)


class DiscordProvider:
    def __init__(self, config, *, transport=None, environ=None):
        if not config.enabled or config.provider != "discord":
            raise NotificationError("NOTIFICATION_PROVIDER_DISABLED")
        if not _discord_id(config.webhook_id):
            # A direct NotificationConfig can bypass parse_config; never let a
            # noncanonical webhook ID alter the fixed Discord route.
            raise NotificationError("NOTIFICATION_CONFIG_INVALID")
        self.config = config
        self.transport = transport
        self.environ = environ

    @staticmethod
    def capabilities():
        return ProviderCapabilities(
            provider="discord", execution_surface="server",
            events=("operation_completed", "operation_failed", "operation_cancelled",
                    "operation_review_required"),
            authentication=("operator_managed_webhook_token_env_or_file",),
            guarantees=("generic_text_only", "bounded_request", "no_redirects",
                        "server_acknowledgement_only", "mentions_disabled",
                        "read_only_webhook_validation"),
            unsupported=("device_delivery_receipt", "exactly_once_delivery", "attachments",
                         "embeds", "user_or_role_mentions", "thread_routing", "email",
                         "direct_application_submission", "historical_event_stream",
                         "channel_follower_webhooks", "message_readback",
                         "message_edit_or_delete", "webhook_metadata_mutation"),
        )

    def send(self, event):
        from services.notifications.events import message_for

        message = message_for(event.operation_kind, event.state)
        if message is None or message != event.message or len(message) > 1900:
            return DeliveryResult("FAILED", "NOTIFICATION_EVENT_INVALID")
        try:
            token = read_token(self.config, environ=self.environ)
        except NotificationError:
            return DeliveryResult("REJECTED", "NOTIFICATION_CREDENTIAL_UNAVAILABLE")
        if not _valid_discord_token(token):
            return DeliveryResult("REJECTED", "NOTIFICATION_CREDENTIAL_UNAVAILABLE")

        # Discord webhook tokens are URL path credentials. Keep the destination
        # host and route fixed, disable redirects/proxies, and never echo the URL.
        url = (f"https://discord.com/api/webhooks/{self.config.webhook_id}/"
               f"{quote(token, safe='')}?wait=true")
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Content-Type": "application/json",
            "User-Agent": "MJobs-Notifications/1.0",
        }
        with private_webhook_http():
            deadline = _Deadline(self.config.request_timeout)
            response_started = False
            confirmed_rejection = None
            try:
                transport = self.transport if self.transport is not None else SourceTransport(deadline)
                with httpx.Client(
                    transport=transport, timeout=self.config.request_timeout,
                    follow_redirects=False, trust_env=False, headers=headers,
                ) as client:
                    deadline()
                    with client.stream("POST", url, json={
                        "content": message,
                        "allowed_mentions": {"parse": []},
                    }) as response:
                        response_started = True
                        if response.status_code in (401, 403):
                            confirmed_rejection = DeliveryResult("REJECTED", "NOTIFICATION_AUTH_REJECTED")
                            return confirmed_rejection
                        if response.status_code == 404:
                            confirmed_rejection = DeliveryResult("REJECTED", "NOTIFICATION_DESTINATION_REJECTED")
                            return confirmed_rejection
                        if response.status_code == 429:
                            confirmed_rejection = _rate_limit(response, deadline)
                            return confirmed_rejection
                        if response.status_code != 200:
                            return DeliveryResult("UNKNOWN", "NOTIFICATION_ACK_UNCONFIRMED")
                        if response.headers.get("content-encoding", "").strip().lower() not in ("", "identity"):
                            return DeliveryResult("UNKNOWN", "NOTIFICATION_ACK_ENCODING_UNSUPPORTED")
                        try:
                            acknowledgement = _response_json(response, deadline)
                        except _AcknowledgementTooLarge:
                            return DeliveryResult("UNKNOWN", "NOTIFICATION_ACK_TOO_LARGE")
                        except _InvalidAcknowledgement:
                            return DeliveryResult("UNKNOWN", "NOTIFICATION_ACK_INVALID")
                        if not _matching_ack(acknowledgement, self.config.webhook_id, message):
                            return DeliveryResult("UNKNOWN", "NOTIFICATION_ACK_INVALID")
                        return DeliveryResult(
                            "DELIVERED", "NOTIFICATION_SERVER_ACCEPTED", acknowledgement["id"])
            except Exception as exc:
                if confirmed_rejection is not None:
                    # Cleanup cannot erase an observed rejection and release
                    # the destination pause or cooldown for a later event.
                    return confirmed_rejection
                if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                    if self.transport is None and not response_started:
                        return DeliveryResult("REJECTED", "NOTIFICATION_NOT_CONNECTED")
                elif isinstance(exc, (_DeadlineExpired, httpx.TimeoutException)):
                    return DeliveryResult("UNKNOWN", "NOTIFICATION_DELIVERY_TIMEOUT")
                return DeliveryResult("UNKNOWN", "NOTIFICATION_TRANSPORT_UNCERTAIN")

    def validate(self):
        """Perform one bounded, read-only Get Webhook with Token metadata request."""
        try:
            token = read_token(self.config, environ=self.environ)
        except NotificationError:
            return ValidationResult("REJECTED", "NOTIFICATION_CREDENTIAL_UNAVAILABLE")
        if not _valid_discord_token(token):
            return ValidationResult("REJECTED", "NOTIFICATION_CREDENTIAL_UNAVAILABLE")

        url = (f"https://discord.com/api/webhooks/{self.config.webhook_id}/"
               f"{quote(token, safe='')}")
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": "MJobs-Notifications/1.0",
        }
        with private_webhook_http():
            deadline = _Deadline(self.config.request_timeout)
            response_started = False
            confirmed_rejection = None
            try:
                transport = self.transport if self.transport is not None else SourceTransport(deadline)
                with httpx.Client(
                    transport=transport, timeout=self.config.request_timeout,
                    follow_redirects=False, trust_env=False, headers=headers,
                ) as client:
                    deadline()
                    with client.stream("GET", url) as response:
                        response_started = True
                        if response.status_code in (401, 403):
                            confirmed_rejection = ValidationResult(
                                "REJECTED", "NOTIFICATION_AUTH_REJECTED")
                            return confirmed_rejection
                        if response.status_code == 404:
                            confirmed_rejection = ValidationResult(
                                "REJECTED", "NOTIFICATION_DESTINATION_REJECTED")
                            return confirmed_rejection
                        if response.status_code == 429:
                            rate = _rate_limit(response, deadline)
                            confirmed_rejection = ValidationResult(
                                rate.status, rate.code, rate.retry_after)
                            return confirmed_rejection
                        if response.status_code != 200:
                            return ValidationResult(
                                "UNKNOWN", "NOTIFICATION_VALIDATION_UNCONFIRMED")
                        if response.headers.get("content-encoding", "").strip().lower() not in ("", "identity"):
                            return ValidationResult(
                                "UNKNOWN", "NOTIFICATION_VALIDATION_ENCODING_UNSUPPORTED")
                        try:
                            metadata = _response_json(response, deadline)
                        except _AcknowledgementTooLarge:
                            return ValidationResult(
                                "UNKNOWN", "NOTIFICATION_VALIDATION_TOO_LARGE")
                        except _InvalidAcknowledgement:
                            return ValidationResult(
                                "UNKNOWN", "NOTIFICATION_VALIDATION_INVALID")
                        if not _matching_webhook_metadata(metadata, self.config.webhook_id):
                            return ValidationResult(
                                "UNKNOWN", "NOTIFICATION_VALIDATION_INVALID")
                        return ValidationResult("VALIDATED", "NOTIFICATION_WEBHOOK_VALIDATED")
            except Exception as exc:
                if confirmed_rejection is not None:
                    return confirmed_rejection
                if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                    if self.transport is None and not response_started:
                        return ValidationResult("REJECTED", "NOTIFICATION_NOT_CONNECTED")
                elif isinstance(exc, (_DeadlineExpired, httpx.TimeoutException)):
                    return ValidationResult("UNKNOWN", "NOTIFICATION_VALIDATION_TIMEOUT")
                return ValidationResult("UNKNOWN", "NOTIFICATION_VALIDATION_UNCERTAIN")
