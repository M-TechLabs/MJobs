"""Pure automatic-application rule engine (MJ-REQ-149).

Evaluates a declarative, validated rule set against a plain facts mapping and
returns a deterministic decision. It performs no I/O, persistence, provider,
network or browser access, and it never grants submission authority: a result
of ``allowed`` only means every configured rule passed. Callers (for example
submission admission) must still apply their own gates.

Rule shape: ``{"id": str, "field": str, "op": str, "value": ..., "allow_unknown": bool}``.
Rule sets are AND-combined. A missing/``None`` fact fails closed unless the rule
sets ``allow_unknown`` (e.g. ``salary >= minimum OR salary unknown``).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

from services.applications.eligibility import evaluate_salary_minimum

# Ordered lowest to highest; matches the discovery vocabulary (UNKNOWN is not a level:
# it must reach the engine as a missing fact).
EXPERIENCE_LEVELS = ("INTERNSHIP", "ENTRY", "JUNIOR", "ASSOCIATE", "MID", "SENIOR",
                     "LEAD", "MANAGER", "DIRECTOR", "EXECUTIVE")

RULE_FACT_UNKNOWN = "RULE_FACT_UNKNOWN"
RULE_FACT_MALFORMED = "RULE_FACT_MALFORMED"
RULE_FAILED = "RULE_FAILED"

_NUMERIC_OPS = {
    "gte": lambda a, b: a >= b,
    "gt": lambda a, b: a > b,
    "lte": lambda a, b: a <= b,
    "lt": lambda a, b: a < b,
}
_OPS = frozenset(_NUMERIC_OPS) | {"eq", "ne", "is_true", "is_false", "in", "not_in",
                                  "level_below", "salary_minimum"}
_NO_VALUE_OPS = frozenset({"is_true", "is_false"})
_MAX_RULES = 50
_RULE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class RuleConfigurationError(ValueError):
    """Raised for invalid rule definitions; configuration must never be guessed."""


@dataclass(frozen=True)
class RuleOutcome:
    rule_id: str
    passed: bool
    reason: str | None


@dataclass(frozen=True)
class RuleDecision:
    allowed: bool
    outcomes: tuple[RuleOutcome, ...]

    @property
    def failed(self) -> tuple[RuleOutcome, ...]:
        return tuple(o for o in self.outcomes if not o.passed)


def _number(value) -> bool:
    if not (isinstance(value, (int, float)) and not isinstance(value, bool)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def validate_rules(rules) -> tuple[dict, ...]:
    """Validate and normalise a rule list; raises ``RuleConfigurationError``."""
    if not isinstance(rules, (list, tuple)) or not rules or len(rules) > _MAX_RULES:
        raise RuleConfigurationError(f"rules must be a list of 1..{_MAX_RULES} items")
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
        if op not in _OPS:
            raise RuleConfigurationError(f"unsupported op: {op!r}")
        allow_unknown = rule.get("allow_unknown", False)
        if not isinstance(allow_unknown, bool):
            raise RuleConfigurationError("allow_unknown must be a boolean")
        value = rule.get("value")
        if op in _NO_VALUE_OPS:
            if "value" in rule:
                raise RuleConfigurationError(f"op {op} takes no value")
        elif op in _NUMERIC_OPS or op == "salary_minimum":
            if not _number(value) or (op == "salary_minimum" and value < 0):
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
        if op not in _NO_VALUE_OPS:
            normal["value"] = value
        clean.append(normal)
    return tuple(clean)


def _check(rule: dict, fact) -> tuple[bool, str | None]:
    op, value = rule["op"], rule.get("value")
    if op == "salary_minimum":
        return evaluate_salary_minimum(fact, value)
    if op in _NUMERIC_OPS:
        if not _number(fact):
            return False, RULE_FACT_MALFORMED
        return (True, None) if _NUMERIC_OPS[op](fact, value) else (False, RULE_FAILED)
    if op in ("is_true", "is_false"):
        if not isinstance(fact, bool):
            return False, RULE_FACT_MALFORMED
        return (True, None) if fact is (op == "is_true") else (False, RULE_FAILED)
    if op == "level_below":
        if fact not in EXPERIENCE_LEVELS:
            return False, RULE_FACT_MALFORMED
        ok = EXPERIENCE_LEVELS.index(fact) < EXPERIENCE_LEVELS.index(value)
        return (True, None) if ok else (False, RULE_FAILED)
    if op == "in":
        ok = fact in value
    elif op == "not_in":
        ok = fact not in value
    elif op == "eq":
        ok = fact == value and type(fact) is type(value)
    else:  # ne
        ok = not (fact == value and type(fact) is type(value))
    return (True, None) if ok else (False, RULE_FAILED)


def evaluate_rules(rules, facts) -> RuleDecision:
    """Evaluate every rule (no short-circuit) against ``facts``; AND-combined."""
    clean = validate_rules(rules)
    if not isinstance(facts, dict):
        raise RuleConfigurationError("facts must be a mapping")
    outcomes = []
    for rule in clean:
        fact = facts.get(rule["field"])
        if fact is None:
            ok, reason = (True, None) if rule["allow_unknown"] else (False, RULE_FACT_UNKNOWN)
        else:
            ok, reason = _check(rule, fact)
        outcomes.append(RuleOutcome(rule["id"], ok, reason))
    return RuleDecision(all(o.passed for o in outcomes), tuple(outcomes))
