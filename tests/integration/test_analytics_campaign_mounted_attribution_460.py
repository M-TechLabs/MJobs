"""Mounted campaign analytics filter and attribution contract for issue #460."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.resume_outcomes import (
    bindings as resume_outcome_bindings,
    events as resume_outcome_events,
)
from packages.persistence.store import Store, identity
from services.company_discovery.quality import record_observation
from services.company_discovery.sources import upsert_company_job_source
from services.dedupe.source_values import record_candidate
from services.discovery.search_history import record_search_history
from services.discovery.search_profiles import save_search_profile
from services.matching import saved_search_results
from tests.integration.test_spine import PROFILE


CONFIG_V1 = "sha256:" + "1" * 64
CONFIG_V2 = "sha256:" + "2" * 64
CONFIG_V3 = "sha256:" + "3" * 64
WINDOW_START = "2026-10-08T00:00:00Z"
WINDOW_END = "2026-10-13T00:00:00Z"


class CampaignMountedAttribution460Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="mjobs-campaign-mounted-460-",
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'campaign-mounted.db').as_posix()}",
        )
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({
            **deepcopy(PROFILE), "id": "other", "email": "other@example.test",
        })
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)
        self._audit_counter = 0
        self._seed_company_and_sources()
        self._save_search("campaign-a", name="Campaign A",
                          source_ids=["feed-a", "feed-b"])
        self._save_search("campaign-b", name="Campaign B",
                          source_ids=["feed-a"])
        self._save_search("campaign-other", profile_id="other",
                          name="Other campaign", source_ids=["feed-a"])
        self._seed_attribution_fixture()

    def _seed_company_and_sources(self):
        self.company_sources = {}
        self.sources = {}
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="m460-company", name="Mounted Attribution Employer",
                domain="",
            ))
            for source_id in ("feed-a", "feed-b"):
                connection.execute(m.job_sources.insert().values(
                    id=source_id, provider="mock", tenant=source_id,
                    name=f"Mounted Feed {source_id[-1].upper()}",
                    enabled=True, strategy="PUBLIC_JSON", capabilities={},
                    poll_interval=300, concurrency=1, request_timeout=10,
                    rate_limit=30, jitter_seconds=0,
                    health_status="HEALTHY", jobs_seen=0,
                ))
                endpoint = f"https://m460-{source_id}.example.test/feed"
                company_source = upsert_company_job_source(
                    connection, company_id="m460-company", provider="mock",
                    tenant_identifier=source_id, public_api_url=endpoint,
                    collection_strategy="UNKNOWN",
                )
                connection.execute(m.company_sources.update().where(
                    m.company_sources.c.id == company_source["id"],
                ).values(collector_source_id=source_id))
                self.company_sources[source_id] = company_source["id"]
                self.sources[source_id] = {
                    "tenant": source_id, "endpoint": endpoint,
                }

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

    def _job(self, job_id, source=None):
        attributes = {"source_id": source} if source else {}
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert().values(
                id=job_id, company_id="m460-company", requisition=job_id,
                title=f"Mounted Role {job_id}",
                description="Synthetic mounted campaign role",
                skills=["Python"], location="Remote", remote_type="REMOTE",
                attributes=attributes,
            ))

    def _ambiguous_source_job(self, job_id):
        self._job(job_id)
        for source_id in ("feed-a", "feed-b"):
            source = self.sources[source_id]
            company_source_id = self.company_sources[source_id]
            posting_id = f"m460-post-{job_id}-{source_id}"
            raw = {"synthetic": True, "source": source_id, "job": job_id}
            encoded = json.dumps(
                raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            )
            checksum = hashlib.sha256(encoded.encode()).hexdigest()
            with self.store.engine.begin() as connection:
                connection.execute(m.postings.insert().values(
                    id=posting_id, job_id=job_id, source=source["endpoint"],
                    source_job_id=f"native-{job_id}-{source_id}",
                    source_url=source["endpoint"],
                    application_url=(
                        f"https://m460-{source_id}.example.test/apply/{job_id}"
                    ),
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
                        "title": f"Mounted Role {job_id}",
                        "description": "Synthetic mounted campaign role",
                        "skills": ["Python"], "location": "Remote",
                        "remote_type": "REMOTE", "requisition": job_id,
                        "attributes": {
                            "provider": "mock", "tenant": source_id,
                            "source_id": source_id,
                            "source_endpoint": source["endpoint"],
                        },
                    },
                )

    def _route(self, job_id):
        route_id = f"m460-route-{job_id}"
        with self.store.engine.begin() as connection:
            connection.execute(m.routes.insert().values(
                id=route_id, job_id=job_id, company_id="m460-company",
                provider="mock", tenant="fixture", requisition=job_id,
                url=f"https://m460-fixture.example.test/{job_id}",
            ))
        return route_id

    def _application(self, application_id, job_id, *, profile_id="fixture",
                     created_at="2026-10-08T12:00:00Z"):
        route_id = self._route(job_id)
        profile_version = self.store.profile(profile_id)["version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.insert().values(
                id=application_id, job_id=job_id, route_id=route_id,
                profile_id=profile_id, profile_version=profile_version,
                state="PREPARED", target="REAL", fact_ids=[], trace=[],
                document_version=1, created_at=created_at,
            ))

    def _receipt(self, application_id, campaign_id, configuration_version=None,
                 *, timestamp="2026-10-08T12:00:00Z", document_version=1):
        self._audit_counter += 1
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id=f"m460-prepared-receipt-{self._audit_counter}",
                entity_id=application_id,
                action="DOCUMENTS_PREPARED",
                payload={
                    "document_version": document_version,
                    "profile_version": self.store.profile("fixture")["version"],
                    "preparation_config": {
                        "campaign_id": campaign_id,
                        "campaign_configuration_version": configuration_version,
                    },
                },
                timestamp=timestamp,
            ))

    def _tracking(self, application_id, status, timestamp, sequence,
                  request_id, *, profile_id="fixture"):
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id=identity("application-tracking-event", profile_id,
                            application_id, request_id),
                entity_id=identity("application-tracking", profile_id,
                                   application_id),
                action="APPLICATION_PIPELINE_STATUS",
                payload={
                    "status": status, "attribution": "USER_REPORTED",
                    "sequence": sequence,
                },
                timestamp=timestamp,
            ))

    def _observe_outcome(self, application_id, kind, observed_at, request_id,
                         *, profile_id="fixture"):
        binding_id = identity("resume-outcome-binding", profile_id, application_id)
        with self.store.engine.begin() as connection:
            existing = connection.execute(select(
                resume_outcome_bindings.c.id,
            ).where(resume_outcome_bindings.c.id == binding_id)).first()
            if existing is None:
                connection.execute(resume_outcome_bindings.insert().values(
                    id=binding_id, profile_id=profile_id,
                    application_id=application_id,
                    document_id=f"m460-doc-{application_id}",
                    document_version=1,
                    document_sha256={"txt": "a" * 64},
                    variant_id=f"m460-variant-{application_id}",
                    reported_at="2026-10-01T00:00:00+00:00",
                    request_id=f"m460-bind-{application_id}",
                    created_at="2026-10-01T00:00:00+00:00",
                ))
            connection.execute(resume_outcome_events.insert().values(
                id=identity("resume-outcome-event", binding_id, request_id),
                binding_id=binding_id, kind=kind, observed_at=observed_at,
                request_id=request_id, created_at=observed_at,
            ))

    def _capture(self, campaign_id, profile_id, request_id, evaluated_at, scores):
        context = saved_search_results.capture_context(
            self.store, profile_id, campaign_id,
        )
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
            "score": float(score), "missing": [], "components": {},
        } for job_id, score in sorted(scores.items())]
        return saved_search_results.persist_captured_results(
            self.store, context=context, request_id=request_id,
            evaluated_at=evaluated_at, results=results,
        )

    def _run(self, run_id, *, campaign_id, snapshot, source="feed-a",
             finished_at="2026-10-08T12:00:00Z", new_jobs=3,
             profile_id="fixture"):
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

    def _seed_attribution_fixture(self):
        snapshot_a_v1 = {
            "id": "campaign-a", "name": "Campaign A",
            "criteria": {"include_titles": ["Systems Administrator"]},
            "source_ids": ["feed-a", "feed-b"],
            "updated_at": "2026-10-01T09:00:00Z",
        }
        snapshot_a_v2 = {
            **deepcopy(snapshot_a_v1), "name": "Campaign A revised",
            "criteria": {"include_titles": ["Systems Administrator"]},
            "updated_at": "2026-10-02T09:00:00Z",
        }
        snapshot_b = {
            "id": "campaign-b", "name": "Campaign B",
            "criteria": {"include_titles": ["Systems Administrator"]},
            "source_ids": ["feed-a"],
            "updated_at": "2026-10-01T09:00:00Z",
        }
        snapshot_other = {
            "id": "campaign-other", "name": "Other campaign",
            "criteria": {"include_titles": ["Other role"]},
            "source_ids": ["feed-a"],
            "updated_at": "2026-10-01T09:00:00Z",
        }

        for job_id, source in (
            ("m460-job-q1", "feed-a"),
            ("m460-job-q2", "feed-a"),
            ("m460-job-outside", "feed-a"),
            ("m460-job-app1", "feed-a"),
            ("m460-job-app2", "feed-b"),
            ("m460-job-appb", "feed-a"),
            ("m460-job-legacy", "feed-a"),
            ("m460-job-app-ambig", "feed-a"),
            ("m460-job-app-invalid", "feed-b"),
            ("m460-job-old", "feed-a"),
            ("m460-job-unknown", "feed-a"),
            ("m460-job-other", "feed-a"),
        ):
            self._job(job_id, source)
        self._ambiguous_source_job("m460-job-ambig")

        self._capture(
            "campaign-a", "fixture", "m460-batch-outside",
            "2026-10-07T10:00:00Z", {"m460-job-outside": 99},
        )
        self._capture(
            "campaign-a", "fixture", "m460-batch-1",
            "2026-10-08T10:00:00Z",
            {"m460-job-q1": 80, "m460-job-q2": 40},
        )
        self._capture(
            "campaign-a", "fixture", "m460-batch-2",
            "2026-10-09T10:00:00Z",
            {"m460-job-q1": 90, "m460-job-ambig": 85},
        )
        self._capture(
            "campaign-b", "fixture", "m460-batch-b",
            "2026-10-09T11:00:00Z", {"m460-job-q1": 88},
        )
        self._capture(
            "campaign-other", "other", "m460-batch-other",
            "2026-10-09T11:00:00Z", {"m460-job-other": 100},
        )

        self._run(
            "m460-run-a-old", campaign_id="campaign-a",
            snapshot=snapshot_a_v1, finished_at="2026-10-07T12:00:00Z",
            new_jobs=9,
        )
        self._run(
            "m460-run-a-1", campaign_id="campaign-a",
            snapshot=snapshot_a_v1, source="feed-a",
            finished_at="2026-10-08T12:00:00Z", new_jobs=4,
        )
        self._run(
            "m460-run-a-2", campaign_id="campaign-a",
            snapshot=snapshot_a_v2, source="feed-b",
            finished_at="2026-10-09T12:00:00Z", new_jobs=2,
        )
        self._run(
            "m460-run-b-1", campaign_id="campaign-b",
            snapshot=snapshot_b, source="feed-a",
            finished_at="2026-10-09T13:00:00Z", new_jobs=1,
        )
        self._run(
            "m460-run-other", campaign_id="campaign-other",
            snapshot=snapshot_other, source="feed-a",
            finished_at="2026-10-09T13:00:00Z", new_jobs=77,
            profile_id="other",
        )

        self._application("m460-app-1", "m460-job-app1",
                          created_at="2026-10-08T12:00:00Z")
        self._receipt("m460-app-1", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-08T12:00:00Z")
        self._application("m460-app-2", "m460-job-app2",
                          created_at="2026-10-09T09:00:00Z")
        self._receipt("m460-app-2", "campaign-a", CONFIG_V2,
                      timestamp="2026-10-09T09:00:00Z")
        self._application("m460-app-b", "m460-job-appb",
                          created_at="2026-10-09T10:00:00Z")
        self._receipt("m460-app-b", "campaign-b", CONFIG_V3,
                      timestamp="2026-10-09T10:00:00Z")
        self._application("m460-app-legacy", "m460-job-legacy",
                          created_at="2026-10-10T11:00:00Z")
        self._application("m460-app-ambiguous", "m460-job-app-ambig",
                          created_at="2026-10-10T12:00:00Z")
        self._receipt("m460-app-ambiguous", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-10T12:00:00Z")
        self._receipt("m460-app-ambiguous", "campaign-b", CONFIG_V3,
                      timestamp="2026-10-10T12:00:00Z")
        self._application("m460-app-invalid", "m460-job-app-invalid",
                          created_at="2026-10-10T13:00:00Z")
        self._receipt("m460-app-invalid", "bad\ncampaign", CONFIG_V1,
                      timestamp="2026-10-10T13:00:00Z")
        self._application("m460-app-old", "m460-job-old",
                          created_at="2026-10-07T09:00:00Z")
        self._receipt("m460-app-old", "campaign-a", CONFIG_V1,
                      timestamp="2026-10-07T09:00:00Z")
        self._application("m460-app-unknown", "m460-job-unknown",
                          created_at="2026-10-11T12:00:00Z")
        self._receipt("m460-app-unknown", "campaign-a", CONFIG_V2,
                      timestamp="2026-10-11T12:00:00Z")
        self._application("m460-app-other", "m460-job-other",
                          profile_id="other",
                          created_at="2026-10-09T09:00:00Z")
        self._receipt("m460-app-other", "campaign-other", CONFIG_V1,
                      timestamp="2026-10-09T09:00:00Z")

        self._tracking("m460-app-1", "APPLIED", "2026-10-08T12:30:00Z",
                       1, "m460-app1-applied")
        self._tracking("m460-app-1", "RECRUITER_CONTACT",
                       "2026-10-10T09:00:00Z", 2, "m460-app1-response-1")
        self._tracking("m460-app-1", "RECRUITER_CONTACT",
                       "2026-10-10T09:05:00Z", 3, "m460-app1-response-2")
        self._tracking("m460-app-1", "INTERVIEW", "2026-10-11T10:00:00Z",
                       4, "m460-app1-interview")
        self._tracking("m460-app-1", "OFFER", "2026-10-12T09:00:00Z",
                       5, "m460-app1-offer")
        self._observe_outcome("m460-app-1", "RESPONSE",
                              "2026-10-10T09:01:00Z", "m460-out-app1-response")
        self._observe_outcome("m460-app-1", "INTERVIEW",
                              "2026-10-11T10:01:00Z", "m460-out-app1-interview")
        self._observe_outcome("m460-app-1", "OFFER",
                              "2026-10-12T09:01:00Z", "m460-out-app1-offer")

        self._tracking("m460-app-2", "RECRUITER_CONTACT",
                       "2026-10-10T10:00:00Z", 1, "m460-app2-response")
        self._tracking("m460-app-2", "REJECTED", "2026-10-11T09:00:00Z",
                       2, "m460-app2-rejection")
        self._observe_outcome("m460-app-2", "REJECTED",
                              "2026-10-11T09:10:00Z", "m460-out-app2-rejection")

        self._tracking("m460-app-b", "WITHDRAWN", "2026-10-12T10:00:00Z",
                       1, "m460-appb-withdrawal")
        self._observe_outcome("m460-app-b", "WITHDRAWN",
                              "2026-10-12T10:05:00Z", "m460-out-appb-withdrawal")
        self._tracking("m460-app-legacy", "RECRUITER_CONTACT",
                       "2026-10-10T09:30:00Z", 1, "m460-legacy-response")
        self._observe_outcome("m460-app-legacy", "RESPONSE",
                              "2026-10-10T09:31:00Z", "m460-out-legacy-response")
        self._tracking("m460-app-ambiguous", "REJECTED",
                       "2026-10-12T11:00:00Z", 1, "m460-ambiguous-rejection")
        self._tracking("m460-app-old", "RECRUITER_CONTACT",
                       "2026-10-08T09:30:00Z", 1, "m460-old-response")
        self._tracking("m460-app-other", "OFFER", "2026-10-11T09:00:00Z",
                       1, "m460-other-offer", profile_id="other")

    def _report(self, *, params=None, profile_id="fixture"):
        response = self.client.get(
            f"/profiles/{profile_id}/campaign-analytics",
            params=params or {},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_mounted_filter_and_attribution_reconcile_synthetic_funnel(self):
        body = self._report(params={
            "start_at": WINDOW_START,
            "end_at": WINDOW_END,
        })
        self.assertEqual(body["profile_id"], "fixture")
        self.assertEqual(body["window"], {
            "start_at": "2026-10-08T00:00:00.000000+00:00",
            "end_at": "2026-10-13T00:00:00.000000+00:00",
        })
        self.assertIn("causal", " ".join(body["limitations"]).lower())
        self.assertNotIn("other", [group["campaign_id"] for group in body["campaigns"]])
        self.assertNotIn("m460-app-other", str(body))

        groups = {
            (group["campaign_id"], group["source"]): group
            for group in body["campaigns"]
        }
        self.assertEqual(set(groups), {
            ("campaign-a", "feed-a"),
            ("campaign-a", "feed-b"),
            ("campaign-a", "UNKNOWN"),
            ("campaign-b", "feed-a"),
            (None, "feed-a"),
            (None, "feed-b"),
        })

        campaign_a_feed_a = groups[("campaign-a", "feed-a")]
        self.assertEqual(campaign_a_feed_a["attribution_coverage"],
                         "DISCOVERY_AND_FUNNEL")
        self.assertEqual(campaign_a_feed_a["discovered_jobs"], 4)
        self.assertEqual(campaign_a_feed_a["qualified_matches"], 1)
        self.assertEqual(campaign_a_feed_a["applications"], 2)
        self.assertEqual(campaign_a_feed_a["responses"], 2)
        self.assertEqual(campaign_a_feed_a["interviews"], 1)
        self.assertEqual(campaign_a_feed_a["outcomes"], {
            "offers": 1, "rejections": 0, "withdrawals": 0, "unknown": 1,
        })
        self.assertEqual(campaign_a_feed_a["sample_sizes"], {
            "search_runs": 1,
            "runs_with_new_job_counts": 1,
            "runs_missing_new_job_counts": 0,
            "match_batches": 2,
            "match_results": 2,
            "applications": 2,
            "raw_application_events": 8,
            "deduplicated_application_events": 4,
            "outcome_unknown": 1,
        })
        self.assertEqual(
            [record["job_id"] for record in
             campaign_a_feed_a["drilldown"]["qualified_matches"]],
            ["m460-job-q1"],
        )
        self.assertEqual(
            campaign_a_feed_a["drilldown"]["qualified_matches"][0]["score"],
            80.0,
        )
        self.assertEqual(
            [record["application_id"] for record in
             campaign_a_feed_a["drilldown"]["applications"]],
            ["m460-app-1", "m460-app-unknown"],
        )
        self.assertEqual(
            [(record["application_id"],
              record["campaign_configuration_version"])
             for record in campaign_a_feed_a["drilldown"]["applications"]],
            [("m460-app-1", CONFIG_V1),
             ("m460-app-unknown", CONFIG_V2)],
        )
        # app-old was created before the window but its response occurred inside
        # the window: per-stage filtering keeps the event without inventing an
        # in-window application row.
        self.assertEqual(
            [record["application_id"] for record in
             campaign_a_feed_a["drilldown"]["responses"]],
            ["m460-app-old", "m460-app-1"],
        )
        self.assertEqual(
            [record["application_id"] for record in
             campaign_a_feed_a["drilldown"]["interviews"]],
            ["m460-app-1"],
        )
        self.assertEqual(
            [record["application_id"] for record in
             campaign_a_feed_a["drilldown"]["outcomes"]["offers"]],
            ["m460-app-1"],
        )
        self.assertEqual(
            [record["application_id"] for record in
             campaign_a_feed_a["drilldown"]["outcomes"]["unknown"]],
            ["m460-app-unknown"],
        )
        self.assertEqual(
            sorted(item["name"] for item in
                   campaign_a_feed_a["configurations"]),
            ["Campaign A"],
        )
        self.assertEqual(
            campaign_a_feed_a["time_series"],
            [
                {
                    "date": "2026-10-08", "search_runs": 1,
                    "runs_with_new_job_counts": 1, "known_new_jobs": 4,
                    "discovered_jobs": 4, "qualified_matches": 1,
                    "applications": 1, "responses": 1, "interviews": 0,
                    "offers": 0, "rejections": 0, "withdrawals": 0,
                },
                {
                    "date": "2026-10-10", "search_runs": 0,
                    "runs_with_new_job_counts": 0, "known_new_jobs": 0,
                    "discovered_jobs": None, "qualified_matches": 0,
                    "applications": 0, "responses": 1, "interviews": 0,
                    "offers": 0, "rejections": 0, "withdrawals": 0,
                },
                {
                    "date": "2026-10-11", "search_runs": 0,
                    "runs_with_new_job_counts": 0, "known_new_jobs": 0,
                    "discovered_jobs": None, "qualified_matches": 0,
                    "applications": 1, "responses": 0, "interviews": 1,
                    "offers": 0, "rejections": 0, "withdrawals": 0,
                },
                {
                    "date": "2026-10-12", "search_runs": 0,
                    "runs_with_new_job_counts": 0, "known_new_jobs": 0,
                    "discovered_jobs": None, "qualified_matches": 0,
                    "applications": 0, "responses": 0, "interviews": 0,
                    "offers": 1, "rejections": 0, "withdrawals": 0,
                },
            ],
        )

        campaign_a_feed_b = groups[("campaign-a", "feed-b")]
        self.assertEqual(
            sorted(item["name"] for item in
                   campaign_a_feed_b["configurations"]),
            ["Campaign A revised"],
        )
        self.assertEqual(campaign_a_feed_b["discovered_jobs"], 2)
        self.assertEqual(campaign_a_feed_b["qualified_matches"], 0)
        self.assertEqual(campaign_a_feed_b["sample_sizes"]["match_results"], 0)
        self.assertEqual(campaign_a_feed_b["sample_sizes"]["match_batches"], 2)
        self.assertEqual(campaign_a_feed_b["applications"], 1)
        self.assertEqual(campaign_a_feed_b["responses"], 1)
        self.assertEqual(campaign_a_feed_b["outcomes"], {
            "offers": 0, "rejections": 1, "withdrawals": 0, "unknown": 0,
        })
        self.assertEqual(campaign_a_feed_b["sample_sizes"]["raw_application_events"], 3)
        self.assertEqual(
            campaign_a_feed_b["sample_sizes"]["deduplicated_application_events"],
            2,
        )

        unknown_source = groups[("campaign-a", "UNKNOWN")]
        self.assertEqual(unknown_source["qualified_matches"], 1)
        self.assertEqual(unknown_source["sample_sizes"]["match_results"], 1)
        self.assertEqual([item["job_id"] for item in
                          unknown_source["drilldown"]["qualified_matches"]],
                         ["m460-job-ambig"])
        self.assertEqual(unknown_source["applications"], 0)

        campaign_b = groups[("campaign-b", "feed-a")]
        self.assertEqual(campaign_b["discovered_jobs"], 1)
        self.assertEqual(campaign_b["qualified_matches"], 1)
        self.assertEqual(campaign_b["applications"], 1)
        self.assertEqual(campaign_b["outcomes"], {
            "offers": 0, "rejections": 0, "withdrawals": 1, "unknown": 0,
        })
        self.assertEqual(campaign_b["sample_sizes"]["raw_application_events"], 2)
        self.assertEqual(
            campaign_b["sample_sizes"]["deduplicated_application_events"], 1,
        )

        unattributed_feed_a = groups[(None, "feed-a")]
        self.assertEqual(unattributed_feed_a["attribution_coverage"],
                         "UNATTRIBUTED")
        self.assertIsNone(unattributed_feed_a["qualified_matches"])
        self.assertEqual(unattributed_feed_a["applications"], 2)
        self.assertEqual(unattributed_feed_a["responses"], 1)
        self.assertEqual(unattributed_feed_a["outcomes"], {
            "offers": 0, "rejections": 1, "withdrawals": 0, "unknown": 1,
        })
        self.assertEqual(
            [(record["application_id"], record["lineage_status"])
             for record in unattributed_feed_a["drilldown"]["applications"]],
            [("m460-app-legacy", "MISSING"),
             ("m460-app-ambiguous", "AMBIGUOUS")],
        )
        self.assertEqual(unattributed_feed_a["configurations"], [])

        unattributed_feed_b = groups[(None, "feed-b")]
        self.assertEqual(unattributed_feed_b["applications"], 1)
        self.assertEqual(unattributed_feed_b["outcomes"], {
            "offers": 0, "rejections": 0, "withdrawals": 0, "unknown": 1,
        })
        self.assertEqual(
            unattributed_feed_b["drilldown"]["applications"][0]["lineage_status"],
            "INVALID",
        )

        for group in body["campaigns"]:
            drilldown = group["drilldown"]
            if group["qualified_matches"] is not None:
                self.assertEqual(
                    len(drilldown["qualified_matches"]),
                    group["qualified_matches"],
                )
            else:
                self.assertEqual(drilldown["qualified_matches"], [])
            self.assertEqual(len(drilldown["applications"]),
                             group["applications"])
            self.assertEqual(len(drilldown["responses"]), group["responses"])
            self.assertEqual(len(drilldown["interviews"]), group["interviews"])
            self.assertEqual(len(drilldown["outcomes"]["offers"]),
                             group["outcomes"]["offers"])
            self.assertEqual(len(drilldown["outcomes"]["rejections"]),
                             group["outcomes"]["rejections"])
            self.assertEqual(len(drilldown["outcomes"]["withdrawals"]),
                             group["outcomes"]["withdrawals"])
            self.assertEqual(len(drilldown["outcomes"]["unknown"]),
                             group["outcomes"]["unknown"])
            self.assertFalse(drilldown["truncated"])

        with self.store.engine.connect() as connection:
            expected_in_window_apps = connection.execute(
                select(func.count()).select_from(m.applications).where(
                    m.applications.c.profile_id == "fixture",
                    m.applications.c.created_at >= WINDOW_START,
                    m.applications.c.created_at <= WINDOW_END,
                )
            ).scalar_one()
        self.assertEqual(expected_in_window_apps, 7)
        self.assertEqual(
            sum(group["applications"] for group in body["campaigns"]),
            expected_in_window_apps,
        )
        self.assertEqual(
            self._report(params={"start_at": WINDOW_START, "end_at": WINDOW_END}),
            body,
        )

    def test_mounted_attribution_persists_and_reads_back_after_store_reopen(self):
        params = {"start_at": WINDOW_START, "end_at": WINDOW_END}
        expected = self._report(params=params)
        group = next(
            group for group in expected["campaigns"]
            if (group["campaign_id"], group["source"]) == ("campaign-a", "feed-a")
        )
        raw_event_ids = [
            record["event_id"]
            for record in (
                group["drilldown"]["responses"]
                + group["drilldown"]["interviews"]
                + group["drilldown"]["outcomes"]["offers"]
            )
        ]
        self.assertEqual(len(raw_event_ids), 4)

        reopened = Store(self.store.url)
        self.addCleanup(reopened.engine.dispose)
        with reopened.engine.connect() as connection:
            stored_event_ids = {
                row[0] for row in connection.execute(
                    select(m.audit.c.id).where(
                        m.audit.c.action == "APPLICATION_PIPELINE_STATUS",
                        m.audit.c.id.in_(raw_event_ids),
                    )
                )
            }
        self.assertEqual(stored_event_ids, set(raw_event_ids))

        with TestClient(create_app(
            reopened, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        )) as client:
            response = client.get(
                "/profiles/fixture/campaign-analytics", params=params,
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), expected)

    def test_mounted_window_filters_stages_without_inventing_cohorts(self):
        narrow = self._report(params={
            "start_at": "2026-10-10T08:55:00Z",
            "end_at": "2026-10-10T09:05:00Z",
        })
        self.assertEqual(narrow["window"], {
            "start_at": "2026-10-10T08:55:00.000000+00:00",
            "end_at": "2026-10-10T09:05:00.000000+00:00",
        })
        group, = narrow["campaigns"]
        self.assertEqual((group["campaign_id"], group["source"]),
                         ("campaign-a", "feed-a"))
        self.assertEqual(group["sample_sizes"]["search_runs"], 0)
        self.assertIsNone(group["discovered_jobs"])
        self.assertIsNone(group["qualified_matches"])
        self.assertEqual(group["sample_sizes"]["match_batches"], 0)
        self.assertEqual(group["applications"], 0)
        self.assertEqual(group["responses"], 1)
        self.assertEqual(group["interviews"], 0)
        self.assertEqual(group["outcomes"], {
            "offers": 0, "rejections": 0, "withdrawals": 0, "unknown": 0,
        })
        self.assertEqual(group["sample_sizes"]["raw_application_events"], 3)
        self.assertEqual(
            group["sample_sizes"]["deduplicated_application_events"], 1,
        )
        self.assertEqual(group["attribution_coverage"], "DISCOVERY_AND_FUNNEL")
        self.assertEqual(
            sorted(item["name"] for item in group["configurations"]),
            ["Campaign A"],
        )
        self.assertEqual(
            [record["event_id"] for record in group["drilldown"]["responses"]],
            [identity("application-tracking-event", "fixture",
                      "m460-app-1", "m460-app1-response-1")],
        )
        self.assertEqual(group["drilldown"]["applications"], [])
        self.assertEqual(group["drilldown"]["outcomes"]["unknown"], [])

        outside = self._report(params={
            "start_at": "2026-10-14T00:00:00Z",
        })
        self.assertEqual(outside["campaigns"], [])

        open_ended = self._report(params={"end_at": WINDOW_END})
        open_groups = {
            (group["campaign_id"], group["source"]): group
            for group in open_ended["campaigns"]
        }
        self.assertEqual(open_groups[("campaign-a", "feed-a")]["discovered_jobs"], 13)
        self.assertEqual(
            open_groups[("campaign-a", "feed-a")]["sample_sizes"]["search_runs"], 2,
        )
        self.assertEqual(
            open_groups[("campaign-a", "feed-a")]["qualified_matches"], 2,
        )

    def test_mounted_profile_and_response_scope_fail_closed(self):
        self.assertEqual(
            self._report(profile_id="other")["campaigns"][0]["campaign_id"],
            "campaign-other",
        )
        missing = self.client.get("/profiles/missing/campaign-analytics")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(
            missing.json()["detail"],
            {"code": "CAMPAIGN_ANALYTICS_PROFILE_NOT_FOUND"},
        )

        from unittest.mock import patch
        mismatch = self._report(
            profile_id="fixture", params={"start_at": WINDOW_START},
        )
        with patch(
            "services.discovery.campaign_analytics.campaign_analytics",
            return_value={**mismatch, "profile_id": "other"},
        ):
            response = self.client.get(
                "/profiles/fixture/campaign-analytics",
                params={"start_at": WINDOW_START},
            )
        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(
            response.json()["detail"],
            {"code": "CAMPAIGN_ANALYTICS_SCOPE_MISMATCH"},
        )
        self.assertNotIn("campaigns", response.json())

        wrong_window = {**mismatch, "window": {
            "start_at": "2026-10-09T00:00:00.000000+00:00",
            "end_at": None,
        }}
        with patch(
            "services.discovery.campaign_analytics.campaign_analytics",
            return_value=wrong_window,
        ):
            response = self.client.get(
                "/profiles/fixture/campaign-analytics",
                params={"start_at": WINDOW_START},
            )
        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(
            response.json()["detail"],
            {"code": "CAMPAIGN_ANALYTICS_RESPONSE_INVALID"},
        )
        self.assertNotIn("campaigns", response.json())

        def group_of(report_body, campaign_id, source):
            return next(
                group for group in report_body["campaigns"]
                if (group["campaign_id"], group["source"])
                == (campaign_id, source)
            )

        def assert_response_invalid(mutated):
            with patch(
                "services.discovery.campaign_analytics.campaign_analytics",
                return_value=mutated,
            ):
                response = self.client.get(
                    "/profiles/fixture/campaign-analytics",
                    params={"start_at": WINDOW_START},
                )
            self.assertEqual(response.status_code, 500, response.text)
            self.assertEqual(
                response.json()["detail"],
                {"code": "CAMPAIGN_ANALYTICS_RESPONSE_INVALID"},
            )
            self.assertNotIn("campaigns", response.json())

        attributed_wrong_coverage = deepcopy(mismatch)
        group_of(
            attributed_wrong_coverage, "campaign-a", "feed-a",
        )["attribution_coverage"] = "UNATTRIBUTED"
        assert_response_invalid(attributed_wrong_coverage)

        unattributed_wrong_name = deepcopy(mismatch)
        group_of(
            unattributed_wrong_name, None, "feed-a",
        )["campaign_name"] = "Campaign A revised"
        assert_response_invalid(unattributed_wrong_name)

        unattributed_batches = deepcopy(mismatch)
        group_of(
            unattributed_batches, None, "feed-b",
        )["sample_sizes"]["match_batches"] = 1
        assert_response_invalid(unattributed_batches)

        mismatched_drilldown = deepcopy(mismatch)
        group_of(
            mismatched_drilldown, "campaign-a", "feed-a",
        )["drilldown"]["responses"].pop()
        assert_response_invalid(mismatched_drilldown)

        missing_event_attribution = deepcopy(mismatch)
        group_of(
            missing_event_attribution, "campaign-a", "feed-a",
        )["drilldown"]["responses"][0]["attribution"] = ""
        assert_response_invalid(missing_event_attribution)

        wrong_coverage_funnel = deepcopy(mismatch)
        group_of(
            wrong_coverage_funnel, "campaign-a", "feed-a",
        )["attribution_coverage"] = "DISCOVERY_ONLY"
        assert_response_invalid(wrong_coverage_funnel)

        mismatched_time_series = deepcopy(mismatch)
        group_of(
            mismatched_time_series, "campaign-a", "feed-a",
        )["time_series"][0]["known_new_jobs"] = 0
        assert_response_invalid(mismatched_time_series)

    def test_mounted_response_guard_rejects_semantic_attribution_conflicts(self):
        from copy import deepcopy
        from unittest.mock import patch

        params = {"start_at": WINDOW_START}
        base = self._report(params=params)

        def group_of(report_body, campaign_id, source):
            return next(
                group for group in report_body["campaigns"]
                if (group["campaign_id"], group["source"])
                == (campaign_id, source)
            )

        mutations = []

        def add(label, mutate):
            mutated = deepcopy(base)
            mutate(mutated)
            mutations.append((label, mutated))

        def incomplete_totals_marked_complete(body):
            group = group_of(body, "campaign-a", "feed-a")
            group["sample_sizes"]["runs_with_new_job_counts"] -= 1
            group["sample_sizes"]["runs_missing_new_job_counts"] += 1
            group["time_series"][0]["runs_with_new_job_counts"] -= 1
            group["time_series"][0]["discovered_jobs"] = None

        add(
            "attributed application lineage mismatch",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["applications"][0].update(
                lineage_status="MISSING",
            ),
        )
        add(
            "unattributed application marked attributed",
            lambda body: group_of(
                body, None, "feed-a",
            )["drilldown"]["applications"][0].update(
                lineage_status="ATTRIBUTED",
            ),
        )
        add(
            "unknown outcome overlaps a known outcome",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["outcomes"]["unknown"][0].update(
                application_id="m460-app-1",
            ),
        )
        add(
            "response stage carries an offer kind",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["responses"][0].update(kind="OFFER"),
        )
        add(
            "event carries an unknown attribution",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["responses"][0].update(
                attribution="MODEL_INFERRED",
            ),
        )
        add(
            "malformed application configuration version",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["applications"][0].update(
                campaign_configuration_version="not-a-sha256",
            ),
        )
        add(
            "day discovered total disagrees with known jobs",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["time_series"][0].update(discovered_jobs=3),
        )
        add(
            "incomplete discovered total marked complete",
            incomplete_totals_marked_complete,
        )
        add(
            "duplicate campaign source group",
            lambda body: body["campaigns"].append(
                deepcopy(group_of(body, "campaign-a", "feed-a")),
            ),
        )
        add(
            "missing observational limitations",
            lambda body: body.update(limitations=[]),
        )
        add(
            "limitations omit non-causal disclosure",
            lambda body: body.update(limitations=["Observational summaries only."]),
        )
        add(
            "configuration id disagrees with campaign",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["configurations"][0].update(id="campaign-other"),
        )
        add(
            "configuration lacks valid criteria",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["configurations"][0].update(criteria=[]),
        )

        for label, mutated in mutations:
            with self.subTest(label=label):
                with patch(
                    "services.discovery.campaign_analytics.campaign_analytics",
                    return_value=mutated,
                ):
                    response = self.client.get(
                        "/profiles/fixture/campaign-analytics",
                        params=params,
                    )
                self.assertEqual(
                    response.status_code, 500,
                    f"{label}: {response.text}",
                )
                self.assertEqual(
                    response.json()["detail"],
                    {"code": "CAMPAIGN_ANALYTICS_RESPONSE_INVALID"},
                )
                self.assertNotIn("campaigns", response.json())

    def test_mounted_response_guard_rejects_typed_record_and_window_conflicts(self):
        from copy import deepcopy
        from unittest.mock import patch

        params = {"start_at": WINDOW_START, "end_at": WINDOW_END}
        base = self._report(params=params)

        def group_of(report_body, campaign_id, source):
            return next(
                group for group in report_body["campaigns"]
                if (group["campaign_id"], group["source"])
                == (campaign_id, source)
            )

        mutations = []

        def add(label, mutate):
            mutated = deepcopy(base)
            mutate(mutated)
            mutations.append((label, mutated))

        def duplicate_response_event(body):
            group = group_of(body, "campaign-a", "feed-a")
            group["responses"] += 1
            group["drilldown"]["responses"].append(
                deepcopy(group["drilldown"]["responses"][0]),
            )
            group["sample_sizes"]["raw_application_events"] += 1
            group["sample_sizes"]["deduplicated_application_events"] += 1

        def empty_discovery_only_group(body):
            group = group_of(body, "campaign-a", "feed-a")
            group.update({
                "attribution_coverage": "DISCOVERY_ONLY",
                "qualified_matches": None,
                "applications": 0,
                "responses": 0,
                "interviews": 0,
                "outcomes": {
                    "offers": 0, "rejections": 0, "withdrawals": 0,
                    "unknown": 0,
                },
                "known_new_jobs": 0,
                "discovered_jobs": None,
                "time_series": [],
                "drilldown": {
                    "search_runs": [],
                    "search_runs_truncated": False,
                    "qualified_matches": [],
                    "applications": [],
                    "responses": [],
                    "interviews": [],
                    "outcomes": {
                        "offers": [], "rejections": [], "withdrawals": [],
                        "unknown": [],
                    },
                    "truncated": False,
                },
            })
            group["sample_sizes"].update({
                "search_runs": 0,
                "runs_with_new_job_counts": 0,
                "runs_missing_new_job_counts": 0,
                "match_batches": 0,
                "match_results": 0,
                "applications": 0,
                "raw_application_events": 0,
                "deduplicated_application_events": 0,
                "outcome_unknown": 0,
            })

        add(
            "observed-outcome record carries pipeline-only response kind",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["responses"][0].update(
                record_kind="OBSERVED_OUTCOME", kind="RECRUITER_CONTACT",
            ),
        )
        add(
            "pipeline record carries observed-outcome-only response kind",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["responses"][0].update(
                record_kind="PIPELINE_STATUS", kind="RESPONSE",
            ),
        )
        add(
            "observed-outcome record carries pipeline-only interview kind",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["interviews"][0].update(
                record_kind="OBSERVED_OUTCOME", kind="TECHNICAL_INTERVIEW",
            ),
        )
        add(
            "duplicate response event and application counted twice",
            duplicate_response_event,
        )
        add(
            "qualified match below the strong-match threshold",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["qualified_matches"][0].update(score=74.9),
        )
        add(
            "match results without any match batch",
            lambda body: group_of(
                body, None, "feed-b",
            )["sample_sizes"].update(match_results=1),
        )
        add(
            "discovery-only coverage without any search run",
            empty_discovery_only_group,
        )
        add(
            "response occurred before the requested window",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["responses"][0].update(
                occurred_at="2026-10-07T23:59:59.000000+00:00",
            ),
        )
        add(
            "response occurred after the requested window",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["responses"][0].update(
                occurred_at="2026-10-13T00:00:00.000001+00:00",
            ),
        )
        add(
            "application created outside the requested window",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["applications"][0].update(
                created_at="2026-10-14T00:00:00.000000+00:00",
            ),
        )
        add(
            "application lacks a durable created timestamp",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["applications"][0].update(created_at=None),
        )
        add(
            "match evaluated before the requested window",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["qualified_matches"][0].update(
                evaluated_at="2026-10-07T23:59:59.000000+00:00",
            ),
        )
        add(
            "search run finished after the requested window",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["search_runs"][0].update(
                finished_at="2026-10-13T00:00:00.000001+00:00",
            ),
        )
        add(
            "time series day outside the requested window",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["time_series"][0].update(date="2026-10-14"),
        )
        def daily_response_negative(body):
            group = group_of(body, "campaign-a", "feed-a")
            group["time_series"][0]["responses"] = -1

        def daily_response_sum_mismatch(body):
            group = group_of(body, "campaign-a", "feed-a")
            group["time_series"][0]["responses"] = group["responses"] + 1

        add(
            "time series daily funnel count is negative",
            daily_response_negative,
        )
        add(
            "time series daily funnel sum disagrees with group total",
            daily_response_sum_mismatch,
        )
        add(
            "causal limitation disclosure only matches the word because",
            lambda body: body.update(
                limitations=[
                    "Causal effectiveness is established because outcomes rose.",
                ],
            ),
        )
        add(
            "campaign source carries uncanonical whitespace",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            ).update(source=" feed-a "),
        )
        add(
            "unattributed group carries a configured source label",
            lambda body: group_of(
                body, None, "feed-a",
            ).update(source_label="feed-a"),
        )
        add(
            "application carries an unrecognized target",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["applications"][0].update(target="MODEL"),
        )
        add(
            "event lacks a target label",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["responses"][0].pop("target"),
        )
        add(
            "event carries an unrecognized target",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["responses"][0].update(target="MODEL"),
        )
        add(
            "local-only breakdown lacks required fields",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            ).update(local_only={"applications": 0}),
        )
        add(
            "local-only breakdown exceeds reported totals",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["local_only"].update(responses=99),
        )
        add(
            "local-only breakdown disagrees with mock drilldown records",
            lambda body: group_of(
                body, "campaign-a", "feed-a",
            )["drilldown"]["responses"][0].update(target="MOCK"),
        )

        for label, mutated in mutations:
            with self.subTest(label=label):
                with patch(
                    "services.discovery.campaign_analytics.campaign_analytics",
                    return_value=mutated,
                ):
                    response = self.client.get(
                        "/profiles/fixture/campaign-analytics",
                        params=params,
                    )
                self.assertEqual(
                    response.status_code, 500,
                    f"{label}: {response.text}",
                )
                self.assertEqual(
                    response.json()["detail"],
                    {"code": "CAMPAIGN_ANALYTICS_RESPONSE_INVALID"},
                )
                self.assertNotIn("campaigns", response.json())

    def test_ordinary_mounted_analytics_routes_remain_read_only(self):
        # The ordinary routes defined in main.py and apps/api/analytics.py are
        # exercised read-only against the same isolated synthetic store.
        tables = (
            "applications", "audit_events", "canonical_jobs",
            "application_routes", "posting_value_candidates",
        )
        before = {table: self.store.count(table) for table in tables}
        report = self.client.get(
            "/profiles/fixture/analytics", params={"days": 90},
        )
        self.assertEqual(report.status_code, 200, report.text)
        self.assertEqual(report.json()["profile_id"], "fixture")
        attribution = self.client.get(
            "/analytics/source-attribution", params={"profile_id": "fixture"},
        )
        self.assertEqual(attribution.status_code, 200, attribution.text)
        self.assertEqual(attribution.json()["profile_id"], "fixture")
        other_attribution = self.client.get(
            "/analytics/source-attribution", params={"profile_id": "other"},
        )
        self.assertEqual(other_attribution.status_code, 200, other_attribution.text)
        self.assertEqual(other_attribution.json()["profile_id"], "other")
        self.assertNotIn("other@example.test", attribution.text)
        self.assertNotIn("other@example.test", other_attribution.text)
        self.assertEqual(
            {table: self.store.count(table) for table in tables}, before,
        )


if __name__ == "__main__":
    unittest.main()
