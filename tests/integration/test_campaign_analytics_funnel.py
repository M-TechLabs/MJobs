"""Deterministic campaign-lineage funnel attribution for issue #460."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.resume_outcomes import (
    bindings as resume_outcome_bindings,
    events as resume_outcome_events,
)
from packages.persistence.store import Store, identity
from services.company_discovery.quality import record_observation
from services.company_discovery.sources import upsert_company_job_source
from services.dedupe.source_values import record_candidate
from services.discovery.pipeline import discover
from services.discovery.search_history import record_search_history
from services.discovery.search_profiles import save_search_profile
from services.documents.generate import prepare
from services.matching import saved_search_results
from services.tracking.email_status_store import apply_email_status, preview_email_status
from tests.integration.test_spine import PROFILE


CAMPAIGN_A_SNAPSHOT = {
    "id": "campaign-a",
    "name": "Campaign A",
    "criteria": {"include_titles": ["Systems Administrator"]},
    "source_ids": ["feed-a", "feed-b"],
    "updated_at": "2026-10-01T09:00:00Z",
}
CAMPAIGN_B_SNAPSHOT = {
    "id": "campaign-b",
    "name": "Campaign B",
    "criteria": {"include_titles": ["Systems Administrator"]},
    "source_ids": ["feed-a"],
    "updated_at": "2026-10-01T09:00:00Z",
}
OTHER_SNAPSHOT = {
    "id": "other-campaign",
    "name": "Other campaign",
    "criteria": {"include_titles": ["Other role"]},
    "source_ids": ["feed-a"],
    "updated_at": "2026-10-01T09:00:00Z",
}
CONFIG_V1 = "sha256:" + "1" * 64
CONFIG_V2 = "sha256:" + "2" * 64
CONFIG_V3 = "sha256:" + "3" * 64


class CampaignFunnelAnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-campaign-funnel-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'funnel.db').as_posix()}")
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
        self._audit_counter = 0
        self._seed_company_and_sources()
        self._save_search("campaign-a", name="Campaign A", source_ids=["feed-a", "feed-b"])
        self._save_search("campaign-b", name="Campaign B", source_ids=["feed-a"])
        self._save_search("other-campaign", profile_id="other", name="Other campaign",
                          source_ids=["feed-a"])

    def _seed_company_and_sources(self):
        self.company_sources = {}
        self.sources = {}
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="funnel-company", name="Funnel Employer", domain="",
            ))
            for source_id in ("feed-a", "feed-b"):
                connection.execute(m.job_sources.insert().values(
                    id=source_id, provider="mock", tenant=source_id,
                    name=f"Feed {source_id[-1].upper()}", enabled=True,
                    strategy="PUBLIC_JSON", capabilities={}, poll_interval=300,
                    concurrency=1, request_timeout=10, rate_limit=30,
                    jitter_seconds=0, health_status="HEALTHY", jobs_seen=0,
                ))
                endpoint = f"https://{source_id}.example.test/feed"
                company_source = upsert_company_job_source(
                    connection, company_id="funnel-company", provider="mock",
                    tenant_identifier=source_id, public_api_url=endpoint,
                    collection_strategy="UNKNOWN",
                )
                connection.execute(m.company_sources.update().where(
                    m.company_sources.c.id == company_source["id"],
                ).values(collector_source_id=source_id))
                self.company_sources[source_id] = company_source["id"]
                self.sources[source_id] = {"tenant": source_id, "endpoint": endpoint}

    def _job(self, job_id, source=None):
        attributes = {"source_id": source} if source else {}
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert().values(
                id=job_id, company_id="funnel-company", requisition=job_id,
                title=f"Role {job_id}", description="Synthetic funnel role",
                skills=["Python"], location="Remote", remote_type="REMOTE",
                attributes=attributes,
            ))

    def _ambiguous_source_job(self, job_id):
        self._job(job_id)
        for source_id in ("feed-a", "feed-b"):
            source = self.sources[source_id]
            company_source_id = self.company_sources[source_id]
            posting_id = f"post-{job_id}-{source_id}"
            raw = {"synthetic": True, "source": source_id}
            encoded = json.dumps(raw, sort_keys=True, ensure_ascii=False,
                                 separators=(",", ":"))
            checksum = hashlib.sha256(encoded.encode()).hexdigest()
            with self.store.engine.begin() as connection:
                connection.execute(m.postings.insert().values(
                    id=posting_id, job_id=job_id, source=source["endpoint"],
                    source_job_id=f"native-{job_id}-{source_id}",
                    source_url=source["endpoint"],
                    application_url=f"https://{source_id}.example.test/apply/{job_id}",
                    raw=raw, fetched_at="2026-10-01T08:00:00Z",
                ))
                snapshot_id = identity(posting_id, checksum)
                connection.execute(m.posting_snapshots.insert().values(
                    id=snapshot_id, posting_id=posting_id, raw=raw,
                    sha256=checksum, retrieved_at="2026-10-01T08:00:00Z",
                ))
                observation_id = record_observation(
                    connection, company_source_id=company_source_id,
                    observed_at="2026-10-01T08:00:00Z", succeeded=True,
                    available=True, enumerated=1, accepted=1,
                    completeness_sum=1.0, salary_known=0,
                    source_endpoint=source["endpoint"],
                )
                record_candidate(
                    connection, posting_id=posting_id,
                    company_source_id=company_source_id,
                    observation_id=observation_id,
                    normalized={
                        "title": f"Role {job_id}",
                        "description": "Synthetic funnel role",
                        "skills": ["Python"], "location": "Remote",
                        "remote_type": "REMOTE", "requisition": job_id,
                        "attributes": {
                            "provider": "mock", "tenant": source_id,
                            "source_id": source_id,
                            "source_endpoint": source["endpoint"],
                        },
                    },
                )

    def _save_search(self, campaign_id, *, profile_id="fixture", name=None,
                     source_ids=("feed-a",)):
        save_search_profile(self.store, {
            "id": campaign_id,
            "profile_id": profile_id,
            "name": name or campaign_id,
            "enabled": False,
            "include_titles": ["Systems Administrator"],
            "remote": "ANY",
            "source_ids": list(source_ids),
        })

    def _capture(self, campaign_id, profile_id, request_id, evaluated_at, scores):
        context = saved_search_results.capture_context(self.store, profile_id, campaign_id)
        with self.store.engine.connect() as connection:
            rows = {
                row["id"]: dict(row)
                for row in connection.execute(select(m.jobs).where(
                    m.jobs.c.id.in_(list(scores)),
                )).mappings()
            }
        results = [{
            "job_id": job_id,
            "job_input_sha256": saved_search_results.job_input_sha256(rows[job_id]),
            "score": float(score),
            "missing": [],
            "components": {},
        } for job_id, score in sorted(scores.items())]
        return saved_search_results.persist_captured_results(
            self.store, context=context, request_id=request_id,
            evaluated_at=evaluated_at, results=results,
        )

    def _route(self, job_id):
        route_id = f"route-{job_id}"
        with self.store.engine.begin() as connection:
            existing = connection.execute(select(m.routes.c.id).where(
                m.routes.c.id == route_id,
            )).first()
            if existing is None:
                connection.execute(m.routes.insert().values(
                    id=route_id, job_id=job_id, company_id="funnel-company",
                    provider="mock", tenant="fixture", requisition=job_id,
                    url=f"https://fixture.example.test/{job_id}",
                ))
        return route_id

    def _application(self, application_id, job_id, *, profile_id="fixture",
                     created_at="2026-10-08T12:00:00Z", state="PREPARED",
                     target="REAL"):
        route_id = self._route(job_id)
        profile_version = self.store.profile(profile_id)["version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.insert().values(
                id=application_id, job_id=job_id, route_id=route_id,
                profile_id=profile_id, profile_version=profile_version,
                state=state, target=target, fact_ids=[], trace=[],
                document_version=1, created_at=created_at,
            ))

    def _receipt(self, application_id, campaign_id, configuration_version=None,
                 *, timestamp="2026-10-08T12:00:00Z", document_version=1,
                 target=None, include_target=True):
        self._audit_counter += 1
        payload = {
            "document_version": document_version,
            "profile_version": self.store.profile("fixture")["version"],
            "preparation_config": {
                "campaign_id": campaign_id,
                "campaign_configuration_version": configuration_version,
            },
        }
        with self.store.engine.begin() as connection:
            if include_target:
                application = connection.execute(select(
                    m.applications.c.profile_id, m.applications.c.target,
                ).where(m.applications.c.id == application_id)).mappings().one()
                payload["application_context"] = {
                    "profile_id": application["profile_id"],
                    "application_id": application_id,
                    "target": target if target is not None else application["target"],
                }
            connection.execute(m.audit.insert().values(
                id=f"prepared-receipt-{self._audit_counter}",
                entity_id=application_id,
                action="DOCUMENTS_PREPARED",
                payload=payload,
                timestamp=timestamp,
            ))

    def _tracking(self, application_id, status, timestamp, sequence,
                  request_id, *, profile_id="fixture",
                  attribution="USER_REPORTED", target=None,
                  include_target=True):
        with self.store.engine.begin() as connection:
            payload = {"status": status, "attribution": attribution,
                       "sequence": sequence}
            if include_target:
                application = connection.execute(select(
                    m.applications.c.profile_id, m.applications.c.target,
                ).where(m.applications.c.id == application_id)).mappings().one()
                payload["application_context"] = {
                    "profile_id": application["profile_id"],
                    "application_id": application_id,
                    "target": target if target is not None else application["target"],
                }
            connection.execute(m.audit.insert().values(
                id=identity("application-tracking-event", profile_id,
                            application_id, request_id),
                entity_id=identity("application-tracking", profile_id, application_id),
                action="APPLICATION_PIPELINE_STATUS",
                payload=payload,
                timestamp=timestamp,
            ))

    def _set_application_target(self, application_id, target):
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.update().where(
                m.applications.c.id == application_id,
            ).values(target=target))

    def _observe_outcome(self, application_id, kind, observed_at, request_id, *,
                         profile_id="fixture"):
        binding_id = identity("resume-outcome-binding", profile_id, application_id)
        with self.store.engine.begin() as connection:
            existing = connection.execute(select(resume_outcome_bindings.c.id).where(
                resume_outcome_bindings.c.id == binding_id,
            )).first()
            if existing is None:
                connection.execute(resume_outcome_bindings.insert().values(
                    id=binding_id, profile_id=profile_id,
                    application_id=application_id,
                    document_id=f"doc-{application_id}",
                    document_version=1,
                    document_sha256={"txt": "a" * 64},
                    variant_id=f"variant-{application_id}",
                    reported_at="2026-10-01T00:00:00+00:00",
                    request_id=f"bind-{application_id}",
                    created_at="2026-10-01T00:00:00+00:00",
                ))
            connection.execute(resume_outcome_events.insert().values(
                id=identity("resume-outcome-event", binding_id, request_id),
                binding_id=binding_id, kind=kind, observed_at=observed_at,
                request_id=request_id, created_at=observed_at,
            ))

    def _record_run(self, run_id, profile_id, campaign_id, snapshot, *,
                    source="feed-a", finished_at="2026-10-08T12:00:00Z",
                    new_jobs=3):
        record_search_history(self.store, {
            "run_id": run_id,
            "profile_id": profile_id,
            "source": source,
            "query": "systems administrator",
            "filters": {"include_titles": ["Systems Administrator"]},
            "started_at": finished_at[:10] + "T00:00:00Z",
            "finished_at": finished_at,
            "status": "COMPLETED",
            "results": 4,
            "new_jobs": new_jobs,
            "duplicates": 1,
            "errors": [],
            "campaign_id": campaign_id,
            "campaign_snapshot": deepcopy(snapshot),
        })

    def _report(self, start_at=None, end_at=None, profile_id="fixture"):
        params = {}
        if start_at is not None:
            params["start_at"] = start_at
        if end_at is not None:
            params["end_at"] = end_at
        response = self.client.get(
            f"/profiles/{profile_id}/campaign-analytics", params=params,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _seed_known_funnel(self):
        # Jobs and resolved/ambiguous source lineage.
        for job_id, source in (
            ("job-q1", "feed-a"), ("job-q2", "feed-a"), ("job-outside", "feed-a"),
            ("job-app1", "feed-a"), ("job-app2", "feed-a"), ("job-app3", None),
            ("job-legacy", "feed-a"), ("job-ambiguous-app", "feed-b"),
            ("job-invalid-receipt", None), ("job-other", "feed-a"),
        ):
            self._job(job_id, source)
        self._ambiguous_source_job("job-ambiguous-source")

        # Captured selected-search matches: outside window, below threshold,
        # duplicate capture, ambiguous source, and multi-campaign membership.
        self._capture("campaign-a", "fixture", "batch-outside",
                      "2026-10-05T10:00:00Z", {"job-outside": 99})
        self._capture("campaign-a", "fixture", "batch-1",
                      "2026-10-08T10:00:00Z", {"job-q1": 80, "job-q2": 40})
        self._capture("campaign-a", "fixture", "batch-2",
                      "2026-10-09T10:00:00Z",
                      {"job-q1": 90, "job-ambiguous-source": 85})
        self._capture("campaign-b", "fixture", "batch-b",
                      "2026-10-09T11:00:00Z", {"job-q1": 88})
        self._capture("other-campaign", "other", "batch-other",
                      "2026-10-09T11:00:00Z", {"job-other": 100})

        # Discovery runs: main campaign groups plus other-profile isolation.
        self._record_run("run-1", "fixture", "campaign-a",
                         CAMPAIGN_A_SNAPSHOT, source="feed-a", new_jobs=3)
        self._record_run("run-2", "fixture", "campaign-a",
                         CAMPAIGN_A_SNAPSHOT, source="feed-b",
                         finished_at="2026-10-09T12:00:00Z", new_jobs=1)
        self._record_run("run-b", "fixture", "campaign-b",
                         CAMPAIGN_B_SNAPSHOT, finished_at="2026-10-09T13:00:00Z",
                         new_jobs=2)
        self._record_run("run-other", "other", "other-campaign",
                         OTHER_SNAPSHOT, finished_at="2026-10-09T13:00:00Z",
                         new_jobs=77)

        # Applications with explicit campaign receipts, legacy missing receipt,
        # ambiguous latest receipt, and malformed receipt.
        self._application("app-1", "job-app1", created_at="2026-10-08T12:00:00Z")
        self._receipt("app-1", "bad\ncampaign", CONFIG_V1,
                      timestamp="2026-10-01T12:00:00Z")
        self._receipt("app-1", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z")
        self._application("app-2", "job-app2", created_at="2026-10-09T09:00:00Z")
        self._receipt("app-2", "campaign-b", CONFIG_V1,
                      timestamp="2026-10-07T09:00:00Z")
        self._receipt("app-2", "campaign-a", CONFIG_V2,
                      timestamp="2026-10-09T09:00:00Z")
        # Exact duplicate receipt replays still leave one deterministic link.
        self._receipt("app-2", "campaign-a", CONFIG_V2,
                      timestamp="2026-10-09T09:00:00Z")
        self._application("app-3", "job-app3", created_at="2026-10-10T10:00:00Z")
        self._receipt("app-3", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-10T10:00:00Z")
        self._application("app-legacy", "job-legacy",
                          created_at="2026-10-10T11:00:00Z")
        self._application("app-ambiguous", "job-ambiguous-app",
                          created_at="2026-10-10T12:00:00Z")
        self._receipt("app-ambiguous", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-10T12:00:00Z")
        self._receipt("app-ambiguous", "campaign-b", CONFIG_V1,
                      timestamp="2026-10-10T12:00:00Z")
        self._application("app-invalid", "job-invalid-receipt",
                          created_at="2026-10-10T13:00:00Z")
        self._receipt("app-invalid", "bad\ncampaign", CONFIG_V1,
                      timestamp="2026-10-10T13:00:00Z")
        self._application("app-other", "job-other", profile_id="other",
                          created_at="2026-10-09T09:00:00Z")
        self._receipt("app-other", "other-campaign", CONFIG_V1,
                      timestamp="2026-10-09T09:00:00Z")
        # Outside-window application with an event also outside the window.
        self._application("app-outside", "job-outside",
                          created_at="2026-10-07T09:00:00Z")
        self._receipt("app-outside", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-07T09:00:00Z")

        # Explicit user-reported pipeline statuses (including duplicate events).
        self._tracking("app-1", "APPLIED", "2026-10-08T12:30:00Z", 1, "app1-applied")
        self._tracking("app-1", "RECRUITER_CONTACT", "2026-10-10T09:00:00Z", 2,
                       "app1-response-1")
        self._tracking("app-1", "RECRUITER_CONTACT", "2026-10-10T09:05:00Z", 3,
                       "app1-response-2")
        self._tracking("app-1", "INTERVIEW", "2026-10-11T10:00:00Z", 4,
                       "app1-interview-1")
        self._tracking("app-1", "TECHNICAL_INTERVIEW", "2026-10-11T11:00:00Z", 5,
                       "app1-interview-2")
        self._tracking("app-1", "OFFER", "2026-10-12T09:00:00Z", 6, "app1-offer")
        self._tracking("app-2", "REJECTED", "2026-10-11T09:00:00Z", 1,
                       "app2-rejection-1")
        self._tracking("app-2", "REJECTED", "2026-10-11T09:30:00Z", 2,
                       "app2-rejection-2")
        self._tracking("app-3", "WITHDRAWN", "2026-10-12T10:00:00Z", 1,
                       "app3-withdrawal")
        self._tracking("app-legacy", "RECRUITER_CONTACT", "2026-10-10T09:30:00Z",
                       1, "legacy-response")
        self._tracking("app-legacy", "INTERVIEW", "2026-10-11T09:00:00Z", 2,
                       "legacy-interview")
        self._tracking("app-ambiguous", "REJECTED", "2026-10-12T11:00:00Z", 1,
                       "ambiguous-rejection")
        self._tracking("app-outside", "RECRUITER_CONTACT",
                       "2026-10-07T10:00:00Z", 1, "outside-response")
        self._tracking("app-other", "OFFER", "2026-10-11T09:00:00Z", 1,
                       "other-offer", profile_id="other")

        # Explicit observed resume-outcome events duplicate the same stages.
        self._observe_outcome("app-1", "RESPONSE", "2026-10-10T09:01:00Z",
                              "app1-outcome-response")
        self._observe_outcome("app-1", "SCREEN", "2026-10-10T09:02:00Z",
                              "app1-outcome-screen")
        self._observe_outcome("app-1", "INTERVIEW", "2026-10-11T10:01:00Z",
                              "app1-outcome-interview")
        self._observe_outcome("app-1", "OFFER", "2026-10-12T09:01:00Z",
                              "app1-outcome-offer")
        self._observe_outcome("app-2", "REJECTED", "2026-10-11T09:10:00Z",
                              "app2-outcome-rejection")
        self._observe_outcome("app-3", "WITHDRAWN", "2026-10-12T10:05:00Z",
                              "app3-outcome-withdrawal")
        self._observe_outcome("app-legacy", "RESPONSE", "2026-10-10T09:31:00Z",
                              "legacy-outcome-response")
        self._observe_outcome("app-other", "OFFER", "2026-10-11T09:01:00Z",
                              "other-outcome-offer", profile_id="other")

    def test_known_funnel_deduplicates_attributes_and_reconciles_with_records(self):
        self._seed_known_funnel()
        body = self._report("2026-10-08T00:00:00Z", "2026-10-13T00:00:00Z")

        groups = {(item["campaign_id"], item["source"]): item
                  for item in body["campaigns"]}
        self.assertEqual(set(groups), {
            ("campaign-a", "feed-a"),
            ("campaign-a", "feed-b"),
            ("campaign-a", "UNKNOWN"),
            ("campaign-b", "feed-a"),
            (None, "feed-a"),
            (None, "feed-b"),
            (None, "UNKNOWN"),
        })
        self.assertNotIn("other-campaign", json.dumps(body))
        self.assertNotIn("app-other", json.dumps(body))

        feed_a = groups[("campaign-a", "feed-a")]
        self.assertEqual(feed_a["campaign_name"], "Campaign A")
        self.assertEqual(feed_a["qualified_matches"], 1)
        self.assertEqual(feed_a["applications"], 2)
        self.assertEqual(feed_a["responses"], 1)
        self.assertEqual(feed_a["interviews"], 1)
        self.assertEqual(feed_a["outcomes"], {
            "offers": 1, "rejections": 1, "withdrawals": 0, "unknown": 0,
        })
        self.assertEqual(feed_a["local_only"], {
            "applications": 0, "responses": 0, "interviews": 0,
            "outcomes": {"offers": 0, "rejections": 0, "withdrawals": 0, "unknown": 0},
        })
        self.assertEqual(feed_a["sample_sizes"], {
            "search_runs": 1,
            "runs_with_new_job_counts": 1,
            "runs_missing_new_job_counts": 0,
            "match_batches": 2,
            "match_results": 2,
            "applications": 2,
            "raw_application_events": 12,
            "deduplicated_application_events": 4,
            "outcome_unknown": 0,
        })
        self.assertEqual(feed_a["attribution_coverage"], "DISCOVERY_AND_FUNNEL")
        self.assertEqual(feed_a["discovered_jobs"], 3)
        self.assertEqual([item["job_id"] for item in
                          feed_a["drilldown"]["qualified_matches"]],
                         ["job-q1"])
        self.assertEqual(feed_a["drilldown"]["qualified_matches"][0]["score"], 80.0)
        self.assertEqual(feed_a["drilldown"]["qualified_matches"][0]["evaluated_at"],
                         "2026-10-08T10:00:00.000000+00:00")
        self.assertEqual(
            [record["application_id"] for record in
             feed_a["drilldown"]["applications"]],
            ["app-1", "app-2"],
        )
        self.assertEqual(
            [(record["application_id"], record["campaign_configuration_version"])
             for record in feed_a["drilldown"]["applications"]],
            [("app-1", CONFIG_V1), ("app-2", CONFIG_V2)],
        )
        # Duplicate status and outcome events collapse to the earliest explicit event.
        self.assertEqual(feed_a["drilldown"]["responses"], [{
            "event_id": identity("application-tracking-event", "fixture", "app-1", "app1-response-1"),
            "campaign_configuration_version": CONFIG_V1,
            "application_id": "app-1",
            "record_kind": "PIPELINE_STATUS",
            "kind": "RECRUITER_CONTACT",
            "occurred_at": "2026-10-10T09:00:00.000000+00:00",
            "attribution": "USER_REPORTED",
            "target": "REAL",
        }])
        self.assertEqual(feed_a["drilldown"]["interviews"], [{
            "event_id": identity("application-tracking-event", "fixture", "app-1", "app1-interview-1"),
            "campaign_configuration_version": CONFIG_V1,
            "application_id": "app-1",
            "record_kind": "PIPELINE_STATUS",
            "kind": "INTERVIEW",
            "occurred_at": "2026-10-11T10:00:00.000000+00:00",
            "attribution": "USER_REPORTED",
            "target": "REAL",
        }])
        self.assertEqual(feed_a["drilldown"]["outcomes"]["offers"], [{
            "event_id": identity("application-tracking-event", "fixture", "app-1", "app1-offer"),
            "campaign_configuration_version": CONFIG_V1,
            "application_id": "app-1",
            "record_kind": "PIPELINE_STATUS",
            "kind": "OFFER",
            "occurred_at": "2026-10-12T09:00:00.000000+00:00",
            "attribution": "USER_REPORTED",
            "target": "REAL",
        }])
        self.assertEqual(feed_a["drilldown"]["outcomes"]["rejections"], [{
            "event_id": identity("application-tracking-event", "fixture", "app-2", "app2-rejection-1"),
            "campaign_configuration_version": CONFIG_V2,
            "application_id": "app-2",
            "record_kind": "PIPELINE_STATUS",
            "kind": "REJECTED",
            "occurred_at": "2026-10-11T09:00:00.000000+00:00",
            "attribution": "USER_REPORTED",
            "target": "REAL",
        }])

        feed_b = groups[("campaign-a", "feed-b")]
        self.assertEqual(feed_b["qualified_matches"], 0)
        self.assertEqual(feed_b["sample_sizes"]["match_results"], 0)
        self.assertEqual(feed_b["applications"], 0)
        self.assertEqual(feed_b["discovered_jobs"], 1)

        unknown_source = groups[("campaign-a", "UNKNOWN")]
        self.assertEqual(unknown_source["qualified_matches"], 1)
        self.assertEqual(unknown_source["applications"], 1)
        self.assertEqual(unknown_source["outcomes"], {
            "offers": 0, "rejections": 0, "withdrawals": 1, "unknown": 0,
        })
        self.assertEqual([item["job_id"] for item in
                          unknown_source["drilldown"]["qualified_matches"]],
                         ["job-ambiguous-source"])

        campaign_b = groups[("campaign-b", "feed-a")]
        self.assertEqual(campaign_b["qualified_matches"], 1)
        self.assertEqual(campaign_b["applications"], 0)
        self.assertEqual(campaign_b["sample_sizes"]["match_batches"], 1)

        unattributed_feed_a = groups[(None, "feed-a")]
        self.assertEqual(unattributed_feed_a["attribution_coverage"], "UNATTRIBUTED")
        self.assertIsNone(unattributed_feed_a["qualified_matches"])
        self.assertIsNone(unattributed_feed_a["discovered_jobs"])
        self.assertEqual(unattributed_feed_a["applications"], 1)
        self.assertEqual(unattributed_feed_a["responses"], 1)
        self.assertEqual(unattributed_feed_a["interviews"], 1)
        self.assertEqual(unattributed_feed_a["outcomes"]["unknown"], 1)
        self.assertEqual(
            unattributed_feed_a["drilldown"]["applications"][0]["lineage_status"],
            "MISSING",
        )

        unattributed_feed_b = groups[(None, "feed-b")]
        self.assertEqual(unattributed_feed_b["applications"], 1)
        self.assertEqual(unattributed_feed_b["outcomes"]["rejections"], 1)
        self.assertEqual(
            unattributed_feed_b["drilldown"]["applications"][0]["lineage_status"],
            "AMBIGUOUS",
        )

        unattributed_unknown = groups[(None, "UNKNOWN")]
        self.assertEqual(unattributed_unknown["applications"], 1)
        self.assertEqual(
            unattributed_unknown["drilldown"]["applications"][0]["lineage_status"],
            "INVALID",
        )

        # Every drill-through list reconciles exactly with its declared count.
        for item in body["campaigns"]:
            drilldown = item["drilldown"]
            if item["qualified_matches"] is not None:
                self.assertEqual(len(drilldown["qualified_matches"]),
                                 item["qualified_matches"])
            else:
                self.assertEqual(drilldown["qualified_matches"], [])
            self.assertEqual(len(drilldown["applications"]), item["applications"])
            self.assertEqual(len(drilldown["responses"]), item["responses"])
            self.assertEqual(len(drilldown["interviews"]), item["interviews"])
            self.assertEqual(len(drilldown["outcomes"]["offers"]),
                             item["outcomes"]["offers"])
            self.assertEqual(len(drilldown["outcomes"]["rejections"]),
                             item["outcomes"]["rejections"])
            self.assertEqual(len(drilldown["outcomes"]["withdrawals"]),
                             item["outcomes"]["withdrawals"])
            self.assertEqual(len(drilldown["outcomes"]["unknown"]),
                             item["outcomes"]["unknown"])
            self.assertFalse(drilldown["truncated"])
        self.assertEqual(
            [record["application_id"] for record in
             unattributed_feed_a["drilldown"]["outcomes"]["unknown"]],
            ["app-legacy"],
        )

        # Cross-group totals partition the underlying profile records in-window.
        with self.store.engine.connect() as connection:
            expected_applications = connection.execute(
                select(func.count()).select_from(m.applications).where(
                    m.applications.c.profile_id == "fixture",
                    m.applications.c.created_at >= "2026-10-08",
                    m.applications.c.created_at <= "2026-10-13",
                )
            ).scalar_one()
            expected_other_applications = connection.execute(
                select(func.count()).select_from(m.applications).where(
                    m.applications.c.profile_id == "other",
                )
            ).scalar_one()
        self.assertEqual(expected_applications, 6)
        self.assertEqual(expected_other_applications, 1)
        self.assertEqual(
            sum(item["applications"] for item in body["campaigns"]),
            expected_applications,
        )
        self.assertEqual(
            sum(1 for item in body["campaigns"]
                if item["sample_sizes"]["match_batches"] > 0),
            # campaign-a has two source groups plus the unknown-source capture
            # group and the empty feed-b capture is a discovery group; all
            # campaign-a groups report the same campaign-wide batch coverage.
            4,
        )
        self.assertEqual(self._report("2026-10-08T00:00:00Z",
                                      "2026-10-13T00:00:00Z"), body)

    def test_mixed_local_only_mock_and_real_breakdown_preserves_totals(self):
        for job_id in ("job-real", "job-mock", "job-mock-unknown"):
            self._job(job_id, "feed-a")
        self._application("app-real", "job-real",
                          created_at="2026-10-08T12:00:00Z", target="REAL")
        self._receipt("app-real", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z")
        self._application("app-mock", "job-mock",
                          created_at="2026-10-08T13:00:00Z", target="MOCK")
        self._receipt("app-mock", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T13:00:00Z")
        self._application("app-mock-unknown", "job-mock-unknown",
                          created_at="2026-10-08T14:00:00Z", target="MOCK")
        self._receipt("app-mock-unknown", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T14:00:00Z")
        self._tracking("app-real", "RECRUITER_CONTACT",
                       "2026-10-09T09:00:00Z", 1, "real-response")
        self._tracking("app-real", "INTERVIEW",
                       "2026-10-09T10:00:00Z", 2, "real-interview")
        self._tracking("app-real", "OFFER",
                       "2026-10-09T11:00:00Z", 3, "real-offer")
        self._tracking("app-mock", "RECRUITER_CONTACT",
                       "2026-10-09T12:00:00Z", 1, "mock-response")
        self._tracking("app-mock", "OFFER",
                       "2026-10-09T13:00:00Z", 2, "mock-offer")

        report, = self._report(
            "2026-10-08T00:00:00Z", "2026-10-10T00:00:00Z",
        )["campaigns"]
        self.assertEqual((report["campaign_id"], report["source"]),
                         ("campaign-a", "feed-a"))
        # Existing totals keep counting every explicitly attributed application.
        self.assertEqual(report["applications"], 3)
        self.assertEqual(report["responses"], 2)
        self.assertEqual(report["interviews"], 1)
        self.assertEqual(report["outcomes"], {
            "offers": 2, "rejections": 0, "withdrawals": 0, "unknown": 1,
        })
        # The additive breakdown labels only local-only mock-target records.
        self.assertEqual(report["local_only"], {
            "applications": 2,
            "responses": 1,
            "interviews": 0,
            "outcomes": {
                "offers": 1, "rejections": 0, "withdrawals": 0, "unknown": 1,
            },
        })
        drilldown = report["drilldown"]
        self.assertEqual(
            {item["application_id"]: item["target"]
             for item in drilldown["applications"]},
            {"app-real": "REAL", "app-mock": "MOCK",
             "app-mock-unknown": "MOCK"},
        )
        self.assertEqual(
            {item["application_id"]: item["target"]
             for item in drilldown["responses"]},
            {"app-real": "REAL", "app-mock": "MOCK"},
        )
        self.assertEqual(
            [item["target"] for item in drilldown["interviews"]], ["REAL"],
        )
        self.assertEqual(
            {item["application_id"]: item["target"]
             for item in drilldown["outcomes"]["offers"]},
            {"app-real": "REAL", "app-mock": "MOCK"},
        )
        unknown, = drilldown["outcomes"]["unknown"]
        self.assertEqual(
            (unknown["application_id"], unknown["target"]),
            ("app-mock-unknown", "MOCK"),
        )

    def test_event_time_targets_survive_route_target_change(self):
        for job_id in ("job-route-mock", "job-route-real"):
            self._job(job_id, "feed-a")
        self._application("app-route-mock", "job-route-mock",
                          created_at="2026-10-08T12:00:00Z", target="MOCK")
        self._receipt("app-route-mock", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z")
        self._application("app-route-real", "job-route-real",
                          created_at="2026-10-08T13:00:00Z", target="REAL")
        self._receipt("app-route-real", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T13:00:00Z")
        self._tracking("app-route-mock", "RECRUITER_CONTACT",
                       "2026-10-09T09:00:00Z", 1, "route-mock-response")
        self._tracking("app-route-mock", "OFFER",
                       "2026-10-09T11:00:00Z", 2, "route-mock-offer")
        self._tracking("app-route-real", "RECRUITER_CONTACT",
                       "2026-10-09T10:00:00Z", 1, "route-real-response")
        self._tracking("app-route-real", "OFFER",
                       "2026-10-09T12:00:00Z", 2, "route-real-offer")

        # Simulate a later route save mutating the current application row only;
        # historical analytics must retain the target recorded at event time.
        self._set_application_target("app-route-mock", "REAL")
        self._set_application_target("app-route-real", "MOCK")

        report, = self._report(
            "2026-10-08T00:00:00Z", "2026-10-10T00:00:00Z",
        )["campaigns"]
        self.assertEqual(report["applications"], 2)
        self.assertEqual(report["responses"], 2)
        self.assertEqual(report["interviews"], 0)
        self.assertEqual(report["outcomes"], {
            "offers": 2, "rejections": 0, "withdrawals": 0, "unknown": 0,
        })
        self.assertEqual(report["local_only"], {
            "applications": 1,
            "responses": 1,
            "interviews": 0,
            "outcomes": {
                "offers": 1, "rejections": 0, "withdrawals": 0, "unknown": 0,
            },
        })
        drilldown = report["drilldown"]
        self.assertEqual(
            {item["application_id"]: item["target"]
             for item in drilldown["applications"]},
            {"app-route-mock": "MOCK", "app-route-real": "REAL"},
        )
        self.assertEqual(
            {item["application_id"]: item["target"]
             for item in drilldown["responses"]},
            {"app-route-mock": "MOCK", "app-route-real": "REAL"},
        )
        self.assertEqual(
            {item["application_id"]: item["target"]
             for item in drilldown["outcomes"]["offers"]},
            {"app-route-mock": "MOCK", "app-route-real": "REAL"},
        )

    def test_legacy_and_resume_outcome_rows_without_target_stay_unknown(self):
        for job_id in ("job-legacy-target", "job-resume-only"):
            self._job(job_id, "feed-a")
        self._application("app-legacy-target", "job-legacy-target",
                          created_at="2026-10-08T12:00:00Z", target="MOCK")
        self._receipt("app-legacy-target", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z", include_target=False)
        self._tracking("app-legacy-target", "RECRUITER_CONTACT",
                       "2026-10-09T09:00:00Z", 1, "legacy-target-response",
                       include_target=False)
        self._tracking("app-legacy-target", "OFFER",
                       "2026-10-09T11:00:00Z", 2, "legacy-target-offer",
                       include_target=False)
        self._application("app-resume-only", "job-resume-only",
                          created_at="2026-10-08T13:00:00Z", target="REAL")
        self._receipt("app-resume-only", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T13:00:00Z", include_target=False)
        self._observe_outcome("app-resume-only", "RESPONSE",
                              "2026-10-09T10:00:00Z", "legacy-resume-response")

        # Even opposite current-row targets must not label or filter old rows.
        self._set_application_target("app-legacy-target", "REAL")
        self._set_application_target("app-resume-only", "MOCK")

        report, = self._report(
            "2026-10-08T00:00:00Z", "2026-10-10T00:00:00Z",
        )["campaigns"]
        self.assertEqual(report["applications"], 2)
        self.assertEqual(report["responses"], 2)
        self.assertEqual(report["outcomes"], {
            "offers": 1, "rejections": 0, "withdrawals": 0, "unknown": 1,
        })
        self.assertEqual(report["local_only"], {
            "applications": 0,
            "responses": 0,
            "interviews": 0,
            "outcomes": {
                "offers": 0, "rejections": 0, "withdrawals": 0, "unknown": 0,
            },
        })
        drilldown = report["drilldown"]
        self.assertEqual(
            {item["application_id"]: item["target"]
             for item in drilldown["applications"]},
            {"app-legacy-target": "UNKNOWN", "app-resume-only": "UNKNOWN"},
        )
        self.assertEqual(
            {item["application_id"]: item["target"]
             for item in drilldown["responses"]},
            {"app-legacy-target": "UNKNOWN", "app-resume-only": "UNKNOWN"},
        )
        self.assertEqual(
            {item["application_id"]: item["target"]
             for item in drilldown["outcomes"]["offers"]},
            {"app-legacy-target": "UNKNOWN"},
        )
        self.assertEqual(
            [(item["application_id"], item["record_kind"], item["target"])
             for item in drilldown["responses"]],
            [("app-legacy-target", "PIPELINE_STATUS", "UNKNOWN"),
             ("app-resume-only", "OBSERVED_OUTCOME", "UNKNOWN")],
        )
        unknown, = drilldown["outcomes"]["unknown"]
        self.assertEqual(
            (unknown["application_id"], unknown["target"]),
            ("app-resume-only", "UNKNOWN"),
        )

    def _source_candidate(self, job_id, label, *, timestamp, resolved_source):
        source_id = "feed-a"
        source = self.sources[source_id]
        company_source_id = self.company_sources[source_id]
        posting_id = f"post-{job_id}-{label}"
        raw = {"synthetic": True, "label": label}
        encoded = json.dumps(raw, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"))
        checksum = hashlib.sha256(encoded.encode()).hexdigest()
        snapshot_id = identity(posting_id, checksum)
        normalized = {
            "title": f"Role {job_id}",
            "description": "Synthetic funnel role",
            "skills": ["Python"], "location": "Remote",
            "remote_type": "REMOTE", "requisition": job_id,
            "attributes": {
                "provider": "mock", "tenant": source_id,
                "source_endpoint": source["endpoint"],
                **({"source_id": source_id} if resolved_source else {}),
            },
        }
        with self.store.engine.begin() as connection:
            connection.execute(m.postings.insert().values(
                id=posting_id, job_id=job_id, source=source["endpoint"],
                source_job_id=f"native-{job_id}-{label}",
                source_url=source["endpoint"],
                application_url=f"https://{source_id}.example.test/apply/{job_id}",
                raw=raw, fetched_at=timestamp,
            ))
            connection.execute(m.posting_snapshots.insert().values(
                id=snapshot_id, posting_id=posting_id, raw=raw,
                sha256=checksum, retrieved_at=timestamp,
            ))
            observation_id = record_observation(
                connection, company_source_id=company_source_id,
                observed_at=timestamp, succeeded=True, available=True,
                enumerated=1, accepted=1, completeness_sum=1.0,
                salary_known=0, source_endpoint=source["endpoint"],
            )
            if resolved_source:
                record_candidate(
                    connection, posting_id=posting_id,
                    company_source_id=company_source_id,
                    observation_id=observation_id,
                    normalized=normalized,
                )
            else:
                connection.execute(m.posting_value_candidates.insert().values(
                    id=identity("posting-value", posting_id, snapshot_id,
                                company_source_id, observation_id,
                                json.dumps(normalized, sort_keys=True, separators=(",", ":"))),
                    posting_id=posting_id,
                    posting_snapshot_id=snapshot_id,
                    company_source_id=company_source_id,
                    quality_observation_id=observation_id,
                    observed_at=timestamp,
                    first_party_observed=None,
                    normalized=normalized,
                    application_url="",
                ))

    def test_reviewed_email_status_events_count_in_funnel(self):
        self._job("job-email", "feed-a")
        self._application("app-email", "job-email",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("app-email", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z")
        interview = preview_email_status(
            self.store, "fixture", "app-email",
            "Subject: Interview\n\nWe would like to invite you to an interview.",
        )
        self.assertEqual(interview["suggested_status"], "INTERVIEW")
        applied = apply_email_status(
            self.store, "fixture", "app-email", interview["preview_id"],
            "review-interview-1", "INTERVIEW",
            interview["expected_tracking_sequence"], True,
        )
        self.assertEqual(applied["attribution"], "USER_REPORTED_EMAIL")
        offer = preview_email_status(
            self.store, "fixture", "app-email",
            "We are pleased to offer you the position.",
        )
        self.assertEqual(offer["suggested_status"], "OFFER")
        apply_email_status(
            self.store, "fixture", "app-email", offer["preview_id"],
            "review-offer-1", "OFFER", offer["expected_tracking_sequence"], True,
        )

        body = self._report()
        report, = body["campaigns"]
        self.assertEqual(report["campaign_id"], "campaign-a")
        self.assertEqual(report["source"], "feed-a")
        self.assertEqual(report["applications"], 1)
        self.assertEqual(report["interviews"], 1)
        self.assertEqual(report["outcomes"]["offers"], 1)
        interview_record, = report["drilldown"]["interviews"]
        self.assertEqual(interview_record["attribution"], "USER_REPORTED_EMAIL")
        self.assertEqual(interview_record["kind"], "INTERVIEW")
        offer_record, = report["drilldown"]["outcomes"]["offers"]
        self.assertEqual(offer_record["attribution"], "USER_REPORTED_EMAIL")

    def test_out_of_window_application_and_run_do_not_create_empty_groups(self):
        self._job("job-old", "feed-a")
        self._application("app-old", "job-old",
                          created_at="2026-10-01T12:00:00Z")
        self._receipt("app-old", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-01T12:00:00Z")
        self._job("job-legacy-old", "feed-a")
        self._application("app-legacy-old", "job-legacy-old",
                          created_at="2026-10-01T12:00:00Z")
        self._record_run("old-run", "fixture", "campaign-a",
                         CAMPAIGN_A_SNAPSHOT, finished_at="2026-10-01T12:00:00Z")

        empty = self._report("2026-11-01T00:00:00Z", "2026-11-02T23:59:59Z")
        self.assertEqual(empty["campaigns"], [])

        populated = self._report("2026-10-01T00:00:00Z",
                                 "2026-10-01T23:59:59Z")
        groups = {(item["campaign_id"], item["source"]): item
                  for item in populated["campaigns"]}
        self.assertEqual(groups[("campaign-a", "feed-a")]["applications"], 1)
        self.assertEqual(groups[("campaign-a", "feed-a")]["attribution_coverage"],
                         "DISCOVERY_AND_FUNNEL")
        self.assertEqual(groups[(None, "feed-a")]["applications"], 1)
        self.assertEqual(groups[(None, "feed-a")]["attribution_coverage"],
                         "UNATTRIBUTED")

    def test_stale_malformed_receipt_does_not_poison_newer_valid_link(self):
        self._job("job-receipt-good", "feed-a")
        self._application("app-receipt-good", "job-receipt-good",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("app-receipt-good", "bad\ncampaign", CONFIG_V1,
                      timestamp="2026-10-01T12:00:00Z")
        self._receipt("app-receipt-good", "campaign-a", CONFIG_V2,
                      timestamp="2026-10-08T12:00:00Z")
        self._job("job-receipt-bad", "feed-a")
        self._application("app-receipt-bad", "job-receipt-bad",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("app-receipt-bad", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-01T12:00:00Z")
        self._receipt("app-receipt-bad", "bad\ncampaign", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z")

        body = self._report("2026-10-08T00:00:00Z", "2026-10-09T00:00:00Z")
        groups = {(item["campaign_id"], item["source"]): item
                  for item in body["campaigns"]}
        good = groups[("campaign-a", "feed-a")]["drilldown"]["applications"]
        self.assertEqual(len(good), 1)
        self.assertEqual(good[0]["application_id"], "app-receipt-good")
        self.assertEqual(good[0]["lineage_status"], "ATTRIBUTED")
        self.assertEqual(good[0]["campaign_configuration_version"], CONFIG_V2)
        bad = groups[(None, "feed-a")]["drilldown"]["applications"]
        self.assertEqual(len(bad), 1)
        self.assertEqual(bad[0]["application_id"], "app-receipt-bad")
        self.assertEqual(bad[0]["lineage_status"], "INVALID")

    def test_partially_unresolved_source_observation_stays_unknown(self):
        self._job("job-partial-source")
        self._source_candidate("job-partial-source", "resolved",
                               timestamp="2026-10-01T08:00:00Z",
                               resolved_source=True)
        self._source_candidate("job-partial-source", "unresolved",
                               timestamp="2026-10-01T08:05:00Z",
                               resolved_source=False)
        self._application("app-partial-source", "job-partial-source",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("app-partial-source", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z")
        body = self._report("2026-10-08T00:00:00Z", "2026-10-09T00:00:00Z")
        self.assertEqual(
            [(item["campaign_id"], item["source"], item["applications"])
             for item in body["campaigns"]],
            [("campaign-a", "UNKNOWN", 1)],
        )

    def test_candidate_missing_quality_observation_stays_unknown(self):
        self._job("job-dangling-obs")
        self._source_candidate("job-dangling-obs", "resolved",
                               timestamp="2026-10-01T08:00:00Z",
                               resolved_source=True)
        source_id = "feed-a"
        source = self.sources[source_id]
        company_source_id = self.company_sources[source_id]
        posting_id = "post-job-dangling-obs-dangling"
        raw = {"synthetic": True, "label": "dangling"}
        checksum = hashlib.sha256(
            json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        snapshot_id = identity(posting_id, checksum)
        with self.store.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
            try:
                connection.execute(m.postings.insert().values(
                    id=posting_id, job_id="job-dangling-obs",
                    source=source["endpoint"], source_job_id="native-dangling",
                    source_url=source["endpoint"],
                    application_url=f"https://{source_id}.example.test/apply/dangling",
                    raw=raw, fetched_at="2026-10-01T08:05:00Z",
                ))
                connection.execute(m.posting_snapshots.insert().values(
                    id=snapshot_id, posting_id=posting_id, raw=raw,
                    sha256=checksum, retrieved_at="2026-10-01T08:05:00Z",
                ))
                connection.execute(m.posting_value_candidates.insert().values(
                    id=identity("posting-value", posting_id, "dangling"),
                    posting_id=posting_id,
                    posting_snapshot_id=snapshot_id,
                    company_source_id=company_source_id,
                    quality_observation_id="missing-observation-id",
                    observed_at="2026-10-01T08:05:00Z",
                    first_party_observed=None,
                    normalized={"title": "Role job-dangling-obs", "attributes": {}},
                    application_url="",
                ))
                connection.commit()
            finally:
                connection.exec_driver_sql("PRAGMA foreign_keys = ON")
        self._application("app-dangling-obs", "job-dangling-obs",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("app-dangling-obs", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z")
        body = self._report("2026-10-08T00:00:00Z", "2026-10-09T00:00:00Z")
        self.assertEqual(
            [(item["campaign_id"], item["source"], item["applications"])
             for item in body["campaigns"]],
            [("campaign-a", "UNKNOWN", 1)],
        )

    def test_receipt_with_unparseable_timestamp_fails_closed_as_invalid(self):
        self._job("job-bad-ts", "feed-a")
        self._application("app-bad-ts", "job-bad-ts",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("app-bad-ts", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z")
        self._receipt("app-bad-ts", "campaign-b", CONFIG_V2,
                      timestamp="not-a-timestamp")
        body = self._report("2026-10-08T00:00:00Z", "2026-10-09T00:00:00Z")
        report, = body["campaigns"]
        self.assertIsNone(report["campaign_id"])
        self.assertEqual(report["attribution_coverage"], "UNATTRIBUTED")
        record, = report["drilldown"]["applications"]
        self.assertEqual(record["application_id"], "app-bad-ts")
        self.assertEqual(record["lineage_status"], "INVALID")
        self.assertIsNone(record["campaign_configuration_version"])

    def test_conflicting_config_version_on_same_newest_campaign_clears_version(self):
        self._job("job-conflict-ver", "feed-a")
        self._application("app-conflict-ver", "job-conflict-ver",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("app-conflict-ver", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z", document_version=1)
        self._receipt("app-conflict-ver", "campaign-a", CONFIG_V2,
                      timestamp="2026-10-08T12:00:00Z", document_version=1)
        body = self._report("2026-10-08T00:00:00Z", "2026-10-09T00:00:00Z")
        report, = body["campaigns"]
        self.assertEqual(report["campaign_id"], "campaign-a")
        record, = report["drilldown"]["applications"]
        self.assertEqual(record["lineage_status"], "ATTRIBUTED")
        self.assertIsNone(record["campaign_configuration_version"])

    def test_malformed_document_version_at_newest_timestamp_fails_closed(self):
        self._job("job-bad-dv-new", "feed-a")
        self._application("app-bad-dv-new", "job-bad-dv-new",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("app-bad-dv-new", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z", document_version=2)
        self._receipt("app-bad-dv-new", "campaign-b", CONFIG_V2,
                      timestamp="2026-10-08T12:00:00Z", document_version="v2")
        self._job("job-missing-dv", "feed-a")
        self._application("app-missing-dv", "job-missing-dv",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("app-missing-dv", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z", document_version=2)
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id="prepared-receipt-missing-dv",
                entity_id="app-missing-dv",
                action="DOCUMENTS_PREPARED",
                payload={
                    "profile_version": self.store.profile("fixture")["version"],
                    "preparation_config": {
                        "campaign_id": "campaign-b",
                        "campaign_configuration_version": CONFIG_V2,
                    },
                },
                timestamp="2026-10-08T12:00:00Z",
            ))
        self._job("job-null-dv", "feed-a")
        self._application("app-null-dv", "job-null-dv",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("app-null-dv", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z", document_version=2)
        self._receipt("app-null-dv", "campaign-b", CONFIG_V2,
                      timestamp="2026-10-08T12:00:00Z", document_version=None)
        self._job("job-bad-dv-stale", "feed-a")
        self._application("app-bad-dv-stale", "job-bad-dv-stale",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("app-bad-dv-stale", "campaign-b", CONFIG_V1,
                      timestamp="2026-10-01T12:00:00Z", document_version=-1)
        self._receipt("app-bad-dv-stale", "campaign-a", CONFIG_V2,
                      timestamp="2026-10-08T12:00:00Z", document_version=1)
        body = self._report("2026-10-08T00:00:00Z", "2026-10-09T00:00:00Z")
        groups = {(item["campaign_id"], item["source"]): item
                  for item in body["campaigns"]}
        good, = groups[("campaign-a", "feed-a")]["drilldown"]["applications"]
        self.assertEqual(good["application_id"], "app-bad-dv-stale")
        self.assertEqual(good["lineage_status"], "ATTRIBUTED")
        invalid_apps = {
            item["application_id"]: item
            for item in groups[(None, "feed-a")]["drilldown"]["applications"]
        }
        self.assertEqual(set(invalid_apps), {
            "app-bad-dv-new", "app-missing-dv", "app-null-dv",
        })
        for app_id, item in invalid_apps.items():
            with self.subTest(application_id=app_id):
                self.assertEqual(item["lineage_status"], "INVALID")
                self.assertIsNone(item["campaign_configuration_version"])

    def test_pipeline_status_missing_explicit_attribution_is_excluded(self):
        self._job("job-no-attr", "feed-a")
        self._application("app-no-attr", "job-no-attr",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("app-no-attr", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z")
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id=identity("application-tracking-event", "fixture",
                            "app-no-attr", "missing-attr"),
                entity_id=identity("application-tracking", "fixture",
                                   "app-no-attr"),
                action="APPLICATION_PIPELINE_STATUS",
                payload={"status": "INTERVIEW", "sequence": 1},
                timestamp="2026-10-09T09:00:00Z",
            ))
        body = self._report("2026-10-08T00:00:00Z", "2026-10-10T00:00:00Z")
        report, = body["campaigns"]
        self.assertEqual(report["interviews"], 0)
        self.assertEqual(report["sample_sizes"]["raw_application_events"], 0)
        self.assertEqual(report["outcomes"]["unknown"], 1)
        self.assertEqual(
            [item["application_id"] for item in
             report["drilldown"]["outcomes"]["unknown"]],
            ["app-no-attr"],
        )

    def test_drillthrough_truncates_display_lists_but_keeps_exact_counts(self):
        profile_version = self.store.profile("fixture")["version"]
        count = 501
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), [{
                "id": f"trunc-job-{index:03d}", "company_id": "funnel-company",
                "requisition": f"trunc-job-{index:03d}",
                "title": f"Role {index}", "description": "Synthetic role",
                "skills": ["Python"], "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {"source_id": "feed-a"},
            } for index in range(count)])
            connection.execute(m.routes.insert().values(
                id="trunc-route", job_id="trunc-job-000",
                company_id="funnel-company", provider="mock", tenant="trunc",
                requisition="trunc", url="https://trunc.example.test/route",
            ))
            connection.execute(m.applications.insert(), [{
                "id": f"trunc-app-{index:03d}",
                "job_id": f"trunc-job-{index:03d}",
                "route_id": "trunc-route", "profile_id": "fixture",
                "profile_version": profile_version, "state": "PREPARED",
                "target": "REAL", "fact_ids": [], "trace": [],
                "document_version": 1,
                "created_at": "2026-10-08T12:00:00Z",
            } for index in range(count)])
            connection.execute(m.audit.insert(), [{
                "id": f"trunc-receipt-{index:03d}",
                "entity_id": f"trunc-app-{index:03d}",
                "action": "DOCUMENTS_PREPARED",
                "payload": {
                    "document_version": 1,
                    "profile_version": profile_version,
                    "preparation_config": {
                        "campaign_id": "campaign-a",
                        "campaign_configuration_version": CONFIG_V1,
                    },
                },
                "timestamp": "2026-10-08T12:00:00Z",
            } for index in range(count)])
            connection.execute(m.audit.insert(), [{
                "id": identity("application-tracking-event", "fixture",
                               f"trunc-app-{index:03d}", f"trunc-response-{index:03d}"),
                "entity_id": identity("application-tracking", "fixture",
                                      f"trunc-app-{index:03d}"),
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {"status": "RECRUITER_CONTACT",
                            "attribution": "USER_REPORTED", "sequence": 1},
                "timestamp": "2026-10-09T12:00:00Z",
            } for index in range(count)])

        body = self._report("2026-10-08T00:00:00Z", "2026-10-10T00:00:00Z")
        report, = body["campaigns"]
        self.assertEqual(report["applications"], count)
        self.assertEqual(report["responses"], count)
        self.assertEqual(report["outcomes"]["unknown"], count)
        self.assertEqual(len(report["drilldown"]["applications"]), 500)
        self.assertEqual(len(report["drilldown"]["responses"]), 500)
        self.assertEqual(len(report["drilldown"]["outcomes"]["unknown"]), 500)
        self.assertTrue(report["drilldown"]["truncated"])

    def test_time_window_filters_each_stage_and_preserves_configuration(self):
        self._seed_known_funnel()
        body = self._report("2026-10-10T00:00:00Z", "2026-10-11T12:00:00Z")
        groups = {(item["campaign_id"], item["source"]): item
                  for item in body["campaigns"]}
        feed_a = groups[("campaign-a", "feed-a")]
        # No captured match batch inside this narrower window is UNKNOWN, not 0.
        self.assertIsNone(feed_a["qualified_matches"])
        self.assertEqual(feed_a["sample_sizes"]["match_batches"], 0)
        self.assertEqual(feed_a["applications"], 0)
        # Events are filtered independently by their own event time.
        self.assertEqual(feed_a["responses"], 1)
        self.assertEqual(feed_a["interviews"], 1)
        self.assertEqual(feed_a["outcomes"], {
            "offers": 0, "rejections": 1, "withdrawals": 0, "unknown": 0,
        })
        self.assertEqual(feed_a["configurations"], [deepcopy({
            "id": "campaign-a",
            "name": "Campaign A",
            "criteria": {"include_titles": ["Systems Administrator"]},
            "source_ids": ["feed-a", "feed-b"],
            "updated_at": "2026-10-01T09:00:00.000000+00:00",
        })])
        self.assertEqual(groups[("campaign-a", "UNKNOWN")]["applications"], 1)
        self.assertEqual(groups[("campaign-a", "UNKNOWN")]["outcomes"]["withdrawals"], 0)
        for item in body["campaigns"]:
            for stage in ("qualified_matches", "applications", "responses",
                          "interviews"):
                for record in item["drilldown"][stage]:
                    timestamp = record.get("evaluated_at") or record.get("created_at") \
                        or record.get("occurred_at")
                    self.assertGreaterEqual(timestamp, "2026-10-10T00:00:00.000000+00:00")
                    self.assertLessEqual(timestamp, "2026-10-11T12:00:00.000000+00:00")
            for stage in ("offers", "rejections", "withdrawals"):
                for record in item["drilldown"]["outcomes"][stage]:
                    self.assertGreaterEqual(
                        record["occurred_at"], "2026-10-10T00:00:00.000000+00:00")
                    self.assertLessEqual(
                        record["occurred_at"], "2026-10-11T12:00:00.000000+00:00")

    def test_narrow_window_keeps_application_and_event_cohorts_independent(self):
        self._job("job-old", "feed-a")
        self._application("app-old", "job-old", created_at="2026-10-08T12:00:00Z")
        self._receipt("app-old", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z")
        self._tracking("app-old", "RECRUITER_CONTACT", "2026-10-10T09:00:00Z",
                       1, "old-response")
        self._tracking("app-old", "INTERVIEW", "2026-10-10T10:00:00Z",
                       2, "old-interview")
        self._job("job-old-2", "feed-a")
        self._application("app-old-2", "job-old-2",
                          created_at="2026-10-08T13:00:00Z")
        self._receipt("app-old-2", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T13:00:00Z")
        self._tracking("app-old-2", "RECRUITER_CONTACT", "2026-10-10T09:05:00Z",
                       1, "old2-response")
        self._job("job-new", "feed-a")
        self._application("app-new", "job-new", created_at="2026-10-10T08:00:00Z")
        self._receipt("app-new", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-10T08:00:00Z")

        report, = self._report("2026-10-10T00:00:00Z",
                               "2026-10-10T23:59:59Z")["campaigns"]
        self.assertEqual((report["campaign_id"], report["source"]),
                         ("campaign-a", "feed-a"))
        # Applications are filtered by creation time; events by occurrence time.
        self.assertEqual(report["applications"], 1)
        self.assertEqual(report["responses"], 2)
        self.assertEqual(report["interviews"], 1)
        self.assertEqual(report["outcomes"], {
            "offers": 0, "rejections": 0, "withdrawals": 0, "unknown": 1,
        })
        self.assertEqual(report["sample_sizes"]["applications"], 1)
        self.assertEqual(report["sample_sizes"]["raw_application_events"], 3)
        self.assertEqual(
            report["sample_sizes"]["deduplicated_application_events"], 3)
        self.assertEqual(
            [item["application_id"] for item in
             report["drilldown"]["applications"]],
            ["app-new"],
        )
        self.assertEqual(
            [item["application_id"] for item in
             report["drilldown"]["responses"]],
            ["app-old", "app-old-2"],
        )
        self.assertEqual(
            [item["application_id"] for item in
             report["drilldown"]["interviews"]],
            ["app-old"],
        )
        # Event-time stage records can belong to applications created before
        # the window, so a response/application ratio would mix cohorts.
        application_ids = {
            item["application_id"] for item in
            report["drilldown"]["applications"]
        }
        self.assertNotIn(
            report["drilldown"]["responses"][0]["application_id"],
            application_ids,
        )


class CampaignFunnelProducerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-campaign-funnel-producer-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'producer.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def test_generated_preparation_receipt_attributes_application_to_campaign(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        job_id = self.store.jobs("fixture")[0]["id"]
        save_search_profile(self.store, {
            "id": "campaign-generated",
            "profile_id": "fixture",
            "name": "Generated campaign",
            "enabled": True,
            "include_titles": ["Systems Engineer"],
            "remote": "ANY",
            "source_ids": [],
            "campaign_configuration": {
                "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
                "limits": {"company": 1},
            },
        })
        application_id = prepare(
            self.store, job_id, "fixture", self.root,
            campaign_id="campaign-generated",
        )
        response = self.client.get("/profiles/fixture/campaign-analytics")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        report, = body["campaigns"]
        self.assertEqual(report["campaign_id"], "campaign-generated")
        self.assertEqual(report["campaign_name"], "Generated campaign")
        self.assertEqual(report["applications"], 1)
        self.assertEqual(report["responses"], 0)
        self.assertEqual(report["interviews"], 0)
        self.assertEqual(report["outcomes"]["unknown"], 1)
        self.assertIsNone(report["qualified_matches"])
        self.assertEqual(report["attribution_coverage"], "DISCOVERY_AND_FUNNEL")
        record, = report["drilldown"]["applications"]
        self.assertEqual(record["application_id"], application_id)
        self.assertEqual(record["lineage_status"], "ATTRIBUTED")
        self.assertRegex(record["campaign_configuration_version"],
                         r"^sha256:[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
