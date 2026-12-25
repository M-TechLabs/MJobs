"""Strict finite allowlist for automatic reuse of approved answers (MJ-REQ-105).

An approval only authorizes automatic reuse for a small, closed set of
low-risk exact normalized question templates or existing fixed structured
slots.  Tool names are a finite list; there are no open-ended question slots.
Caller-supplied field types or form ids never authorize a question by
themselves: whole-question templates are derived from the label, and a
structured slot requires both the known id and its exact known label.

The sensitive-question classifier remains an additional deny gate, and stored
free-text answers are rejected for health or salary content as well as other
restricted personal content.  Keep these finite concepts aligned with
apps/web/src/answer-matching.ts and apps/web/src/answer-auto-reuse-cases.json.
"""
from __future__ import annotations

import re

from services.documents.answers import normalize_question


def _norm(value):
    return normalize_question(value)


def _questions(*values):
    return frozenset(_norm(value) for value in values)


# Explicit finite technical tool list. Never accept an arbitrary noun here.
_TOOL_NAMES = (
    "python", "java", "javascript", "typescript", "c", "c++", "c#", "f#", ".net",
    "vb.net", "objective-c", "sql", "nosql", "go", "golang", "rust", "ruby",
    "ruby on rails", "php", "kotlin", "swift", "scala", "r", "bash", "powershell",
    "perl", "lua", "dart", "flutter", "elixir", "erlang", "haskell", "julia",
    "matlab", "sas", "spss", "react", "react native", "angular", "vue", "vue.js",
    "next.js", "node.js", "express", "django", "flask", "fastapi", "spring",
    "spring boot", "rails", "docker", "kubernetes", "helm", "terraform", "ansible",
    "puppet", "chef", "jenkins", "github actions", "gitlab ci", "circleci",
    "argocd", "git", "github", "gitlab", "aws", "amazon web services", "azure",
    "google cloud", "google cloud platform", "gcp", "linux", "unix", "windows",
    "postgresql", "postgres", "mysql", "sql server", "microsoft sql server",
    "oracle", "mongodb", "redis", "elasticsearch", "cassandra", "dynamodb",
    "kafka", "rabbitmq", "spark", "apache spark", "hadoop", "airflow",
    "apache airflow", "databricks", "snowflake", "bigquery", "graphql", "rest",
    "rest apis", "html", "css", "sass", "tailwind css", "webpack", "vite", "jest",
    "pytest", "selenium", "playwright", "jira", "confluence", "servicenow",
    "salesforce", "workday", "hubspot", "zendesk", "asana", "trello", "notion",
    "excel", "microsoft excel", "tableau", "power bi", "looker", "datadog",
    "splunk", "prometheus", "grafana", "nginx", "apache", "iam", "oauth", "okta",
    "active directory", "sharepoint", "microsoft teams", "slack", "zoom", "figma",
    "photoshop", "illustrator", "sap", "quickbooks", "netsuite", "ci/cd",
)
_YEARS_NUMBERS = tuple(range(1, 11)) + (15, 20)
_YEARS_TEMPLATES = (
    "how many years of experience do you have with {tool}",
    "how many years of experience have you had with {tool}",
    "how many years of experience with {tool} do you have",
    "how many years of {tool} experience do you have",
    "how many years of professional experience do you have with {tool}",
    "how many years of professional experience have you had with {tool}",
    "how many years of relevant experience do you have with {tool}",
    "how many years of hands on experience do you have with {tool}",
    "how many years have you worked with {tool}",
    "how many years have you used {tool}",
    "how many years have you been using {tool}",
    "how many years did you work with {tool}",
    "how many years did you use {tool}",
    "what number of years of experience do you have with {tool}",
    "years of experience with {tool}",
    "years of experience in {tool}",
    "years of experience using {tool}",
    "years with {tool}",
    "years using {tool}",
    "years of {tool} experience",
    "years {tool} experience",
)
_YEARS_NUMBER_TEMPLATES = (
    "do you have {n} years of {tool} experience",
    "do you have {n}+ years of {tool} experience",
    "do you have {n} + years of {tool} experience",
    "do you have {n}+years of {tool} experience",
    "do you have {n} years of experience with {tool}",
    "do you have {n}+ years of experience with {tool}",
    "do you have {n} + years of experience with {tool}",
    "do you have at least {n} years of experience with {tool}",
    "do you have at least {n} years of {tool} experience",
    "do you have over {n} years of experience with {tool}",
    "do you have more than {n} years of experience with {tool}",
    "do you have {n} years working with {tool}",
    "do you have {n}+ years working with {tool}",
    "do you have {n} years working in {tool}",
    "do you have {n}+ years working in {tool}",
)
_YEARS_QUESTIONS = frozenset(
    _norm(template.format(tool=tool))
    for tool in _TOOL_NAMES
    for template in _YEARS_TEMPLATES
) | frozenset(
    _norm(template.format(tool=tool, n=number))
    for tool in _TOOL_NAMES
    for number in _YEARS_NUMBERS
    for template in _YEARS_NUMBER_TEMPLATES
)

