"""User-approved canonical-job merge preserving source and user evidence."""
from __future__ import annotations

from sqlalchemy import delete, func, insert, or_, select, update

from packages.persistence import job_decision_briefs as _job_decision_briefs  # noqa: F401
from packages.persistence import models as m
from packages.persistence import resume_impact as _resume_impact  # noqa: F401
from packages.persistence import resume_workspace as _resume_workspace  # noqa: F401
from packages.persistence.store import identity

# Immutable or user-owned job-scoped artifacts can stay attached to exactly one
# canonical job. Keep the job that owns them as the survivor instead of
# rewriting their immutable content or orphaning their audit entities.
PINNED_ARTIFACT_TABLES = (
    "application_kit_manifests",
    "job_decision_brief_versions",
    "interview_prep_packs",
    "networking_outreach_drafts",
    "resume_impact_analysis_revisions",
    "resume_workspace_revisions",
    "contact_proposals",
    "verified_route_discovery_intents",
)
_JOB_REFERENCE_TABLES = {
    "ai_document_reviews",
    "ai_job_evaluations",
    "application_routes",
    "applications",
    "company_discovery_requests",
    "company_name_confirmations",
    "dedupe_reviews",
    "job_description_revisions",
    "job_lifecycle_observations",
    "job_matches",
    "job_postings",
    "profile_job_views",
    "selected_search_match_results",
    "source_candidate_observations",
    *PINNED_ARTIFACT_TABLES,
}
_USER_AUDIT_PREFIXES = ("job-tracking", "job-task-list", "daily-review-inbox")
_ROUTE_PREFERENCE_ACTION = "APPLICATION_ROUTE_PREFERENCE"
_ROUTE_AUTHORITY_RANK = {
    "UNKNOWN": 0,
    "AGGREGATOR": 10,
    "TRUSTED_INTEGRATED_BOARD": 15,
    "DIRECT_EMPLOYER": 20,
    "VERIFIED_ATS": 30,
    "VERIFIED_EMPLOYER": 40,
}


def _check_supported_references():
    """Fail closed when a new job-scoped table is not covered by merge rules."""
    for table in m.metadata.tables.values():
        job_columns = {
            column.name for column in table.columns
            if column.name in {"job_id", "left_job_id", "right_job_id", "trigger_job_id"}
            or any(fk.target_fullname == "canonical_jobs.id" for fk in column.foreign_keys)
        }
        if job_columns and table.name not in _JOB_REFERENCE_TABLES:
            raise ValueError("DUPLICATE_MERGE_UNSUPPORTED_JOB_REFERENCE")


def _audit_user_state_jobs(connection, job_ids):
    """Return which candidate jobs own append-only user tracking/review state."""
    own = set()
    profiles = list(connection.execute(select(m.profiles.c.id)).scalars())
    lookup = {}
    for job_id in job_ids:
        for profile_id in profiles:
            for prefix in _USER_AUDIT_PREFIXES:
                lookup[identity(prefix, profile_id, job_id)] = job_id
    if not lookup:
        return own
    entities = list(lookup)
    for offset in range(0, len(entities), 500):
        for entity_id in connection.execute(select(m.audit.c.entity_id).where(
                m.audit.c.entity_id.in_(entities[offset:offset + 500])).distinct()).scalars():
            if entity_id in lookup:
                own.add(lookup[entity_id])
    return own


