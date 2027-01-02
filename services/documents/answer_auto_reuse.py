"""Compatibility shims for the retired safe-question auto-reuse allowlist.

Decision: always ask for review; never automatically reuse an approved, saved
or generated answer (MJ-REQ-105).  No question template, fixed structured slot
or safe-answer classifier authorizes automatic reuse.  Saved-answer suggestions
remain advisory, but every consumer must bring them back as review-required.

These helpers are retained only so legacy imports fail closed.  They never
return an allowlisted question or safe reusable answer.
"""
from __future__ import annotations


def classify_auto_reuse_question(question, field_type=None):
    """No question is auto-reusable; every answer requires review."""
    return None


def is_auto_reuse_question(question, field_type=None):
    """No question is auto-reusable; every answer requires review."""
    return False


def is_safe_auto_reuse_answer(question, answer_text, field_type=None):
    """No answer is auto-reusable; every answer requires review."""
    return False


def is_automatic_question_allowed(question, field_type=None):
    """No question is auto-reusable; every answer requires review."""
    return False


def is_automatic_fact_allowed(fact_text):
    """No fact text authorizes automatic use; every answer requires review."""
    return False
