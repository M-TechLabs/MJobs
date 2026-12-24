"""Strict allowlist for automatic reuse of approved answers (MJ-REQ-105).

An approval only authorizes automatic reuse for a small set of clearly
low-risk question types.  Each type is matched against the whole normalized
question (or a known structured field type), never by keyword presence.
Everything else must be reviewed for the specific application each time.

The sensitive-question classifier remains an additional deny gate, and stored
free-text answers are checked for restricted personal content as well.
Keep these bounded concepts aligned with apps/web/src/answer-matching.ts and
the shared fixture apps/web/src/answer-auto-reuse-cases.json.
"""
from __future__ import annotations

import re

from services.documents.answers import normalize_question


# Structured field types supplied by known application form metadata.
_FIELD_TYPE_CLASSES = {
    **{alias: "how_heard_about_job" for alias in (
        "how_heard", "how_heard_about_job", "how_heard_about_us",
        "how_did_you_hear_about_us", "referral_source", "application_source",
        "source",
    )},
    **{alias: "portfolio_or_profile_link" for alias in (
        "portfolio", "portfolio_url", "portfolio_link", "personal_website",
        "website", "website_url", "linkedin", "linkedin_url", "linkedin_profile",
        "github", "github_url", "github_profile", "professional_profile_url",
        "professional_profile", "profile_url", "profile_link",
    )},
    **{alias: "preferred_name" for alias in (
        "preferred_name", "preferred_first_name",
    )},
    **{alias: "years_with_technical_tool" for alias in (
        "years_with_technical_tool", "technical_tool_years",
        "years_experience_with_technical_tool",
    )},
    **{alias: "technical_tools_used" for alias in (
        "technical_tools", "technical_tools_used", "tools_used",
        "programming_languages", "languages_used",
    )},
    **{alias: "weekend_availability" for alias in (
        "weekend_availability", "availability_weekends", "can_work_weekends",
    )},
    **{alias: "structured_application_field" for alias in (
        "country", "remote",
    )},
    "fixture_question": "structured_fixture_field",
}
KNOWN_FIELD_TYPES = frozenset(_FIELD_TYPE_CLASSES)

