"""Pure, user-evidence-only contact proposals for MJ-REF-046.

This module does not fetch sources, resolve identities, persist CRM records, or
send messages. Its input is an explicit, bounded evidence bundle supplied by a
caller; names and role excerpts are copied exactly as supplied.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from urllib.parse import urlsplit

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.tracking.professional_contacts import (
    contact_identity_key,
    contact_link_target_is_profile_associated,
    validate_contact_draft,
    validate_link_draft,
)


MAX_EVIDENCE_ITEMS = 20
MAX_FIELD_LENGTH = 2000
CRM_HANDOFF_CONTRACT = "mjobs.contact-proposal-reviewed.v1"


def _text(value, code, *, maximum=MAX_FIELD_LENGTH):
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
        raise ValueError(code)
    return value


def _timestamp(value):
    raw = _text(value, "CONTACT_EVIDENCE_TIME_MISSING", maximum=64)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("CONTACT_EVIDENCE_TIME_INVALID") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("CONTACT_EVIDENCE_TIME_INVALID")
    return parsed.isoformat()


def _source_reference(value):
    raw = _text(value, "CONTACT_EVIDENCE_SOURCE_MISSING")
    try:
        parsed = urlsplit(raw)
        if (parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            raise ValueError()
        parsed.port
    except ValueError:
        raise ValueError("CONTACT_EVIDENCE_SOURCE_INVALID") from None
    return raw


def _unreviewed_handoff(scope, item):
    """The not-yet-reviewed CRM handoff for one eligible proposal."""
    return {
        "contract": CRM_HANDOFF_CONTRACT,
        "status": "NOT_REVIEWED",
        "candidate": {
            "profile_id": scope["profile_id"],
            "company_id": scope["company_id"],
            "company_purpose": scope["company_purpose"],
            "job_id": scope["job_id"],
            "job_role": scope["job_role"],
            "name": item["attributed_name"],
            "role_evidence": item["role_excerpt"],
            "source_reference": item["source_reference"],
            "observed_at": item["observed_at"],
            "user_reviewed": False,
            "reviewed_at": None,
        },
    }


def validate_contact_scope(profile_id, company_id, company_purpose, job_id, job_role):
    """Validate and return an exact profile/company/job proposal scope."""
    return {
        "profile_id": _text(profile_id, "CONTACT_SCOPE_PROFILE_REQUIRED", maximum=128),
        "company_id": _text(company_id, "CONTACT_SCOPE_COMPANY_REQUIRED", maximum=128),
        "company_purpose": _text(company_purpose, "CONTACT_SCOPE_PURPOSE_REQUIRED", maximum=200),
        "job_id": _text(job_id, "CONTACT_SCOPE_JOB_REQUIRED", maximum=128),
        "job_role": _text(job_role, "CONTACT_SCOPE_ROLE_REQUIRED", maximum=200),
    }


def build_contact_proposals(*, profile_id, company_id, company_purpose, job_id, job_role, evidence,
                            other_request_names=()):
    """Return scoped proposals and an explicit later-CRM review handoff.

    ``evidence`` contains only caller-provided records with exact attribution,
    source reference, observation time, scope, name, and role excerpt. Missing
    source/time is retained as a review-required item without an eligible
    handoff. Scope mismatches and conflicting exact names cannot be handed off.
    ``other_request_names`` carries exact names already proposed for the same
    profile and job by other requests; a differing name there is a conflict too.
    """
    scope = validate_contact_scope(profile_id, company_id, company_purpose, job_id, job_role)
    if not isinstance(evidence, (list, tuple)) or len(evidence) > MAX_EVIDENCE_ITEMS:
        raise ValueError("CONTACT_EVIDENCE_LIMIT")

    prepared = []
    for item in evidence:
        if not isinstance(item, dict):
            raise ValueError("CONTACT_EVIDENCE_INVALID")
        allowed = {"profile_id", "company_id", "company_purpose", "job_id", "job_role",
                   "source_reference", "observed_at", "attributed_name", "role_excerpt"}
        if set(item) - allowed:
            raise ValueError("CONTACT_EVIDENCE_UNSUPPORTED_FIELD")
        item_scope = {key: item.get(key) for key in scope}
        foreign_scope = any(value != scope[key] for key, value in item_scope.items())

        # Validate every supplied URL before it can enter the raw evidence_json
        # record, including review-only evidence that omits observed_at.
        supplied_source = item.get("source_reference")
        validated_source = _source_reference(supplied_source) if supplied_source else None
        # Incomplete provenance is reviewable but never promotion-eligible.
        provenance_missing = not supplied_source or not item.get("observed_at")
        source_reference = observed_at = None
        if not provenance_missing:
            source_reference = validated_source
            observed_at = _timestamp(item["observed_at"])

        name = item.get("attributed_name")
        role_excerpt = item.get("role_excerpt")
        if name is not None:
            name = _text(name, "CONTACT_ATTRIBUTED_NAME_INVALID", maximum=200)
        if role_excerpt is not None:
            # The current CRM's role field is limited to 200 characters; retain
            # the supplied excerpt exactly and require a shorter excerpt rather
            # than silently truncating it in the handoff.
            role_excerpt = _text(role_excerpt, "CONTACT_ROLE_EXCERPT_INVALID", maximum=200)
        prepared.append({
            "scope": dict(scope),
            "source_reference": source_reference,
            "observed_at": observed_at,
            "attributed_name": name,
            "role_excerpt": role_excerpt,
            "foreign_scope": foreign_scope,
            "provenance_missing": provenance_missing,
        })

    names = {item["attributed_name"] for item in prepared
             if item["attributed_name"] is not None and not item["foreign_scope"]}
    external = {name for name in other_request_names if name is not None}
    conflict = len(names) > 1 or (bool(names) and len(names | external) > 1)
    proposals = []
    for item in prepared:
        reasons = []
        if item["foreign_scope"]:
            reasons.append("FOREIGN_SCOPE")
        if item["provenance_missing"]:
            reasons.append("MISSING_PROVENANCE")
        if item["attributed_name"] is None:
            reasons.append("MISSING_ATTRIBUTED_NAME")
        if item["role_excerpt"] is None:
            reasons.append("MISSING_ROLE_EXCERPT")
        if conflict and not item["foreign_scope"]:
            reasons.append("CONFLICTING_IDENTITIES")
        eligible = not reasons
        proposals.append({
            "scope": item["scope"],
            "attributed_name": item["attributed_name"],
            "role_excerpt": item["role_excerpt"],
            "source_reference": item["source_reference"],
            "observed_at": item["observed_at"],
            "disposition": "AWAITING_USER_REVIEW" if eligible else "REVIEW_REQUIRED",
            "review_reasons": reasons,
            "crm_handoff": _unreviewed_handoff(scope, item) if eligible else None,
        })
    return {"scope": scope, "proposals": proposals, "outbound_action": "NONE"}


def mark_contact_proposal_reviewed(proposal, *, user_reviewed, reviewed_at):
    """Create the explicit #456 handoff payload after a separate user review."""
    if not isinstance(proposal, dict) or proposal.get("disposition") != "AWAITING_USER_REVIEW":
        raise ValueError("CONTACT_PROPOSAL_NOT_ELIGIBLE_FOR_REVIEW")
    if user_reviewed is not True:
        raise ValueError("CONTACT_PROPOSAL_REVIEW_REQUIRED")
    handoff = proposal.get("crm_handoff")
    if not isinstance(handoff, dict) or handoff.get("status") != "NOT_REVIEWED":
        raise ValueError("CONTACT_PROPOSAL_HANDOFF_INVALID")
    candidate = dict(handoff["candidate"])
    candidate["user_reviewed"] = True
    candidate["reviewed_at"] = _timestamp(reviewed_at)
    scope = proposal["scope"]
    return {
        "contract": CRM_HANDOFF_CONTRACT,
        "status": "USER_REVIEWED_CANDIDATE",
        "candidate": candidate,
        "crm_contact_draft": {
            "name": candidate["name"],
            "role": candidate["role_evidence"],
            "organization": "",
            "email": "",
            "source_type": "CITED_SOURCE",
            "source_url": candidate["source_reference"],
        },
        "crm_links": [
            {"type": "company", "entity_id": scope["company_id"],
             "label": scope["company_purpose"]},
            {"type": "job", "entity_id": scope["job_id"],
             "label": scope["job_role"]},
        ],
        "crm_write_performed": False,
        "outbound_action": "NONE",
    }


