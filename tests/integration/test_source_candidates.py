"""Source candidate capture remains passive and profile scoped."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.company_feed import import_company_feed_jobs
from services.source_candidates.catalogue import record_supported_collection, review_candidate
from tests.integration.test_spine import PROFILE


class SourceCandidateCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-source-candidate-")
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'candidate.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Profile",
                                 "email": "other@example.invalid"})
        self.store.save_profile({**PROFILE, "id": "unrelated", "name": "Unrelated Profile",
                                 "email": "unrelated@example.invalid"})
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root,
                                            operation_mode="FIXTURE"))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def _snapshot_candidate_evidence(self):
        tables = (
            m.source_candidates, m.source_candidate_observations,
            m.source_candidate_reviews,
        )
        with self.store.engine.connect() as connection:
            return {
                table.name: [dict(row) for row in connection.execute(
                    select(table).order_by(*table.primary_key.columns),
                ).mappings()]
                for table in tables
            }

    def test_public_list_projects_legacy_private_urls_and_evidence_without_rewriting(self):
        captured = self.client.post("/source-candidates", json={
            "profile_id": "fixture", "request_id": "legacy-readback-fixture",
            "source_url": "https://Referrer.Example.Invalid/Jobs/Origin",
            "application_url": "https://Apply.Example.Invalid/Jobs/Role-1",
            "discovery_origin": "LinkedIn",
            "observed_hops": ["https://Apply.Example.Invalid/Jobs/Hop-1"],
        })
        self.assertEqual(captured.status_code, 201, captured.text)
        candidate_id = captured.json()["candidate"]["id"]
        review_payload = {
            "state": "BLOCKED",
            "site_type": "ATS",
            "reason": "Legacy Review Evidence Keeps Mixed Case",
            "api_feed_evidence_status": "BLOCKED",
            "api_feed_evidence_reference": "https://Docs.Example.Invalid/Feeds/Public",
            "api_feed_evidence_note": "Legacy Evidence Note Keeps Mixed Case",
            "access_terms_note": "Legacy Access Note",
            "capabilities_limits_note": "Legacy Capability Note",
            "expected_value_maintenance_note": "Legacy Value Note",
            "request_id": "legacy-readback-review",
        }
        reviewed = self.client.put(
            f"/profiles/fixture/source-candidates/{candidate_id}/review",
            json=review_payload,
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        other_capture = self.client.post("/source-candidates", json={
            "profile_id": "other", "request_id": "legacy-readback-other",
            "application_url": "https://Other.Example.Invalid/Jobs/Role-Other",
        })
        self.assertEqual(other_capture.status_code, 201, other_capture.text)
        other_id = other_capture.json()["candidate"]["id"]

        mixed_hops = [
            "HTTPS://Apply.Example.Invalid/Hops/Case-Sensitive?token=synthetic-private-token#frag",
            {"state": "UNKNOWN"},
            {
                "state": "UNKNOWN",
                "source_url": "https://private.example.invalid/?token=synthetic-private-token",
            },
            {"state": "SUPPORTED"},
            {"private": "synthetic-private-field"},
            "file:///private/synthetic-private-path",
            None,
            ["https://apply.example.invalid/hops/nested"],
        ]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.source_candidate_observations).where(
                m.source_candidate_observations.c.candidate_id == candidate_id,
            ).values(
                source_url=(
                    "https://Referrer.Example.Invalid/Jobs/Origin"
                    "?token=synthetic-private-token#fragment"
                ),
                application_url=(
                    "https://user:synthetic-private-password@"
                    "Apply.Example.Invalid/Jobs/Role-1"
                ),
                observed_hops=mixed_hops,
            ))
            connection.execute(update(m.source_candidate_reviews).where(
                m.source_candidate_reviews.c.candidate_id == candidate_id,
            ).values(
                api_feed_evidence_reference=(
                    "https://Docs.Example.Invalid/Feeds/Public"
                    "?token=synthetic-private-token#frag"
                ),
            ))
            connection.execute(update(m.source_candidate_observations).where(
                m.source_candidate_observations.c.candidate_id == other_id,
            ).values(
                source_url=(
                    "https://Other.Example.Invalid/Jobs/Origin"
                    "?token=synthetic-private-token"
                ),
                application_url=None,
                observed_hops=["file:///private/synthetic-private-other-hop"],
            ))
        stored_before = self._snapshot_candidate_evidence()

        listed = self.client.get("/source-candidates", params={"profile_id": "fixture"})

        self.assertEqual(listed.status_code, 200, listed.text)
        candidates = listed.json()["candidates"]
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["id"], candidate_id)
        self.assertNotIn("synthetic-private", listed.text)
        observation = candidate["observations"][0]
        self.assertEqual(observation["source_url"],
                         "https://referrer.example.invalid/Jobs/Origin")
        self.assertIsNone(observation["application_url"])
        self.assertEqual(observation["observed_hops"], [
            "https://apply.example.invalid/Hops/Case-Sensitive",
            {"state": "UNKNOWN"},
        ])
        self.assertEqual(observation["capture_key"],
                         "MANUAL_CAPTURE:legacy-readback-fixture")
        self.assertEqual(observation["discovery_origin"], "LinkedIn")
        history = candidate["review_history"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["api_feed_evidence_reference"],
                         "https://docs.example.invalid/Feeds/Public")
        self.assertEqual(history[0]["reason"], review_payload["reason"])
        self.assertEqual(history[0]["api_feed_evidence_note"],
                         review_payload["api_feed_evidence_note"])
        self.assertEqual(history[0]["access_terms_note"],
                         review_payload["access_terms_note"])
        self.assertEqual(self._snapshot_candidate_evidence(), stored_before)

        isolated = self.client.get("/source-candidates", params={"profile_id": "unrelated"})
        self.assertEqual(isolated.status_code, 200, isolated.text)
        self.assertEqual(isolated.json()["candidates"], [])
        other_listed = self.client.get("/source-candidates", params={"profile_id": "other"})
        self.assertEqual(other_listed.status_code, 200, other_listed.text)
        self.assertNotIn("synthetic-private", other_listed.text)
        other_candidate = other_listed.json()["candidates"][0]
        self.assertEqual(other_candidate["id"], other_id)
        other_observation = other_candidate["observations"][0]
        self.assertEqual(other_observation["source_url"],
                         "https://other.example.invalid/Jobs/Origin")
        self.assertIsNone(other_observation["application_url"])
        self.assertEqual(other_observation["observed_hops"], [])
        self.assertEqual(self._snapshot_candidate_evidence(), stored_before)

    def test_legacy_projection_matches_evaluation_and_mutation_routes(self):
        captured = self.client.post("/source-candidates", json={
            "profile_id": "fixture", "request_id": "compat-legacy-capture",
            "source_url": "https://Referrer.Example.Invalid/Jobs/Origin",
            "application_url": "https://Apply.Example.Invalid/Compatibility/Role",
            "discovery_origin": "Referral",
            "observed_hops": ["https://Apply.Example.Invalid/Compatibility/Hop-1"],
        })
        self.assertEqual(captured.status_code, 201, captured.text)
        candidate_id = captured.json()["candidate"]["id"]
        review_payload = {
            "state": "BLOCKED",
            "site_type": "ATS",
            "reason": "Legacy review evidence for compatibility readback.",
            "api_feed_evidence_status": "BLOCKED",
            "api_feed_evidence_reference": "https://Docs.Example.Invalid/Compatibility/Feed",
            "api_feed_evidence_note": "Legacy evidence note.",
            "access_terms_note": "Legacy terms note.",
            "capabilities_limits_note": "Legacy capability note.",
            "expected_value_maintenance_note": "Legacy value note.",
            "request_id": "compat-legacy-review",
        }
        reviewed = self.client.put(
            f"/profiles/fixture/source-candidates/{candidate_id}/review",
            json=review_payload,
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.source_candidate_observations).where(
                m.source_candidate_observations.c.candidate_id == candidate_id,
            ).values(
                source_url=(
                    "https://Referrer.Example.Invalid/Jobs/Origin"
                    "?token=synthetic-private-token"
                ),
                application_url=None,
                observed_hops=[
                    "https://Apply.Example.Invalid/Compatibility/Hop-1?token=synthetic-private-token",
                    {"state": "UNKNOWN"},
                    "file:///private/synthetic-private-path",
                ],
            ))
            connection.execute(update(m.source_candidate_reviews).where(
                m.source_candidate_reviews.c.candidate_id == candidate_id,
            ).values(
                api_feed_evidence_reference=(
                    "https://Docs.Example.Invalid/Compatibility/Feed"
                    "?token=synthetic-private-token"
                ),
            ))
        stored_before = self._snapshot_candidate_evidence()

        normal = self.client.get("/source-candidates", params={"profile_id": "fixture"})
        evaluation = self.client.get(
            f"/profiles/fixture/source-candidates/{candidate_id}/evaluation")

        self.assertEqual(normal.status_code, 200, normal.text)
        self.assertEqual(evaluation.status_code, 200, evaluation.text)
        self.assertNotIn("synthetic-private", normal.text)
        self.assertNotIn("synthetic-private", evaluation.text)
        normal_candidate = normal.json()["candidates"][0]
        evaluation_body = evaluation.json()
        self.assertEqual(evaluation_body["candidate"], normal_candidate)
        self.assertEqual(evaluation_body["evaluation"],
                         normal_candidate["review_history"][-1])
        self.assertEqual(normal_candidate["observations"][0]["source_url"],
                         "https://referrer.example.invalid/Jobs/Origin")
        self.assertEqual(normal_candidate["observations"][0]["observed_hops"], [
            "https://apply.example.invalid/Compatibility/Hop-1",
            {"state": "UNKNOWN"},
        ])
        self.assertEqual(
            normal_candidate["review_history"][0]["api_feed_evidence_reference"],
            "https://docs.example.invalid/Compatibility/Feed",
        )
        self.assertEqual(self._snapshot_candidate_evidence(), stored_before)

        updated = self.client.put(
            f"/profiles/fixture/source-candidates/{candidate_id}/review",
            json={
                "state": "NEEDS_REVIEW",
                "site_type": "ATS",
                "reason": "Compatibility review update.",
                "api_feed_evidence_status": "UNKNOWN",
                "api_feed_evidence_reference": None,
                "api_feed_evidence_note": "No documented feed.",
                "access_terms_note": "Terms remain unknown.",
                "capabilities_limits_note": "Collection remains disabled.",
                "expected_value_maintenance_note": "Value remains unknown.",
                "request_id": "compat-legacy-review-2",
            },
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertNotIn("synthetic-private", updated.text)
        updated_body = updated.json()
        self.assertEqual(updated_body["observations"][0]["source_url"],
                         "https://referrer.example.invalid/Jobs/Origin")
        self.assertEqual(updated_body["observations"][0]["observed_hops"], [
            "https://apply.example.invalid/Compatibility/Hop-1",
            {"state": "UNKNOWN"},
        ])
        self.assertEqual(
            updated_body["review_history"][0]["api_feed_evidence_reference"],
            "https://docs.example.invalid/Compatibility/Feed",
        )
        legacy_rows = self._snapshot_candidate_evidence()
        self.assertEqual(legacy_rows[m.source_candidate_observations.name][0]
                         ["source_url"],
                         stored_before[m.source_candidate_observations.name][0]
                         ["source_url"])
        legacy_review = next(
            row for row in legacy_rows[m.source_candidate_reviews.name]
            if row["reason"] == review_payload["reason"]
        )
        stored_legacy_review = next(
            row for row in stored_before[m.source_candidate_reviews.name]
            if row["reason"] == review_payload["reason"]
        )
        self.assertEqual(legacy_review["api_feed_evidence_reference"],
                         stored_legacy_review["api_feed_evidence_reference"])

        second_capture = self.client.post("/source-candidates", json={
            "profile_id": "fixture", "request_id": "compat-new-capture",
            "source_url": "https://Second.Example.Invalid/Jobs/Origin",
            "application_url": "https://Apply.Example.Invalid/Compatibility/Role",
            "discovery_origin": "Referral",
            "observed_hops": ["https://Apply.Example.Invalid/Compatibility/Hop-2"],
        })
        self.assertEqual(second_capture.status_code, 201, second_capture.text)
        self.assertNotIn("synthetic-private", second_capture.text)
        second_candidate = second_capture.json()["candidate"]
        self.assertEqual(len(second_candidate["observations"]), 2)
        legacy_observation = next(
            row for row in second_candidate["observations"]
            if row["capture_key"] == "MANUAL_CAPTURE:compat-legacy-capture"
        )
        self.assertEqual(legacy_observation["source_url"],
                         "https://referrer.example.invalid/Jobs/Origin")
        self.assertIsNone(legacy_observation["application_url"])
        self.assertEqual(legacy_observation["observed_hops"], [
            "https://apply.example.invalid/Compatibility/Hop-1",
            {"state": "UNKNOWN"},
        ])
        self.assertEqual(
            second_candidate["review_history"][0]["api_feed_evidence_reference"],
            "https://docs.example.invalid/Compatibility/Feed",
        )
        stored_after_captures = self._snapshot_candidate_evidence()
        stored_legacy_observation = next(
            row for row in stored_after_captures[m.source_candidate_observations.name]
            if row["capture_key"] == "MANUAL_CAPTURE:compat-legacy-capture"
        )
        self.assertIn("synthetic-private-token",
                      stored_legacy_observation["source_url"])
        self.assertIsNone(stored_legacy_observation["application_url"])
        self.assertEqual(stored_legacy_observation["observed_hops"], [
            "https://Apply.Example.Invalid/Compatibility/Hop-1?token=synthetic-private-token",
            {"state": "UNKNOWN"},
            "file:///private/synthetic-private-path",
        ])

    def test_manual_capture_catalogues_destination_without_overwriting_reported_origin(self):
        payload = {
            "profile_id": "fixture",
            "request_id": "source-candidate-manual-1",
            "title": "Systems Administrator",
            "company": "Example Employer",
            "description": "Maintain Linux infrastructure.",
            "reference_url": "https://www.linkedin.com/jobs/view/123?tracking=private-token",
            "application_url": "https://talenthop.com/apply/role-123?session=private-token#form",
            "source_details": {"discovery_origin": "LinkedIn"},
        }
        captured = self.client.post("/jobs/manual", json=payload)
        self.assertEqual(captured.status_code, 201, captured.text)

        listed = self.client.get("/source-candidates", params={"profile_id": "fixture"})

        self.assertEqual(listed.status_code, 200, listed.text)
        candidates = listed.json()["candidates"]
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["domain"], "talenthop.com")
        self.assertEqual(candidate["state"], "NEEDS_REVIEW")
        self.assertFalse(candidate["collection_enabled"])
        observation = candidate["observations"][0]
        self.assertIsNone(observation["posting_id"])
        self.assertEqual(observation["discovery_origin"], "LinkedIn")
        self.assertEqual(observation["origin_attribution"], "USER_REPORTED")
        self.assertEqual(observation["application_url"], "https://talenthop.com/apply/role-123")
        self.assertNotIn("private-token", str(candidate))

        replay = self.client.post("/jobs/manual", json=payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        reread = self.client.get("/source-candidates", params={"profile_id": "fixture"})
        self.assertEqual(len(reread.json()["candidates"]), 1)
        self.assertEqual(len(reread.json()["candidates"][0]["observations"]), 1)
        isolated = self.client.get("/source-candidates", params={"profile_id": "other"})
        self.assertEqual(isolated.status_code, 200, isolated.text)
        self.assertEqual(isolated.json()["candidates"], [])

    def test_malformed_nested_hop_metadata_stays_one_explicit_unknown(self):
        response = self.client.post("/jobs/manual", json={
            "profile_id": "fixture", "request_id": "malformed-source-hops",
            "title": "Unknown role", "company": "Unknown employer",
            "description": "Details were unavailable.",
            "application_url": "https://apply.example.invalid/role",
            "source_details": {"observed_hops": "untrusted non-list metadata"},
        })
        self.assertEqual(response.status_code, 201, response.text)
        candidates = self.client.get("/source-candidates", params={"profile_id": "fixture"}).json()["candidates"]
        self.assertEqual(candidates[0]["observations"][0]["observed_hops"], [{"state": "UNKNOWN"}])

    def test_url_only_report_creates_profile_scoped_candidate_without_job_metadata(self):
        payload = {
            "profile_id": "fixture", "request_id": "url-only-source-report",
            "application_url": "https://www.talenthop.com/apply/role?session=private-token",
            "discovery_origin": "LinkedIn", "observed_hops": [],
        }
        captured = self.client.post("/source-candidates", json=payload)
        self.assertEqual(captured.status_code, 201, captured.text)
        candidate = captured.json()["candidate"]
        self.assertEqual(candidate["domain"], "talenthop.com")
        observation = candidate["observations"][0]
        self.assertIsNone(observation["job_id"])
        self.assertIsNone(observation["application_id"])
        self.assertEqual(observation["discovery_origin"], "LinkedIn")
        self.assertEqual(observation["observed_hops"], [{"state": "UNKNOWN"}])
        self.assertNotIn("private-token", str(candidate))
        replay = self.client.post("/source-candidates", json=payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        conflict = self.client.post("/source-candidates", json={
            **payload, "application_url": "https://different-provider.invalid/role",
        })
        self.assertEqual(conflict.status_code, 409, conflict.text)
        reread = self.client.get("/source-candidates", params={"profile_id": "fixture"})
        self.assertEqual(len(reread.json()["candidates"][0]["observations"]), 1)

    def test_unparseable_optional_urls_preserve_valid_passive_capture(self):
        invalid_urls = ("https://[broken", "https://[not-ipv6]/job",
                        "https://example.invalid\uff0fprivate-token/job")
        valid_url = "https://talenthop.com/apply/role?session=private-token"
        for index, invalid_url in enumerate(invalid_urls):
            for field in ("observed_hops", "source_url", "application_url"):
                with self.subTest(invalid_url=invalid_url, field=field):
                    payload = {
                        "profile_id": "fixture", "request_id": f"malformed-{index}-{field}",
                        "discovery_origin": "LinkedIn", "application_url": valid_url,
                    }
                    if field == "observed_hops":
                        payload[field] = ["https://linkedin.com/jobs/123", invalid_url]
                    else:
                        payload[field] = invalid_url
                        if field == "application_url":
                            payload["source_url"] = valid_url
                    with patch("socket.create_connection", side_effect=AssertionError("network forbidden")):
                        captured = self.client.post("/source-candidates", json=payload)
                        self.assertEqual(captured.status_code, 201, captured.text)
                        replay = self.client.post("/source-candidates", json=payload)
                        self.assertEqual(replay.status_code, 200, replay.text)
                    candidate = captured.json()["candidate"]
                    self.assertEqual(candidate["domain"], "talenthop.com")
                    self.assertFalse(candidate["collection_enabled"])
                    self.assertEqual(candidate["state"], "NEEDS_REVIEW")
                    self.assertNotIn("private-token", str(candidate))
                    observation = next(row for row in candidate["observations"]
                                       if row["capture_key"] == "MANUAL_CAPTURE:" + payload["request_id"])
                    self.assertEqual(observation["discovery_origin"], "LinkedIn")
                    self.assertEqual(observation["origin_attribution"], "USER_REPORTED")
                    self.assertIsNone(observation["job_id"])
                    self.assertIsNone(observation["application_id"])
                    if field == "observed_hops":
                        self.assertEqual(observation[field], ["https://linkedin.com/jobs/123",
                                                              {"state": "UNKNOWN"}])
                    else:
                        self.assertIsNone(observation[field])
                    self.assertEqual(replay.json()["candidate"], candidate)
        self.store.engine.dispose()
        reread = self.client.get("/source-candidates", params={"profile_id": "fixture"})
        self.assertEqual(reread.status_code, 200, reread.text)
        self.assertEqual(len(reread.json()["candidates"][0]["observations"]), 9)
        isolated = self.client.get("/source-candidates", params={"profile_id": "other"})
        self.assertEqual(isolated.json()["candidates"], [])

    def test_unparseable_only_source_report_is_rejected_without_records(self):
        response = self.client.post("/source-candidates", json={
            "profile_id": "fixture", "request_id": "invalid-only",
            "source_url": "https://[broken", "application_url": "https://[not-ipv6]/job",
        })
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"], "A valid HTTP or HTTPS source URL is required")
        listed = self.client.get("/source-candidates", params={"profile_id": "fixture"})
        self.assertEqual(listed.json()["candidates"], [])

    def test_supported_feed_import_catalogues_external_application_origin_idempotently(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "catalogue-feed-employer", "name": "Feed Employer",
                "domain": "employer.example",
            })
        endpoint = "https://employer.example/jobs.json"
        source = upsert_company_job_source(
            self.store, company_id="catalogue-feed-employer", provider="rss",
            tenant_identifier="feed-board", public_api_url=endpoint,
            collection_strategy="PUBLIC_JSON",
        )
        items = [{
            "id": "role-1", "title": "Systems Administrator",
            "description": "Maintain synthetic Linux infrastructure.",
            "url": "https://jobs.example-ats.invalid/apply/role-1?session=private-token",
        }]

        def fail_receipt(_connection):
            raise RuntimeError("synthetic feed import rollback")

        with self.assertRaisesRegex(RuntimeError, "synthetic feed import rollback"):
            import_company_feed_jobs(
                self.store, company_id="catalogue-feed-employer", source_id=source["id"],
                provider="rss", tenant="feed-board", endpoint=endpoint,
                strategy="PUBLIC_JSON", items=items, profile_id="fixture",
                extra_profile_ids=("other",), import_receipt=fail_receipt,
            )
        rolled_back = self.client.get(
            "/source-candidates", params={"profile_id": "fixture"}).json()["candidates"]
        self.assertEqual(rolled_back, [])

        imported = import_company_feed_jobs(
            self.store, company_id="catalogue-feed-employer", source_id=source["id"],
            provider="rss", tenant="feed-board", endpoint=endpoint,
            strategy="PUBLIC_JSON", items=items, profile_id="fixture",
            extra_profile_ids=("other",),
        )
        self.assertEqual(imported, 1)
        with self.store.engine.connect() as connection:
            persisted_postings = connection.execute(select(m.postings).where(
                m.postings.c.source == "company-feed:" + source["id"],
                m.postings.c.source_job_id == identity(
                    "company-feed:" + source["id"], "role-1"),
            )).mappings().all()
        self.assertEqual(len(persisted_postings), 1)
        persisted_posting = dict(persisted_postings[0])
        with self.assertRaisesRegex(ValueError, "SOURCE_CANDIDATE_POSTING_BINDING_INVALID"):
            with self.store.engine.begin() as connection:
                record_supported_collection(
                    connection, profile_id="fixture", request_id="wrong-posting-job-pair",
                    job_id="not-the-posting-job", posting_id=persisted_posting["id"],
                    source_url=endpoint,
                    application_url=persisted_posting["application_url"],
                )

        # Model an observation written before posting_id existed. Its original
        # deterministic request ID must remain untouched; the v2 producer key
        # appends a separately bound observation on the next feed replay.
        with self.store.engine.begin() as connection:
            for profile_id in ("fixture", "other"):
                new_request_id = identity(
                    "supported-feed-source-capture-v2", source["id"],
                    persisted_posting["job_id"], persisted_posting["id"],
                    persisted_posting["application_url"],
                )
                removed = connection.execute(delete(m.source_candidate_observations).where(
                    m.source_candidate_observations.c.profile_id == profile_id,
                    m.source_candidate_observations.c.capture_key ==
                        "SUPPORTED_COLLECTION:" + new_request_id,
                ))
                self.assertEqual(removed.rowcount, 1)
                legacy_request_id = identity(
                    "supported-feed-source-capture", source["id"],
                    persisted_posting["id"], persisted_posting["application_url"],
                )
                record_supported_collection(
                    connection, profile_id=profile_id, request_id=legacy_request_id,
                    job_id=persisted_posting["job_id"], source_url=endpoint,
                    application_url=persisted_posting["application_url"],
                )

        upgraded = import_company_feed_jobs(
            self.store, company_id="catalogue-feed-employer", source_id=source["id"],
            provider="rss", tenant="feed-board", endpoint=endpoint,
            strategy="PUBLIC_JSON", items=items, profile_id="fixture",
            extra_profile_ids=("other",),
        )
        replayed = import_company_feed_jobs(
            self.store, company_id="catalogue-feed-employer", source_id=source["id"],
            provider="rss", tenant="feed-board", endpoint=endpoint,
            strategy="PUBLIC_JSON", items=items, profile_id="fixture",
            extra_profile_ids=("other",),
        )
        self.assertEqual(upgraded, 1)
        self.assertEqual(replayed, 1)
        fixture_candidates = self.client.get(
            "/source-candidates", params={"profile_id": "fixture"}).json()["candidates"]
        other_candidates = self.client.get(
            "/source-candidates", params={"profile_id": "other"}).json()["candidates"]
        self.assertEqual(len(fixture_candidates), 1)
        self.assertEqual(len(other_candidates), 1)
        for candidate in (*fixture_candidates, *other_candidates):
            self.assertEqual(candidate["domain"], "jobs.example-ats.invalid")
            self.assertFalse(candidate["collection_enabled"])
            self.assertEqual(len(candidate["observations"]), 2)
            legacy = next(row for row in candidate["observations"]
                          if row["capture_key"].startswith(
                              "SUPPORTED_COLLECTION:" + identity(
                                  "supported-feed-source-capture", source["id"],
                                  persisted_posting["id"], persisted_posting["application_url"],
                              )))
            observation = next(row for row in candidate["observations"]
                               if row["capture_key"].startswith(
                                   "SUPPORTED_COLLECTION:" + identity(
                                       "supported-feed-source-capture-v2", source["id"],
                                       persisted_posting["job_id"], persisted_posting["id"],
                                       persisted_posting["application_url"],
                                   )))
            self.assertIsNone(legacy["posting_id"])
            self.assertEqual(observation["posting_id"], persisted_posting["id"])
            self.assertEqual(observation["job_id"], persisted_posting["job_id"])
            self.assertEqual(observation["capture_method"], "SUPPORTED_COLLECTION")
            self.assertEqual(observation["origin_attribution"], "UNKNOWN")
            self.assertIsNone(observation["discovery_origin"])
            self.assertEqual(observation["evidence_status"], "PARTIAL")
            self.assertEqual(observation["source_url"], endpoint)
            self.assertEqual(observation["application_url"],
                             "https://jobs.example-ats.invalid/apply/role-1")
            self.assertEqual(observation["observed_hops"], [{"state": "UNKNOWN"}])
            self.assertNotIn("private-token", str(candidate))
        self.assertIsNotNone(fixture_candidates[0]["observations"][0]["job_id"])
        isolated = self.client.get("/source-candidates", params={"profile_id": "unrelated"})
        self.assertEqual(isolated.status_code, 200, isolated.text)
        self.assertEqual(isolated.json()["candidates"], [])
        self.assertEqual(self.store.count("source_candidates"), 2)

        # Reopen the durable Store before evaluating and queueing a local
        # profile-scoped review task against the exact captured candidate ID.
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        owner_candidate_id = fixture_candidates[0]["id"]
        evaluation_url = (
            f"/profiles/fixture/source-candidates/{owner_candidate_id}/evaluation"
        )
        review_payload = {
            "state": "INTEGRATION_QUEUED",
            "site_type": "JOB_BOARD",
            "reason": "Queue a bounded local review for this captured posting candidate.",
            "api_feed_evidence_status": "UNKNOWN",
            "api_feed_evidence_reference": None,
            "api_feed_evidence_note": "Only synthetic feed evidence is available.",
            "access_terms_note": "Terms have not been independently verified.",
            "capabilities_limits_note": "No collection or provider action is enabled.",
            "expected_value_maintenance_note": "Expected value remains unmeasured.",
            "request_id": "synthetic-assertion-517",
        }
        queued = self.client.put(evaluation_url, json=review_payload)
        self.assertEqual(queued.status_code, 200, queued.text)
        queued_body = queued.json()
        self.assertEqual(queued_body["profile_id"], "fixture")
        self.assertEqual(queued_body["candidate_id"], owner_candidate_id)
        self.assertEqual(queued_body["candidate"]["state"], "INTEGRATION_QUEUED")
        self.assertFalse(queued_body["candidate"]["collection_enabled"])
        self.assertIsNone(queued_body["candidate"]["integration_issue"])
        linked_after_reopen = next(
            row for row in queued_body["candidate"]["observations"]
            if row["posting_id"] == persisted_posting["id"]
        )
        self.assertEqual(linked_after_reopen["job_id"], persisted_posting["job_id"])
        self.assertEqual(queued_body["evaluation"]["reason"], review_payload["reason"])
        self.assertEqual(queued_body["evaluation"]["api_feed_evidence_note"],
                         review_payload["api_feed_evidence_note"])
        self.assertEqual(len(queued_body["candidate"]["review_history"]), 1)

        replay = self.client.put(evaluation_url, json=review_payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["evaluation"], queued_body["evaluation"])
        self.assertEqual(len(replay.json()["candidate"]["review_history"]), 1)
        hidden_owner_candidate = self.client.put(
            f"/profiles/other/source-candidates/{owner_candidate_id}/evaluation",
            json={
                **review_payload,
                "state": "REJECTED",
                "reason": "A different profile cannot mutate the owner candidate.",
                "request_id": "foreign-profile-517",
            },
        )
        self.assertEqual(hidden_owner_candidate.status_code, 404)
        owner_readback = self.client.get(evaluation_url)
        self.assertEqual(owner_readback.status_code, 200, owner_readback.text)
        owner_body = owner_readback.json()
        self.assertEqual(owner_body["candidate"]["state"], "INTEGRATION_QUEUED")
        self.assertFalse(owner_body["candidate"]["collection_enabled"])
        self.assertEqual(len(owner_body["candidate"]["review_history"]), 1)
        self.assertEqual(next(
            row for row in owner_body["candidate"]["observations"]
            if row["posting_id"] == persisted_posting["id"]
        )["job_id"], persisted_posting["job_id"])

    def test_supported_feed_does_not_catalogue_its_already_enrolled_employer_origin(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "catalogue-first-party-employer", "name": "Feed Employer",
                "domain": "employer.example",
            })
        endpoint = "https://employer.example/jobs.json"
        source = upsert_company_job_source(
            self.store, company_id="catalogue-first-party-employer", provider="rss",
            tenant_identifier="feed-board", public_api_url=endpoint,
            collection_strategy="PUBLIC_JSON",
        )
        import_company_feed_jobs(
            self.store, company_id="catalogue-first-party-employer", source_id=source["id"],
            provider="rss", tenant="feed-board", endpoint=endpoint,
            strategy="PUBLIC_JSON", profile_id="fixture", items=[{
                "id": "role-2", "title": "Systems Administrator",
                "description": "Maintain synthetic Linux infrastructure.",
                "url": "https://employer.example/jobs/role-2",
            }],
        )

        listed = self.client.get("/source-candidates", params={"profile_id": "fixture"})
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()["candidates"], [])


    def test_external_application_preserves_origin_and_review_history_is_profile_scoped(self):
        payload = {
            "profile_id": "fixture", "request_id": "source-candidate-external-1",
            "company": "Example Employer", "title": "Systems Administrator",
            "source": "BROWSER", "applied_at": "2026-10-06T14:00:00Z",
            "application_url": "https://talenthop.com/apply/role-123?session=private-token",
            "source_url": "https://www.linkedin.com/jobs/view/123?tracking=private-token",
            "discovery_origin": "LinkedIn", "observed_hops": [],
        }
        captured = self.client.post("/applications/external", json=payload)
        self.assertEqual(captured.status_code, 201, captured.text)
        candidate = self.client.get("/source-candidates", params={"profile_id": "fixture"}).json()["candidates"][0]
        observation = candidate["observations"][0]
        self.assertEqual(candidate["domain"], "talenthop.com")
        self.assertEqual(observation["discovery_origin"], "LinkedIn")
        self.assertEqual(observation["origin_attribution"], "USER_REPORTED")
        self.assertEqual(observation["application_id"], captured.json()["application_id"])
        self.assertEqual(observation["job_context"], {
            "id": observation["job_id"],
            "title": "Systems Administrator",
            "company": "Example Employer",
        })
        self.assertEqual(observation["application_context"], {
            "id": observation["application_id"],
            "state": "EXTERNALLY_APPLIED",
        })
        self.assertEqual(observation["observed_hops"], [{"state": "UNKNOWN"}])
        self.assertNotIn("private-token", str(candidate))

        review_payload = {
            "state": "BLOCKED", "site_type": "ATS", "reason": "Read-only inspection was denied; integration is unsupported.",
            "api_feed_evidence_status": "BLOCKED",
            "api_feed_evidence_reference": "https://talenthop.com/api/jobs?token=private-token",
            "api_feed_evidence_note": "The documented job endpoint returned an access denial during prior read-only inspection.",
            "access_terms_note": "Terms and automated access permission have not been verified.",
            "capabilities_limits_note": "No public job feed is currently evidenced; application destination only.",
            "expected_value_maintenance_note": "Potential value is unknown; maintenance cost cannot be estimated without an authorized feed.",
            "request_id": "source-candidate-review-1",
        }
        review = self.client.put(f"/profiles/fixture/source-candidates/{candidate['id']}/review", json=review_payload)
        self.assertEqual(review.status_code, 200, review.text)
        reread = self.client.get("/source-candidates", params={"profile_id": "fixture"}).json()["candidates"][0]
        self.assertEqual(reread["state"], "BLOCKED")
        self.assertEqual(reread["site_type"], "ATS")
        self.assertEqual(reread["review_history"][0]["site_type"], "ATS")
        history = reread["review_history"][0]
        self.assertEqual(history["api_feed_evidence_status"], "BLOCKED")
        self.assertEqual(history["api_feed_evidence_reference"], "https://talenthop.com/api/jobs")
        self.assertIn("access denial", history["api_feed_evidence_note"])
        self.assertIn("not been verified", history["access_terms_note"])
        self.assertIn("No public job feed", history["capabilities_limits_note"])
        self.assertIn("unknown", history["expected_value_maintenance_note"])
        self.assertEqual(history["profile_id"], "fixture")
        self.assertFalse(reread["collection_enabled"])
        self.assertEqual(len(reread["review_history"]), 1)
        changed_replay = self.client.put(f"/profiles/fixture/source-candidates/{candidate['id']}/review", json={
            **review_payload, "api_feed_evidence_note": "Different content with the same request id.",
        })
        self.assertEqual(changed_replay.status_code, 409, changed_replay.text)
        invalid_evidence = self.client.put(f"/profiles/fixture/source-candidates/{candidate['id']}/review", json={
            "state": "NEEDS_REVIEW", "site_type": "UNKNOWN", "reason": "Evidence state requires detail.",
            "api_feed_evidence_status": "PUBLIC_DOCUMENTED", "api_feed_evidence_note": "documented feed",
            "access_terms_note": "not checked", "capabilities_limits_note": "unknown",
            "expected_value_maintenance_note": "unknown", "request_id": "source-candidate-invalid-evidence",
        })
        self.assertEqual(invalid_evidence.status_code, 422, invalid_evidence.text)
        documented = self.client.put(f"/profiles/fixture/source-candidates/{candidate['id']}/review", json={
            "state": "NEEDS_REVIEW", "site_type": "JOB_BOARD", "reason": "Public documentation reviewed.",
            "api_feed_evidence_status": "PUBLIC_DOCUMENTED",
            "api_feed_evidence_reference": "https://docs.example.invalid/jobs?token=public-reference-token",
            "api_feed_evidence_note": "Documentation describes a public JSON endpoint.",
            "access_terms_note": "Documented terms permit public read access.",
            "capabilities_limits_note": "Provides title, company, location, and application URL.",
            "expected_value_maintenance_note": "High expected value; maintenance is moderate.",
            "request_id": "source-candidate-review-2",
        })
        self.assertEqual(documented.status_code, 200, documented.text)
        history = documented.json()["review_history"]
        self.assertEqual(len(history), 2)
        latest = history[-1]
        self.assertEqual(latest["api_feed_evidence_status"], "PUBLIC_DOCUMENTED")
        self.assertEqual(latest["api_feed_evidence_reference"], "https://docs.example.invalid/jobs")
        self.assertNotIn("public-reference-token", str(history))
        hidden = self.client.put(f"/profiles/other/source-candidates/{candidate['id']}/review", json={
            "state": "REJECTED", "reason": "Foreign profile", "site_type": "ATS",
            "api_feed_evidence_status": "UNKNOWN", "api_feed_evidence_reference": None,
            "api_feed_evidence_note": "not reviewed",
            "access_terms_note": "unknown", "capabilities_limits_note": "unknown",
            "expected_value_maintenance_note": "unknown", "request_id": "foreign-review",
        })
        self.assertEqual(hidden.status_code, 404)

        replay = self.client.post("/applications/external", json=payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        reread = self.client.get("/source-candidates", params={"profile_id": "fixture"}).json()["candidates"][0]
        self.assertEqual(len(reread["observations"]), 1)
        self.assertEqual(len(reread["review_history"]), 2)

    def test_queued_review_links_existing_issue_with_unverified_provenance_and_replay(self):
        captured = self.client.post("/source-candidates", json={
            "profile_id": "fixture", "request_id": "issue-link-candidate",
            "source_url": "https://candidate.example.invalid/jobs/123",
        })
        self.assertEqual(captured.status_code, 201, captured.text)
        candidate_id = captured.json()["candidate"]["id"]
        url = f"/profiles/fixture/source-candidates/{candidate_id}/review"
        payload = {
            "state": "INTEGRATION_QUEUED", "site_type": "JOB_BOARD",
            "reason": "Existing provider issue tracks a compliant adapter evaluation.",
            "api_feed_evidence_status": "PUBLIC_DOCUMENTED",
            "api_feed_evidence_reference": "https://docs.example.invalid/jobs",
            "api_feed_evidence_note": "A documented public listing feed is available.",
            "access_terms_note": "The published terms permit read-only feed use.",
            "capabilities_limits_note": "Listings are public; application submission is unsupported.",
            "expected_value_maintenance_note": "The source is relevant and feed maintenance is bounded.",
            "integration_issue": 302,
            "request_id": "issue-link-review-1",
        }

        queued = self.client.put(url, json=payload)

        self.assertEqual(queued.status_code, 200, queued.text)
        candidate = queued.json()
        self.assertEqual(candidate["state"], "INTEGRATION_QUEUED")
        self.assertEqual(candidate["integration_issue"], 302)
        self.assertEqual(candidate["integration_issue_status"], "USER_SUPPLIED_UNVERIFIED")
        self.assertFalse(candidate["collection_enabled"])
        self.assertEqual(candidate["review_history"][0]["integration_issue"], 302)
        self.assertEqual(candidate["review_history"][0]["integration_issue_status"],
                         "USER_SUPPLIED_UNVERIFIED")

        replay = self.client.put(url, json=payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(len(replay.json()["review_history"]), 1)
        conflicting_replay = self.client.put(url, json={**payload, "integration_issue": 318})
        self.assertEqual(conflicting_replay.status_code, 409, conflicting_replay.text)

        non_queued = self.client.put(url, json={
            **payload, "state": "NEEDS_REVIEW", "integration_issue": 304,
            "request_id": "issue-link-non-queued",
        })
        self.assertEqual(non_queued.status_code, 422, non_queued.text)
        invalid_reference = self.client.put(url, json={
            **payload, "integration_issue": 0, "request_id": "issue-link-invalid",
        })
        self.assertEqual(invalid_reference.status_code, 422, invalid_reference.text)
        boolean_reference = self.client.put(url, json={
            **payload, "integration_issue": True, "request_id": "issue-link-boolean",
        })
        self.assertEqual(boolean_reference.status_code, 422, boolean_reference.text)
        oversized_reference = self.client.put(url, json={
            **payload, "integration_issue": 2147483648,
            "request_id": "issue-link-oversized",
        })
        self.assertEqual(oversized_reference.status_code, 422, oversized_reference.text)

        foreign_profile = self.client.put(
            f"/profiles/other/source-candidates/{candidate_id}/review", json=payload)
        self.assertEqual(foreign_profile.status_code, 404, foreign_profile.text)

        needs_review = self.client.put(url, json={
            **payload, "state": "NEEDS_REVIEW", "integration_issue": None,
            "request_id": "issue-link-review-2",
        })
        self.assertEqual(needs_review.status_code, 200, needs_review.text)
        latest = needs_review.json()
        self.assertIsNone(latest["integration_issue"])
        self.assertEqual(latest["integration_issue_status"], "NOT_LINKED")
        self.assertEqual(latest["review_history"][0]["integration_issue"], 302)
        self.assertEqual(latest["review_history"][1]["integration_issue"], None)
        self.assertFalse(latest["collection_enabled"])
        old_replay = self.client.put(url, json=payload)
        self.assertEqual(old_replay.status_code, 200, old_replay.text)
        self.assertEqual(old_replay.json()["review_history"][0]["integration_issue"], 302)

    def test_integration_queue_creates_local_task_without_issue(self):
        captured = self.client.post("/source-candidates", json={
            "profile_id": "fixture", "request_id": "queue-requires-issue",
            "source_url": "https://candidate.example.invalid/jobs/123",
        })
        self.assertEqual(captured.status_code, 201, captured.text)
        candidate_id = captured.json()["candidate"]["id"]
        payload = {
            "state": "INTEGRATION_QUEUED", "site_type": "JOB_BOARD",
            "reason": "A source review is ready for an existing integration task.",
            "api_feed_evidence_status": "UNKNOWN", "api_feed_evidence_reference": None,
            "api_feed_evidence_note": "Public API or feed is not verified.",
            "access_terms_note": "Terms are not verified.",
            "capabilities_limits_note": "Collection capability is unknown.",
            "expected_value_maintenance_note": "Value and maintenance are unknown.",
            "integration_issue": None, "request_id": "queue-without-issue",
        }

        response = self.client.put(
            f"/profiles/fixture/source-candidates/{candidate_id}/review", json=payload)

        self.assertEqual(response.status_code, 200, response.text)
        candidate = response.json()
        self.assertEqual(candidate["state"], "INTEGRATION_QUEUED")
        self.assertEqual(candidate["id"], candidate_id)
        self.assertIsNone(candidate["integration_issue"])
        self.assertEqual(len(candidate["review_history"]), 1)
        self.assertEqual(candidate["review_history"][0]["state"], "INTEGRATION_QUEUED")
        self.assertIsNone(candidate["review_history"][0]["integration_issue"])
        self.assertFalse(candidate["collection_enabled"])
        replay = self.client.put(
            f"/profiles/fixture/source-candidates/{candidate_id}/review", json=payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(len(replay.json()["review_history"]), 1)

    def test_source_review_service_returns_profile_scoped_local_task(self):
        captured = self.client.post("/source-candidates", json={
            "profile_id": "fixture", "request_id": "service-queue-requires-issue",
            "source_url": "https://candidate.example.invalid/jobs/124",
        })
        candidate_id = captured.json()["candidate"]["id"]

        candidate = review_candidate(
            self.store, "fixture", candidate_id, "INTEGRATION_QUEUED", "JOB_BOARD",
            "Queue a local bounded source review task.", "service-queue-without-issue",
            "UNKNOWN", None, "Public API or feed is not verified.",
            "Terms are not verified.", "Collection capability is unknown.",
            "Value and maintenance are unknown.", None,
        )

        self.assertEqual(candidate["state"], "INTEGRATION_QUEUED")
        self.assertIsNone(candidate["integration_issue"])
        self.assertFalse(candidate["collection_enabled"])
        self.assertEqual(len(candidate["review_history"]), 1)


class SourceCandidateIssueLinkMigrationTests(unittest.TestCase):
    def _config(self, url):
        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        return config

    def test_upgrade_preserves_legacy_history_and_references_and_guards_downgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{(Path(directory) / 'legacy.db').as_posix()}"
            config = self._config(url)
            engine = create_engine(url)
            try:
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, "e2a4c9d0b721")
                    with engine.begin() as connection:
                        connection.execute(m.profiles.insert().values(
                            id="profile", name="Synthetic", email="synthetic@example.test", version="v1"))
                        connection.execute(m.source_candidates.insert().values(
                            id="candidate", profile_id="profile", domain="jobs.example.test",
                            display_name="Jobs", first_seen_at="2026-10-08T00:00:00Z",
                            last_seen_at="2026-10-08T00:00:00Z", collection_enabled=False))
                        connection.execute(m.source_candidate_reviews.insert().values(
                            id="legacy-review", candidate_id="candidate", profile_id="profile",
                            state="INTEGRATION_QUEUED", site_type="JOB_BOARD",
                            reason="Legacy review", api_feed_evidence_status="UNKNOWN",
                            api_feed_evidence_reference=None, api_feed_evidence_note="Unknown",
                            access_terms_note="Unknown", capabilities_limits_note="Unknown",
                            expected_value_maintenance_note="Unknown",
                            reviewed_at="2026-10-08T00:00:00Z"))
                    command.upgrade(config, "head")
                    with engine.connect() as connection:
                        legacy = connection.execute(select(m.source_candidate_reviews)).mappings().one()
                        self.assertIsNone(legacy["integration_issue"])
                    with engine.begin() as connection:
                        connection.execute(m.source_candidate_reviews.insert().values(
                            id="linked-review", candidate_id="candidate", profile_id="profile",
                            state="INTEGRATION_QUEUED", site_type="JOB_BOARD",
                            reason="Linked review", api_feed_evidence_status="UNKNOWN",
                            api_feed_evidence_reference=None, api_feed_evidence_note="Unknown",
                            access_terms_note="Unknown", capabilities_limits_note="Unknown",
                            expected_value_maintenance_note="Unknown", integration_issue=302,
                            reviewed_at="2026-10-08T00:01:00Z"))
                    with self.assertRaisesRegex(RuntimeError, "Refusing to discard source-candidate provider issue references"):
                        command.downgrade(config, "e2a4c9d0b721")
                    with engine.connect() as connection:
                        linked = connection.execute(select(m.source_candidate_reviews).where(
                            m.source_candidate_reviews.c.id == "linked-review")).mappings().one()
                        self.assertEqual(linked["integration_issue"], 302)
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
