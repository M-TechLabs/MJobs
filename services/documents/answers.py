"""Deterministic, explicitly reviewed application answer exports."""
from contextlib import suppress
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
from threading import Lock
import unicodedata

from sqlalchemy import func, select, text

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.ai.prompt_provenance import capture_document
from services.documents.answer_confidence import (
    DEFAULT_TIER_THRESHOLDS,
    EXACT_APPROVED_SCORE,
    NORMALIZED_APPROVED_SCORE,
    STRONG_SEMANTIC_SCORE,
    confidence_allowed,
    generated_factual_confidence,
    only_presentation_differs,
    saved_match_confidence,
    unknown_confidence,
    validate_tier_thresholds,
)
from services.documents.answer_approvals import active_answer_approvals, is_answer_approved
from services.documents.avoid_list import validate_content as validate_avoid_list
from services.documents.private_storage import (
    PrivateStorageError, create_private_directory, require_private_directory,
    require_private_file_descriptor,
)


_SENSITIVE_TERMS = re.compile(
    r"\b(race|ethnic\w*|gender|sex|sexual orientation|disabilit\w*|veteran\w*|relig\w*|"
    r"date of birth|birth date|age|marital|citizenship|citizen|authoriz\w*|work authorization|"
    r"eligible to work|work eligibility|right to work|"
    r"visa|sponsorship|criminal|convict\w*|felon\w*|background check|legally authorized|"
    r"salary expectation\w*|salary range|desired compensation|compensation expectation\w*|"
    r"non[ -]?compete|conflict\w* of interest|minimum age|attest\w*|certif\w* under penalty)\b", re.IGNORECASE)
# Keep the existing guard independent so "not unable" still differs from "unable".
_ABILITY_NEGATION = re.compile(r"\b(?:unable|incapable|lack(?:s|ed|ing)?)\b", re.IGNORECASE)
_QUESTION_NEGATION = re.compile(
    r"\b(?:no|not|never|without|neither|nor|cannot|unavailable|"
    r"can['’]t|won['’]t|wouldn['’]t|shouldn['’]t|couldn['’]t|"
    r"didn['’]t|doesn['’]t|don['’]t|isn['’]t|aren['’]t|"
    r"wasn['’]t|weren['’]t|haven['’]t|hasn['’]t|hadn['’]t|mustn['’]t)\b",
    re.IGNORECASE,
)
_FUZZY_FILLER_WORDS = frozenset({"a", "an", "the", "please"})
_FOLDABLE_RUN = re.compile(r"[\x00-\u052f]+")
# The only characters a question key may discard or read as a space are listed
# here. Keep identical to the browser matcher. Letters and digits are explicit
# ranges because Python and browsers ship different Unicode versions.
_QUESTION_QUOTES = re.compile(r"[\"'\xab\xbb\u2018-\u201f\u2039\u203a\u300c-\u300f\uff02\uff07]")
_QUESTION_SPACE = "\t\n\v\f\r \x85\xa0\u1680" + "".join(map(chr, range(0x2000, 0x200B))) + "\u2028\u2029\u202f\u205f\u3000"
_QUESTION_ENDING = ".?!\u2026\u3002\uff1f\uff01:,;"
# A trailing "(required)" label is an instruction, not part of the question.
_QUESTION_REQUIRED_SUFFIX = re.compile(
    f"[{_QUESTION_SPACE}]*\\([{_QUESTION_SPACE}]*required"
    f"[{_QUESTION_SPACE}]*\\)[{_QUESTION_SPACE}{_QUESTION_ENDING}]*\\Z")
