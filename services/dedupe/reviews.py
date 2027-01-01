"""Persistent ambiguous-duplicate review decisions."""
from __future__ import annotations

from sqlalchemy import func, select, update

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.dedupe.merge import merge_canonical_jobs, restore_merge_route_review

ACTIONS = {"MERGE", "KEEP_SEPARATE", "NEVER_MERGE"}
_MERGE_AUDIT = "DUPLICATE_REVIEW_MERGED"


def _pair(left_job_id, right_job_id):
    if not all(isinstance(value, str) and value for value in (left_job_id, right_job_id)):
        raise ValueError("DUPLICATE_JOB_ID_REQUIRED")
    if left_job_id == right_job_id:
        raise ValueError("DUPLICATE_PAIR_IDENTICAL")
    return tuple(sorted((left_job_id, right_job_id)))


def save_review_candidate(store, left_job_id, right_job_id, confidence, evidence):
    left_job_id, right_job_id = _pair(left_job_id, right_job_id)
    if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
        raise ValueError("DUPLICATE_CONFIDENCE_INVALID")
    identifier = identity("duplicate-review", left_job_id, right_job_id)
    timestamp = now()
    with store.engine.begin() as connection:
        connection.execute(select(m.jobs.c.id).where(m.jobs.c.id == left_job_id)).one()
        connection.execute(select(m.jobs.c.id).where(m.jobs.c.id == right_job_id)).one()
        existing = connection.execute(select(m.dedupe_reviews).where(
            m.dedupe_reviews.c.id == identifier)).mappings().one_or_none()
        if existing and existing["decision"] == "NEVER_MERGE":
            return dict(existing)
        created_at = existing["created_at"] if existing else timestamp
        decision = existing["decision"] if existing else None
        state = existing["state"] if existing and decision else "DUPLICATE_REVIEW_REQUIRED"
        upsert(connection, m.dedupe_reviews, {
            "id": identifier,
            "left_job_id": left_job_id,
            "right_job_id": right_job_id,
            "confidence": float(confidence),
            "state": state,
            "evidence": evidence,
            "decision": decision,
            "created_at": created_at,
            "updated_at": timestamp,
        }, replace=True)
        store._audit(connection, identifier, "DUPLICATE_REVIEW_REQUIRED", {
            "left_job_id": left_job_id,
            "right_job_id": right_job_id,
            "confidence": float(confidence),
        })
        return dict(connection.execute(select(m.dedupe_reviews).where(
            m.dedupe_reviews.c.id == identifier)).mappings().one())


def record_review_decision(store, review_id, action):
    action = str(action or "").upper()
    if action not in ACTIONS:
        raise ValueError("DUPLICATE_DECISION_INVALID")
    state = {
        "MERGE": "MERGE_APPROVED",
        "KEEP_SEPARATE": "KEEP_SEPARATE",
        "NEVER_MERGE": "NEVER_MERGE",
    }[action]
    timestamp = now()
    if action == "MERGE":
        return _merge_approved_review(store, review_id, timestamp)
    with store.engine.begin() as connection:
        row = connection.execute(select(m.dedupe_reviews).where(
            m.dedupe_reviews.c.id == review_id).with_for_update()).mappings().one()
        connection.execute(m.dedupe_reviews.update().where(
            m.dedupe_reviews.c.id == review_id).values(
                decision=action, state=state, updated_at=timestamp))
        store._audit(connection, review_id, "DUPLICATE_REVIEW_DECIDED", {
            "decision": action,
            "left_job_id": row["left_job_id"],
            "right_job_id": row["right_job_id"],
        })
        return dict(connection.execute(select(m.dedupe_reviews).where(
            m.dedupe_reviews.c.id == review_id)).mappings().one())


def _merge_reply(payload):
    review = dict(payload.get("review") or {})
    kept = payload.get("kept_job_id")
    merged = payload.get("merged_job_id")
    return {
        **review,
        "merged_into_job_id": kept,
        "merged_job_ids": [kept, merged],
        "merge": payload.get("merge"),
    }


def _merge_audit_reply(connection, review_id):
    prior = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == review_id,
        m.audit.c.action == _MERGE_AUDIT,
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
    if prior is not None:
        restore_merge_route_review(connection, prior)
        return _merge_reply(prior)
    from sqlalchemy.exc import NoResultFound
    raise NoResultFound("Duplicate review not found")


def _merge_approved_review(store, review_id, timestamp):
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        preview = connection.execute(select(
            m.dedupe_reviews.c.left_job_id, m.dedupe_reviews.c.right_job_id).where(
                m.dedupe_reviews.c.id == review_id)).mappings().one_or_none()
        if preview is None:
            return _merge_audit_reply(connection, review_id)
        # Match ingestion lock order: take company advisory lock(s) before any
        # review or job row lock so concurrent merges serialize instead of
        # holding a review row while waiting for the company lock.
        company_ids = sorted(set(connection.execute(select(m.jobs.c.company_id).where(
            m.jobs.c.id.in_((preview["left_job_id"], preview["right_job_id"])),
        )).scalars()))
        from services.dedupe.ingestion_identity import lock_company_ingestion
        lock_company_ingestion(connection, company_ids)
        # Cross-company review pairs carry FKs into both companies. Serialize
        # approved merges before locking any profile, review or job row.
        if connection.dialect.name == "postgresql":
            connection.execute(select(func.pg_advisory_xact_lock(107746292, 299)))
        row = connection.execute(select(m.dedupe_reviews).where(
            m.dedupe_reviews.c.id == review_id).with_for_update()).mappings().one_or_none()
        if row is None:
            return _merge_audit_reply(connection, review_id)
        row = dict(row)
        if row["decision"] == "NEVER_MERGE" or row["state"] == "NEVER_MERGE":
            raise ValueError("DUPLICATE_MERGE_NEVER_MERGE_FORBIDDEN")
        connection.execute(update(m.dedupe_reviews).where(
            m.dedupe_reviews.c.id == review_id).values(
                state="MERGE_APPROVED", decision="MERGE", updated_at=timestamp))
        approved = dict(connection.execute(select(m.dedupe_reviews).where(
            m.dedupe_reviews.c.id == review_id)).mappings().one())
        merge = merge_canonical_jobs(
            store, connection, row["left_job_id"], row["right_job_id"], at=timestamp)
        payload = {
            "review_id": review_id,
            "review": approved,
            "kept_job_id": merge["kept_job_id"],
            "merged_job_id": merge["merged_job_id"],
            "merge": merge,
        }
        store._audit(connection, review_id, "DUPLICATE_REVIEW_DECIDED", {
            "decision": "MERGE",
            "left_job_id": row["left_job_id"],
            "right_job_id": row["right_job_id"],
        })
        store._audit(connection, review_id, _MERGE_AUDIT, payload)
        store._audit(connection, merge["kept_job_id"], "DUPLICATE_JOBS_MERGED", {
            "kept_job_id": merge["kept_job_id"],
            "merged_job_id": merge["merged_job_id"],
            "postings_moved": merge["postings_moved"],
            "routes_moved": merge["routes_moved"],
            "applications_moved": merge["applications_moved"],
            "authority": merge["authority"],
            "review_id": review_id,
        })
        return _merge_reply(payload)


def list_duplicate_reviews(store, state=None):
    with store.engine.connect() as connection:
        statement = select(m.dedupe_reviews)
        if state:
            statement = statement.where(m.dedupe_reviews.c.state == state)
        return [dict(row) for row in connection.execute(
            statement.order_by(m.dedupe_reviews.c.updated_at.desc(), m.dedupe_reviews.c.id)).mappings()]
