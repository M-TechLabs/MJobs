"""#459 edit, reopen, resume and restrictive global-policy lineage proof."""
from datetime import UTC, datetime
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.scheduler import schedule_due_search_profiles
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE


def test_manual_campaign_request_replay_after_profile_edit_does_not_duplicate(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'manual-replay.db').as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    try:
        source = configure_source(store, "manual-replay", jitter_seconds=0)
        app = create_app(store, "http://127.0.0.1:1", tmp_path,
                         "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        with TestClient(app) as client:
            created = client.put("/profiles", json=PROFILE)
            assert created.status_code == 200, created.text
            campaign = client.put("/search-profiles", json={
                "id": "manual-campaign", "profile_id": "fixture", "name": "Manual",
                "enabled": True, "include_titles": ["Engineer"], "source_ids": [source],
                "campaign_configuration": {"document_policy": {"mode": "APPROVED_PROFILE_ONLY"}},
            })
            assert campaign.status_code == 200, campaign.text
            payload = {"profile_id": "fixture", "request_id": "manual-replay-01",
                       "search_profile_id": "manual-campaign"}
            first = client.post(f"/sources/{source}/collect", json=payload)
            assert first.status_code == 202, first.text
            first_id = first.json()["operation_id"]
            with store.engine.connect() as connection:
                original = connection.execute(select(m.operations.c.params).where(
                    m.operations.c.id == first_id,
                )).scalar_one()
            changed = client.put("/profiles", json={
                **PROFILE, "name": "Updated synthetic profile",
                "expected_version": created.json()["version"],
            })
            assert changed.status_code == 200, changed.text
            from workers.tasks import execute_operation
            environment = {"MJOBS_DATABASE_URL": store.url, "MJOBS_OPERATION_MODE": "FIXTURE",
                           "MJOBS_OUTPUT_DIR": str(tmp_path), "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1"}
            with patch.dict("os.environ", environment), patch("workers.tasks.collect_source") as collect:
                stale = execute_operation(first_id)
            assert stale["status"] == "BLOCKED"
            assert stale["error_category"] == "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID"
            collect.assert_not_called()
            replay = client.post(f"/sources/{source}/collect", json=payload)
            assert replay.status_code in (202, 409), replay.text
            if replay.status_code == 202:
                assert replay.json()["operation_id"] == first_id
                assert replay.json()["state"] == "BLOCKED"
            with store.engine.connect() as connection:
                rows = connection.execute(select(m.operations.c.id, m.operations.c.params).where(
                    m.operations.c.kind == "DISCOVER",
                )).mappings().all()
            assert len(rows) == 1
            assert rows[0]["params"] == original
            fresh = client.post(f"/sources/{source}/collect", json={
                **payload, "request_id": "manual-replay-02",
            })
            assert fresh.status_code == 202, fresh.text
            assert fresh.json()["operation_id"] != first_id
            with store.engine.connect() as connection:
                latest = connection.execute(select(m.operations.c.params).where(
                    m.operations.c.id == fresh.json()["operation_id"],
                )).scalar_one()
            assert latest["profile_version"] == changed.json()["version"]
            assert latest["profile_version"] != original["profile_version"]
        store.engine.dispose()
        store = Store(store.url)
        app = create_app(store, "http://127.0.0.1:1", tmp_path,
                         "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        with TestClient(app) as client:
            replay = client.post(f"/sources/{source}/collect", json=payload)
            assert replay.status_code == 202, replay.text
            assert replay.json()["operation_id"] == first_id
            with store.engine.connect() as connection:
                assert len(connection.execute(select(m.operations.c.id).where(
                    m.operations.c.kind == "DISCOVER",
                )).all()) == 2
    finally:
        store.engine.dispose()


def test_edited_campaign_resumes_once_from_snapshot_under_stricter_global_limit(tmp_path):
    url = f"sqlite:///{(tmp_path / 'campaign-edit-resume.db').as_posix()}"
    store = Store(url)
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(dict(PROFILE))
        source_a = configure_source(
            store, "campaign-edit-source-a", jitter_seconds=0,
        )
        source_b = configure_source(
            store, "campaign-edit-source-b", jitter_seconds=0,
        )
        app = create_app(
            store, "http://127.0.0.1:1", tmp_path,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        with TestClient(app) as client:
            for identifier, source_id in (
                ("a-edited-campaign", source_a),
                ("b-other-campaign", source_b),
            ):
                response = client.put("/search-profiles", json={
                    "id": identifier,
                    "profile_id": "fixture",
                    "name": identifier,
                    "enabled": True,
                    "include_titles": ["Systems Engineer"],
                    "source_ids": [source_id],
                    "scheduler": {"enabled": True, "interval_seconds": 300},
                    "campaign_configuration": {
                        "automation_policy": {"allow_scheduled_discovery": True},
                        "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
                        "limits": {"daily": 5},
                    },
                })
                assert response.status_code == 200, response.text

            before = client.get("/search-profiles/a-edited-campaign").json()
            before_config = before["criteria"]["campaign_configuration"]
            edited = client.put("/search-profiles", json={
                "id": "a-edited-campaign",
                "profile_id": "fixture",
                "name": "Edited systems campaign",
                "include_titles": ["Senior Systems Engineer"],
                "campaign_configuration": {
                    "automation_policy": {"allow_scheduled_discovery": True},
                    "document_policy": {"mode": "APPROVED_PROFILE_ONLY"},
                    "limits": {"daily": 5},
                },
            })
            assert edited.status_code == 200, edited.text
            edited_search = client.get("/search-profiles/a-edited-campaign").json()
            edited_config = edited_search["criteria"]["campaign_configuration"]
            assert edited_config["configuration_version"] != before_config["configuration_version"]
            assert edited_search["criteria"]["include_titles"] == ["Senior Systems Engineer"]
            assert edited_config["document_policy"] == {
                "mode": "APPROVED_PROFILE_ONLY", "require_user_review": True,
            }
            assert edited_config["automation_policy"]["external_submission_enabled"] is False

            paused = client.put("/search-profiles", json={
                "id": "a-edited-campaign",
                "profile_id": "fixture",
                "name": edited_search["name"],
                "enabled": False,
            })
            assert paused.status_code == 200, paused.text
            paused_search = client.get("/search-profiles/a-edited-campaign").json()
            assert paused_search["enabled"] is False
            assert paused_search["criteria"]["campaign_configuration"] == edited_config

        store.engine.dispose()
        store = Store(url)
        app = create_app(
            store, "http://127.0.0.1:1", tmp_path,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        with TestClient(app) as client:
            persisted = client.get("/search-profiles/a-edited-campaign").json()
            assert persisted["enabled"] is False
            assert persisted["criteria"]["campaign_configuration"] == edited_config
            resumed = client.put("/search-profiles", json={
                "id": "a-edited-campaign",
                "profile_id": "fixture",
                "name": persisted["name"],
                "enabled": True,
            })
            assert resumed.status_code == 200, resumed.text
            resumed_search = client.get("/search-profiles/a-edited-campaign").json()
            assert resumed_search["enabled"] is True
            assert resumed_search["criteria"]["campaign_configuration"] == edited_config

        profile_version = store.profile("fixture")["version"]
        result = schedule_due_search_profiles(
            store,
            datetime(2030, 1, 1, tzinfo=UTC),
            global_limits={"daily": 1},
        )
        assert len(result["scheduled"]) == 1, result
        assert result["scheduled"][0]["search_profile_id"] == "a-edited-campaign"
        assert ("b-other-campaign", "GLOBAL_DAILY_LIMIT_REACHED") in {
            (row.get("search_profile_id"), row["reason"])
            for row in result["skipped"]
        }
        with store.engine.connect() as connection:
            operations = connection.execute(select(m.operations).where(
                m.operations.c.kind == "DISCOVER",
            )).mappings().all()
        assert len(operations) == 1
        operation = dict(operations[0])
        assert operation["state"] == "QUEUED"
        assert operation["params"]["profile_version"] == profile_version
        assert operation["params"]["campaign_snapshot"] == {
            key: resumed_search[key]
            for key in ("id", "name", "criteria", "source_ids", "updated_at")
        }
        assert operation["params"]["campaign_snapshot"]["criteria"][
            "campaign_configuration"]["configuration_version"] == edited_config["configuration_version"]
        assert store.count("applications") == 0

        # An edit after admission must not rewrite the durable run's lineage.
        app = create_app(store, "http://127.0.0.1:1", tmp_path,
                         "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        with TestClient(app) as client:
            changed = client.put("/search-profiles", json={
                "id": "a-edited-campaign", "profile_id": "fixture",
                "name": "Later campaign", "include_titles": ["Different role"],
            })
            assert changed.status_code == 200, changed.text
            current = client.get("/search-profiles/a-edited-campaign").json()
            assert current["criteria"]["campaign_configuration"]["configuration_version"] != edited_config["configuration_version"]
        store.engine.dispose()
        store = Store(url)
        app = create_app(store, "http://127.0.0.1:1", tmp_path,
                         "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        with TestClient(app) as client:
            readback = client.get(f"/operations/{operation['id']}")
            assert readback.status_code == 200, readback.text
            params = readback.json()["params"]
            assert params["profile_version"] == profile_version
            assert params["campaign_snapshot"] == operation["params"]["campaign_snapshot"]
            assert params["campaign_snapshot"]["criteria"]["campaign_configuration"]["configuration_version"] == edited_config["configuration_version"]
            paused = client.put("/search-profiles", json={
                "id": "a-edited-campaign", "profile_id": "fixture",
                "name": "Later campaign", "enabled": False,
            })
            assert paused.status_code == 200, paused.text
        store.engine.dispose()
        store = Store(url)
        app = create_app(store, "http://127.0.0.1:1", tmp_path,
                         "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        with TestClient(app) as client:
            resumed = client.put("/search-profiles", json={
                "id": "a-edited-campaign", "profile_id": "fixture",
                "name": "Later campaign", "enabled": True,
            })
            assert resumed.status_code == 200, resumed.text
        again = schedule_due_search_profiles(
            store, datetime(2030, 1, 1, tzinfo=UTC), global_limits={"daily": 1},
        )
        assert again["scheduled"] == []
        assert store.count("worker_operations") == 1
        from workers.tasks import execute_operation
        environment = {"MJOBS_DATABASE_URL": url, "MJOBS_OPERATION_MODE": "FIXTURE",
                       "MJOBS_OUTPUT_DIR": str(tmp_path), "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1"}
        with patch.dict("os.environ", environment), patch("workers.tasks.collect_source") as collect:
            result = execute_operation(operation["id"])
        assert result["status"] == "BLOCKED"
        assert result["error_category"] == "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID"
        collect.assert_not_called()
        assert store.count("worker_operations") == 1
        assert store.count("applications") == 0
        store.engine.dispose()
        store = Store(url)
        app = create_app(store, "http://127.0.0.1:1", tmp_path,
                         "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        with TestClient(app) as client:
            failed = client.get(f"/operations/{operation['id']}")
            assert failed.status_code == 200, failed.text
            assert failed.json()["state"] == "BLOCKED"
            assert failed.json()["params"]["campaign_snapshot"] == operation["params"]["campaign_snapshot"]
        assert schedule_due_search_profiles(
            store, datetime(2030, 1, 1, tzinfo=UTC), global_limits={"daily": 1},
        )["scheduled"] == []
        assert store.count("worker_operations") == 1
    finally:
        store.engine.dispose()