class ContactProposalConflict(ValueError):
    """A proposal replay conflicts with the original request."""


def _request_id(value):
    if (not isinstance(value, str) or not value or len(value) > 128
            or value != value.strip()):
        raise ValueError("CONTACT_REQUEST_ID_REQUIRED")
    return value


def _proposal_row(connection, profile_id, proposal_id):
    return connection.execute(select(m.contact_proposals).where(
        m.contact_proposals.c.profile_id == profile_id,
        m.contact_proposals.c.id == proposal_id,
    )).mappings().one_or_none()


def _proposal_dict(row):
    proposal = json.loads(row["proposal_json"])
    proposal["id"] = row["id"]
    proposal["profile_id"] = row["profile_id"]
    proposal["request_id"] = row["request_id"]
    proposal["expires_at"] = row["expires_at"]
    proposal.setdefault("dismissed_at", None)
    proposal["reviewed_at"] = row["reviewed_at"]
    proposal["crm_contact_id"] = row["crm_contact_id"]
    return proposal


def _proposal_name(row):
    """Return the exact attributed name of a stored proposal row, if any."""
    proposal = json.loads(row["proposal_json"])
    if proposal.get("dismissed_at") or "FOREIGN_SCOPE" in proposal.get("review_reasons", []):
        return None
    return proposal.get("attributed_name")


