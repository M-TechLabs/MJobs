"""Application answer confidence tiers and thresholds (MJ-REQ-105).

A tier describes the local evidence behind an answer. It never approves,
exports, fills, or submits it: deliberate per-job review still applies at
every tier. Missing or unusable evidence is UNKNOWN.

Callers must check verification and approval of a saved answer before they
describe its question match with :func:`saved_match_confidence`.
"""
import math
import re


EXACT_APPROVED_SCORE = 1.0
NORMALIZED_APPROVED_SCORE = 0.99
STRONG_SEMANTIC_SCORE = 0.95
GENERATED_FACTUAL_SCORE = 0.85
UNKNOWN_SCORE = 0.30
FUZZY_APPROVED_FLOOR = 0.75

# Every named tier has a configurable minimum score. A confidence is usable for
# reuse, export, or a generated proposal only when its score reaches that tier's
# threshold. UNKNOWN is always review-only regardless of its display threshold.
DEFAULT_TIER_THRESHOLDS = {
    "EXACT_APPROVED": EXACT_APPROVED_SCORE,
    "NORMALIZED_APPROVED": NORMALIZED_APPROVED_SCORE,
    "STRONG_SEMANTIC": STRONG_SEMANTIC_SCORE,
    "FUZZY_APPROVED": FUZZY_APPROVED_FLOOR,
    "GENERATED_FACTUAL": GENERATED_FACTUAL_SCORE,
    "UNKNOWN": UNKNOWN_SCORE,
}
TIER_THRESHOLD_KEYS = frozenset(DEFAULT_TIER_THRESHOLDS)

# Differences that do not change what a question asks. Symbols such as + and #,
# and letters outside ASCII, are deliberately absent: they can carry meaning.
_SENTENCE_PUNCTUATION = re.compile(
    r"[\s.,;:?!'\"’‘“”()\[\]{}\-–—_*/…¿¡？！。，：；]+")
_MAX_QUESTION_LENGTH = 2000
_MAX_RESPONSE_LENGTH = 4000
_MAX_EVIDENCE_FACTS = 20
_MAX_PROFILE_FACTS = 1000


_GENERATED_TOOL_USAGE_QUESTION = re.compile(
    r"^(?:which|what)\s+(?:[\w/+#.-]+\s+){0,4}"
    r"(?:tools?|technolog(?:y|ies)|tech\s+stack|technology\s+stack|"
    r"programming\s+languages?|languages?|frameworks?|platforms?|software|"
    r"libraries|databases?|systems?|services?|cloud\s+providers?|providers?|"
    r"stacks?|tooling|applications?)\b.*\b(?:do|did|have|has|would|will|are|were)"
    r"\s+you\b.*\b(?:use|used|using|work(?:ed)?\s+with|experience|experienced|"
    r"familiar|proficien\w*|comfortable|know|known|prefer)\b.*[?.!]*$",
    re.IGNORECASE,
)
_GENERATED_EXPERIENCE_QUESTION = re.compile(
    r"^(?:"
    r"(?:do|did|have)\s+you\s+(?:ever\s+)?(?:have\s+(?:any\s+)?experience\s+"
    r"(?:with|using|in|on)|use|used|worked\s+(?:with|on)|built|implemented|deployed|"
    r"managed|supported|maintained|tested|designed|developed|led|conducted|"
    r"analy[sz]ed|applied|configured|administered|operated)\b.*"
    r"|describe\s+your\s+(?:experience|work|background|work\s+experience)\s+"
    r"(?:with|using|in|on|as)\b.*"
    r"|(?:what|which)\s+(?:is|was|has\s+been)\s+your\s+(?:experience|background)\s+"
    r"(?:with|using|in|on)\b.*"
    r"|(?:what|which)\s+experience\s+(?:do\s+you\s+have|have\s+you\s+had)\s*"
    r"(?:with|using|in|on)?\b.*"
    r"|how\s+(?:have|did)\s+you\s+(?:use|used|work\s+with|worked\s+with|apply|"
    r"applied|implement|implemented|conduct|conducted|manage|managed|approach|"
    r"approached|handle|handled)\b.*"
    r"|tell\s+(?:us|me)\s+about\s+your\s+(?:experience|background)\s+"
    r"(?:with|using|in|on)\b.*"
    r"|how\s+many\s+years\s+(?:of\s+[\w/+#.,\s-]{0,80}?\s+)?experience\s+"
    r"(?:do\s+you\s+have|have\s+you\s+had)?\s*(?:with|using|in|on|working\s+with)?\b.*"
    r")[?.!]*$",
    re.IGNORECASE,
)


