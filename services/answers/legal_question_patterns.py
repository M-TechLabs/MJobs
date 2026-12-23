"""Bounded wording patterns for legally significant application questions.

These patterns are recognition hints only. A match sends the question to review
or requires an explicit profile mapping; it never supplies or infers an answer.
"""
from __future__ import annotations

import re


_AGE_BARE = r"(?:1[3-9]|[2-9][0-9]|sixteen|eighteen|twenty[-\s]?one)"
_AGE_NUMBER = rf"{_AGE_BARE}(?:\s*\(\d+\))?"
_EXPERIENCE_AFTER = r"(?!\s+(?:of\s+)?(?:[\w.+#/-]+\s+)*experience\b)"
_AGE_PREFIX = (
    r"(?:at\s+least|over|under|older\s+than|younger\s+than|above|below|"
    r"(?:over|above|under|below)\s+the\s+age\s+of|"
    r"(?:reached|turned|attained)\s+(?:the\s+age\s+of\s+)?|"
    r"minimum\s+age(?:\s+requirement)?(?:\s+of)?|aged?)"
)

# Age eligibility wording needs age context so ordinary numeric questions such
# as "over 18 years of experience" remain ordinary.
AGE_QUESTION = re.compile(
    rf"(?:"
    rf"{_AGE_PREFIX}\s+{_AGE_NUMBER}"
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
    rf"|\b(?:of\s+)?legal\s+(?:working\s+)?age\b"
    rf"|\bminimum\s+(?:working|employment)\s+age\b"
    rf"|\b(?:meet|satisfy)\s+(?:the\s+)?(?:minimum\s+)?(?:legal\s+)?age\s+(?:requirement|criteria)\b"
    rf"|\b(?:are\s+you|is\s+the\s+applicant)\s+(?:a\s+)?minor\b"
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

_WORK_SUBJECT = r"(?:work(?:ing|ed|s)?|employment|employed|employ)"
_WORK_LEGAL = (
    r"(?:legally|lawfully|authorized|authorization|eligible|eligibility|"
    r"permitted|permission|allowed|unrestricted|"
    r"legal\s+(?:authorization|permission|rights?|eligibility|status))"
)
WORK_AUTHORIZATION_QUESTION = re.compile(
    rf"(?:\b(?:{_WORK_LEGAL})\b[^?.!]{{0,60}}\b{_WORK_SUBJECT}\b"
    rf"|\b{_WORK_SUBJECT}\b[^?.!]{{0,60}}\b(?:{_WORK_LEGAL})\b"
    rf"|\b(?:legally|lawfully)\s+(?:work(?:ing|ed|s)?|employ\w*)\b"
    rf"|\b(?:legal\s+)?rights?\s+to\s+work\b)",
    re.IGNORECASE,
)

SPONSORSHIP_QUESTION = re.compile(
    r"\b(?:sponsorship|sponsor(?:s|ed|ing)?\s+(?:(?:a|an|your)\s+)?(?:work\s+)?visa|"
    r"visa\s+(?:sponsorship|support|assistance|help)|"
    r"immigration\s+(?:support|assistance|sponsorship|help|paperwork|status|visa|services?)|"
    r"work\s+permit|"
    r"(?:support|assistance|help)\s+(?:with|for)\s+(?:your\s+)?(?:immigration|visa|work\s+permit))\b",
    re.IGNORECASE,
)

CRIMINAL_HISTORY_QUESTION = re.compile(
    r"\b(?:found\s+guilty|plead(?:ed)?\s+guilty|pled\s+guilty|plea\s+of\s+guilty|"
    r"guilty\s+of\s+(?:a\s+|any\s+)?(?:crime|felony|misdemeanor|offen[cs]e)|"
    r"criminal\s+(?:record|history|convictions?)|"
    r"conviction(?:s)?\s+(?:for|of)|"
    r"(?:committed|charged|accused|convicted)\b[^?.!]{0,40}\b(?:crime|felony|misdemeanor|offen[cs]e))\b",
    re.IGNORECASE,
)

NON_COMPETE_QUESTION = re.compile(
    r"\bnon[ -]?compet(?:e|ition|itive|ing)\b",
    re.IGNORECASE,
)


def matches_legal_question_wording(value: object) -> bool:
    """Return True when bounded legal/age/attestation wording is recognized."""
    return isinstance(value, str) and bool(
        AGE_QUESTION.search(value) or CERTIFICATION_QUESTION.search(value)
        or WORK_AUTHORIZATION_QUESTION.search(value)
        or SPONSORSHIP_QUESTION.search(value)
        or CRIMINAL_HISTORY_QUESTION.search(value)
        or NON_COMPETE_QUESTION.search(value)
    )
