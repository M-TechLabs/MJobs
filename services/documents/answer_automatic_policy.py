"""Default-deny policy for automatic answer use (MJ-REQ-105).

An answer (generated factual or saved-bank reuse) may be used automatically
only when both the question and any cited fact positively match a narrow set
of safe professional topics (tools, technologies, work tasks and experience
with them). Everything else waits for deliberate user review.

First-person health, pay, credential/licence, age/birth, or citizenship
statements never qualify, including when wrapped in safe-looking wording.
"""
from __future__ import annotations

import re


_FIRST_PERSON = re.compile(
    r"\b(?:i|i['’]m|i['’]ve|i['’]d|me|my|mine|myself)\b", re.IGNORECASE)

_SAFE_PROFESSIONAL_TOPIC = re.compile(
    r"\b(?:"
    r"tools?|tooling|technolog(?:y|ies)|tech\s+stack|stacks?|software|"
    r"platforms?|programming\s+languages?|languages?|frameworks?|libraries|"
    r"databases?|systems?|services?|providers?|cloud|servers?|infrastructure|"
    r"applications?|apps?|apis?|protocols?|equipment|machines?|devices?|hardware|"
    r"networks?|pipelines?|workflows?|processes|procedures?|deployments?|"
    r"configurations?|integrations?|tests?|testing|automation|scripts?|queries|"
    r"data(?:sets?)?|models?|dashboards?|reports?|metrics?|code|repositories?|"
    r"features?|releases?|products?|projects?|tasks?|responsibilities?|skills?|"
    r"experience|background|roles?|positions?|titles?|job\s+titles?|education|"
    r"degrees?|bachelor'?s?(?:\s+degree)?|master'?s?(?:\s+degree)?|availability|"
    r"available|schedules?|shifts?|weekends?|weekdays?|remote|hybrid|onsite|"
    r"relocation|relocate|travel|patients?|clients?|customers?|stakeholders?|teams?|"
    r"permissions?|controls?|operations?|monitoring|observability|reliability|"
    r"security|performance|scalability|migrations?|upgrades?|support|maintenance|"
    r"troubleshooting|analysis|analytics|research|documentation|training|"
    r"mentoring|collaboration|planning|design|architecture|development|"
    r"implementation|installation|administration|management|leadership|ownership|"
    r"delivery|reviews?|audits?|compliance|governance|adjustments?|budgets?|"
    r"forecasting|modeling|reporting|encryption|privacy|verification|"
    r"interface\s+design|tracking|offices?|palettes?|health\s+records?|ehr|emr|"
    r"registry|registries|licensing|screening|incidents?|tickets?|requests?|"
    r"approvals?|onboarding|backups?|accessibility|localization|"
    r"internationalization|scripting|packaging|containers?|virtualization|"
    r"networking|routing|storage|compute|identity|authentication|calculations?|"
    r"cycles?|renewals?|approvals?|mentoring|safety|quality|sourcing|procurement|"
    r"logistics|inventory|forecast(?:ing)?|reconciliation|reporting|"
    r"documentation|policies|standards|procedures|guidelines|workflows?|"
    r"engineers?|developers?|analysts?|managers?|technicians?|specialists?|"
    r"users?|invoices?|payroll|billing|accounts?|orders?|customers?|"
    r"typescript|javascript|python|java|sql|c#|c\+\+|react|docker|kubernetes|"
    r"terraform|ansible|aws|azure|linux|windows|git|jira|servicenow|salesforce|"
    r"itsm|crm|excel|golang|rust|ci\s+cd|ci/cd"
    r")\b",
    re.IGNORECASE,
)

_SINGLE_TECH_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9+#./-]{1,30}")
_C_SYMBOL_TECH = re.compile(r"(?<!\w)c(?:\+\+|#)(?!\w)", re.IGNORECASE)