# A final dash is a label mark when spaced or long; "C-" keeps its hyphen.
_QUESTION_LONG_DASHES = "\u2013\u2014\u2015"
_QUESTION_DASHES = "-\u2010\u2011\u2012\u2212" + _QUESTION_LONG_DASHES
_DIGIT = r"[0-9\u0660-\u0669\u06f0-\u06f9\u0966-\u096f\uff10-\uff19]"
_LETTER = r"[a-z\xdf-\xf6\xf8-\u024f\u0386\u0388-\u03ce\u0400-\u0481\u048a-\u052f]"
_SEPARATOR = r"[,:;()\[\]{}]"
# A comma, colon, semicolon or bracket, unless it sits between two digits.
_QUESTION_SEPARATOR = re.compile(f"(?<!{_DIGIT}){_SEPARATOR}|{_SEPARATOR}(?!{_DIGIT})")
_LETTER_HYPHEN = re.compile(f"(?<={_LETTER})[-\u2010\u2011](?={_LETTER})")
_QUESTION_GAP = re.compile(f"[{_QUESTION_SPACE}]+")

_EXPORT_LOCKS_GUARD = Lock()
_EXPORT_LOCKS = {}
_APPLICATION_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}\Z")
_EXPORT_FILE = re.compile(r"[0-9a-f]{64}-[0-9a-f]{64}\.txt\Z")
_PATH_ERROR = "ANSWER_EXPORT_PATH_INVALID"

def _default_answer_confidence_policy():
    return {
        "minimum_saved_answer_confidence": 80,
        "minimum_question_match_confidence": 0.75,
        "tier_thresholds": dict(DEFAULT_TIER_THRESHOLDS),
    }


DEFAULT_ANSWER_CONFIDENCE_POLICY = {
    "minimum_saved_answer_confidence": 80,
    "minimum_question_match_confidence": 0.75,
    "tier_thresholds": dict(DEFAULT_TIER_THRESHOLDS),
}


def validate_answer_confidence_policy(value):
    required = {"minimum_saved_answer_confidence", "minimum_question_match_confidence"}
    allowed = required | {"tier_thresholds"}
    if (not isinstance(value, dict) or not required <= set(value)
            or not set(value) <= allowed):
        raise ValueError("ANSWER_CONFIDENCE_POLICY_INVALID")
    answer_confidence = value["minimum_saved_answer_confidence"]
    match_confidence = value["minimum_question_match_confidence"]
    if (type(answer_confidence) is not int or not 80 <= answer_confidence <= 100
            or isinstance(match_confidence, bool)
            or not isinstance(match_confidence, (int, float))
            or not 0.75 <= match_confidence <= 1):
        raise ValueError("ANSWER_CONFIDENCE_POLICY_INVALID")
    tier_thresholds = validate_tier_thresholds(value.get("tier_thresholds"))
    return {
        "minimum_saved_answer_confidence": answer_confidence,
        "minimum_question_match_confidence": float(match_confidence),
        "tier_thresholds": tier_thresholds,
    }


def get_answer_confidence_policy(store, profile_id, connection=None):
    """Return one career profile's durable thresholds or behavior-preserving defaults."""
    if connection is None:
        store.profile(profile_id)
        with store.engine.connect() as current:
            return get_answer_confidence_policy(store, profile_id, current)
    row = connection.execute(select(m.answer_confidence_policies).where(
        m.answer_confidence_policies.c.profile_id == profile_id)).mappings().one_or_none()
    if row is None:
        return _default_answer_confidence_policy()
    value = {
        "minimum_saved_answer_confidence": row["minimum_saved_answer_confidence"],
        "minimum_question_match_confidence": row["minimum_question_match_confidence"],
    }
    tier_thresholds = row.get("tier_thresholds")
    if tier_thresholds is not None:
        value["tier_thresholds"] = tier_thresholds
    return validate_answer_confidence_policy(value)


