"""Profile-scoped professional contacts and private interaction history."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import re
import unicodedata
from urllib.parse import urlsplit

from sqlalchemy import delete, select, update

from packages.persistence import models as m
from packages.persistence.store import identity, now


SOURCE_TYPES = {"USER_ENTERED", "CITED_SOURCE"}
FOLLOW_UP_STATES = {"NONE", "PLANNED", "DONE"}
LINK_TYPES = {"company", "job", "application"}
INTERACTION_KINDS = {"NOTE", "MEETING", "CALL", "EMAIL", "OTHER"}
DUPLICATE_DECISIONS = {"SAME_PERSON", "DISTINCT"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class ContactConflict(ValueError):
    """A revision or idempotency key conflicts with the saved contact."""


def normalize_contact_value(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def contact_identity_key(profile_id: str, name: str, organization: str, email: str) -> str:
    if email.strip():
        identity_value = f"email:{normalize_contact_value(email)}"
    else:
        identity_value = f"name-org:{normalize_contact_value(name)}\x1f{normalize_contact_value(organization)}"
    return hashlib.sha256(f"{profile_id}\x00{identity_value}".encode("utf-8")).hexdigest()


def _request_id(value: str) -> str:
    if (not isinstance(value, str) or not value or len(value) > 128
            or value != value.strip() or _CONTROL.search(value)):
        raise ValueError("Request identifier must contain 1 to 128 unpadded printable characters")
    return value


def _validate_url(value: str, source_type: str) -> str | None:
    if not value:
        if source_type == "CITED_SOURCE":
            raise ValueError("A cited identity source requires an HTTPS or HTTP source URL")
        return None
    if len(value) > 2000 or _CONTROL.search(value):
        raise ValueError("Contact source URL is invalid")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        parsed.port
    except ValueError as exc:
        raise ValueError("Contact source URL must be a valid HTTP or HTTPS URL") from exc
    if (parsed.scheme.casefold() not in {"http", "https"} or not hostname
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("Contact source URL must be an HTTP or HTTPS URL without credentials")
    return value


def validate_contact_draft(profile_id: str, value: dict) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Contact details must be an object")
    draft = {}
    for key, maximum in (("name", 200), ("role", 200), ("organization", 200), ("email", 320)):
        raw = value.get(key, "")
        if not isinstance(raw, str) or len(raw) > maximum or _CONTROL.search(raw):
            raise ValueError(f"Contact {key} is invalid")
        draft[key] = raw.strip()
    if not draft["name"]:
        raise ValueError("Contact name is required")
    if draft["email"] and ("@" not in draft["email"] or draft["email"].startswith("@")
                           or draft["email"].endswith("@")):
        raise ValueError("Contact email must contain a local part and domain")
    source_type = value.get("source_type", "USER_ENTERED")
    if not isinstance(source_type, str) or source_type not in SOURCE_TYPES:
        raise ValueError("Unsupported contact identity source type")
    draft["source_type"] = source_type
    draft["source_url"] = _validate_url(value.get("source_url", ""), source_type)
    follow_up_at = value.get("follow_up_at")
    if follow_up_at is not None:
        if not isinstance(follow_up_at, str):
            raise ValueError("Follow-up time must be an ISO timestamp or null")
        try:
            parsed = datetime.fromisoformat(follow_up_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("Follow-up time must be an ISO timestamp or null") from exc
        if parsed.tzinfo is None:
            raise ValueError("Follow-up time must include a timezone")
        follow_up_at = parsed.astimezone(timezone.utc).isoformat()
    follow_up_state = value.get("follow_up_state", "NONE")
    if not isinstance(follow_up_state, str) or follow_up_state not in FOLLOW_UP_STATES:
        raise ValueError("Unsupported follow-up state")
    if follow_up_state == "PLANNED" and follow_up_at is None:
        raise ValueError("A planned follow-up requires a time")
    draft["follow_up_at"] = follow_up_at
    draft["follow_up_state"] = follow_up_state
    draft["normalized_identity_key"] = contact_identity_key(
        profile_id, draft["name"], draft["organization"], draft["email"])
    return draft


def validate_link_draft(value: dict) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Contact link must be an object")
    entity_type = value.get("type")
    entity_id = value.get("entity_id")
    label = value.get("label", "")
    if not isinstance(entity_type, str) or entity_type not in LINK_TYPES:
        raise ValueError("Contact links may target only companies, jobs, or applications")
    if not isinstance(entity_id, str) or not entity_id or len(entity_id) > 128 or entity_id != entity_id.strip() or _CONTROL.search(entity_id):
        raise ValueError("Linked record ID is invalid")
    if not isinstance(label, str) or len(label) > 200 or _CONTROL.search(label):
        raise ValueError("Contact link label is invalid")
    return {"entity_type": entity_type, "entity_id": entity_id, "label": label.strip()}


def validate_interaction_draft(value: dict) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Contact interaction must be an object")
    kind = value.get("kind", "NOTE")
    occurred_at = value.get("occurred_at")
    text = value.get("text")
    if not isinstance(kind, str) or kind not in INTERACTION_KINDS:
        raise ValueError("Unsupported contact interaction type")
    if not isinstance(text, str) or not text.strip() or len(text) > 4000 or _CONTROL.search(text):
        raise ValueError("Contact interaction text must contain 1 to 4000 printable characters")
    if not isinstance(occurred_at, str):
        raise ValueError("Contact interaction time is required")
    try:
        parsed = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Contact interaction time must be ISO formatted") from exc
    if parsed.tzinfo is None:
        raise ValueError("Contact interaction time must include a timezone")
    return {"kind": kind, "occurred_at": parsed.astimezone(timezone.utc).isoformat(),
            "text": text.strip()}


def _contact_row(connection, profile_id: str, contact_id: str):
    return connection.execute(select(m.professional_contacts).where(
        m.professional_contacts.c.profile_id == profile_id,
        m.professional_contacts.c.id == contact_id,
    )).mappings().one_or_none()


def _ensure_profile(connection, profile_id: str) -> None:
    connection.execute(select(m.profiles.c.id).where(
        m.profiles.c.id == profile_id).with_for_update()).one()


def _contact_dict(row, links, interactions, duplicate_candidates, duplicate_review):
    return {
        "id": row["id"], "profile_id": row["profile_id"], "name": row["name"],
        "role": row["role"], "organization": row["organization"], "email": row["email"],
        "source_type": row["source_type"], "source_url": row["source_url"] or "",
        "revision": row["revision"], "follow_up_at": row["follow_up_at"],
        "follow_up_state": row["follow_up_state"], "created_at": row["created_at"],
        "updated_at": row["updated_at"], "duplicate_review": duplicate_review,
        "duplicate_candidates": duplicate_candidates, "links": links, "interactions": interactions,
    }


def list_professional_contacts(store, profile_id: str) -> dict:
    store.profile(profile_id)
    with store.engine.connect() as connection:
        contact_rows = list(connection.execute(select(m.professional_contacts).where(
            m.professional_contacts.c.profile_id == profile_id,
        ).order_by(m.professional_contacts.c.created_at, m.professional_contacts.c.id)).mappings())
        if not contact_rows:
            return {"profile_id": profile_id, "contacts": []}
        contact_ids = [row["id"] for row in contact_rows]
        keys = {row["normalized_identity_key"] for row in contact_rows}
        link_rows = list(connection.execute(select(m.professional_contact_links).where(
            m.professional_contact_links.c.profile_id == profile_id,
            m.professional_contact_links.c.contact_id.in_(contact_ids),
        ).order_by(m.professional_contact_links.c.created_at, m.professional_contact_links.c.id)).mappings())
        interaction_rows = list(connection.execute(select(m.professional_contact_interactions).where(
            m.professional_contact_interactions.c.profile_id == profile_id,
            m.professional_contact_interactions.c.contact_id.in_(contact_ids),
        ).order_by(m.professional_contact_interactions.c.occurred_at,
                   m.professional_contact_interactions.c.created_at,
                   m.professional_contact_interactions.c.id)).mappings())
        same_identity_rows = list(connection.execute(select(m.professional_contacts).where(
            m.professional_contacts.c.profile_id == profile_id,
            m.professional_contacts.c.normalized_identity_key.in_(keys),
        )).mappings())
        decisions = {(row["contact_id"], row["related_contact_id"], row["duplicate_identity_key"]): row["duplicate_decision"]
                     for row in interaction_rows if row["kind"] == "DUPLICATE_REVIEW"}
        contacts = []
        for row in contact_rows:
            links = [{"id": link["id"], "type": link["entity_type"],
                      "entity_id": link["entity_id"], "label": link["label"]}
                     for link in link_rows if link["contact_id"] == row["id"]]
            interactions = [{"id": item["id"], "kind": item["kind"],
                             "occurred_at": item["occurred_at"], "text": item["text"],
                             "related_contact_id": item["related_contact_id"],
                             "duplicate_decision": item["duplicate_decision"]}
                            for item in interaction_rows if item["contact_id"] == row["id"]]
            duplicate_candidates = []
            reviewed = False
            for candidate in same_identity_rows:
                if candidate["id"] == row["id"]:
                    continue
                decision = (decisions.get((row["id"], candidate["id"], row["normalized_identity_key"]))
                            or decisions.get((candidate["id"], row["id"], row["normalized_identity_key"])))
                if decision:
                    reviewed = True
                else:
                    duplicate_candidates.append({"id": candidate["id"], "name": candidate["name"]})
            duplicate_review = ("POSSIBLE_DUPLICATE" if duplicate_candidates
                                else "REVIEWED" if reviewed else "NONE")
            contacts.append(_contact_dict(row, links, interactions,
                                          duplicate_candidates, duplicate_review))
    return {"profile_id": profile_id, "contacts": contacts}


def read_professional_contact(store, profile_id: str, contact_id: str) -> dict:
    result = list_professional_contacts(store, profile_id)
    for contact in result["contacts"]:
        if contact["id"] == contact_id:
            return contact
    raise LookupError("Professional contact is not available in this profile")


def create_professional_contact(store, profile_id: str, value: dict, request_id: str) -> dict:
    draft = validate_contact_draft(profile_id, value)
    request_id = _request_id(request_id)
    contact_id = identity("professional-contact", profile_id, request_id)
    timestamp = now()
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        _ensure_profile(connection, profile_id)
        existing = _contact_row(connection, profile_id, contact_id)
        if existing is not None:
            if (existing["last_write_request_id"] != request_id
                    or any(existing[key] != draft[key] for key in draft)):
                raise ContactConflict("Contact create request ID was reused for different content")
        else:
            connection.execute(m.professional_contacts.insert().values(
                id=contact_id, profile_id=profile_id, **draft, revision=1,
                last_write_request_id=request_id, created_at=timestamp, updated_at=timestamp,
            ))
    return read_professional_contact(store, profile_id, contact_id)


def read_professional_contact_receipt(store, profile_id: str, operation: str,
                                      request_id: str, contact_id: str | None = None) -> dict:
    """Return an opaque committed receipt only while its exact durable row exists."""
    request_id = _request_id(request_id)
    if operation not in {"create", "note"}:
        raise ValueError("Unsupported professional contact receipt operation")
    if operation == "create":
        expected_contact_id = identity("professional-contact", profile_id, request_id)
        if contact_id is not None and contact_id != expected_contact_id:
            raise LookupError("Professional contact receipt is not available")
        with store.engine.connect() as connection:
            row = _contact_row(connection, profile_id, expected_contact_id)
        if row is None:
            raise LookupError("Professional contact receipt is not available")
        resolved_contact_id = expected_contact_id
    else:
        if not isinstance(contact_id, str) or not contact_id:
            raise ValueError("A contact ID is required for a note receipt")
        expected_interaction_id = identity(
            "professional-contact-interaction", profile_id, contact_id, request_id)
        with store.engine.connect() as connection:
            row = connection.execute(select(m.professional_contact_interactions).where(
                m.professional_contact_interactions.c.profile_id == profile_id,
                m.professional_contact_interactions.c.contact_id == contact_id,
                m.professional_contact_interactions.c.id == expected_interaction_id,
                m.professional_contact_interactions.c.request_id == request_id,
                m.professional_contact_interactions.c.kind == "NOTE",
            )).mappings().one_or_none()
            contact = _contact_row(connection, profile_id, contact_id)
        if row is None or contact is None:
            raise LookupError("Professional contact receipt is not available")
        resolved_contact_id = contact_id
        resolved_interaction_id = row["id"]
    receipt = {"status": "committed", "operation": operation,
               "profile_id": profile_id, "request_id": request_id,
               "contact_id": resolved_contact_id}
    if operation == "note":
        receipt["interaction_id"] = resolved_interaction_id
    return receipt


def update_professional_contact(store, profile_id: str, contact_id: str, expected_revision: int,
                                value: dict, request_id: str) -> dict:
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError("Expected contact revision must be a positive integer")
    draft = validate_contact_draft(profile_id, value)
    request_id = _request_id(request_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        _ensure_profile(connection, profile_id)
        existing = _contact_row(connection, profile_id, contact_id)
        if existing is None:
            raise LookupError("Professional contact is not available in this profile")
        if existing["last_write_request_id"] == request_id:
            if any(existing[key] != draft[key] for key in draft):
                raise ContactConflict("Contact update request ID was reused for different content")
        elif existing["revision"] != expected_revision:
            raise ContactConflict("Professional contact changed; reload before editing")
        else:
            result = connection.execute(update(m.professional_contacts).where(
                m.professional_contacts.c.profile_id == profile_id,
                m.professional_contacts.c.id == contact_id,
                m.professional_contacts.c.revision == expected_revision,
            ).values(**draft, revision=expected_revision + 1,
                     last_write_request_id=request_id, updated_at=now()))
            if result.rowcount != 1:
                raise ContactConflict("Professional contact changed; reload before editing")
    return read_professional_contact(store, profile_id, contact_id)


def delete_professional_contact(store, profile_id: str, contact_id: str) -> None:
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        _ensure_profile(connection, profile_id)
        result = connection.execute(delete(m.professional_contacts).where(
            m.professional_contacts.c.profile_id == profile_id,
            m.professional_contacts.c.id == contact_id,
        ))
        if result.rowcount != 1:
            raise LookupError("Professional contact is not available in this profile")


def contact_link_target_is_profile_associated(
    connection, profile_id: str, entity_type: str, entity_id: str,
) -> bool:
    if entity_type == "application":
        return connection.execute(select(m.applications.c.id).where(
            m.applications.c.id == entity_id, m.applications.c.profile_id == profile_id,
        ).limit(1)).first() is not None
    if entity_type == "job":
        # A polymorphic link has no job FK. Hold the equivalent key-share
        # lock through the insert so a canonical merge must see the link.
        target = connection.execute(select(m.jobs.c.id).where(
            m.jobs.c.id == entity_id,
        ).with_for_update(read=True, key_share=True)).first()
        if target is None:
            return False
        return (connection.execute(select(m.matches.c.job_id).where(
            m.matches.c.profile_id == profile_id, m.matches.c.job_id == entity_id,
        ).limit(1)).first() is not None
            or connection.execute(select(m.applications.c.id).where(
                m.applications.c.profile_id == profile_id, m.applications.c.job_id == entity_id,
            ).limit(1)).first() is not None)
    company_exists = connection.execute(select(m.companies.c.id).where(
        m.companies.c.id == entity_id,
    ).limit(1)).first() is not None
    if not company_exists:
        return False
    company_associated = connection.execute(select(m.audit.c.id).where(
        m.audit.c.entity_id == profile_id,
        m.audit.c.action.in_(("COMPANY_DISCOVERED", "COMPANY_SOURCE_ENROLLED", "COMPANY_SAVED_STATE")),
        m.audit.c.payload["company_id"].as_string() == entity_id,
    ).limit(1)).first() is not None
    return (company_associated or connection.execute(
        select(m.applications.c.id).join(m.jobs, m.jobs.c.id == m.applications.c.job_id).where(
            m.applications.c.profile_id == profile_id,
            m.jobs.c.company_id == entity_id,
        ).limit(1)).first() is not None
        or connection.execute(
            select(m.matches.c.job_id).join(m.jobs, m.jobs.c.id == m.matches.c.job_id).where(
                m.matches.c.profile_id == profile_id,
                m.jobs.c.company_id == entity_id,
            ).limit(1)).first() is not None)


def add_professional_contact_link(store, profile_id: str, contact_id: str,
                                 value: dict, request_id: str) -> dict:
    link = validate_link_draft(value)
    request_id = _request_id(request_id)
    link_id = identity("professional-contact-link", profile_id, contact_id,
                       link["entity_type"], link["entity_id"])
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        _ensure_profile(connection, profile_id)
        if _contact_row(connection, profile_id, contact_id) is None:
            raise LookupError("Professional contact is not available in this profile")
        if link["entity_type"] == "job":
            connection.execute(select(m.profiles.c.id).where(
                m.profiles.c.id == profile_id,
            ).with_for_update(read=True, key_share=True)).one()
        if not contact_link_target_is_profile_associated(
                connection, profile_id, link["entity_type"], link["entity_id"]):
            raise LookupError("Linked company, job, or application is not available in this profile")
        existing_request = connection.execute(select(m.professional_contact_links).where(
            m.professional_contact_links.c.profile_id == profile_id,
            m.professional_contact_links.c.request_id == request_id,
        )).mappings().one_or_none()
        if existing_request is not None:
            if any(existing_request[key] != value for key, value in {
                    "contact_id": contact_id, **link}.items()):
                raise ContactConflict("Contact link request ID was reused for different content")
        else:
            existing = connection.execute(select(m.professional_contact_links).where(
                m.professional_contact_links.c.id == link_id,
                m.professional_contact_links.c.profile_id == profile_id,
            )).mappings().one_or_none()
            if existing is None:
                connection.execute(m.professional_contact_links.insert().values(
                    id=link_id, profile_id=profile_id, contact_id=contact_id,
                    **link, request_id=request_id, created_at=now()))
            elif existing["label"] != link["label"]:
                raise ContactConflict("The existing contact link has a different label")
    return read_professional_contact(store, profile_id, contact_id)


def delete_professional_contact_link(store, profile_id: str, contact_id: str,
                                     link_id: str) -> None:
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        _ensure_profile(connection, profile_id)
        if _contact_row(connection, profile_id, contact_id) is None:
            raise LookupError("Professional contact is not available in this profile")
        result = connection.execute(delete(m.professional_contact_links).where(
            m.professional_contact_links.c.profile_id == profile_id,
            m.professional_contact_links.c.contact_id == contact_id,
            m.professional_contact_links.c.id == link_id,
        ))
        if result.rowcount != 1:
            raise LookupError("Professional contact link is not available in this profile")


def _append_interaction(connection, profile_id: str, contact_id: str,
                        kind: str, occurred_at: str, text: str, request_id: str,
                        related_contact_id: str | None = None,
                        duplicate_decision: str | None = None,
                        duplicate_identity_key: str | None = None) -> None:
    interaction_id = identity("professional-contact-interaction", profile_id, contact_id, request_id)
    values = {"id": interaction_id, "profile_id": profile_id, "contact_id": contact_id,
              "kind": kind, "occurred_at": occurred_at, "text": text,
              "request_id": request_id, "related_contact_id": related_contact_id,
              "duplicate_decision": duplicate_decision,
              "duplicate_identity_key": duplicate_identity_key, "created_at": now()}
    existing = connection.execute(select(m.professional_contact_interactions).where(
        m.professional_contact_interactions.c.id == interaction_id,
    )).mappings().one_or_none()
    if existing is not None:
        if any(existing[key] != value for key, value in values.items() if key != "created_at"):
            raise ContactConflict("Interaction request ID was reused for different content")
        return
    connection.execute(m.professional_contact_interactions.insert().values(**values))


def add_professional_contact_interaction(store, profile_id: str, contact_id: str,
                                         value: dict, request_id: str) -> dict:
    interaction = validate_interaction_draft(value)
    request_id = _request_id(request_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        _ensure_profile(connection, profile_id)
        if _contact_row(connection, profile_id, contact_id) is None:
            raise LookupError("Professional contact is not available in this profile")
        _append_interaction(connection, profile_id, contact_id, **interaction, request_id=request_id)
    return read_professional_contact(store, profile_id, contact_id)


def review_professional_contact_duplicate(store, profile_id: str, contact_id: str,
                                          duplicate_id: str, decision: str,
                                          request_id: str) -> dict:
    if not isinstance(decision, str) or decision not in DUPLICATE_DECISIONS:
        raise ValueError("Duplicate decision must be SAME_PERSON or DISTINCT")
    request_id = _request_id(request_id)
    if contact_id == duplicate_id:
        raise ValueError("A contact cannot be reviewed as its own duplicate")
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        _ensure_profile(connection, profile_id)
        contact = _contact_row(connection, profile_id, contact_id)
        duplicate = _contact_row(connection, profile_id, duplicate_id)
        if contact is None or duplicate is None:
            raise LookupError("Both contacts must belong to this profile")
        if contact["normalized_identity_key"] != duplicate["normalized_identity_key"]:
            raise ContactConflict("The contacts no longer share the identity that triggered duplicate review")
        _append_interaction(connection, profile_id, contact_id, "DUPLICATE_REVIEW", now(),
                            f"Reviewed possible duplicate as {decision}", request_id,
                            related_contact_id=duplicate_id, duplicate_decision=decision,
                            duplicate_identity_key=contact["normalized_identity_key"])
    return read_professional_contact(store, profile_id, contact_id)


def export_professional_contacts(store, profile_id: str) -> dict:
    result = list_professional_contacts(store, profile_id)
    return {"version": 1, "profile_id": profile_id, "exported_at": now(),
            "contacts": result["contacts"]}