def _row_scope(row):
    return {"profile_id": row["profile_id"], "company_id": row["company_id"],
            "job_id": row["job_id"]}


def _other_request_rows(connection, scope, request_id):
    """Stored proposals for the same profile, company and job from other requests."""
    return list(connection.execute(select(m.contact_proposals).where(
        m.contact_proposals.c.profile_id == scope["profile_id"],
        m.contact_proposals.c.company_id == scope["company_id"],
        m.contact_proposals.c.job_id == scope["job_id"],
        m.contact_proposals.c.request_id != request_id,
    ).order_by(m.contact_proposals.c.created_at, m.contact_proposals.c.id)).mappings())


def existing_contact_proposal_rows(store, profile_id, request_id, *, connection=None):
    """Stored rows for one idempotency request ID in stable order."""
    statement = select(m.contact_proposals).where(
        m.contact_proposals.c.profile_id == profile_id,
        m.contact_proposals.c.request_id == request_id,
    ).order_by(m.contact_proposals.c.created_at, m.contact_proposals.c.id)
    if connection is not None:
        return list(connection.execute(statement).mappings())
    with store.engine.connect() as active:
        return list(active.execute(statement).mappings())


def _flag_other_request_conflicts(connection, rows, timestamp):
    """Move still-awaiting proposals from other requests into review after a new conflict."""
    for row in rows:
        if row["disposition"] != "AWAITING_USER_REVIEW" or _proposal_name(row) is None:
            continue
        proposal = json.loads(row["proposal_json"])
        if "CONFLICTING_IDENTITIES" not in proposal["review_reasons"]:
            proposal["review_reasons"].append("CONFLICTING_IDENTITIES")
        _set_conflict_uncertainty(proposal, True)
        proposal["disposition"] = "REVIEW_REQUIRED"
        proposal["crm_handoff"] = None
        connection.execute(m.contact_proposals.update().where(
            m.contact_proposals.c.profile_id == row["profile_id"],
            m.contact_proposals.c.id == row["id"],
            m.contact_proposals.c.disposition == "AWAITING_USER_REVIEW",
        ).values(
            disposition="REVIEW_REQUIRED",
            proposal_json=json.dumps(proposal, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")),
            updated_at=timestamp,
        ))


def _set_conflict_uncertainty(proposal, conflicting):
    """Keep an optional public-source uncertainty record aligned with review reasons."""
    uncertainty = proposal.get("uncertainty")
    if not isinstance(uncertainty, dict):
        return
    reasons = [reason for reason in uncertainty.get("reasons", [])
               if reason != "IDENTITY_CONFLICT"]
    if conflicting:
        reasons.append("IDENTITY_CONFLICT")
        level = "HIGH"
    elif not reasons:
        level = "LOW"
    elif reasons == ["ROLE_EVIDENCE_INDIRECT"]:
        level = "MEDIUM"
    else:
        level = "HIGH"
    uncertainty["reasons"] = reasons
    uncertainty["level"] = level


def persist_contact_proposals(store, profile_id, *, scope, request_id, evidence_record,
                              build_proposals, existing_matches=None):
    """Persist one idempotent proposal request with cross-request conflict checks."""
    def _matches_existing(row):
        if any(row[key] != scope[key]
               for key in ("company_id", "company_purpose", "job_id", "job_role")):
            return False
        if existing_matches is not None:
            return bool(existing_matches(row))
        return row["evidence_json"] == evidence_record

    timestamp = now()
    expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id).with_for_update()).one()
        existing = existing_contact_proposal_rows(
            store, profile_id, request_id, connection=connection)
        if existing:
            if not all(_matches_existing(row) for row in existing):
                raise ContactProposalConflict(
                    "Contact proposal request ID was reused for different evidence")
        else:
            others = _other_request_rows(connection, scope, request_id)
            other_names = [_proposal_name(row) for row in others]
            built = build_proposals(other_names)
            if any("CONFLICTING_IDENTITIES" in p["review_reasons"] for p in built["proposals"]):
                _flag_other_request_conflicts(connection, others, timestamp)
            for index, proposal in enumerate(built["proposals"]):
                proposal_id = identity("contact-proposal", profile_id, request_id, index)
                connection.execute(m.contact_proposals.insert().values(
                    id=proposal_id,
                    profile_id=profile_id,
                    company_id=scope["company_id"],
                    company_purpose=scope["company_purpose"],
                    job_id=scope["job_id"],
                    job_role=scope["job_role"],
                    request_id=request_id,
                    evidence_json=evidence_record,
                    proposal_json=json.dumps(proposal, sort_keys=True, ensure_ascii=False,
                                             separators=(",", ":")),
                    disposition=proposal["disposition"],
                    expires_at=expires,
                    reviewed_at=None,
                    crm_contact_id=None,
                    created_at=timestamp,
                    updated_at=timestamp,
                ))
    return list_contact_proposals(store, profile_id,
                                  company_id=scope["company_id"],
                                  job_id=scope["job_id"],
                                  request_id=request_id)