def is_generated_factual_question_allowed(question):
    """Allow only explicit safe factual question types to receive 0.85 proposals.

    Everything else, including compensation, age, credential, demographic,
    sensitive and open-ended questions, stays in review with an explicit reason.
    """
    if not isinstance(question, str):
        return False
    text = " ".join(question.strip().split())
    if not text or len(text) > _MAX_QUESTION_LENGTH:
        return False
    return bool(
        _GENERATED_TOOL_USAGE_QUESTION.fullmatch(text)
        or _GENERATED_EXPERIENCE_QUESTION.fullmatch(text)
    )


def validate_tier_thresholds(value):
    """Validate a complete tier-threshold mapping or return the defaults."""
    if value is None:
        return dict(DEFAULT_TIER_THRESHOLDS)
    if not isinstance(value, dict) or set(value) != TIER_THRESHOLD_KEYS:
        raise ValueError("ANSWER_CONFIDENCE_POLICY_INVALID")
    thresholds = {}
    for tier in DEFAULT_TIER_THRESHOLDS:
        threshold = value[tier]
        if (isinstance(threshold, bool)
                or not isinstance(threshold, (int, float))
                or not math.isfinite(threshold)
                or not 0 <= threshold <= 1):
            raise ValueError("ANSWER_CONFIDENCE_POLICY_INVALID")
        thresholds[tier] = float(threshold)
    return thresholds


def only_presentation_differs(question, saved_question):
    """True when two questions differ only in case, spacing, or punctuation."""
    def fold(value):
        return _SENTENCE_PUNCTUATION.sub(" ", value.lower()).strip()

    return fold(question) == fold(saved_question)


def _confidence(tier, score, reason):
    return {"tier": tier, "score": score, "reason": reason}


def unknown_confidence(reason):
    return _confidence("UNKNOWN", UNKNOWN_SCORE, reason)


def saved_match_confidence(match):
    """Name the tier of a question match against a verified, approved answer."""
    if isinstance(match, dict):
        method, score = match.get("method"), match.get("score")
        if method == "EXACT_NORMALIZATION" and score == EXACT_APPROVED_SCORE:
            return _confidence("EXACT_APPROVED", score, "IDENTICAL_QUESTION")
        if method == "EXACT_NORMALIZATION" and score == NORMALIZED_APPROVED_SCORE:
            return _confidence("NORMALIZED_APPROVED", score,
                               "CASE_SPACING_OR_PUNCTUATION_VARIANT")
        if method == "CURATED_SEMANTIC" and score == STRONG_SEMANTIC_SCORE:
            return _confidence("STRONG_SEMANTIC", score, "CURATED_PARAPHRASE")
        # Wording overlap is not one of the named tiers. It keeps its computed
        # score, which stays below the normalized tier.
        if (method == "FUZZY" and type(score) is float
                and 0 < score < NORMALIZED_APPROVED_SCORE):
            return _confidence("FUZZY_APPROVED", score, "HIGH_WORDING_OVERLAP")
    return unknown_confidence("NO_MATCH_EVIDENCE")


def confidence_allowed(confidence, policy):
    """Return whether a named tier reaches its configured threshold.

    UNKNOWN never passes: it has no reusable evidence regardless of its score.
    An invalid policy fails closed.
    """
    if not isinstance(confidence, dict):
        return False
    tier = confidence.get("tier")
    if tier not in DEFAULT_TIER_THRESHOLDS or tier == "UNKNOWN":
        return False
    score = confidence.get("score")
    if (isinstance(score, bool) or not isinstance(score, (int, float))
            or not math.isfinite(score)):
        return False
    thresholds = (policy.get("tier_thresholds")
                  if isinstance(policy, dict) else None)
    try:
        thresholds = validate_tier_thresholds(thresholds)
    except ValueError:
        return False
    return score >= thresholds[tier]


