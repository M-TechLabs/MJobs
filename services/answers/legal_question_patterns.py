"""Bounded wording patterns for legally significant application questions.

These patterns are recognition hints only. A match sends the question to review
or requires an explicit profile mapping; it never supplies or infers an answer.
"""
from __future__ import annotations

import re


_AGE_BARE = r"(?:1[3-9]|[2-9][0-9]|sixteen|eighteen|twenty[-\s]?one)"
_AGE_NUMBER = rf"{_AGE_BARE}(?:\s*\(\d+\))?"
_EXPERIENCE_AFTER = r"(?!\s+(?:of\s+)?(?:[\w.+#/-]+\s+)*experience\b)"

# Age eligibility wording needs age context so ordinary numeric questions such
# as "over 18 years of experience" remain ordinary.
AGE_QUESTION = re.compile(
    rf"(?:"
    rf"(?:at\s+least|over|under|minimum\s+age(?:\s+requirement)?(?:\s+of)?|aged?)\s+{_AGE_NUMBER}"
    rf"(?=\s*(?:[?.!,;:]|$|years?\s*(?:[?.!,;:]|$|old|of\s+age|or\s+(?:older|over|above|more)|and\s+(?:over|older))|"
    rf"or\s+(?:older|over|above|more)|and\s+(?:over|older)|\+))"
    rf"|\b{_AGE_NUMBER}\s*\+\s*(?:years?\s*(?:old|of\s+age)|(?:or|and)\s+(?:older|over|above|more))\b"
    rf"|\b{_AGE_NUMBER}\s*\+\s*years?\b{_EXPERIENCE_AFTER}"
    rf"|\b{_AGE_NUMBER}\s*\+(?!\s*years?\b)"
    rf"|\b{_AGE_NUMBER}\s+years?\s*(?:old|of\s+age)\b"
    rf"|\b{_AGE_NUMBER}\s+years?\s+(?:(?:or|and)\s+)?(?:older|over|above|more)\b{_EXPERIENCE_AFTER}"
    rf"|\b{_AGE_NUMBER}\s+(?:or|and)\s+(?:older|over|above|more)\b"
    rf"(?!\s*(?:years?|of)\b){_EXPERIENCE_AFTER}"
    rf"|\b(?:are|is)\s+(?:you\s+|the\s+applicant\s+)?{_AGE_BARE}\b"
    rf"{_EXPERIENCE_AFTER}"
    rf"(?=\s*(?:[?.!,;:]|$|\b(?:years?|or|and)\b))"
    rf")",
    re.IGNORECASE,
)

_ATTESTATION_VERB = (
    r"(?:certif(?:y|ies|ying|ied|ication)|attest(?:s|ed|ing|ation)?|"
    r"affirm(?:s|ed|ing|ation)?|acknowledg(?:e|es|ed|ing)|"
    r"confirm(?:s|ed|ing)?|swear(?:s|ing)?|under\s+penalty(?:\s+of\s+perjury)?|affidavit)"
)
_ATTESTATION_SUBJECT = (
    r"(?:information|application|answers?|responses?|statements?|details?|declarations?)"
)
_ATTESTATION_QUALITY = (
    r"(?:true|accurate|correct|truthful|complete|not\s+false|no\s+omissions?)"
)

# Truthfulness/completeness attestations are legal certifications. Generic
# confirmation questions without truth/completeness wording stay ordinary.
CERTIFICATION_QUESTION = re.compile(
    rf"(?:"
    rf"{_ATTESTATION_VERB}\b[^?.!]{{0,160}}\b{_ATTESTATION_SUBJECT}\b[^?.!]{{0,120}}"
    rf"\b(?:is|are|was|were|be)?\s*{_ATTESTATION_QUALITY}\b"
    rf"|{_ATTESTATION_VERB}\b[^?.!]{{0,120}}\b{_ATTESTATION_QUALITY}\b"
    rf"(?:\s+and\s+\b{_ATTESTATION_QUALITY}\b)?\s+{_ATTESTATION_SUBJECT}\b"
    rf"|\b{_ATTESTATION_SUBJECT}\b[^?.!]{{0,120}}\b{_ATTESTATION_QUALITY}\b"
    rf"[^?.!]{{0,120}}\b{_ATTESTATION_VERB}\b"
    rf"|\b{_ATTESTATION_SUBJECT}\b[^?.!]{{0,120}}\b(?:true|accurate|correct|truthful|complete)\b"
    rf"\s+and\s+\b(?:complete|correct|accurate|true|truthful)\b"
    rf")",
    re.IGNORECASE,
)


def matches_legal_question_wording(value: object) -> bool:
    """Return True when bounded legal/age/attestation wording is recognized."""
    return isinstance(value, str) and bool(
        AGE_QUESTION.search(value) or CERTIFICATION_QUESTION.search(value)
    )
