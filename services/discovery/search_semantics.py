"""Deterministic job/search semantics for filtering and normalized facets."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from math import asin, cos, radians, sin, sqrt
import re
import unicodedata

from services.company_discovery.capabilities import feed_capabilities
from services.discovery.sources.contract import SourceCapability

REMOTE_TYPES = {
    "REMOTE_WORLDWIDE",
    "REMOTE_US",
    "REMOTE_COUNTRY",
    "REMOTE_SPECIFIC_STATES",
    "HYBRID",
    "ONSITE",
    "UNKNOWN",
}
EMPLOYMENT_TYPES = {
    "FULL_TIME", "PART_TIME", "CONTRACT", "CONTRACT_TO_HIRE",
    "TEMPORARY", "INTERNSHIP", "OTHER", "UNKNOWN",
}
EXPERIENCE_LEVELS = {
    "INTERNSHIP", "ENTRY", "JUNIOR", "ASSOCIATE", "MID", "SENIOR",
    "LEAD", "MANAGER", "DIRECTOR", "EXECUTIVE", "UNKNOWN",
}
SALARY_PERIODS = {"HOUR", "YEAR", "UNKNOWN"}
SALARY_SOURCES = {"EMPLOYER_PROVIDED", "SOURCE_PROVIDED", "ESTIMATED", "UNKNOWN"}
DATE_WINDOWS = {"ANY", "LAST_HOUR", "TODAY", "LAST_24_HOURS", "LAST_3_DAYS", "LAST_7_DAYS", "LAST_30_DAYS", "CUSTOM"}
US_STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}
US_STATES = frozenset(US_STATE_NAMES)
_STATE_CODES_BY_NAME = {name.casefold(): code for code, name in US_STATE_NAMES.items()}


def normalize_us_state(value):
    normalized = re.sub(r"[^a-z]+", " ", str(value or "").casefold()).strip()
    return normalized.upper() if normalized.upper() in US_STATES else _STATE_CODES_BY_NAME.get(normalized)


_LOCATION_ARRANGEMENT_SUFFIX = re.compile(
    r"\s*\(\s*(?:hybrid|on[- ]?site|onsite|remote)\s*\)\s*$", re.I,
)
_LOCAL_ARRANGEMENT_PREFIX = re.compile(r"^(?:hybrid|on[- ]?site)\s*[-–—:]\s*", re.I)
_US_ZIP = r"[0-9]{5}(?:-[0-9]{4})?"
_LOCATION_CITY_STATE = re.compile(
    rf"(?P<city>[^\W\d_][\w. '’\-]*?)[ \t]+(?P<state>[A-Za-z]{{2}})(?:[ \t]+{_US_ZIP})?",
)


def _normalize_location_state(value):
    text = str(value or "").strip()
    if suffix := _LOCATION_ARRANGEMENT_SUFFIX.search(text):
        text = text[:suffix.start()].strip()
    text = re.sub(rf"[ \t]+{_US_ZIP}$", "", text)
    return None if re.search(r"\d", text) else normalize_us_state(text)

def _fold(value):
    return unicodedata.normalize("NFC", str(value or "")).casefold()

def normalize_employment_type(text):
    value = _fold(text)
    checks = (
        ("CONTRACT_TO_HIRE", (r"contract[- ]to[- ]hire", r"contract to hire")),
        ("FULL_TIME", (r"\bfull[- ]time\b", r"\bfte\b")),
        ("PART_TIME", (r"\bpart[- ]time\b",)),
        ("INTERNSHIP", (r"\bintern(ship)?\b",)),
        ("TEMPORARY", (r"\btemporary\b", r"\btemp\b")),
        ("CONTRACT", (r"\bcontract(or)?\b", r"\b1099\b")),
    )
    for result, patterns in checks:
        if any(re.search(pattern, value) for pattern in patterns):
            return result
    return "UNKNOWN"

def normalize_experience_level(text):
    value = str(text or "")
    folded = value.casefold()
    patterns = (
        ("EXECUTIVE", r"\b(chief|c-suite|vice president|vp)\b"),
        ("DIRECTOR", r"\bdirector\b"),
        ("MANAGER", r"\bmanager\b"),
        ("LEAD", r"\b(lead|principal|staff)\b"),
        ("SENIOR", r"\b(senior|sr\.?)(?:\s|$)"),
        ("MID", r"\b(mid[- ]level|midlevel|intermediate)\b"),
        ("ASSOCIATE", r"\bassociate\b"),
        ("JUNIOR", r"\b(junior|jr\.?)(?:\s|$)"),
        ("ENTRY", r"\b(entry[- ]level|entry level|new grad(?:uate)?)\b"),
        ("INTERNSHIP", r"\b(internship|intern)\b"),
    )
    for level, pattern in patterns:
        match = re.search(pattern, folded, re.I)
        if match:
            return {"level": level, "raw": value[match.start():match.end()].strip()}
    return {"level": "UNKNOWN", "raw": None}


def _money_value(value):
    compact = str(value).replace("$", "").replace(",", "").strip()
    multiplier = 1000 if compact.casefold().endswith("k") else 1
    if multiplier != 1:
        compact = compact[:-1]
    try:
        return round(float(compact) * multiplier, 2)
    except ValueError:
        return None


def parse_salary(text, source="UNKNOWN"):
    if source not in SALARY_SOURCES:
        raise ValueError("Salary source is invalid")
    value = str(text or "")
    amount = r"\$\s*\d[\d,]*(?:\.\d+)?\s*[kK]?"
    amount_optional_currency = r"\$?\s*\d[\d,]*(?:\.\d+)?\s*[kK]?"
    period = "HOUR" if re.search(r"(?:/|per\s+)?(?:hour|hr)\b|hourly", value, re.I) else (
        "YEAR" if re.search(r"(?:/|per\s+)?(?:year|yr)\b|annual(?:ly)?", value, re.I) else "UNKNOWN"
    )
    range_match = re.search(fr"(?P<low>{amount})\s*(?:-|–|—|to)\s*(?P<high>{amount_optional_currency})", value, re.I)
    if range_match:
        low = _money_value(range_match.group("low"))
        high = _money_value(range_match.group("high"))
        if low is not None and high is not None and low <= high:
            return {"salary_min": low, "salary_max": high, "salary_period": period, "currency": "USD",
                    "salary_source": source, "salary_raw": range_match.group(0).strip()}
    up_to = re.search(fr"\bup\s+to\s+(?P<amount>{amount})", value, re.I)
    if up_to:
        high = _money_value(up_to.group("amount"))
        return {"salary_min": None, "salary_max": high, "salary_period": period, "currency": "USD",
                "salary_source": source, "salary_raw": up_to.group(0).strip()}
    starting = re.search(fr"\bstarting\s+at\s+(?P<amount>{amount})", value, re.I)
    if starting:
        low = _money_value(starting.group("amount"))
        return {"salary_min": low, "salary_max": None, "salary_period": period, "currency": "USD",
                "salary_source": source, "salary_raw": starting.group(0).strip()}
    plus = re.search(fr"(?P<amount>{amount})\s*\+", value, re.I)
    if plus:
        low = _money_value(plus.group("amount"))
        return {"salary_min": low, "salary_max": None, "salary_period": period, "currency": "USD",
                "salary_source": source, "salary_raw": plus.group(0).strip()}
    single = re.search(fr"(?P<amount>{amount})", value, re.I)
    if single:
        exact = _money_value(single.group("amount"))
        return {"salary_min": exact, "salary_max": exact, "salary_period": period, "currency": "USD",
                "salary_source": source, "salary_raw": single.group(0).strip()}
    return {"salary_min": None, "salary_max": None, "salary_period": "UNKNOWN", "currency": None,
            "salary_source": "UNKNOWN", "salary_raw": None}


_RELATIVE_TIMESTAMP = re.compile(r"(\d{1,6})\s+(minute|hour|day)s?\s+ago", re.I)
_RSS_TIMESTAMP = re.compile(
    r'(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),\s+)?\d{1,2}\s+'
    r'(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{4}\s+'
    r'\d{2}:\d{2}(?::\d{2})?\s+(?:[+-]\d{4}|GMT|UT)', re.I)


def parse_timestamp(value, *, reference_at=None):
    """Parse source time; relative claims require an explicit observation UTC."""
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            if _RSS_TIMESTAMP.fullmatch(str(value).strip()):
                try:
                    parsed = parsedate_to_datetime(str(value).strip())
                except (ValueError, TypeError, OverflowError):
                    return None
                # RSS must supply a known offset; do not assign a local zone to
                # an absent/unknown timezone such as RFC's -0000 convention.
                if parsed.tzinfo is None:
                    return None
            else:
                match = _RELATIVE_TIMESTAMP.fullmatch(str(value).strip())
                reference = parse_timestamp(reference_at) if reference_at is not None else None
                if not match or reference is None:
                    return None
                try:
                    return reference - timedelta(**{match[2].lower() + 's': int(match[1])})
                except (ValueError, OverflowError):
                    return None
    try:
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def normalize_reported_timestamp(value, *, reference_at, previous=None):
    """Retain the source claim and its first observation, never a moving now()."""
    previous = previous or {}
    relative = _RELATIVE_TIMESTAMP.fullmatch(str(value or '').strip())
    if relative:
        # A mutable age label is not proof of republication. Retain the first
        # normalized claim and its original reference; latest wording remains
        # available in the immutable source posting snapshots.
        prior_value = previous.get('reported_posted_at')
        prior_relative = _RELATIVE_TIMESTAMP.fullmatch(str(prior_value or '').strip())
        prior_reference = (parse_timestamp(previous.get('reported_posted_at_reference_at'))
            or parse_timestamp(previous.get('observed_at'))
            or parse_timestamp(previous.get('last_collected_at'))
            or parse_timestamp(previous.get('first_seen_at')))
        prior = parse_timestamp(prior_value, reference_at=prior_reference)
        if prior is not None:
            precision = previous.get('reported_posted_at_precision')
            if precision not in {'MINUTE', 'HOUR', 'DAY', 'SOURCE'}:
                precision = prior_relative[2].upper() if prior_relative else 'SOURCE'
            return {
                'reported_posted_at': prior.isoformat(),
                # Legacy relative text is the prior claim itself. A saved
                # absolute UTC value does not reveal its original source words;
                # immutable posting snapshots retain those when raw is unknown.
                'reported_posted_at_raw': previous.get('reported_posted_at_raw',
                    prior_value if prior_relative else None),
                'reported_posted_at_precision': precision,
                'reported_posted_at_reference_at': prior_reference.isoformat() if prior_relative else
                    previous.get('reported_posted_at_reference_at'),
            }
    reference = parse_timestamp(reference_at) if relative else None
    parsed = parse_timestamp(value, reference_at=reference)
    return {
        'reported_posted_at': parsed.isoformat() if parsed else None,
        'reported_posted_at_raw': value,
        'reported_posted_at_precision': relative[2].upper() if parsed and relative else (
            'SOURCE' if parsed else 'UNKNOWN'),
        'reported_posted_at_reference_at': reference.isoformat() if relative and reference else None,
    }


def effective_job_timestamp(job):
    attrs = dict(job.get("attributes") or {})
    reported = attrs.get('reported_posted_at')
    if reported is not None and reported != '':
        return parse_timestamp(reported, reference_at=(
            attrs.get('reported_posted_at_reference_at') or attrs.get('first_seen_at')))
    # An invalid supplied claim is unknown, not evidence of a recent posting.
    raw = attrs.get('reported_posted_at_raw')
    if raw is not None and raw != '':
        return None
    return parse_timestamp(attrs.get('first_seen_at'))


def _date_window_bounds(criteria, at):
    window = criteria.get("date_window", "ANY")
    if window == "ANY":
        return None, None
    if window == "LAST_HOUR":
        return at - timedelta(hours=1), at
    if window == "TODAY":
        return at.replace(hour=0, minute=0, second=0, microsecond=0), at
    days = {"LAST_24_HOURS": 1, "LAST_3_DAYS": 3, "LAST_7_DAYS": 7, "LAST_30_DAYS": 30}
    if window in days:
        return at - timedelta(days=days[window]), at
    if window == "CUSTOM":
        return parse_timestamp(criteria.get("date_start")), parse_timestamp(criteria.get("date_end"))
    raise ValueError("Date window is invalid")


_POSTING_LIST_MARKER = r"(?:(?:[-*\u2022]|\d{1,3}[.)])[ \t]+)?"
_POSTING_CLAUSE_START = rf"(?:^|[.!?;\r\n])[ \t]*{_POSTING_LIST_MARKER}"
_ATTENDANCE_FREQUENCY = r"(?:occasional|regular|weekly|monthly)"
_REQUIRED_ONSITE = re.compile(
    rf"\b(?P<active>requires?|requiring)\s+(?:{_ATTENDANCE_FREQUENCY}\s+|"
    r"(?:\d{1,2}|one|two|three|four|five)\s+days?\s+(?:(?:per|a)\s+(?:week|month|quarter)\s+)?)?"
    r"on[- ]?site\b(?=[ \t]*(?:(?:attendance|work|visits?|presence|days?)\b|"
    r"at\s+(?:(?:the|a)\s+)?(?:office|workplace|client\s+site|work\s+site)\b|[.!?;,\n]|$))"
    rf"|\b(?:{_ATTENDANCE_FREQUENCY}\s+)?on[- ]?site\s+(?:attendance|work|visits?)\s+"
    r"(?:is|are|may\s+be)\s+required\b",
    re.I,
)
_HYBRID_WORK_CONTEXT = re.compile(
    r"\bhybrid\s+(?:work(?:place| arrangement)?|schedule|arrangement|role|position|onsite)\b"
    r"|\b(?:role|position|(?:work\s+)?schedule|work\s+arrangement)\s+"
    r"(?:is|will be|remains)\s+hybrid(?=[ \t]*(?:[.!?;,:\n(]|$))"
    r"|\b(?:role|position)\s*\(\s*hybrid\s*\)"
    r"|(?:^|[.!?;\n])\s*hybrid\s*\((?=[^)]*\b(?:\d+|one|two|three|four|five)\s+days?\b)[^)]*\)"
    r"|\b(?:\d+|one|two|three|four|five)\s+days?\b[^.!?;\n]*\(\s*hybrid\s*\)"
    r"|(?:^|[.!?;\n])\s*hybrid(?:\s*[-–—:]\s*|[.!?;\n]|$)",
    re.I,
)
_ARRANGEMENT_PREFIX_NONREQUIREMENT = re.compile(
    r"\b(?:no|not|without(?:\s+(?:a|any))?|"
    r"(?:(?:does|do)\s+not|doesn['’]t|don['’]t)\s+(?:require|have)(?:\s+(?:an?|any))?|"
    r"is\s+not\s+required|isn['’]t\s+required)\s*$"
    r"|\bno\s+(?:need|requirement|expectation)\s+for\s*$",
    re.I,
)
_HYBRID_TRAILING_NONREQUIREMENT = re.compile(
    r"[ \t]+(?:(?:schedule|requirement|arrangement)[ \t]+)?"
    r"(?:(?:is|are)[ \t]+not|isn['’]t|aren['’]t)[ \t]+(?:required|mandatory|expected)\b",
    re.I,
)
_ONSITE_NONREQUIREMENT = re.compile(
    r"\b(?:no[ \t]+(?:occasional|regular|weekly|monthly)|never|no[ \t]+longer)[ \t]*$",
    re.I,
)
_ONSITE_REQUIREMENT_SUBJECT = re.compile(
    r"(?:(?:(?:this|the|a)\s+)?(?:role|position|job|work\s+schedule)|"
    r"(?:(?:our|the|all)\s+)?(?:employees?|staff|workers?|candidates?|applicants?)|you|we)"
    r"(?:\s+(?:also|still|currently|regularly|occasionally|typically|frequently|sometimes|often|usually))?\s*$",
    re.I,
)
_ONSITE_ROLE_CONTEXT = re.compile(
    r"\bon[- ]?site\s+(?:role|position|job|schedule)\b"
    r"|\b(?:role|position|job|schedule)\s+(?:is|will be|remains)\s+(?:fully\s+)?on[- ]?site\b",
    re.I,
)


def _has_affirmative_hybrid_work_context(text):
    text = str(text or "")
    for match in _HYBRID_WORK_CONTEXT.finditer(text):
        clause_prefix = re.split(r"[.!?;\n,]", text[:match.start()])[-1]
        if (not _ARRANGEMENT_PREFIX_NONREQUIREMENT.search(clause_prefix)
                and not _HYBRID_TRAILING_NONREQUIREMENT.match(text, match.end())):
            return True
    return False


def _requires_onsite(text):
    text = str(text or "")
    for match in _REQUIRED_ONSITE.finditer(text):
        clause_prefix = re.split(r"[.!?;\r\n,]", text[:match.start()])[-1].lstrip()
        clause_prefix = re.sub(rf"^{_POSTING_LIST_MARKER}", "", clause_prefix)
        if (_ONSITE_NONREQUIREMENT.search(clause_prefix)
                or _ARRANGEMENT_PREFIX_NONREQUIREMENT.search(clause_prefix)):
            continue
        # A posting clause can state attendance without repeating the role as
        # its subject. Modifiers such as "equipment" change what is required.
        if not clause_prefix or (match["active"] and _ONSITE_REQUIREMENT_SUBJECT.fullmatch(clause_prefix)):
            return True
    return False


def _text_work_arrangement(location, description):
    remote = bool(re.search(r"\bremote\b", f"{location} {description}", re.I))
    attendance = _requires_onsite(description)
    if (re.search(r"\bhybrid\b", location, re.I)
            or _has_affirmative_hybrid_work_context(description) or (remote and attendance)):
        return "HYBRID", remote
    if remote:
        return "REMOTE", remote
    if attendance or re.search(r"\bon[- ]?site\b", location, re.I) or _ONSITE_ROLE_CONTEXT.search(description):
        return "ONSITE", remote
    return "UNKNOWN", remote


def classify_location(location_text, description=""):
    location = str(location_text or "").strip() or "Unknown"
    description = str(description or "")
    combined = f"{location} {description}"
    folded = combined.casefold()
    arrangement, remote_indicated = _text_work_arrangement(location, description)

    country = None
    country_location = location if remote_indicated else combined
    if (re.search(r"\b(united states|u.?s.?a?|us)\b", country_location, re.I)
            or (remote_indicated and _has_affirmative_us_country_evidence(description or ""))):
        country = "US"
    elif "canada" in folded:
        country = "CA"
    elif "united kingdom" in folded or re.search(r"\buk\b", folded):
        country = "GB"

    parts = [part.strip() for part in location.split(",") if part.strip()]
    city = None
    state = None
    if parts:
        first = _LOCAL_ARRANGEMENT_PREFIX.sub("", parts[0])
        if re.fullmatch(r"hybrid|on[- ]?site", first, re.I) and len(parts) > 2:
            first = parts[1]
        # A state beside the city is stronger evidence than a code-like word
        # or an unrelated state mentioned in the job description.
        state = next((code for part in reversed(parts[1:]) if (code := _normalize_location_state(part))), None)
        first_name = _LOCATION_ARRANGEMENT_SUFFIX.sub("", first)
        if not remote_indicated and state is None and re.fullmatch(r"[A-Za-z]{2}", first_name):
            code = first_name.upper()
            if code in US_STATES and (code != "CA" or country == "US") and country in {None, "US"}:
                state = code
                country = "US"
        elif not re.search(r"\b(remote|hybrid|onsite|on-site)\b", first, re.I):
            city = first[:200]
        if state is None:
            city_state = _LOCATION_CITY_STATE.fullmatch(first_name)
            if (city_state and (code := city_state["state"].upper()) in US_STATES
                    and not re.search(r"\b(remote|hybrid|onsite|on-site)\b", city_state["city"], re.I)):
                city = city_state["city"][:200]
                state = code

    restricted_states = set()
    if remote_indicated:
        restricted_states = _location_scope_states(location)
        declared_states = iter(_declared_residence_states(description or ""))
        if first_declaration := next(declared_states, None):
            restricted_states = first_declaration & restricted_states if restricted_states else first_declaration
            restricted_states.intersection_update(*declared_states)
    if state is None and restricted_states:
        state = min(restricted_states)

    remote_regions = []
    if arrangement == "HYBRID":
        remote_type = "HYBRID"
    elif restricted_states:
        remote_type = "REMOTE_SPECIFIC_STATES"
        remote_regions = sorted(restricted_states)
    elif arrangement == "ONSITE":
        remote_type = "ONSITE"
    elif remote_indicated and not _WORLDWIDE_WORK_DENIAL.search(description) and (
        re.fullmatch(_WORLDWIDE_LOCATION, _remote_scope_text(location), re.I)
        or _has_affirmative_worldwide_work(description)
    ):
        remote_type = "REMOTE_WORLDWIDE"
        remote_regions = ["WORLDWIDE"]
    elif remote_indicated and country == "US":
        remote_type = "REMOTE_US"
        remote_regions = ["US"]
    elif remote_indicated and country:
        remote_type = "REMOTE_COUNTRY"
        remote_regions = [country]
    elif remote_indicated:
        remote_type = "UNKNOWN"
    else:
        remote_type = "UNKNOWN"

    return {
        "remote_type": remote_type,
        "remote_regions": remote_regions,
        "remote_indicated": remote_indicated,
        "country": country,
        "state": state,
        "city": city,
        "location_text": location,
    }

_LOCALITY_CITY = re.compile(r"[^\W\d_][\w. '’\-]*")
_LOCALITY_PAIR_CUE = re.compile(r"(?<![\w])[^,;/|\r\n]+,\s*[A-Za-z]{2,}(?![A-Za-z])", re.I)
_US_COUNTRY_LOCATION = re.compile(r"United States(?: of America)?|USA|U\.S\.A\.?|U\.S\.?|US", re.I)


def _locality_evidence(location_text):
    """Use one complete locality, and distinguish conflicting text from missing data."""
    text = str(location_text or "").strip()
    reported = classify_location(text)
    if reported["country"] not in {None, "US"}:
        return {}, True
    parts = [part.strip() for part in text.split(",") if part.strip()]
    if parts and re.fullmatch(r"hybrid|on[- ]?site", parts[0], re.I):
        parts = parts[1:]
    if parts:
        parts[0] = _LOCAL_ARRANGEMENT_PREFIX.sub("", parts[0])
    if len(parts) > 1 and _US_COUNTRY_LOCATION.fullmatch(
            _LOCATION_ARRANGEMENT_SUFFIX.sub("", parts[-1]).strip()):
        parts.pop()

    complete = False
    if len(parts) == 2:
        city = _LOCATION_ARRANGEMENT_SUFFIX.sub("", parts[0]).strip()
        complete = bool(_LOCALITY_CITY.fullmatch(city) and _normalize_location_state(parts[1]))
    elif len(parts) == 1:
        locality = _LOCATION_ARRANGEMENT_SUFFIX.sub("", parts[0]).strip()
        city_state = _LOCATION_CITY_STATE.fullmatch(locality)
        complete = bool(_normalize_location_state(locality) or (
            city_state and city_state["state"].upper() in US_STATES
            and not re.search(r"\b(remote|hybrid|onsite|on-site)\b", city_state["city"], re.I)
        ))
    if complete and reported["state"]:
        return reported, False
    # Supported arrangement/country wrappers alone are not locality evidence.
    # A remaining city/region pair is explicit even when the region is a full name.
    return {}, bool(_LOCALITY_PAIR_CUE.search(", ".join(parts)))


_STATE_NAME = "|".join(sorted(map(re.escape, US_STATE_NAMES.values()), key=len, reverse=True))
# Postal abbreviations are uppercase in prose so that "in" and "or" are not interpreted as states.
_STATE_TOKEN = rf"\b(?:{_STATE_NAME}|(?-i:{'|'.join(sorted(US_STATES))}))\b"
_STATE_LIST = rf"{_STATE_TOKEN}(?:(?:\s*,\s*(?:(?:or|and)\s+)?|\s+(?:or|and)\s+|\s*/\s*){_STATE_TOKEN})*"
_STATE_TOKENS = re.compile(_STATE_TOKEN, re.I)
_APPLICANT_LOCATION = r"\b(?:applicants?|candidates?)\s+(?:(?:based|living|located|residing)\s+)?in\s+"
_APPLY_DENIED = (
    r"(?:(?:may|can)\s+not\s+apply|cannot\s+apply|"
    r"(?:are\s+not|aren['’]t)\s+(?:eligible|considered)|are\s+ineligible)\b"
)
_STATE_EXCLUSIONS = (
    re.compile(
        rf"\b(?:except(?:\s+for)?|excluding|(?:(?:cannot|can\s+not|do\s+not|don['’]t|unable\s+to)"
        rf"\s+hire|no\s+hiring)\s+in|not\s+(?:available|eligible|open)\s+"
        rf"(?:in|to\s+residents?\s+of))\s+(?P<states>{_STATE_LIST})",
        re.I,
    ),
    re.compile(
        rf"(?P<states>{_STATE_LIST})\s+residents?\s+{_APPLY_DENIED}",
        re.I,
    ),
    re.compile(
        rf"{_APPLICANT_LOCATION}(?P<states>{_STATE_LIST})\s+{_APPLY_DENIED}",
        re.I,
    ),
    re.compile(
        rf"\bnot\s+(?:available|open)\s+to\s+(?P<states>{_STATE_LIST})\s+residents?\b",
        re.I,
    ),
)
_RESIDENT_SCOPE_END = r"[!?;\r\n]|\.(?=\s|$)|$"
_RESIDENT_SCOPE = rf"(?:(?!{_RESIDENT_SCOPE_END}).)+?"
_RESIDENT_CLAUSE_BOUNDARIES = re.compile(r"[!?;\r\n]|\.(?=\s|$)")
_EXCLUSIVITY_PREFIX_NEGATION = re.compile(
    r"\b(?:not|never|no[ \t]+longer|isn['’]t|aren['’]t|wasn['’]t|weren['’]t)"
    r"(?:[ \t]+(?:necessarily|strictly|always))?[ \t]*$",
    re.I,
)
_OPEN_ONLY_PREFIX = re.compile(
    r"\b(?:open|available)[ \t]+(?:(?P<leading>only)[ \t]+to[ \t]+|to[ \t]+)",
    re.I,
)
_OPEN_ONLY_SUFFIX = re.compile(r"(?<=[ \t])only\b", re.I)
_NON_POSITIONAL_ELIGIBILITY_SUBJECT = re.compile(
    r"\b(?:benefits?|training|insurance|coverage|leave|reimbursement|compensation)"
    r"(?:[ \t]+(?:plans?|programs?|options?|polic(?:y|ies)))?[ \t]+"
    r"(?:(?:is|are|was|were|will[ \t]+be)[ \t]+)?$",
    re.I,
)
_STANDALONE_STATE_RESIDENTS_ONLY = re.compile(
    rf"{_POSTING_CLAUSE_START}(?P<states>{_STATE_LIST})\s+residents?\s+only(?=[ \t]*(?:[.!?;\r\n]|$))",
    re.I,
)
_APPLICANT_ALLOWED_STATES = re.compile(
    rf"{_APPLICANT_LOCATION}(?P<states>{_STATE_LIST})\s+"
    r"(?:(?:may|can)\s+apply|are\s+eligible)\b",
    re.I,
)
_ONLY_RESIDENTS_PREFIX = re.compile(r"\bonly[ \t]+", re.I)
_ONLY_RESIDENTS_APPLY_SUFFIX = re.compile(
    r"(?<=[ \t])(?:(?:may|can)[ \t]+apply\b|"
    rf"are[ \t]+eligible\b(?=[ \t]*(?:to[ \t]+apply\b|{_RESIDENT_SCOPE_END})))",
    re.I,
)
_RESIDENCE_REQUIREMENT = re.compile(
    r"\b(?:must|required\s+to|may\s+only|can\s+only|if\s+you)\s+(?:currently\s+)?"
    r"(?:reside|live|be\s+(?:located|based))\s+(?:in|within)\s*:?\s*"
    r"(?:one\s+of\s+the\s+following\s+states\s*:\s*)?",
    re.I,
)
_RESIDENCE_NEGATION = re.compile(
    r"\b(?:not|never|isn['’]t|aren['’]t|wasn['’]t|weren['’]t)[ \t]+(?:currently[ \t]+)?$",
    re.I,
)
_US_LOCATION = r"(?:the\s+)?(?:united states(?: of america)?|u\.?s\.?(?:a\.?)?)"
_US_LOCATION_PREFIX = re.compile(rf"{_US_LOCATION}\b", re.I)
_WORLDWIDE_LOCATION = r"(?:worldwide|globally|global|anywhere in the world)"
_OTHER_COUNTRY = r"(?:canada|united kingdom|u\.?k\.?|australia|india|germany|france|mexico)"
_NON_US_RESIDENCE_ADJECTIVE = r"(?:canadian|british|australian|indian|german|french|mexican|european)"
_OPEN_ONLY_RESIDENCE_CUE = re.compile(
    r"\b(?:local\s+residents?|residents?\s+(?:of|in|within))\b"
    r"|\b(?:approved|eligible)\s+(?:states?|locations?|regions?)\b"
    r"|^(?:applicants?|candidates?)\s+(?:currently\s+)?(?:based|located|living|residing)\s+(?:in|within)\b"
    rf"|^(?:applicants?|candidates?)\s+(?:in|within)\s+(?:{_STATE_LIST}|{_US_LOCATION}|{_OTHER_COUNTRY})\b"
    r"|^(?:applicants?|candidates?)\s+(?:(?:currently\s+)?(?:based|located|living|residing)\s+)?(?:in|from)\s+"
    r"(?:europe|european union|eu|emea|asia|asian|africa|african|south america|latin america|latam|apac|oceania)\b"
    r"|^(?:european|asian|african|south american|latin american|oceania)\s+(?:applicants?|candidates?)\b"
    rf"|^(?:{_OTHER_COUNTRY}|{_NON_US_RESIDENCE_ADJECTIVE})\s+residents?\b"
    rf"|{_STATE_LIST}\s+residents?\b"
    rf"|^(?:{_STATE_LIST}|{_US_LOCATION}|{_OTHER_COUNTRY})(?:\s+(?:applicants?|candidates?|only))?$",
    re.I,
)
_COUNTRY_SCOPE_CUE = re.compile(
    r"^(?:only\s+(?:in|within|from|for)|within|across)\b"
    r"|\b(?:specifically|particularly|except|excluding|reside|residents?|"
    r"(?:approved|eligible)\s+(?:states?|locations?))\b",
    re.I,
)
_NAMED_US_TIME_ZONE = (
    r"(?:pacific|mountain|central|eastern|atlantic|alaska|hawaii(?:-aleutian)?)"
    r"\s+time[- ]?zones?"
)
_EXPLICIT_APPLICANT_TIMEZONE_ELIGIBILITY = re.compile(
    rf"\b(?:only\s+)?{_NAMED_US_TIME_ZONE}\s+(?:applicants?|candidates?)\s+"
    r"(?:only\s+)?(?:are\s+)?(?:eligible|may\s+apply|can\s+apply|will\s+be\s+considered)\b"
    rf"|\b(?:only\s+)?(?:applicants?|candidates?)\s+"
    rf"(?:(?:based|residing|located|living)\s+)?(?:in|within)\s+(?:the\s+)?{_NAMED_US_TIME_ZONE}\s+"
    r"(?:only\s+)?(?:are\s+)?(?:eligible|may\s+apply|can\s+apply|will\s+be\s+considered)\b",
    re.I,
)
_APPLICANT_PLACE_PREFIX = re.compile(
    r"\b(?:applicants?|candidates?)\s+(?:(?:based|residing|located|living)\s+)?(?:in|within)\s+", re.I,
)
_APPLICANT_ELIGIBILITY_DECISION = (
    r"(?:only\s+)?(?:(?:are\s+)?(?:eligible|may\s+apply|can\s+apply|will\s+be\s+considered)\b"
    rf"|{_APPLY_DENIED})"
)
_APPLICANT_ELIGIBILITY_SUFFIX = re.compile(rf"\b{_APPLICANT_ELIGIBILITY_DECISION}", re.I)
_TIMEZONE_SCOPE_END = re.compile(r"\btime[- ]?zones?\s*(?:only\s*)?$", re.I)
_TIMEZONE_APPLICANTS = re.compile(
    r"\btime[- ]?zones?\s+(?:applicants?|candidates?)\s+"
    rf"{_APPLICANT_ELIGIBILITY_DECISION}", re.I,
)


def _has_unresolved_applicant_timezone(text):
    if _TIMEZONE_APPLICANTS.search(text):
        return True
    for clause in _RESIDENT_CLAUSE_BOUNDARIES.split(text):
        cursor = 0
        while prefix := _APPLICANT_PLACE_PREFIX.search(clause, cursor):
            suffix = _APPLICANT_ELIGIBILITY_SUFFIX.search(clause, prefix.end())
            if suffix is None:
                break
            if _TIMEZONE_SCOPE_END.search(clause[prefix.end():suffix.start()]):
                return True
            cursor = suffix.end()
    return False


_LOCATION_SCOPE = re.compile(
    r"^(?:fully\s+)?remote(?:\s*[-–—,:|]\s*|\s+(?:(?:in|within|from|across)\s+)?)", re.I,
)
_WORKFORCE_SUBJECT = r"(?:(?:our|the|all)\s+)?(?:employees?|staff|team members?|workers?|applicants?|candidates?)"
_ROLE_SUBJECT = r"(?:this|the|a)\s+(?:role|position|job|opportunity|opening)"
_ROLE_OPEN_ONLY_IN_PLACE = re.compile(
    rf"{_POSTING_CLAUSE_START}{_ROLE_SUBJECT}\s+(?:(?:is|will be|remains)\s+)?"
    r"(?:only\s+(?:open|available)|(?:open|available)\s+only)"
    rf"\s+(?:in|within)\s+(?P<place>{_RESIDENT_SCOPE})(?={_RESIDENT_SCOPE_END})",
    re.I,
)
_AFFIRMATIVE_WORK_CLAUSE = (
    rf"{_POSTING_CLAUSE_START}(?:{_WORKFORCE_SUBJECT}\s+"
    r"(?:(?:may|can|could)\s+|(?:are|remain)\s+(?:allowed|permitted|able)\s+to\s+)?work"
    rf"|{_ROLE_SUBJECT}\s+"
    r"(?:(?:is|remains|will be)\s+(?:(?:fully\s+)?remote|available|open)|"
    r"(?:can|may)\s+be\s+(?:worked|performed))"
    r"|work|(?:fully\s+)?remote)"
)
_WORLDWIDE_WORK_SCOPE = rf"\s+(?:from\s+)?{_WORLDWIDE_LOCATION}\b"
_WORLDWIDE_WORK = re.compile(
    rf"{_AFFIRMATIVE_WORK_CLAUSE}{_WORLDWIDE_WORK_SCOPE}(?=[ \t]*(?:[.!?;\r\n]|$))",
    re.I,
)
_WORK_LOCATION_LINK = r"\s+(?:from\s+)?(?:anywhere\s+)?(?:in|within|across|from)\s+"
_REMOTE_TEXT_SCOPE = re.compile(
    rf"{_AFFIRMATIVE_WORK_CLAUSE}{_WORK_LOCATION_LINK}(?P<country>{_US_LOCATION})\b",
    re.I,
)
_NEGATIVE_WORK_CLAUSE = (
    rf"{_POSTING_CLAUSE_START}(?:{_WORKFORCE_SUBJECT}\s+"
    r"(?:cannot|can\s+not|can['’]t|(?:may|must|could)\s+not|"
    r"(?:are\s+not|aren['’]t)\s+(?:allowed|permitted|able)\s+to)\s+work"
    rf"|{_ROLE_SUBJECT}\s+(?:(?:is\s+not|isn['’]t)\s+(?:(?:fully\s+)?remote|available|open)|"
    r"(?:cannot|can\s+not|can['’]t|may\s+not)\s+be\s+(?:worked|performed)))"
)


def _work_denial_pattern(scope):
    end = rf"(?=[ \t]*(?:{_RESIDENT_SCOPE_END}))"
    return re.compile(
        rf"{_NEGATIVE_WORK_CLAUSE}{scope}{end}"
        rf"|(?:{_AFFIRMATIVE_WORK_CLAUSE}|{_POSTING_CLAUSE_START}working){scope}\s+"
        r"(?:(?:is|are)\s+not|isn['’]t|aren['’]t)\s+(?:allowed|permitted|possible|available)"
        rf"{end}",
        re.I,
    )


_US_WORK_DENIAL = _work_denial_pattern(rf"{_WORK_LOCATION_LINK}{_US_LOCATION}")
_WORLDWIDE_WORK_DENIAL = _work_denial_pattern(_WORLDWIDE_WORK_SCOPE)
_ALLOWED_STATES = re.compile(_STATE_LIST, re.I)
_RESIDENCE_STATES = re.compile(rf"{_STATE_LIST}(?=\s*(?:[.;:\n]|$))", re.I)


def _has_affirmative_worldwide_work(text):
    return bool(_WORLDWIDE_WORK.search(str(text or "")))


def _stated_us_states(value):
    return {normalize_us_state(token.group()) for token in _STATE_TOKENS.finditer(value)}


def _open_only_residence_scopes(text):
    """Consume each clause/span once, including clauses with no closing 'only'."""
    for clause in _RESIDENT_CLAUSE_BOUNDARIES.split(text):
        cursor = 0
        while prefix := _OPEN_ONLY_PREFIX.search(clause, cursor):
            if prefix["leading"]:
                scope = clause[prefix.end():]
                if scope:
                    yield clause[cursor:prefix.start()], scope
                break
            suffix = _OPEN_ONLY_SUFFIX.search(clause, prefix.end() + 1)
            if suffix is None:
                # No later prefix in this clause can acquire a missing suffix.
                break
            yield clause[cursor:prefix.start()], clause[prefix.end():suffix.start()]
            cursor = suffix.end()


def _only_residents_apply_scopes(text):
    """Avoid retrying the same unclosed suffix from every 'only' in a posting."""
    for clause in _RESIDENT_CLAUSE_BOUNDARIES.split(text):
        cursor = 0
        while prefix := _ONLY_RESIDENTS_PREFIX.search(clause, cursor):
            suffix = _ONLY_RESIDENTS_APPLY_SUFFIX.search(clause, prefix.end() + 1)
            if suffix is None:
                break
            if not _EXCLUSIVITY_PREFIX_NEGATION.search(clause[cursor:prefix.start()]):
                yield clause[prefix.end():suffix.start()]
            cursor = suffix.end()


def _residence_scopes(text):
    for match in _RESIDENCE_REQUIREMENT.finditer(text):
        if not _RESIDENCE_NEGATION.search(text[:match.start()]):
            yield text[match.end():]


def _country_scope_is_unambiguous(text, end, country_text):
    """Accept a closed nationwide clause followed by no geographic qualifier."""
    tail = text[end:]
    dotted_abbreviation = re.fullmatch(r"(?:the\s+)?u\.s(?:\.?a)?", country_text, re.I)
    if dotted_abbreviation and re.match(r"\.\s*(?:[,(:]|only\b)", tail, re.I):
        # U.S.'s last dot belongs to the abbreviation before a continuation.
        tail = tail[1:]
    tail = tail.lstrip(" \t\r")
    if only := re.match(r"only(?=\s*[.!?;\n]|\s*$)", tail, re.I):
        tail = tail[only.end():].lstrip(" \t\r")

    if not tail:
        return True
    if tail[0] not in ".!?;\n":
        return False
    continuation = tail[1:].lstrip()
    if not continuation:
        return True

    first_sentence = re.split(r"[!?;\n]|\.(?=\s|$)", continuation, maxsplit=1)[0]
    return bool(
        first_sentence and first_sentence[0].isupper()
        and not _COUNTRY_SCOPE_CUE.search(first_sentence)
        and not _STATE_TOKENS.search(first_sentence)
        and not re.search(rf"\b(?:{_US_LOCATION}|{_OTHER_COUNTRY})\b", first_sentence, re.I)
    )


def _remote_us_work_scope(text):
    status = None
    for match in _REMOTE_TEXT_SCOPE.finditer(text):
        if not _country_scope_is_unambiguous(text, match.end(), match["country"]):
            return "UNKNOWN"
        status = "ELIGIBLE"
    return status


def _has_affirmative_us_country_evidence(text):
    return _remote_us_work_scope(text) == "ELIGIBLE" or any(
        _country_scope_is_unambiguous(scope, country.end(), country.group())
        for scope in _residence_scopes(text)
        if (country := _US_LOCATION_PREFIX.match(scope))
    )


def _declared_residence_states(text):
    for scope in _residence_scopes(text):
        if match := _RESIDENCE_STATES.match(scope):
            yield _stated_us_states(match.group())
    for match in _APPLICANT_ALLOWED_STATES.finditer(text):
        yield _stated_us_states(match["states"])


def _remote_scope_text(location):
    text = _LOCATION_SCOPE.sub("", location)
    return re.sub(r"\s*\(remote\)\s*$", "", text, flags=re.I).strip(" ()")


def _location_scope_states(location, *, eligibility_field=False):
    if _LOCATION_SCOPE.match(location):
        scope = _remote_scope_text(location)
    elif eligibility_field:
        scope = location
    else:
        return set()
    if scope.upper() != "CA" and _ALLOWED_STATES.fullmatch(scope):
        return _stated_us_states(scope)
    return set()


def _is_residence_restriction(scope):
    if _OPEN_ONLY_RESIDENCE_CUE.search(scope):
        return True
    # Exclusive applicant places remain restrictions even when a country or
    # demonym is absent from the known US-state/country vocabulary.
    applicant_place = re.fullmatch(
        r"(?:applicants?|candidates?)\s+(?P<relation>in|within|from)\s+(?P<place>.+)",
        scope, re.I,
    )
    if applicant_place:
        qualification = (applicant_place["relation"].lower() == "in"
                         and re.fullmatch(r"(?:training|good\s+standing)(?:\s+only)?",
                                          applicant_place["place"], re.I))
        return not qualification
    if re.search(r"\bresidents?\b", scope, re.I):
        professional = re.fullmatch(
            r"(?:medical|surgical|dental|veterinary)\s+residents?\b(?P<qualification>.*)",
            scope, re.I,
        )
        if professional:
            qualification = professional["qualification"].strip()
            # Experience and specialties do not describe where a resident
            # lives. An explicit place qualifier still restricts eligibility.
            return bool(
                re.match(r"(?:(?:currently|now)\s+)?(?:in|within|from|of)\b", qualification, re.I)
                or re.search(r"\b(?:based|located|living|residing|reside|live)\s+"
                             r"(?:in|within|from)\b", qualification, re.I)
            )
        return True
    return False


def _remote_residence_status(job, state, arrangement):
    if arrangement != "REMOTE":
        return "UNKNOWN" if arrangement == "UNKNOWN" else "EXCLUDED"

    location = str(job.get("location") or "").strip()
    description = str(job.get("description") or "")
    text = f"{location}\n{description}"
    if _US_WORK_DENIAL.search(description):
        return "EXCLUDED"
    worldwide_denied = bool(_WORLDWIDE_WORK_DENIAL.search(description))
    if any(state in _stated_us_states(exclusion["states"])
           for pattern in _STATE_EXCLUSIONS for exclusion in pattern.finditer(text)):
        return "EXCLUDED"
    if (_EXPLICIT_APPLICANT_TIMEZONE_ELIGIBILITY.search(text)
            or _has_unresolved_applicant_timezone(text)):
        return "UNKNOWN"

    expressly_eligible = False
    for policy in _ROLE_OPEN_ONLY_IN_PLACE.finditer(text):
        place = policy["place"].strip()
        if place.upper() != "CA" and _ALLOWED_STATES.fullmatch(place):
            allowed_states = _stated_us_states(place)
            if not allowed_states:
                return "UNKNOWN"
            if state not in allowed_states:
                return "EXCLUDED"
            expressly_eligible = True
        elif re.fullmatch(_US_LOCATION, place, re.I):
            expressly_eligible = True
        else:
            # The role expressly limits where the work can be done. An
            # unresolved place cannot inherit broad location evidence.
            return "UNKNOWN"

    for sentence_prefix, scope in _open_only_residence_scopes(text):
        if (_NON_POSITIONAL_ELIGIBILITY_SUBJECT.search(sentence_prefix)
                or _EXCLUSIVITY_PREFIX_NEGATION.search(sentence_prefix)):
            continue
        scope = scope.strip()
        states = re.fullmatch(
            rf"(?P<states>{_STATE_LIST})\s+residents?(?:\s+only)?|"
            rf"residents?\s+of\s+(?P<states_of>{_STATE_LIST})(?:\s+only)?",
            scope, re.I,
        )
        if not states:
            if _is_residence_restriction(scope):
                return "UNKNOWN"
            continue
        allowed_states = _stated_us_states(states["states"] or states["states_of"])
        if not allowed_states:
            return "UNKNOWN"
        if state not in allowed_states:
            return "EXCLUDED"
        expressly_eligible = True
    for scope in _only_residents_apply_scopes(text):
        scope = scope.strip()
        states = re.fullmatch(
            rf"(?P<states>{_STATE_LIST})\s+residents?|"
            rf"residents?\s+of\s+(?P<states_of>{_STATE_LIST})",
            scope, re.I,
        )
        if not states:
            if _is_residence_restriction(scope):
                return "UNKNOWN"
            continue
        allowed_states = _stated_us_states(states["states"] or states["states_of"])
        if not allowed_states:
            return "UNKNOWN"
        if state not in allowed_states:
            return "EXCLUDED"
        expressly_eligible = True
    for policy in _STANDALONE_STATE_RESIDENTS_ONLY.finditer(text):
        allowed_states = _stated_us_states(policy["states"])
        if not allowed_states:
            return "UNKNOWN"
        if state not in allowed_states:
            return "EXCLUDED"
        expressly_eligible = True

    attrs = job.get("attributes") or {}
    remotive_eligibility = (attrs.get("provider") == "remotive" and job.get("remote_type") == "REMOTE"
                            and attrs.get("remote_indicated") is True)
    location_states = _location_scope_states(location, eligibility_field=remotive_eligibility)
    if location_states and state not in location_states:
        return "EXCLUDED"
    location_scope = _remote_scope_text(location)
    if re.fullmatch(_OTHER_COUNTRY, location_scope, re.I):
        return "EXCLUDED"

    for text in (location, description):
        for states in _declared_residence_states(text):
            if state not in states:
                return "EXCLUDED"
            expressly_eligible = True
        for scope in _residence_scopes(text):
            if _RESIDENCE_STATES.match(scope):
                continue
            country_scope = _US_LOCATION_PREFIX.match(scope)
            if country_scope:
                if not _country_scope_is_unambiguous(
                        scope, country_scope.end(), country_scope.group()):
                    return "UNKNOWN"
                expressly_eligible = True
            elif re.match(rf"{_OTHER_COUNTRY}\b", scope, re.I):
                return "EXCLUDED"
            else:
                return "UNKNOWN"
    remote_us_scope = _remote_us_work_scope(description)
    if remote_us_scope == "UNKNOWN":
        return "UNKNOWN"

    if (expressly_eligible or location_states
            or re.fullmatch(rf"{_US_LOCATION}(?:\s+only)?", location_scope, re.I)
            or (not worldwide_denied and re.fullmatch(_WORLDWIDE_LOCATION, location_scope, re.I))):
        return "ELIGIBLE"
    if job.get("remote_type") == "REMOTE_COUNTRY":
        return "EXCLUDED"
    if remote_us_scope == "ELIGIBLE" or (not worldwide_denied and _has_affirmative_worldwide_work(description)):
        return "ELIGIBLE"
    return "UNKNOWN"


def normalize_title(value):
    original = " ".join(str(value or "").split())
    folded = original.casefold()
    families = (
        ("SYSTEMS_ADMINISTRATION", "Systems Administrator",
         r"\b(?:windows\s+)?(?:sys(?:tem|tems)?\s+admin(?:istrator)?|sysadmin)\b"),
        ("IT_SUPPORT", "IT Support",
         r"\b(?:help\s*desk|service\s*desk|desktop\s+support|technical\s+support)\b"),
    )
    for family, normalized, pattern in families:
        if re.search(pattern, folded, re.I):
            return {"original_title": original, "normalized_title": normalized, "title_family": family}
    return {"original_title": original, "normalized_title": original, "title_family": None}


def parse_education_requirement(text):
    """Attach strengths to complete degree subjects, not adjacent requirements.

    Explicit ``in/of`` coordination and fully closed field wrappers accept
    arbitrary discipline names; this is not academic-registry validation.
    Unknown unwrapped comma-only attachments remain ambiguous. Never classify a
    truncated input: limits are 65,536 characters, 4096 tokens and eight levels.
    """
    from bisect import bisect_left
    from services.discovery.requirement_parsers import parse_clearance

    value = str(text or "")
    unknown = {"classification": "NONE_SPECIFIED", "raw": None}
    if len(value) > 65536:
        return unknown
    # Normalize apostrophes only for recognition; offsets and returned evidence
    # still refer to the original source wording and typography.
    folded = value.translate(str.maketrans({"’": "'", "‘": "'", "ʼ": "'"}))
    tokens = list(re.finditer(r"and/or|\w+(?:'\w+)?|[^\w\s]", folded, re.I))
    if len(tokens) > 4096:
        return unknown
    token_positions = [token.start() for token in tokens]
    degree = re.compile(r"\b(bachelor(?:'s|s)?)(?:\s+degree)?\b|"
                        r"\b(?:college\s+|university\s+)?degree\b", re.I)
    negation = re.compile(r"(?:\b(?:not|never|no\s+longer)|n't)\s+"
                          r"(?:(?:strictly|necessarily|always|required|mandatory|preferred|and|or)\s+)*$", re.I)
    qualifier_prefix = re.compile(r"(?:(?:is|are|also|still|isn't|aren't)\s+)*"
                                  r"(?:(?:not|never|no longer)\s+)?"
                                  r"(?:(?:strictly|necessarily|always)\s+)*"
                                  r"(?:required|mandatory|preferred|optional)\b", re.I)
    alternative = re.compile(r"(?:or|and/or)\s+(?:an?\s+)?"
                             r"equivalent\s+(?:experience|combination)\b", re.I)
    rejected = re.compile(r"(?:(?:is|are)\s+)?(?:not|never)\s+"
                          r"(?:accepted|considered|allowed)\b", re.I)

    # Record bracket depth once. Sentence punctuation and list punctuation inside
    # a balanced descriptor belong to its subject, including nested descriptors.
    levels, statements, stack = [], [], []
    closing = {'(': ')', '[': ']', '{': '}'}
    start, valid = 0, True
    for position, character in enumerate(folded):
        levels.append(len(stack))
        if character in closing:
            stack.append(closing[character])
            if len(stack) > 8:
                return unknown
        elif character in closing.values():
            if not stack or stack.pop() != character:
                valid = False
                stack.clear()
        elif character in '.;\n!?' and not stack:
            if valid:
                statements.append((start, position))
            start, valid = position + 1, True
    if valid and not stack:
        statements.append((start, len(folded)))

    def subject_scopes(suffix, offset, level):
        # Tokens retain original offsets. First locate typed qualification or
        # equivalent evidence, then validate the ENTIRE descriptor before it.
        # A partial descriptor can never lend a later subject's qualifier back.
        selected = tokens[bisect_left(token_positions, offset):
                          bisect_left(token_positions, offset + len(suffix))]
        parts = [(token.group().lower(), token.start() - offset, token.end() - offset)
                 for token in selected]
        positions = [part[1] for part in parts]

        def entry_at(index):
            if index >= len(parts):
                return None
            for kind, pattern in (('qualifier', qualifier_prefix), ('alternative', alternative)):
                match = pattern.match(suffix, parts[index][1])
                if match:
                    return kind, bisect_left(positions, match.end()), match.end()
            return None

        first = next((index for index in range(len(parts)) if entry_at(index)), None)
        if first is None:
            return ['']

        def descriptor_nodes(index, expected=None):
            nodes = []
            while index < first:
                word, position, _end = parts[index]
                if word in closing:
                    children, index, closed = descriptor_nodes(index + 1, closing[word])
                    if children is None:
                        return None, index, False
                    nodes.append((children, closed))
                elif word in closing.values():
                    if word == expected:
                        return nodes, index + 1, True
                    # A wrapper surrounding the degree head itself is outside
                    # this descriptor (e.g. '(bachelor's degree) required').
                    if expected is None and levels[offset + position] <= level:
                        index += 1
                    else:
                        return None, index, False
                else:
                    nodes.append(word)
                    index += 1
            return nodes, index, expected is None

        # Preserve established unmarked/comma-only forms. This fallback is not a
        # vocabulary gate on explicit coordinated or closed-wrapper subjects.
        legacy_unmarked_fields = {('computer', 'science'), ('engineering',), ('mathematics',),
                                  ('systems',), ('networks',), ('networking',)}
        contrasts = {'but', 'however', 'whereas', 'while'}
        punctuation = {',', ';', ':', '—', '–'}
        joins = {',', ';', 'and', 'or', 'and/or'}

        def descriptor_valid(nodes, allow_unknown=False, introduced_context=False):
            if nodes is None:
                return False
            nodes = list(nodes)
            # Only qualifier-only punctuation is removed here. A noun after
            # such punctuation remains part of the validation and must attach.
            while nodes and isinstance(nodes[-1], str) and nodes[-1] in punctuation:
                nodes.pop()
            while nodes and isinstance(nodes[0], str) and nodes[0] in {',', ':', '—', '–'}:
                nodes.pop(0)
            local_intro = bool(nodes and nodes[0] in ('in', 'of'))
            introduced = introduced_context or local_intro
            if local_intro:
                nodes.pop(0)
                if not nodes:
                    return False
            if not nodes:
                return True
            if isinstance(nodes[0], tuple):
                # A closed descriptor is complete: a following fresh noun
                # cannot become another field outside its wrapper.
                if len(nodes) != 1:
                    return False
                children, closed = nodes[0]
                return bool(children or not closed) and descriptor_valid(
                    children, allow_unknown=allow_unknown or closed,
                    introduced_context=introduced)

            items, connectors = [[]], []
            for node in nodes:
                if isinstance(node, str) and node in joins:
                    if items[-1]:
                        connectors.append([node])
                        items.append([])
                    elif connectors:
                        connectors[-1].append(node)
                    else:
                        return False
                else:
                    items[-1].append(node)
            if not items[-1]:
                return False
            coordinated = False
            coordinated_before = []
            for connector in connectors:
                coordinated_before.append(coordinated)
                explicit = any(word in {'and', 'or', 'and/or'} for word in connector)
                if connector not in ([','], [';'], ['and'], ['or'], ['and/or'],
                                      [',', 'and'], [',', 'or'], [',', 'and/or']):
                    return False
                if coordinated and not explicit and not allow_unknown:
                    # An unjoined fresh item after a coordinated subject is
                    # ambiguous, even if that item could itself name a field.
                    return False
                coordinated = coordinated or explicit
            tail = items[-1][1:] if items[-1][:1] in (['a'], ['an']) else items[-1]
            related_tail = tail in (['related', 'field'], ['related', 'discipline'])
            # Coordination after an explicit field introducer supplies the
            # subject relationship, without looking discipline names up. A
            # comma prefix completed by an Oxford join is one field list. A
            # comma-and fresh subject remains ambiguous; an explicit related
            # tail can still finish the degree descriptor. Closed wrappers
            # independently delimit the complete field subject.
            explicit_list = bool(introduced and coordinated) and all(
                connector != [',', 'and']
                or (index > 0 and not coordinated_before[index])
                or (index == len(connectors) - 1 and related_tail
                    and connector == [',', 'and'])
                for index, connector in enumerate(connectors))
            arbitrary_fields = allow_unknown or explicit_list
            for index, item in enumerate(items):
                words = []
                for node in item:
                    if isinstance(node, tuple):
                        children, closed = node
                        if not words or not children or not descriptor_valid(
                                children, allow_unknown=closed, introduced_context=introduced):
                            return False
                    elif re.fullmatch(r"\w+(?:'\w+)?", node) and node not in contrasts:
                        words.append(node)
                    else:
                        return False
                phrase = tuple(words)
                # A complete typed clearance alternative is a separate job
                # qualification. Reuse that parser instead of maintaining an
                # unrelated-noun blacklist; longer academic names still attach.
                phrase_text = ' '.join(words)
                clearance = parse_clearance(phrase_text)
                if (clearance['level'] != 'NONE_STATED' and
                        str(clearance['raw']).casefold() == phrase_text.casefold()):
                    return False
                tail = phrase[1:] if phrase[:1] in (('a',), ('an',)) else phrase
                related = tail in {('related', 'field'), ('related', 'discipline')}
                known = phrase in legacy_unmarked_fields or related
                if related and index != len(items) - 1:
                    return False
                if not known and not (arbitrary_fields or (len(items) == 1 and introduced)):
                    return False
            return True

        nodes, _end, _closed = descriptor_nodes(0)
        if not descriptor_valid(nodes):
            return ['']

        # After a validated subject, accept only typed qualifier groups or the
        # explicit experience alternative. Unknown nouns terminate attachment;
        # contrast resets polarity, while and/or qualification stays grouped.
        scopes, scope_start, accepted_end = [], 0, 0
        cursor, has_alternative = first, False
        separators = punctuation | {'and', 'or', 'and/or', 'but', 'however', 'whereas', 'while'}
        while cursor < len(parts):
            word, position, end = parts[cursor]
            entry = entry_at(cursor)
            if entry:
                kind, cursor, accepted_end = entry
                has_alternative = has_alternative or kind == 'alternative'
                continue
            if word in closing.values():
                accepted_end = end
                cursor += 1
                continue
            if has_alternative:
                rejection = rejected.match(suffix, position)
                if rejection:
                    accepted_end = rejection.end()
                    break
            if word in closing:
                lookahead = cursor
                while lookahead < len(parts) and parts[lookahead][0] in closing:
                    lookahead += 1
                if entry_at(lookahead):
                    cursor += 1
                    accepted_end = end
                    continue
                break
            if word in separators:
                following, connector = cursor, []
                while following < len(parts) and parts[following][0] in separators:
                    connector.append(parts[following][0])
                    following += 1
                lookahead = following
                while lookahead < len(parts) and parts[lookahead][0] in closing:
                    lookahead += 1
                if not entry_at(lookahead):
                    break
                if (contrasts.intersection(connector) or
                        (',' in connector and not {'and', 'or', 'and/or'}.intersection(connector))):
                    scopes.append(suffix[scope_start:accepted_end])
                    scope_start = parts[following][1]
                cursor = following
                continue
            break
        scopes.append(suffix[scope_start:accepted_end])
        return scopes

    claims = []
    for clause_start, clause_end in statements:
        clause = folded[clause_start:clause_end]
        mentions = list(degree.finditer(clause))
        for index, mention in enumerate(mentions):
            prefix = clause[:mention.start()]
            negated_mention = re.search(r"\b(?:no|without|not)\s+(?:a\s+)?$", prefix, re.I)
            level = levels[clause_start + mention.start()]
            end = next((item.start() for item in mentions[index + 1:]
                        if levels[clause_start + item.start()] <= level), len(clause))
            scopes = subject_scopes(clause[mention.end():end], clause_start + mention.end(), level)
            strengths = set()
            for scope_index, scope in enumerate(scopes):
                if negated_mention and scope_index == 0:
                    continue
                for strength in re.finditer(r"\b(required|mandatory|preferred)\b", scope, re.I):
                    if not negation.search(scope[:strength.start()]):
                        strengths.add(strength[1].lower())
            preceding = re.search(r"\b(required|mandatory|preferred|require|requires|prefer|prefers)"
                                  r"\s*:?\s*(?:a\s+)?$", prefix, re.I)
            if preceding and not negated_mention and not negation.search(prefix[:preceding.start()]):
                strengths.add({'require': 'required', 'requires': 'required',
                               'prefer': 'preferred', 'prefers': 'preferred'}.get(
                                   preceding[1].lower(), preceding[1].lower()))
            equivalent = re.search(r"\b(?:or|and/or)\s+(?:an?\s+)?equivalent\s+"
                                   r"(?:experience|combination)\b", scopes[0], re.I) if not negated_mention else None
            if equivalent and re.match(r"[\s)\]}]+(?:(?:is|are)\s+)?(?:not|never)\s+"
                                       r"(?:accepted|considered|allowed)\b",
                                       scopes[0][equivalent.end():], re.I):
                equivalent = None
            classification = None
            if mention[1]:
                if equivalent:
                    classification = 'BACHELORS_OR_EQUIVALENT_EXPERIENCE'
                elif strengths & {'required', 'mandatory'}:
                    classification = 'BACHELORS_REQUIRED'
                elif 'preferred' in strengths:
                    classification = 'BACHELORS_PREFERRED'
            elif 'preferred' in strengths:
                classification = 'DEGREE_PREFERRED'
            if classification:
                claims.append((classification, ' '.join(value[clause_start:clause_end].split())))
    # An explicit mandatory claim is not erased by a preferred or alternative
    # claim in another clause. An alternative within the same claim stays distinct.
    priority = ('BACHELORS_REQUIRED', 'BACHELORS_OR_EQUIVALENT_EXPERIENCE',
                'BACHELORS_PREFERRED', 'DEGREE_PREFERRED')
    if claims:
        classification, raw = min(claims, key=lambda claim: priority.index(claim[0]))
        return {'classification': classification, 'raw': raw}
    return {"classification": "NONE_SPECIFIED", "raw": None}


def _aliases(criteria):
    raw = criteria.get("technology_aliases") or {}
    result = {}
    for canonical, values in raw.items():
        result[_fold(canonical)] = {_fold(canonical), *(_fold(value) for value in values)}
    return result

def _contains(term, corpus, aliases):
    folded = _fold(term)
    candidates = aliases.get(folded, {folded})
    return any(candidate and candidate in corpus for candidate in candidates)

def _haversine_miles(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(radians, (lat1, lon1, lat2, lon2))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    value = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    return 3958.7613 * 2 * asin(sqrt(value))

def _job_work_arrangement(job, attrs):
    remote_type = str(job.get("remote_type") or "UNKNOWN")
    provider = attrs.get("provider")
    remote = remote_type.startswith("REMOTE") or (remote_type == "UNKNOWN" and attrs.get("remote_indicated"))
    if provider == "lever" and attrs.get("workplace_type_authority") == "LEVER_WORKPLACE_TYPE":
        if not remote:
            return remote_type
        # The declaration remains stored. Mandatory role attendance rules out
        # fully remote work in a saved search, even with a declared remote mode.
        return "HYBRID" if _requires_onsite(job.get("description")) else "REMOTE"

    inferred = provider == "greenhouse" or (
        provider in ("rss", "json_feed") and isinstance(attrs.get("source_id"), str) and bool(attrs["source_id"])
        and feed_capabilities(attrs.get("collection_strategy")).supports(SourceCapability.REMOTE_METADATA)
    )
    legacy_hybrid = remote_type == "HYBRID" and attrs.get("remote_indicated") is True
    if inferred and (remote or legacy_hybrid):
        current, _ = _text_work_arrangement(str(job.get("location") or ""), str(job.get("description") or ""))
        if current in {"HYBRID", "ONSITE"}:
            return current
        if legacy_hybrid:
            return "REMOTE"
    if remote:
        return "HYBRID" if _requires_onsite(job.get("description")) else "REMOTE"
    # Without a supported inference origin, a historical HYBRID may be a
    # structured declaration whose authority marker was never stored.
    return remote_type


def evaluate_search(criteria, job, at=None):
    attrs = dict(job.get("attributes") or {})
    at = parse_timestamp(at) or datetime.now(timezone.utc)
    title = _fold(job.get("title"))
    company = _fold(job.get("company"))
    description = _fold(job.get("description"))
    skills = " ".join(_fold(value) for value in (job.get("skills") or []))
    location = _fold(job.get("location"))
    corpus = " ".join((title, company, description, skills, location))
    aliases = _aliases(criteria)
    reasons = []

    include_titles = [_fold(v) for v in criteria.get("include_titles", [])]
    if include_titles and not any(value in title for value in include_titles):
        reasons.append("TITLE_NOT_INCLUDED")
    if any(_fold(value) in title for value in criteria.get("exclude_titles", [])):
        reasons.append("TITLE_EXCLUDED")

    for value in criteria.get("required_keywords", []):
        if not _contains(value, corpus, aliases):
            reasons.append("REQUIRED_KEYWORD_MISSING:" + str(value))
    for value in criteria.get("excluded_keywords", []):
        if _contains(value, corpus, aliases):
            reasons.append("EXCLUDED_KEYWORD:" + str(value))
    for value in criteria.get("exact_phrases", []):
        if _fold(value) not in corpus:
            reasons.append("EXACT_PHRASE_MISSING:" + str(value))

    job_skill_ids = set(attrs.get("skill_ids") or [])
    required_skills = set(criteria.get("required_skills") or [])
    for identifier in sorted(required_skills - job_skill_ids):
        reasons.append("REQUIRED_SKILL_MISSING:" + identifier)
    for identifier in sorted(set(criteria.get("excluded_skills") or []) & job_skill_ids):
        reasons.append("EXCLUDED_SKILL:" + identifier)

    company_include = [_fold(v) for v in criteria.get("company_include", [])]
    if company_include and not any(value in company for value in company_include):
        reasons.append("COMPANY_NOT_INCLUDED")
    if any(_fold(value) in company for value in criteria.get("company_exclude", [])):
        reasons.append("COMPANY_EXCLUDED")

    arrangements = set(criteria.get("work_arrangements") or [])
    arrangement = _job_work_arrangement(job, attrs)
    remote_preference = criteria.get("remote", "ANY")
    if remote_preference == "REQUIRED" and arrangement != "REMOTE":
        reasons.append("REMOTE_REQUIRED")
    elif remote_preference == "EXCLUDED" and arrangement == "REMOTE":
        reasons.append("REMOTE_EXCLUDED")
    if arrangements and arrangement not in arrangements:
        reasons.append("WORK_ARRANGEMENT_MISMATCH")

    local_geo = {}
    local_geo_ambiguous = False
    if arrangement in {"HYBRID", "ONSITE"} and (criteria.get("states") or criteria.get("cities")):
        local_geo, local_geo_ambiguous = _locality_evidence(job.get("location"))
    for key, job_key in (("countries", "country"), ("states", "state"), ("cities", "city")):
        allowed = {_fold(v) for v in criteria.get(key, [])}
        observed = (None if local_geo_ambiguous and job_key in {"state", "city"}
                    else local_geo.get(job_key) or attrs.get(job_key))
        if job_key == "city" and local_geo and not local_geo["city"] and _fold(observed) == _fold(local_geo["state"]):
            observed = None
        if allowed and _fold(observed) not in allowed:
            reasons.append(key.upper() + "_MISMATCH")

    allowed_regions = {_fold(v) for v in criteria.get("remote_regions", [])}
    job_regions = {_fold(v) for v in attrs.get("remote_regions", [])}
    if allowed_regions and not (allowed_regions & job_regions):
        reasons.append("REMOTE_REGION_MISMATCH")

    residence = None
    if residence_state := criteria.get("remote_residence_state"):
        status = _remote_residence_status(job, residence_state, arrangement)
        residence = {"state": residence_state, "status": status}
        if status != "ELIGIBLE":
            reasons.append("REMOTE_RESIDENCE_" + status)

    employment = set(criteria.get("employment_types") or [])
    if employment and attrs.get("employment_type", "UNKNOWN") not in employment:
        reasons.append("EMPLOYMENT_TYPE_MISMATCH")

    experience = set(criteria.get("experience_levels") or [])
    if experience and attrs.get("experience_level", "UNKNOWN") not in experience:
        reasons.append("EXPERIENCE_LEVEL_MISMATCH")

    salary_min = attrs.get("salary_min")
    salary_max = attrs.get("salary_max")
    salary_known = salary_min is not None or salary_max is not None
    if criteria.get("salary_known_only") and not salary_known:
        reasons.append("SALARY_UNKNOWN")
    if salary_known and criteria.get("salary_period") and attrs.get("salary_period", "UNKNOWN") != criteria["salary_period"]:
        reasons.append("SALARY_PERIOD_MISMATCH")
    elif salary_known:
        wanted_min = criteria.get("salary_min")
        wanted_max = criteria.get("salary_max")
        if wanted_min is not None and salary_max is not None and salary_max < wanted_min:
            reasons.append("SALARY_BELOW_MINIMUM")
        if wanted_max is not None and salary_min is not None and salary_min > wanted_max:
            reasons.append("SALARY_ABOVE_MAXIMUM")
    elif (criteria.get("salary_min") is not None or criteria.get("salary_max") is not None) and not criteria.get("salary_unknown_allowed", True):
        reasons.append("SALARY_UNKNOWN")

    date_start, date_end = _date_window_bounds(criteria, at)
    if date_start is not None or date_end is not None:
        effective = effective_job_timestamp(job)
        if effective is None:
            reasons.append("DATE_UNKNOWN")
        elif (date_start is not None and effective < date_start) or (date_end is not None and effective > date_end):
            reasons.append("DATE_OUTSIDE_WINDOW")

    clearance = attrs.get("clearance") or {"level": "NONE_STATED"}
    clearance_level = clearance.get("level", "NONE_STATED") if isinstance(clearance, dict) else "NONE_STATED"
    allowed_clearances = set(criteria.get("clearance_levels") or [])
    if allowed_clearances and clearance_level not in allowed_clearances:
        reasons.append("CLEARANCE_LEVEL_MISMATCH")
    if criteria.get("exclude_clearance_required") and clearance_level != "NONE_STATED":
        reasons.append("CLEARANCE_REQUIRED")

    work_authorization = attrs.get("work_authorization") or {"flags": []}
    job_auth_flags = set(work_authorization.get("flags") or []) if isinstance(work_authorization, dict) else set()
    for flag in sorted(set(criteria.get("excluded_work_authorization_flags") or []) & job_auth_flags):
        reasons.append("WORK_AUTHORIZATION_EXCLUDED:" + flag)

    negative_conditions = attrs.get("negative_conditions") or {"flags": [], "travel_percent": None}
    job_negative_flags = set(negative_conditions.get("flags") or []) if isinstance(negative_conditions, dict) else set()
    for flag in sorted(set(criteria.get("excluded_conditions") or []) & job_negative_flags):
        reasons.append("NEGATIVE_CONDITION:" + flag)
    max_travel = criteria.get("max_travel_percent")
    job_travel = negative_conditions.get("travel_percent") if isinstance(negative_conditions, dict) else None
    if max_travel is not None and job_travel is not None and job_travel > max_travel:
        reasons.append("TRAVEL_EXCEEDS_MAXIMUM")

    radius = criteria.get("radius_miles")
    if radius is not None:
        coordinates = attrs.get("coordinates") or {}
        required = (criteria.get("radius_latitude"), criteria.get("radius_longitude"),
                    coordinates.get("latitude"), coordinates.get("longitude"))
        if any(value is None for value in required):
            reasons.append("RADIUS_DATA_UNAVAILABLE")
        elif _haversine_miles(*required) > radius:
            reasons.append("OUTSIDE_RADIUS")

    optional = [value for value in criteria.get("optional_keywords", []) if _contains(value, corpus, aliases)]
    optional_skills = sorted(set(criteria.get("optional_skills") or []) & job_skill_ids)
    result = {"matched": not reasons, "work_arrangement": arrangement,
              "reasons": reasons, "optional_matches": optional,
              "optional_skill_matches": optional_skills}
    if residence is not None:
        result["remote_residence"] = residence
    return result

def filter_jobs(rows, criteria):
    results = []
    for row in rows:
        result = evaluate_search(criteria, row)
        if result["matched"]:
            item = dict(row)
            item["search_evidence"] = result
            results.append(item)
    return results
