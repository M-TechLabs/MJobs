"""Local API for profile-scoped professional contact records."""
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError, NoResultFound

from services.tracking.professional_contacts import (
    ContactConflict,
    add_professional_contact_interaction,
    add_professional_contact_link,
    create_professional_contact,
    delete_professional_contact,
    delete_professional_contact_link,
    export_professional_contacts,
    list_professional_contacts,
    read_professional_contact,
    read_professional_contact_receipt,
    review_professional_contact_duplicate,
    update_professional_contact,
)


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ContactDraft(_Input):
    name: str = Field(min_length=1, max_length=200)
    role: str = Field(default="", max_length=200)
    organization: str = Field(default="", max_length=200)
    email: str = Field(default="", max_length=320)
    source_type: Literal["USER_ENTERED", "CITED_SOURCE"] = "USER_ENTERED"
    source_url: str = Field(default="", max_length=2000)
    follow_up_at: str | None = None
    follow_up_state: Literal["NONE", "PLANNED", "DONE"] = "NONE"
    request_id: str = Field(min_length=1, max_length=128)


class ContactUpdate(ContactDraft):
    expected_revision: int = Field(ge=1)


class ContactLinkInput(_Input):
    type: Literal["company", "job", "application"]
    entity_id: str = Field(min_length=1, max_length=128)
    label: str = Field(default="", max_length=200)
    request_id: str = Field(min_length=1, max_length=128)


class ContactInteractionInput(_Input):
    kind: Literal["NOTE", "MEETING", "CALL", "EMAIL", "OTHER"] = "NOTE"
    occurred_at: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=4000)
    request_id: str = Field(min_length=1, max_length=128)


class DuplicateReviewInput(_Input):
    decision: Literal["SAME_PERSON", "DISTINCT"]
    request_id: str = Field(min_length=1, max_length=128)


def _call(operation):
    try:
        return operation()
    except ContactConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except NoResultFound as exc:
        raise HTTPException(status_code=404, detail="Profile or professional contact is not available.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Contact data changed concurrently; reload and retry.") from exc


def create_professional_contacts_router(store) -> APIRouter:
    router = APIRouter(tags=["professional-contacts"])

    @router.get("/profiles/{profile_id}/professional-contacts")
    def list_contacts(profile_id: str):
        return _call(lambda: list_professional_contacts(store, profile_id))

    @router.post("/profiles/{profile_id}/professional-contacts", status_code=201)
    def create_contact(profile_id: str, value: ContactDraft):
        body = value.model_dump()
        request_id = body.pop("request_id")
        return _call(lambda: create_professional_contact(store, profile_id, body, request_id))

    @router.get("/profiles/{profile_id}/professional-contacts/export")
    def export_contacts(profile_id: str):
        return _call(lambda: export_professional_contacts(store, profile_id))

    @router.get("/profiles/{profile_id}/professional-contacts/requests/create/{request_id}")
    def read_create_receipt(profile_id: str, request_id: str):
        return _call(lambda: read_professional_contact_receipt(
            store, profile_id, "create", request_id))

    @router.get("/profiles/{profile_id}/professional-contacts/{contact_id}/requests/note/{request_id}")
    def read_note_receipt(profile_id: str, contact_id: str, request_id: str):
        return _call(lambda: read_professional_contact_receipt(
            store, profile_id, "note", request_id, contact_id))

    @router.get("/profiles/{profile_id}/professional-contacts/{contact_id}")
    def read_contact(profile_id: str, contact_id: str):
        return _call(lambda: read_professional_contact(store, profile_id, contact_id))

    @router.put("/profiles/{profile_id}/professional-contacts/{contact_id}")
    def update_contact(profile_id: str, contact_id: str, value: ContactUpdate):
        body = value.model_dump()
        expected_revision = body.pop("expected_revision")
        request_id = body.pop("request_id")
        return _call(lambda: update_professional_contact(
            store, profile_id, contact_id, expected_revision, body, request_id))

    @router.delete("/profiles/{profile_id}/professional-contacts/{contact_id}")
    def delete_contact(profile_id: str, contact_id: str):
        _call(lambda: delete_professional_contact(store, profile_id, contact_id))
        return {"deleted": True, "contact_id": contact_id}

    @router.post("/profiles/{profile_id}/professional-contacts/{contact_id}/links")
    def add_link(profile_id: str, contact_id: str, value: ContactLinkInput):
        body = value.model_dump()
        request_id = body.pop("request_id")
        return _call(lambda: add_professional_contact_link(store, profile_id, contact_id, body, request_id))

    @router.delete("/profiles/{profile_id}/professional-contacts/{contact_id}/links/{link_id}")
    def delete_link(profile_id: str, contact_id: str, link_id: str):
        _call(lambda: delete_professional_contact_link(store, profile_id, contact_id, link_id))
        return {"deleted": True, "link_id": link_id}

    @router.post("/profiles/{profile_id}/professional-contacts/{contact_id}/interactions")
    def add_interaction(profile_id: str, contact_id: str, value: ContactInteractionInput):
        body = value.model_dump()
        request_id = body.pop("request_id")
        return _call(lambda: add_professional_contact_interaction(
            store, profile_id, contact_id, body, request_id))

    @router.put("/profiles/{profile_id}/professional-contacts/{contact_id}/duplicates/{duplicate_id}")
    def review_duplicate(profile_id: str, contact_id: str, duplicate_id: str,
                         value: DuplicateReviewInput):
        return _call(lambda: review_professional_contact_duplicate(
            store, profile_id, contact_id, duplicate_id, value.decision, value.request_id))

    return router