def create_contact_proposals(store, profile_id, value):
    """Persist evidence-bound proposals and return exact profile-scoped readback."""
    if not isinstance(value, dict):
        raise ValueError("CONTACT_PROPOSAL_REQUEST_INVALID")
    allowed = {"company_id", "company_purpose", "job_id", "job_role", "evidence", "request_id"}
    if set(value) - allowed:
        raise ValueError("CONTACT_PROPOSAL_REQUEST_INVALID")
    request_id = _request_id(value.get("request_id"))
    store.profile(profile_id)
    scope = validate_contact_scope(
        profile_id, value.get("company_id"), value.get("company_purpose"),
        value.get("job_id"), value.get("job_role"))
    evidence = value.get("evidence")
    if not isinstance(evidence, (list, tuple)) or len(evidence) > MAX_EVIDENCE_ITEMS:
        raise ValueError("CONTACT_EVIDENCE_LIMIT")
    build_contact_proposals(**scope, evidence=evidence)
    evidence_json = json.dumps(evidence, sort_keys=True, ensure_ascii=False,
                               separators=(",", ":"))

    def build(other_request_names):
        return build_contact_proposals(**scope, evidence=evidence,
                                       other_request_names=other_request_names)

    return persist_contact_proposals(
        store, profile_id, scope=scope, request_id=request_id,
        evidence_record=evidence_json, build_proposals=build,
        existing_matches=lambda row: row["evidence_json"] == evidence_json)


def list_contact_proposals(store, profile_id, *, company_id=None, job_id=None,
                           request_id=None):
    store.profile(profile_id)
    with store.engine.connect() as connection:
        statement = select(m.contact_proposals).where(
            m.contact_proposals.c.profile_id == profile_id,
        )
        if company_id is not None:
            statement = statement.where(m.contact_proposals.c.company_id == company_id)
        if job_id is not None:
            statement = statement.where(m.contact_proposals.c.job_id == job_id)
        if request_id is not None:
            statement = statement.where(m.contact_proposals.c.request_id == request_id)
        rows = list(connection.execute(statement.order_by(
            m.contact_proposals.c.created_at, m.contact_proposals.c.id)).mappings())
    return {"profile_id": profile_id,
            "proposals": [_proposal_dict(row) for row in rows]}


