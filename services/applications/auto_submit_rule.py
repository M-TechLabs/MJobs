"""Pure, fail-closed auto-submit rule evaluation (MJ-REQ-150).

Evaluates the declarative criteria from the requirement against caller-supplied
facts:

    match_score >= 92
    application_adapter_confidence >= 96
    required_questions_resolved == true
    sensitive_review_required == false
    captcha == false
    duplicate_application == false
    source_autosubmit_enabled == true

``application_adapter_confidence`` uses the existing 0-100 confidence scale;
the MJ-REQ-150 example value ``0.96`` means 96 on that scale.

All criteria are AND-combined and none allow unknown facts. Missing facts are
``RULE_FACT_UNKNOWN``; wrong types, booleans in numeric fields, non-finite
numbers and out-of-range numbers are ``RULE_FACT_MALFORMED``. Every outcome is
evaluated without short-circuiting so callers see the complete failure list.

This module is evaluation-only and side-effect free. An ``allowed`` result
means only that this rule's criteria are satisfied; it never grants, schedules
or performs a submission, and external submission remains OFF under the
existing admission, consent and policy gates. Submission admission consumes it
only as an additional refusal gate for an application whose saved automation
mode is ``AUTO_SUBMIT``; other modes keep the existing gates alone.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from services.applications.rule_engine import (
    RULE_FAILED,
    RULE_FACT_MALFORMED,
    RULE_FACT_UNKNOWN,
    RuleConfigurationError,
    RuleOutcome,
)

AUTO_SUBMIT_RULE_DENIED = "AUTO_SUBMIT_RULE_DENIED"
MINIMUM_MATCH_SCORE = 92
MINIMUM_APPLICATION_ADAPTER_CONFIDENCE = 96

# Ordered exactly as the MJ-REQ-150 example. Kinds are "score" (0..100),
# or "bool". Both numeric criteria use the existing 0-100 scale.
_CRITERIA = (
    ("match_score", "score", MINIMUM_MATCH_SCORE),
    ("application_adapter_confidence", "score",
     MINIMUM_APPLICATION_ADAPTER_CONFIDENCE),
    ("required_questions_resolved", "bool", True),
    ("sensitive_review_required", "bool", False),
    ("captcha", "bool", False),
    ("duplicate_application", "bool", False),
    ("source_autosubmit_enabled", "bool", True),
)


@dataclass(frozen=True)
class AutoSubmitRuleDecision:
    allowed: bool
    outcomes: tuple[RuleOutcome, ...]

    @property
    def failed(self) -> tuple[RuleOutcome, ...]:
        return tuple(o for o in self.outcomes if not o.passed)

    @property
    def reasons(self) -> tuple[str, ...]:
        if self.allowed:
            return ()
        return (AUTO_SUBMIT_RULE_DENIED, *(
            f"AUTO_SUBMIT_RULE_{o.rule_id}_{o.reason}" for o in self.failed))


def _finite_number(value) -> bool:
    if not (isinstance(value, (int, float)) and not isinstance(value, bool)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _check(fact, kind: str, expected) -> tuple[bool, str | None]:
    if kind == "bool":
        if type(fact) is not bool:
            return False, RULE_FACT_MALFORMED
        return (True, None) if fact is expected else (False, RULE_FAILED)
    upper = 100 if kind == "score" else 1
    if not _finite_number(fact) or not 0 <= fact <= upper:
        return False, RULE_FACT_MALFORMED
    return (True, None) if fact >= expected else (False, RULE_FAILED)


def evaluate_auto_submit_rule(facts) -> AutoSubmitRuleDecision:
    """Evaluate every MJ-REQ-150 criterion against ``facts`` without side effects."""
    if not isinstance(facts, dict):
        raise RuleConfigurationError("facts must be a mapping")
    outcomes = []
    for field, kind, expected in _CRITERIA:
        fact = facts.get(field)
        if field not in facts or fact is None:
            ok, reason = False, RULE_FACT_UNKNOWN
        else:
            ok, reason = _check(fact, kind, expected)
        outcomes.append(RuleOutcome(field, ok, reason))
    return AutoSubmitRuleDecision(all(o.passed for o in outcomes), tuple(outcomes))
