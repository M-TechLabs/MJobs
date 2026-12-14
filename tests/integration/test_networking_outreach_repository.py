"""Synthetic transaction tests for the networking draft repository boundary."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, insert, text

from packages.persistence import models as m
from packages.persistence.networking_outreach import (
    NetworkingOutreachRepository,
    NetworkingOutreachRepositoryError,
    _job_fingerprint,
    networking_outreach_drafts,
)


_JOB = {
    "canonical_job_id": "job-1",
    "title": "Analyst",
    "company_id": "company-1",
    "company_name": "Example Co",
    "description_text": "Analyze synthetic records.",
    "responsibilities": ["Analyze records"],
    "required_qualifications": [],
    "preferred_qualifications": [],
    "skills": ["analysis"],
    "match": {"profile_version": "profile-v1"},
}
_FACT = {
    "fact_id": "fact-1",
    "text": "Reviewed synthetic datasets",
    "source": "synthetic fixture",
    "verified": True,
    "user_approved": True,
    "confidence": 90,
}


class SyntheticStore:
    """Only the existing Store methods consumed by the repository contract."""

    def __init__(self, engine):
        self.engine = engine
        self.profiles = {
            "profile-1": {"id": "profile-1", "version": "profile-v1", "facts": [dict(_FACT)]},
            "profile-2": {"id": "profile-2", "version": "profile-v2", "facts": [dict(_FACT)]},
        }

    def profile(self, profile_id, connection=None):
        assert connection is not None, "profile snapshot must use the write transaction"
        value = self.profiles.get(profile_id)
        if value is None:
            raise LookupError("synthetic profile missing")
        return {**value, "facts": [dict(row) for row in value["facts"]]}


@pytest.fixture
def synthetic_store(tmp_path):
    # A file-backed SQLite database gives each worker an independent connection.
    engine = create_engine(f"sqlite:///{tmp_path / 'networking-outreach.sqlite3'}",
                           connect_args={"timeout": 10})
    m.profiles.create(engine)
    with engine.begin() as connection:
        connection.execute(insert(m.profiles), [
            {"id": "profile-1", "name": "Synthetic One", "email": "one@example.test",
             "version": "profile-v1"},
            {"id": "profile-2", "name": "Synthetic Two", "email": "two@example.test",
             "version": "profile-v2"},
        ])
    networking_outreach_drafts.create(engine)
    store = SyntheticStore(engine)
    yield store
    engine.dispose()


def _authority(connection, profile_id, job_id):
    assert connection.in_transaction()
    if (profile_id, job_id) != ("profile-1", "job-1"):
        return None
    return dict(_JOB)


def _content(profile_id="profile-1", job_id="job-1", *, body="Synthetic draft"):
    job = dict(_JOB)
    job["canonical_job_id"] = job_id
    return {
        "schema_version": 1,
        "profile_id": profile_id,
        "profile_version": "profile-v1" if profile_id == "profile-1" else "profile-v2",
        "job_id": job_id,
        "job_fingerprint": _job_fingerprint(job),
        "selected_fact_ids": ["fact-1"],
        "source_refs": [f"canonical_job:{job_id}:{_job_fingerprint(job)}", "career_fact:fact-1"],
        "subject": "Synthetic subject",
        "body": body,
        "draft_only": True,
        "sent": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def _repository(store):
    return NetworkingOutreachRepository(store, _authority)


def test_independent_connections_allocate_unique_monotonic_versions(synthetic_store):
    repo = _repository(synthetic_store)
    count = 8
    with ThreadPoolExecutor(max_workers=count) as pool:
        drafts = list(pool.map(
            lambda number: repo.create_version(_content(body=f"Draft {number}"),
                                               request_id=f"request-{number}"),
            range(count),
        ))

    assert sorted(row["version"] for row in drafts) == list(range(1, count + 1))
    assert len({row["id"] for row in drafts}) == count


def test_identical_request_replays_and_conflicting_payload_is_refused(synthetic_store):
    repo = _repository(synthetic_store)
    created = repo.create_version(_content(), request_id="request-replay")
    replay_content = _content()
    replay_content["created_at"] = "2030-01-01T00:00:00+00:00"
    replay = repo.create_version(replay_content, request_id="request-replay")
    assert replay == created

    with pytest.raises(NetworkingOutreachRepositoryError) as error:
        repo.create_version(_content(body="Different payload"), request_id="request-replay")
    assert error.value.code == "IDEMPOTENCY_CONFLICT"
    assert [row["version"] for row in repo.list_versions("profile-1", "job-1")] == [1]


def test_stale_profile_and_foreign_selected_job_are_refused_before_insert(synthetic_store):
    repo = _repository(synthetic_store)
    stale = _content()
    stale["profile_version"] = "old-profile-version"
    with pytest.raises(NetworkingOutreachRepositoryError) as error:
        repo.create_version(stale, request_id="stale")
    assert error.value.code == "STALE_PROFILE"

    foreign = _content(profile_id="profile-2", job_id="job-2")
    with pytest.raises(NetworkingOutreachRepositoryError) as error:
        repo.create_version(foreign, request_id="foreign")
    assert error.value.code == "JOB_NOT_SELECTED"
    assert repo.list_versions("profile-1", "job-1") == []


def test_failed_authority_check_rolls_back_without_partial_draft(synthetic_store):
    def failing_authority(connection, profile_id, job_id):
        assert connection.in_transaction()
        raise RuntimeError("synthetic authority lookup failure")

    repo = NetworkingOutreachRepository(synthetic_store, failing_authority)
    with pytest.raises(NetworkingOutreachRepositoryError) as error:
        repo.create_version(_content(), request_id="failed")
    assert error.value.code == "DRAFT_PERSISTENCE_FAILED"
    assert repo.list_versions("profile-1", "job-1") == []


def test_insert_failure_rolls_back_without_partial_draft(synthetic_store):
    with synthetic_store.engine.begin() as connection:
        connection.execute(text(
            "CREATE TRIGGER reject_synthetic_draft BEFORE INSERT ON networking_outreach_drafts "
            "BEGIN SELECT RAISE(ABORT, 'synthetic insert failure'); END"
        ))
    repo = _repository(synthetic_store)
    with pytest.raises(NetworkingOutreachRepositoryError) as error:
        repo.create_version(_content(), request_id="insert-failure")
    assert error.value.code == "DRAFT_PERSISTENCE_FAILED"
    assert repo.list_versions("profile-1", "job-1") == []


def test_exact_scope_readback_survives_engine_reopen_and_is_immutable(synthetic_store):
    repo = _repository(synthetic_store)
    created = repo.create_version(_content(), request_id="durable")
    identity = created["id"]
    stored_content = dict(created["content"])

    synthetic_store.engine.dispose()
    synthetic_store.engine = create_engine(
        f"sqlite:///{synthetic_store.engine.url.database}", connect_args={"timeout": 10}
    )
    reopened = _repository(synthetic_store)
    fetched = reopened.get_version("profile-1", "job-1", identity)
    assert fetched == created
    fetched["content"]["body"] = "mutated caller copy"
    assert reopened.get_version("profile-1", "job-1", identity)["content"] == stored_content
    assert reopened.get_version("profile-2", "job-1", identity) is None
    assert reopened.get_version("profile-1", "job-2", identity) is None
    assert [row["id"] for row in reopened.list_versions("profile-1", "job-1")] == [identity]
