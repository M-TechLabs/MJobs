"""Profile-scoped daily review batches and durable review decisions."""

from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from urllib.parse import unquote_to_bytes
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import ProfileVersionConflict, identity
from apps.api.daily_review_inbox import (
    MAX_BATCH_SIZE,
    build_daily_review_batch,
    read_review_decisions,
    record_review_decision,
)
from services.applications.review_queue import TERMINAL_STATES, derive_review_blockers
from services.discovery.search_semantics import parse_timestamp


_ATTENTION_STATES = frozenset({
    "AUTH_REQUIRED", "USER_INTERVENTION_REQUIRED", "SUBMISSION_UNCONFIRMED",
})
_CANDIDATE_SCAN_LIMIT = 500
_TRUNCATION_LOOKAHEAD_ROWS = 500
_SCAN_QUERY_LIMIT = _CANDIDATE_SCAN_LIMIT + _TRUNCATION_LOOKAHEAD_ROWS + 2


class DailyReviewDecisionInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["REVIEWED", "SNOOZED"]
    request_id: str = Field(min_length=1, max_length=128)
    expected_profile_version: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    day: str = Field(min_length=10, max_length=10, pattern=r"^\d{4}-\d{2}-\d{2}$")
    timezone: str = Field(min_length=1, max_length=128)
    snooze_until: str | None = Field(default=None, max_length=64)


