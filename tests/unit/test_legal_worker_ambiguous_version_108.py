"""Ambiguous legal profile versions must be refused, never selected."""
import pytest
from sqlalchemy import create_engine

from packages.persistence import models as m
from services.applications import run_requests
from services.applications.attempt_history import AttemptConflict


@pytest.mark.parametrize("duplicate_version", ["pinned", "current"])
@pytest.mark.parametrize("same_values", [True, False])
def test_duplicate_profile_version_is_refused(duplicate_version, same_values, monkeypatch):
    engine = create_engine("sqlite://")
    m.profiles.create(engine)
    m.profile_versions.create(engine)
    try:
        with engine.begin() as connection:
            connection.execute(m.profiles.insert().values(
                id="synthetic", name="Synthetic", email="synthetic@example.invalid", version="current"))
            for version in ("pinned", "current"):
                connection.execute(m.profile_versions.insert().values(
                    id=version, profile_id="synthetic", version=version,
                    contact={"preferences": {"work_authorization": "synthetic declaration"}}, answers=[]))
            connection.execute(m.profile_versions.insert().values(
                id="duplicate", profile_id="synthetic", version=duplicate_version,
                contact={"preferences": {"work_authorization": (
                    "synthetic declaration" if same_values else "different synthetic declaration")}}, answers=[]))
            application = {"id": "synthetic-application", "profile_id": "synthetic", "profile_version": "pinned"}
            monkeypatch.setattr(run_requests, "automation_mode_blocker", lambda *args, **kwargs: None)
            with pytest.raises(AttemptConflict) as failure:
                run_requests._validate_inputs(connection, {"params": {}}, application)
            assert failure.value.code == "APPLICATION_RUN_INPUT_CHANGED"
    finally:
        engine.dispose()
