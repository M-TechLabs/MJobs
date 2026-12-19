"""Read-only ephemeral Dice MCP job preview client (MJ-REQ-017)."""

from __future__ import annotations

import codecs
import json
import math
import re
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

DICE_MCP_ENDPOINT = "https://mcp.dice.com/mcp"
MCP_PROTOCOL_VERSION = "2025-11-25"
MAX_RESULTS = 10
MAX_RESPONSE_BYTES = 64 * 1024  # 64 KiB per response
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_TIMEOUT_SECONDS = 15.0
MAX_CONNECT_TIMEOUT_SECONDS = 5.0
MAX_INPUT_LENGTH = 200
MAX_FIELD_LENGTH = 300
MAX_URL_LENGTH = 1024
MAX_SESSION_ID_LENGTH = 256
ALLOWED_DICE_HOSTS = frozenset({"dice.com", "www.dice.com"})
_JOB_DETAIL_PREFIX = "/job-detail/"
_JOB_DETAIL_SLUG_RE = re.compile(r"^[A-Za-z0-9._~-]+$")


class DicePreviewError(RuntimeError):
    """Stable, sanitized error raised by the Dice MCP preview client."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


def _invalid_json_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {value}")


def _finite_json_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("Non-finite float in JSON")
    return parsed


def _parse_json_bytes(raw: bytes | str) -> Any:
    try:
        return json.loads(
            raw,
            parse_constant=_invalid_json_constant,
            parse_float=_finite_json_float,
        )
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise DicePreviewError("DICE_PAYLOAD_INVALID", "Invalid JSON payload") from exc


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


def _validate_protocol_header(value: str | None) -> None:
    if value is None:
        return
    if value.strip() != MCP_PROTOCOL_VERSION:
        raise DicePreviewError("DICE_PROTOCOL_ERROR", "Unsupported MCP protocol version header")


def _matches_rpc_id(message: Any, expected_id: int) -> bool:
    if not isinstance(message, dict):
        return False
    msg_id = message.get("id")
    return isinstance(msg_id, int) and not isinstance(msg_id, bool) and msg_id == expected_id


def _remaining_budget(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DicePreviewError("DICE_TIMEOUT", "Dice preview deadline exceeded")
    return remaining


def _request_timeout(deadline: float) -> httpx.Timeout:
    remaining = _remaining_budget(deadline)
    return httpx.Timeout(
        connect=min(remaining, MAX_CONNECT_TIMEOUT_SECONDS),
        read=remaining,
        write=remaining,
        pool=remaining,
    )


def _read_bounded_json(response: httpx.Response, deadline: float, expected_id: int) -> dict[str, Any]:
    content = bytearray()
    for chunk in response.iter_bytes(chunk_size=None):
        _remaining_budget(deadline)
        if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
            raise DicePreviewError("DICE_PAYLOAD_LIMIT", "Response exceeded 64 KiB limit")
        content.extend(chunk)
    _remaining_budget(deadline)

    payload = _parse_json_bytes(bytes(content))
    if isinstance(payload, dict):
        if _matches_rpc_id(payload, expected_id):
            return payload
        raise DicePreviewError("DICE_PROTOCOL_ERROR", "JSON-RPC response id mismatch")
    if isinstance(payload, list):
        for item in payload:
            if _matches_rpc_id(item, expected_id):
                return item
        raise DicePreviewError("DICE_PROTOCOL_ERROR", "Matching JSON-RPC response id not found")
    raise DicePreviewError("DICE_PAYLOAD_INVALID", "JSON-RPC response must be an object")


def _read_bounded_sse(response: httpx.Response, deadline: float, expected_id: int) -> dict[str, Any]:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    total_bytes = 0
    text_buffer = ""
    data_lines: list[str] = []

    def process_line(line: str) -> dict[str, Any] | None:
        if line == "":
            if not data_lines:
                return None
            raw_event = "\n".join(data_lines)
            data_lines.clear()
            parsed = _parse_json_bytes(raw_event)
            if isinstance(parsed, dict) and _matches_rpc_id(parsed, expected_id):
                return parsed
            if isinstance(parsed, list):
                for item in parsed:
                    if _matches_rpc_id(item, expected_id):
                        return item
            return None

        if line.startswith(":"):
            return None

        if ":" in line:
            field, _, value = line.partition(":")
            if value.startswith(" "):
                value = value[1:]
        else:
            field, value = line, ""

        if field == "data":
            data_lines.append(value)
        return None

    def drain_complete_lines(*, final: bool = False) -> dict[str, Any] | None:
        nonlocal text_buffer
        while text_buffer:
            lf_idx = text_buffer.find("\n")
            cr_idx = text_buffer.find("\r")
            if lf_idx == -1 and cr_idx == -1:
                break
            if cr_idx != -1 and (lf_idx == -1 or cr_idx < lf_idx):
                if cr_idx == len(text_buffer) - 1 and not final:
                    # Wait for the next chunk to see if \r is followed by \n.
                    break
                line = text_buffer[:cr_idx]
                skip = 2 if (cr_idx + 1 < len(text_buffer) and text_buffer[cr_idx + 1] == "\n") else 1
                text_buffer = text_buffer[cr_idx + skip :]
            else:
                line = text_buffer[:lf_idx]
                text_buffer = text_buffer[lf_idx + 1 :]

            matched = process_line(line)
            if matched is not None:
                return matched
        return None

    for chunk in response.iter_bytes(chunk_size=None):
        _remaining_budget(deadline)
        total_bytes += len(chunk)
        if total_bytes > MAX_RESPONSE_BYTES:
            raise DicePreviewError("DICE_PAYLOAD_LIMIT", "SSE response exceeded 64 KiB limit")
        try:
            text_buffer += decoder.decode(chunk, final=False)
        except UnicodeDecodeError as exc:
            raise DicePreviewError("DICE_PAYLOAD_INVALID", "Invalid UTF-8 in SSE stream") from exc

        matched = drain_complete_lines(final=False)
        if matched is not None:
            return matched

    _remaining_budget(deadline)
    try:
        text_buffer += decoder.decode(b"", final=True)
    except UnicodeDecodeError as exc:
        raise DicePreviewError("DICE_PAYLOAD_INVALID", "Invalid UTF-8 at SSE stream end") from exc

    matched = drain_complete_lines(final=True)
    if matched is not None:
        return matched

    raise DicePreviewError("DICE_STREAM_CLOSED", "SSE stream closed before matching response")


def _post_rpc(
    client: httpx.Client,
    payload: dict[str, Any],
    headers: dict[str, str],
    deadline: float,
    *,
    expected_id: int | None,
) -> tuple[dict[str, Any] | None, httpx.Headers]:
    with client.stream(
        "POST",
        DICE_MCP_ENDPOINT,
        json=payload,
        headers=headers,
        timeout=_request_timeout(deadline),
    ) as response:
        _remaining_budget(deadline)
        if response.is_redirect or 300 <= response.status_code < 400:
            raise DicePreviewError("DICE_REDIRECT_BLOCKED", "Redirects are blocked")

        content_encoding = response.headers.get("content-encoding", "").strip().casefold()
        if content_encoding and content_encoding != "identity":
            raise DicePreviewError("DICE_PROTOCOL_ERROR", "Unsupported content encoding")

        if expected_id is None:
            if response.status_code != 202:
                raise DicePreviewError("DICE_HTTP_ERROR", "Unexpected HTTP status on notification")
            for chunk in response.iter_bytes(chunk_size=None):
                _remaining_budget(deadline)
                if chunk:
                    raise DicePreviewError("DICE_PROTOCOL_ERROR", "Notification response must have no body")
            return None, response.headers

        if response.status_code != 200:
            raise DicePreviewError("DICE_HTTP_ERROR", "Unexpected HTTP status from Dice MCP")

        _validate_protocol_header(response.headers.get("mcp-protocol-version"))
        media_type = response.headers.get("content-type", "").partition(";")[0].strip().casefold()

        if media_type == "application/json":
            message = _read_bounded_json(response, deadline, expected_id)
        elif media_type == "text/event-stream":
            message = _read_bounded_sse(response, deadline, expected_id)
        else:
            raise DicePreviewError("DICE_PROTOCOL_ERROR", "Unsupported content type")

        if "error" in message and message["error"] is not None:
            raise DicePreviewError("DICE_RPC_ERROR", "Dice MCP returned a JSON-RPC error")
        return message, response.headers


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
    and ``url``. This protocol intentionally keeps its dedicated HTTPX stream:
    it requires a two-step JSON-RPC POST exchange and parses bounded JSON/SSE
    streams, which the shared source client does not currently support.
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
    base_headers = {
        "Accept": "application/json, text/event-stream",
        "Accept-Encoding": "identity",
        "Content-Type": "application/json",
        "User-Agent": "MJobs-Discovery/1.0",
    }

    search_arguments: dict[str, Any] = {
        "keyword": clean_keyword,
        "jobs_per_page": MAX_RESULTS,
    }
    if clean_location is not None:
        search_arguments["location"] = clean_location

    try:
        with httpx.Client(
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            timeout=_request_timeout(deadline),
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
                base_headers,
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
            session_headers = dict(base_headers)
            session_headers["MCP-Protocol-Version"] = MCP_PROTOCOL_VERSION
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
    except DicePreviewError:
        raise
    except httpx.TimeoutException:
        raise DicePreviewError("DICE_TIMEOUT", "Dice preview request timed out") from None
    except httpx.HTTPError:
        raise DicePreviewError("DICE_NETWORK_ERROR", "Dice preview network request failed") from None
