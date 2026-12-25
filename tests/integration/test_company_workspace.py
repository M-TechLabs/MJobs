"""Company workspace read model composes only profile-scoped durable evidence."""
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import event, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.audit_history import record_company_discovered
from services.company_discovery.domains import record_company_domain
from services.company_discovery.sources import list_company_source_view, upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from services.matching.company_preferences import set_company_preference
from services.tracking.jobs import set_job_disposition
from services.tracking.companies import add_company_note
from tests.integration.test_spine import PROFILE


class CompanyWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-company-workspace-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'workspace.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.store.save_profile({
            **PROFILE, "id": "other", "name": "Other Profile",
            "email": "other@example.invalid",
        })
        self.profile_version = self.store.profile("fixture")["version"]
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "acme", "name": "Acme", "domain": "unverified.example",
            })
            upsert(connection, m.companies, {
                "id": "outsider", "name": "Outside Co", "domain": "outside.example",
            })
            record_company_discovered(connection, "fixture", "acme")
        self.source = upsert_company_job_source(
            self.store, company_id="acme", provider="rss", tenant_identifier="acme",
            career_url="https://careers.example/acme?token=secret",
            collection_strategy="RSS", confidence=0.95,
            discovered_automatically=True, profile_id="fixture",
            last_validation="2026-10-08T10:00:00Z",
            last_success="2026-10-08T09:55:00Z",
        )
        self.verified_domain = record_company_domain(
            self.store, "acme", "acme.example", "VERIFIED_EXISTING_DOMAIN", ["synthetic proof"]
        )
        self.unverified_domain = record_company_domain(
            self.store, "acme", "candidate.example", "CANDIDATE_DOMAIN_UNVERIFIED", ["synthetic candidate"]
        )
        self._add_jobs_and_application()
        add_company_note(self.store, "fixture", "acme", "Ask about on-call rotation.", "note-1")
        app = create_app(
            self.store, "http://127.0.0.1:8090", self.root, operation_mode="FIXTURE",
        )
        self.client = TestClient(app)
        self.evaluated_at = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
        self.mock_clock = None
        if importlib.util.find_spec("services.company_discovery.company_workspace") is not None:
            self.clock = patch("services.company_discovery.company_workspace.datetime", wraps=datetime)
            self.mock_clock = self.clock.start()
            self.addCleanup(self.clock.stop)
            self.mock_clock.now.return_value = self.evaluated_at

    def _add_jobs_and_application(self):
        with self.store.engine.begin() as connection:
            for job_id, title in (("job-current", "Systems Administrator"),
                                  ("job-stale", "Stale role"),
                                  ("job-other", "Outside role")):
                upsert(connection, m.jobs, {
                    "id": job_id, "company_id": "outsider" if job_id == "job-other" else "acme",
                    "requisition": job_id, "title": title,
                    "description": "Synthetic description", "skills": ["Linux"],
                    "location": "Remote", "remote_type": "REMOTE", "attributes": {},
                })
            connection.execute(m.matches.insert().values(
                id="match-current", job_id="job-current", profile_id="fixture",
                profile_version=self.profile_version, score=92.0,
                missing=["Kubernetes"], components={"skills": 0.92},
            ))
            connection.execute(m.matches.insert().values(
                id="match-stale", job_id="job-stale", profile_id="fixture",
                profile_version="stale-profile-version", score=100.0,
                missing=[], components={"skills": 1.0},
            ))
            upsert(connection, m.routes, {
                "id": "route-current", "job_id": "job-current", "company_id": "acme",
                "provider": "manual", "tenant": "acme", "requisition": "job-current",
                "url": "https://careers.example/jobs/current",
            })
            upsert(connection, m.applications, {
                "id": "application-current", "job_id": "job-current",
                "route_id": "route-current", "profile_id": "fixture",
                "profile_version": self.profile_version, "state": "PREPARED",
                "target": "LOCAL", "fact_ids": [], "trace": {},
                "document_version": 1, "confirmation": None,
                "created_at": "2026-10-08T09:00:00Z", "submitted_at": None,
            })
            upsert(connection, m.routes, {
                "id": "route-outsider", "job_id": "job-other", "company_id": "outsider",
                "provider": "manual", "tenant": "outside", "requisition": "job-other",
                "url": "https://outside.example/jobs/other",
            })
            upsert(connection, m.applications, {
                "id": "application-other", "job_id": "job-other",
                "route_id": "route-outsider", "profile_id": "other",
                "profile_version": self.store.profile("other")["version"],
                "state": "PREPARED", "target": "LOCAL", "fact_ids": [], "trace": {},
                "document_version": 1, "confirmation": None,
                "created_at": "2026-10-08T09:00:00Z", "submitted_at": None,
            })

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_workspace_composes_verified_profile_scoped_evidence_and_snapshot_hash(self):
        url = "/profiles/fixture/companies/acme/workspace"
        with self.store.engine.connect() as connection:
            audit_count = connection.execute(select(m.audit.c.id)).all()
        first = self.client.get(url)
        self.assertEqual(first.status_code, 200, first.text)
        body = first.json()
        self.assertEqual(body["profile_id"], "fixture")
        self.assertEqual(body["profile_version"], self.profile_version)
        self.assertEqual(body["company"], {"id": "acme", "name": "Acme"})
        self.assertEqual([row["domain"] for row in body["domains"]], ["acme.example"])
        self.assertEqual(body["domains"][0]["verification_method"], "VERIFIED_EXISTING_DOMAIN")
        self.assertEqual([row["id"] for row in body["jobs"]], ["job-current"])
        self.assertEqual(body["jobs"][0]["match"]["score"], 92.0)
        self.assertEqual(body["jobs"][0]["profile_version"], self.profile_version)
        self.assertEqual([row["id"] for row in body["applications"]], ["application-current"])
        self.assertEqual(body["notes"][0]["text"], "Ask about on-call rotation.")
        self.assertEqual(body["sources"][0]["id"], self.source["id"])
        self.assertEqual(body["source_listing"], {
            "limit": 100, "offset": 0, "total_count": 1,
            "has_more": False, "next_cursor": None, "truncated": False,
        })
        self.assertEqual(body["sources"][0]["last_success"], "2026-10-08T09:55:00Z")
        self.assertNotIn("token=secret", body["sources"][0]["career_url"] or "")
        self.assertNotIn("token=secret", first.text)
        self.assertEqual(body["source_snapshot"]["source_ids"], [self.source["id"]])
        digest = body["source_snapshot"]["sha256"]
        self.assertEqual(len(digest), 64)
        self.assertEqual(body["source_snapshot"]["as_of"], self.evaluated_at.isoformat())
        self.assertEqual(body["sources"][0]["quality"]["window"]["at"], self.evaluated_at.isoformat())
        snapshot_content = {key: value for key, value in body.items() if key != "source_snapshot"}
        self.assertEqual(digest, hashlib.sha256(json.dumps(
            snapshot_content, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")).hexdigest())
        second = self.client.get(url)
        self.assertEqual(second.json()["source_snapshot"]["sha256"], digest)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.audit.c.id)).all(), audit_count)

    def test_workspace_not_found_for_missing_or_unassociated_profile_company(self):
        self.assertEqual(self.client.get("/profiles/missing/companies/acme/workspace").status_code, 404)
        self.assertEqual(self.client.get("/profiles/fixture/companies/missing/workspace").status_code, 404)
        self.assertEqual(self.client.get("/profiles/other/companies/acme/workspace").status_code, 404)
        self.assertEqual(self.client.get("/profiles/fixture/companies/outsider/workspace").status_code, 404)

    def test_failed_source_refresh_keeps_last_good_postings_and_success_timestamp(self):
        before = self.client.get("/profiles/fixture/companies/acme/workspace").json()
        with self.store.engine.begin() as connection:
            self.store._audit(connection, self.source["id"], "COMPANY_SOURCE_REFRESH_FAILED", {
                "company_source_id": self.source["id"], "error_code": "SYNTHETIC_FETCH_TIMEOUT",
                "debug": "private-raw-diagnostic",
            })
        after_response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(after_response.status_code, 200, after_response.text)
        after = after_response.json()
        self.assertEqual([row["id"] for row in after["jobs"]], ["job-current"])
        self.assertEqual(after["sources"][0]["last_success"], before["sources"][0]["last_success"])
        self.assertEqual(after["source_health"][0]["status"], "FAILED")
        self.assertEqual(after["source_health"][0]["last_success"], "2026-10-08T09:55:00Z")
        self.assertNotIn("private-raw-diagnostic", after_response.text)


    def _add_matched_job(self, job_id, *, company_id="acme", profile_id="fixture", score=95,
                         profile_version=None, title="Synthetic current role"):
        version = profile_version or self.store.profile(profile_id)["version"]
        with self.store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": job_id, "company_id": company_id, "requisition": job_id, "title": title,
                "description": "Synthetic saved job", "skills": ["Python"],
                "location": "Remote", "remote_type": "REMOTE", "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "route-" + job_id, "job_id": job_id, "company_id": company_id,
                "provider": "manual", "tenant": company_id, "requisition": job_id,
                "url": "https://careers.example/jobs/" + job_id,
            })
            upsert(connection, m.matches, {
                "id": "match-" + profile_id + "-" + job_id + "-" + version,
                "job_id": job_id, "profile_id": profile_id, "profile_version": version,
                "score": score, "missing": [], "components": {},
            })

    def _database_snapshot(self):
        with self.store.engine.connect() as connection:
            return {
                table.name: sorted(
                    json.dumps(dict(row), sort_keys=True, default=str)
                    for row in connection.execute(select(table)).mappings()
                )
                for table in m.metadata.sorted_tables
            }

    def test_selected_profile_never_borrows_another_profiles_notes_matches_or_milestones(self):
        with self.store.engine.begin() as connection:
            record_company_discovered(connection, "other", "acme")
            for profile_id, application_id in (
                    ("fixture", "application-current"), ("other", "application-other")):
                upsert(connection, m.audit, {
                    "id": "status-" + profile_id,
                    "entity_id": identity("application-tracking", profile_id, application_id),
                    "action": "APPLICATION_PIPELINE_STATUS",
                    "payload": {
                        "status": "INTERVIEW", "attribution": "USER_REPORTED", "sequence": 1,
                    },
                    "timestamp": "2026-10-08T12:00:00Z",
                })
        add_company_note(self.store, "other", "acme", "Other profile private note.", "other-note")
        self._add_matched_job("job-other-profile", profile_id="other", score=99)
        selected = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(selected.status_code, 200, selected.text)
        body = selected.json()
        self.assertEqual([row["id"] for row in body["jobs"]], ["job-current"])
        self.assertEqual([row["id"] for row in body["applications"]], ["application-current"])
        self.assertEqual(body["applications"][0]["milestones"], [{
            "status": "INTERVIEW", "attribution": "USER_REPORTED",
            "timestamp": "2026-10-08T12:00:00Z", "sequence": 1,
        }])
        self.assertNotIn("Other profile private note.", selected.text)
        other = self.client.get("/profiles/other/companies/acme/workspace").json()
        self.assertEqual([row["id"] for row in other["jobs"]], ["job-other-profile"])
        self.assertEqual(other["applications"], [])
        self.assertEqual([row["text"] for row in other["notes"]], ["Other profile private note."])
        self.assertNotIn("Ask about on-call rotation.", json.dumps(other))

    def test_current_profile_version_is_loaded_again_for_each_request(self):
        prior = self.client.get("/profiles/fixture/companies/acme/workspace").json()
        changed = copy.deepcopy(PROFILE)
        changed["facts"][0]["text"] = "Rust"
        self.store.save_profile(changed)
        version = self.store.profile("fixture")["version"]
        self.assertNotEqual(version, self.profile_version)
        self._add_matched_job("job-new-version", score=88)
        current = self.client.get("/profiles/fixture/companies/acme/workspace").json()
        self.assertEqual(current["profile_version"], version)
        self.assertEqual([row["id"] for row in current["jobs"]], ["job-new-version"])
        self.assertEqual(current["applications"][0]["profile_version"], self.profile_version)
        self.assertNotEqual(current["source_snapshot"]["sha256"], prior["source_snapshot"]["sha256"])

    def test_match_only_association_does_not_authorize_company_notes(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "match-only", "name": "Match Only", "domain": "",
            })
        self._add_matched_job("job-match-only", company_id="match-only")
        url = "/profiles/fixture/companies/match-only/workspace"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["notes"], [])
        self.assertEqual(self.client.get(
            "/profiles/fixture/companies/match-only/tracking",
        ).status_code, 404)
        denied = self.client.post("/profiles/fixture/companies/match-only/tracking/notes", json={
            "text": "Should remain unauthorized.", "request_id": "match-only-note",
        })
        self.assertEqual(denied.status_code, 404, denied.text)
        self.assertEqual(self.client.get(url).json()["notes"], [])

    def test_default_jobs_visibility_is_applied_before_limit_and_is_profile_scoped(self):
        for number in range(101):
            job_id = f"hidden-{number:03}"
            self._add_matched_job(job_id, score=99)
            set_job_disposition(self.store, "fixture", job_id, "HIDDEN", job_id)
        self._add_matched_job("not-interested", score=98)
        set_job_disposition(self.store, "fixture", "not-interested", "NOT_INTERESTED", "not-interested")
        self._add_matched_job("visible-after-hidden", score=93)
        set_job_disposition(self.store, "other", "visible-after-hidden", "HIDDEN", "other-hidden")
        response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([row["id"] for row in response.json()["jobs"]], [
            "visible-after-hidden", "job-current",
        ])
        set_company_preference(self.store, "other", "acme", "BLACKLISTED", "other-blacklist")
        self.assertEqual(len(self.client.get(
            "/profiles/fixture/companies/acme/workspace",
        ).json()["jobs"]), 2)
        set_company_preference(self.store, "fixture", "acme", "BLACKLISTED", "own-blacklist")
        body = self.client.get("/profiles/fixture/companies/acme/workspace").json()
        self.assertEqual(body["jobs"], [])
        # Explicit company access still retains the profile's prior history.
        self.assertEqual([row["id"] for row in body["applications"]], ["application-current"])

    def test_current_source_projection_preserves_review_and_quality_semantics(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.source_quality_observations, {
                "id": "current-source-unavailable",
                "company_source_id": self.source["id"], "source_endpoint": self.source["endpoint"],
                "observed_at": "2026-10-08T13:00:00+00:00", "succeeded": False,
                "available": False, "error_code": "SYNTHETIC_UNAVAILABLE",
            })
        response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        projected = response.json()["sources"][0]
        current = list_company_source_view(
            self.store, "fixture", company_id="acme", at=self.evaluated_at,
        )[0]
        self.assertEqual(projected["status"], "COMPANY_SOURCE_REVIEW_REQUIRED")
        self.assertEqual({key: value for key, value in projected.items() if key != "quality"}, {
            key: current[key] for key in projected if key != "quality"
        })
        for key in ("components", "score", "coverage", "sample_counts", "weights", "window", "limitations"):
            self.assertEqual(projected["quality"][key], current["quality"][key])
        self.assertEqual(projected["quality"]["source_endpoint"], "https://careers.example/acme")
        self.assertEqual(response.json()["source_health"][0]["status"], projected["status"])
        self.assertEqual(projected["quality"]["components"]["availability"], 0.0)

    def test_snapshot_digest_identifies_evaluated_projection_and_refreshes_age_based_quality(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.source_quality_observations, {
                "id": "successful-observation", "company_source_id": self.source["id"],
                "source_endpoint": self.source["endpoint"],
                "observed_at": "2026-10-08T12:00:00+00:00", "succeeded": True, "available": True,
                "enumerated": 1, "accepted": 1, "completeness_sum": 1.0,
            })
        url = "/profiles/fixture/companies/acme/workspace"
        first = self.client.get(url).json()
        same_instant = self.client.get(url).json()
        self.assertEqual(first["source_snapshot"], same_instant["source_snapshot"])
        before = self._database_snapshot()
        later = self.evaluated_at + timedelta(days=1)
        self.mock_clock.now.return_value = later
        next_day = self.client.get(url).json()
        self.assertEqual(next_day["source_snapshot"]["as_of"], later.isoformat())
        self.assertEqual(next_day["sources"][0]["quality"]["window"]["at"], later.isoformat())
        self.assertLess(next_day["sources"][0]["quality"]["components"]["freshness"],
                        first["sources"][0]["quality"]["components"]["freshness"])
        self.assertNotEqual(next_day["source_snapshot"]["sha256"], first["source_snapshot"]["sha256"])
        self.assertEqual(self._database_snapshot(), before)

    def _add_bulk_sources(self, count, prefix="workspace-bulk-source"):
        bulk_ids = [f"{prefix}-{index:03d}" for index in range(count)]
        with self.store.engine.begin() as connection:
            for index, source_id in enumerate(bulk_ids):
                upsert(connection, m.company_sources, {
                    "id": source_id, "company_id": "acme", "provider": "rss",
                    "tenant": f"{prefix}-{index:03d}",
                    "endpoint": f"https://careers.example/{prefix}-{index:03d}",
                    "career_url": f"https://careers.example/{prefix}-{index:03d}",
                    "discovered_automatically": True,
                    "collection_strategy": "RSS", "confidence": 0.9,
                })
        return bulk_ids

    def test_workspace_source_listing_boundary_keeps_exactly_100_sources_untruncated(self):
        bulk_ids = self._add_bulk_sources(99)
        all_ids = sorted([self.source["id"], *bulk_ids])
        self.assertEqual(len(all_ids), 100)

        response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual([row["id"] for row in body["sources"]], all_ids)
        self.assertEqual([row["source_id"] for row in body["source_health"]], all_ids)
        self.assertEqual(body["source_listing"], {
            "limit": 100, "offset": 0, "total_count": 100,
            "has_more": False, "next_cursor": None, "truncated": False,
        })
        self.assertEqual(body["source_snapshot"]["source_ids"], all_ids)

    def test_workspace_bounds_source_listing_while_preserving_omitted_source_attribution(self):
        bulk_ids = self._add_bulk_sources(100)
        all_ids = sorted([self.source["id"], *bulk_ids])
        self.assertEqual(len(all_ids), 101)
        expected_ids = all_ids[:100]
        omitted_id = all_ids[100]
        job_id = "job-omitted-source"
        self._add_matched_job(job_id)
        with self.store.engine.begin() as connection:
            upsert(connection, m.postings, {
                "id": "posting-omitted-source", "job_id": job_id,
                "source": "company-feed:" + omitted_id, "source_job_id": job_id,
                "source_url": "https://careers.example/omitted/jobs/current",
                "application_url": "https://careers.example/omitted/apply/current",
                "raw": {}, "fetched_at": "2026-10-08T09:00:00Z",
            })
            upsert(connection, m.audit, {
                "id": "profile-event-omitted-source", "entity_id": "fixture",
                "action": "COMPANY_DISCOVERED",
                "payload": {"company_id": "acme", "company_source_id": omitted_id},
                "timestamp": "2026-10-08T12:10:00Z",
            })
            upsert(connection, m.audit, {
                "id": "source-history-omitted-source", "entity_id": omitted_id,
                "action": "COMPANY_SOURCE_REFRESHED",
                "payload": {"company_source_id": omitted_id, "status": "HEALTHY"},
                "timestamp": "2026-10-08T12:11:00Z",
            })

        response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual([row["id"] for row in body["sources"]], expected_ids)
        self.assertEqual([row["source_id"] for row in body["source_health"]], expected_ids)
        listing = body["source_listing"]
        self.assertEqual(listing["limit"], 100)
        self.assertEqual(listing["offset"], 0)
        self.assertEqual(listing["total_count"], 101)
        self.assertTrue(listing["has_more"])
        self.assertTrue(listing["truncated"])
        self.assertIsInstance(listing["next_cursor"], str)
        self.assertTrue(listing["next_cursor"])
        self.assertEqual(body["source_snapshot"]["source_ids"], expected_ids)
        self.assertNotIn(omitted_id, [row["id"] for row in body["sources"]])
        self.assertNotIn(omitted_id, [row["source_id"] for row in body["source_health"]])
        job = next(row for row in body["jobs"] if row["id"] == job_id)
        self.assertEqual(job["source_ids"], [omitted_id])
        evidence = {row["id"]: row for row in body["discovery_evidence"]}
        self.assertEqual(evidence["profile-event-omitted-source"]["source_id"], omitted_id)
        self.assertEqual(evidence["source-history-omitted-source"]["source_id"], omitted_id)

    def test_workspace_source_cursor_paginates_all_sources_in_deterministic_order(self):
        bulk_ids = self._add_bulk_sources(6)
        all_ids = sorted([self.source["id"], *bulk_ids])
        self.assertEqual(len(all_ids), 7)
        before = self._database_snapshot()
        seen = []
        offsets = []
        cursor = None
        while True:
            params = {"limit": 3}
            if cursor is not None:
                params["cursor"] = cursor
            response = self.client.get(
                "/profiles/fixture/companies/acme/workspace", params=params,
            )
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            listing = body["source_listing"]
            self.assertEqual(listing["limit"], 3)
            self.assertEqual(listing["offset"], len(seen))
            self.assertEqual(listing["total_count"], 7)
            page_ids = [row["id"] for row in body["sources"]]
            self.assertEqual(len(page_ids), min(3, 7 - len(seen)))
            self.assertEqual(
                [row["source_id"] for row in body["source_health"]], page_ids,
            )
            self.assertEqual(body["source_snapshot"]["source_ids"], page_ids)
            self.assertTrue(listing["truncated"])
            seen.extend(page_ids)
            offsets.append(listing["offset"])
            if not listing["has_more"]:
                self.assertIsNone(listing["next_cursor"])
                break
            self.assertIsInstance(listing["next_cursor"], str)
            self.assertTrue(listing["next_cursor"])
            cursor = listing["next_cursor"]
        self.assertEqual(seen, all_ids)
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(offsets, [0, 3, 6])
        self.assertEqual(self._database_snapshot(), before)

    def test_workspace_second_source_page_preserves_complete_attribution(self):
        bulk_ids = self._add_bulk_sources(100)
        all_ids = sorted([self.source["id"], *bulk_ids])
        self.assertEqual(len(all_ids), 101)
        first = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(first.status_code, 200, first.text)
        first_body = first.json()
        self.assertEqual([row["id"] for row in first_body["sources"]], all_ids[:100])
        cursor = first_body["source_listing"]["next_cursor"]
        self.assertIsInstance(cursor, str)
        second_id = all_ids[100]
        job_id = "job-second-source-page"
        self._add_matched_job(job_id)
        with self.store.engine.begin() as connection:
            for posting_id, source_id in (
                ("posting-first-page-source", self.source["id"]),
                ("posting-second-page-source", second_id),
            ):
                upsert(connection, m.postings, {
                    "id": posting_id, "job_id": job_id,
                    "source": "company-feed:" + source_id,
                    "source_job_id": posting_id,
                    "source_url": "https://careers.example/" + posting_id,
                    "application_url": "https://careers.example/apply/" + posting_id,
                    "raw": {}, "fetched_at": "2026-10-08T09:00:00Z",
                })
            for event_id, source_id in (
                ("profile-event-first-page-source", self.source["id"]),
                ("profile-event-second-page-source", second_id),
            ):
                upsert(connection, m.audit, {
                    "id": event_id, "entity_id": "fixture",
                    "action": "COMPANY_DISCOVERED",
                    "payload": {"company_id": "acme", "company_source_id": source_id},
                    "timestamp": "2026-10-08T12:10:00Z",
                })
        response = self.client.get(
            "/profiles/fixture/companies/acme/workspace", params={"cursor": cursor},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual([row["id"] for row in body["sources"]], [second_id])
        self.assertEqual(
            [row["source_id"] for row in body["source_health"]], [second_id],
        )
        self.assertEqual(body["source_listing"], {
            "limit": 100, "offset": 100, "total_count": 101,
            "has_more": False, "next_cursor": None, "truncated": True,
        })
        self.assertEqual(body["source_snapshot"]["source_ids"], [second_id])
        job = next(row for row in body["jobs"] if row["id"] == job_id)
        self.assertEqual(job["source_ids"], sorted([self.source["id"], second_id]))
        evidence = {row["id"]: row for row in body["discovery_evidence"]}
        self.assertEqual(
            evidence["profile-event-first-page-source"]["source_id"], self.source["id"],
        )
        self.assertEqual(
            evidence["profile-event-second-page-source"]["source_id"], second_id,
        )

    def test_workspace_rejects_invalid_foreign_and_stale_source_cursors(self):
        from services.company_discovery.company_workspace import (
            _encode_source_cursor, _source_cursor_scope,
        )
        with self.store.engine.begin() as connection:
            record_company_discovered(connection, "other", "acme")
        self._add_bulk_sources(1)
        invalid = self.client.get(
            "/profiles/fixture/companies/acme/workspace",
            params={"cursor": "not-a-valid-cursor"},
        )
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertEqual(invalid.json()["detail"], {
            "code": "COMPANY_WORKSPACE_SOURCE_CURSOR_INVALID",
        })
        for bad_cursor in ("", "x" * 513):
            with self.subTest(cursor_length=len(bad_cursor)):
                malformed = self.client.get(
                    "/profiles/fixture/companies/acme/workspace",
                    params={"cursor": bad_cursor},
                )
                self.assertEqual(malformed.status_code, 422, malformed.text)
                self.assertEqual(malformed.json()["detail"], {
                    "code": "COMPANY_WORKSPACE_SOURCE_CURSOR_INVALID",
                })
        first = self.client.get(
            "/profiles/fixture/companies/acme/workspace", params={"limit": 1},
        )
        self.assertEqual(first.status_code, 200, first.text)
        cursor = first.json()["source_listing"]["next_cursor"]
        self.assertIsInstance(cursor, str)
        foreign = self.client.get(
            "/profiles/other/companies/acme/workspace", params={"cursor": cursor},
        )
        self.assertEqual(foreign.status_code, 422, foreign.text)
        self.assertEqual(foreign.json()["detail"], {
            "code": "COMPANY_WORKSPACE_SOURCE_CURSOR_INVALID",
        })
        changed_limit = self.client.get(
            "/profiles/fixture/companies/acme/workspace",
            params={"limit": 2, "cursor": cursor},
        )
        self.assertEqual(changed_limit.status_code, 200, changed_limit.text)
        self.assertEqual(changed_limit.json()["source_listing"]["offset"], 1)
        stale = self.client.get(
            "/profiles/fixture/companies/acme/workspace",
            params={"cursor": _encode_source_cursor(
                _source_cursor_scope("fixture", "acme"), 50)},
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["detail"], {
            "code": "COMPANY_WORKSPACE_SOURCE_CURSOR_OUT_OF_RANGE",
        })
        zero = self.client.get(
            "/profiles/fixture/companies/acme/workspace",
            params={"cursor": _encode_source_cursor(
                _source_cursor_scope("fixture", "acme"), 0)},
        )
        self.assertEqual(zero.status_code, 422, zero.text)
        self.assertEqual(zero.json()["detail"], {
            "code": "COMPANY_WORKSPACE_SOURCE_CURSOR_INVALID",
        })
        for value in ("0", "101"):
            bad_limit = self.client.get(
                "/profiles/fixture/companies/acme/workspace",
                params={"limit": value},
            )
            self.assertEqual(bad_limit.status_code, 422, bad_limit.text)

    def test_workspace_source_limit_service_validation_rejects_out_of_range(self):
        from services.company_discovery.company_workspace import build_company_workspace

        for limit in (0, 101, True):
            with self.subTest(limit=limit):
                with self.assertRaises(ValueError) as raised:
                    build_company_workspace(
                        self.store, "fixture", "acme", source_limit=limit,
                    )
                self.assertEqual(
                    str(raised.exception), "COMPANY_WORKSPACE_SOURCE_LIMIT_INVALID",
                )

    def test_current_blocked_monitor_takes_precedence_over_later_refresh_failure(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.company_source_monitoring, {
                "id": "changed-monitor", "source_id": self.source["id"],
                "source_snapshot": {}, "authorization": "USER_REVIEWED", "domain_evidence": [],
                "enabled": True, "status": "HEALTHY", "next_due": "2026-10-10T00:00:00Z",
                "created_at": "2026-10-08T08:00:00Z", "updated_at": "2026-10-08T09:00:00Z",
            })
            self.store._audit(connection, self.source["id"], "COMPANY_SOURCE_REFRESH_FAILED", {
                "company_source_id": self.source["id"], "error_code": "SYNTHETIC_LATER_FAILURE",
            })
        before = self._database_snapshot()
        response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        current = list_company_source_view(
            self.store, "fixture", company_id="acme", at=self.evaluated_at,
        )[0]
        self.assertEqual(current["monitoring"]["status"], "BLOCKED")
        self.assertEqual(current["monitoring"]["last_error"], "MONITOR_SOURCE_CHANGED")
        self.assertEqual(body["sources"][0]["monitoring"], current["monitoring"])
        self.assertEqual(body["source_health"][0]["status"], "BLOCKED")
        self.assertEqual(body["source_health"][0]["error_code"], "MONITOR_SOURCE_CHANGED")
        self.assertIsNone(body["source_health"][0]["next_check"])
        self.assertEqual(self._database_snapshot(), before)

    def test_saved_search_behavior_and_foreign_search_guard_remain_separate(self):
        for profile_id in ("fixture", "other"):
            save_search_profile(self.store, {
                "id": profile_id + "-search", "profile_id": profile_id, "name": "Synthetic search",
                "enabled": False, "job_filters": {
                    "q": "", "remote_type": "", "provider": "", "sort": "score",
                    "min_match_score": "95",
                },
            })
        url = "/jobs?profile_id=fixture&search_profile_id=fixture-search"
        prior = self.client.get(url)
        self.assertEqual(prior.status_code, 200, prior.text)
        overview = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(overview.status_code, 200, overview.text)
        self.assertEqual([row["id"] for row in overview.json()["jobs"]], ["job-current"])
        self.assertEqual(self.client.get(url).json(), prior.json())
        foreign = self.client.get("/jobs?profile_id=fixture&search_profile_id=other-search")
        self.assertEqual(foreign.status_code, 409, foreign.text)

    def test_gets_do_not_write_any_table_or_perform_network_requests(self):
        before = self._database_snapshot()
        statements = []

        def observe(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement.strip().split()[0].upper())

        event.listen(self.store.engine, "before_cursor_execute", observe)
        try:
            with patch("socket.create_connection", side_effect=AssertionError("Unexpected network access")):
                ok = self.client.get("/profiles/fixture/companies/acme/workspace")
                missing = self.client.get("/profiles/fixture/companies/missing/workspace")
                foreign = self.client.get("/profiles/other/companies/acme/workspace")
        finally:
            event.remove(self.store.engine, "before_cursor_execute", observe)
        self.assertEqual((ok.status_code, missing.status_code, foreign.status_code), (200, 404, 404))
        self.assertTrue(statements)
        self.assertFalse(set(statements).intersection({
            "INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER", "DROP",
        }))
        self.assertEqual(self._database_snapshot(), before)
        self.assertEqual(self.client.post("/profiles/fixture/companies/acme/workspace").status_code, 405)

    def test_full_projection_borrows_exactly_one_read_connection(self):
        checkouts = []

        def checked_out(dbapi_connection, connection_record, connection_proxy):
            checkouts.append(id(dbapi_connection))

        event.listen(self.store.engine, "checkout", checked_out)
        try:
            response = self.client.get("/profiles/fixture/companies/acme/workspace")
        finally:
            event.remove(self.store.engine, "checkout", checked_out)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(checkouts), 1, checkouts)

    def test_concurrent_commit_does_not_mix_profile_company_and_notes_between_snapshots(self):
        with self.store.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        changed = False

        def commit_after_initial_read(connection, cursor, statement, parameters, context, executemany):
            nonlocal changed
            if changed or not statement.lstrip().upper().startswith("SELECT") or "FROM companies" not in statement:
                return
            changed = True
            with self.store.engine.begin() as writer:
                writer.execute(m.companies.update().where(
                    m.companies.c.id == "acme",
                ).values(name="Acme after concurrent commit"))
            add_company_note(
                self.store, "fixture", "acme", "Added after snapshot began.", "concurrent-note",
            )

        event.listen(self.store.engine, "after_cursor_execute", commit_after_initial_read)
        try:
            first = self.client.get("/profiles/fixture/companies/acme/workspace")
        finally:
            event.remove(self.store.engine, "after_cursor_execute", commit_after_initial_read)
        self.assertTrue(changed)
        self.assertEqual(first.status_code, 200, first.text)
        before = first.json()
        self.assertEqual(before["company"]["name"], "Acme")
        self.assertEqual([row["text"] for row in before["notes"]], ["Ask about on-call rotation."])
        second = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(second.status_code, 200, second.text)
        after = second.json()
        self.assertEqual(after["company"]["name"], "Acme after concurrent commit")
        self.assertIn("Added after snapshot began.", [row["text"] for row in after["notes"]])
        self.assertNotEqual(before["source_snapshot"]["sha256"], after["source_snapshot"]["sha256"])

    def test_mounted_endpoint_retains_cross_site_read_protection(self):
        blocked = self.client.get(
            "/profiles/fixture/companies/acme/workspace", headers={"sec-fetch-site": "cross-site"},
        )
        self.assertEqual(blocked.status_code, 403, blocked.text)

    def test_own_application_association_retains_history_without_current_matches(self):
        response = self.client.get("/profiles/other/companies/outsider/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["jobs"], [])
        self.assertEqual(body["notes"], [])
        self.assertEqual([row["id"] for row in body["applications"]], ["application-other"])
        self.assertEqual(self.client.get(
            "/profiles/fixture/companies/outsider/workspace",
        ).status_code, 404)

    def test_stale_match_alone_does_not_establish_current_profile_association(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "stale-only", "name": "Stale Only", "domain": "",
            })
        self._add_matched_job(
            "job-stale-only", company_id="stale-only", profile_version="old-profile-version",
        )
        response = self.client.get("/profiles/fixture/companies/stale-only/workspace")
        self.assertEqual(response.status_code, 404, response.text)

    def test_quality_display_urls_omit_tokens_credentials_fragments_and_raw_identity_payloads(self):
        timestamp = "2026-10-08T12:00:00+00:00"
        with self.store.engine.begin() as connection:
            upsert(connection, m.source_quality_observations, {
                "id": "link-quality", "company_source_id": self.source["id"],
                "source_endpoint": self.source["endpoint"], "observed_at": timestamp,
                "succeeded": True, "available": True, "enumerated": 1, "accepted": 1,
                "completeness_sum": 1.0, "links_checked": 1, "links_accurate": 1,
            })
            upsert(connection, m.postings, {
                "id": "link-posting", "job_id": "job-current", "source": "company-feed:" + self.source["id"],
                "source_job_id": "link-posting", "source_url": "https://careers.example/jobs/current",
                "application_url": "https://careers.example/apply/current", "raw": {}, "fetched_at": timestamp,
            })
            upsert(connection, m.posting_snapshots, {
                "id": "link-snapshot", "posting_id": "link-posting", "raw": {},
                "sha256": "a" * 64, "retrieved_at": timestamp,
            })
            upsert(connection, m.posting_value_candidates, {
                "id": "link-candidate", "posting_id": "link-posting", "posting_snapshot_id": "link-snapshot",
                "company_source_id": self.source["id"], "quality_observation_id": "link-quality",
                "observed_at": timestamp, "first_party_observed": True, "normalized": {},
                "application_url": "https://careers.example/apply/current",
            })
            upsert(connection, m.source_application_link_observations, {
                "id": "link-observation", "candidate_id": "link-candidate", "observed_at": timestamp,
                "requested_url": "https://careers.example/apply/current?token=nested-request-secret#private-fragment",
                "final_url": "https://user:credential-secret@careers.example/apply/current?token=final-secret",
                "result": "ACCURATE", "reason": "SYNTHETIC_IDENTITY_MATCH",
                "response_status": 200, "response_sha256": "b" * 64,
                "identity_evidence": {"private-debug": "raw-identity-secret"},
            })
        before = self._database_snapshot()
        response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        for secret in ("token=secret", "nested-request-secret", "private-fragment", "credential-secret",
                       "final-secret", "raw-identity-secret"):
            self.assertNotIn(secret, response.text)
        body = response.json()
        quality = body["sources"][0]["quality"]
        self.assertEqual(quality["components"]["application_link_accuracy"], 100.0)
        self.assertEqual(quality["link_verification"]["sampled_count"], 1)
        latest = quality["link_verification"]["latest"][0]
        self.assertEqual(latest["requested_url"], "https://careers.example/apply/current")
        self.assertIsNone(latest["final_url"])
        self.assertNotIn("identity_evidence", latest)
        self.assertEqual(body["source_health"][0]["quality"], quality)
        self.assertEqual(body["jobs"][0]["source_ids"], [self.source["id"]])
        self.assertEqual(self._database_snapshot(), before)

    def test_discovery_evidence_uses_explicit_current_source_attribution(self):
        outside = upsert_company_job_source(
            self.store, company_id="outsider", provider="manual", tenant_identifier="outside",
            career_url="https://outside.example/careers", collection_strategy="MANUAL", confidence=0.9,
        )
        with self.store.engine.begin() as connection:
            for event_id, entity_id, payload in (
                ("company-entity-source-event", "acme", {"company_source_id": self.source["id"]}),
                ("unlinked-source-entity-event", self.source["id"], {"debug": "unlinked-private"}),
                ("foreign-source-event", "acme", {"company_source_id": outside["id"]}),
            ):
                upsert(connection, m.audit, {
                    "id": event_id, "entity_id": entity_id, "action": "COMPANY_SOURCE_DISCOVERED",
                    "payload": payload, "timestamp": "2026-10-08T12:00:00+00:00",
                })
        response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        evidence = {row["id"]: row for row in response.json()["discovery_evidence"]}
        self.assertEqual(evidence["company-entity-source-event"]["source_id"], self.source["id"])
        self.assertNotIn("unlinked-source-entity-event", evidence)
        self.assertNotIn("foreign-source-event", evidence)
        self.assertNotIn("unlinked-private", response.text)

    def test_candidate_domains_are_ranked_distinct_from_verified_domains(self):
        for domain, method in (
                ("search.example", "CONFIGURED_WEB_SEARCH"),
                ("public.example", "PUBLIC_METADATA")):
            record_company_domain(
                self.store, "acme", domain, method,
                [f"fixture-seeded synthetic {method} evidence"],
            )
        before = self._database_snapshot()
        response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual([row["domain"] for row in body["domains"]], ["acme.example"])
        candidates = body["candidate_domains"]
        self.assertEqual(
            [row["domain"] for row in candidates],
            ["search.example", "public.example", "candidate.example"],
        )
        self.assertEqual(
            [row["verification_method"] for row in candidates],
            ["CONFIGURED_WEB_SEARCH", "PUBLIC_METADATA",
             "CANDIDATE_DOMAIN_UNVERIFIED"],
        )
        # A verified tier outranks every candidate, so no candidate is selected.
        self.assertEqual([row["selected"] for row in candidates], [False, False, False])
        self.assertTrue(all(row["verified"] is False for row in candidates))
        self.assertEqual(self._database_snapshot(), before)

    def test_candidate_domains_select_only_when_no_verified_tier_outranks(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "candidate-only", "name": "Candidate Only", "domain": "",
            })
        self._add_matched_job("job-candidate-only", company_id="candidate-only")
        for domain, method in (
                ("search.example", "CONFIGURED_WEB_SEARCH"),
                ("public.example", "PUBLIC_METADATA")):
            record_company_domain(
                self.store, "candidate-only", domain, method,
                [f"fixture-seeded synthetic {method} evidence"],
            )
        response = self.client.get(
            "/profiles/fixture/companies/candidate-only/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["domains"], [])
        self.assertEqual(
            [row["domain"] for row in body["candidate_domains"]],
            ["search.example", "public.example"],
        )
        self.assertEqual(
            [row["selected"] for row in body["candidate_domains"]], [True, False])

    def test_candidate_domains_are_omitted_from_foreign_and_unscoped_reads(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "unscoped", "name": "Unscoped Co", "domain": "",
            })
        record_company_domain(
            self.store, "unscoped", "candidate.example", "CONFIGURED_WEB_SEARCH",
            ["fixture-seeded synthetic candidate evidence"],
        )
        for url in (
                "/profiles/other/companies/acme/workspace",
                "/profiles/fixture/companies/outsider/workspace",
                "/profiles/fixture/companies/unscoped/workspace",
                "/profiles/missing/companies/acme/workspace"):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 404, response.text)
                self.assertNotIn("candidate_domains", response.text)

    def test_candidate_domains_survive_reopen_and_remain_read_only(self):
        record_company_domain(
            self.store, "acme", "search.example", "CONFIGURED_WEB_SEARCH",
            ["fixture-seeded synthetic configured-search evidence"],
        )
        before = self._database_snapshot()
        reopened = Store(f"sqlite:///{(self.root / 'workspace.db').as_posix()}")
        try:
            with TestClient(create_app(
                    reopened, "http://127.0.0.1:8090", self.root,
                    operation_mode="FIXTURE")) as client:
                response = client.get("/profiles/fixture/companies/acme/workspace")
        finally:
            reopened.engine.dispose()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual([row["domain"] for row in body["domains"]], ["acme.example"])
        self.assertIn("search.example",
                      [row["domain"] for row in body["candidate_domains"]])
        self.assertEqual(self._database_snapshot(), before)

    def test_candidate_domains_refuse_intermediaries_unknown_methods_and_verified_tiers(self):
        with self.store.engine.begin() as connection:
            for domain, method in (
                    ("linkedin.com", "CONFIGURED_WEB_SEARCH"),
                    ("unknown.example", "UNREVIEWED_METHOD")):
                upsert(connection, m.company_domains, {
                    "id": identity("acme", domain), "company_id": "acme",
                    "domain": domain, "confidence": 0.65, "verified": False,
                    "verification_method": method,
                    "first_seen_at": "2026-10-01T00:00:00Z",
                    "last_verified_at": None,
                    "evidence": ["fixture-seeded synthetic candidate evidence"],
                })
        record_company_domain(
            self.store, "acme", "verified-other.example", "ATS_COMPANY_METADATA",
            ["fixture-seeded synthetic verified evidence"],
        )
        response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        candidate_domains = [row["domain"] for row in body["candidate_domains"]]
        self.assertNotIn("linkedin.com", candidate_domains)
        self.assertNotIn("unknown.example", candidate_domains)
        self.assertNotIn("verified-other.example", candidate_domains)
        self.assertIn("verified-other.example",
                      [row["domain"] for row in body["domains"]])


