"""Exercise the mounted contacts API on an isolated versioned schema."""
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import inspect

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, now
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
PREVIOUS = "20261213sc02"
CONTACTS = "20261214pc01"


def test_versioned_contacts_mount_scope_and_downgrade_protection(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'contacts.db').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    heads = scripts.get_heads()
    assert len(heads) == 1, f"expected one Alembic head, found {heads}"
    assert scripts.get_revision(CONTACTS).down_revision == PREVIOUS
    ancestors = set()
    pending = [heads[0]]
    while pending:
        revision = pending.pop()
        if revision is not None and revision not in ancestors:
            ancestors.add(revision)
            parents = scripts.get_revision(revision).down_revision
            pending.extend((parents,) if isinstance(parents, str) else parents or ())
    assert CONTACTS in ancestors, f"{CONTACTS} is not an ancestor of current head {heads[0]}"
    command.upgrade(config, PREVIOUS)
    store = Store(url)
    try:
        # Simulate a database already bound by the preceding application version.
        with store.engine.begin() as connection:
            connection.execute(m.workspace_identity.insert(), {
                "id": "workspace", "operation_mode": "FIXTURE", "bound_at": now(),
            })
        store.save_profile(dict(PROFILE))
        store.save_profile({**PROFILE, "id": "fixture-other"})
        assert "professional_contacts" not in inspect(store.engine).get_table_names()
        command.upgrade(config, CONTACTS)
        app = create_app(store, "http://127.0.0.1:1", tmp_path, "redis://127.0.0.1:1/0",
                         operation_mode="FIXTURE")
        owner = "/profiles/fixture/professional-contacts"
        other = "/profiles/fixture-other/professional-contacts"
        draft = {"name": "Morgan Fixture", "request_id": "create-contact"}
        with TestClient(app) as client:
            response = client.post(owner, json=draft)
            assert response.status_code == 201, response.text
            contact_id = response.json()["id"]
            contact = f"{owner}/{contact_id}"
            assert client.post(owner, json=draft).json()["id"] == contact_id
            assert client.get(f"{other}/{contact_id}").status_code == 404
            assert "Morgan Fixture" not in client.get(other).text
            assert client.get(contact).json()["name"] == "Morgan Fixture"

            with pytest.raises(RuntimeError, match="Refusing to discard professional contact"):
                command.downgrade(config, PREVIOUS)
            assert client.get(contact).status_code == 200
            assert client.delete(contact).json()["deleted"] is True
            assert client.get(contact).status_code == 404

        command.downgrade(config, PREVIOUS)
        assert "professional_contacts" not in inspect(store.engine).get_table_names()
        assert store.profile("fixture")["id"] == "fixture"
    finally:
        store.engine.dispose()