def _pinned_jobs(connection, job_ids):
    pinned = _audit_user_state_jobs(connection, job_ids)
    for job_id in job_ids:
        for table_name in PINNED_ARTIFACT_TABLES:
            table = m.metadata.tables[table_name]
            if connection.execute(select(func.count()).select_from(table).where(
                    table.c.job_id == job_id)).scalar_one():
                pinned.add(job_id)
                break
    # Professional contact links attach to jobs polymorphically, so their job
    # owner must survive too instead of being left pointing at a deleted job.
    pinned.update(connection.execute(select(
        m.professional_contact_links.c.entity_id,
    ).where(
        m.professional_contact_links.c.entity_type == "job",
        m.professional_contact_links.c.entity_id.in_(tuple(job_ids)),
    )).scalars())
    # A job whose route target is under review owns that review instruction and
    # the receipt-bearing application pinned to the route. Keeping it as the
    # survivor ensures later source re-resolution sees the same owned route id
    # and preserves the exact instruction instead of selecting another job's
    # route. Both jobs claiming distinct review states fail closed.
    for job_id in job_ids:
        attributes = connection.execute(select(m.jobs.c.attributes).where(
            m.jobs.c.id == job_id)).scalar_one_or_none()
        if not isinstance(attributes, dict):
            continue
        resolution = attributes.get("source_resolution")
        if (not isinstance(resolution, dict)
                or resolution.get("route_review_required") is not True):
            continue
        route_id = resolution.get("preserved_route_id")
        if isinstance(route_id, str) and connection.execute(select(
                m.routes.c.id).where(
                    m.routes.c.id == route_id,
                    m.routes.c.job_id == job_id,
                )).first() is not None:
            pinned.add(job_id)
    return pinned


def _merge_description_revisions(connection, keep, drop):
    statement = select(m.job_description_revisions).where(
        m.job_description_revisions.c.job_id.in_([keep, drop]))
    rows = [dict(row) for row in connection.execute(statement).mappings()]
    rows.sort(key=lambda row: (
        row.get("recorded_at") or "",
        row.get("observed_at") or "",
        row["job_id"],
        row["sequence"],
    ))
    connection.execute(delete(m.job_description_revisions).where(
        m.job_description_revisions.c.job_id.in_([keep, drop])))
    for sequence, row in enumerate(rows, start=1):
        values = dict(row)
        values["id"] = identity("job-description", keep, sequence)
        values["job_id"] = keep
        values["sequence"] = sequence
        connection.execute(insert(m.job_description_revisions).values(**values))
    return len(rows)


def _merge_matches(connection, keep, drop):
    statement = select(m.matches).where(m.matches.c.job_id.in_([keep, drop]))
    rows = [dict(row) for row in connection.execute(statement).mappings()]
    grouped = {}
    for row in rows:
        key = (row["profile_id"], row["profile_version"])
        previous = grouped.get(key)
        if previous is None:
            grouped[key] = row
            continue
        # Prefer the survivor's existing result, then the stronger result, then
        # a stable ID. Current profile versions are recomputed after merge.
        previous_key = (previous["job_id"] == keep, previous.get("score") is not None,
                        previous.get("score") or -1, previous["id"])
        row_key = (row["job_id"] == keep, row.get("score") is not None,
                   row.get("score") or -1, row["id"])
        if row_key > previous_key:
            grouped[key] = row
    connection.execute(delete(m.matches).where(
        m.matches.c.job_id.in_([keep, drop])))
    affected_profiles = set()
    for (profile_id, profile_version), row in sorted(grouped.items()):
        affected_profiles.add(profile_id)
        values = dict(row)
        values["id"] = identity(keep, profile_id, profile_version)
        values["job_id"] = keep
        connection.execute(insert(m.matches).values(**values))
    return affected_profiles


def _merge_job_views(connection, keep, drop):
    statement = select(m.profile_job_views).where(
        m.profile_job_views.c.job_id.in_([keep, drop]))
    rows = [dict(row) for row in connection.execute(statement).mappings()]
    grouped = {}
    for row in rows:
        profile_id = row["profile_id"]
        previous = grouped.get(profile_id)
        key = (row["viewed_at"], row["visit_order"], row["job_id"] == keep)
        if previous is None or key > (previous["viewed_at"], previous["visit_order"],
                                      previous["job_id"] == keep):
            grouped[profile_id] = row
    connection.execute(delete(m.profile_job_views).where(
        m.profile_job_views.c.job_id.in_([keep, drop])))
    for profile_id, row in sorted(grouped.items()):
        connection.execute(insert(m.profile_job_views).values(
            id=identity("recent-job-view", profile_id, keep),
            profile_id=profile_id,
            job_id=keep,
            viewed_at=row["viewed_at"],
            visit_order=row["visit_order"],
        ))


