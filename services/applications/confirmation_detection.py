"""Provider-neutral, fail-closed application confirmation detection and capture.

Only harmless case, whitespace and typographic apostrophe differences are
normalized. Detection across surrounding page text rejects negated, pending and
failed outcomes so a vague message cannot be treated as a positive confirmation.
Captured evidence is bounded and requires all four required fields.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
import re
from urllib.parse import urlsplit

MAX_CONFIRMATION_TEXT = 10_000
_MAX_TIMESTAMP_LENGTH = 64
_MAX_URL_LENGTH = 2_048
_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
    r"(?:\.\d+)?(?:Z|z|(?P<sign>[+-])(?P<offset_hour>\d{2}):(?P<offset_minute>\d{2}))$"
)
_APOSTROPHE_TRANSLATION = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u02bc": "'", "\uff07": "'", "\u2032": "'",
})

_CONFIRMATION_INDICATORS = frozenset(
    {
        "thank you for applying",
        "application received",
        "we've received your application",
        "confirmation id",
        "application reference",
    }
)
_INDICATOR_PATTERNS = (
    ("thank you for applying",
     re.compile(r"(?<![a-z0-9])thank\s+you\s+for\s+applying(?![a-z0-9])")),
    ("application received",
     re.compile(r"(?<![a-z0-9])application\s+received(?![a-z0-9])")),
    ("we've received your application",
     re.compile(r"(?<![a-z0-9])we've\s+received\s+your\s+application(?![a-z0-9])")),
    ("confirmation id",
     re.compile(r"(?<![a-z0-9])confirmation\s+id(?![a-z0-9])")),
    ("application reference",
     re.compile(r"(?<![a-z0-9])application\s+reference(?![a-z0-9])")),
)
_NEGATIVE_CUES = re.compile(
    r"(?<![a-z0-9])(?:"
    r"not\s+(?:been\s+|yet\s+)?received"
    r"|no\s+application\s+received"
    r"|have\s+not\s+(?:been\s+)?received"
    r"|has\s+not\s+been\s+received"
    r"|haven't\s+received|hasn't\s+received"
    r"|did\s+not\s+receive|didn't\s+receive"
    r"|could\s+not\s+confirm|couldn't\s+confirm"
    r"|cannot\s+confirm|can't\s+confirm"
    r"|unable\s+to\s+confirm"
    r"|not\s+confirmed|unconfirmed"
    r"|confirmation\s+(?:id|number|no\.?)\s+(?:not\s+found|unavailable|invalid|missing)"
    r"|confirmation\s+id\s+not\s+found"
    r"|confirmation\s+id\s+unavailable"
    r"|submission\s+(?:failed|unsuccessful|not\s+submitted|error)"
    r"|application\s+(?:failed|unsuccessful|not\s+submitted)"
    r"|still\s+being\s+processed"
    r"|pending|try\s+again|failed|unsuccessful|not\s+found|unavailable|invalid"
    r")(?![a-z0-9])"
)
_REFERENCE_LABEL = re.compile(
    r"(?<![a-z0-9])(?:"
    r"confirmation\s+(?:id|number|no\.?|code|#)"
    r"|application\s+(?:reference(?:\s+number)?|id|number|code)"
    r"|reference\s+(?:number|id|no\.?|code|#)"
    r")\s*(?:is\s+|[:=#\-]\s*)?"
    r"([A-Za-z0-9][A-Za-z0-9_-]{0,127})",
    re.IGNORECASE,
)
_REFERENCE_STOPWORDS = frozenset({
    "a", "above", "an", "application", "be", "below", "confirmation", "failed",
    "here", "id", "invalid", "is", "missing", "no", "none", "not", "null",
    "number", "pending", "provided", "reference", "required", "sent", "shown",
    "the", "to", "unavailable", "will", "your",
})


def is_application_confirmation(text: object) -> bool:
    """Return whether *text* is exactly one recognized confirmation indicator.

    Only harmless case and whitespace differences are normalized. Additional
    words, punctuation, or surrounding page content fail closed so a vague or
    negated message cannot be treated as a positive confirmation.
    """
    if not isinstance(text, str):
        return False

    normalized = re.sub(r"\s+", " ", text).strip().casefold()
    return normalized in _CONFIRMATION_INDICATORS


def _bounded_text(text: object) -> str | None:
    if not isinstance(text, str) or len(text) > MAX_CONFIRMATION_TEXT:
        return None
    collapsed = re.sub(r"\s+", " ", text.translate(_APOSTROPHE_TRANSLATION)).strip()
    return collapsed or None


def detect_confirmation_indicators(text: object) -> tuple[str, ...]:
    """Return the recognized indicators present in bounded confirmation page text.

    Bounded matching tolerates surrounding page text and punctuation, but fails
    closed for negated, pending, failed or ambiguous evidence. The canonical
    indicators are returned in first-appearance order.
    """
    collapsed = _bounded_text(text)
    if collapsed is None:
        return ()
    normalized = collapsed.casefold()
    if _NEGATIVE_CUES.search(normalized):
        return ()
    found = []
    for indicator, pattern in _INDICATOR_PATTERNS:
        match = pattern.search(normalized)
        if match is not None:
            found.append((match.start(), indicator))
    found.sort()
    return tuple(indicator for _, indicator in found)


def extract_confirmation_reference(
    text: object, *, observed_reference: object = None,
) -> str | None:
    """Extract one bounded reference number bound to the confirmation text.

    A caller-supplied observed reference must be a safe reference token that
    appears in the text. Otherwise, a single labeled reference is extracted;
    missing or conflicting references fail closed.
    """
    collapsed = _bounded_text(text)
    if collapsed is None:
        return None
    if observed_reference is not None:
        if (not isinstance(observed_reference, str)
                or not _REFERENCE.fullmatch(observed_reference)):
            return None
        normalized = collapsed.casefold()
        token = observed_reference.casefold()
        pattern = re.compile(
            r"(?<![a-z0-9_-])" + re.escape(token)
            + r"(?![a-z0-9_-])(?!\.[a-z0-9])"
        )
        return observed_reference if pattern.search(normalized) else None
    candidates: list[str] = []
    seen: set[str] = set()
    for match in _REFERENCE_LABEL.finditer(collapsed):
        candidate = match.group(1)
        if candidate.casefold() in _REFERENCE_STOPWORDS:
            continue
        key = candidate.casefold()
        if key not in seen:
            seen.add(key)
            candidates.append(candidate)
        if len(candidates) > 1:
            return None
    return candidates[0] if candidates else None


def validate_confirmation_capture(
    record: object, *, observed_reference: object = None,
    allowed_url: Callable[[str], object] | None = None,
) -> dict | None:
    """Validate and return the four required captured confirmation fields.

    The timestamp must be an ISO-8601 instant with a timezone, the URL must be
    an allowed credential-free HTTP(S) URL, the bounded text must contain a
    positive confirmation indicator, and the reference number must be a safe
    token present in the text. Any missing, malformed or unsupported field
    fails closed.
    """
    if not isinstance(record, Mapping):
        return None
    captured_at = record.get("timestamp")
    confirmation_url = record.get("confirmation_url")
    confirmation_text = record.get("confirmation_text")
    reference = record.get("reference_number")
    if (not isinstance(captured_at, str)
            or not 1 <= len(captured_at) <= _MAX_TIMESTAMP_LENGTH):
        return None
    timestamp_match = _TIMESTAMP.fullmatch(captured_at)
    if timestamp_match is None:
        return None
    offset_hour = timestamp_match.group("offset_hour")
    offset_minute = timestamp_match.group("offset_minute")
    if offset_hour is not None and (int(offset_hour) > 23 or int(offset_minute) > 59):
        return None
    parsed_timestamp = captured_at
    if parsed_timestamp.endswith(("Z", "z")):
        parsed_timestamp = parsed_timestamp[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(parsed_timestamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    if (not isinstance(confirmation_url, str)
            or not 1 <= len(confirmation_url) <= _MAX_URL_LENGTH
            or confirmation_url != confirmation_url.strip()):
        return None
    try:
        parts = urlsplit(confirmation_url)
    except ValueError:
        return None
    if (parts.scheme not in {"http", "https"} or not parts.netloc
            or parts.username is not None or parts.password is not None):
        return None
    if allowed_url is not None:
        if not callable(allowed_url):
            return None
        try:
            if allowed_url(confirmation_url) is not True:
                return None
        except Exception:
            return None
    if (not isinstance(reference, str)
            or not _REFERENCE.fullmatch(reference)):
        return None
    if observed_reference is not None and (
            not isinstance(observed_reference, str)
            or reference != observed_reference):
        return None
    if extract_confirmation_reference(
            confirmation_text, observed_reference=reference) != reference:
        return None
    if not detect_confirmation_indicators(confirmation_text):
        return None
    return {
        "timestamp": captured_at,
        "confirmation_url": confirmation_url,
        "confirmation_text": confirmation_text,
        "reference_number": reference,
    }


def extract_confirmation_capture(
    page_text: object, *, confirmation_url: object, timestamp: object,
    observed_reference: object = None,
    allowed_url: Callable[[str], object] | None = None,
) -> dict | None:
    """Detect an indicator and extract a validated four-field capture from a page."""
    if not detect_confirmation_indicators(page_text):
        return None
    reference = extract_confirmation_reference(
        page_text, observed_reference=observed_reference)
    if reference is None:
        return None
    return validate_confirmation_capture(
        {
            "timestamp": timestamp,
            "confirmation_url": confirmation_url,
            "confirmation_text": page_text,
            "reference_number": reference,
        },
        observed_reference=reference,
        allowed_url=allowed_url,
    )
