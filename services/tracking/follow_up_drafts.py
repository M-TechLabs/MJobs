"""Read-only, history-grounded application follow-up draft candidates."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re

from services.tracking.applications import list_application_tracking


_ALLOWED_ATTRIBUTIONS = {"USER_REPORTED", "EXTERNAL_USER_REPORTED"}
_CHARACTER_LIMITS = {"subject": 120, "email_body": 500, "dm_body": 280}
# Redact whole @tokens, including Unicode/combining marks and attached text.
# Token scanning avoids leaving address fragments after a partial domain match.
_CONTACT_TOKEN = re.compile(r"[^\s<>]+")
_URL = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>]+|\b(?:[A-Z0-9-]+\.)+[A-Z]{2,}(?:/[^\s<>]*)?")
_PHONE = re.compile(
    r"(?<!\w)(?P<number>[+\uff0b]?[(\uff08]?\d"
    r"[\d().\uff08\uff09\uff0e\s\-\u2010-\u2015\u2212\uff0d]{5,}\d)"
    r"(?:\s*(?i:x|\uff58|ext(?:ension)?[.\uff0e]?|#|\uff03)\s*\d+)?(?!\w)"
)


def _aware_datetime(value, *, label):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{label} must be an ISO-8601 datetime") from exc
    else:
        raise ValueError(f"{label} must be an ISO-8601 datetime")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{label} must include a timezone")
    return parsed


def _scrub_contact_token(match):
    value = match.group(0)
    return " [redacted] " if "@" in value or "\uff20" in value else value


def _scrub_phone(match):
    value = match.group(0)
    # An extension must not turn a short non-phone number into a contact.
    number = match.group("number")
    return " [redacted] " if sum(character.isdigit() for character in number) >= 7 else value


def _scrub_dynamic(value):
    if not isinstance(value, str):
        value = ""
    # Contact-bearing tokens are removed before URL/domain matching can split them.
    value = _CONTACT_TOKEN.sub(_scrub_contact_token, value)
    value = _URL.sub(" [redacted] ", value)
    value = _PHONE.sub(_scrub_phone, value)
    return re.sub(r"\s+", " ", value).strip()


def _latest_status(history):
    statuses = [event for event in history
                if isinstance(event, dict) and event.get("type") == "status"]
    if not statuses:
        return None
    # list_application_tracking already returns sequence/time/id ordered history.
    return statuses[-1]


def _reported_time(status, history):
    """Resolve an external report's durable application date by adjacent sequence."""
    if status.get("attribution") != "EXTERNAL_USER_REPORTED":
        value = status.get("timestamp")
        return _aware_datetime(value, label="reported_at"), value

    status_sequence = status.get("sequence")
    linked_reports = []
    if isinstance(status_sequence, int) and not isinstance(status_sequence, bool):
        linked_reports = [
            event for event in history
            if isinstance(event, dict)
            and event.get("type") == "external_application"
            and isinstance(event.get("sequence"), int)
            and not isinstance(event.get("sequence"), bool)
            and event["sequence"] + 1 == status_sequence
        ]
    if linked_reports:
        # Duplicate matching sequence entries are corrupt/ambiguous. Fail closed.
        if len(linked_reports) != 1:
            raise ValueError("External applied event sequence is ambiguous")
        value = linked_reports[0].get("applied_at")
        if not isinstance(value, str):
            raise ValueError("Linked external applied_at must be a timestamp")
        return _aware_datetime(value, label="reported_at"), value

    # Older/synthetic EXTERNAL_USER_REPORTED status rows may have no linked report.
    value = status.get("timestamp")
    return _aware_datetime(value, label="reported_at"), value


def _bounded(value, limit):
    return value[:limit]


def _clock(now):
    if now is None:
        return datetime.now(timezone.utc)
    if not isinstance(now, datetime):
        raise ValueError("now must be a timezone-aware datetime")
    return _aware_datetime(now, label="now")


