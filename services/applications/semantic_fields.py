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
_BOUNDARY_GAP = r"\s*"


def _normalize(value: str) -> str:
    # Keep the Python and browser boundary/diacritic rules identical.
    value = _COMBINING_MARKS.sub("", unicodedata.normalize("NFKD", value))
    return _NORMALIZE.sub(" ", value.lower()).strip()


def _split_camel_match(match) -> str:
    first = match.group(1) or match.group(3)
    second = match.group(2) or match.group(4)
    return f"{first} {second}"


def _boundary_tolerant_source(source: str) -> str:
    """Rewrite one taxonomy regex to tolerate rendered boundaries.

    Normalized context keeps one space at each rendered boundary. This
    companion pattern inserts an optional whitespace gap between every
    consuming regex element, so a term split at any number of boundaries
    still matches while its start and end word boundaries remain anchored to
    the normalized text. The original pattern is matched separately.
    """
    output = []
    consuming = False
    index = 0
    length = len(source)

    def separate():
        if consuming:
            output.append(_BOUNDARY_GAP)

    while index < length:
        char = source[index]
        if char.isspace():
            output.append(_BOUNDARY_GAP)
            consuming = False
            index += 1
            continue
        if char == "\\":
            if index + 1 >= length:
                raise re.error("dangling escape in taxonomy pattern")
            escaped = source[index + 1]
            if escaped in "bB":
                output.append("\\" + escaped)
                consuming = False
            elif escaped in "AZz":
                raise re.error("unsupported taxonomy pattern anchor")
            else:
                separate()
                output.append("\\" + escaped)
                consuming = True
            index += 2
            continue
        if char == "[":
            end = index + 1
            if end < length and source[end] == "^":
                end += 1
            if end < length and source[end] == "]":
                end += 1
            while end < length:
                if source[end] == "\\":
                    end += 2
                    continue
                if source[end] == "]":
                    break
                end += 1
            if end >= length:
                raise re.error("unterminated taxonomy character class")
            separate()
            output.append(source[index:end + 1])
            consuming = True
            index = end + 1
            continue
        if char == "(":
            if source.startswith("(?", index) and not source.startswith("(?:", index):
                raise re.error("unsupported taxonomy group")
            separate()
            if source.startswith("(?:", index):
                output.append("(?:")
                index += 3
            else:
                output.append("(")
                index += 1
            consuming = False
            continue
        if char == "|":
            output.append("|")
            consuming = False
            index += 1
            continue
        if char == ")":
            output.append(")")
            consuming = True
            index += 1
            continue
        if char in "?*+":
            output.append(char)
            index += 1
            continue
        if char == "{":
            end = source.find("}", index)
            if end < 0:
                raise re.error("unterminated taxonomy quantifier")
            output.append(source[index:end + 1])
            index = end + 1
            continue
        if char == ".":
            separate()
            output.append(".")
            consuming = True
            index += 1
            continue
        if char in "^$":
            output.append(char)
            consuming = False
            index += 1
            continue
        separate()
        output.append(re.escape(char))
        consuming = True
        index += 1
    return "".join(output)


def _compile_boundary_tolerant(source: str) -> re.Pattern:
    return re.compile(_boundary_tolerant_source(source), re.IGNORECASE)


def _alias_body(alias: str) -> str:
    characters = [character for character in alias if character != " "]
    if not characters:
        raise re.error("empty taxonomy alias")
    return _BOUNDARY_GAP.join(re.escape(character) for character in characters)


def _compile_alias(alias: str) -> re.Pattern:
    return re.compile(r"\b" + _alias_body(alias) + r"\b", re.IGNORECASE)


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
            "credential_boundary": _compile_boundary_tolerant(
                context["credential_pattern"]),
            "sensitive_boundary": _compile_boundary_tolerant(
                context["sensitive_pattern"]),
        }
    except (re.error, ValueError) as error:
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
try:
    _SENSITIVE_ALIAS_PATTERN = (
        re.compile(
            r"\b(?:" + "|".join(
                _alias_body(alias)
                for alias in sorted(_SENSITIVE_ALIASES, key=len, reverse=True)
            ) + r")\b",
            re.IGNORECASE,
        )
        if _SENSITIVE_ALIASES else None
    )
    _FIELD_ALIAS_PATTERNS = tuple(
        (
            item["id"],
            tuple(
                (alias, _compile_alias(alias))
                for alias in dict.fromkeys(item["aliases"])
                if alias
            ),
        )
        for item in _FIELDS.values()
    )
except re.error as error:
    raise RuntimeError("The semantic form field taxonomy contains an invalid alias") from error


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


def _matches_context_policy(kind: str, text: str) -> bool:
    """Match normal context and context split at any rendered boundary."""
    return bool(
        _CONTEXT_POLICY[kind].search(text)
        or _CONTEXT_POLICY[f"{kind}_boundary"].search(text)
    )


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
    if _matches_context_policy("credential", text):
        return "CREDENTIAL"
    if declared == "SENSITIVE" or _matches_context_policy("sensitive", text):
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
        if (text and _SENSITIVE_ALIAS_PATTERN is not None
                and _SENSITIVE_ALIAS_PATTERN.search(text)):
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
        candidates = []
        for field_id, alias_patterns in _FIELD_ALIAS_PATTERNS:
            for alias, pattern in alias_patterns:
                for match in pattern.finditer(text):
                    # Compact camel/identifier text must not promote a
                    # multi-word alias that main only matched with word
                    # spacing. Single-word aliases and any match spanning a
                    # rendered-boundary space remain eligible.
                    if " " in alias and " " not in text[match.start():match.end()]:
                        continue
                    candidates.append((field_id, match.start(), match.end()))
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
