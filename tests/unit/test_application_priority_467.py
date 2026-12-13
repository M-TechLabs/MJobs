"""Profile-scoped application priority ordering with synthetic lifecycle evidence."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from packages.persistence.store import Store
from apps.api.application_priority import _signals, rank_jobs_by_application_priority
from services.discovery.application_priority import explain_application_priority
from tests.integration.test_spine import PROFILE


NOW = datetime(2026, 12, 12, 18, tzinfo=timezone.utc)


class ApplicationPriorityClosureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(f"sqlite:///{(Path(self.temp.name) / 'priority.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_authoritative_open_precedes_closed_even_with_fresh_aggregator_observation(self):
        def job(job_id, status, authority, observed_at):
            return {
                "id": job_id,
                "title": "Systems Engineer",
                "company_id": "synthetic-company",
                "match_score": 88.0,
                "attributes": {
                    "reported_posted_at": (NOW - timedelta(days=2)).isoformat(),
                    "status": status,
                    "lifecycle": {"authority": authority, "observed_at": observed_at.isoformat()},
                },
            }

        closed = job("closed", "CLOSED", "VERIFIED_EMPLOYER", NOW - timedelta(days=1))
        closed["attributes"]["aggregator_observation"] = {
            "status": "POSSIBLY_ACTIVE", "observed_at": NOW.isoformat(),
        }
        open_job = job("open", "ACTIVE", "DIRECT_EMPLOYER", NOW - timedelta(minutes=5))
        ranked = rank_jobs_by_application_priority(
            self.store, "fixture", [closed, open_job], now=NOW,
        )
        self.assertEqual([row["id"] for row in ranked], ["open", "closed"])
        self.assertEqual([row["id"] for row in ranked[:1]], ["open"])
        self.assertEqual(ranked[1]["attributes"]["status"], "CLOSED")
        self.assertTrue(ranked[1]["application_priority_closed"])
        self.assertIn("Authoritative CLOSED", ranked[1]["application_priority_lifecycle_evidence"])
        self.assertIn("Authoritative ACTIVE", ranked[0]["application_priority_lifecycle_evidence"])
        self.assertNotIn("deadline", str(ranked).casefold())

    def test_closed_job_with_higher_real_match_and_priority_score_stays_after_open_at_limit_one(self):
        def job(job_id, status, authority, score):
            return {
                "id": job_id,
                "title": "Systems Engineer",
                "company_id": "synthetic-company",
                "match_score": score,
                "attributes": {
                    "reported_posted_at": (NOW - timedelta(days=2)).isoformat(),
                    "status": status,
                    "lifecycle": {"authority": authority, "observed_at": NOW.isoformat()},
                },
            }

        closed = job("closed-higher-match", "CLOSED", "VERIFIED_EMPLOYER", 99.0)
        open_job = job("open-lower-match", "ACTIVE", "DIRECT_EMPLOYER", 50.0)
        ranked = rank_jobs_by_application_priority(
            self.store, "fixture", [closed, open_job], now=NOW,
        )
        by_id = {row["id"]: row for row in ranked}
        self.assertGreater(by_id["closed-higher-match"]["match_score"], by_id["open-lower-match"]["match_score"])
        self.assertGreater(by_id["closed-higher-match"]["application_priority_score"],
                           by_id["open-lower-match"]["application_priority_score"])
        self.assertTrue(by_id["closed-higher-match"]["application_priority_closed"])
        self.assertEqual([row["id"] for row in ranked], ["open-lower-match", "closed-higher-match"])
        self.assertEqual([row["id"] for row in ranked[:1]], ["open-lower-match"])

    def test_unknown_or_aggregator_only_status_does_not_create_closure_precedence(self):
        rows = [
            {"id": "a", "title": "Engineer", "match_score": 80,
             "attributes": {"status": "CLOSED", "lifecycle": {"authority": "AGGREGATOR"}}},
            {"id": "b", "title": "Engineer", "match_score": 80,
             "attributes": {"status": "UNKNOWN", "lifecycle": {"authority": "AGGREGATOR"}}},
        ]
        ranked = rank_jobs_by_application_priority(self.store, "fixture", rows, now=NOW)
        self.assertEqual([row["id"] for row in ranked], ["a", "b"])
        self.assertFalse(any(row["application_priority_closed"] for row in ranked))
        self.assertTrue(all("UNKNOWN" in row["application_priority_lifecycle_evidence"] for row in ranked))

    def test_malformed_unhashable_authority_is_unknown_without_closure_precedence(self):
        for malformed_authority in (["VERIFIED_EMPLOYER"], {"authority": "VERIFIED_EMPLOYER"}):
            with self.subTest(authority=type(malformed_authority).__name__):
                rows = [{
                    "id": "closed-malformed", "title": "Engineer", "match_score": 90,
                    "attributes": {"status": "CLOSED", "lifecycle": {"authority": malformed_authority}},
                }, {
                    "id": "active-valid", "title": "Engineer", "match_score": 90,
                    "attributes": {"status": "ACTIVE", "lifecycle": {"authority": "DIRECT_EMPLOYER"}},
                }]
                ranked = rank_jobs_by_application_priority(self.store, "fixture", rows, now=NOW)
                malformed = next(row for row in ranked if row["id"] == "closed-malformed")
                self.assertFalse(malformed["application_priority_closed"])
                self.assertIn("UNKNOWN", malformed["application_priority_lifecycle_evidence"])
                self.assertEqual(ranked[0]["id"], "active-valid")

    def test_update_age_is_scored_separately_from_posting_age(self):
        result = explain_application_priority({
            "match_score": 80,
            "updated_at": (NOW - timedelta(days=2)).isoformat(),
        }, now=NOW)
        factors = {row["key"]: row for row in result["factors"]}
        self.assertEqual(factors["update_age"]["status"], "KNOWN")
        self.assertIn("source-reported update date is 2.0 days old", factors["update_age"]["explanation"])
        self.assertEqual(factors["posting_age"]["status"], "UNKNOWN")

    def test_self_labeled_route_authority_is_not_a_priority_signal(self):
        signals = _signals({"attributes": {"application_route": {
            "status": "OPEN", "authority": "VERIFIED_EMPLOYER",
        }}}, {}, [], "forged-route")
        self.assertNotIn("application_route_state", signals)


if __name__ == "__main__":
    unittest.main()
