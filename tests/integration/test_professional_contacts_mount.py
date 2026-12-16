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