def test_contact_links_history_export_and_deletion_are_profile_scoped(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'contacts-lifecycle.db').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(config, "head")
    store = Store(url)
    try:
        app = create_app(store, "http://127.0.0.1:1", tmp_path, "redis://127.0.0.1:1/0",
                         operation_mode="FIXTURE")
        store.save_profile(dict(PROFILE))
        store.save_profile({**PROFILE, "id": "fixture-other"})
        profile_version = store.profile("fixture")["version"]
        with store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="company-synthetic", name="Synthetic Employer", domain="employer.example",
            ))
            connection.execute(m.jobs.insert().values(
                id="job-synthetic", company_id="company-synthetic", requisition="req-synthetic",
                title="Synthetic Role", description="Synthetic description", skills=[],
                location="Remote", remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.matches.insert().values(
                id="match-synthetic", job_id="job-synthetic", profile_id="fixture",
                profile_version=profile_version, score=80.0, missing=[], components={},
            ))
            connection.execute(m.companies.insert().values(
                id="company-synthetic-2", name="Synthetic Second Employer", domain="second.example",
            ))
            connection.execute(m.jobs.insert().values(
                id="job-synthetic-2", company_id="company-synthetic-2", requisition="req-synthetic-2",
                title="Second Synthetic Role", description="Synthetic description", skills=[],
                location="Remote", remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.matches.insert().values(
                id="match-synthetic-2", job_id="job-synthetic-2", profile_id="fixture",
                profile_version=profile_version, score=70.0, missing=[], components={},
            ))

        owner = "/profiles/fixture/professional-contacts"
        other = "/profiles/fixture-other/professional-contacts"
        with TestClient(app) as client:
            created = client.post(owner, json={
                "name": "Morgan Fixture", "email": "morgan@example.test",
                "source_type": "CITED_SOURCE", "source_url": "https://source.example.test/morgan",
                "request_id": "lifecycle-create",
            })
            assert created.status_code == 201, created.text
            contact_id = created.json()["id"]
            contact = f"{owner}/{contact_id}"

            for link_type, entity_id, request_id in (
                ("company", "company-synthetic", "link-company-1"),
                ("company", "company-synthetic-2", "link-company-2"),
                ("job", "job-synthetic", "link-job"),
            ):
                linked = client.post(f"{contact}/links", json={
                    "type": link_type, "entity_id": entity_id, "request_id": request_id,
                })
                assert linked.status_code == 200, linked.text
            assert client.post(f"{contact}/links", json={
                "type": "job", "entity_id": "job-other-profile", "request_id": "link-private-job",
            }).status_code == 404

            noted = client.post(f"{contact}/interactions", json={
                "kind": "NOTE", "occurred_at": "2026-12-20T18:00:00Z",
                "text": "Synthetic follow-up context", "request_id": "lifecycle-note",
            })
            assert noted.status_code == 200, noted.text
            changed = client.put(contact, json={
                "name": "Morgan Fixture", "role": "Hiring contact", "organization": "Synthetic Employer",
                "email": "morgan@example.test", "source_type": "CITED_SOURCE",
                "source_url": "https://source.example.test/morgan", "follow_up_state": "PLANNED",
                "follow_up_at": "2026-12-22T15:00:00Z", "expected_revision": 1,
                "request_id": "lifecycle-update",
            })
            assert changed.status_code == 200, changed.text
            assert changed.json()["revision"] == 2
            assert {item["type"] for item in changed.json()["links"]} == {"company", "job"}
            assert {item["entity_id"] for item in changed.json()["links"]
                    if item["type"] == "company"} == {"company-synthetic", "company-synthetic-2"}
            assert changed.json()["interactions"][0]["text"] == "Synthetic follow-up context"
            assert client.get(other).json()["contacts"] == []

            exported = client.get(f"{owner}/export")
            assert exported.status_code == 200
            assert exported.json()["contacts"][0]["id"] == contact_id
            assert client.delete(contact).json()["deleted"] is True
            assert client.get(contact).status_code == 404
            assert client.get(f"{owner}/export").json()["contacts"] == []
    finally:
        store.engine.dispose()


def test_contact_links_refuse_foreign_records_and_enforce_revisions_and_cleanup(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'contacts-negative.db').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(config, "head")
    store = Store(url)
    try:
        app = create_app(store, "http://127.0.0.1:1", tmp_path, "redis://127.0.0.1:1/0",
                         operation_mode="FIXTURE")
        store.save_profile(dict(PROFILE))
        store.save_profile({**PROFILE, "id": "fixture-other"})
        profile_version = store.profile("fixture")["version"]
        other_version = store.profile("fixture-other")["version"]
        with store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="company-synthetic", name="Synthetic Employer", domain="employer.example",
            ))
            connection.execute(m.jobs.insert().values(
                id="job-synthetic", company_id="company-synthetic", requisition="req-synthetic",
                title="Synthetic Role", description="Synthetic description", skills=[],
                location="Remote", remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.matches.insert().values(
                id="match-synthetic", job_id="job-synthetic", profile_id="fixture",
                profile_version=profile_version, score=80.0, missing=[], components={},
            ))
            connection.execute(m.companies.insert().values(
                id="company-foreign", name="Foreign Employer", domain="foreign.example",
            ))
            connection.execute(m.jobs.insert().values(
                id="job-foreign", company_id="company-foreign", requisition="req-foreign",
                title="Foreign Role", description="Synthetic description", skills=[],
                location="Remote", remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.matches.insert().values(
                id="match-foreign", job_id="job-foreign", profile_id="fixture-other",
                profile_version=other_version, score=60.0, missing=[], components={},
            ))

        owner = "/profiles/fixture/professional-contacts"
        other = "/profiles/fixture-other/professional-contacts"
        with TestClient(app) as client:
            created = client.post(owner, json={
                "name": "Riley Fixture", "email": "riley@example.test",
                "source_type": "USER_ENTERED", "request_id": "negative-create",
            })
            assert created.status_code == 201, created.text
            contact_id = created.json()["id"]
            contact = f"{owner}/{contact_id}"
            foreign_contact = f"{other}/{contact_id}"

            # Records owned only by another profile must not be linkable from this profile.
            assert client.post(f"{contact}/links", json={
                "type": "job", "entity_id": "job-foreign", "request_id": "foreign-job-link",
            }).status_code == 404
            assert client.post(f"{contact}/links", json={
                "type": "company", "entity_id": "company-foreign", "request_id": "foreign-company-link",
            }).status_code == 404
            # Cross-profile direct access to this contact is indistinguishable from absence.
            assert client.get(foreign_contact).status_code == 404
            assert client.put(foreign_contact, json={
                "name": "Hijacked", "expected_revision": 1, "request_id": "foreign-update",
            }).status_code == 404
            assert client.delete(foreign_contact).status_code == 404
            assert client.post(f"{foreign_contact}/interactions", json={
                "kind": "NOTE", "occurred_at": "2026-12-20T18:00:00Z",
                "text": "Foreign note", "request_id": "foreign-note",
            }).status_code == 404

            linked = client.post(f"{contact}/links", json={
                "type": "job", "entity_id": "job-synthetic", "request_id": "owned-job-link",
            })
            assert linked.status_code == 200, linked.text
            # Replaying the same link request is idempotent; reusing it for other content conflicts.
            replay = client.post(f"{contact}/links", json={
                "type": "job", "entity_id": "job-synthetic", "request_id": "owned-job-link",
            })
            assert replay.status_code == 200, replay.text
            assert len(replay.json()["links"]) == 1
            assert client.post(f"{contact}/links", json={
                "type": "company", "entity_id": "company-synthetic", "request_id": "owned-job-link",
            }).status_code == 409

            noted = client.post(f"{contact}/interactions", json={
                "kind": "NOTE", "occurred_at": "2026-12-20T18:00:00Z",
                "text": "Owned note", "request_id": "owned-note",
            })
            assert noted.status_code == 200, noted.text

            changed = client.put(contact, json={
                "name": "Riley Fixture", "email": "riley@example.test", "role": "Recruiter",
                "source_type": "USER_ENTERED", "expected_revision": 1, "request_id": "update-1",
            })
            assert changed.status_code == 200, changed.text
            assert changed.json()["revision"] == 2
            # A stale revision is rejected and does not overwrite the newer record.
            stale = client.put(contact, json={
                "name": "Stale Name", "email": "riley@example.test",
                "source_type": "USER_ENTERED", "expected_revision": 1, "request_id": "update-stale",
            })
            assert stale.status_code == 409, stale.text
            assert client.get(contact).json()["name"] == "Riley Fixture"
            # Replaying the committed update with the same content is idempotent.
            replayed = client.put(contact, json={
                "name": "Riley Fixture", "email": "riley@example.test", "role": "Recruiter",
                "source_type": "USER_ENTERED", "expected_revision": 1, "request_id": "update-1",
            })
            assert replayed.status_code == 200, replayed.text
            assert replayed.json()["revision"] == 2

            # Deleting the contact removes its related links and interaction history.
            assert client.delete(contact).json()["deleted"] is True
        with store.engine.connect() as connection:
            assert connection.execute(m.professional_contact_links.select().where(
                m.professional_contact_links.c.contact_id == contact_id)).fetchall() == []
            assert connection.execute(m.professional_contact_interactions.select().where(
                m.professional_contact_interactions.c.contact_id == contact_id)).fetchall() == []
            assert connection.execute(m.professional_contacts.select().where(
                m.professional_contacts.c.id == contact_id)).fetchall() == []
    finally:
        store.engine.dispose()
