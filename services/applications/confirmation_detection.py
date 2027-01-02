"""Provider-neutral, fail-closed application confirmation detection and capture.

Only harmless case, whitespace and typographic apostrophe differences are
normalized. Detection across surrounding page text rejects negated, pending,
failed, promotional and help-text outcomes so a vague message cannot be treated
as a positive confirmation. Captured evidence is bounded, requires a labelled
observed reference, and requires all four required fields.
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
    # Explicit negation, refusal, failure, rejection or pending results.
    r"not(?:\s+yet)?(?:\s+been)?\s+(?:received|confirmed|submitted|accepted|selected|successful|chosen|hired)"
    r"|no\s+(?:application|submission)\s+(?:received|found)"
    r"|no\s+confirmation|never\s+(?:received|confirmed)"
    r"|cannot\s+(?:confirm|be\s+confirmed)|can't\s+(?:confirm|be\s+confirmed)"
    r"|could\s+not\s+confirm|couldn't\s+confirm|unable\s+to\s+confirm"
    r"|not\s+a\s+confirmation|isn't\s+a\s+confirmation|unconfirmed"
    r"|unfortunately|regret(?:tably)?|rejected|declined|unsuccessful|failed"
    r"|no\s+longer\s+(?:under\s+consideration|being\s+considered)"
    r"|not\s+moving\s+forward|position\s+(?:has\s+been\s+)?filled"
    r"|application\s+(?:failed|unsuccessful|not\s+submitted|declined|rejected|closed)"
    r"|submission\s+(?:failed|unsuccessful|not\s+submitted|error)"
    r"|still\s+being\s+processed|still\s+under\s+review|in\s+progress"
    r"|pending|try\s+again|not\s+found|unavailable|invalid"
    # Promotional, newsletter, help/FAQ and instructional text contexts.
    r"|newsletter|subscribe|subscription|unsubscribe|marketing|promotional|alerts|updates"
    r"|faq|q&a|frequently\s+asked|questions\s+and\s+answers"
    r"|help\s+(?:center|article|page|topic|desk)|guides?|tutorials?|documentation"
    r"|means|definitions?|explanations?|examples?|samples?|templates?|articles?"
    r"|what\s+does|what\s+if|what\s+happens|how\s+do|how\s+can|how\s+to"
    r"|when\s+will|where\s+(?:can|do|is)|why\s+(?:is|did|do)"
    r"|if\s+you\s+(?:have|are|were|did|do|applied|see)|when\s+you\s+see"
    r"|you\s+see\s+this|learn\s+more|for\s+more\s+information"
    r"|you\s+will\s+(?:receive|get|see)\s+an?\s+(?:email|confirmation)"
    r"|should\s+receive\s+an?\s+(?:email|confirmation)"
    r"|after\s+you\s+(?:submit|apply)|once\s+you\s+(?:submit|apply)"
    r"|check\s+your\s+(?:email|spam|inbox)"
    r")(?![a-z0-9])"
)
_REFERENCE_LABEL_PREFIX = (
    r"(?<![a-z0-9])(?:"
    r"confirmation\s+(?:id|number|no\.?|code|reference|#)"
    r"|application\s+(?:reference(?:\s+number)?|id|number|code|ref)"
    r"|reference\s+(?:number|id|no\.?|code|#)"
    r"|reference(?=\s*[:=#-])"
    r")(?![a-z0-9])"
)
_REFERENCE_SEPARATOR = r"(?:\s*[:=#-]\s*|\s+(?:is\s+)?)"
_REFERENCE_LABEL = re.compile(
    _REFERENCE_LABEL_PREFIX + _REFERENCE_SEPARATOR
    + r"([A-Za-z0-9][A-Za-z0-9_-]{0,127})(?![A-Za-z0-9_-])(?!\.[a-z0-9])",
    re.IGNORECASE,
)
_OVERLONG_REFERENCE_LABEL = re.compile(
    _REFERENCE_LABEL_PREFIX + _REFERENCE_SEPARATOR
    + r"([A-Za-z0-9][A-Za-z0-9_-]{128,})",
    re.IGNORECASE,
)
_GENERIC_REFERENCE_TOKENS = frozenset({
    "a", "above", "alerts", "an", "and", "application", "applications",
    "applying", "be", "below", "code", "company", "complete", "completed",
    "confirm", "confirmation", "confirmed", "data", "detail", "details", "email",
    "failed", "for", "here", "id", "information", "invalid", "is", "it", "job",
    "message", "missing", "no", "none", "not", "null", "number", "offers", "or",
    "page", "pending", "please", "position", "provided", "receive", "received",
    "reference", "required", "role", "screen", "sent", "shown", "status", "step",
    "steps", "submit", "submitted", "success", "successfully", "team", "thank",
    "thanks", "thankyou", "that", "the", "this", "to", "unavailable", "updates",
    "welcome", "will", "with", "you", "your",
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
    closed for negated, pending, failed, promotional, help/FAQ, interrogative or
    ambiguous evidence. The canonical indicators are returned in first-appearance
    order.
    """
    collapsed = _bounded_text(text)
    if collapsed is None:
        return ()
    normalized = collapsed.casefold()
    if "?" in normalized or "\u00bf" in normalized:
        return ()
    if _NEGATIVE_CUES.search(normalized):
        return ()
    found = []
    for indicator, pattern in _INDICATOR_PATTERNS:
        match = pattern.search(normalized)
        if match is not None:
            found.append((match.start(), indicator))
    found.sort()
    return tuple(indicator for _, indicator in found)