_HOW_HEARD_QUESTIONS = _questions(
    "How did you hear about this job?",
    "How did you hear about this position?",
    "How did you hear about this role?",
    "How did you hear about this opening?",
    "How did you hear about this opportunity?",
    "How did you hear about this vacancy?",
    "How did you hear about the job?",
    "How did you hear about the position?",
    "How did you hear about the role?",
    "How did you hear about the opening?",
    "How did you hear about the opportunity?",
    "How did you hear about the vacancy?",
    "How did you hear about us?",
    "How did you hear about our company?",
    "How did you hear about the company?",
    "How did you hear about this company?",
    "How did you hear about the employer?",
    "How did you hear of this job?",
    "How did you hear of us?",
    "Where did you hear about this job?",
    "Where did you hear about this position?",
    "Where did you hear about this role?",
    "Where did you hear about the job?",
    "Where did you hear about us?",
    "Where did you hear about our company?",
    "How did you find out about this job?",
    "How did you find out about this position?",
    "How did you find out about this opening?",
    "How did you find out about this role?",
    "How did you learn about this job?",
    "How did you learn about the role?",
    "How did you learn about this role?",
    "How did you learn about this opening?",
    "How did you learn about this position?",
    "What is your referral source?",
    "Referral source",
    "Source of application",
)

_PORTFOLIO_BASES = (
    "portfolio", "portfolio url", "portfolio link", "portfolio or profile",
    "personal website", "personal website url", "website", "website url",
    "linkedin", "linkedin profile", "linkedin url", "linkedin profile url",
    "github", "github profile", "github url", "github profile url",
    "professional profile", "professional profile url", "professional profile link",
    "profile url", "profile link",
)
_PORTFOLIO_PREFIXES = (
    "", "your ", "what is your ", "what s your ", "please share your ",
    "please provide your ", "please enter your ", "share your ", "provide your ",
    "enter your ", "paste your ", "link to your ", "link to ", "links to ",
)
_PORTFOLIO_QUESTIONS = frozenset(
    _norm(f"{prefix}{base}")
    for prefix in _PORTFOLIO_PREFIXES
    for base in _PORTFOLIO_BASES
)

_PREFERRED_NAME_QUESTIONS = _questions(
    "Preferred name",
    "Preferred first name",
    "Preferred name optional",
    "Preferred name if any",
    "What is your preferred name?",
    "What's your preferred name?",
    "What is your preferred first name?",
    "Please enter your preferred name",
    "Please provide your preferred name",
    "Please share your preferred name",
    "What should we call you?",
    "How should we address you?",
    "How should we call you?",
    "What would you like to be called?",
    "How would you like to be addressed?",
    "How would you like us to address you?",
    "What name would you like to be called?",
    "Name you prefer",
    "Name you prefer to be called",
)

_TECHNICAL_TOOLS_USED_QUESTIONS = _questions(
    "Which tools do you use?",
    "What tools do you use?",
    "Which tools have you used?",
    "What tools have you used?",
    "Which tools are you using?",
    "What tools are you using?",
    "Which technologies have you used?",
    "What technologies have you used?",
    "Which programming languages have you used?",
    "What programming languages have you used?",
    "Which programming languages do you use?",
    "What programming languages do you use?",
    "What coding languages have you worked with?",
    "Which coding languages have you worked with?",
    "Which ITSM tools have you used?",
    "Which IT service management tools have you used?",
    "Which CRM tools have you used?",
    "What CRM systems have you used?",
    "Which customer relationship management systems have you used?",
    "What cloud providers have you used?",
    "Which cloud platforms have you worked with?",
    "Which cloud platforms have you used?",
    "Which software have you used?",
    "What software have you used?",
    "Which frameworks have you used?",
    "What frameworks have you used?",
)

_WEEKEND_AVAILABILITY_QUESTIONS = _questions(
    "Weekend availability",
    "Availability on weekends",
    "Availability for weekends",
    "Availability weekends",
    "Can you work weekends?",
    "Could you work weekends?",
    "Can you work on weekends?",
    "Are you available to work weekends?",
    "Are you available to work on weekends?",
    "Are you available on weekends?",
    "Are you available for weekends?",
    "Are you available weekends?",
    "Would you be available to work weekends?",
    "Are you able to work weekends?",
    "Do you have weekend availability?",
)

