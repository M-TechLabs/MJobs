"""Fail-closed campaign analytics query selector contract."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from services.discovery.search_history import record_search_history
from tests.integration.test_spine import PROFILE


class CampaignAnalyticsQueryContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="mjobs-campaign-query-460-",
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'campaign-query.db').as_posix()}",
        )
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)
        record_search_history(self.store, self._run(
            "in-window", finished_at="2026-10-08T12:00:00Z", new_jobs=2,
        ))
        record_search_history(self.store, self._run(
            "after-window", finished_at="2026-10-10T12:00:00Z", new_jobs=9,
        ))

    def _run(self, run_id, *, finished_at, new_jobs):
        return {
            "run_id": run_id,
            "profile_id": "fixture",
            "source": "feed-a",
            "query": "systems administrator",
            "filters": {"remote": "REQUIRED"},
            "started_at": finished_at[:10] + "T11:55:00Z",
            "finished_at": finished_at,
            "status": "COMPLETED",
            "results": 3,
            "new_jobs": new_jobs,
            "duplicates": 1,
            "errors": [],
            "campaign_id": "search-a",
            "campaign_snapshot": {
                "id": "search-a",
                "name": "Systems roles",
                "criteria": {"include_titles": ["Systems Administrator"]},
                "source_ids": ["feed-a"],
                "updated_at": "2026-10-07T09:00:00Z",
            },
        }

    def test_rejects_unknown_and_duplicate_window_selectors_fail_closed(self):
        endpoint = "/profiles/fixture/campaign-analytics"
        valid = self.client.get(endpoint, params={
            "start_at": "2026-10-08T00:00:00Z",
            "end_at": "2026-10-08T23:59:59Z",
        })
        self.assertEqual(valid.status_code, 200, valid.text)
        report = valid.json()
        self.assertEqual(report["window"], {
            "start_at": "2026-10-08T00:00:00.000000+00:00",
            "end_at": "2026-10-08T23:59:59.000000+00:00",
        })
        self.assertEqual(len(report["campaigns"]), 1)
        self.assertEqual(report["campaigns"][0]["discovered_jobs"], 2)
        self.assertEqual(
            report["campaigns"][0]["sample_sizes"]["search_runs"], 1,
        )

        invalid_queries = [
            "?start_date=2026-10-08T00:00:00Z",
            "?start_at=2026-10-08T00:00:00Z&start_date=2026-10-08T00:00:00Z",
            "?startAt=2026-10-08T00:00:00Z",
            "?profile_id=other",
            "?days=7",
            "?start_at=2026-10-08T00:00:00Z&profile_id=other",
            "?start_at=2026-10-08T00:00:00Z&start_at=2026-10-09T00:00:00Z",
            "?start_at=2026-10-08T00:00:00Z&start_at=2026-10-08T00:00:00Z",
            "?end_at=2026-10-08T23:59:59Z&end_at=2026-10-09T23:59:59Z",
            "?start_at=not-a-date",
            "?start_at=",
            "?end_at=",
            "?start_at=not-a-date&start_date=2026-10-08T00:00:00Z",
            "?start_date=2026-10-08T00:00:00Z&end_at=not-a-date",
            "?start_at=2026-10-08T00:00:00Z&start_at=not-a-date",
            "?start_at=not-a-date&start_at=2026-10-08T00:00:00Z",
            "?start_at=2026-10-08T00:00:00Z&end_at=bogus",
            "?start_at=7",
            "?start_at=0",
            "?end_at=-1",
            "?start_at=1760000000",
            "?start_at=1760000000.5",
            "?start_at=%2B1760000000",
            "?start_at=20261008",
            "?start_at=7&end_at=2026-10-08T23:59:59Z",
        ]
        for query in invalid_queries:
            with self.subTest(query=query):
                response = self.client.get(endpoint + query)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(
                    response.json()["detail"],
                    {"code": "CAMPAIGN_ANALYTICS_REQUEST_INVALID"},
                )
                self.assertNotIn("campaigns", response.json())
                self.assertNotIn("not-a-date", response.text)
                self.assertNotIn("bogus", response.text)
                self.assertNotIn("1760000000", response.text)
                self.assertNotIn("1970-01-01", response.text)

        for query in (
            "?start_at=2026-10-08T00:00:00",
            "?start_at=2026-10-08",
            "?start_at=2026-10-09T00:00:00Z&end_at=2026-10-08T00:00:00Z",
        ):
            with self.subTest(query=query):
                response = self.client.get(endpoint + query)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(
                    response.json()["detail"],
                    {"code": "CAMPAIGN_ANALYTICS_WINDOW_INVALID"},
                )
                self.assertNotIn("campaigns", response.json())

        missing_with_unknown = self.client.get(
            "/profiles/missing/campaign-analytics?start_date=2026-10-08T00:00:00Z",
        )
        self.assertEqual(missing_with_unknown.status_code, 422)
        self.assertEqual(
            missing_with_unknown.json()["detail"],
            {"code": "CAMPAIGN_ANALYTICS_REQUEST_INVALID"},
        )
        self.assertEqual(
            self.client.get("/profiles/missing/campaign-analytics").status_code,
            404,
        )

        open_ended = self.client.get(
            endpoint, params={"end_at": "2026-10-08T23:59:59Z"},
        )
        self.assertEqual(open_ended.status_code, 200, open_ended.text)
        self.assertEqual(open_ended.json()["window"], {
            "start_at": None,
            "end_at": "2026-10-08T23:59:59.000000+00:00",
        })
        self.assertEqual(open_ended.json()["campaigns"][0]["discovered_jobs"], 2)
        self.assertEqual(
            open_ended.json()["campaigns"][0]["sample_sizes"]["search_runs"], 1,
        )

    def test_window_selectors_preserve_legacy_unattributed_runs(self):
        legacy = self._run(
            "legacy-windowed", finished_at="2026-10-08T14:00:00Z", new_jobs=5,
        )
        legacy.pop("campaign_id")
        legacy.pop("campaign_snapshot")
        legacy["source"] = "feed-b"
        record_search_history(self.store, legacy)
        endpoint = "/profiles/fixture/campaign-analytics"

        windowed = self.client.get(endpoint, params={
            "start_at": "2026-10-08T00:00:00Z",
            "end_at": "2026-10-08T23:59:59Z",
        })
        self.assertEqual(windowed.status_code, 200, windowed.text)
        campaigns = {
            (group["campaign_id"], group["source"]): group
            for group in windowed.json()["campaigns"]
        }
        self.assertEqual(set(campaigns), {(None, "feed-b"), ("search-a", "feed-a")})
        unattributed = campaigns[(None, "feed-b")]
        self.assertIsNone(unattributed["campaign_name"])
        self.assertEqual(unattributed["attribution_coverage"], "UNATTRIBUTED")
        self.assertEqual(unattributed["discovered_jobs"], 5)
        self.assertEqual(unattributed["sample_sizes"]["search_runs"], 1)
        self.assertEqual(unattributed["configurations"], [])
        self.assertIsNone(unattributed["qualified_matches"])
        self.assertEqual(campaigns[("search-a", "feed-a")]["discovered_jobs"], 2)

        outside = self.client.get(endpoint, params={
            "start_at": "2026-10-11T00:00:00Z",
        })
        self.assertEqual(outside.status_code, 200, outside.text)
        self.assertEqual(outside.json()["campaigns"], [])

    def test_valid_window_compatibility_preserves_iso_bounds_and_offsets(self):
        endpoint = "/profiles/fixture/campaign-analytics"
        inclusive = self.client.get(endpoint, params={
            "start_at": "2026-10-08T17:30:00+05:30",
            "end_at": "2026-10-08T07:00:00-05:00",
        })
        self.assertEqual(inclusive.status_code, 200, inclusive.text)
        self.assertEqual(inclusive.json()["window"], {
            "start_at": "2026-10-08T12:00:00.000000+00:00",
            "end_at": "2026-10-08T12:00:00.000000+00:00",
        })
        campaign, = inclusive.json()["campaigns"]
        self.assertEqual(campaign["discovered_jobs"], 2)
        self.assertEqual(campaign["sample_sizes"]["search_runs"], 1)

        fractional = self.client.get(endpoint, params={
            "start_at": "2026-10-08t00:00:00.123456z",
            "end_at": "2026-10-08 23:59:59,654321Z",
        })
        self.assertEqual(fractional.status_code, 200, fractional.text)
        self.assertEqual(fractional.json()["window"], {
            "start_at": "2026-10-08T00:00:00.123456+00:00",
            "end_at": "2026-10-08T23:59:59.654321+00:00",
        })
        campaign, = fractional.json()["campaigns"]
        self.assertEqual(campaign["discovered_jobs"], 2)
        self.assertEqual(campaign["sample_sizes"]["search_runs"], 1)

        reversed_offsets = self.client.get(endpoint, params={
            "start_at": "2026-10-08T17:30:01+05:30",
            "end_at": "2026-10-08T06:59:59-05:00",
        })
        self.assertEqual(reversed_offsets.status_code, 422,
                         reversed_offsets.text)
        self.assertEqual(
            reversed_offsets.json()["detail"],
            {"code": "CAMPAIGN_ANALYTICS_WINDOW_INVALID"},
        )

    def test_out_of_utc_range_offset_selectors_fail_closed(self):
        endpoint = "/profiles/fixture/campaign-analytics"
        for query in (
            "?start_at=9999-12-31T23:59:59-05:00",
            "?end_at=0001-01-01T00:00:00%2B05:00",
        ):
            with self.subTest(query=query):
                response = self.client.get(endpoint + query)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(
                    response.json()["detail"],
                    {"code": "CAMPAIGN_ANALYTICS_WINDOW_INVALID"},
                )
                self.assertNotIn("campaigns", response.json())

        missing = self.client.get(
            "/profiles/missing/campaign-analytics"
            "?start_at=9999-12-31T23:59:59-05:00",
        )
        self.assertEqual(missing.status_code, 422, missing.text)
        self.assertEqual(
            missing.json()["detail"],
            {"code": "CAMPAIGN_ANALYTICS_WINDOW_INVALID"},
        )

        for params, field, expected in (
            ({"start_at": "0001-01-01T00:00:00Z"}, "start_at",
             "0001-01-01T00:00:00.000000+00:00"),
            ({"end_at": "9999-12-31T23:59:59Z"}, "end_at",
             "9999-12-31T23:59:59.000000+00:00"),
        ):
            with self.subTest(params=params):
                response = self.client.get(endpoint, params=params)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(
                    response.json()["window"][field], expected,
                )
                self.assertEqual(len(response.json()["campaigns"]), 1)


if __name__ == "__main__":
    unittest.main()
