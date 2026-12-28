"""Offline campaign pause, reopen and resume lineage for #459."""
from datetime import datetime, timezone

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.scheduler import schedule_due_search_profiles
from services.discovery.search_profiles import get_search_profile, save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE


def test_reopened_paused_campaign_resumes_stored_policy_once(tmp_path):
    url = f"sqlite:///{(tmp_path / 'campaign.db').as_posix()}"
    store = Store(url)
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(dict(PROFILE))
        source = configure_source(store, "resume-fixture", jitter_seconds=0)
        campaign = {
            "id": "resume-campaign", "profile_id": "fixture", "name": "Fixture campaign",
            "enabled": True, "include_titles": ["Systems Engineer"], "remote": "ANY",
            "employment_types": [], "source_ids": [source],
            "scheduler": {"enabled": False, "interval_seconds": 300},
            "campaign_configuration": {
                "automation_policy": {"allow_scheduled_discovery": True},
                "document_policy": {"mode": "APPROVED_PROFILE_ONLY"},
                "limits": {"daily": 3},
            },
        }
        save_search_profile(store, campaign)
        saved = get_search_profile(store, "resume-campaign")
        at = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)
        assert schedule_due_search_profiles(store, at)["scheduled"] == []
        store.engine.dispose()
        store = Store(url)
        restored = get_search_profile(store, "resume-campaign")
        assert restored["criteria"]["campaign_configuration"] == saved["criteria"]["campaign_configuration"]
        campaign.pop("campaign_configuration")
        campaign["scheduler"]["enabled"] = True
        save_search_profile(store, campaign)
        resumed = get_search_profile(store, "resume-campaign")
        policy = resumed["criteria"]["campaign_configuration"]
        assert policy["limits"] == saved["criteria"]["campaign_configuration"]["limits"]
        assert policy["document_policy"] == saved["criteria"]["campaign_configuration"]["document_policy"]
        assert policy["automation_policy"] == saved["criteria"]["campaign_configuration"]["automation_policy"]
        scheduled, = schedule_due_search_profiles(store, at)["scheduled"]
        store.engine.dispose()
        store = Store(url)
        assert schedule_due_search_profiles(store, at)["scheduled"] == []
        with store.engine.connect() as connection:
            operations = connection.execute(select(m.operations.c.id, m.operations.c.params).where(
                m.operations.c.kind == "DISCOVER",
            )).mappings().all()
        assert len(operations) == 1
        assert operations[0]["id"] == scheduled["operation_id"]
        assert operations[0]["params"]["campaign_snapshot"]["criteria"]["campaign_configuration"] == policy
    finally:
        store.engine.dispose()