def save_answer_confidence_policy(store, profile_id, value):
    """Persist thresholds without changing profile content or answer approvals."""
    policy = validate_answer_confidence_policy(value)
    store.profile(profile_id)
    with store.engine.begin() as connection:
        existing = connection.execute(select(m.answer_confidence_policies).where(
            m.answer_confidence_policies.c.profile_id == profile_id).with_for_update()
        ).mappings().one_or_none()
        current = ({
            "minimum_saved_answer_confidence": existing["minimum_saved_answer_confidence"],
            "minimum_question_match_confidence": existing["minimum_question_match_confidence"],
            **({"tier_thresholds": existing["tier_thresholds"]}
               if existing.get("tier_thresholds") is not None else {}),
        } if existing else _default_answer_confidence_policy())
        current = validate_answer_confidence_policy(current)
        upsert(connection, m.answer_confidence_policies, {
            "id": identity(profile_id, "answer-confidence-policy"),
            "profile_id": profile_id,
            **policy,
            "updated_at": now(),
        }, replace=True)
        if policy != current:
            store._audit(connection, profile_id, "SETTING_CHANGED", {})
    return policy


def _export_lock(application_id):
    # SQLite ignores row-level locks, so serialize same-process exports there.
    # PostgreSQL also takes an advisory transaction lock to cover other workers.
    with _EXPORT_LOCKS_GUARD:
        return _EXPORT_LOCKS.setdefault(application_id, Lock())


def _has_reparse_component(path: Path) -> bool:
    """Reject filesystem aliases before a private export path is resolved."""
    try:
        absolute = path.absolute()
        current = Path(absolute.anchor)
        for part in absolute.parts[1:]:
            current = current / part
            if (current.is_symlink()
                    or (hasattr(current, "is_junction") and current.is_junction())):
                return True
        return False
    except (OSError, RuntimeError, ValueError):
        return True


def validate_answer_export_application_id(application_id):
    if (not isinstance(application_id, str)
            or not _APPLICATION_ID.fullmatch(application_id)):
        raise ValueError(_PATH_ERROR)
    application_path_id = os.path.basename(application_id)
    if application_path_id != application_id:
        raise ValueError(_PATH_ERROR)
    return application_path_id


def _answer_export_application_root(output_dir, application_id):
    application_path_id = validate_answer_export_application_id(application_id)
    try:
        configured_root = Path(output_dir)
        configured_application_root = configured_root / application_path_id
        configured_paths = (configured_root, configured_application_root)
        if any(_has_reparse_component(path) for path in configured_paths):
            raise ValueError(_PATH_ERROR)
        root = os.path.realpath(configured_root)
        application_root = os.path.realpath(configured_application_root)
        root_prefix = root.rstrip(os.sep) + os.sep
        if (any(_has_reparse_component(path) for path in configured_paths)
                or not application_root.startswith(root_prefix)):
            raise ValueError(_PATH_ERROR)
        return Path(root), Path(application_root)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc) == _PATH_ERROR:
            raise
        raise ValueError(_PATH_ERROR) from None


def _answer_export_path(application_root, version, file_name):
    if (type(version) is not int or version < 1
            or not isinstance(file_name, str)
            or not _EXPORT_FILE.fullmatch(file_name)):
        raise ValueError(_PATH_ERROR)
    try:
        answers_root = application_root / "answers"
        version_root = answers_root / str(version)
        path = version_root / file_name
        configured_paths = (application_root, answers_root, version_root, path)
        if any(_has_reparse_component(candidate) for candidate in configured_paths):
            raise ValueError(_PATH_ERROR)

        canonical_application_root = Path(os.path.realpath(application_root))
        canonical_answers_root = Path(os.path.realpath(answers_root))
        canonical_version_root = Path(os.path.realpath(version_root))
        canonical_path = Path(os.path.realpath(path))
        if (any(_has_reparse_component(candidate) for candidate in configured_paths)
                or not canonical_answers_root.is_relative_to(canonical_application_root)
                or not canonical_version_root.is_relative_to(canonical_answers_root)
                or not canonical_path.is_relative_to(canonical_version_root)):
            raise ValueError(_PATH_ERROR)
        return canonical_path
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc) == _PATH_ERROR:
            raise
        raise ValueError(_PATH_ERROR) from None