def _is_plausible_reference(token: object) -> bool:
    if not isinstance(token, str) or not _REFERENCE.fullmatch(token):
        return False
    if token.casefold() in _GENERIC_REFERENCE_TOKENS:
        return False
    return any(char.isdigit() for char in token) or "-" in token or "_" in token


def _labelled_reference(collapsed: str) -> tuple[str | None, bool]:
    """Return one labelled reference, or ``(None, True)`` when ambiguous/invalid."""
    if _OVERLONG_REFERENCE_LABEL.search(collapsed):
        return None, True
    candidates: list[str] = []
    seen: set[str] = set()
    for match in _REFERENCE_LABEL.finditer(collapsed):
        token = match.group(1)
        if not _is_plausible_reference(token):
            return None, True
        key = token.casefold()
        if key not in seen:
            seen.add(key)
            candidates.append(token)
        if len(candidates) > 1:
            return None, True
    if not candidates:
        return None, False
    return candidates[0], False


def extract_confirmation_reference(
    text: object, *, observed_reference: object = None,
) -> str | None:
    """Extract one bounded, labelled reference bound to the confirmation text.

    A caller-supplied observed reference must be a plausible reference token and
    must match a single labelled reference in the text. Missing, generic,
    overlong, conflicting or unlabelled references fail closed.
    """
    collapsed = _bounded_text(text)
    if collapsed is None:
        return None
    labelled, invalid = _labelled_reference(collapsed)
    if invalid:
        return None
    if observed_reference is not None:
        if not _is_plausible_reference(observed_reference) or labelled is None:
            return None
        if labelled.casefold() != observed_reference.casefold():
            return None
        return observed_reference
    if labelled is None or not _is_plausible_reference(labelled):
        return None
    return labelled


def validate_confirmation_capture(
    record: object, *, observed_reference: object = None,
    allowed_url: Callable[[str], object] | None = None,
) -> dict | None:
    """Validate and return the four required captured confirmation fields.

    The timestamp must be an ISO-8601 instant with a timezone, the URL must be
    an allowed credential-free HTTP(S) URL without whitespace or control
    characters, the bounded text must contain a positive confirmation indicator
    and a labelled reference, and the reference number must be a plausible
    observed token bound to the labelled text reference. Any missing, malformed,
    generic, ambiguous or unsupported field fails closed.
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
            or confirmation_url != confirmation_url.strip()
            or any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7f
                   or char == "\\" for char in confirmation_url)):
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
    if (not _is_plausible_reference(reference)
            or not _is_plausible_reference(observed_reference)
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
    """Detect an indicator and extract a validated four-field capture from a page.

    The observed reference is mandatory and must match a single labelled
    reference in the bounded page text.
    """
    if not _is_plausible_reference(observed_reference):
        return None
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
