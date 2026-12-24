"""Deterministic review-only producer of generated factual answer proposals.

The producer composes answer text only from cited, verified, user-approved fact
texts. It never saves, approves, exports, fills, or submits anything. A proposal
requires review until the user has approved that exact text for this question.
"""
from __future__ import annotations

import math
import re

from services.documents.answer_confidence import (
    apply_tier_threshold,
    generated_factual_confidence,
    unknown_confidence,
)
from services.documents.answer_approvals import is_answer_approved


_QUESTION = re.compile(r"[A-Za-z0-9]+")
_STOP_WORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "did", "do", "does",
    "for", "from", "have", "has", "how", "i", "in", "is", "it", "my", "of", "on",
    "or", "please", "that", "the", "this", "to", "was", "were", "what", "when",
    "where", "which", "who", "why", "with", "would", "you", "your",
})
_MAX_PROPOSAL_FACTS = 3


def _tokens(value):
    return {token for token in _QUESTION.findall(value.lower())
            if len(token) > 1 and token not in _STOP_WORDS}


def _related(left, right):
    if left == right:
        return True
    if len(left) < 4 or len(right) < 4:
        return False
    shorter = min(len(left), len(right))
    return (left.startswith(right) or right.startswith(left)) and shorter >= 4


def _eligible_fact_rows(profile_facts, minimum_fact_confidence):
    rows = []
    if not isinstance(profile_facts, (list, tuple)):
        return rows
    for row in profile_facts:
        if not isinstance(row, dict):
            continue
        fact_id = row.get("fact_id", row.get("id"))
        text, source, confidence = row.get("text"), row.get("source"), row.get("confidence")
        if (not isinstance(fact_id, str) or not fact_id.strip()
                or not isinstance(text, str) or not text.strip()
                or not isinstance(source, str) or not source.strip()
                or row.get("verified") is not True or row.get("user_approved") is not True
                or row.get("requires_review") is True
                or row.get("allowed_for_auto_use") is False
                or isinstance(confidence, bool)
                or not isinstance(confidence, (int, float))
                or not math.isfinite(confidence)
                or not minimum_fact_confidence <= confidence <= 100):
            continue
        rows.append(row)
    return rows


def _relevant_facts(question, profile_facts, minimum_fact_confidence):
    question_tokens = _tokens(question)
    if not question_tokens:
        return []
    scored = []
    for index, row in enumerate(_eligible_fact_rows(profile_facts, minimum_fact_confidence)):
        fact_tokens = _tokens(row["text"])
        overlap = sum(1 for left in question_tokens
                      if any(_related(left, right) for right in fact_tokens))
        if overlap > 0:
            scored.append((-overlap, index, row))
    scored.sort(key=lambda item: (item[0], item[1]))
    selected = []
    seen_ids = set()
    for _overlap, _index, row in scored:
        fact_id = row.get("fact_id", row.get("id"))
        if fact_id in seen_ids:
            continue
        seen_ids.add(fact_id)
        selected.append(row)
        if len(selected) >= _MAX_PROPOSAL_FACTS:
            break
    return selected


def _compose_fact_texts(fact_texts):
    combined = fact_texts[0].strip()
    for text in fact_texts[1:]:
        clean = text.strip()
        separator = " " if combined.endswith((".", "!", ";")) else ". "
        combined = f"{combined}{separator}{clean}"
    return combined


def _proposal(confidence, *, text=None, fact_ids=None, generated=False, approved=False):
    return {
        "text": text,
        "fact_ids": list(fact_ids or []),
        "source": "Generated from approved profile facts" if generated else None,
        "review_required": not approved,
        "approved": approved,
        "generated": generated,
        "answer_confidence": confidence,
    }


def propose_generated_factual_answer(question, profile_facts, policy=None,
                                     fact_ids=None, approvals=(), field_type=None):
    """Compose a review-only factual answer proposal from approved facts.

    Supplying ``fact_ids`` cites exactly those facts; otherwise up to three
    approved facts with question-token overlap are selected deterministically.
    The composed response is rescored by ``generated_factual_confidence`` and
    must meet the configured GENERATED_FACTUAL tier threshold.
    """
    from services.answers.review import is_review_sensitive_question

    minimum_fact_confidence = 80
    if isinstance(policy, dict):
        configured = policy.get("minimum_saved_answer_confidence", 80)
        if type(configured) is int and 80 <= configured <= 100:
            minimum_fact_confidence = configured
        else:
            raise ValueError("ANSWER_CONFIDENCE_POLICY_INVALID")
    if (not isinstance(question, str) or not question.strip()
            or len(question) > 2000):
        return _proposal(unknown_confidence("QUESTION_MISSING"))
    if is_review_sensitive_question(question):
        return _proposal(unknown_confidence("SENSITIVE_QUESTION"))
    from services.documents.answer_auto_reuse import is_auto_reuse_question
    if not is_auto_reuse_question(question, field_type):
        return _proposal(unknown_confidence("REVIEW_REQUIRED"))
    if not isinstance(profile_facts, (list, tuple)):
        return _proposal(unknown_confidence("EVIDENCE_MISSING"))

    if fact_ids is not None:
        if (not isinstance(fact_ids, (list, tuple)) or not fact_ids
                or len(fact_ids) > 20
                or any(not isinstance(fact_id, str) or not fact_id.strip()
                       or len(fact_id) > 128 for fact_id in fact_ids)
                or len(set(fact_ids)) != len(fact_ids)):
            return _proposal(unknown_confidence("EVIDENCE_MISSING"))
        rows = []
        for fact_id in fact_ids:
            matches = [row for row in profile_facts
                       if isinstance(row, dict)
                       and row.get("fact_id", row.get("id")) == fact_id]
            if len(matches) != 1:
                return _proposal(unknown_confidence("EVIDENCE_UNRESOLVED"))
            rows.append(matches[0])
    else:
        rows = _relevant_facts(question, profile_facts, minimum_fact_confidence)
        if not rows:
            return _proposal(unknown_confidence("NO_MATCHING_APPROVED_FACTS"))

    selected_ids = [row.get("fact_id", row.get("id")) for row in rows]
    texts = [row.get("text") for row in rows]
    if any(not isinstance(text, str) or not text.strip() for text in texts):
        return _proposal(unknown_confidence("EVIDENCE_UNRESOLVED"))
    response = _compose_fact_texts(texts)
    if len(response) > 4000:
        return _proposal(unknown_confidence("RESPONSE_TOO_LONG"))

    confidence = generated_factual_confidence(
        question, response, selected_ids, profile_facts,
        minimum_fact_confidence=minimum_fact_confidence)
    if confidence.get("tier") != "GENERATED_FACTUAL":
        return _proposal(confidence)
    accepted = apply_tier_threshold(
        confidence, policy, "CONFIGURED_TIER_THRESHOLD_NOT_MET")
    if accepted.get("tier") != "GENERATED_FACTUAL":
        return _proposal(accepted)
    return _proposal(accepted, text=response, fact_ids=selected_ids, generated=True,
                     approved=is_answer_approved(approvals, question, response, selected_ids))
