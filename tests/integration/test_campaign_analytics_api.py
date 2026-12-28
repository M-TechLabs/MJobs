"""Profile-scoped read-only summaries of campaign discovery runs."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store, identity
from services.discovery.search_history import record_search_history
from tests.integration.test_spine import PROFILE


class CampaignAnalyticsApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-campaign-analytics-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'campaigns.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "email": "other@example.test"})
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def _run(self, run_id, *, profile_id="fixture", source="feed-a",
             campaign_id="search-a", campaign_name="Systems roles",
             finished_at="2026-10-08T12:00:00Z", new_jobs=2):
        return {
            "run_id": run_id,
            "profile_id": profile_id,
            "source": source,
            "query": "systems administrator",
            "filters": {"remote": "REQUIRED"},
            "started_at": finished_at[:10] + "T11:55:00Z",
            "finished_at": finished_at,
            "status": "COMPLETED",
            "results": 3 if new_jobs is not None else None,
            "new_jobs": new_jobs,
            "duplicates": 1,
            "errors": [],
            "campaign_id": campaign_id,
            "campaign_snapshot": {
                "id": campaign_id,
                "name": campaign_name,
                "criteria": {"include_titles": ["Systems Administrator"]},
                "source_ids": [source],
                "updated_at": "2026-10-07T09:00:00Z",
            },
        }

    def test_run_labels_require_captured_source_identity_and_drilldown_is_bounded(self):
        source = "greenhouse:synthetic"
        configured_source = identity("greenhouse", "synthetic")
        for number in range(2):
            run = self._run(f"scoped-{number}", source=source, new_jobs=number + 1)
            run["campaign_snapshot"]["source_ids"] = [configured_source]
            record_search_history(self.store, run)
        out_of_scope = self._run("unlinked", source=source, new_jobs=100)
        out_of_scope["campaign_snapshot"]["source_ids"] = [identity("greenhouse", "other")]
        record_search_history(self.store, out_of_scope)

        with patch("services.discovery.campaign_analytics._MAX_DRILLDOWN_RECORDS", 1):
            response = self.client.get("/profiles/fixture/campaign-analytics")
        self.assertEqual(response.status_code, 200, response.text)
        groups = {group["source"]: group for group in response.json()["campaigns"]}
        self.assertEqual(set(groups), {configured_source, source})
        linked = groups[configured_source]
        self.assertEqual(linked["source_label"], source)
        self.assertEqual(linked["sample_sizes"]["search_runs"], 2)
        self.assertEqual(linked["discovered_jobs"], 3)
        self.assertEqual(len(linked["drilldown"]["search_runs"]), 1)
        self.assertTrue(linked["drilldown"]["search_runs_truncated"])
        self.assertFalse(linked["drilldown"]["truncated"])
        self.assertEqual(groups[source]["discovered_jobs"], 100)
        self.assertEqual(groups[source]["drilldown"]["search_runs"][0]["run_id"], "unlinked")

    def test_campaign_analytics_is_deduplicated_scoped_and_time_bounded(self):
        first = self._run("run-one")
        record_search_history(self.store, first)
        record_search_history(self.store, first)
        record_search_history(self.store, self._run(
            "run-two", finished_at="2026-10-09T12:00:00Z",
            campaign_name="Systems roles revised", new_jobs=None,
        ))
        record_search_history(self.store, self._run(
            "other-profile-run", profile_id="other", new_jobs=100,
        ))
        record_search_history(self.store, self._run(
            "outside-window", source="feed-b", finished_at="2026-10-10T12:00:00Z",
            new_jobs=99,
        ))

        response = self.client.get(
            "/profiles/fixture/campaign-analytics",
            params={
                "start_at": "2026-10-08T00:00:00Z",
                "end_at": "2026-10-09T23:59:59Z",
            },
        )

        self.assertEqual(response.status_code, 200, response.text)
        # Ported from 4880829b: a repeated read of the same durable window is identical.
        repeated = self.client.get(
            "/profiles/fixture/campaign-analytics",
            params={
                "start_at": "2026-10-08T00:00:00Z",
                "end_at": "2026-10-09T23:59:59Z",
            },
        )
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json(), response.json())
        self.assertEqual(response.json(), {
            "profile_id": "fixture",
            "window": {
                "start_at": "2026-10-08T00:00:00.000000+00:00",
                "end_at": "2026-10-09T23:59:59.000000+00:00",
            },
            "campaigns": [{
                "campaign_id": "search-a",
                "campaign_name": "Systems roles revised",
                "source": "feed-a",
                "sample_sizes": {
                    "search_runs": 2,
                    "runs_with_new_job_counts": 1,
                    "runs_missing_new_job_counts": 1,
                    "match_batches": 0,
                    "match_results": 0,
                    "applications": 0,
                    "raw_application_events": 0,
                    "deduplicated_application_events": 0,
                    "outcome_unknown": 0,
                },
                "known_new_jobs": 2,
                "discovered_jobs": None,
                "qualified_matches": None,
                "applications": 0,
                "responses": 0,
                "interviews": 0,
                "outcomes": {
                    "offers": 0,
                    "rejections": 0,
                    "withdrawals": 0,
                    "unknown": 0,
                },
                "local_only": {
                    "applications": 0,
                    "responses": 0,
                    "interviews": 0,
                    "outcomes": {
                        "offers": 0,
                        "rejections": 0,
                        "withdrawals": 0,
                        "unknown": 0,
                    },
                },
                "configurations": [
                    {
                        "id": "search-a",
                        "name": "Systems roles",
                        "criteria": {"include_titles": ["Systems Administrator"]},
                        "source_ids": ["feed-a"],
                        "updated_at": "2026-10-07T09:00:00.000000+00:00",
                    },
                    {
                        "id": "search-a",
                        "name": "Systems roles revised",
                        "criteria": {"include_titles": ["Systems Administrator"]},
                        "source_ids": ["feed-a"],
                        "updated_at": "2026-10-07T09:00:00.000000+00:00",
                    },
                ],
                "time_series": [
                    {
                        "date": "2026-10-08",
                        "search_runs": 1,
                        "runs_with_new_job_counts": 1,
                        "known_new_jobs": 2,
                        "discovered_jobs": 2,
                        "qualified_matches": 0, "applications": 0, "responses": 0,
                        "interviews": 0, "offers": 0, "rejections": 0, "withdrawals": 0,
                    },
                    {
                        "date": "2026-10-09",
                        "search_runs": 1,
                        "runs_with_new_job_counts": 0,
                        "known_new_jobs": 0,
                        "discovered_jobs": None,
                        "qualified_matches": 0, "applications": 0, "responses": 0,
                        "interviews": 0, "offers": 0, "rejections": 0, "withdrawals": 0,
                    },
                ],
                "attribution_coverage": "DISCOVERY_ONLY",
                "drilldown": {
                    "search_runs": [
                        {"run_id": "run-one", "finished_at": "2026-10-08T12:00:00.000000+00:00",
                         "status": "COMPLETED", "results": 3, "new_jobs": 2, "duplicates": 1,
                         "campaign_configuration_version": None},
                        {"run_id": "run-two", "finished_at": "2026-10-09T12:00:00.000000+00:00",
                         "status": "COMPLETED", "results": None, "new_jobs": None, "duplicates": 1,
                         "campaign_configuration_version": None},
                    ],
                    "search_runs_truncated": False,
                    "qualified_matches": [],
                    "applications": [],
                    "responses": [],
                    "interviews": [],
                    "outcomes": {
                        "offers": [],
                        "rejections": [],
                        "withdrawals": [],
                        "unknown": [],
                    },
                    "truncated": False,
                },
            }],
            "limitations": [
                "These observational summaries do not establish causal effectiveness.",
                "Qualified matches, applications, responses, interviews, and outcomes are "
                "counted only when durable campaign lineage explicitly connects them; "
                "records without deterministic lineage appear in the unattributed group "
                "rather than being guessed.",
                "Duplicate match captures and duplicate application events are deduplicated "
                "per campaign, job, or application; counts are observed lower bounds when "
                "outcomes are missing or run counts are absent.",
                "Mock-target applications are local-only synthetic records included in the "
                "totals and labelled separately; they are not real employer outcomes.",
            ],
        })

    def test_campaign_analytics_rejects_missing_profiles_and_invalid_windows(self):
        missing = self.client.get("/profiles/missing/campaign-analytics")
        reversed_window = self.client.get(
            "/profiles/fixture/campaign-analytics",
            params={
                "start_at": "2026-10-09T00:00:00Z",
                "end_at": "2026-10-08T00:00:00Z",
            },
        )
        naive_window = self.client.get(
            "/profiles/fixture/campaign-analytics",
            params={"start_at": "2026-10-08T00:00:00"},
        )

        self.assertEqual(missing.status_code, 404)
        self.assertEqual(reversed_window.status_code, 422)
        self.assertEqual(naive_window.status_code, 422)

    def test_campaign_analytics_reports_empty_period_without_inventing_campaigns(self):
        record_search_history(self.store, self._run(
            "outside-empty-window", finished_at="2026-10-07T12:00:00Z",
        ))

        response = self.client.get(
            "/profiles/fixture/campaign-analytics",
            params={
                "start_at": "2026-10-08T00:00:00Z",
                "end_at": "2026-10-08T23:59:59Z",
            },
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "profile_id": "fixture",
            "window": {
                "start_at": "2026-10-08T00:00:00.000000+00:00",
                "end_at": "2026-10-08T23:59:59.000000+00:00",
            },
            "campaigns": [],
            "limitations": [
                "These observational summaries do not establish causal effectiveness.",
                "Qualified matches, applications, responses, interviews, and outcomes are "
                "counted only when durable campaign lineage explicitly connects them; "
                "records without deterministic lineage appear in the unattributed group "
                "rather than being guessed.",
                "Duplicate match captures and duplicate application events are deduplicated "
                "per campaign, job, or application; counts are observed lower bounds when "
                "outcomes are missing or run counts are absent.",
                "Mock-target applications are local-only synthetic records included in the "
                "totals and labelled separately; they are not real employer outcomes.",
            ],
        })

    def test_campaign_runs_are_separated_by_source(self):
        record_search_history(self.store, self._run("source-a-run"))
        record_search_history(self.store, self._run(
            "source-b-run", source="feed-b", finished_at="2026-10-08T13:00:00Z",
        ))

        response = self.client.get("/profiles/fixture/campaign-analytics")

        self.assertEqual(response.status_code, 200, response.text)
        campaigns = response.json()["campaigns"]
        self.assertEqual(
            [(item["campaign_id"], item["source"], item["discovered_jobs"])
             for item in campaigns],
            [("search-a", "feed-a", 2), ("search-a", "feed-b", 2)],
        )

    def test_legacy_runs_remain_explicitly_unattributed(self):
        legacy = self._run("legacy-run")
        legacy.pop("campaign_id")
        legacy.pop("campaign_snapshot")
        record_search_history(self.store, legacy)

        response = self.client.get("/profiles/fixture/campaign-analytics")

        self.assertEqual(response.status_code, 200, response.text)
        report, = response.json()["campaigns"]
        self.assertIsNone(report["campaign_id"])
        self.assertEqual(report["attribution_coverage"], "UNATTRIBUTED")
        self.assertEqual(report["discovered_jobs"], 2)
        self.assertEqual(report["applications"], 0)
        self.assertEqual(report["responses"], 0)
        self.assertIsNone(report["qualified_matches"])


if __name__ == "__main__":
    unittest.main()
