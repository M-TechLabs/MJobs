"""Decode Dice MCP JSON and SSE from the shared client's bounded byte stream."""
from __future__ import annotations

import codecs
import json
import math
from collections.abc import Iterable, Mapping
from typing import Any

MCP_PROTOCOL_VERSION = "2025-11-25"
MAX_RESPONSE_BYTES = 64 * 1024
MAX_LINE_BYTES = 8 * 1024
MAX_SSE_EVENTS = 128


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


def _validate_protocol_header(value: str | None) -> None:
    if value is None:
        return
    if value.strip() != MCP_PROTOCOL_VERSION:
        raise DicePreviewError("DICE_PROTOCOL_ERROR", "Unsupported MCP protocol version header")


def _matching_message(payload: Any, expected_id: int) -> dict[str, Any] | None:
    candidates = payload if isinstance(payload, list) else [payload]
    for candidate in candidates:
        if (isinstance(candidate, dict) and type(candidate.get("id")) is int
                and candidate["id"] == expected_id):
            return candidate
    return None


def _read_bounded_json(chunks: Iterable[bytes], expected_id: int) -> dict[str, Any]:
    payload = _parse_json_bytes(b"".join(chunks))
    message = _matching_message(payload, expected_id)
    if message is not None:
        return message
    if isinstance(payload, dict):
        raise DicePreviewError("DICE_PROTOCOL_ERROR", "JSON-RPC response id mismatch")
    if isinstance(payload, list):
        raise DicePreviewError("DICE_PROTOCOL_ERROR", "Matching JSON-RPC response id not found")
    raise DicePreviewError("DICE_PAYLOAD_INVALID", "JSON-RPC response must be an object")


def _read_bounded_sse(chunks: Iterable[bytes], expected_id: int) -> dict[str, Any]:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    text_buffer = ""
    data_lines: list[str] = []
    events = 0

    def process_line(line: str) -> dict[str, Any] | None:
        nonlocal events
        if len(line.encode("utf-8")) > MAX_LINE_BYTES:
            raise DicePreviewError("DICE_PAYLOAD_LIMIT", "SSE line exceeded 8 KiB limit")
        if line == "":
            if not data_lines:
                return None
            events += 1
            if events > MAX_SSE_EVENTS:
                raise DicePreviewError("DICE_PAYLOAD_LIMIT", "Too many SSE events")
            raw_event = "\n".join(data_lines)
            data_lines.clear()
            return _matching_message(_parse_json_bytes(raw_event), expected_id)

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

    for chunk in chunks:
        try:
            text_buffer += decoder.decode(chunk, final=False)
        except UnicodeDecodeError as exc:
            raise DicePreviewError("DICE_PAYLOAD_INVALID", "Invalid UTF-8 in SSE stream") from exc

        matched = drain_complete_lines(final=False)
        if matched is not None:
            return matched
        # A trailing CR may be waiting for the LF of a split CRLF.
        if len(text_buffer.rstrip("\r").encode("utf-8")) > MAX_LINE_BYTES:
            raise DicePreviewError("DICE_PAYLOAD_LIMIT", "SSE line exceeded 8 KiB limit")

    try:
        text_buffer += decoder.decode(b"", final=True)
    except UnicodeDecodeError as exc:
        raise DicePreviewError("DICE_PAYLOAD_INVALID", "Invalid UTF-8 at SSE stream end") from exc

    matched = drain_complete_lines(final=True)
    if matched is not None:
        return matched

    raise DicePreviewError("DICE_STREAM_CLOSED", "SSE stream closed before matching response")


def read_rpc_response(headers: Mapping[str, str], chunks: Iterable[bytes],
                      expected_id: int | None) -> dict[str, Any] | None:
    """Decode an accepted response, returning as soon as its RPC result arrives."""
    if expected_id is None:
        if any(chunks):
            raise DicePreviewError("DICE_PROTOCOL_ERROR", "Notification response must have no body")
        return None

    _validate_protocol_header(headers.get("mcp-protocol-version"))
    media_type = headers.get("content-type", "").partition(";")[0].strip().casefold()
    if media_type == "application/json":
        message = _read_bounded_json(chunks, expected_id)
    elif media_type == "text/event-stream":
        message = _read_bounded_sse(chunks, expected_id)
    else:
        raise DicePreviewError("DICE_PROTOCOL_ERROR", "Unsupported content type")
    if message.get("error") is not None:
        raise DicePreviewError("DICE_RPC_ERROR", "Dice MCP returned a JSON-RPC error")
    return message