_HOW_HEARD = re.compile(
    r"^(?:how|where)\s+(?:(?:did|do|does|have)\s+)?(?:you\s+)?"
    r"(?:hear|heard|find\s+out|found\s+out|learn|learned)\s+(?:about|of)\s+"
    r"(?:this\s+|the\s+|our\s+)?"
    r"(?:job|position|role|opening|opportunity|vacancy|posting|employer|company|us)"
    r"(?:\s+(?:posting|opening|opportunity|position|role|vacancy))?$"
    r"|^(?:what\s+is\s+)?(?:your\s+)?(?:referral\s+source|source\s+of\s+application)$",
    re.IGNORECASE,
)
_PORTFOLIO_PROFILE = re.compile(
    r"^(?:(?:what\s+is|what\s+are|what\s+s|please\s+(?:share|provide|enter|add|paste)|"
    r"share|provide|enter|add|paste)\s+)?"
    r"(?:(?:a\s+|the\s+|your\s+)?(?:link|url)s?\s+(?:to\s+)?)?"
    r"(?:your\s+|the\s+)?"
    r"(?:portfolio|personal\s+website|website|"
    r"linkedin(?:\s+(?:profile|url|profile\s+url))?|"
    r"github(?:\s+(?:profile|url|profile\s+url))?|"
    r"professional\s+(?:profile|profile\s+url|profile\s+link)|"
    r"profile\s+(?:url|link))"
    r"(?:\s+(?:url|link|address|profile))?$"
    r"|^links?\s+to\s+(?:your\s+)?(?:portfolio|profile)"
    r"(?:\s+or\s+(?:profile|portfolio))?$",
    re.IGNORECASE,
)
_PREFERRED_NAME = re.compile(
    r"^(?:(?:what\s+is|what\s+s|please\s+(?:enter|provide|share))\s+)?"
    r"(?:your\s+)?preferred\s+(?:first\s+)?name(?:\s+(?:optional|if\s+any))?$"
    r"|^(?:what|how)\s+(?:should|would|can|do)\s+(?:we|you\s+want\s+us\s+to)\s+"
    r"(?:call|address)\s+you$"
    r"|^what\s+would\s+you\s+like\s+to\s+be\s+called$"
    r"|^how\s+would\s+you\s+like\s+to\s+be\s+addressed$"
    r"|^name\s+you\s+prefer(?:\s+to\s+be\s+called)?$",
    re.IGNORECASE,
)
_TOOLS_USED = re.compile(
    r"^(?:which|what)\s+"
    r"(?:(?:technical|software|development|devops|cloud|data|programming|coding|"
    r"itsm|it\s+service\s+management|crm|customer\s+relationship\s+management|"
    r"orchestration)\s+)?"
    r"(?:tools?|technologies|technology|programming\s+languages?|"
    r"coding\s+languages?|languages?|frameworks?|libraries|platforms?|"
    r"providers?|systems?|software|tech\s+stack|stacks?)"
    r"\s+(?:do\s+you\s+use|have\s+you\s+used|have\s+you\s+worked\s+with|"
    r"are\s+you\s+using|did\s+you\s+use|do\s+you\s+have\s+experience\s+with)"
    r"(?:\s+for\s+[a-z0-9][a-z0-9 /-]{0,60})?$",
    re.IGNORECASE,
)
_WEEKEND_AVAILABILITY = re.compile(
    r"^(?:weekend\s+availability|availability\s+(?:on\s+|for\s+)?weekends?)$"
    r"|^(?:can|could|are|would)\s+you\s+"
    r"(?:(?:able|available)\s+to\s+(?:work\s+)?|available\s+(?:on\s+)?)?"
    r"(?:work\s+)?(?:on\s+)?weekends?$"
    r"|^(?:are\s+you\s+)?available\s+(?:to\s+work\s+|on\s+|for\s+)?weekends?$"
    r"|^(?:do\s+you\s+have\s+)?weekend\s+availability$",
    re.IGNORECASE,
)
_AUTO_REUSE_DENY = re.compile(
    r"\b(?:salary|pay|payroll|compensation|wage|income|bonus|equity|earn\w*|"
    r"day\s+rate|hourly\s+rate|annual\s+rate|age|aged|birth\w*|born|"
    r"medical|health|healthcare|patient|clinical|diagnos\w*|illness\w*|"
    r"disease\w*|medication\w*|treatment\w*|disab\w*|race|racial|ethnic\w*|"
    r"gender|sex|sexual|relig\w*|veteran\w*|marital|citizen\w*|visa|"
    r"sponsor\w*|criminal|convict\w*|felon\w*|arrest\w*|ssn|social\s+security|"
    r"national\s+id|attest\w*|certif\w*|swear\w*|affirm\w*|declar\w*|legal|"
    r"attorney|lawyer|cpa|licen[cs]\w*|identity)\b",
    re.IGNORECASE,
)

_TOOL_TOKEN = r"\.?[a-z0-9][a-z0-9+#./-]{0,29}"
_TOOL = rf"{_TOOL_TOKEN}(?:\s+{_TOOL_TOKEN}){{0,2}}"
_TOOL_BANNED = frozenset({
    "a", "an", "the", "this", "that", "these", "those", "i", "me", "my", "mine",
    "myself", "we", "our", "us", "you", "your", "yours", "they", "them", "their",
    "and", "or", "but", "with", "without", "for", "of", "to", "in", "at",
    "by", "from", "as", "is", "are", "was", "were", "be", "been", "having",
    "have", "has", "had", "do", "does", "did", "experience", "years", "year",
    "tools", "tool", "ptsd", "professional", "relevant", "hands", "work",
    "working",
})
_YEARS_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    rf"^(?:how\s+many|what\s+number\s+of)\s+years(?:\s+of)?\s+"
    rf"(?:(?:professional|work|hands\s+on|relevant)\s+)?"
    rf"(?:(?:experience\s+)?(?:(?:do\s+you\s+have|have\s+you\s+had)\s+)?"
    rf"(?:with|in|using)\s+({_TOOL})|({_TOOL})\s+experience)"
    rf"(?:\s+(?:do\s+you\s+have|have\s+you\s+had))?$",
    rf"^how\s+many\s+years\s+(?:have\s+you|did\s+you)\s+"
    rf"(?:worked|work|used|use|been\s+using)\s+(?:with|in|on)?\s*({_TOOL})$",
    rf"^(?:do|did)\s+you\s+have\s+(?:(?:at\s+least|over|more\s+than)\s+)?"
    rf"[0-9]{{1,2}}(?:\s*(?:\+|plus))?\s*years(?:\s+of)?\s+"
    rf"(?:(?:professional|work|hands\s+on|relevant)\s+)?"
    rf"(?:(?:experience\s+)?(?:(?:working|work)\s+)?"
    rf"(?:with|in|using)\s+({_TOOL})|({_TOOL})\s+experience)$",
    rf"^years?(?:\s+of)?(?:\s+experience)?\s+(?:with|in|using)\s+({_TOOL})$",
    rf"^years?\s+(?:with|in|using)\s+({_TOOL})$",
))


