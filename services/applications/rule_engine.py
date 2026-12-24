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

from dataclasses import dataclass

from packages.domain.application_rules import (
    EXPERIENCE_LEVELS, NUMERIC_OPS as _NUMERIC_OPS, RuleConfigurationError,
    is_finite_number as _number, validate_rules,
)
from services.applications.eligibility import evaluate_salary_minimum

RULE_FACT_UNKNOWN = "RULE_FACT_UNKNOWN"
RULE_FACT_MALFORMED = "RULE_FACT_MALFORMED"
RULE_FAILED = "RULE_FAILED"

_COMPARISONS = {
    "gte": lambda a, b: a >= b,
    "gt": lambda a, b: a > b,
    "lte": lambda a, b: a <= b,
    "lt": lambda a, b: a < b,
}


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


def _check(rule: dict, fact) -> tuple[bool, str | None]:
    op, value = rule["op"], rule.get("value")
    if op == "salary_minimum":
        return evaluate_salary_minimum(fact, value)
    if op in _NUMERIC_OPS:
        if not _number(fact):
            return False, RULE_FACT_MALFORMED
        return (True, None) if _COMPARISONS[op](fact, value) else (False, RULE_FAILED)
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
