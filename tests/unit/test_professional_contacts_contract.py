"""Non-database contract checks for profile-scoped professional contacts."""
import ast
import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import ForeignKeyConstraint

from fastapi import HTTPException

from apps.api.professional_contacts import (
    ContactDraft,
    ContactInteractionInput,
    _call,
    create_professional_contacts_router,
)
from packages.persistence import models as m
from services.tracking.professional_contacts import (
    contact_identity_key,
    validate_contact_draft,
    validate_interaction_draft,
    validate_link_draft,
    ContactConflict,
)


ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "migrations/versions/20261214pc01_professional_contacts.py"


def test_contact_identity_key_is_profile_scoped_by_the_calling_contract_and_does_not_collapse_records():
    first = contact_identity_key("profile-A", " Morgan Example ", "Example Works", " Morgan@Example.Test ")
    assert first == contact_identity_key("profile-A", "Morgan Example", "Other Works", "morgan@example.test")
    assert first != contact_identity_key("profile-B", "Morgan Example", "Example Works", "morgan@example.test")
    assert contact_identity_key("profile-A", "Morgan Example", "Example Works", "") == contact_identity_key(
        "profile-A", "  MORGAN   EXAMPLE ", "Example Works", "")
    assert contact_identity_key("profile-A", "Morgan Example", "Example Works", "") != contact_identity_key(
        "profile-A", "Morgan Example", "Other Works", "")


def test_contact_validation_rejects_missing_identity_and_insecure_or_credentialed_source_urls():
    with pytest.raises(ValueError, match="name is required"):
        validate_contact_draft("profile-A", {"name": "  "})
    with pytest.raises(ValueError, match="requires an HTTPS or HTTP"):
        validate_contact_draft("profile-A", {"name": "Morgan", "source_type": "CITED_SOURCE"})
    for source_url in ("javascript:alert(1)", "https://user:secret@example.test/profile", "//example.test/profile"):
        with pytest.raises(ValueError, match="HTTP or HTTPS"):
            validate_contact_draft("profile-A", {"name": "Morgan", "source_type": "CITED_SOURCE", "source_url": source_url})


def test_contact_follow_up_and_interaction_inputs_are_bounded_and_timezone_aware():
    with pytest.raises(ValueError, match="requires a time"):
        validate_contact_draft("profile-A", {"name": "Morgan", "follow_up_state": "PLANNED"})
    with pytest.raises(ValueError, match="include a timezone"):
        validate_contact_draft("profile-A", {"name": "Morgan", "follow_up_at": "2026-12-14T09:00", "follow_up_state": "PLANNED"})
    with pytest.raises(ValueError, match="ISO formatted"):
        validate_interaction_draft({"kind": "NOTE", "occurred_at": "tomorrow", "text": "Call"})
    with pytest.raises(ValueError, match="printable"):
        validate_interaction_draft({"kind": "NOTE", "occurred_at": "2026-12-14T09:00:00Z", "text": "private\nline"})


def test_links_are_limited_to_profile_record_kinds_and_nonempty_ids():
    assert validate_link_draft({"type": "application", "entity_id": "app-1", "label": "Referral"}) == {
        "entity_type": "application", "entity_id": "app-1", "label": "Referral",
    }
    with pytest.raises(ValueError, match="only companies, jobs, or applications"):
        validate_link_draft({"type": "external_url", "entity_id": "https://example.test"})
    with pytest.raises(ValueError, match="record ID is invalid"):
        validate_link_draft({"type": "company", "entity_id": " company-1"})


def test_api_contract_is_strict_and_no_contact_input_can_request_outreach():
    valid = ContactDraft.model_validate({"name": "Synthetic Person", "request_id": "synthetic-1"})
    assert valid.name == "Synthetic Person"
    with pytest.raises(ValueError):
        ContactDraft.model_validate({"name": "Synthetic Person", "request_id": "synthetic-1", "send_outreach": True})
    with pytest.raises(ValueError):
        ContactInteractionInput.model_validate({"kind": "SUBMIT_EMAIL", "occurred_at": "2026-12-14T00:00Z",
                                                 "text": "Synthetic only", "request_id": "synthetic-2"})


def test_api_maps_validation_conflict_and_missing_record_failures_without_touching_storage():
    with pytest.raises(HTTPException) as invalid:
        _call(lambda: (_ for _ in ()).throw(ValueError("invalid synthetic input")))
    assert invalid.value.status_code == 422
    with pytest.raises(HTTPException) as conflict:
        _call(lambda: (_ for _ in ()).throw(ContactConflict("stale synthetic revision")))
    assert conflict.value.status_code == 409
    with pytest.raises(HTTPException) as missing:
        _call(lambda: (_ for _ in ()).throw(LookupError("synthetic profile miss")))
    assert missing.value.status_code == 404


def test_router_exposes_only_local_contact_data_operations():
    paths = {route.path for route in create_professional_contacts_router(object()).routes}
    assert paths == {
        "/profiles/{profile_id}/professional-contacts",
        "/profiles/{profile_id}/professional-contacts/export",
        "/profiles/{profile_id}/professional-contacts/requests/create/{request_id}",
        "/profiles/{profile_id}/professional-contacts/{contact_id}",
        "/profiles/{profile_id}/professional-contacts/{contact_id}/requests/note/{request_id}",
        "/profiles/{profile_id}/professional-contacts/{contact_id}/links",
        "/profiles/{profile_id}/professional-contacts/{contact_id}/links/{link_id}",
        "/profiles/{profile_id}/professional-contacts/{contact_id}/interactions",
        "/profiles/{profile_id}/professional-contacts/{contact_id}/duplicates/{duplicate_id}",
    }
    assert not any("outreach" in path or "send" in path or "submit" in path for path in paths)


def test_persistence_models_are_three_profile_scoped_tables_with_hard_delete_relationships():
    assert (m.professional_contacts.name, m.professional_contact_links.name,
            m.professional_contact_interactions.name) == (
        "professional_contacts", "professional_contact_links", "professional_contact_interactions")
    assert not any(constraint.name == "uq_professional_contacts_profile_identity"
                   for constraint in m.professional_contacts.constraints)
    assert "ix_professional_contacts_profile_identity" in {index.name for index in m.professional_contacts.indexes}
    for table in (m.professional_contact_links, m.professional_contact_interactions):
        contact_fks = [constraint for constraint in table.constraints
                       if isinstance(constraint, ForeignKeyConstraint)
                       and "professional_contacts.id" in {element.target_fullname for element in constraint.elements}]
        assert contact_fks and all(fk.ondelete == "CASCADE" for fk in contact_fks)


def test_migration_is_chained_from_confirmed_head_and_downgrade_guards_data_loss_without_running_it():
    spec = importlib.util.spec_from_file_location("professional_contacts_migration", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "20261214pc01"
    assert module.down_revision == "20261213sc02"
    tree = ast.parse(MIGRATION_PATH.read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    downgrade_source = ast.get_source_segment(MIGRATION_PATH.read_text(encoding="utf-8"), functions["downgrade"])
    assert "Refusing to discard professional contact identity or linked history" in downgrade_source
    assert downgrade_source.index("connection.execute") < downgrade_source.index("op.drop_table")
    # Importing and inspecting the migration is static only; never call upgrade or downgrade here.