def _safe_tool(match):
    for value in match.groups():
        if value is None:
            continue
        if not value or len(value) > 40:
            return None
        tokens = value.split()
        if any(token in _TOOL_BANNED for token in tokens):
            return None
        return value
    return None


def _matches_years_with_tool(normalized):
    for pattern in _YEARS_PATTERNS:
        match = pattern.fullmatch(normalized)
        if match is not None and _safe_tool(match) is not None:
            return True
    return False


def _normalize_field_type(field_type):
    if not isinstance(field_type, str):
        return ""
    return re.sub(r"[\s-]+", "_", field_type.strip().casefold())


def classify_auto_reuse_question(question, field_type=None):
    """Return the allowlisted type for this whole question/field, else None."""
    if not isinstance(question, str) or not question.strip() or len(question) > 2000:
        return None
    from services.answers.review import (
        is_restricted_personal_content,
        is_review_sensitive_question,
    )
    if (is_review_sensitive_question(question)
            or is_restricted_personal_content(question)
            or _AUTO_REUSE_DENY.search(question)):
        return None
    normalized_field = _normalize_field_type(field_type)
    if normalized_field in _FIELD_TYPE_CLASSES:
        return _FIELD_TYPE_CLASSES[normalized_field]
    normalized = normalize_question(question)
    if normalized.endswith(" please"):
        normalized = normalized[:-len(" please")]
    if not normalized:
        return None
    if _HOW_HEARD.fullmatch(normalized):
        return "how_heard_about_job"
    if _PORTFOLIO_PROFILE.fullmatch(normalized):
        return "portfolio_or_profile_link"
    if _PREFERRED_NAME.fullmatch(normalized):
        return "preferred_name"
    if _TOOLS_USED.fullmatch(normalized):
        return "technical_tools_used"
    if _WEEKEND_AVAILABILITY.fullmatch(normalized):
        return "weekend_availability"
    if _matches_years_with_tool(normalized):
        return "years_with_technical_tool"
    return None


def is_auto_reuse_question(question, field_type=None):
    return classify_auto_reuse_question(question, field_type) is not None


def is_safe_auto_reuse_answer(question, answer_text, field_type=None):
    """Allow automatic reuse only for an allowlisted question and safe answer."""
    if classify_auto_reuse_question(question, field_type) is None:
        return False
    if (not isinstance(answer_text, str) or not answer_text.strip()
            or len(answer_text) > 4000):
        return False
    from services.answers.review import (
        is_restricted_personal_content,
        is_review_sensitive_question,
    )
    return not (
        is_review_sensitive_question(answer_text)
        or is_restricted_personal_content(answer_text)
    )


def is_automatic_question_allowed(question, field_type=None):
    return is_auto_reuse_question(question, field_type)


def is_automatic_fact_allowed(fact_text):
    if (not isinstance(fact_text, str) or not fact_text.strip()
            or len(fact_text) > 2000):
        return False
    from services.answers.review import (
        is_restricted_personal_content,
        is_review_sensitive_question,
    )
    return not (
        is_review_sensitive_question(fact_text)
        or is_restricted_personal_content(fact_text)
    )