def _draft_identity(candidate, status_sequence):
    """Content-addressed draft ID: stable across time, bound to the reported status event.

    Excludes ``days_quiet`` and any quiet-days threshold so the identity does not
    change as the clock advances. The status sequence ties it to one append-only
    tracking event.
    """
    payload = json.dumps({
        "application_id": candidate["application_id"],
        "job_id": candidate["job_id"],
        # Full scrubbed values: the drafted text truncates these, so they must
        # be hashed separately or distinct applications could share an ID.
        "job_title": candidate["job_title"],
        "company": candidate["company"],
        "status_sequence": status_sequence,
        "reported_at": candidate["reported_at"],
        "attribution": candidate["attribution"],
        "email_subject": candidate["email_subject"],
        "email_body": candidate["email_body"],
        "dm_body": candidate["dm_body"],
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def application_follow_up_draft(store, profile_id, row, *, now=None, tracking=None):
    """Return ``(candidate, status_sequence, draft_id, reported_at)`` for one application.

    Applies no quiet-days threshold: the caller decides whether to display it.
    Returns None when the latest status is not a user-reported applied status.
    Read-only; nothing is persisted or sent.
    """
    clock = _clock(now)
    if tracking is None:
        tracking = list_application_tracking(store, profile_id, [row["id"]]).get(row["id"], {})
    history = tracking.get("history", [])
    latest = _latest_status(history)
    if (latest is None or latest.get("status") != "APPLIED"
            or latest.get("attribution") not in _ALLOWED_ATTRIBUTIONS):
        return None
    status_sequence = latest.get("sequence")
    if isinstance(status_sequence, bool) or not isinstance(status_sequence, int):
        return None
    try:
        reported_at, reported_at_value = _reported_time(latest, history)
    except ValueError:
        return None
    title = _scrub_dynamic(row.get("title"))
    company = _scrub_dynamic(row.get("company"))
    date = reported_at.date().isoformat()
    subject = _bounded(f"Following up: {title} at {company}", _CHARACTER_LIMITS["subject"])
    email_body = _bounded(
        f"Hello,\n\nI applied for the {title} position at {company} on {date}. "
        "I’m checking whether there are any updates on my application. "
        "Thank you for your time.",
        _CHARACTER_LIMITS["email_body"],
    )
    dm_body = _bounded(
        f"Hi, I applied for {title} at {company} on {date}. "
        "I’m checking whether there are any updates. Thank you.",
        _CHARACTER_LIMITS["dm_body"],
    )
    candidate = {
        "application_id": row["id"],
        "job_id": row["job_id"],
        "job_title": title,
        "company": company,
        "days_quiet": (clock - reported_at).days,
        "reported_at": reported_at_value,
        "attribution": latest["attribution"],
        "verified": False,
        "email_subject": subject,
        "email_body": email_body,
        "dm_body": dm_body,
        "character_limits": dict(_CHARACTER_LIMITS),
    }
    return candidate, status_sequence, _draft_identity(candidate, status_sequence), reported_at


def draft_follow_up_candidates(store, profile_id, quiet_days, *, now=None):
    """Return deterministic drafts for quiet, user-reported applied statuses.

    This function only reads persisted applications and their append-only tracking
    history. Drafts are returned to the caller and are never persisted or sent.
    """
    if isinstance(quiet_days, bool) or not isinstance(quiet_days, int) or not 1 <= quiet_days <= 90:
        raise ValueError("quiet_days must be an integer from 1 to 90")
    clock = _clock(now)

    # Preserve the store's established missing-profile error contract.
    store.profile(profile_id)
    applications = store.applications(profile_id)
    tracking_by_application = list_application_tracking(
        store, profile_id, [row["id"] for row in applications])
    candidates = []
    threshold = timedelta(days=quiet_days)

    for row in applications:
        tracking = tracking_by_application.get(row["id"], {})
        latest = _latest_status(tracking.get("history", []))
        if (latest is None or latest.get("status") != "APPLIED"
                or latest.get("attribution") not in _ALLOWED_ATTRIBUTIONS):
            continue
        try:
            reported_at, _reported_time_value = _reported_time(
                latest, tracking.get("history", []))
        except ValueError:
            continue
        if clock - reported_at < threshold:
            continue
        draft = application_follow_up_draft(store, profile_id, row, now=clock, tracking=tracking)
        if draft is not None:
            candidates.append(draft[0])

    candidates.sort(key=lambda candidate: (candidate["reported_at"], candidate["application_id"]))
    return {"quiet_days": quiet_days, "candidates": candidates}