def normalize_question(value):
    """Fold case, spacing and label punctuation; keep everything else.

    Quotes and listed whitespace separate words. A comma, colon, semicolon or
    bracket does too unless it sits between digits, and a hyphen does between
    letters. Sentence punctuation and label marks are dropped at the end, and a
    trailing "(required)" label is removed. Only a separate star at the very
    start or end is dropped, never one attached to a word. All other characters
    stay, so "C ++", "C", "C*", "C-" and "$1,000" remain different. No Unicode
    category is consulted; case and NFC are folded only below U+0530. Keep this
    identical to the browser matcher.
    """
    folded = _FOLDABLE_RUN.sub(
        lambda run: unicodedata.normalize("NFC", run[0]).lower(), value)
    text = _QUESTION_QUOTES.sub(" ", folded.replace("\u266f", "#"))
    text = _QUESTION_REQUIRED_SUFFIX.sub("", text)
    text = _LETTER_HYPHEN.sub(" ", _QUESTION_SEPARATOR.sub(" ", text))
    end = len(text)
    while end:
        last = text[end - 1]
        if not (last in _QUESTION_SPACE or last in _QUESTION_ENDING
                or last in _QUESTION_LONG_DASHES
                or (last in _QUESTION_DASHES and end > 1 and text[end - 2] in _QUESTION_SPACE)
                or (last == "*" and end > 1 and text[end - 2] in _QUESTION_SPACE)):
            break
        end -= 1
    normalized = _QUESTION_GAP.sub(" ", text[:end]).strip(" ")
    if normalized.startswith("* "):
        normalized = normalized[2:]
    return normalized


_SEMANTIC_QUESTION_REWRITES = (
    # Curate only this ordinary scheduling pair. Weekday availability and
    # sensitive/legal questions stay outside this equivalence.
    (re.compile(r"(?<![^ ])(are you available (?:to work )?(?:on )?weekends|can you work (?:on )?weekends)(?![^ ])"),
     "can you work weekends"),
    # Match only the direct relocation-preference pair, not travel or location
    # requirements, which may carry different constraints.
    (re.compile(r"(?<![^ ])(?:are you open to relocation|are you willing to relocate)(?![^ ])"), "are you willing to relocate"),
    (re.compile(r"(?<![^ ])(coding|software development) +languages?(?![^ ])"),
     "programming languages"),
    # "Provider" and "platform" are interchangeable here only as part of the
    # ordinary cloud experience prompt. This bounded rewrite is not a general
    # semantic model; sensitive and legal prompts remain excluded separately.
    (re.compile(r"(?<![^ ])cloud providers(?![^ ])"), "cloud platforms"),
    # Expand one standard IT operations acronym; do not equate adjacent fields
    # such as service desk or service delivery with service management.
    (re.compile(r"(?<![^ ])itsm(?![^ ])"), "it service management"),
    # Expand this specific business-software acronym without rewriting other
    # uses of CRM, such as customer-response management.
    (re.compile(r"(?<![^ ])crm(?![^ ])"), "customer relationship management"),
    # Normalize the role label while preserving surrounding tense and intent;
    # current, targeted, and desired roles remain distinguishable by their words.
    (re.compile(r"(?<![^ ])job titles(?![^ ])"), "positions"),
    (re.compile(r"(?<![^ ])job title(?![^ ])"), "position"),
    # These whole degree-question forms ask whether the same credential was
    # completed. Pursuing or studying toward it is deliberately not equivalent.
    (re.compile(r"(?<![^ ])have you (?:earned|completed) (?:a|your) bachelor(?:'| )?s degree(?![^ ])"), "have you earned a bachelors degree"),
    # Normalize only the skill-question stem; the skill and its context must
    # remain identical for experience wording to match prior use.
    (re.compile(r"(?<![^ ])do you have experience (?:with|using)(?![^ ])"),
     "have you used"),
    (re.compile(r"(?<![^ ])(what|which)(?![^ ])"), "which"),
    (re.compile(r"(?<![^ ])worked with(?![^ ])"), "used"),
    # "Tech stack" is a common shorthand for "technology stack". Keep this
    # as a whole-phrase rewrite so unrelated uses of "tech" or "stack" do
    # not become semantic matches.
    (re.compile(r"(?<![^ ])tech stack(?![^ ])"), "technology stack"),
)