def _source_posted_at(posting: dict, raw: dict, detail: dict) -> str | None:
    """Pick the first usable source-reported date, trimming display text."""
    reference_at = None
    for candidate in (
        posting.get("fetched_at"),
        detail.get("first_seen_at"),
        detail.get("last_collected_at"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            reference_at = candidate.strip()
            break
    for candidate in (
        raw.get("posted_at"),
        raw.get("date_posted"),
        raw.get("datePosted"),
        detail.get("reported_posted_at"),
    ):
        if not isinstance(candidate, str):
            continue
        value = candidate.strip()
        if not value:
            continue
        if parse_timestamp(value, reference_at=reference_at) is None:
            continue
        return value
    return None


def _source_evidence(store, row: dict, profile_id: str) -> list[dict]:
    """Project original posting source/date evidence from a canonical job."""
    try:
        # Canonical job detail is profile-scoped only by the unused match row;
        # avoid failing on a canonical group with duplicate current matches.
        detail = store.job(row["id"])
    except (NoResultFound, ValueError):
        return []
    result = []
    postings = detail.get("postings", [])
    if not isinstance(postings, list):
        postings = []
    for posting in postings:
        if not isinstance(posting, dict):
            continue
        raw = posting.get("raw")
        raw = raw if isinstance(raw, dict) else {}
        source = posting.get("source")
        if not isinstance(source, str) or not source.strip():
            continue
        url = posting.get("source_url")
        url = url.strip() or None if isinstance(url, str) else None
        result.append({
            "source": source.strip(),
            "url": url,
            "posted_at": _source_posted_at(posting, raw, detail),
        })
    return result


def _trimmed_text_list(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [
        item.strip() for item in value
        if isinstance(item, str) and item.strip()
    ]


def _valid_document_claim_validation(value) -> bool:
    if not isinstance(value, dict):
        return False
    strategy = value.get("strategy")
    if not isinstance(strategy, str) or not strategy.strip():
        return False
    claims = value.get("claims")
    return isinstance(claims, list) and bool(claims) and all(
        isinstance(row, dict) for row in claims)


def _document_has_validation_problem(document: dict, stored_facts: set[str]) -> bool:
    context = document.get("generation_context")
    claim = context.get("claim_validation") if isinstance(context, dict) else None
    if not _valid_document_claim_validation(claim):
        return True
    fact_ids = document.get("fact_ids")
    return isinstance(fact_ids, list) and any(
        isinstance(fact_id, str) and fact_id not in stored_facts
        for fact_id in fact_ids
    )


def _decoded_request_path(request: Request) -> str | None:
    raw = request.scope.get("raw_path")
    path = request.scope.get("path")
    if isinstance(raw, (bytes, bytearray)):
        value = bytes(raw).split(b"?", 1)[0]
        try:
            raw_text = value.decode("utf-8")
        except UnicodeDecodeError:
            raw_text = None
        # Some ASGI servers populate raw_path after decoding. When it already
        # equals the decoded scope path, use it unchanged rather than decoding
        # literal percent text in a legitimate profile or job identifier again.
        if isinstance(path, str) and raw_text == path:
            return path
        try:
            return unquote_to_bytes(value).decode("utf-8")
        except (UnicodeDecodeError, ValueError):
            return path if isinstance(path, str) else None
    if isinstance(path, str):
        return path
    return None


def _raw_inbox_profile_id(request: Request) -> str | None:
    raw = _decoded_request_path(request)
    suffix = "/daily-review-inbox"
    if raw is None or not raw.endswith(suffix):
        return None
    before = raw[:-len(suffix)]
    prefix, separator, value = before.rpartition("/")
    if not separator or not value or not prefix.endswith("/profiles"):
        return None
    return value


def _raw_inbox_decision_ids(request: Request) -> tuple[str, str] | None:
    raw = _decoded_request_path(request)
    marker = "/daily-review-inbox/"
    suffix = "/decision"
    if raw is None or not raw.endswith(suffix):
        return None
    middle = raw[:-len(suffix)]
    search = 0
    while True:
        index = middle.find(marker, search)
        if index < 0:
            return None
        before = middle[:index]
        job_value = middle[index + len(marker):]
        prefix, separator, profile_value = before.rpartition("/")
        if (separator and profile_value and job_value
                and prefix.endswith("/profiles")):
            return profile_value, job_value
        search = index + 1


def _current_match_groups(store, profile_id: str, profile_version: str,
                          job_ids: list[str]) -> dict[str, list[dict]]:
    """Read all current match rows grouped by canonical job id."""
    if not job_ids:
        return {}
    groups: dict[str, list[dict]] = {}
    with store.engine.connect() as connection:
        for start in range(0, len(job_ids), 400):
            chunk = job_ids[start:start + 400]
            rows = connection.execute(select(
                m.matches.c.id, m.matches.c.job_id, m.matches.c.score,
                m.matches.c.components, m.matches.c.missing,
            ).where(
                m.matches.c.profile_id == profile_id,
                m.matches.c.profile_version == profile_version,
                m.matches.c.job_id.in_(chunk),
            ).order_by(m.matches.c.job_id, m.matches.c.id)).mappings().all()
            for row in rows:
                groups.setdefault(row["job_id"], []).append(dict(row))
    return groups


def _match_group_context(group: list[dict]) -> tuple[list[str], list[str]] | None:
    """Return deterministic rationale/unknowns for one canonical match group."""
    if not group:
        return None
    rationale: list[str] = []
    unknowns: list[str] = []
    any_scored = False
    any_withheld = False
    any_missing_rationale = False
    for match_row in group:
        score = match_row.get("score")
        if score is None:
            any_withheld = True
        else:
            any_scored = True
        components = match_row.get("components")
        components = components if isinstance(components, dict) else {}
        reasons = _trimmed_text_list(components.get("matched"))
        if reasons:
            for reason in reasons:
                if reason not in rationale:
                    rationale.append(reason)
        else:
            any_missing_rationale = True
        for value in _trimmed_text_list(match_row.get("missing")):
            if value not in unknowns:
                unknowns.append(value)
    if not any_scored and not rationale:
        return None
    if not rationale:
        unknowns.append("Match rationale is unavailable.")
    elif any_missing_rationale:
        unknowns.append("Match rationale is unavailable for some match evidence.")
    if any_withheld:
        unknowns.append(
            "Match score is withheld for some match evidence."
            if any_scored else "Match score is withheld.",
        )
    return rationale, unknowns


def _event_time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError:
        return None


def _is_sha256(value) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(character in "0123456789abcdef" for character in value))


def _current_match_times(store, profile_id: str, profile_version: str,
                         job_ids: list[str]) -> dict[str, datetime]:
    """Read only exact, current-version MATCH_SCORED audit events for these jobs."""
    if not job_ids:
        return {}
    expected_ids = {
        identity("profile-audit", "MATCH_SCORED", profile_id, job_id, profile_version): job_id
        for job_id in job_ids
    }
    with store.engine.connect() as connection:
        rows = connection.execute(select(
            m.audit.c.id, m.audit.c.entity_id, m.audit.c.action,
            m.audit.c.payload, m.audit.c.timestamp,
        ).where(
            m.audit.c.id.in_(list(expected_ids)),
            m.audit.c.entity_id == profile_id,
            m.audit.c.action == "MATCH_SCORED",
        ).limit(len(expected_ids))).mappings().all()
    result = {}
    for row in rows:
        job_id = expected_ids.get(row["id"])
        payload = row["payload"]
        if (job_id and row["entity_id"] == profile_id and row["action"] == "MATCH_SCORED"
                and isinstance(payload, dict) and payload.get("job_id") == job_id
                and payload.get("profile_version") == profile_version):
            occurred = _event_time(row["timestamp"])
            if occurred is not None:
                result[job_id] = occurred
    return result


def _material_change_times(store, job_ids: list[str], *, start: datetime,
                           end: datetime, matched_at: dict[str, datetime]) -> dict[str, datetime]:
    """Read latest valid in-window durable revisions and verify their exact predecessor."""
    if not job_ids or not matched_at or end <= start:
        return {}
    revisions = m.job_description_revisions
    # Widen the SQL prefilter by one day on each side so non-UTC ISO-8601
    # offsets (within +/-24h of UTC) are not dropped by lexicographical order.
    # Page completely over (job_id, sequence) so higher-sequence invalid or
    # out-of-window rows never mask an earlier valid in-window revision.
    # At the minimum representable UTC day there is no earlier ISO year;
    # its date prefix is a conservative lexical lower bound for stored times.
    padded_start = ("0001-01-01" if start.date() == date.min
                    else (start - timedelta(days=1)).isoformat())
    # Lexical sentinel after the last representable ISO date.
    padded_end = ("9999-12-32" if end.date() == date.max
                  else (end + timedelta(days=1)).isoformat())
    page_size = 500
    candidates_by_job: dict[str, list[tuple[datetime, int, dict]]] = {}
    last_job_id: str | None = None
    last_sequence: int | None = None
    with store.engine.connect() as connection:
        while True:
            query = select(
                revisions.c.id, revisions.c.job_id, revisions.c.sequence,
                revisions.c.material_hash, revisions.c.recorded_at,
            ).where(
                revisions.c.job_id.in_(job_ids),
                revisions.c.recorded_at >= padded_start,
                revisions.c.recorded_at < padded_end,
                revisions.c.sequence >= 2,
            )
            if last_job_id is not None and last_sequence is not None:
                query = query.where(or_(
                    revisions.c.job_id > last_job_id,
                    and_(revisions.c.job_id == last_job_id,
                         revisions.c.sequence > last_sequence),
                ))
            page = connection.execute(
                query.order_by(revisions.c.job_id.asc(), revisions.c.sequence.asc())
                .limit(page_size)
            ).mappings().all()
            if not page:
                break
            for row in page:
                job_id, sequence = row["job_id"], row["sequence"]
                if type(sequence) is not int or sequence < 2 or job_id not in matched_at:
                    continue
                if row["id"] != identity("job-description", job_id, sequence):
                    continue
                if not _is_sha256(row["material_hash"]):
                    continue
                occurred = _event_time(row["recorded_at"])
                if occurred is None or not (start <= occurred < end):
                    continue
                candidates_by_job.setdefault(job_id, []).append((occurred, sequence, row))
            if len(page) < page_size:
                break
            last_row = page[-1]
            last_job_id = last_row["job_id"]
            last_sequence = last_row["sequence"]
        predecessor_ids = sorted({
            identity("job-description", row["job_id"], sequence - 1)
            for entries in candidates_by_job.values()
            for _, sequence, row in entries
        })
        previous_by_id: dict[str, dict] = {}
        for offset in range(0, len(predecessor_ids), 400):
            for row in connection.execute(select(
                revisions.c.id, revisions.c.job_id, revisions.c.sequence,
                revisions.c.material_hash, revisions.c.recorded_at,
            ).where(revisions.c.id.in_(predecessor_ids[offset:offset + 400]))).mappings().all():
                previous_by_id[row["id"]] = row
    result = {}
    for job_id, entries in candidates_by_job.items():
        for occurred, sequence, row in sorted(
                entries, key=lambda entry: (entry[0], entry[1]), reverse=True):
            previous = previous_by_id.get(
                identity("job-description", job_id, sequence - 1))
            if (previous is None or previous["job_id"] != job_id
                    or type(previous["sequence"]) is not int
                    or previous["sequence"] != sequence - 1
                    or not _is_sha256(previous["material_hash"])
                    or row["material_hash"] == previous["material_hash"]):
                continue
            previous_at = _event_time(previous["recorded_at"])
            if (previous_at is not None and occurred > previous_at
                    and occurred > matched_at[job_id]):
                result[job_id] = occurred
                break
    return result


def _current_application_attention_times(store, profile_id: str, profile_version: str,
                                         job_ids: list[str]) -> dict[str, datetime]:
    """Return timestamps for current, typed application review blockers only.

    Use the canonical review-queue blocker contract: persisted application state,
    the latest current question preflight, and current document validation. Rank
    state transitions and preflights first so stale or superseded records never
    resurrect an older attention item. The current profile-version application
    row supplies the authoritative profile/job scope.
    """
    if not job_ids:
        return {}
    applications = m.applications
    with store.engine.connect() as connection:
        application_rows = connection.execute(select(
            applications.c.id,
            applications.c.job_id,
            applications.c.profile_id,
            applications.c.profile_version,
            applications.c.state,
            applications.c.target,
            applications.c.trace,
            applications.c.route_id,
            applications.c.document_version,
        ).where(
            applications.c.profile_id == profile_id,
            applications.c.profile_version == profile_version,
            applications.c.job_id.in_(job_ids),
        )).mappings().all()
        active = [row for row in application_rows if row["state"] not in TERMINAL_STATES]
        if not active:
            return {}
        application_ids = [row["id"] for row in active]

        state_rank = func.row_number().over(
            partition_by=m.audit.c.entity_id,
            order_by=(m.audit.c.timestamp.desc(), m.audit.c.id.desc()),
        ).label("state_rank")
        latest_states = select(
            m.audit.c.entity_id.label("application_id"),
            m.audit.c.action,
            m.audit.c.timestamp,
            m.audit.c.id,
            state_rank,
        ).where(
            m.audit.c.entity_id.in_(application_ids),
            m.audit.c.action.in_(m.APPLICATION_STATES),
        ).subquery()
        state_rows = connection.execute(select(
            latest_states.c.application_id,
            latest_states.c.action,
            latest_states.c.timestamp,
        ).where(latest_states.c.state_rank == 1).limit(len(application_ids))).mappings().all()
        state_by_application = {row["application_id"]: row for row in state_rows}

        preflight_rank = func.row_number().over(
            partition_by=m.audit.c.entity_id,
            order_by=(m.audit.c.timestamp.desc(), m.audit.c.id.desc()),
        ).label("preflight_rank")
        latest_preflights = select(
            m.audit.c.entity_id.label("application_id"),
            m.audit.c.id,
            m.audit.c.payload,
            m.audit.c.timestamp,
            preflight_rank,
        ).where(
            m.audit.c.entity_id.in_(application_ids),
            m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
        ).subquery()
        preflight_rows = connection.execute(select(
            latest_preflights.c.application_id,
            latest_preflights.c.id,
            latest_preflights.c.payload,
            latest_preflights.c.timestamp,
        ).where(latest_preflights.c.preflight_rank == 1).limit(len(application_ids))).mappings().all()
        preflight_by_application = {row["application_id"]: row for row in preflight_rows}

        document_rows = connection.execute(select(
            m.documents.c.application_id,
            m.documents.c.fact_ids,
            m.documents.c.generation_context,
            m.documents.c.created_at,
        ).select_from(m.documents.join(
            applications, applications.c.id == m.documents.c.application_id,
        )).where(
            applications.c.id.in_(application_ids),
            m.documents.c.version == applications.c.document_version,
            m.documents.c.profile_version == profile_version,
        )).mappings().all()
        needed_fact_ids = sorted({
            fact_id
            for document in document_rows
            if isinstance(document["fact_ids"], list)
            for fact_id in document["fact_ids"]
            if isinstance(fact_id, str)
        })
        stored_facts: set[str] = set()
        for start in range(0, len(needed_fact_ids), 400):
            stored_facts.update(connection.execute(select(m.facts.c.fact_id).where(
                m.facts.c.profile_id == profile_id,
                m.facts.c.version == profile_version,
                m.facts.c.fact_id.in_(needed_fact_ids[start:start + 400]),
            )).scalars())
    current_document_applications = {row["application_id"] for row in document_rows}
    document_times: dict[str, datetime] = {}
    fallback_document_times: dict[str, datetime] = {}
    problem_document_applications: set[str] = set()
    for document in document_rows:
        application_id = document["application_id"]
        occurred = _event_time(document["created_at"])
        if occurred:
            previous = fallback_document_times.get(application_id)
            if previous is None or occurred > previous:
                fallback_document_times[application_id] = occurred
        if _document_has_validation_problem(document, stored_facts):
            problem_document_applications.add(application_id)
            if occurred:
                previous = document_times.get(application_id)
                if previous is None or occurred > previous:
                    document_times[application_id] = occurred
    for application_id, occurred in fallback_document_times.items():
        # Preserve attention if a future validation rule flags a document
        # without matching one of the current problem shapes; a known
        # blocking document must never borrow another document's timestamp.
        if application_id not in problem_document_applications:
            document_times.setdefault(application_id, occurred)

    result: dict[str, datetime] = {}
    for row in active:
        application = dict(row)
        preflight = preflight_by_application.get(application["id"])
        payload = preflight["payload"] if preflight else None
        if isinstance(payload, dict):
            current = (
                profile_version == application["profile_version"]
                and payload.get("profile_version") == application["profile_version"]
                and payload.get("document_version") == application["document_version"]
                and payload.get("route_id") == application["route_id"]
            )
            application["question_preflight"] = {
                **payload, "event_id": preflight["id"], "is_current": current,
            }
        else:
            application["question_preflight"] = None
        blocker_application = application
        if application["id"] not in current_document_applications:
            # Documents generated for an older profile revision are stale even
            # when the application row was reopened under the current revision.
            blocker_application = {**application, "document_version": 0}
        blockers = derive_review_blockers(store, blocker_application, None)
        if not blockers:
            continue
        sources = {blocker["source"] for blocker in blockers}
        times = []
        if "application_state" in sources:
            state_row = state_by_application.get(application["id"])
            if (state_row and state_row["action"] == application["state"]
                    and application["state"] in _ATTENTION_STATES):
                occurred = _event_time(state_row["timestamp"])
                if occurred is not None:
                    times.append(occurred)
        if "question_preflight" in sources and isinstance(payload, dict):
            occurred = (_event_time(payload.get("observed_at"))
                        or _event_time(preflight["timestamp"]))
            if occurred is not None:
                times.append(occurred)
        if "application_document" in sources and document_times.get(application["id"]):
            times.append(document_times[application["id"]])
        if times:
            occurred = max(times)
            previous = result.get(application["job_id"])
            if previous is None or occurred > previous:
                result[application["job_id"]] = occurred
    return result


def _candidate_rows(store, profile_id: str, *, day: date, timezone_name: str,
                    as_of: datetime) -> tuple[dict, list[dict], bool]:
    """Use a bounded current profile-scoped canonical-job scan."""
    profile = store.profile(profile_id)
    scan_rows = store.jobs(
        profile_id=profile_id, sort="score", limit=_SCAN_QUERY_LIMIT,
    )
    rows = scan_rows[:_CANDIDATE_SCAN_LIMIT]
    selected = []
    seen = set()
    candidate_rows = []
    for source_row in rows:
        row = dict(source_row)
        job_id = row.get("id")
        if not isinstance(job_id, str) or not job_id or job_id in seen:
            continue
        seen.add(job_id)
        candidate_rows.append(row)
    probe_rows = scan_rows[_CANDIDATE_SCAN_LIMIT:]
    group_ids = [row["id"] for row in candidate_rows]
    seen_group_ids = set(group_ids)
    for probe_row in probe_rows:
        probe_id = probe_row.get("id")
        if isinstance(probe_id, str) and probe_id and probe_id not in seen_group_ids:
            seen_group_ids.add(probe_id)
            group_ids.append(probe_id)
    match_groups = _current_match_groups(
        store, profile_id, profile["version"], group_ids,
    )
    # Store.jobs sorts scored rows ahead of null scores. One extra scored row
    # or an unscored lookahead row with a usable current-profile match group
    # proves the scan was truncated; an exhausted empty unscored tail does not.
    # Never treat lookahead rows as candidates or as proof an item exists.
    candidate_scan_truncated = False
    if probe_rows:
        for probe_row in probe_rows:
            probe_id = probe_row.get("id")
            probe_group = (
                match_groups.get(probe_id, []) if isinstance(probe_id, str) else []
            )
            if (
                probe_row.get("match_score") is not None
                or _match_group_context(probe_group) is not None
            ):
                candidate_scan_truncated = True
                break
        if not candidate_scan_truncated and len(scan_rows) >= _SCAN_QUERY_LIMIT:
            # The bounded lookahead window was full; unseen rows may contain
            # another eligible group even if all inspected lookahead rows did not.
            candidate_scan_truncated = True
    for row in candidate_rows:
        job_id = row["id"]
        context = _match_group_context(match_groups.get(job_id, []))
        if context is None:
            continue
        rationale, unknowns = context
        evidence = _source_evidence(store, row, profile_id)
        if not evidence:
            unknowns.append("Source posting evidence is unavailable.")
        elif any(not item.get("posted_at") for item in evidence):
            unknowns.append("The source-reported posted date is unknown.")
        selected.append({
            "id": job_id,
            "title": row.get("title") or "",
            "company": row.get("company") or "",
            "match_rationale": rationale,
            "source_evidence": evidence,
            "unknowns": unknowns,
            "first_matched_at": None,
            "material_changed_at": None,
            "attention_at": None,
        })
    matched_at = _current_match_times(store, profile_id, profile["version"], [row["id"] for row in selected])
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, TypeError) as error:
        raise ValueError("A valid IANA timezone is required") from error
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must include a timezone")
    try:
        start = datetime.combine(day, time.min, tzinfo=zone).astimezone(timezone.utc)
        end = min(datetime.combine(day + timedelta(days=1), time.min,
                                   tzinfo=zone).astimezone(timezone.utc),
                  as_of.astimezone(timezone.utc))
    except OverflowError as error:
        raise ValueError("The requested date window is outside supported bounds") from error
    material_times = _material_change_times(store, [row["id"] for row in selected],
                                            start=start, end=end, matched_at=matched_at)
    attention_times = _current_application_attention_times(
        store, profile_id, profile["version"], [row["id"] for row in selected],
    )
    for row in selected:
        first_matched_at = matched_at.get(row["id"])
        material_changed_at = material_times.get(row["id"])
        attention_at = attention_times.get(row["id"])
        row["first_matched_at"] = first_matched_at.isoformat() if first_matched_at else None
        row["material_changed_at"] = material_changed_at.isoformat() if material_changed_at else None
        row["attention_at"] = attention_at.isoformat() if attention_at else None
    return profile, selected, candidate_scan_truncated


def _build_batch(store, profile_id: str, *, day: date, timezone_name: str,
                 limit: int, as_of: datetime | None = None) -> tuple[dict, dict]:
    as_of = as_of or datetime.now(timezone.utc)
    profile, candidates, candidate_scan_truncated = _candidate_rows(
        store, profile_id, day=day, timezone_name=timezone_name, as_of=as_of,
    )
    decisions = read_review_decisions(store, profile_id, [row["id"] for row in candidates])
    options = {"day": day, "timezone_name": timezone_name, "limit": limit,
               "decisions": decisions, "as_of": as_of}
    batch = build_daily_review_batch(candidates, **options)
    batch["profile_version"] = profile["version"]
    batch["candidate_scan_truncated"] = candidate_scan_truncated
    return batch, {row["id"] for row in candidates}


def _request_exists(store, profile_id: str, job_id: str, request_id: str) -> bool:
    event_id = identity("daily-review-decision", profile_id, job_id, request_id)
    with store.engine.connect() as connection:
        return connection.execute(select(m.audit.c.id).where(
            m.audit.c.id == event_id,
            m.audit.c.entity_id == identity("daily-review-inbox", profile_id, job_id),
            m.audit.c.action == "DAILY_REVIEW_DECISION",
        )).first() is not None


def create_daily_review_inbox_router(store, *, clock=None) -> APIRouter:
    """Build the inbox router for a single Store."""
    router = APIRouter()
    request_clock = clock or (lambda: datetime.now(timezone.utc))

    @router.get("/profiles/{profile_id}/daily-review-inbox")
    def daily_review_inbox(
        profile_id: str,
        day: date,
        request: Request,
        timezone: str = Query(min_length=1, max_length=128),
        limit: int = Query(default=25, ge=1, le=MAX_BATCH_SIZE),
    ):
        raw_profile_id = _raw_inbox_profile_id(request)
        if raw_profile_id is not None:
            profile_id = raw_profile_id
        try:
            batch, _ = _build_batch(store, profile_id, day=day, timezone_name=timezone,
                                    limit=limit, as_of=request_clock())
            return batch
        except NoResultFound:
            raise HTTPException(404, detail={"code": "DAILY_REVIEW_PROFILE_NOT_FOUND"}) from None
        except ValueError as error:
            raise HTTPException(422, detail={"code": "DAILY_REVIEW_REQUEST_INVALID", "message": str(error)}) from None

    @router.put("/profiles/{profile_id}/daily-review-inbox/{job_id:path}/decision")
    def daily_review_decision(profile_id: str, job_id: str,
                              value: DailyReviewDecisionInput, request: Request):
        raw_ids = _raw_inbox_decision_ids(request)
        if raw_ids is not None:
            profile_id, job_id = raw_ids
        try:
            day = date.fromisoformat(value.day)
        except ValueError:
            raise HTTPException(422, detail={"code": "DAILY_REVIEW_REQUEST_INVALID"}) from None
        try:
            profile = store.profile(profile_id)
            if profile["version"] != value.expected_profile_version:
                raise HTTPException(409, detail={"code": "DAILY_REVIEW_PROFILE_STALE"})
            batch, eligible_ids = _build_batch(store, profile_id, day=day,
                                               timezone_name=value.timezone,
                                               limit=MAX_BATCH_SIZE,
                                               as_of=request_clock())
            # An idempotent replay of a durable decision reads back that decision
            # even if the canonical job has since left the bounded candidate scan
            # (for example, its current match was removed or rescored below the
            # scan bound). New decisions still require current eligibility and
            # selection; conflict content is refused inside the write helper.
            replay = _request_exists(store, profile_id, job_id, value.request_id)
            if not replay:
                if job_id not in eligible_ids:
                    raise HTTPException(404, detail={"code": "DAILY_REVIEW_JOB_NOT_ELIGIBLE"})
                if not any(item["job_id"] == job_id for item in batch["items"]):
                    raise HTTPException(404, detail={"code": "DAILY_REVIEW_JOB_NOT_SELECTED"})
            if value.status == "SNOOZED" and not value.snooze_until:
                raise HTTPException(422, detail={"code": "DAILY_REVIEW_SNOOZE_REQUIRED"})
            if value.status == "REVIEWED" and value.snooze_until is not None:
                raise HTTPException(422, detail={"code": "DAILY_REVIEW_SNOOZE_NOT_ALLOWED"})
            current_profile = store.profile(profile_id)
            if current_profile["version"] != value.expected_profile_version:
                raise HTTPException(409, detail={"code": "DAILY_REVIEW_PROFILE_STALE"})
            try:
                return record_review_decision(store, profile_id, job_id, value.status,
                                              value.request_id, snooze_until=value.snooze_until,
                                              expected_profile_version=value.expected_profile_version)
            except ProfileVersionConflict:
                raise HTTPException(409, detail={"code": "DAILY_REVIEW_PROFILE_STALE"}) from None
            except ValueError as error:
                if "already used" in str(error):
                    raise HTTPException(409, detail={"code": "DAILY_REVIEW_REQUEST_CONFLICT"}) from None
                raise HTTPException(422, detail={"code": "DAILY_REVIEW_REQUEST_INVALID"}) from None
        except NoResultFound:
            raise HTTPException(404, detail={"code": "DAILY_REVIEW_PROFILE_OR_JOB_NOT_FOUND"}) from None
        except ValueError as error:
            raise HTTPException(422, detail={"code": "DAILY_REVIEW_REQUEST_INVALID", "message": str(error)}) from None

    return router
