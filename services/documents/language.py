"""Explicit language metadata for generated materials; never translates source text."""

import re

_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")


def document_language_metadata(source_language: str, document_language: str) -> dict[str, str]:
    """Validate and return explicit BCP 47 style language declarations."""
    values = {
        "source_language": source_language,
        "document_language": document_language,
    }
    for field, value in values.items():
        if not isinstance(value, str) or not _LANGUAGE_TAG.fullmatch(value):
            raise ValueError(f"{field} must be a valid language tag")
    return {field: value.lower() for field, value in values.items()}