def _semantic_question_key(value):
    # Normalize punctuation and case before the curated rewrites so browser and
    # backend matchers agree on hyphenated, comma-separated and curly-apostrophe
    # variants.
    canonical = normalize_question(value)
    for pattern, replacement in _SEMANTIC_QUESTION_REWRITES:
        canonical = pattern.sub(replacement, canonical)
    return normalize_question(canonical)


def _fuzzy_core_tokens(tokens):
    return tuple(token for token in tokens if token not in _FUZZY_FILLER_WORDS)


def _question_is_negated(value):
    """Conservatively detect common explicit negation words and contractions."""
    return bool(_QUESTION_NEGATION.search(value))


def _token_edit_distance(left, right):
    """Levenshtein distance over bounded question tokens, using linear memory."""
    previous = list(range(len(right) + 1))
    for row, left_token in enumerate(left, start=1):
        current = [row]
        for column, right_token in enumerate(right, start=1):
            current.append(min(
                current[-1] + 1,
                previous[column] + 1,
                previous[column - 1] + (left_token != right_token),
            ))
        previous = current
    return previous[-1]


def _requires_individual_answer_review(question):
    # Review imports this module for matching and confidence policy. Defer the
    # import so both reuse boundaries share its classifier without an import cycle.
    from services.answers.review import is_review_sensitive_question

    return is_review_sensitive_question(question)


def match_answer_question(question, saved_question, minimum_confidence=0.75):
    """Return a transparent local question match, or None when no safe match exists.

    The semantic tier covers only the explicit synonym rewrites above. It is not
    a general language model and does not classify answer meaning or sensitivity.
    """
    if (isinstance(minimum_confidence, bool)
            or not isinstance(minimum_confidence, (int, float))
            or not 0.75 <= minimum_confidence <= 1):
        raise ValueError("ANSWER_CONFIDENCE_POLICY_INVALID")
    if not isinstance(question, str) or not isinstance(saved_question, str):
        return None
    if (_requires_individual_answer_review(question)
            or _requires_individual_answer_review(saved_question)):
        return None
    normalized = normalize_question(question)
    saved_normalized = normalize_question(saved_question)
    if not normalized or not saved_normalized:
        return None
    # Edit distance can make a one-token polarity reversal look highly similar.
    # Keep exact wording reusable, but never infer across opposite polarity.
    if _question_is_negated(question) != _question_is_negated(saved_question):
        return None
    if bool(_ABILITY_NEGATION.search(question)) != bool(_ABILITY_NEGATION.search(saved_question)):
        return None
    if normalized == saved_normalized:
        # The ASCII key drops symbols and non-ASCII letters, so "C++" and "C#"
        # collide. Such a pair is a different question, not a variant.
        if not only_presentation_differs(question, saved_question):
            return None
        score = (EXACT_APPROVED_SCORE if question.strip() == saved_question.strip()
                 else NORMALIZED_APPROVED_SCORE)
        return {"method": "EXACT_NORMALIZATION", "score": score} if score >= minimum_confidence else None
    if _semantic_question_key(question) == _semantic_question_key(saved_question):
        score = STRONG_SEMANTIC_SCORE
        return {"method": "CURATED_SEMANTIC", "score": score} if score >= minimum_confidence else None

    left = normalized.split(" ")
    right = saved_normalized.split(" ")
    # Fuzzy matching allows only no-meaning filler word differences; token
    # substitutions, insertions and deletions of anything else are rejected.
    left_core = _fuzzy_core_tokens(left)
    if not left_core or left_core != _fuzzy_core_tokens(right):
        return None
    length = max(len(left), len(right))
    if length > 40:
        return None
    distance = _token_edit_distance(left, right)
    # Round half up at three decimals identically to the browser matcher.
    thousandths = ((length - distance) * 2000 + length) // (2 * length)
    score = thousandths / 1000
    if score < minimum_confidence:
        return None
    return {"method": "FUZZY", "score": score}