class NormalDiscoveryCandidateReadbackTests(unittest.TestCase):
    """MJ-REQ-060: the normal discovery worker produces the candidate readback.

    Fixture-seeded CONFIGURED_WEB_SEARCH/PUBLIC_METADATA rows above are isolated
    ranking controls. This class instead runs the ordinary PERSONAL worker with
    a supplied homepage through the bounded synthetic client boundary so the
    flywheel itself persists the fetched host as CANDIDATE_DOMAIN_UNVERIFIED.
    """

    ORIGIN = "https://employer.example"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-domain-readback-")
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'readback.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.store.save_profile({
            **PROFILE, "id": "unassociated", "name": "Unassociated Profile",
            "email": "unassociated@example.invalid",
        })
        self.enterContext(patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url, "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }))
        self.client = TestClient(create_app(
            self.store, "", self.root, operation_mode="PERSONAL"))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def _page(self):
        return {
            self.ORIGIN + "/robots.txt": "User-agent: *\nAllow: /",
            self.ORIGIN + "/": (
                "<h1>Employer Example</h1>"
                '<a href="/careers">Careers</a>'
            ),
            self.ORIGIN + "/careers": (
                '<link rel="alternate" type="application/rss+xml" '
                'href="/careers/jobs.xml">'
            ),
            self.ORIGIN + "/careers/jobs.xml": (
                '<rss version="2.0"><channel><item>'
                "<guid>candidate-readback-role</guid>"
                "<title>Python Engineer</title>"
                "<description>Python and SQL</description>"
                "<link>/jobs/1</link>"
                "</item></channel></rss>"
            ),
        }

    def _response(self, url):
        import httpx

        request = httpx.Request("GET", url)
        self.assertEqual(request.url.host, "employer.example")
        body = self._page().get(str(url))
        if body is None:
            return httpx.Response(404, request=request)
        return httpx.Response(200, text=body, request=request)

    def _run_worker(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.triggers import queue_company_discovery
        from workers.tasks import execute_operation

        queued = queue_company_discovery(
            self.store,
            {"company_name": "Employer Example", "company_website": self.ORIGIN + "/"},
            "USER_ADDED_COMPANY", "fixture", public=True,
        )
        self.assertEqual(queued["status"], "QUEUED", queued)

        def serve(_client, url, deadline):
            return self._response(url)

        with patch.object(PublicCompanyClient, "_request_once", serve):
            outcome = execute_operation(queued["operation_id"])
        self.assertEqual(outcome["status"], "COMPLETED", outcome)
        return queued["company_id"]

    def _workspace(self, client, profile_id="fixture"):
        response = client.get(
            f"/profiles/{profile_id}/companies/{self.company_id}/workspace")
        return response

    def test_worker_candidate_is_ranked_for_owner_but_never_verified_or_acquired(self):
        from services.company_discovery.domains import resolve_verified_company_domain

        self.company_id = self._run_worker()
        with self.store.engine.connect() as connection:
            rows = list(connection.execute(select(m.company_domains).where(
                m.company_domains.c.company_id == self.company_id)).mappings())
            company_domain = connection.execute(select(m.companies.c.domain).where(
                m.companies.c.id == self.company_id)).scalar_one()
            acquisitions = list(connection.execute(select(m.audit.c.id).where(
                m.audit.c.action == "COMPANY_DOMAIN_ACQUIRED")).scalars())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["domain"], "employer.example")
        self.assertEqual(rows[0]["verification_method"], "CANDIDATE_DOMAIN_UNVERIFIED")
        self.assertFalse(rows[0]["verified"])
        self.assertEqual(company_domain, "")
        self.assertEqual(acquisitions, [])
        self.assertEqual(
            resolve_verified_company_domain(self.store, self.company_id)["status"],
            "NOT_FOUND",
        )

        response = self._workspace(self.client)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["domains"], [])
        self.assertEqual(
            [row["domain"] for row in body["candidate_domains"]],
            ["employer.example"],
        )
        self.assertEqual(
            body["candidate_domains"][0]["verification_method"],
            "CANDIDATE_DOMAIN_UNVERIFIED",
        )
        self.assertFalse(body["candidate_domains"][0]["verified"])
        foreign = self._workspace(self.client, "unassociated")
        self.assertEqual(foreign.status_code, 404, foreign.text)
        self.assertNotIn("candidate_domains", foreign.text)

    def test_worker_candidate_readback_survives_reopen_without_acquisition(self):
        from services.company_discovery.domains import resolve_verified_company_domain
        from services.company_discovery.triggers import queue_company_discovery

        self.company_id = self._run_worker()
        self.client.close()
        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            with TestClient(create_app(
                    reopened, "", self.root, operation_mode="PERSONAL")) as client:
                response = self._workspace(client)
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["domains"], [])
            self.assertEqual(
                [row["domain"] for row in body["candidate_domains"]],
                ["employer.example"],
            )
            self.assertEqual(
                resolve_verified_company_domain(reopened, self.company_id)["status"],
                "NOT_FOUND",
            )
            queued = queue_company_discovery(
                reopened, {"company_name": "Employer Example"},
                "USER_ADDED_COMPANY", "fixture",
            )
            self.assertEqual(queued["status"], "ALREADY_MONITORED", queued)
            self.assertIsNone(queued["operation_id"])
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