def read_contact_proposal(store, profile_id, proposal_id):
    store.profile(profile_id)
    with store.engine.connect() as connection:
        row = _proposal_row(connection, profile_id, proposal_id)
    if row is None:
        raise LookupError("Contact proposal is not available in this profile")
    return _proposal_dict(row)


def review_contact_proposal(store, profile_id, proposal_id, *, user_reviewed,
                            reviewed_at, request_id):
    request_id = _request_id(request_id)
    if user_reviewed is not True:
        raise ValueError("CONTACT_PROPOSAL_REVIEW_REQUIRED")
    reviewed_at = _timestamp(reviewed_at)
    store.profile(profile_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id).with_for_update()).one()
        row = _proposal_row(connection, profile_id, proposal_id)
        if row is None:
            raise LookupError("Contact proposal is not available in this profile")
        if row["disposition"] == "USER_REVIEWED":
            result = _proposal_dict(row)
            result["outbound_action"] = "NONE"
            return result
        if datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00")) <= datetime.now(timezone.utc):
            raise ValueError("CONTACT_PROPOSAL_EXPIRED")
        own_name = _proposal_name(row)
        if own_name is not None:
            other_names = [_proposal_name(other) for other in _other_request_rows(
                connection, _row_scope(row), row["request_id"])]
            if len({own_name, *(n for n in other_names if n is not None)}) > 1:
                raise ValueError("CONTACT_PROPOSAL_CONFLICTING_IDENTITIES")
        proposal = json.loads(row["proposal_json"])
        handoff = mark_contact_proposal_reviewed(
            proposal, user_reviewed=user_reviewed, reviewed_at=reviewed_at)
        candidate = handoff["crm_contact_draft"]
        contact_draft = validate_contact_draft(profile_id, candidate)
        links = [validate_link_draft(link) for link in handoff["crm_links"]]
        for link in links:
            if not contact_link_target_is_profile_associated(
                    connection, profile_id, link["entity_type"], link["entity_id"]):
                raise LookupError(
                    "Linked company, job, or application is not available in this profile")

        key = contact_identity_key(
            profile_id, contact_draft["name"], contact_draft["organization"],
            contact_draft["email"])
        existing_contact = connection.execute(select(m.professional_contacts).where(
            m.professional_contacts.c.profile_id == profile_id,
            m.professional_contacts.c.normalized_identity_key == key,
        ).order_by(m.professional_contacts.c.created_at,
                   m.professional_contacts.c.id).limit(1)).mappings().one_or_none()
        timestamp = now()
        contact_request_id = f"proposal-{proposal_id}-contact"
        if existing_contact is None:
            contact_id = identity(
                "professional-contact", profile_id, contact_request_id)
            connection.execute(m.professional_contacts.insert().values(
                id=contact_id,
                profile_id=profile_id,
                **contact_draft,
                revision=1,
                last_write_request_id=contact_request_id,
                created_at=timestamp,
                updated_at=timestamp,
            ))
        else:
            contact_id = existing_contact["id"]

        for index, link in enumerate(links):
            exists = connection.execute(select(m.professional_contact_links.c.id).where(
                m.professional_contact_links.c.profile_id == profile_id,
                m.professional_contact_links.c.contact_id == contact_id,
                m.professional_contact_links.c.entity_type == link["entity_type"],
                m.professional_contact_links.c.entity_id == link["entity_id"],
            ).limit(1)).first()
            if exists:
                continue
            link_request_id = f"proposal-{proposal_id}-link-{index}"
            link_id = identity(
                "professional-contact-link", profile_id, contact_id,
                link["entity_type"], link["entity_id"])
            connection.execute(m.professional_contact_links.insert().values(
                id=link_id,
                profile_id=profile_id,
                contact_id=contact_id,
                entity_type=link["entity_type"],
                entity_id=link["entity_id"],
                label=link["label"],
                request_id=link_request_id,
                created_at=timestamp,
            ))

        proposal["disposition"] = "USER_REVIEWED"
        proposal["crm_handoff"]["status"] = handoff["status"]
        proposal["crm_handoff"]["candidate"] = handoff["candidate"]
        proposal["crm_handoff"]["crm_contact_id"] = contact_id
        proposal["crm_handoff"]["crm_links"] = handoff["crm_links"]
        proposal["crm_handoff"]["crm_write_performed"] = True
        connection.execute(m.contact_proposals.update().where(
            m.contact_proposals.c.profile_id == profile_id,
            m.contact_proposals.c.id == proposal_id,
        ).values(
            disposition="USER_REVIEWED",
            proposal_json=json.dumps(proposal, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")),
            reviewed_at=handoff["candidate"]["reviewed_at"],
            crm_contact_id=contact_id,
            updated_at=timestamp,
        ))
        result = _proposal_dict({
            **dict(row),
            "disposition": "USER_REVIEWED",
            "proposal_json": json.dumps(proposal, sort_keys=True, ensure_ascii=False,
                                        separators=(",", ":")),
            "reviewed_at": handoff["candidate"]["reviewed_at"],
            "crm_contact_id": contact_id,
        })
        result["outbound_action"] = "NONE"
        return result


def _encode(proposal):
    return json.dumps(proposal, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _release_resolved_conflicts(connection, scope, timestamp):
    """Lift CONFLICTING_IDENTITIES once at most one name remains for this scope.

    A released proposal still needs its own explicit user review; any other
    review reason keeps it in REVIEW_REQUIRED.
    """
    rows = list(connection.execute(select(m.contact_proposals).where(
        m.contact_proposals.c.profile_id == scope["profile_id"],
        m.contact_proposals.c.company_id == scope["company_id"],
        m.contact_proposals.c.job_id == scope["job_id"],
    )).mappings())
    if len({_proposal_name(row) for row in rows} - {None}) > 1:
        return
    for row in rows:
        proposal = json.loads(row["proposal_json"])
        if (row["disposition"] != "REVIEW_REQUIRED" or proposal.get("dismissed_at")
                or "CONFLICTING_IDENTITIES" not in proposal["review_reasons"]):
            continue
        proposal["review_reasons"].remove("CONFLICTING_IDENTITIES")
        _set_conflict_uncertainty(proposal, False)
        if not proposal["review_reasons"]:
            proposal["disposition"] = "AWAITING_USER_REVIEW"
            proposal["crm_handoff"] = _unreviewed_handoff(proposal["scope"], proposal)
        connection.execute(m.contact_proposals.update().where(
            m.contact_proposals.c.profile_id == row["profile_id"],
            m.contact_proposals.c.id == row["id"],
        ).values(
            disposition=proposal["disposition"],
            proposal_json=_encode(proposal),
            updated_at=timestamp,
        ))


def dismiss_contact_proposal(store, profile_id, proposal_id, *, user_reviewed,
                             dismissed_at):
    """Record the user's rejection of a proposal and resolve conflicts it caused.

    The evidence and review reasons are retained. A dismissed proposal can no
    longer be reviewed into the CRM and no longer counts as a competing name.
    Expired proposals can be dismissed so they stop blocking newer evidence.
    """
    if user_reviewed is not True:
        raise ValueError("CONTACT_PROPOSAL_REVIEW_REQUIRED")
    dismissed_at = _timestamp(dismissed_at)
    store.profile(profile_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id).with_for_update()).one()
        row = _proposal_row(connection, profile_id, proposal_id)
        if row is None:
            raise LookupError("Contact proposal is not available in this profile")
        if row["disposition"] == "USER_REVIEWED":
            raise ContactProposalConflict(
                "A reviewed proposal is already in the CRM and cannot be dismissed")
        proposal = json.loads(row["proposal_json"])
        if not proposal.get("dismissed_at"):
            timestamp = now()
            proposal["dismissed_at"] = dismissed_at
            proposal["disposition"] = "REVIEW_REQUIRED"
            proposal["crm_handoff"] = None
            connection.execute(m.contact_proposals.update().where(
                m.contact_proposals.c.profile_id == profile_id,
                m.contact_proposals.c.id == proposal_id,
            ).values(
                disposition="REVIEW_REQUIRED",
                proposal_json=_encode(proposal),
                updated_at=timestamp,
            ))
            _release_resolved_conflicts(connection, _row_scope(row), timestamp)
        result = _proposal_dict(_proposal_row(connection, profile_id, proposal_id))
    result["outbound_action"] = "NONE"
    return result
