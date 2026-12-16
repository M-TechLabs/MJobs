"""Pure, user-evidence-only contact proposals for MJ-REF-046.

This module does not fetch sources, resolve identities, persist CRM records, or
send messages. Its input is an explicit, bounded evidence bundle supplied by a
caller; names and role excerpts are copied exactly as supplied.
"""
from __future__ import annotations

from datetime import datetime
from urllib.parse import urlsplit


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


def build_contact_proposals(*, profile_id, company_id, company_purpose, job_id, job_role, evidence):
    """Return scoped proposals and an explicit later-CRM review handoff.

    ``evidence`` contains only caller-provided records with exact attribution,
    source reference, observation time, scope, name, and role excerpt. Missing
    source/time is retained as a review-required item without an eligible
    handoff. Scope mismatches and conflicting exact names cannot be handed off.
    """
    scope = {
        "profile_id": _text(profile_id, "CONTACT_SCOPE_PROFILE_REQUIRED", maximum=128),
        "company_id": _text(company_id, "CONTACT_SCOPE_COMPANY_REQUIRED", maximum=128),
        "company_purpose": _text(company_purpose, "CONTACT_SCOPE_PURPOSE_REQUIRED"),
        "job_id": _text(job_id, "CONTACT_SCOPE_JOB_REQUIRED", maximum=128),
        "job_role": _text(job_role, "CONTACT_SCOPE_ROLE_REQUIRED"),
    }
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

        # Incomplete provenance is reviewable but never promotion-eligible.
        provenance_missing = not item.get("source_reference") or not item.get("observed_at")
        source_reference = observed_at = None
        if not provenance_missing:
            source_reference = _source_reference(item["source_reference"])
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
    conflict = len(names) > 1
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
            "crm_handoff": ({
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
            } if eligible else None),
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
