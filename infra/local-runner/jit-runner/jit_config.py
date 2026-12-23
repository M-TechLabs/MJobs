"""Validate and normalize a GitHub Actions ephemeral JIT runner config.

The GitHub ``generate-jitconfig`` API returns one base64-encoded JSON object
whose values are base64-encoded runner config files: ``.runner``,
``.credentials`` and ``.credentials_rsaparams``.  This module keeps the whole
config in memory, rejects anything outside that exact file allowlist (the
runner would otherwise ``Path.Combine`` arbitrary keys under its root) and
forces the two settings required for a single-use, non-updating runner.

No function in this module prints or includes input bytes in an exception.
"""
from __future__ import annotations

import base64
import binascii
import json

# Real JIT configs are roughly 4-8 KiB.  Bound the stdin read so a malformed
# or hostile stream cannot grow memory or a temporary variable without limit.
MAX_JIT_CONFIG_BYTES = 65536

ALLOWED_CONFIG_FILES = frozenset(
    {'.runner', '.credentials', '.credentials_rsaparams'}
)
REQUIRED_CONFIG_FILES = frozenset({'.runner', '.credentials'})


class JitConfigError(ValueError):
    """Generic, value-free validation failure."""


def _fail() -> JitConfigError:
    return JitConfigError('invalid JIT config')


def _decode_base64(value: object) -> bytes:
    if not isinstance(value, str) or not value:
        raise _fail()
    try:
        encoded = value.encode('ascii')
    except UnicodeEncodeError:
        raise _fail() from None
    try:
        return base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise _fail() from None


def _parse_json_object(raw: bytes) -> dict:
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        raise _fail() from None
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        raise _fail() from None
    if not isinstance(parsed, dict):
        raise _fail()
    return parsed


def _non_empty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _force_true(mapping: dict, canonical_key: str) -> None:
    lowered = canonical_key.lower()
    for key in [key for key in mapping if isinstance(key, str)
                and key.lower() == lowered]:
        del mapping[key]
    mapping[canonical_key] = True


def _force_work_folder(mapping: dict) -> None:
    # Keep the job work tree inside the caller-provided writable tmpfs.  A
    # JIT config cannot redirect work output to another path or rootfs location.
    lowered = 'workfolder'
    for key in [key for key in mapping if isinstance(key, str)
                and key.lower() == lowered]:
        del mapping[key]
    mapping['WorkFolder'] = '_work'


def normalize_jit_config(raw: bytes | str) -> str:
    """Return a normalized single-line JIT config suitable for stdin handoff.

    Raises ``JitConfigError`` with a fixed message for empty, oversized,
    malformed, or unexpected input.  The returned value is the only config
    material the entrypoint passes to the runner process.
    """
    if isinstance(raw, bytes):
        raw_len = len(raw)
        try:
            text = raw.decode('ascii')
        except UnicodeDecodeError:
            raise _fail() from None
    elif isinstance(raw, str):
        raw_len = len(raw.encode('utf-8', errors='replace'))
        text = raw
    else:
        raise _fail()
    if raw_len == 0 or raw_len > MAX_JIT_CONFIG_BYTES:
        raise _fail()
    text = text.strip()
    if not text:
        raise _fail()

    try:
        outer_bytes = base64.b64decode(text.encode('ascii'), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise _fail() from None
    outer = _parse_json_object(outer_bytes)
    keys = set(outer)
    if not REQUIRED_CONFIG_FILES.issubset(keys):
        raise _fail()
    if not keys.issubset(ALLOWED_CONFIG_FILES):
        raise _fail()

    decoded: dict[str, dict] = {}
    for name, value in outer.items():
        content = _decode_base64(value)
        parsed = _parse_json_object(content)
        decoded[name] = parsed

    runner = decoded['.runner']
    has_server = any(
        isinstance(key, str) and key.lower() == 'serverurl'
        and _non_empty_string(value)
        for key, value in runner.items()
    )
    if not has_server:
        raise _fail()
    _force_true(runner, 'Ephemeral')
    _force_true(runner, 'DisableUpdate')
    _force_work_folder(runner)

    normalized_outer: dict[str, str] = {}
    for name, parsed in decoded.items():
        if name == '.runner':
            content = json.dumps(
                parsed, separators=(',', ':'), ensure_ascii=False
            ).encode('utf-8')
        else:
            content = json.dumps(
                parsed, separators=(',', ':'), ensure_ascii=False
            ).encode('utf-8')
        normalized_outer[name] = base64.b64encode(content).decode('ascii')
    result = json.dumps(
        normalized_outer, separators=(',', ':'), ensure_ascii=False
    ).encode('utf-8')
    if len(result) > MAX_JIT_CONFIG_BYTES * 2:
        raise _fail()
    return base64.b64encode(result).decode('ascii')
