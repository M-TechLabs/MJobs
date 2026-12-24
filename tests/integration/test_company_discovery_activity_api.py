"""Connected API acceptance for safe company discovery activity readback."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.domains import record_company_domain
from services.discovery.sources.collect import collect_source, configure_source
from tests.integration.test_greenhouse import RAW
from tests.integration.test_spine import PROFILE


class CompanyDiscoveryActivityApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-company-activity-api-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'activity.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Profile",
                                 "email": "other@example.invalid"})
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "activity-company-a", "name": "Acme Systems", "domain": "",
            })
            upsert(connection, m.companies, {
                "id": "activity-company-b", "name": "Northstar Labs", "domain": "",
            })
            connection.execute(m.audit.insert(), [
                {
                    "id": "activity-a-discovered", "entity_id": "fixture",
                    "action": "COMPANY_DISCOVERED", "timestamp": "2026-10-08T09:00:00+00:00",
                    "payload": {"company_id": "activity-company-a",
                                "raw_payload": "SYNTHETIC_DISCOVERY_RAW_SECRET",
                                "source_url": "https://private-source.invalid/feed",
                                "imported_count": None, "matched_profile_count": None},
                },
                {
                    "id": "activity-a-enrolled", "entity_id": "fixture",
                    "action": "COMPANY_SOURCE_ENROLLED", "timestamp": "2026-10-08T09:05:00+00:00",
                    "payload": {"company_id": "activity-company-a",
                                "company_source_id": "synthetic-private-source-id",
                                "raw_payload": "SYNTHETIC_DISCOVERY_RAW_SECRET"},
                },
                {
                    "id": "activity-b-discovered", "entity_id": "fixture",
                    "action": "COMPANY_DISCOVERED", "timestamp": "2026-10-08T09:10:00+00:00",
                    "payload": {"company_id": "activity-company-b",
                                "raw_payload": "SYNTHETIC_DISCOVERY_RAW_SECRET"},
                },
                {
                    "id": "activity-other-profile", "entity_id": "other",
                    "action": "COMPANY_DISCOVERED", "timestamp": "2026-10-08T09:15:00+00:00",
                    "payload": {"company_id": "activity-company-b",
                                "raw_payload": "OTHER_PROFILE_PRIVATE_SECRET"},
                },
                {
                    "id": "activity-unknown", "entity_id": "fixture",
                    "action": "COMPANY_DISCOVERY_DIAGNOSTIC", "timestamp": "2026-10-08T09:20:00+00:00",
                    "payload": {"company_id": "activity-company-b",
                                "raw_payload": "SYNTHETIC_UNKNOWN_EVENT_SECRET",
                                "imported_count": 777},
                },
            ])
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            operation_mode="PERSONAL"))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def test_profile_activity_is_newest_first_bounded_and_read_back_from_storage(self):
        response = self.client.get("/profiles/fixture/company-discovery/activity?limit=2")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["profile_id"], "fixture")
        events = body["events"]
        self.assertEqual(len(events), 2)
        self.assertEqual(
            [(event["event_type"], event["summary"], event["timestamp"])
             for event in events],
            [
                ("COMPANY_DISCOVERED", "Discovered Northstar Labs", "2026-10-08T09:10:00+00:00"),
                ("COMPANY_SOURCE_ENROLLED", "Added direct employer source for Acme Systems", "2026-10-08T09:05:00+00:00"),
            ],
        )

        # A second request reads the same durable timeline; no client-side fixture
        # state is needed to reconstruct the result.
        readback = self.client.get("/profiles/fixture/company-discovery/activity?limit=10")
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(len(readback.json()["events"]), 3)
        self.assertEqual(readback.json()["events"][0], events[0])

    def test_activity_is_profile_isolated_and_excludes_raw_and_unknown_data(self):
        response = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        events = body["events"]
        self.assertEqual(body["profile_id"], "fixture")
        self.assertEqual(len(events), 3)
        self.assertEqual(
            [(event["event_type"], event["summary"]) for event in events],
            [
                ("COMPANY_DISCOVERED", "Discovered Northstar Labs"),
                ("COMPANY_SOURCE_ENROLLED", "Added direct employer source for Acme Systems"),
                ("COMPANY_DISCOVERED", "Discovered Acme Systems"),
            ],
        )

        other = self.client.get("/profiles/other/company-discovery/activity")
        self.assertEqual(other.status_code, 200, other.text)
        other_events = other.json()["events"]
        self.assertEqual([(event["event_type"], event["summary"]) for event in other_events], [
            ("COMPANY_DISCOVERED", "Discovered Northstar Labs"),
        ])

        serialized = response.text
        for private_value in (
            "SYNTHETIC_DISCOVERY_RAW_SECRET",
            "https://private-source.invalid/feed",
            "synthetic-private-source-id",
            "OTHER_PROFILE_PRIVATE_SECRET",
            "SYNTHETIC_UNKNOWN_EVENT_SECRET",
            "COMPANY_DISCOVERY_DIAGNOSTIC",
            "imported_count",
            "matched_profile_count",
        ):
            self.assertNotIn(private_value, serialized)
        self.assertTrue(all(set(event) == {"timestamp", "event_type", "summary"}
                            for event in events))
        self.assertTrue(all(event["event_type"] != "COMPANY_DISCOVERY_DIAGNOSTIC"
                            for event in events))

    def test_feed_import_and_match_counts_are_projected_as_safe_profile_scoped_events(self):
        with self.store.engine.begin() as connection:
            # Associate the same company with a second profile so a receipt for
            # that profile is a meaningful isolation control for the projection.
            connection.execute(m.audit.insert().values(
                id="activity-other-profile-acme", entity_id="other",
                action="COMPANY_DISCOVERED", timestamp="2026-10-08T09:30:00+00:00",
                payload={"company_id": "activity-company-a"},
            ))
            connection.execute(m.audit.insert(), [
                {
                    "id": "activity-fixture-feed-result", "entity_id": "activity-company-a",
                    "action": "COMPANY_FEED_IMPORT_COMPLETE", "timestamp": "2026-10-08T09:40:00+00:00",
                    "payload": {"profile_id": "fixture", "jobs_enumerated": 5,
                                "jobs_imported": 3, "matched_jobs": 2,
                                "raw_payload": "SYNTHETIC_FEED_RAW_SECRET"},
                },
                {
                    "id": "activity-other-feed-result", "entity_id": "activity-company-a",
                    "action": "COMPANY_FEED_IMPORT_COMPLETE", "timestamp": "2026-10-08T09:41:00+00:00",
                    "payload": {"profile_id": "other", "jobs_enumerated": 99,
                                "jobs_imported": 99, "matched_jobs": 99,
                                "raw_payload": "OTHER_PROFILE_FEED_SECRET"},
                },
            ])

        response = self.client.get("/profiles/fixture/company-discovery/activity")

        self.assertEqual(response.status_code, 200, response.text)
        events = response.json()["events"]
        feed_events = [event for event in events if event["event_type"] in {
            "FEED_IMPORT_COMPLETE", "COMPANY_FEED_MATCHES",
        }]
        self.assertEqual(
            [(event["event_type"], event["summary"]) for event in feed_events],
            [
                ("FEED_IMPORT_COMPLETE", "Imported 3 active openings"),
                ("COMPANY_FEED_MATCHES", "2 openings match this profile"),
            ],
        )
        self.assertTrue(all(set(event) == {"timestamp", "event_type", "summary"}
                            for event in feed_events))
        self.assertNotIn("SYNTHETIC_FEED_RAW_SECRET", response.text)
        self.assertNotIn("OTHER_PROFILE_FEED_SECRET", response.text)
        self.assertNotIn("99 openings", response.text)

    def test_discovered_summary_uses_only_linked_bounded_intake_origin(self):
        company_id = "activity-company-a"
        source_id = "activity-origin-source"
        candidate_id = "activity-origin-candidate"
        request_id = "activity-origin-request"
        operation_id = "activity-origin-operation"
        def origin_of(response):
            return next((event.get("origin") for event in response.json()["events"]
                         if event.get("summary") == "Discovered Acme Systems"
                         and event.get("timestamp") == discovered_at), None)
        discovered_at = "2026-10-08T05:10:30-05:00"
        operation_start = "2026-10-08T12:09:00+02:00"
        operation_end = "2026-10-08T05:11:00-05:00"
        source_snapshot = {"company_id": company_id, "provider": "remoteok",
                           "tenant": "default", "endpoint": "https://remoteok.example/jobs",
                           "collector_source_id": "remoteok-default"}
        with self.store.engine.begin() as connection:
            connection.execute(m.job_sources.insert().values(
                id="remoteok-default", provider="remoteok", tenant="default", name="RemoteOK",
                enabled=True, strategy="API", capabilities={}, poll_interval=300,
                concurrency=1, request_timeout=10, rate_limit=60, jitter_seconds=0,
                health_status="HEALTHY",
            ))
            connection.execute(m.company_sources.insert().values(
                id=source_id, company_id=company_id, provider="remoteok", tenant="default",
                endpoint="https://remoteok.example/jobs", discovered_automatically=False,
                collection_strategy="API", collector_source_id="remoteok-default",
            ))
            connection.execute(m.jobs.insert().values(
                id="activity-origin-job", company_id=company_id, requisition="origin-job",
                title="Systems Engineer", description="", skills=[], location="Remote",
                remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.postings.insert().values(
                id="activity-origin-posting", job_id="activity-origin-job",
                source="https://remoteok.example/jobs", source_job_id="origin-job",
                source_url="https://remoteok.example/jobs", application_url="https://employer.example/apply",
                raw={"private": "SYNTHETIC_ORIGIN_RAW"}, fetched_at=discovered_at,
            ))
            connection.execute(m.posting_snapshots.insert().values(
                id="activity-origin-snapshot", posting_id="activity-origin-posting",
                raw={"private": "SYNTHETIC_ORIGIN_RAW"}, sha256="a" * 64,
                retrieved_at=discovered_at,
            ))
            connection.execute(m.source_quality_observations.insert().values(
                id="activity-origin-observation", company_source_id=source_id,
                source_endpoint="https://remoteok.example/jobs", observed_at=discovered_at,
                succeeded=True, available=True, enumerated=1, accepted=1,
                completeness_sum=1, salary_known=0,
            ))
            connection.execute(m.posting_value_candidates.insert().values(
                id=candidate_id, posting_id="activity-origin-posting",
                posting_snapshot_id="activity-origin-snapshot", company_source_id=source_id,
                quality_observation_id="activity-origin-observation", observed_at=discovered_at,
                first_party_observed=False,
                normalized={"requisition": "origin-job", "title": "Systems Engineer",
                            "description": "", "skills": [], "location": "Remote",
                            "remote_type": "REMOTE", "attributes": {
                                "provider": "remoteok", "tenant": "default",
                                "source_endpoint": "https://remoteok.example/jobs",
                                "source_id": source_id,
                            }},
                application_url="https://employer.example/apply",
            ))
            connection.execute(m.operations.insert().values(
                id=operation_id, kind="COMPANY_DISCOVER", entity_id=company_id,
                params={"profile_id": "fixture", "discovery_request_id": request_id,
                        "discovery_request_revision": 2},
                state="COMPLETED", updated_at=operation_end,
                last_attempt_at=operation_start, attempt_count=1,
            ))
            connection.execute(m.company_discovery_requests.insert().values(
                id=request_id, company_id=company_id, company_source_id=source_id,
                candidate_id=candidate_id, trigger_job_id="activity-origin-job",
                profile_id="fixture", profile_version="a" * 64,
                reasons=["PREVIOUSLY_UNSEEN_COMPANY"], highest_match_score=None,
                created_at=operation_start, last_seen_at=operation_start,
                state="QUEUED", revision=2, selected_website="https://employer.example/careers",
                authorization="VERIFIED_DOMAIN", domain_evidence=[],
                source_snapshot=source_snapshot,
                operation_id=operation_id,
            ))
            connection.execute(m.audit.insert(), [
                {
                    "id": "activity-origin-profile-event", "entity_id": "fixture",
                    "action": "COMPANY_DISCOVERED", "timestamp": discovered_at,
                    "payload": {"company_id": company_id},
                },
                {
                    "id": "activity-origin-source-created-wrong-binding", "entity_id": company_id,
                    "action": "COMPANY_SOURCE_DISCOVERED", "timestamp": "2026-10-08T12:10:45+02:00",
                    "payload": {"discovery_request_id": "another-request",
                                "discovery_operation_id": operation_id},
                },
                {
                    "id": "activity-origin-source-created", "entity_id": company_id,
                    "action": "COMPANY_SOURCE_DISCOVERED", "timestamp": "2026-10-08T12:10:45+02:00",
                    "payload": {"provider": "greenhouse",
                                "endpoint": "https://first-party.example/private-feed",
                                "discovery_request_id": request_id,
                                "discovery_operation_id": operation_id},
                },
            ])

        response = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertEqual(response.status_code, 200, response.text)
        event = next(event for event in response.json()["events"]
                     if event.get("event_type") == "COMPANY_DISCOVERED"
                     and event.get("summary") == "Discovered Acme Systems"
                     and event.get("timestamp") == discovered_at)
        self.assertEqual(event["origin"], "Remote OK")
        self.assertNotIn("first-party.example", response.text)
        self.assertNotIn("SYNTHETIC_ORIGIN_RAW", response.text)
        # The same linked origin must not render for another profile's operation.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id
            ).values(params={"profile_id": "other", "discovery_request_id": request_id,
                             "discovery_request_revision": 2}))
        cross_profile = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertIn("Discovered Acme Systems", cross_profile.text)
        self.assertIsNone(origin_of(cross_profile))
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id
            ).values(params={"profile_id": "fixture", "discovery_request_id": request_id,
                             "discovery_request_revision": 2}))

        # A same-company, same-window receipt for a different request cannot bind.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == "activity-origin-source-created"
            ).values(payload={"discovery_request_id": "another-request",
                              "discovery_operation_id": operation_id}))
        wrong_receipt = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertIsNone(origin_of(wrong_receipt))
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == "activity-origin-source-created"
            ).values(payload={"discovery_request_id": request_id,
                              "discovery_operation_id": operation_id}))

        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id
            ).values(last_attempt_at="2026-10-08T10:10:30+00:00",
                     updated_at="2026-10-08T12:10:45+02:00"))
            connection.execute(update(m.audit).where(
                m.audit.c.id == "activity-origin-source-created"
            ).values(timestamp="2026-10-08T05:10:30-05:00"))
        lower_boundary = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertEqual(origin_of(lower_boundary), "Remote OK")

        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == "activity-origin-source-created"
            ).values(timestamp="2026-10-08T12:10:45+02:00"))
        upper_boundary = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertEqual(origin_of(upper_boundary), "Remote OK")

        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == "activity-origin-source-created"
            ).values(timestamp="2026-10-08T05:10:45.000001-05:00"))
        upper_outside = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertIn("Discovered Acme Systems", upper_outside.text)
        self.assertIsNone(origin_of(upper_outside))

        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id
            ).values(updated_at="2026-10-08T10:11:00+00:00"))
            connection.execute(update(m.audit).where(
                m.audit.c.id == "activity-origin-source-created"
            ).values(timestamp="2026-10-08T12:10:45+02:00"))
            connection.execute(update(m.audit).where(
                m.audit.c.id == "activity-origin-profile-event"
            ).values(timestamp="2026-10-08T05:09:59.999999-05:00"))
        lower_outside = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertIsNone(origin_of(lower_outside))

        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == "activity-origin-profile-event"
            ).values(timestamp=discovered_at))
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id
            ).values(updated_at=operation_end, entity_id="activity-company-b"))
        wrong_entity = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertIsNone(origin_of(wrong_entity))

        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id
            ).values(entity_id=company_id))
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id
            ).values(source_snapshot={**source_snapshot, "endpoint": "https://wrong.example/feed"}))
        wrong_snapshot = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertIsNone(origin_of(wrong_snapshot))

        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id
            ).values(source_snapshot=source_snapshot))
            original_candidate = dict(connection.execute(select(
                m.posting_value_candidates.c.normalized,
            ).where(m.posting_value_candidates.c.id == candidate_id)).mappings().one())
            invalid_normalized = dict(original_candidate["normalized"])
            invalid_attributes = dict(invalid_normalized["attributes"])
            invalid_attributes["provider"] = "greenhouse"
            invalid_normalized["attributes"] = invalid_attributes
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == candidate_id
            ).values(normalized=invalid_normalized))
        wrong_candidate_source = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertIsNone(origin_of(wrong_candidate_source))

        with self.store.engine.begin() as connection:
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == candidate_id
            ).values(normalized=original_candidate["normalized"]))

        for bad_binding in (
            {"profile_id": "fixture", "discovery_request_id": "other-request",
             "discovery_request_revision": 2},
            {"profile_id": "fixture", "discovery_request_id": request_id,
             "discovery_request_revision": 3},
        ):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == operation_id
                ).values(params=bad_binding))
            response = self.client.get("/profiles/fixture/company-discovery/activity")
            self.assertIsNone(origin_of(response))

        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id
            ).values(params={"profile_id": "other", "discovery_request_id": request_id,
                             "discovery_request_revision": 2}))
        cross_profile = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertIn("Discovered Acme Systems", cross_profile.text)
        self.assertIsNone(origin_of(cross_profile))

        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id
            ).values(params={"profile_id": "fixture", "discovery_request_id": request_id,
                             "discovery_request_revision": 2}))
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id
            ).values(source_snapshot={**source_snapshot,
                                      "provider": "https://untrusted.example/?private=1"}))
        untrusted = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertIn("Discovered Acme Systems", untrusted.text)
        self.assertNotIn("from https://", untrusted.text)
        self.assertNotIn("untrusted.example", untrusted.text)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id
            ).values(source_snapshot=source_snapshot))

        ambiguous_source = {"company_id": company_id, "provider": "remotive",
                            "tenant": "default", "endpoint": "https://remotive.example/jobs",
                            "collector_source_id": "remotive-default"}
        with self.store.engine.begin() as connection:
            connection.execute(m.job_sources.insert().values(
                id="remotive-default", provider="remotive", tenant="default", name="Remotive",
                enabled=True, strategy="API", capabilities={}, poll_interval=300,
                concurrency=1, request_timeout=10, rate_limit=60, jitter_seconds=0,
                health_status="HEALTHY",
            ))
            connection.execute(m.company_sources.insert().values(
                id="activity-origin-source-2", company_id=company_id, provider="remotive",
                tenant="default", endpoint=ambiguous_source["endpoint"],
                discovered_automatically=False, collection_strategy="API",
                collector_source_id="remotive-default",
            ))
            connection.execute(m.source_quality_observations.insert().values(
                id="activity-origin-observation-2", company_source_id="activity-origin-source-2",
                source_endpoint=ambiguous_source["endpoint"], observed_at=discovered_at,
                succeeded=True, available=True, enumerated=1, accepted=1,
                completeness_sum=1, salary_known=0,
            ))
            connection.execute(m.posting_value_candidates.insert().values(
                id="activity-origin-candidate-2", posting_id="activity-origin-posting",
                posting_snapshot_id="activity-origin-snapshot",
                company_source_id="activity-origin-source-2",
                quality_observation_id="activity-origin-observation-2", observed_at=discovered_at,
                first_party_observed=False,
                normalized={"requisition": "origin-job", "title": "Systems Engineer",
                            "description": "", "skills": [], "location": "Remote",
                            "remote_type": "REMOTE", "attributes": {
                                "provider": "remotive", "tenant": "default",
                                "source_endpoint": ambiguous_source["endpoint"],
                                "source_id": "activity-origin-source-2",
                            }},
                application_url="https://employer.example/apply",
            ))
            connection.execute(m.operations.insert().values(
                id="activity-origin-operation-2", kind="COMPANY_DISCOVER", entity_id=company_id,
                params={"profile_id": "fixture", "discovery_request_id": "activity-origin-request-2",
                        "discovery_request_revision": 2},
                state="COMPLETED", updated_at=operation_end,
                last_attempt_at=operation_start, attempt_count=1,
            ))
            connection.execute(m.company_discovery_requests.insert().values(
                id="activity-origin-request-2", company_id=company_id,
                company_source_id="activity-origin-source-2",
                candidate_id="activity-origin-candidate-2", trigger_job_id="activity-origin-job",
                profile_id="fixture", profile_version="a" * 64,
                reasons=["PREVIOUSLY_UNSEEN_COMPANY"], highest_match_score=None,
                created_at=operation_start, last_seen_at=operation_start,
                state="QUEUED", revision=2, selected_website="https://employer.example/careers",
                authorization="VERIFIED_DOMAIN", domain_evidence=[],
                source_snapshot=ambiguous_source, operation_id="activity-origin-operation-2",
            ))
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id
            ).values(params={"profile_id": "fixture", "discovery_request_id": request_id,
                             "discovery_request_revision": 2}))
        ambiguous = self.client.get("/profiles/fixture/company-discovery/activity")
        self.assertIn("Discovered Acme Systems", ambiguous.text)
        self.assertNotIn("from Remote OK", ambiguous.text)
        self.assertNotIn("from Remotive", ambiguous.text)


    def test_activity_explains_profile_discovery_trigger_attempt_evidence_and_safe_error(self):
        source = configure_source(self.store, "activity-discovery")

        def response(request):
            if request.url.path.endswith("/jobs"):
                return httpx.Response(200, json={"jobs": [RAW]})
            return httpx.Response(200, json={"name": "Example Public Employer"})

        collect_source(
            self.store, source, "fixture", transport=httpx.MockTransport(response),
        )
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.profile_id == "fixture"
            )).mappings().one())
            connection.execute(m.operations.insert().values(
                id="company-history-attempt", kind="COMPANY_DISCOVER",
                entity_id=request["company_id"],
                params={"profile_id": "fixture", "private_url": "https://private.invalid/?token=x"},
                state="DEAD_LETTERED", error="COMPANY_OFFICIAL_WEBSITE_NOT_FOUND",
                updated_at="2026-10-08T10:10:00+00:00", attempt_count=2,
                last_attempt_at="2026-10-08T10:09:00+00:00",
                dead_lettered_at="2026-10-08T10:10:00+00:00",
            ))
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]
            ).values(operation_id="company-history-attempt", authorization="USER_REVIEWED"))
            connection.execute(m.audit.insert().values(
                id="company-history-ats-match", entity_id=request["company_id"],
                action="COMPANY_ATS_DETECTION_REVIEW",
                timestamp="2026-10-08T10:08:00+00:00",
                payload={"status": "MATCH", "provider": "greenhouse",
                         "confidence": 0.94, "evidence": ["PUBLIC_API_BOARD"],
                         "private_url": "https://private.invalid/ats"},
            ))
            connection.execute(m.audit.insert().values(
                id="company-history-profile-discovered", entity_id="fixture",
                action="COMPANY_DISCOVERED", timestamp="2026-10-08T10:07:00+00:00",
                payload={"company_id": request["company_id"], "raw_payload": "PRIVATE"},
            ))
        record_company_domain(
            self.store, request["company_id"], "employer.example",
            "VERIFIED_EXISTING_DOMAIN", ["Synthetic first-party evidence"],
        )

        response = self.client.get("/profiles/fixture/company-discovery/activity")

        self.assertEqual(response.status_code, 200, response.text)
        attempt = next(event for event in response.json()["events"]
                       if event["event_type"] == "COMPANY_DISCOVERY_ATTEMPT")
        self.assertEqual(attempt["summary"], "Company discovery attempt needs review.")
        self.assertEqual(attempt["details"]["company"], "Example Public Employer")
        self.assertIn("Previously unseen company", attempt["details"]["triggers"])
        self.assertIn("High-match job", attempt["details"]["triggers"])
        self.assertEqual(attempt["details"]["attempt_state"], "DEAD_LETTERED")
        self.assertEqual(attempt["details"]["attempt_count"], 2)
        self.assertEqual(attempt["details"]["ats_provider"], "Greenhouse")
        self.assertEqual(attempt["details"]["confidence"], 0.94)
        self.assertEqual(attempt["details"]["confidence_basis"], "ATS detection")
        self.assertIn("Official domain verified", attempt["details"]["evidence"])
        self.assertFalse(attempt["details"]["source_created"])
        self.assertEqual(
            attempt["details"]["error"],
            "No official employer website could be verified.",
        )
        self.assertNotIn("private.invalid", response.text)
        self.assertNotIn("PUBLIC_API_BOARD", response.text)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == "company-history-attempt"
            ).values(error="https://private.invalid/raw?token=secret"))
        unknown_error = self.client.get("/profiles/fixture/company-discovery/activity")
        safe_attempt = next(event for event in unknown_error.json()["events"]
                            if event["event_type"] == "COMPANY_DISCOVERY_ATTEMPT")
        self.assertEqual(
            safe_attempt["details"]["error"],
            "The discovery attempt ended with an error that needs review.",
        )
        self.assertNotIn("private.invalid", unknown_error.text)
        self.assertNotIn("secret", unknown_error.text)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == "company-history-attempt"
            ).values(state="COMPLETED", error=None,
                     updated_at="2026-10-08T10:11:00+00:00"))
            connection.execute(m.audit.insert(), [
                {
                    "id": "company-history-source-created", "entity_id": request["company_id"],
                    "action": "COMPANY_SOURCE_DISCOVERED", "timestamp": "2026-10-08T10:10:00+00:00",
                    "payload": {"jobs_enumerated": 5, "jobs_imported": 3,
                                "endpoint": "https://private.invalid/feed"},
                },
                {
                    "id": "company-history-feed-result", "entity_id": request["company_id"],
                    "action": "COMPANY_FEED_IMPORT_COMPLETE", "timestamp": "2026-10-08T10:10:30+00:00",
                    "payload": {"profile_id": "fixture", "jobs_enumerated": 5,
                                "jobs_imported": 3, "matched_jobs": 2,
                                "raw_payload": "PRIVATE"},
                },
            ])
        completed = self.client.get("/profiles/fixture/company-discovery/activity")
        completed_attempt = next(event for event in completed.json()["events"]
                                 if event["event_type"] == "COMPANY_DISCOVERY_ATTEMPT")
        self.assertTrue(completed_attempt["details"]["source_created"])
        self.assertEqual(completed_attempt["details"]["results"], {
            "jobs_enumerated": 5, "jobs_imported": 3, "matched_jobs": 2,
        })
        self.assertNotIn("private.invalid", completed.text)
        self.assertNotIn("PRIVATE", completed.text)

    def test_adp_recruiting_detection_is_traceable_in_activity_and_attempt_details(self):
        source = configure_source(self.store, "adp-activity-discovery")

        def response(request):
            if request.url.path.endswith("/jobs"):
                return httpx.Response(200, json={"jobs": [RAW]})
            return httpx.Response(200, json={"name": "Example Public Employer"})

        collect_source(
            self.store, source, "fixture", transport=httpx.MockTransport(response),
        )
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.profile_id == "fixture"
            )).mappings().one())
            connection.execute(m.operations.insert().values(
                id="company-adp-attempt", kind="COMPANY_DISCOVER",
                entity_id=request["company_id"],
                params={"profile_id": "fixture"},
                state="DEAD_LETTERED", error="COMPANY_OFFICIAL_WEBSITE_NOT_FOUND",
                updated_at="2026-10-08T10:10:00+00:00", attempt_count=1,
                last_attempt_at="2026-10-08T10:09:00+00:00",
            ))
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]
            ).values(operation_id="company-adp-attempt"))
            connection.execute(m.audit.insert().values(
                id="company-adp-ats-review", entity_id=request["company_id"],
                action="COMPANY_ATS_DETECTION_REVIEW",
                timestamp="2026-10-08T10:08:00+00:00",
                payload={"status": "MATCH", "provider": "adp_recruiting",
                         "confidence": 0.94, "evidence": ["HOSTNAME", "URL_STRUCTURE"],
                         "application_supported": False},
            ))

        response = self.client.get("/profiles/fixture/company-discovery/activity")

        self.assertEqual(response.status_code, 200, response.text)
        events = response.json()["events"]
        detected = [event for event in events
                    if event["event_type"] == "COMPANY_ATS_DETECTED"]
        self.assertEqual([event["summary"] for event in detected],
                         ["Detected ADP Recruiting"])
        attempt = next(event for event in events
                       if event["event_type"] == "COMPANY_DISCOVERY_ATTEMPT")
        self.assertEqual(attempt["details"]["ats_provider"], "ADP Recruiting")
        self.assertEqual(attempt["details"]["confidence"], 0.94)
        self.assertEqual(attempt["details"]["confidence_basis"], "ATS detection")
        self.assertIn("ATS detected", attempt["details"]["evidence"])
        self.assertNotIn("HOSTNAME", response.text)


if __name__ == "__main__":
    unittest.main()