_QUESTION_TYPES = (
    ("how_heard_about_job", _HOW_HEARD_QUESTIONS),
    ("portfolio_or_profile_link", _PORTFOLIO_QUESTIONS),
    ("preferred_name", _PREFERRED_NAME_QUESTIONS),
    ("years_with_technical_tool", _YEARS_QUESTIONS),
    ("technical_tools_used", _TECHNICAL_TOOLS_USED_QUESTIONS),
    ("weekend_availability", _WEEKEND_AVAILABILITY_QUESTIONS),
)

# Only existing fixed slots are accepted, and only when both the slot id and
# its exact normalized question label match. No general caller field_type map.
_KNOWN_STRUCTURED_SLOTS = {
    "country": _questions("Country"),
    "remote": _questions("Remote role", "Remote work"),
    "fixture_question": _questions("Approved fixture answer", "Fictional test question"),
    "region": _questions("State or province"),
    "state": _questions("State or province"),
    "weekend_availability": _questions(
        "Can you work weekends?", "Are you available to work weekends?",
        "Weekend availability",
    ),
    "availability_weekends": _questions(
        "Can you work weekends?", "Are you available to work weekends?",
        "Weekend availability",
    ),
    "can_work_weekends": _questions(
        "Can you work weekends?", "Are you available to work weekends?",
        "Weekend availability",
    ),
}

_AUTO_REUSE_DENY = re.compile(
    r"\b(?:hiv|aids|ptsd|post[-\s]?traumatic\s+stress(?:\s+disorder)?|asthma|"
    r"epilepsy|seizures?|diabetes|cancer\w*|depression|anxiety|adhd|"
    r"mental\s+(?:health|illness|condition|disorder)|pregnan\w*|hospitaliz\w*|"
    r"medical|health|healthcare|patient|clinical|diagnos\w*|illness\w*|"
    r"disease\w*|medication\w*|treatment\w*|blood\s+pressure|migraines?|"
    r"disabilit\w*|chronic\s+(?:pain|illness|condition)|fatigue|recovery|"
    r"symptoms?|tumou?r\w*|chemotherapy|being\s+treated|treated\s+(?:for|with)|"
    r"salary|pay|payroll|compensation|wage|income|bonus|equity|earn\w*|"
    r"day\s+rate|hourly\s+rate|annual\s+rate|usd|dollars?|"
    r"age|aged|birth\w*|born|race|racial|ethnic\w*|gender|sex|sexual|"
    r"relig\w*|veteran\w*|marital|citizen\w*|visa|sponsor\w*|criminal|"
    r"convict\w*|felon\w*|arrest\w*|ssn|social\s+security|national\s+id|"
    r"attest\w*|certif\w*|swear\w*|affirm\w*|declar\w*|legal|attorney|"
    r"lawyer|cpa|licen[cs]\w*|identity)\b",
    re.IGNORECASE,
)


def _normalize_field_type(field_type):
    if not isinstance(field_type, str):
        return ""
    return "_".join(field_type.strip().lower().replace("-", " ").split())


def classify_auto_reuse_question(question, field_type=None):
    """Return the allowlisted type for an exact label or known fixed slot."""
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
    normalized = _norm(question)
    key = normalized[:-len(" please")] if normalized.endswith(" please") else normalized
    if not key:
        return None
    # Whole-question templates are derived from the label only; field_type
    # is never trusted to turn another question into a reusable one.
    for question_type, questions in _QUESTION_TYPES:
        if key in questions:
            return question_type
    # Fixed structured slots require BOTH a known slot id and exact label.
    labels = _KNOWN_STRUCTURED_SLOTS.get(_normalize_field_type(field_type))
    if labels is not None and key in labels:
        return "structured_fixed_slot"
    return None


def is_auto_reuse_question(question, field_type=None):
    return classify_auto_reuse_question(question, field_type) is not None


def _answer_is_allowed(answer_text, max_length):
    if (not isinstance(answer_text, str) or not answer_text.strip()
            or len(answer_text) > max_length):
        return False
    from services.answers.review import (
        is_restricted_personal_content,
        is_review_sensitive_question,
    )
    return not (
        is_review_sensitive_question(answer_text)
        or is_restricted_personal_content(answer_text)
        or _AUTO_REUSE_DENY.search(answer_text)
    )


def is_safe_auto_reuse_answer(question, answer_text, field_type=None):
    if classify_auto_reuse_question(question, field_type) is None:
        return False
    return _answer_is_allowed(answer_text, 4000)


def is_automatic_question_allowed(question, field_type=None):
    return is_auto_reuse_question(question, field_type)


def is_automatic_fact_allowed(fact_text):
    return _answer_is_allowed(fact_text, 2000)
