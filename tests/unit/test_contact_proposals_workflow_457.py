import ast
import importlib.util
from pathlib import Path

import pytest
from fastapi import HTTPException

from apps.api.contact_proposals import (
    ContactProposalCreate,
    ContactProposalReview,
    _call,
    create_contact_proposals_router,
)
from packages.persistence import models as m


ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "migrations/versions/20261218cp01_contact_proposals.py"


def test_contact_proposal_api_is_profile_scoped_and_accepts_only_review_fields():
    evidence = {
        "profile_id": "profile-synthetic",
        "company_id": "company-synthetic",
        "company_purpose": "Synthetic company",
        "job_id": "job-synthetic",
        "job_role": "Reliability Engineer",
        "source_reference": "https://careers.example.test/role",
        "observed_at": "2026-12-14T15:00:00Z",
        "attributed_name": "Riley Example",
        "role_excerpt": "Hiring manager for reliability.",
    }
    value = ContactProposalCreate.model_validate({
        "company_id": "company-synthetic",
        "company_purpose": "Synthetic company",
        "job_id": "job-synthetic",
        "job_role": "Reliability Engineer",
        "evidence": [evidence],
        "request_id": "synthetic-create",
    })
    assert value.request_id == "synthetic-create"
    with pytest.raises(ValueError):
        ContactProposalCreate.model_validate({
            **value.model_dump(),
            "send_outreach": True,
        })
    review = ContactProposalReview.model_validate({
        "user_reviewed": True,
        "reviewed_at": "2026-12-14T15:05:00Z",
        "request_id": "synthetic-review",
    })
    assert review.user_reviewed is True


def test_contact_proposal_api_paths_do_not_expose_outbound_operations():
    paths = {route.path for route in create_contact_proposals_router(object()).routes}
    assert paths == {
        "/profiles/{profile_id}/contact-proposals",
        "/profiles/{profile_id}/contact-proposals/{proposal_id}",
        "/profiles/{profile_id}/contact-proposals/{proposal_id}/review",
    }
    assert not any("send" in path or "outreach" in path or "submit" in path for path in paths)


def test_contact_proposal_api_maps_validation_and_missing_profile_failures():
    with pytest.raises(HTTPException) as invalid:
        _call(lambda: (_ for _ in ()).throw(ValueError("invalid synthetic evidence")))
    assert invalid.value.status_code == 422
    with pytest.raises(HTTPException) as missing:
        _call(lambda: (_ for _ in ()).throw(LookupError("synthetic proposal miss")))
    assert missing.value.status_code == 404


def test_contact_proposal_persistence_and_migration_contract():
    table = m.contact_proposals
    assert table.name == "contact_proposals"
    assert "ix_contact_proposals_profile_scope" in {index.name for index in table.indexes}
    spec = importlib.util.spec_from_file_location("contact_proposals_migration", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "20261218cp01"
    assert module.down_revision == "20261216fs01"
    tree = ast.parse(MIGRATION_PATH.read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    downgrade_source = ast.get_source_segment(
        MIGRATION_PATH.read_text(encoding="utf-8"), functions["downgrade"])
    assert "Refusing to discard contact proposal evidence or review history" in downgrade_source