_HEALTH_TOPIC = re.compile(
    r"\b(?:asthma|epilepsy|seizures?|diabetes|cancer\w*|depression|anxiety|adhd|"
    r"mental\s+(?:health|illness|condition|disorder)|pregnan\w*|hospitaliz\w*|"
    r"medical\s+(?:condition|history|diagnosis|treatment|issue)|diagnos\w*|"
    r"illness\w*|disease\w*|medication\w*|treatment\w*|blood\s+pressure|"
    r"migraines?|disabilit\w*|chronic\s+pain|fatigue|recovery|symptoms?|"
    r"tumou?r\w*|chemotherapy|being\s+treated|treated\s+(?:for|with))\b",
    re.IGNORECASE,
)
_PROFESSIONAL_HEALTH_CONTEXT = re.compile(
    r"\b(?:medical\s+software|ehr|emr|electronic\s+health\s+records?|"
    r"health\s+records?|patients?|clinical|clinic|research|stud(?:y|ies)|trials?|"
    r"registry|registries|epidemiolog\w*|public\s+health|"
    r"mental\s+health\s+(?:software|ehr|emr|platforms?|tools?|systems?|records?|"
    r"data))\b",
    re.IGNORECASE,
)
_PAY_TOPIC = re.compile(
    r"\b(?:salary|pay|compensation|wage|income|earnings|day\s+rate|daily\s+rate|"
    r"hourly\s+rate|weekly\s+rate|monthly\s+rate|annual\s+rate|"
    r"minimum\s+acceptable\s+salary|total\s+compensation|"
    r"earn(?:s|ed|ing)?|paid|remuneration|stipend|usd|dollars?)\b",
    re.IGNORECASE,
)
_CREDENTIAL_TOPIC = re.compile(
    r"\b(?:attorney|lawyer|cpa|pe\s+license|professional\s+license|"
    r"licensed\s+(?:attorney|lawyer|cpa|nurse|physician|doctor|therapist|"
    r"engineer|electrician|plumber|architect|accountant|teacher|pharmacist|"
    r"social\s+worker|psychologist|dentist|veterinarian|realtor)|"
    r"licensed\s+to\s+practice|admitted\s+to\s+(?:the\s+)?(?:state\s+)?bar|"
    r"member\s+of\s+(?:the\s+)?(?:state\s+)?bar|bar\s+(?:admission|membership|exam)|"
    r"professional\s+certification|legal\s+certifications?|"
    r"certified\s+public\s+accountant|admitted\s+to\s+practice|"
    r"(?:i\s+am|i['’]m)\s+(?:an?\s+)?(?:certified|licensed)\b)\b",
    re.IGNORECASE,
)
_AGE_BIRTH_TOPIC = re.compile(
    r"\b(?:born|birthdate|birthday|birth\s+date|date\s+of\s+birth|birth\s+year|"
    r"year\s+of\s+birth|how\s+old\s+are\s+you|your\s+age|my\s+age|minimum\s+age|"
    r"age\s+requirement|(?:i\s+am|i['’]m|being|aged?)\s+\d{1,3}\s+years?\s+old|"
    r"(?:are|were)\s+you\s+\d{1,3}\s+years?\s+old|being\s+(?:1[3-9]|2[0-1])|"
    r"(?:i\s+am|i['’]m|aged?)\s+\d{1,3}\b(?!\s*(?:years?\s+of\s+experience|"
    r"years?\s+experienced|people|engineers|projects|servers|users|clients)))\b",
    re.IGNORECASE,
)
_CITIZENSHIP_TOPIC = re.compile(
    r"\b(?:citizenship|citizen|green\s+card|permanent\s+residen\w*|"
    r"work\s+authorization|authorized\s+to\s+work|eligible\s+to\s+work|"
    r"right\s+to\s+work|legally\s+authorized|visa|sponsorship|national\s+origin|"
    r"work\s+permit|residency\s+status|immigration\s+status|nationality|"
    r"naturalized)\b",
    re.IGNORECASE,
)
_FIRST_PERSON_CREDENTIAL_STATEMENT = re.compile(
    r"\b(?:i\s+(?:have|hold|held|possess|obtained|received|earned)|i['’]m)\b"
    r"[^.!?]{0,40}\b(?:licen[cs]e|licen[cs]ed|certification|certified|credential|"
    r"degree|diploma|bachelors?|masters?|ph\.?d)\b",
    re.IGNORECASE,
)


def is_restricted_personal_content(text):
    """True when text contains a personal restricted statement or topic."""
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        return True
    if _CREDENTIAL_TOPIC.search(text):
        return True
    if _FIRST_PERSON_CREDENTIAL_STATEMENT.search(text):
        return True
    if _AGE_BIRTH_TOPIC.search(text):
        return True
    if _CITIZENSHIP_TOPIC.search(text):
        return True
    if _HEALTH_TOPIC.search(text):
        # Professional/clinical/research phrasing is safe only without a
        # first-person personal statement.
        if _FIRST_PERSON.search(text) or not _PROFESSIONAL_HEALTH_CONTEXT.search(text):
            return True
    if _PAY_TOPIC.search(text):
        if _FIRST_PERSON.search(text):
            return True
    return False


def is_safe_professional_topic(text):
    """Positive allowlist: tools, technologies, work tasks and experience."""
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        return False
    normalized = " ".join(text.strip().split())
    if _SAFE_PROFESSIONAL_TOPIC.search(normalized) or _C_SYMBOL_TECH.search(normalized):
        return True
    # A bare technology/skill token (for example "Python" or "Terraform").
    return bool(_SINGLE_TECH_TOKEN.fullmatch(normalized)
                and not normalized.isdigit())


def _sensitive_question(question):
    from services.answers.review import is_review_sensitive_question

    return is_review_sensitive_question(question)


def is_automatic_question_allowed(question):
    """Default-deny gate for automatic saved-answer or generated-answer use."""
    if not isinstance(question, str) or not question.strip():
        return False
    if _sensitive_question(question) or is_restricted_personal_content(question):
        return False
    return is_safe_professional_topic(question)


def is_automatic_fact_allowed(fact_text):
    """Every cited fact must positively match a safe professional topic."""
    if not isinstance(fact_text, str) or not fact_text.strip():
        return False
    if _sensitive_question(fact_text) or is_restricted_personal_content(fact_text):
        return False
    return is_safe_professional_topic(fact_text)
