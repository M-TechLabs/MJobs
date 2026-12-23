"""Read-only ephemeral Dice MCP job preview client (MJ-REQ-017)."""

from __future__ import annotations

import math
import re
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from services.discovery.dice_mcp_protocol import (
    MAX_RESPONSE_BYTES,
    MCP_PROTOCOL_VERSION,
    DicePreviewError,
    read_rpc_response,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import RateGate, RequestPolicy, SourceHttpClient

DICE_MCP_ENDPOINT = "https://mcp.dice.com/mcp"
MAX_RESULTS = 10
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_TIMEOUT_SECONDS = 15.0
MAX_CONNECT_TIMEOUT_SECONDS = 5.0
MAX_INPUT_LENGTH = 200
MAX_FIELD_LENGTH = 300
MAX_URL_LENGTH = 1024
MAX_SESSION_ID_LENGTH = 256
ALLOWED_DICE_HOSTS = frozenset({"dice.com", "www.dice.com"})
_DICE_RATE_GATE = RateGate()
_JOB_DETAIL_PREFIX = "/job-detail/"
_JOB_DETAIL_SLUG_RE = re.compile(r"^[A-Za-z0-9._~-]+$")


def _sanitize_input_text(value: Any, *, required: bool) -> str | None:
    if value is None:
        if required:
            raise DicePreviewError("DICE_INVALID_INPUT", "Keyword must be a non-empty string")
        return None
    if not isinstance(value, str):
        raise DicePreviewError("DICE_INVALID_INPUT", "Input must be a string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise DicePreviewError("DICE_INVALID_INPUT", "Input contains control characters")
    trimmed = " ".join(value.split())
    if not trimmed:
        if required:
            raise DicePreviewError("DICE_INVALID_INPUT", "Keyword must be a non-empty string")
        return None
    if len(trimmed) > MAX_INPUT_LENGTH:
        raise DicePreviewError("DICE_INVALID_INPUT", "Input exceeds maximum length")
    return trimmed


def _sanitize_output_text(value: Any) -> str:
    if not isinstance(value, str):
        raise DicePreviewError("DICE_PAYLOAD_INVALID", "Job text field must be a string")
    cleaned = "".join(ch if ord(ch) >= 32 and ord(ch) != 127 else " " for ch in value)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        raise DicePreviewError("DICE_PAYLOAD_INVALID", "Job text field must not be empty")
    if len(cleaned) > MAX_FIELD_LENGTH:
        cleaned = cleaned[:MAX_FIELD_LENGTH].rstrip()
    return cleaned


def _validate_dice_url(value: Any) -> str:
    if not isinstance(value, str):
        raise DicePreviewError("DICE_INVALID_LINK", "Job URL must be a string")
    candidate = value.strip()
    if not candidate or len(candidate) > MAX_URL_LENGTH:
        raise DicePreviewError("DICE_INVALID_LINK", "Job URL is empty or too long")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in candidate):
        raise DicePreviewError("DICE_INVALID_LINK", "Job URL contains invalid characters")
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
        hostname = (parsed.hostname or "").lower()
    except ValueError as exc:
        raise DicePreviewError("DICE_INVALID_LINK", "Malformed job URL") from exc

    if parsed.scheme.lower() != "https":
        raise DicePreviewError("DICE_INVALID_LINK", "Job URL must use HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise DicePreviewError("DICE_INVALID_LINK", "Job URL must not contain credentials")
    if port is not None and port != 443:
        raise DicePreviewError("DICE_INVALID_LINK", "Job URL must not specify an unusual port")
    if port is None and ":" in parsed.netloc:
        raise DicePreviewError("DICE_INVALID_LINK", "Malformed job URL port")

    if hostname not in ALLOWED_DICE_HOSTS:
        raise DicePreviewError("DICE_INVALID_LINK", "Job URL host is not an approved Dice host")

    path = parsed.path
    if not path.startswith(_JOB_DETAIL_PREFIX):
        raise DicePreviewError("DICE_INVALID_LINK", "Job URL path must start with /job-detail/")
    slug_part = path[len(_JOB_DETAIL_PREFIX) :]
    if slug_part.endswith("/"):
        slug_part = slug_part[:-1]
    if not slug_part or slug_part in {".", ".."} or not _JOB_DETAIL_SLUG_RE.fullmatch(slug_part):
        raise DicePreviewError("DICE_INVALID_LINK", "Job URL must have a valid single job-detail slug")

    canonical_host = "www.dice.com" if hostname == "dice.com" else hostname
    return urlunsplit(("https", canonical_host, path, "", ""))


def _validate_session_id(value: str | None) -> str | None:
    if value is None:
        return None
    if not value or len(value) > MAX_SESSION_ID_LENGTH:
        raise DicePreviewError("DICE_PROTOCOL_ERROR", "Invalid MCP session ID header")
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in value):
        raise DicePreviewError("DICE_PROTOCOL_ERROR", "Invalid MCP session ID characters")
    return value


def _post_rpc(
    client: SourceHttpClient,
    payload: dict[str, Any],
    headers: dict[str, str],
    deadline: float,
    *,
    expected_id: int | None,
) -> tuple[dict[str, Any] | None, httpx.Headers]:
    def consume(response_headers, chunks):
        return read_rpc_response(response_headers, chunks, expected_id), response_headers

    return client.post_json_stream(
        DICE_MCP_ENDPOINT, payload=payload, headers=headers,
        absolute_deadline=deadline, connect_timeout=MAX_CONNECT_TIMEOUT_SECONDS,
        expected_status=202 if expected_id is None else 200, consume=consume,
    )


def _extract_jobs(rpc_response: dict[str, Any]) -> list[dict[str, str]]:
    result = rpc_response.get("result")
    if not isinstance(result, dict):
        raise DicePreviewError("DICE_PAYLOAD_INVALID", "JSON-RPC result must be an object")
    if result.get("isError") is True:
        raise DicePreviewError("DICE_TOOL_ERROR", "Dice search_jobs returned tool error")

    structured = result.get("structuredContent")
    if not isinstance(structured, dict):
        raise DicePreviewError("DICE_PAYLOAD_INVALID", "Missing structuredContent object")
    data = structured.get("data")
    if not isinstance(data, list):
        raise DicePreviewError("DICE_PAYLOAD_INVALID", "Missing structuredContent.data array")

    jobs: list[dict[str, str]] = []
    for raw_item in data[:MAX_RESULTS]:
        if not isinstance(raw_item, dict):
            raise DicePreviewError("DICE_PAYLOAD_INVALID", "Job entry must be an object")
        jobs.append(
            {
                "title": _sanitize_output_text(raw_item.get("title")),
                "company": _sanitize_output_text(raw_item.get("companyName")),
                "url": _validate_dice_url(raw_item.get("detailsPageUrl")),
            }
        )
    return jobs


def search_dice_jobs(
    keyword: str,
    location: str | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[dict[str, str]]:
    """Run an ephemeral read-only Dice MCP ``search_jobs`` preview query.

    Returns up to 10 sanitized job dicts with exact keys ``title``, ``company``,
    and ``url``. The shared HTTP pool is scoped to this preview, and each
    protocol message is sent once under the original deadline.
    """
    clean_keyword = _sanitize_input_text(keyword, required=True)
    clean_location = _sanitize_input_text(location, required=False)

    if (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or not math.isfinite(float(timeout))
        or float(timeout) <= 0
        or float(timeout) > MAX_TIMEOUT_SECONDS
    ):
        raise DicePreviewError("DICE_INVALID_INPUT", "Invalid timeout value")

    deadline = time.monotonic() + float(timeout)
    search_arguments: dict[str, Any] = {
        "keyword": clean_keyword,
        "jobs_per_page": MAX_RESULTS,
    }
    if clean_location is not None:
        search_arguments["location"] = clean_location

    try:
        with SourceHttpClient(
            transport=transport, request_timeout=int(MAX_TIMEOUT_SECONDS),
            accept="application/json, text/event-stream", identity_encoding_only=True,
            max_body_bytes=MAX_RESPONSE_BYTES, log_label="dice_preview", pool=True,
            rate_gate=_DICE_RATE_GATE,
            policy=RequestPolicy(late_rate_admission=True, pool_injected_transport=True),
        ) as client:
            init_payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "mjobs-dice-preview", "version": "1.0"},
                },
            }
            init_msg, init_headers = _post_rpc(
                client,
                init_payload,
                {},
                deadline,
                expected_id=1,
            )
            assert init_msg is not None
            init_result = init_msg.get("result")
            if not isinstance(init_result, dict):
                raise DicePreviewError("DICE_PROTOCOL_ERROR", "Invalid initialize result")
            if init_result.get("protocolVersion") != MCP_PROTOCOL_VERSION:
                raise DicePreviewError("DICE_PROTOCOL_ERROR", "Unsupported MCP protocol version")

            session_id = _validate_session_id(init_headers.get("mcp-session-id"))
            session_headers = {"MCP-Protocol-Version": MCP_PROTOCOL_VERSION}
            if session_id is not None:
                session_headers["Mcp-Session-Id"] = session_id

            initialized_payload = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
            _post_rpc(
                client,
                initialized_payload,
                session_headers,
                deadline,
                expected_id=None,
            )

            call_payload = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "search_jobs",
                    "arguments": search_arguments,
                },
            }
            call_msg, _ = _post_rpc(
                client,
                call_payload,
                session_headers,
                deadline,
                expected_id=2,
            )
            assert call_msg is not None
            return _extract_jobs(call_msg)
    except SourceError as error:
        code = {
            "SOURCE_TIME_LIMIT": "DICE_TIMEOUT",
            "SOURCE_TIMEOUT": "DICE_TIMEOUT",
            "SOURCE_NETWORK_ERROR": "DICE_NETWORK_ERROR",
            "SOURCE_REDIRECT_BLOCKED": "DICE_REDIRECT_BLOCKED",
            "SOURCE_PAYLOAD_INVALID": "DICE_PROTOCOL_ERROR",
            "SOURCE_PAYLOAD_LIMIT": "DICE_PAYLOAD_LIMIT",
        }.get(error.code, "DICE_HTTP_ERROR")
        raise DicePreviewError(code) from None
