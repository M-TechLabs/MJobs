"""The queued worker must read valid legal inputs even at the same version."""
import pytest
from sqlalchemy import create_engine

from packages.persistence import models as m
from packages.persistence.store import identity
from services.applications.run_requests import _legal_profile_changed


@pytest.mark.parametrize("contact", [
    None,
    [],
    {"preferences": None},
    {"preferences": {"criminal_history_attestation": []}},
    {"preferences": {"sponsorship_needs": "MAYBE"}},
])
def test_same_version_unreadable_legal_inputs_are_refused(contact):
    engine = create_engine("sqlite://")
    m.profiles.create(engine)
    m.profile_versions.create(engine)
    with engine.begin() as connection:
        connection.execute(m.profiles.insert().values(
            id="synthetic", name="Synthetic", email="synthetic@example.invalid", version="v1"))
        if contact is not None:
            connection.execute(m.profile_versions.insert().values(
                id=identity("synthetic", "v1"), profile_id="synthetic",
                version="v1", contact=contact, answers=[]))
        assert _legal_profile_changed(connection, {"profile_id": "synthetic", "profile_version": "v1"})
    engine.dispose()


@pytest.mark.parametrize("contact", [{}, {"preferences": {"sponsorship_needs": "NOT_REQUIRED"}}])
def test_same_version_valid_or_legacy_inputs_remain_usable(contact):
    engine = create_engine("sqlite://")
    m.profiles.create(engine)
    m.profile_versions.create(engine)
    with engine.begin() as connection:
        connection.execute(m.profiles.insert().values(
            id="synthetic", name="Synthetic", email="synthetic@example.invalid", version="v1"))
        connection.execute(m.profile_versions.insert().values(
            id=identity("synthetic", "v1"), profile_id="synthetic",
            version="v1", contact=contact, answers=[]))
        assert not _legal_profile_changed(connection, {"profile_id": "synthetic", "profile_version": "v1"})
    engine.dispose()
