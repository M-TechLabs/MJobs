"""Profile-owned automatic-application rule schema and validation (MJ-REQ-149).

Pure and dependency-light so both the rule engine and persisted profile
preferences share one strict definition of a valid rule set.
"""
from __future__ import annotations

import math
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

EXPERIENCE_LEVELS = ("INTERNSHIP", "ENTRY", "JUNIOR", "ASSOCIATE", "MID", "SENIOR",
                     "LEAD", "MANAGER", "DIRECTOR", "EXECUTIVE")
NUMERIC_OPS = frozenset({"gte", "gt", "lte", "lt"})
OPS = NUMERIC_OPS | {"eq", "ne", "is_true", "is_false", "in", "not_in",
                     "level_below", "salary_minimum"}
NO_VALUE_OPS = frozenset({"is_true", "is_false"})
MAX_RULES = 50
RULE_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
_RULE_ID = re.compile(RULE_ID_PATTERN)


class RuleConfigurationError(ValueError):
    """Raised for invalid rule definitions; configuration must never be guessed."""


def is_finite_number(value) -> bool:
    if not (isinstance(value, (int, float)) and not isinstance(value, bool)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _has_non_finite(value) -> bool:
    """True when NaN or an infinity appears anywhere inside a rule value."""
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_has_non_finite(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_non_finite(item) for item in value)
    return False


def validate_rules(rules) -> tuple[dict, ...]:
    """Validate and normalise a rule list; raises ``RuleConfigurationError``."""
    if not isinstance(rules, (list, tuple)) or not rules or len(rules) > MAX_RULES:
        raise RuleConfigurationError(f"rules must be a list of 1..{MAX_RULES} items")
    seen, clean = set(), []
    for rule in rules:
        if not isinstance(rule, dict):
            raise RuleConfigurationError("each rule must be an object")
        extra = set(rule) - {"id", "field", "op", "value", "allow_unknown"}
        if extra:
            raise RuleConfigurationError(f"unknown rule keys: {sorted(extra)}")
        rid, field, op = rule.get("id"), rule.get("field"), rule.get("op")
        if not isinstance(rid, str) or not _RULE_ID.match(rid) or rid in seen:
            raise RuleConfigurationError("rule id must be a unique [A-Za-z0-9_-]{1,64} string")
        if not isinstance(field, str) or not field:
            raise RuleConfigurationError("rule field must be a non-empty string")
        if op not in OPS:
            raise RuleConfigurationError(f"unsupported op: {op!r}")
        allow_unknown = rule.get("allow_unknown", False)
        if not isinstance(allow_unknown, bool):
            raise RuleConfigurationError("allow_unknown must be a boolean")
        value = rule.get("value")
        if _has_non_finite(value):
            raise RuleConfigurationError("rule values must not contain NaN or Infinity")
        if op in NO_VALUE_OPS:
            if "value" in rule:
                raise RuleConfigurationError(f"op {op} takes no value")
        elif op in NUMERIC_OPS or op == "salary_minimum":
            if not is_finite_number(value) or (op == "salary_minimum" and value < 0):
                raise RuleConfigurationError(f"op {op} needs a finite numeric value")
        elif op in ("in", "not_in"):
            if not isinstance(value, (list, tuple)) or not value:
                raise RuleConfigurationError(f"op {op} needs a non-empty list")
            value = tuple(value)
        elif op == "level_below":
            if value not in EXPERIENCE_LEVELS:
                raise RuleConfigurationError("level_below needs a known experience level")
        elif "value" not in rule:
            raise RuleConfigurationError(f"op {op} needs a value")
        seen.add(rid)
        normal = {"id": rid, "field": field, "op": op, "allow_unknown": allow_unknown}
        if op not in NO_VALUE_OPS:
            normal["value"] = value
        clean.append(normal)
    return tuple(clean)


def normalized_rules(rules) -> tuple[dict, ...]:
    """Validate rules and return plain JSON-compatible dictionaries."""
    clean = validate_rules(rules)
    result = []
    for rule in clean:
        item = dict(rule)
        if isinstance(item.get("value"), tuple):
            item["value"] = list(item["value"])
        result.append(item)
    return tuple(result)


class ApplicationRuleSettings(BaseModel):
    """Strict stored rule set; empty disabled is the safe profile default."""

    model_config = ConfigDict(strict=True, extra="forbid")

    enabled: bool = False
    rules: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_RULES)

    @model_validator(mode="before")
    @classmethod
    def _normalize_rule_list(cls, value):
        if not isinstance(value, dict):
            return value
        rules = value.get("rules")
        if isinstance(rules, list) and rules:
            return {**value, "rules": list(normalized_rules(rules))}
        return value

    @model_validator(mode="after")
    def _require_rules_when_enabled(self):
        if self.enabled and not self.rules:
            raise ValueError("enabled application rules require at least one rule")
        return self