def _merge_ai_history(connection, keep, drop):
    for row in connection.execute(select(m.ai_job_evaluations).where(
            m.ai_job_evaluations.c.job_id == drop)).mappings().all():
        target = connection.execute(select(m.ai_job_evaluations.c.id).where(
            m.ai_job_evaluations.c.run_id == row["run_id"],
            m.ai_job_evaluations.c.job_id == keep)).first()
        if target is not None:
            connection.execute(delete(m.ai_job_evaluations).where(
                m.ai_job_evaluations.c.id == row["id"]))
        else:
            connection.execute(update(m.ai_job_evaluations).where(
                m.ai_job_evaluations.c.id == row["id"]).values(
                    id=identity(row["run_id"], keep), job_id=keep))
    for row in connection.execute(select(m.ai_document_reviews).where(
            m.ai_document_reviews.c.job_id == drop)).mappings().all():
        target = connection.execute(select(m.ai_document_reviews.c.id).where(
            m.ai_document_reviews.c.run_id == row["run_id"],
            m.ai_document_reviews.c.job_id == keep)).first()
        if target is not None:
            connection.execute(delete(m.ai_document_reviews).where(
                m.ai_document_reviews.c.id == row["id"]))
        else:
            connection.execute(update(m.ai_document_reviews).where(
                m.ai_document_reviews.c.id == row["id"]).values(
                    id=identity(row["run_id"], keep, "ai-document-review"),
                    job_id=keep))


