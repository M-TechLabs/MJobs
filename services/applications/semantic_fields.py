"""Versioned semantic field mapping shared with browser-side form tooling."""
from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path

_TAXONOMY_PATH = Path(__file__).resolve().parents[2] / "contracts" / "semantic_field_taxonomy.v1.json"
_SCHEMA = "mjobs.semantic-field-taxonomy"
_VERSION = 1
_NORMALIZE = re.compile(r"[^a-z0-9]+")
_COMBINING_MARKS = re.compile(r"[\u0300-\u036f]")
_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])|([A-Z]+)([A-Z][a-z])")
_MAX_CONTEXT_CHARACTERS = 500
_SOURCES = (
    "labels", "label", "name", "id", "placeholder", "aria_label", "ariaLabel",
    "nearby_text", "nearbyText", "section_heading", "sectionHeading",
    "fieldset_legend", "fieldsetLegend",
)


def _normalize(value: str) -> str:
    # Keep the Python and browser boundary/diacritic rules identical.
    value = _COMBINING_MARKS.sub("", unicodedata.normalize("NFKD", value))
    return _NORMALIZE.sub(" ", value.lower()).strip()


def _split_camel_match(match) -> str:
    first = match.group(1) or match.group(3)
    second = match.group(2) or match.group(4)
    return f"{first} {second}"


def _load_taxonomy():
    try:
        raw = json.loads(_TAXONOMY_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError("The semantic form field taxonomy is unavailable") from error
    if (not isinstance(raw, dict) or raw.get("schema") != _SCHEMA
            or raw.get("version") != _VERSION or not isinstance(raw.get("fields"), list)):
        raise RuntimeError("The semantic form field taxonomy has an unsupported version")
    offline_policy = raw.get("offline_policy")
    if (not isinstance(offline_policy, dict)
            or offline_policy.get("opt_in_required") is not True
            or offline_policy.get("verified_entries_only") is not True
            or any(not isinstance(offline_policy.get(key), int) or offline_policy[key] < 1
                   for key in ("max_cache_entries", "max_cache_bytes", "max_value_characters", "max_age_seconds"))):
        raise RuntimeError("The semantic form field taxonomy has an invalid offline policy")
    context = raw.get("context_safety")
    if (not isinstance(context, dict)
            or not isinstance(context.get("credential_input_types"), list)
            or not context["credential_input_types"]
            or any(not isinstance(value, str) or not value.strip()
                   for value in context["credential_input_types"])
            or any(not isinstance(context.get(key), str) or not context[key]
                   for key in ("credential_pattern", "sensitive_pattern"))):
        raise RuntimeError("The semantic form field taxonomy has an invalid context policy")
    try:
        context_policy = {
            "credential_input_types": frozenset(
                value.lower() for value in context["credential_input_types"]
            ),
            "credential": re.compile(context["credential_pattern"], re.IGNORECASE),
            "sensitive": re.compile(context["sensitive_pattern"], re.IGNORECASE),
        }
    except re.error as error:
        raise RuntimeError("The semantic form field taxonomy has an invalid context policy") from error
    fields = {}
    for item in raw["fields"]:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or item["id"] in fields or item.get("classification") not in {"standard", "sensitive"}
                or not isinstance(item.get("offline_allowed"), bool)
                or not isinstance(item.get("aliases"), list)
                or any(not isinstance(alias, str) or not alias.strip() for alias in item["aliases"])
                or (item["offline_allowed"] and item["classification"] != "standard")):
            raise RuntimeError("The semantic form field taxonomy contains an invalid field")
        aliases = tuple(_normalize(alias) for alias in item["aliases"])
        fields[item["id"]] = {
            "id": item["id"],
            "classification": item["classification"],
            "offline_allowed": item["offline_allowed"],
            "aliases": aliases,
        }
    if not fields:
        raise RuntimeError("The semantic form field taxonomy is empty")
    return fields, context_policy


_FIELDS, _CONTEXT_POLICY = _load_taxonomy()
_SENSITIVE_ALIASES = tuple(sorted({
    alias
    for item in _FIELDS.values()
    if item["classification"] == "sensitive"
    for alias in item["aliases"]
    if alias
}))


def semantic_contract_version() -> int:
    return _VERSION


def _metadata_values(metadata: Mapping) -> list[str]:
    values = []
    for source in _SOURCES:
        value = metadata.get(source)
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, (list, tuple)):
            values.extend(item for item in value if isinstance(item, str))
    return values