def _recover_private_answer_export(path, content, digest):
    """Reuse only one owned regular file with the expected immutable bytes.

    Restrict that exact open file before committing a recovered document. Never
    chmod an alias, a hard-linked unrelated file, or a mismatched crash artifact.
    Windows retains the deployment directory's ACL; POSIX mode is not a Windows
    ACL guarantee.
    """
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as existing_file:
            if os.name == "nt":
                require_private_file_descriptor(existing_file.fileno())
            metadata = os.fstat(existing_file.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise ValueError(_PATH_ERROR)
            existing = existing_file.read(len(content) + 1)
            if existing != content or hashlib.sha256(existing).hexdigest() != digest:
                raise ValueError("Answer export path contains different immutable bytes")
            if os.name == "posix":
                os.fchmod(existing_file.fileno(), 0o600)
                os.fsync(existing_file.fileno())
    except (OSError, PrivateStorageError):
        raise ValueError("ANSWER_EXPORT_STORAGE_UNAVAILABLE") from None


def _create_private_export_directory(path, *, parents=False):
    try:
        if os.name == "nt":
            create_private_directory(path, create_parents=parents)
        else:
            path.mkdir(mode=0o700, parents=parents, exist_ok=True)
    except PrivateStorageError:
        raise ValueError("ANSWER_EXPORT_STORAGE_UNAVAILABLE") from None
    except OSError:
        raise ValueError("ANSWER_EXPORT_STORAGE_UNAVAILABLE") from None


def export_answers(store, application_id, output_dir, items, *, require_profile_gate=None):
    _root, application_root = _answer_export_application_root(output_dir, application_id)
    _create_private_export_directory(application_root, parents=True)
    with _export_lock(application_id):
        with store.engine.begin() as connection:
            if store.engine.dialect.name == "sqlite":
                # SQLite has no row locks. Reserve the writer before reading the
                # approval snapshot so profile updates cannot overtake the export.
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            if store.engine.dialect.name == "postgresql":
                lock_key = int.from_bytes(hashlib.sha256(
                    f"mjobs-answer-export:{application_id}".encode("utf-8")).digest()[:8],
                    byteorder="big", signed=True)
                connection.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"),
                                   {"lock_key": lock_key})
            application = connection.execute(select(m.applications).where(
                m.applications.c.id == application_id)).mappings().one_or_none()
            if application is None:
                raise ValueError("Application is unavailable")
            profile_id = application["profile_id"]
            profile_lock = select(m.profiles.c.id).where(m.profiles.c.id == profile_id)
            if store.engine.dialect.name == "postgresql":
                profile_lock = profile_lock.with_for_update()
            if connection.execute(profile_lock).scalar_one_or_none() is None:
                raise ValueError("Application profile is unavailable")
            # Keep approval eligibility and the immutable document record inside
            # the same transaction as the profile-row lock. A substantive profile
            # edit must wait until this export commits.
            profile = store.profile(profile_id, connection=connection)
            if require_profile_gate is not None:
                # Evaluated under the profile-row lock so a concurrent switch edit cannot race it.
                require_profile_gate(profile)
            policy = get_answer_confidence_policy(store, profile_id, connection=connection)
            bank = {row["id"]: row for row in profile.get("answers", [])}
            approvals = active_answer_approvals(store, profile, connection=connection)
            used_questions = set()
            exported = []
            manifest = []
            for item in items:
                question = item.question.strip()
                answer = item.text.strip()
                normalized = normalize_question(question)
                if not normalized or normalized in used_questions:
                    raise ValueError("Each application question must be present once")
                used_questions.add(normalized)
                answer_id = item.answer_id
                generated_fact_ids = getattr(item, "generated_fact_ids", None)
                saved_question = None
                match = None
                if answer_id:
                    if generated_fact_ids is not None:
                        raise ValueError(
                            "An exported answer cannot be both reused and generated")
                    reusable = bank.get(answer_id)
                    if reusable is None or not reusable.get("question"):
                        raise ValueError("Reusable answer is unavailable in this application profile snapshot")
                    if (_requires_individual_answer_review(question)
                            or _requires_individual_answer_review(reusable["question"])):
                        raise ValueError("Sensitive or legal questions require an answer entered for this application")
                    match = match_answer_question(
                        question, reusable["question"],
                        minimum_confidence=policy["minimum_question_match_confidence"])
                    if match is None:
                        raise ValueError("Reusable answer question did not meet a supported match threshold")
                    tier = saved_match_confidence(match)
                    if not confidence_allowed(tier, policy):
                        raise ValueError(
                            "Reusable answer question did not meet the configured confidence tier threshold")
                    if (not reusable["verified"] or not reusable["user_approved"]
                            or reusable["confidence"] < policy["minimum_saved_answer_confidence"]):
                        raise ValueError("Reusable answer needs deliberate verification and approval first")
                    if reusable["text"].strip() != answer:
                        raise ValueError("Review the saved answer text before exporting it")
                    from services.documents.answer_auto_reuse import (
                        classify_auto_reuse_question,
                        is_safe_auto_reuse_answer,
                    )
                    if (classify_auto_reuse_question(question) is None
                            or classify_auto_reuse_question(reusable["question"]) is None):
                        raise ValueError(
                            "Only allowlisted low-risk questions can reuse a saved answer; "
                            "review this question for this application")
                    if not is_safe_auto_reuse_answer(question, answer):
                        raise ValueError(
                            "This saved answer needs review for this application")
                    if not is_answer_approved(approvals, question, answer):
                        raise ValueError(
                            "Approve this exact answer for this question before exporting it")
                    source = reusable["source"]
                    confidence = reusable["confidence"]
                    saved_question = reusable["question"]
                elif generated_fact_ids is not None:
                    if (_requires_individual_answer_review(question)):
                        raise ValueError(
                            "Sensitive or legal questions require an answer entered for this application")
                    from services.documents.answer_auto_reuse import is_auto_reuse_question
                    if not is_auto_reuse_question(question):
                        raise ValueError(
                            "Only allowlisted low-risk questions can reuse a saved answer; "
                            "review this question for this application")
                    if (isinstance(generated_fact_ids, (list, tuple))
                            and len(set(generated_fact_ids)) != len(generated_fact_ids)):
                        raise ValueError("Generated factual evidence must be unique")
                    tier = generated_factual_confidence(
                        question, answer, generated_fact_ids, profile.get("facts", []),
                        minimum_fact_confidence=policy["minimum_saved_answer_confidence"])
                    if (tier["tier"] != "GENERATED_FACTUAL"
                            or not confidence_allowed(tier, policy)):
                        raise ValueError(
                            "Generated factual answer did not meet the approved-fact confidence threshold")
                    if not is_answer_approved(
                            approvals, question, answer, generated_fact_ids):
                        raise ValueError(
                            "Approve this exact answer for this question before exporting it")
                    source = "Generated from approved profile facts"
                    confidence = None
                else:
                    tier = unknown_confidence("NO_SAVED_ANSWER_EVIDENCE")
                    source = "Entered and reviewed for this application"
                    confidence = None
                validate_avoid_list(answer, profile.get('preferences'),
                                    f'application answer {len(manifest) + 1}')
                exported.extend((f"Question: {question}", f"Answer: {answer}", ""))
                manifest.append({"question": question, "answer_id": answer_id,
                                 "source": source, "confidence": confidence,
                                 "minimum_saved_answer_confidence": policy["minimum_saved_answer_confidence"],
                                 "minimum_question_match_confidence": policy["minimum_question_match_confidence"],
                                 "answer_mode": ("REVIEWED_REUSE" if answer_id else
                                                 "GENERATED_FACTUAL" if generated_fact_ids is not None
                                                 else "USER_ENTERED"),
                                 "saved_question": saved_question,
                                 "match_method": match["method"] if match else None,
                                 "match_score": match["score"] if match else None,
                                 "confidence_tier": tier["tier"],
                                 "confidence_tier_score": tier["score"],
                                 "confidence_reason": tier["reason"],
                                 **({"generated_fact_ids": list(generated_fact_ids)}
                                    if generated_fact_ids is not None else {})})

            provenance = capture_document('screening_answers', 'reviewed-application-answers-v1',
                                          'manual-reviewed-answers-v1')
            content = ("\n".join(exported).rstrip() + "\n").encode("utf-8")
            latest = connection.execute(select(func.max(m.documents.c.version)).where(
                m.documents.c.application_id == application_id,
                m.documents.c.kind == "application-answer-export")).scalar_one_or_none()
            version = (latest or 0) + 1
            document_id = identity(application_id, "application-answer-export", version)
            digest = hashlib.sha256(content).hexdigest()
            file_name = f"{document_id}-{digest}.txt"
            relative = f"answers/{version}/{file_name}"
            path = _answer_export_path(application_root, version, file_name)
            _create_private_export_directory(application_root / "answers")
            _create_private_export_directory(path.parent)
            path = _answer_export_path(application_root, version, file_name)
            # Content-address the immutable path so a crash after file creation
            # but before the DB commit cannot poison a later attempt at this
            # version. Reuse only byte-identical output at the same digest path.
            if path.exists():
                _recover_private_answer_export(path, content, digest)
            else:
                # tempfile creates owner-only bytes from the first write on
                # POSIX, even with a permissive umask. Atomic replacement keeps
                # that mode; a process death leaves only a private temp file.
                path = _answer_export_path(application_root, version, file_name)
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(
                            mode="w+b", prefix=f".{path.name}.", suffix=".tmp",
                            dir=path.parent, delete=False) as output:
                        temporary = Path(output.name)
                        if os.name == "nt":
                            require_private_file_descriptor(output.fileno())
                        output.write(content)
                        output.flush()
                        os.fsync(output.fileno())
                    path = _answer_export_path(application_root, version, file_name)
                    os.replace(temporary, path)
                except (OSError, PrivateStorageError):
                    raise ValueError("ANSWER_EXPORT_STORAGE_UNAVAILABLE") from None
                finally:
                    if temporary is not None:
                        # Preserve the original fixed storage/path error if
                        # cleanup is unavailable; the orphan is already private.
                        with suppress(OSError):
                            temporary.unlink(missing_ok=True)
            record = {"id": document_id, "application_id": application_id,
                      "kind": "application-answer-export", "version": version,
                      "profile_version": profile["version"], "files": {"txt": relative},
                      "fact_ids": [], "sha256": {"txt": digest},
                      "template": "reviewed-application-answers-v1",
                      "created_at": datetime.now(timezone.utc).isoformat(),
                      "generation_model": "manual-reviewed-answers-v1",
                      "generation_context": {"mode": "REVIEWED_APPLICATION_ANSWERS",
                          "prompt_provenance": provenance,
                          "application_id": application_id, "profile_id": application["profile_id"],
                          "profile_version": profile["version"], "items": manifest}}
            try:
                upsert(connection, m.documents, record)
                store._audit(connection, application_id, "APPLICATION_ANSWERS_EXPORTED",
                              {"document_id": document_id, "version": version,
                               "sha256": digest, "item_count": len(manifest)})
            except Exception:
                path.unlink(missing_ok=True)
                raise
    return record