def _preferred_route_choices(connection, company_id):
    """Return the latest user-reviewed route choice per profile and route."""
    rows = connection.execute(select(
        m.audit.c.entity_id, m.audit.c.payload, m.audit.c.timestamp, m.audit.c.id,
    ).where(
        m.audit.c.action == _ROUTE_PREFERENCE_ACTION,
        m.audit.c.payload["company_id"].as_string() == company_id,
    ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings()
    latest = {}
    for row in rows:
        payload = row["payload"]
        if not isinstance(payload, dict) or payload.get("company_id") != company_id:
            continue
        provider, tenant = payload.get("provider"), payload.get("tenant")
        if not isinstance(provider, str) or not isinstance(tenant, str):
            continue
        latest[(row["entity_id"], (provider, tenant))] = {
            "preferred": payload.get("preferred") is True,
            "timestamp": row["timestamp"],
        }
    return latest


def _preferred_route_identities(connection, company_id):
    """Return currently user-preferred route identities for one company."""
    return {
        identity
        for (_, identity), choice in _preferred_route_choices(
            connection, company_id).items()
        if choice["preferred"]
    }


def _preserved_review_route_ids(jobs, routes_by_id):
    """Return existing route-review targets that survive this merge."""
    preserved = set()
    for job in jobs:
        attributes = job.get("attributes")
        if not isinstance(attributes, dict):
            continue
        resolution = attributes.get("source_resolution")
        if (not isinstance(resolution, dict)
                or resolution.get("route_review_required") is not True):
            continue
        route_id = resolution.get("preserved_route_id")
        if isinstance(route_id, str) and route_id in routes_by_id:
            preserved.add(route_id)
    return preserved


def _resolution_route(connection, company_id, keep_routes, drop_routes,
                      *, preserved_route_ids=()):
    """Choose one existing route for canonical value resolution.

    ``resolve_job_values`` requires either a collector-owned route whose id is
    the job id or exactly one saved route. A surviving job with opaque route
    ids may have several routes, including a user-preferred one. A route that
    was already under review stays the representative so merging cannot clear
    its preserved target or reroute a pinned application; otherwise expose the
    user-preferred/active/most-authoritative route while restoring the others
    and attaching the loser's routes afterwards.
    """
    all_routes = {
        row["id"]: row for row in (*keep_routes, *drop_routes)
    }
    preserved = [
        all_routes[route_id] for route_id in sorted(preserved_route_ids)
        if route_id in all_routes
    ]
    candidates = preserved or list(keep_routes) or list(drop_routes)
    if not candidates:
        return None
    if not preserved:
        preferred = _preferred_route_identities(connection, company_id)
        matching = [
            row for row in (*keep_routes, *drop_routes)
            if (row.get("provider"), row.get("tenant")) in preferred
        ]
        if matching:
            # A reviewed preference may point at the job being merged away.
            # Keep the exact route object so existing application choices stay
            # valid when that route is attached to the surviving job.
            candidates = matching
    route_ids = [row["id"] for row in candidates]
    in_use = set(connection.execute(select(m.applications.c.route_id).where(
        m.applications.c.route_id.in_(route_ids))).scalars())
    if not in_use:
        in_use = set(connection.execute(select(m.application_route_choices.c.route_id).where(
            m.application_route_choices.c.route_id.in_(route_ids))).scalars())
    active = [row for row in candidates if row["id"] in in_use]
    if active:
        candidates = active
    from services.dedupe.routes import qualify_route_authority
    qualified = qualify_route_authority(
        connection, [dict(row) for row in candidates])
    return max(zip(candidates, qualified), key=lambda pair: (
        _ROUTE_AUTHORITY_RANK.get(str(pair[1].get("authority") or "UNKNOWN"), 0),
        str(pair[0]["id"]),
    ))[0]


def _combine_review_rows(existing, incoming):
    result = dict(existing)
    left_decision = existing.get("decision")
    right_decision = incoming.get("decision")
    if left_decision and right_decision and left_decision != right_decision:
        if "NEVER_MERGE" in (left_decision, right_decision):
            winner = existing if left_decision == "NEVER_MERGE" else incoming
            for field in ("confidence", "state", "evidence", "decision"):
                result[field] = winner[field]
        else:
            raise ValueError("DUPLICATE_REVIEW_CONFLICT")
    elif not left_decision and right_decision:
        for field in ("confidence", "state", "evidence", "decision"):
            result[field] = incoming[field]
    result["created_at"] = min(existing["created_at"], incoming["created_at"])
    result["updated_at"] = max(existing["updated_at"], incoming["updated_at"])
    return result


def _reconcile_reviews(connection, keep, drop):
    """Remove the approved merge review and remap reviews involving the loser."""
    # Lock only the reviews this merge can remove, update, or combine. Locking
    # the whole review table would invert the company/job lock order against
    # another concurrent merge and could deadlock two unrelated companies.
    rows = [dict(row) for row in connection.execute(
        select(m.dedupe_reviews).where(or_(
            m.dedupe_reviews.c.left_job_id.in_((keep, drop)),
            m.dedupe_reviews.c.right_job_id.in_((keep, drop)),
        )).order_by(m.dedupe_reviews.c.id).with_for_update()).mappings()]
    kept_pairs = {
        (row["left_job_id"], row["right_job_id"]): row
        for row in rows
        if drop not in (row["left_job_id"], row["right_job_id"])
    }
    delete_ids = []
    moved = []
    updates = []
    for row in rows:
        pair = (row["left_job_id"], row["right_job_id"])
        if set(pair) == {keep, drop}:
            delete_ids.append(row["id"])
            continue
        if drop not in pair:
            continue
        other = pair[1] if pair[0] == drop else pair[0]
        if other == keep:
            delete_ids.append(row["id"])
            continue
        new_pair = tuple(sorted((keep, other)))
        existing = kept_pairs.get(new_pair)
        if existing is not None:
            combined = _combine_review_rows(existing, row)
            updates.append((existing["id"], combined))
            delete_ids.append(row["id"])
            kept_pairs[new_pair] = combined
        else:
            new_row = dict(row)
            new_row["left_job_id"], new_row["right_job_id"] = new_pair
            new_row["id"] = identity("duplicate-review", *new_pair)
            if connection.execute(select(m.dedupe_reviews.c.id).where(
                    m.dedupe_reviews.c.id == new_row["id"])).first() is not None:
                raise ValueError("DUPLICATE_REVIEW_CONFLICT")
            moved.append(new_row)
            delete_ids.append(row["id"])
            kept_pairs[new_pair] = new_row
    if delete_ids:
        connection.execute(delete(m.dedupe_reviews).where(
            m.dedupe_reviews.c.id.in_(sorted(set(delete_ids)))))
    for review_id, combined in updates:
        connection.execute(update(m.dedupe_reviews).where(
            m.dedupe_reviews.c.id == review_id).values(
                left_job_id=combined["left_job_id"],
                right_job_id=combined["right_job_id"],
                confidence=combined["confidence"],
                state=combined["state"],
                evidence=combined["evidence"],
                decision=combined["decision"],
                created_at=combined["created_at"],
                updated_at=combined["updated_at"]))
    for row in moved:
        connection.execute(insert(m.dedupe_reviews).values(**row))


def restore_merge_route_review(connection, payload):
    """Restore a preserved route-review instruction when a merge is replayed.

    Later source updates can withdraw or reclassify a preserved route. Replay
    restores the exact historical review instruction only while that route is
    still the same target and an application remains pinned to it. A route
    that was retargeted, a newer route-review instruction, or a newer explicit
    user route preference for another surviving route is legitimate newer
    authority and is left untouched; a previously restored historical
    instruction is cleared when such a newer preference supersedes it.
    Application targets and outcomes are never changed here.
    """
    merge_result = payload.get("merge") if isinstance(payload, dict) else None
    instruction = (
        merge_result.get("route_review")
        if isinstance(merge_result, dict) else None
    )
    if (not isinstance(instruction, dict)
            or instruction.get("route_review_required") is not True):
        return False
    kept = payload.get("kept_job_id")
    route_id = instruction.get("preserved_route_id")
    if not isinstance(kept, str) or not isinstance(route_id, str):
        return False
    company_id = connection.execute(select(m.jobs.c.company_id).where(
        m.jobs.c.id == kept)).scalar_one_or_none()
    if not isinstance(company_id, str):
        return False
    from services.dedupe.ingestion_identity import lock_company_ingestion
    lock_company_ingestion(connection, [company_id])
    route = connection.execute(select(m.routes).where(
        m.routes.c.id == route_id,
        m.routes.c.job_id == kept,
    )).mappings().one_or_none()
    if route is None:
        return False
    preserved_url = instruction.get("preserved_route_url")
    if not isinstance(preserved_url, str) or not preserved_url:
        preserved_url = route.get("url")
    if (not isinstance(preserved_url, str) or not preserved_url
            or route.get("url") != preserved_url):
        return False
    pinned = connection.execute(select(m.applications.c.id).where(
        m.applications.c.route_id == route_id,
        m.applications.c.job_id == kept,
    ).limit(1)).first()
    if pinned is None:
        return False
    # A newer user-reviewed route preference for another route on the survivor
    # is legitimate explicit authority; replay must not revive the historical
    # review instruction over it.
    review = payload.get("review")
    merged_at = review.get("updated_at") if isinstance(review, dict) else None
    superseded = False
    if isinstance(merged_at, str) and merged_at:
        preferred = {
            identity
            for (_, identity), choice in _preferred_route_choices(
                connection, company_id).items()
            if (choice["preferred"]
                and isinstance(choice["timestamp"], str)
                and choice["timestamp"] > merged_at)
        }
        if preferred:
            preserved_identity = (route.get("provider"), route.get("tenant"))
            competing = {
                (row["provider"], row["tenant"])
                for row in connection.execute(select(m.routes).where(
                    m.routes.c.job_id == kept,
                    m.routes.c.id != route_id,
                )).mappings()
                if (row["provider"], row["tenant"]) != preserved_identity
                and row.get("url") != preserved_url
            }
            superseded = bool(preferred & competing)
    attributes = connection.execute(select(m.jobs.c.attributes).where(
        m.jobs.c.id == kept).with_for_update()).scalar_one_or_none()
    if not isinstance(attributes, dict):
        attributes = {}
    resolution = attributes.get("source_resolution")
    if not isinstance(resolution, dict):
        resolution = {}
    if superseded:
        if (resolution.get("route_review_required") is True
                and resolution.get("preserved_route_id") == route_id
                and resolution.get("preserved_route_url") == preserved_url
                and resolution.get("selected_application_url") == preserved_url):
            # Clear only the historical instruction this replay had restored;
            # an active source review has a selected URL that differs from the
            # preserved route URL and must stay required to prevent rerouting.
            connection.execute(update(m.jobs).where(m.jobs.c.id == kept).values(
                attributes={**attributes, "source_resolution": {
                    **resolution,
                    "route_review_required": False,
                    "preserved_route_id": None,
                    "preserved_route_url": None,
                }},
            ))
            return True
        return False
    if resolution.get("route_review_required") is True:
        # Current resolution already carries a route-review instruction from
        # later source authority. Preserve it, whether it matches the
        # historical instruction or names a newer route review.
        return False
    desired = {
        "route_review_required": True,
        "preserved_route_id": route_id,
        "preserved_route_url": preserved_url,
    }
    if all(resolution.get(key) == value for key, value in desired.items()):
        return False
    connection.execute(update(m.jobs).where(m.jobs.c.id == kept).values(
        attributes={**attributes, "source_resolution": {
            **resolution, **desired,
        }},
    ))
    return True


def merge_canonical_jobs(store, connection, left_job_id, right_job_id, *, at):
    """Aggregate two duplicate canonical jobs into one durable survivor.

    The caller owns the transaction and holds the ingestion-compatible writer
    lock. Both jobs must belong to the same stored company. Source postings,
    routes, lifecycle evidence and candidate provenance are preserved; current
    canonical values are re-resolved with normal source authority priority.
    Applications and route choices retain their exact route targets. User
    tracking, review state, job-linked contacts and immutable job-scoped
    artifacts stay attached to the survivor; if both jobs own such artifacts
    the merge fails closed.
    """
    if (not isinstance(left_job_id, str) or not left_job_id
            or not isinstance(right_job_id, str) or not right_job_id
            or left_job_id == right_job_id):
        raise ValueError("DUPLICATE_MERGE_JOB_REQUIRED")
    _check_supported_references()
    candidate_ids = sorted((left_job_id, right_job_id))
    preview = {
        row["id"]: row["company_id"] for row in connection.execute(select(
            m.jobs.c.id, m.jobs.c.company_id).where(
                m.jobs.c.id.in_(candidate_ids))).mappings()
    }
    if len(preview) != 2:
        raise ValueError("DUPLICATE_MERGE_JOB_NOT_FOUND")
    if preview[left_job_id] != preview[right_job_id]:
        raise ValueError("DUPLICATE_MERGE_COMPANY_MISMATCH")
    # Match the ingestion lock order (company advisory lock, then jobs sorted)
    # so concurrent feeds cannot deadlock with an approved merge.
    from services.dedupe.ingestion_identity import lock_company_ingestion
    lock_company_ingestion(connection, [preview[left_job_id]])
    locked = {}
    for job_id in candidate_ids:
        row = connection.execute(select(m.jobs).where(
            m.jobs.c.id == job_id).with_for_update()).mappings().one_or_none()
        if row is None:
            raise ValueError("DUPLICATE_MERGE_JOB_NOT_FOUND")
        locked[job_id] = dict(row)
    left, right = candidate_ids
    if locked[left]["company_id"] != locked[right]["company_id"]:
        raise ValueError("DUPLICATE_MERGE_COMPANY_MISMATCH")
    company_id = locked[left]["company_id"]
    pinned = _pinned_jobs(connection, (left, right))
    if pinned == {left, right}:
        raise ValueError("DUPLICATE_MERGE_USER_DATA_CONFLICT")
    if left in pinned:
        keep, drop = left, right
    elif right in pinned:
        keep, drop = right, left
    else:
        keep, drop = left, right
    # Defensive verification: no pinned row may be repointed or orphaned.
    if drop in _pinned_jobs(connection, (drop,)):
        raise ValueError("DUPLICATE_MERGE_USER_DATA_CONFLICT")

    moved_postings = list(connection.execute(select(m.postings.c.id).where(
        m.postings.c.job_id == drop)).scalars())
    keep_routes = [dict(row) for row in connection.execute(select(m.routes).where(
        m.routes.c.job_id == keep)).mappings()]
    drop_routes = [dict(row) for row in connection.execute(select(m.routes).where(
        m.routes.c.job_id == drop)).mappings()]
    preserved_review_routes = _preserved_review_route_ids(
        (locked[keep], locked[drop]),
        {row["id"]: row for row in (*keep_routes, *drop_routes)},
    )
    moved_routes = len(drop_routes)
    moved_applications = connection.execute(select(func.count()).select_from(
        m.applications).where(m.applications.c.job_id == drop)).scalar_one()

    connection.execute(update(m.postings).where(
        m.postings.c.job_id == drop).values(job_id=keep))
    connection.execute(update(m.job_lifecycle_observations).where(
        m.job_lifecycle_observations.c.job_id == drop).values(job_id=keep))
    _merge_description_revisions(connection, keep, drop)
    connection.execute(update(m.source_candidate_observations).where(
        m.source_candidate_observations.c.job_id == drop).values(job_id=keep))
    connection.execute(update(m.company_discovery_requests).where(
        m.company_discovery_requests.c.trigger_job_id == drop).values(
            trigger_job_id=keep))
    connection.execute(update(m.applications).where(
        m.applications.c.job_id == drop).values(job_id=keep))
    connection.execute(update(m.company_name_confirmations).where(
        m.company_name_confirmations.c.job_id == drop).values(job_id=keep))
    affected_profiles = _merge_matches(connection, keep, drop)
    affected_profiles.update(connection.execute(select(m.applications.c.profile_id).where(
        m.applications.c.job_id == keep)).scalars())
    _merge_job_views(connection, keep, drop)
    _merge_ai_history(connection, keep, drop)
    _reconcile_reviews(connection, keep, drop)
    # selected_search_match_results are immutable historical captures; their
    # stored job_id is retained as captured rather than rewritten.

    from services.audit_history import record_job_discovered, record_job_merged
    from services.dedupe.source_values import _refresh_match, resolve_job_values
    from services.discovery.lifecycle import resolve_lifecycle

    has_candidates = connection.execute(select(func.count()).select_from(
        m.posting_value_candidates.join(
            m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id)
    ).where(m.postings.c.job_id == keep)).scalar_one()
    if has_candidates:
        if not preserved_review_routes and any(
                row["id"] == keep for row in keep_routes):
            connection.execute(update(m.routes).where(
                m.routes.c.job_id == drop).values(job_id=keep))
            resolve_job_values(connection, keep, at=at, seen_at=at, profile=None)
        else:
            representative = _resolution_route(
                connection, company_id, keep_routes, drop_routes,
                preserved_route_ids=preserved_review_routes)
            if representative is None:
                resolve_job_values(connection, keep, at=at, seen_at=at, profile=None)
            else:
                # Keep only the representative route visible to canonical
                # resolution; restore every survivor route and attach the
                # loser's routes immediately after resolution.
                connection.execute(update(m.routes).where(
                    m.routes.c.job_id == keep).values(job_id=drop))
                connection.execute(update(m.routes).where(
                    m.routes.c.id == representative["id"]).values(job_id=keep))
                resolve_job_values(connection, keep, at=at, seen_at=at, profile=None)
                connection.execute(update(m.routes).where(
                    m.routes.c.job_id == drop).values(job_id=keep))
    else:
        resolve_lifecycle(connection, keep)
        connection.execute(update(m.routes).where(
            m.routes.c.job_id == drop).values(job_id=keep))
    connection.execute(delete(m.jobs).where(m.jobs.c.id == drop))
    job = dict(connection.execute(select(m.jobs).where(
        m.jobs.c.id == keep)).mappings().one())
    for profile_id in sorted(affected_profiles):
        profile = store.profile(profile_id, connection=connection)
        _refresh_match(connection, job, profile)
        record_job_discovered(connection, profile_id, keep,
                              profile_version=profile["version"])
        for posting_id in moved_postings:
            record_job_merged(connection, profile_id, keep, posting_id)
    resolution = (job.get("attributes") or {}).get("source_resolution") or {}
    result = {
        "kept_job_id": keep,
        "merged_job_id": drop,
        "postings_moved": len(moved_postings),
        "routes_moved": int(moved_routes),
        "applications_moved": int(moved_applications),
        "authority": resolution.get("authority", "UNKNOWN"),
    }
    if (isinstance(resolution, dict)
            and resolution.get("route_review_required") is True):
        result["route_review"] = {
            "route_review_required": True,
            "preserved_route_id": resolution.get("preserved_route_id"),
            "preserved_route_url": resolution.get("preserved_route_url"),
        }
    return result