def apply_tier_threshold(confidence, policy, fallback_reason):
    """Downgrade a disallowed tier to UNKNOWN with an explicit reason code."""
    if confidence_allowed(confidence, policy):
        return confidence
    return unknown_confidence(fallback_reason)


def _is_supported_verbatim(response, fact_texts):
    """Accept only whole approved fact texts, in cited order, joined as sentences."""
    remaining = response.strip()
    for index, text in enumerate(fact_texts):
        if not remaining.startswith(text):
            return False
        remaining = remaining[len(text):]
        if index == len(fact_texts) - 1:
            return remaining in ("", ".")
        # A bare space could splice two facts into a new claim, so require a
        # sentence or line boundary.
        boundary = r"\s+" if text[-1] in ".!;" else r"(?:[.;]\s+|[ \t]*\r?\n\s*)"
        separator = re.match(boundary, remaining)
        if separator is None:
            return False
        remaining = remaining[separator.end():]
    return False


def generated_factual_confidence(question, response, fact_ids, profile_facts,
                                 minimum_fact_confidence=80):
    """Score a proposed factual response against the approved facts it cites.

    The GENERATED_FACTUAL tier needs every cited fact to be verified, approved,
    sourced, and confident enough, and the response to consist only of those
    fact texts. Paraphrases cannot be proven locally and stay UNKNOWN.
    """
    # Review imports the matcher, which imports this module.
    from services.answers.review import is_review_sensitive_question

    if (type(minimum_fact_confidence) is not int
            or not 80 <= minimum_fact_confidence <= 100):
        raise ValueError("ANSWER_CONFIDENCE_POLICY_INVALID")
    if (not isinstance(question, str) or not question.strip()
            or len(question) > _MAX_QUESTION_LENGTH):
        return unknown_confidence("QUESTION_MISSING")
    if is_review_sensitive_question(question):
        return unknown_confidence("SENSITIVE_QUESTION")
    if not is_generated_factual_question_allowed(question):
        return unknown_confidence("QUESTION_TYPE_NOT_ALLOWLISTED")
    if (not isinstance(response, str) or not response.strip()
            or len(response) > _MAX_RESPONSE_LENGTH):
        return unknown_confidence("RESPONSE_MISSING")
    if (not isinstance(fact_ids, (list, tuple)) or not fact_ids
            or len(fact_ids) > _MAX_EVIDENCE_FACTS
            or not isinstance(profile_facts, (list, tuple))
            or len(profile_facts) > _MAX_PROFILE_FACTS):
        return unknown_confidence("EVIDENCE_MISSING")
    if (any(not isinstance(fact_id, str) or not fact_id.strip() for fact_id in fact_ids)
            or len(set(fact_ids)) != len(fact_ids)):
        return unknown_confidence("EVIDENCE_UNRESOLVED")

    fact_texts = []
    for fact_id in fact_ids:
        rows = [row for row in profile_facts
                if isinstance(row, dict) and row.get("fact_id", row.get("id")) == fact_id]
        if len(rows) != 1:
            return unknown_confidence("EVIDENCE_UNRESOLVED")
        row = rows[0]
        confidence = row.get("confidence")
        text, source = row.get("text"), row.get("source")
        if (row.get("verified") is not True or row.get("user_approved") is not True
                or row.get("requires_review") is True
                or row.get("allowed_for_auto_use") is False
                or type(confidence) not in (int, float) or not math.isfinite(confidence)
                or not minimum_fact_confidence <= confidence <= 100
                or not isinstance(source, str) or not source.strip()
                or not isinstance(text, str) or not text.strip()):
            return unknown_confidence("EVIDENCE_NOT_APPROVED")
        if is_review_sensitive_question(text):
            return unknown_confidence("SENSITIVE_EVIDENCE")
        fact_texts.append(text.strip())

    if not _is_supported_verbatim(response, fact_texts):
        return unknown_confidence("RESPONSE_NOT_SUPPORTED")
    return _confidence("GENERATED_FACTUAL", GENERATED_FACTUAL_SCORE,
                       "VERBATIM_APPROVED_FACTS")