def _context_pattern_matches(pattern: re.Pattern, text: str) -> bool:
    """Match normal context and context split at one rendered-text boundary.

    Static HTML can put a line break or comment between the pieces of a
    sensitive term. The context collector represents that boundary as one
    space, so test each single-space join while preserving all other word
    boundaries for the existing taxonomy regex.
    """
    if pattern.search(text):
        return True
    start = 0
    while True:
        boundary = text.find(" ", start)
        if boundary < 0:
            return False
        if (boundary > 0 and boundary + 1 < len(text)
                and pattern.search(text[:boundary] + text[boundary + 1:])):
            return True
        start = boundary + 1


def semantic_context_sensitivity(metadata: Mapping) -> str:
    """Classify the entire control context before offering a semantic match."""
    if (not isinstance(metadata, Mapping) or metadata.get("unsafe_text_context") is True
            or metadata.get("unsafeTextContext") is True or metadata.get("ambiguous") is True):
        return "UNKNOWN"
    declared = metadata.get("sensitivity", "STANDARD")
    if not isinstance(declared, str) or declared not in {"STANDARD", "SENSITIVE", "CREDENTIAL"}:
        return "UNKNOWN"
    if declared == "CREDENTIAL" or any(
        isinstance(metadata.get(key), str)
        and metadata[key].strip().lower() in _CONTEXT_POLICY["credential_input_types"]
        for key in ("input_type", "inputType", "type")
    ):
        return "CREDENTIAL"
    values = _metadata_values(metadata)
    options = metadata.get("options", [])
    if not isinstance(options, (list, tuple)):
        return "UNKNOWN"
    for option in options:
        if isinstance(option, str):
            values.append(option)
        elif isinstance(option, Mapping) and isinstance(option.get("label"), str):
            values.append(option["label"])
        else:
            return "UNKNOWN"
    # Split camelCase before lowercasing so "passwordHint" or "applicantSSN"
    # reach the same word-boundary review patterns as their separated forms.
    # Per-value bound in Unicode code points, matching form_analysis.MAX_METADATA_LENGTH.
    # Oversized context cannot be reviewed fully, so it fails closed.
    if any(len(value) > _MAX_CONTEXT_CHARACTERS for value in values):
        return "UNKNOWN"
    text = _normalize(_CAMEL_BOUNDARY.sub(_split_camel_match, " ".join(values)))
    if _context_pattern_matches(_CONTEXT_POLICY["credential"], text):
        return "CREDENTIAL"
    if declared == "SENSITIVE" or _context_pattern_matches(
            _CONTEXT_POLICY["sensitive"], text):
        return "SENSITIVE"
    return "STANDARD"


def metadata_contains_sensitive_taxonomy_alias(metadata: Mapping) -> bool:
    """Detect sensitive taxonomy aliases in bounded metadata values.

    This is used only when merging the non-authoritative static context sources
    so an extra conflicting context alias cannot erase a sensitive signal.
    """
    if not isinstance(metadata, Mapping):
        return False
    values = list(_metadata_values(metadata))
    options = metadata.get("options", [])
    if isinstance(options, (list, tuple)):
        for option in options:
            if isinstance(option, str):
                values.append(option)
            elif isinstance(option, Mapping) and isinstance(option.get("label"), str):
                values.append(option["label"])
    for value in values:
        if not isinstance(value, str):
            continue
        text = _normalize(_CAMEL_BOUNDARY.sub(_split_camel_match, value))
        padded = f" {text} "
        if any(f" {alias} " in padded for alias in _SENSITIVE_ALIASES):
            return True
    return False


def map_semantic_field(metadata: Mapping) -> dict | None:
    """Map safe control metadata to one unambiguous taxonomy entry."""
    sensitivity = semantic_context_sensitivity(metadata)
    if sensitivity not in {"STANDARD", "SENSITIVE"}:
        return None
    matches = set()
    for value in _metadata_values(metadata):
        text = _normalize(value)
        if not text:
            continue
        padded = f" {text} "
        candidates = []
        for item in _FIELDS.values():
            for alias in item["aliases"]:
                needle = f" {alias} "
                start = padded.find(needle)
                while start >= 0:
                    candidates.append((item["id"], start + 1, start + len(needle) - 1))
                    start = padded.find(needle, start + 1)
        # Only suppress a shorter alias contained in the same phrase (e.g.
        # "address" inside "email address"). Separate concepts stay ambiguous.
        furthest_start, furthest_end = -1, -1
        for field_id, start, end in sorted(candidates, key=lambda span: (span[1], -span[2])):
            if end > furthest_end or (start == furthest_start and end == furthest_end):
                matches.add(field_id)
            if end > furthest_end:
                furthest_start, furthest_end = start, end
    if len(matches) != 1:
        return None
    field = _FIELDS[next(iter(matches))]
    if sensitivity == "SENSITIVE" and field["classification"] != "sensitive":
        return None
    return field
