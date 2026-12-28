"""Synthetic profile isolation across campaign configuration and scheduler pause."""
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


def test_campaign_pause_preserves_other_profile_and_survives_reopen():
    with TemporaryDirectory(prefix="mjobs-campaign-profile-") as directory:
        root = Path(directory)
        url = f"sqlite:///{(root / 'campaign.db').as_posix()}"
        store = Store(url)
        try:
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "email": "other@example.test"})
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            with TestClient(app) as client:
                for identifier, profile, limit in (("first", "fixture", 3), ("second", "other", 7)):
                    response = client.put("/search-profiles", json={
                        "id": identifier, "profile_id": profile, "name": identifier,
                        "scheduler": {"enabled": True, "interval_seconds": 900},
                        "campaign_configuration": {"limits": {"daily": limit}},
                    })
                    assert response.status_code == 200, response.text
                before_first = client.get("/search-profiles/first").json()
                before_second = client.get("/search-profiles/second").json()
                rejected = client.put("/search-profiles", json={
                    "id": "first", "profile_id": "other", "name": "takeover",
                    "scheduler": {"enabled": False, "interval_seconds": 900},
                })
                assert rejected.status_code == 409, rejected.text
                assert client.get("/search-profiles/first").json() == before_first
                paused = client.put("/search-profiles", json={
                    "id": "first", "profile_id": "fixture", "name": "first",
                    "scheduler": {"enabled": False, "interval_seconds": 900},
                })
                assert paused.status_code == 200, paused.text
                assert client.get("/search-profiles/second").json() == before_second
                after_first = client.get("/search-profiles/first").json()
                before_config = before_first["criteria"]["campaign_configuration"]
                after_config = after_first["criteria"]["campaign_configuration"]
                assert after_config["configuration_version"] != before_config["configuration_version"]
                assert after_config["limits"] == before_config["limits"]
                assert after_config["automation_policy"] == before_config["automation_policy"]
                assert after_config["document_policy"] == before_config["document_policy"]
            store.engine.dispose()
            store = Store(url)
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            with TestClient(app) as client:
                first = client.get("/search-profiles", params={"profile_id": "fixture"}).json()["search_profiles"]
                second = client.get("/search-profiles", params={"profile_id": "other"}).json()["search_profiles"]
                assert [item["id"] for item in first] == ["first"]
                assert [item["id"] for item in second] == ["second"]
                assert first[0]["criteria"]["scheduler"]["enabled"] is False
                assert first[0]["criteria"]["campaign_configuration"] == after_config
                assert second[0]["criteria"] == before_second["criteria"]
        finally:
            store.engine.dispose()
