"""Strict, bounded parsing for untrusted AI-produced structured results."""

from __future__ import annotations

import json
import math
from typing import TypeVar

from pydantic import BaseModel, ConfigDict
from pydantic.errors import PydanticUserError


MAX_STRUCTURED_OUTPUT_CHARACTERS = 100_000
_ERROR_CODES = {
    "AI_STRUCTURED_OUTPUT_INVALID",
    "AI_STRUCTURED_PROVIDER_FAILED",
    "AI_STRUCTURED_OUTPUT_TOO_LARGE",
    "AI_STRUCTURED_OUTPUT_UNSUPPORTED",
    "AI_STRUCTURED_SCHEMA_INVALID",
}
ResultT = TypeVar("ResultT", bound="StrictAIResult")


class StrictAIResult(BaseModel):
    """Base for AI result schemas: strict values and no undeclared fields."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class StructuredOutputError(ValueError):
    """Safe structured-output failure that never contains model output details."""

    def __init__(self, code: str) -> None:
        safe_code = code if code in _ERROR_CODES else "AI_STRUCTURED_OUTPUT_INVALID"
        self.code = safe_code
        super().__init__(safe_code)


def _require_result_model(result_model: object) -> type[StrictAIResult]:
    if (not isinstance(result_model, type)
            or not issubclass(result_model, StrictAIResult)
            or result_model is StrictAIResult
            or result_model.model_config.get("strict") is not True
            or result_model.model_config.get("extra") != "forbid"):
        raise StructuredOutputError("AI_STRUCTURED_SCHEMA_INVALID")
    return result_model


def _schema_is_closed(value: object) -> bool:
    if isinstance(value, dict):
        schema_type = value.get("type")
        if ((schema_type == "object"
             or isinstance(schema_type, list) and "object" in schema_type)
                and value.get("additionalProperties") is not False):
            return False
        return all(_schema_is_closed(child) for child in value.values())
    if isinstance(value, list):
        return all(_schema_is_closed(child) for child in value)
    return True


def output_schema_for(result_model: object) -> dict[str, object]:
    """Return a schema only for an explicitly strict MJobs result model."""

    model = _require_result_model(result_model)
    try:
        schema = model.model_json_schema()
    except (TypeError, ValueError, PydanticUserError, RecursionError):
        raise StructuredOutputError("AI_STRUCTURED_SCHEMA_INVALID") from None
    if not _schema_is_closed(schema):
        raise StructuredOutputError("AI_STRUCTURED_SCHEMA_INVALID")
    return schema


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ValueError("non-standard JSON constant")


def _parse_finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON number")
    return number


def _reject_isolated_surrogates(value: object) -> None:
    """Reject strings that cannot be encoded as valid Unicode scalar values."""
    if isinstance(value, str):
        if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
            raise ValueError("isolated Unicode surrogate")
    elif isinstance(value, dict):
        for key, child in value.items():
            _reject_isolated_surrogates(key)
            _reject_isolated_surrogates(child)
    elif isinstance(value, list):
        for child in value:
            _reject_isolated_surrogates(child)


def parse_structured_output(raw: object, result_model: object) -> ResultT:
    """Parse one bounded JSON object into a strict typed result, failing closed."""

    model = _require_result_model(result_model)
    output_schema_for(model)
    if not isinstance(raw, str):
        raise StructuredOutputError("AI_STRUCTURED_OUTPUT_INVALID")
    if len(raw) > MAX_STRUCTURED_OUTPUT_CHARACTERS:
        raise StructuredOutputError("AI_STRUCTURED_OUTPUT_TOO_LARGE")
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object,
                           parse_constant=_reject_constant,
                           parse_float=_parse_finite_float)
        _reject_isolated_surrogates(value)
        if not isinstance(value, dict):
            raise ValueError("expected JSON object")
        return model.model_validate(value, strict=True)
    except Exception:
        raise StructuredOutputError("AI_STRUCTURED_OUTPUT_INVALID") from None


class JobParsingResult(StrictAIResult):
    """Canonical synthetic contract for bounded, explicit job field extraction."""
    title: str
    company: str
    location: str
    salary_min: int | None
    salary_max: int | None
    salary_currency: str | None
    requirements: list[str]


class JobScoreResult(StrictAIResult):
    """Canonical schema for AI job scoring evaluations."""
    score: int
    category: str
    rationale: str


class RequirementClassificationResult(StrictAIResult):
    """Canonical schema for requirement strength extraction."""
    requirement: str
    classification: str
    confidence: float


class CompanySummaryResult(StrictAIResult):
    """Canonical schema for source-grounded company summaries."""
    company_name: str
    industry: str
    summary: str
    key_signals: list[str]


CANONICAL_SCHEMAS: dict[str, type[StrictAIResult]] = {
    "job_parsing": JobParsingResult,
    "job_score": JobScoreResult,
    "requirement_classification": RequirementClassificationResult,
    "company_summary": CompanySummaryResult,
}


def get_canonical_schemas() -> dict[str, dict[str, object]]:
    """Return JSON Schema definitions for all canonical structured output models."""
    return {
        name: output_schema_for(model)
        for name, model in CANONICAL_SCHEMAS.items()
    }


def validate_structured_payload(raw: str, schema_name: str) -> dict[str, object]:
    """Validate untrusted raw JSON against a canonical schema safely without leaking details."""
    model = CANONICAL_SCHEMAS.get(schema_name)
    if model is None:
        return {"valid": False, "error_code": "AI_STRUCTURED_SCHEMA_INVALID", "parsed": None}
    try:
        parsed = parse_structured_output(raw, model)
        return {"valid": True, "error_code": None, "parsed": parsed.model_dump()}
    except StructuredOutputError as error:
        return {"valid": False, "error_code": error.code, "parsed": None}


__all__ = [
    "CANONICAL_SCHEMAS",
    "CompanySummaryResult",
    "JobParsingResult",
    "JobScoreResult",
    "MAX_STRUCTURED_OUTPUT_CHARACTERS",
    "RequirementClassificationResult",
    "StrictAIResult",
    "StructuredOutputError",
    "get_canonical_schemas",
    "output_schema_for",
    "parse_structured_output",
    "validate_structured_payload",
]
