"""Controlled mounted evidence for MJ-REQ-155 / #156.

The company-enrollment fixture joins discovery, shortlist, preparation, question
review, explicit mock confirmation, tracking and analytics on one local job.
The aggregator fixture proves reciprocal Greenhouse bootstrap and deduplication,
then exercises the preserved-route review and local preparation for a REAL
target. The application API refuses mock execution on that target.
"""
from copy import deepcopy
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from playwright.sync_api import expect
from sqlalchemy import select, update

from cli.ui_navigation import navigate_to_tab
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.public_client import PublicCompanyClient
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.greenhouse import Greenhouse
from services.discovery.sources.remotive import (
    API_URL as REMOTIVE_API_URL,
    company_slug,
)
from services.applications.attempt_history import read_attempt_history
from services.tracking.applications import read_application_tracking
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.browser.test_mock_run_controls import MockRunBrowserHarness, ROOT
from tests.browser.encrypted_mock_session_runner import EncryptedMockSessionMixin
from tests.integration.test_remotive import RAW_REMOTIVE_PAYLOAD
from tests.integration.test_spine import PROFILE


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file() and os.environ.get("MJOBS_RUN_ENCRYPTED_MOCK_JOURNEY_156") == "1", "Build apps/web and set MJOBS_RUN_ENCRYPTED_MOCK_JOURNEY_156=1 to run this fixture proof")
class ContinuousCompanyPipelineBrowserTests(EncryptedMockSessionMixin, MockRunBrowserHarness):
    def seed_workflow(self):
        # Start with zero jobs/sources so company enrollment produces the
        # canonical job inside the test, while withholding fixture_question
        # approval to prove the preflight review gate before mock confirmation.
        profile = deepcopy(PROFILE)
        answer = next(
            row for row in profile["answers"] if row["id"] == "fixture_question"
        )
        answer["question"] = "Approved fixture answer"
        answer["verified"] = False
        answer["user_approved"] = False
        self.store.save_profile(profile)
        self.store.save_profile(
            {**deepcopy(PROFILE), "id": "other", "email": "other@example.test"}
        )
        self.job = None
        self.app_id = None

    def open_initial_view(self):
        self.page.reload(wait_until="domcontentloaded")
        expect(self.page.get_by_label("Active profile", exact=True)).to_have_value(
            "fixture"
        )
        expect(
            self.page.get_by_text("External submission OFF", exact=True)
        ).to_be_visible()

    def _api_json(self, path):
        response = self.context.request.get(self.origin + path)
        try:
            self.assertEqual(response.status, 200, response.text())
            return response.json()
        finally:
            response.dispose()

    def client_application(self):
        return self._api_json(f"/profiles/fixture/applications/{self.app_id}")

    def client_documents(self):
        return self._api_json(
            f"/profiles/fixture/applications/{self.app_id}/documents"
        )["documents"]

    def client_profile(self):
        return self._api_json("/profiles/fixture")

    def client_receipt(self, request_id):
        return self._api_json(
            f"/profiles/fixture/applications/{self.app_id}/mock-runs/{request_id}"
        )

    def _assert_aggregator_v2_receipts(
        self, request_row, parent_id, parent_attempt, source
    ):
        """Verify the persisted V2 chain and V2-bound native import manifest."""
        from packages.domain.employer_verification import verification_policy_snapshot
        from services.company_discovery.aggregator_bootstrap import (
            bootstrap_schemas,
            canonical_digest,
        )

        pending_schema, native_schema, envelope_schema, fixture_marker = bootstrap_schemas(2)
        pending = request_row["domain_evidence"][0]
        binding = pending["binding"]
        policy = verification_policy_snapshot(self.store.profile("fixture"))
        self.assertEqual(pending["schema"], pending_schema)
        self.assertEqual(pending["version"], 2)
        self.assertEqual(binding["verification_policy"], policy)
        self.assertEqual(binding["verification_policy_sha256"], canonical_digest(policy))
        self.assertIsNotNone(binding["verification_policy"]["activation_id"])
        self.assertEqual(policy["profile_id"], binding["profile_id"])
        self.assertEqual(policy["profile_version"], binding["profile_version"])
        self.assertEqual(binding["request_id"], request_row["id"])
        self.assertEqual(binding["candidate_id"], request_row["candidate_id"])
        self.assertEqual(binding["trigger_job_id"], request_row["trigger_job_id"])
        self.assertEqual(binding["company_id"], request_row["company_id"])
        self.assertEqual(binding["request_revision"], request_row["revision"])
        self.assertEqual(binding["parent_operation_id"], parent_id)
        self.assertEqual(binding["parent_operation_attempt"], parent_attempt)

        with self.store.engine.connect() as connection:
            candidate = connection.execute(
                select(m.posting_value_candidates).where(
                    m.posting_value_candidates.c.id == binding["candidate_id"]
                )
            ).mappings().one()
            snapshot = connection.execute(
                select(m.posting_snapshots).where(
                    m.posting_snapshots.c.id == binding["posting_snapshot_id"]
                )
            ).mappings().one()
            quality = connection.execute(
                select(m.source_quality_observations).where(
                    m.source_quality_observations.c.id
                    == binding["quality_observation_id"]
                )
            ).mappings().one()
            trigger_posting = connection.execute(
                select(m.postings).where(m.postings.c.id == candidate["posting_id"])
            ).mappings().one()
            parent_operation = connection.execute(
                select(m.operations).where(m.operations.c.id == parent_id)
            ).mappings().one()
            current_request = connection.execute(
                select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == request_row["id"]
                )
            ).mappings().one()
            child_operation = connection.execute(
                select(m.operations).where(
                    m.operations.c.id == request_row["operation_id"]
                )
            ).mappings().one()
            bound_source = connection.execute(
                select(m.company_sources).where(m.company_sources.c.id == source["id"])
            ).mappings().one()
            domain_proof = current_request["domain_evidence"][2]
            verified_domain = connection.execute(
                select(m.company_domains).where(
                    m.company_domains.c.id == domain_proof["domain_id"]
                )
            ).mappings().one()

        self.assertEqual(candidate["posting_id"], trigger_posting["id"])
        self.assertEqual(candidate["posting_snapshot_id"], snapshot["id"])
        self.assertEqual(candidate["quality_observation_id"], quality["id"])
        self.assertEqual(candidate["company_source_id"], binding["company_source_id"])
        candidate_attributes = candidate["normalized"].get("attributes", {})
        self.assertEqual(candidate_attributes["source_endpoint"], REMOTIVE_API_URL)
        self.assertEqual(snapshot["posting_id"], trigger_posting["id"])
        self.assertEqual(snapshot["sha256"], binding["raw_sha256"])
        self.assertEqual(quality["configured_source_id"], binding["source_id"])
        self.assertIsNone(quality["company_source_id"])
        self.assertEqual(quality["source_endpoint"], binding["source_snapshot"]["endpoint"])
        self.assertTrue(quality["succeeded"])
        self.assertEqual(trigger_posting["source"], REMOTIVE_API_URL)
        self.assertEqual(trigger_posting["source_url"], REMOTIVE_API_URL)
        expected_trigger_source_job_id = identity(
            identity("remotive", company_slug("Example Systems Inc.")), "1001"
        )
        self.assertEqual(
            trigger_posting["source_job_id"], expected_trigger_source_job_id
        )
        self.assertEqual(trigger_posting["raw"]["id"], 1001)
        self.assertEqual(trigger_posting["job_id"], request_row["trigger_job_id"])
        self.assertEqual(parent_operation["kind"], "DISCOVER")
        self.assertEqual(parent_operation["params"]["source_id"], binding["source_id"])
        self.assertEqual(parent_operation["attempt_count"], parent_attempt)
        self.assertEqual(parent_operation["params"]["request_id"], binding["parent_request_id"])

        params = child_operation["params"]
        self.assertEqual(params["aggregator_bootstrap"], pending_schema)
        self.assertEqual(params["aggregator_bootstrap_version"], 2)
        self.assertEqual(params["fixture_aggregator_bootstrap"], fixture_marker)
        self.assertEqual(params["discovery_request_id"], request_row["id"])
        self.assertEqual(params["aggregator_bootstrap_pending_sha256"], pending["sha256"])
        self.assertEqual(child_operation["state"], "COMPLETED")
        self.assertEqual(current_request["authorization"], "AGGREGATOR_BOOTSTRAP_VERIFIED")
        self.assertEqual(current_request["domain_evidence"][0], pending)
        self.assertEqual(len(current_request["domain_evidence"]), 3)
        envelope = current_request["domain_evidence"][1]
        receipt = envelope["receipt"]
        self.assertEqual(envelope["schema"], envelope_schema)
        self.assertEqual(envelope["version"], 2)
        self.assertEqual(envelope["binding"], binding)
        self.assertEqual(envelope["pending_sha256"], pending["sha256"])
        self.assertEqual(
            envelope["sha256"],
            canonical_digest({key: value for key, value in envelope.items() if key != "sha256"}),
        )
        self.assertEqual(receipt["schema"], native_schema)
        self.assertEqual(receipt["version"], 2)
        self.assertEqual(receipt["execution_scope"], "CONTROLLED_TRANSPORT")
        self.assertEqual(receipt["pending_sha256"], pending["sha256"])
        self.assertEqual(receipt["verification_policy_sha256"], binding["verification_policy_sha256"])
        self.assertEqual(
            receipt["sha256"],
            canonical_digest({key: value for key, value in receipt.items() if key != "sha256"}),
        )
        self.assertEqual(receipt["selected_requisition"], binding["selected_requisition"])
        self.assertEqual(receipt["native"]["provider"], "greenhouse")
        self.assertEqual(receipt["native"]["tenant"], "acme")
        self.assertEqual(receipt["native"]["job_id"], "1001")
        self.assertEqual(receipt["native"]["absolute_url"], receipt["employer_url"])
        self.assertTrue(receipt["discovery_chain"])
        self.assertTrue(receipt["origin_policies"])
        self.assertEqual(domain_proof["domain"], "acme.example")
        self.assertEqual(current_request["revision"], request_row["revision"])
        self.assertEqual(verified_domain["verification_method"], "FIRST_PARTY_JOB_LINK")
        proof_record = json.loads(verified_domain["evidence"][1])
        self.assertEqual(proof_record["method"], native_schema)
        self.assertEqual(proof_record["request_id"], request_row["id"])
        self.assertEqual(proof_record["native_job_id"], "1001")
        self.assertEqual(
            proof_record["verification_policy_sha256"],
            binding["verification_policy_sha256"],
        )

        with self.store.engine.connect() as connection:
            verified_audit = connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == request_row["id"],
                    m.audit.c.action == "COMPANY_DISCOVERY_AGGREGATOR_BOOTSTRAP_VERIFIED",
                )
            ).mappings().one()
            acquired_audit = connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == request_row["company_id"],
                    m.audit.c.action == "COMPANY_DOMAIN_ACQUIRED",
                )
            ).mappings().one()
            source_audit = connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == request_row["company_id"],
                    m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                )
            ).mappings().one()
            native_import_audit = connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == bound_source["collector_source_id"],
                    m.audit.c.action == "SOURCE_COLLECTION_COMPLETE",
                )
            ).mappings().one()
            import_quality = connection.execute(
                select(m.source_quality_observations).where(
                    m.source_quality_observations.c.id
                    == native_import_audit["payload"]["native_inventory"]["quality_observation_id"]
                )
            ).mappings().one()
            native_manifest = native_import_audit["payload"]["native_inventory"]
            native_entry = next(
                item for item in native_manifest["manifest"]
                if item["source_job_id"] == "1001"
            )
            imported_candidate = connection.execute(
                select(m.posting_value_candidates).where(
                    m.posting_value_candidates.c.id == native_entry["candidate_id"]
                )
            ).mappings().one()
            imported_snapshot = connection.execute(
                select(m.posting_snapshots).where(
                    m.posting_snapshots.c.id == native_entry["snapshot_id"]
                )
            ).mappings().one()
            imported_posting = connection.execute(
                select(m.postings).where(m.postings.c.id == native_entry["posting_id"])
            ).mappings().one()

        self.assertEqual(verified_audit["payload"]["native_job_id"], "1001")
        self.assertEqual(verified_audit["payload"]["candidate_id"], binding["candidate_id"])
        self.assertEqual(verified_audit["payload"]["receipt_sha256"], envelope["sha256"])
        self.assertEqual(verified_audit["payload"]["verification_policy_sha256"], binding["verification_policy_sha256"])
        self.assertEqual(acquired_audit["payload"]["method"], native_schema)
        self.assertEqual(acquired_audit["payload"]["request_id"], request_row["id"])
        self.assertEqual(acquired_audit["payload"]["receipt_sha256"], receipt["sha256"])
        self.assertEqual(source_audit["payload"]["discovery_request_id"], request_row["id"])
        self.assertEqual(source_audit["payload"]["discovery_operation_id"], request_row["operation_id"])
        self.assertEqual(source_audit["payload"]["aggregator_envelope_sha256"], envelope["sha256"])
        self.assertEqual(source_audit["payload"]["verification_policy_sha256"], binding["verification_policy_sha256"])

        # The inventory receipt has its own schema_version=1; it is bound to
        # the durable V2 bootstrap receipt and exact triggering lineage.
        self.assertEqual(native_manifest["schema_version"], 1)
        self.assertEqual(native_manifest["status"], "AVAILABLE")
        self.assertEqual(native_manifest["discovery_request_id"], request_row["id"])
        self.assertEqual(native_manifest["child_operation_id"], request_row["operation_id"])
        self.assertEqual(
            native_manifest["child_operation_attempt"], child_operation["attempt_count"]
        )
        self.assertEqual(native_manifest["parent_operation_id"], parent_id)
        self.assertEqual(native_manifest["parent_operation_attempt"], parent_attempt)
        self.assertEqual(
            native_manifest["sha256"],
            canonical_digest({key: value for key, value in native_manifest.items() if key != "sha256"}),
        )
        self.assertEqual(native_manifest["pending_sha256"], pending["sha256"])
        self.assertEqual(native_manifest["bootstrap_receipt_sha256"], receipt["sha256"])
        self.assertEqual(native_manifest["quality_observation_id"], import_quality["id"])
        self.assertEqual(imported_candidate["posting_id"], imported_posting["id"])
        self.assertEqual(imported_candidate["posting_snapshot_id"], imported_snapshot["id"])
        self.assertEqual(imported_candidate["company_source_id"], bound_source["id"])
        self.assertEqual(imported_candidate["quality_observation_id"], import_quality["id"])
        self.assertEqual(imported_snapshot["posting_id"], imported_posting["id"])
        self.assertEqual(imported_snapshot["sha256"], native_entry["snapshot_sha256"])
        self.assertEqual(imported_snapshot["raw"]["id"], 1001)
        self.assertEqual(imported_candidate["normalized"]["requisition"], "1001")
        self.assertEqual(imported_posting["source_job_id"], "1001")
        self.assertEqual(imported_posting["job_id"], request_row["trigger_job_id"])
        self.assertEqual(native_entry["canonical_job_id"], request_row["trigger_job_id"])
        self.assertEqual(import_quality["configured_source_id"], bound_source["collector_source_id"])
        self.assertIsNone(import_quality["company_source_id"])
        self.assertTrue(import_quality["succeeded"])
        self.assertEqual(import_quality["source_endpoint"], bound_source["endpoint"])

    def _import_aggregator_trigger_through_verified_bootstrap(self):
        """Create one local-only aggregator-to-employer causal lineage.

        The collector and COMPANY_DISCOVER worker use their real persistence
        paths. Only their HTTP boundaries are replaced with bounded synthetic
        responses; neither public HTTP nor external submission is enabled.
        """
        from workers.dispatch import enqueue_operation
        from workers.operations import claim
        from workers.tasks import execute_operation

        profile = deepcopy(self.store.profile("fixture"))
        preferences = deepcopy(profile["preferences"])
        preferences.setdefault("company_discovery", {}).update(
            company_discovery_enabled=True,
            employer_verification={
                "version": 1,
                "mode": "GREENHOUSE_RECIPROCAL_V1",
                "activation_id": None,
            },
        )
        profile["preferences"] = preferences
        self.store.save_profile(profile, expected_version=profile["version"])

        source_id = configure_source(self.store, "default", provider="remotive")
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.job_sources)
                .where(m.job_sources.c.id == source_id)
                .values(rate_limit=1)
            )
        row = deepcopy(RAW_REMOTIVE_PAYLOAD["jobs"][0])
        row["company_name"] = "Example Systems Inc."
        row["description"] += (
            '<p><a href="https://job-boards.greenhouse.io/acme/jobs/1001">'
            "Apply to this job</a></p>"
        )
        feed_requests = []

        def feed(request):
            feed_requests.append(str(request.url))
            self.assertEqual(
                (request.method, request.url.host, request.url.path),
                ("GET", "remotive.com", "/api/remote-jobs"),
            )
            return httpx.Response(
                200, json={"jobs": [row], "job-count": 1}, request=request
            )

        parent_request_id = "pipeline-156-" + uuid4().hex
        parent_id = enqueue_operation(
            self.store,
            "DISCOVER",
            "fixture",
            {
                "source_id": source_id,
                "profile_version": self.store.profile("fixture")["version"],
                "request_id": parent_request_id,
            },
        )
        parent = claim(self.store, parent_id)
        self.assertIsNotNone(parent)
        collected = collect_source(
            self.store,
            source_id,
            "fixture",
            transport=httpx.MockTransport(feed),
            parent_operation_id=parent_id,
            parent_operation_attempt=parent["attempt_count"],
        )
        self.assertEqual(collected["jobs_seen"], 1)
        self.assertEqual(len(feed_requests), 1)
        remotive_source_job_id = identity(
            identity("remotive", company_slug("Example Systems Inc.")), "1001"
        )

        with self.store.engine.connect() as connection:
            request_row = dict(
                connection.execute(
                    select(m.company_discovery_requests).where(
                        m.company_discovery_requests.c.authorization
                        == "AGGREGATOR_BOOTSTRAP_PENDING"
                    )
                ).mappings().one()
            )
            parent_posting = dict(
                connection.execute(
                    select(m.postings)
                    .where(
                        m.postings.c.source == REMOTIVE_API_URL,
                        m.postings.c.source_job_id == remotive_source_job_id,
                    )
                ).mappings().one()
            )
        self.assertEqual(request_row["authorization"], "AGGREGATOR_BOOTSTRAP_PENDING")
        self.assertEqual(request_row["trigger_job_id"], parent_posting["job_id"])
        self.assertEqual(parent_posting["source"], REMOTIVE_API_URL)
        self.assertEqual(parent_posting["source_url"], REMOTIVE_API_URL)
        self.assertEqual(parent_posting["source_job_id"], remotive_source_job_id)
        self.assertEqual(parent_posting["raw"]["id"], 1001)
        pending_binding = request_row["domain_evidence"][0]["binding"]
        self.assertEqual(pending_binding["parent_operation_id"], parent_id)
        self.assertEqual(pending_binding["parent_request_id"], parent_request_id)
        self.assertEqual(pending_binding["request_id"], request_row["id"])
        self.assertEqual(pending_binding["trigger_job_id"], parent_posting["job_id"])

        title = "Senior Python Engineer"
        job_url = "https://acme.example/careers/listing/senior-python-engineer/1001"
        apply_url = "https://acme.example/careers/apply/senior-python-engineer/1001"
        from tests.integration.test_official_domain_canonical_apply_proof import (
            _apply_page,
            _job_page,
        )

        native_job = {
            "id": 1001,
            "title": title,
            "absolute_url": job_url,
            "content": "<p>Build Python SQL backend services.</p>",
        }
        inventory = [
            dict(native_job),
            {
                "id": 1002,
                "title": "Python Engineer",
                "content": "<p>Build Python and SQL services for the employer.</p>",
                "absolute_url": "https://boards.greenhouse.io/acme/jobs/1002",
            },
            {
                "id": 1003,
                "title": "Data Engineer",
                "content": "<p>Build Python and SQL data pipelines for the employer.</p>",
                "absolute_url": "https://boards.greenhouse.io/acme/jobs/1003",
            },
        ]
        public_requests = []

        def public_request(_client, url, _deadline):
            public_requests.append(url)
            request = httpx.Request("GET", url)
            parsed = request.url
            if parsed.path == "/robots.txt":
                return httpx.Response(
                    200, text="User-agent: *\nAllow: /", request=request
                )
            if (
                parsed.host == "boards-api.greenhouse.io"
                and parsed.path == "/v1/boards/acme/jobs/1001"
            ):
                return httpx.Response(200, json=native_job, request=request)
            if url == job_url:
                return httpx.Response(
                    200,
                    text=_job_page(
                        canonical=job_url,
                        job_url=job_url,
                        job_id="1001",
                        title=title,
                        company="Example Systems Inc.",
                        apply_href=apply_url,
                    ).replace("https://employer.example", "https://acme.example"),
                    request=request,
                )
            if url == apply_url:
                return httpx.Response(
                    200,
                    text=_apply_page(
                        iframe_src=(
                            "https://job-boards.greenhouse.io/embed/"
                            "job_app?for=acme&token=1001"
                        )
                    ),
                    request=request,
                )
            return httpx.Response(404, request=request)

        def greenhouse_get(_greenhouse, suffix, params=None):
            if not suffix:
                return {"name": "Example Systems Inc."}
            return {"jobs": deepcopy(inventory)}

        from services.company_discovery.aggregator_bootstrap import BudgetedPublicClient
        from services.company_discovery.aggregator_workflow import corroborate_aggregator_job

        real_resolver = corroborate_aggregator_job

        def controlled_resolver(*args, **kwargs):
            return real_resolver(
                *args, client_factory=BudgetedPublicClient, **kwargs
            )

        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }
        with patch.dict(os.environ, environment), patch.object(
            PublicCompanyClient, "_request_once", public_request
        ), patch.object(Greenhouse, "_get", greenhouse_get), patch(
            "services.company_discovery.aggregator_workflow.corroborate_aggregator_job",
            controlled_resolver,
        ):
            bootstrap = execute_operation(request_row["operation_id"])

        self.assertEqual(bootstrap["status"], "COMPLETED", bootstrap)
        self.assertTrue(public_requests)
        self.assertEqual(self.posts, [])
        self.assertFalse(self.external)
        with self.store.engine.connect() as connection:
            completed_operation = connection.execute(
                select(m.operations).where(
                    m.operations.c.id == request_row["operation_id"]
                )
            ).mappings().one()
        self.assertEqual(completed_operation["kind"], "COMPANY_DISCOVER")
        self.assertEqual(completed_operation["state"], "COMPLETED")
        source_view = self._api_json("/company-sources/view?profile_id=fixture")
        native_sources = [
            row for row in source_view["company_sources"]
            if row["provider"] == "greenhouse"
            and row["tenant"] == "acme"
            and row["company_id"] == request_row["company_id"]
        ]
        self.assertEqual(len(native_sources), 1)
        source = native_sources[0]
        self.assertEqual(source["provider"], "greenhouse")
        self.assertEqual(source["tenant"], "acme")
        self.assertEqual(source["company_id"], request_row["company_id"])
        self.assertTrue(source["enabled"])
        self._assert_aggregator_v2_receipts(
            request_row, parent_id, parent["attempt_count"], source
        )

        # The source-native 1001 posting must dedupe onto the exact same
        # canonical job selected from the imported aggregator trigger.
        self.job = next(
            row
            for row in self.store.jobs("fixture")
            if row["id"] == request_row["trigger_job_id"]
        )
        self.assertEqual(str(self.job["requisition"]), "1001")
        self.assertEqual(self.job["title"], title)
        self.assertIsNotNone(self.job["match_score"])
        self.assertGreater(self.job["match_score"], 0)
        postings = self.store.job(self.job["id"], profile_id="fixture")["postings"]
        self.assertEqual(
            {posting["source"] for posting in postings},
            {REMOTIVE_API_URL, source["quality"]["source_endpoint"]},
        )
        self.assertEqual(self.job["posting_count"], 2)
        self.aggregator_company_id = request_row["company_id"]
        self.aggregator_request_id = request_row["id"]

        # This existing deterministic negative proves missing employer
        # verification consent blocks the queued bootstrap before any fetch:
        # tests/integration/test_aggregator_bootstrap_worker.py::
        # AggregatorBootstrapWorkerTests.test_queued_v1_without_employer_verification_consent_blocks_before_egress
        self.assertEqual(self.store.count("applications"), 0)
        return request_row, source

    def test_company_enrollment_shortlist_review_confirmation_tracking_and_analytics(self):
        self._run_connected_pipeline(aggregator_origin=False)

    def test_aggregator_bootstrap_preserves_route_review_and_assisted_preparation(self):
        self._run_connected_pipeline(aggregator_origin=True)

    def _run_connected_pipeline(self, *, aggregator_origin):
        settings = self._api_json("/settings")
        self.assertEqual(settings["operation_mode"], "FIXTURE")
        self.assertFalse(settings["external_submission_enabled"])
        self.assertEqual(self.store.count("canonical_jobs"), 0)
        self.assertEqual(self.store.count("company_job_sources"), 0)
        self.assertEqual(self.store.count("applications"), 0)

        # 1. Keep the original explicit company-enrollment path, and add a
        # second case whose upstream operation is the real aggregator collector
        # followed by verified first-party bootstrap on the same fixture DB.
        if aggregator_origin:
            request_row, seeded_source = (
                self._import_aggregator_trigger_through_verified_bootstrap()
            )
            discovery_queued = {
                "status": "COMPLETED",
                "company_id": request_row["company_id"],
                "operation_id": request_row["operation_id"],
            }
            expected_jobs, expected_postings = 3, 4
            self.assertIsNotNone(self.job["match_score"])
            self.assertGreater(self.job["match_score"], 0)
            company_source_expectation = seeded_source
        else:
            discovery_response = self.context.request.post(
                f"{self.origin}/companies/discovery",
                data={
                    "company_name": "Example Systems Inc.",
                    "company_website": f"{self.fixture}/company",
                    "reason": "USER_ADDED_COMPANY",
                    "profile_id": "fixture",
                    "request_id": "mj-req-156-company-enrollment",
                },
            )
            try:
                self.assertEqual(discovery_response.status, 202, discovery_response.text())
                discovery_queued = discovery_response.json()
            finally:
                discovery_response.dispose()
            self.assertEqual(discovery_queued["status"], "QUEUED", discovery_queued)
            self.run_worker(discovery_queued["operation_id"], refresh_panel=False)
            expected_jobs, expected_postings = 2, 4
            self.job = None
            company_source_expectation = None

        self.assertEqual(self.store.count("companies"), 1)
        self.assertEqual(
            self.store.count("company_job_sources"), 2 if aggregator_origin else 1
        )
        self.assertEqual(self.store.count("company_ats_tenants"), 1)
        self.assertEqual(self.store.count("canonical_jobs"), expected_jobs)
        self.assertEqual(self.store.count("job_postings"), expected_postings)
        if aggregator_origin:
            with self.store.engine.connect() as connection:
                persisted_sources = [
                    dict(row)
                    for row in connection.execute(
                        select(m.company_sources).where(
                            m.company_sources.c.company_id
                            == discovery_queued["company_id"]
                        )
                    ).mappings()
                ]
            self.assertEqual(
                {
                    (row["provider"], row["tenant"], row["endpoint"])
                    for row in persisted_sources
                },
                {
                    ("remotive", "default", REMOTIVE_API_URL),
                    (
                        "greenhouse",
                        "acme",
                        seeded_source["quality"]["source_endpoint"],
                    ),
                },
            )
            self.assertEqual(
                {row["id"] for row in persisted_sources},
                {request_row["company_source_id"], seeded_source["id"]},
            )
            self.assertEqual(
                [
                    row
                    for row in persisted_sources
                    if row["id"] == seeded_source["id"]
                ],
                [row for row in persisted_sources if row["provider"] == "greenhouse"],
            )

        if not aggregator_origin:
            self.job = next(
                row for row in self.store.jobs("fixture") if row["requisition"] == "B"
            )
            self.assertEqual(self.job["title"], "Data Engineer")
            self.assertEqual(self.job["match_score"], 100)
            self.assertEqual(self.job["posting_count"], 1)

        # Verify the enrolled company source in Sources UI and API readback.
        self.page.reload(wait_until="domcontentloaded")
        expect(self.page.get_by_label("Active profile", exact=True)).to_have_value(
            "fixture"
        )
        navigate_to_tab(self.page, "Sources")
        sources_view = self._api_json("/company-sources/view?profile_id=fixture")
        if aggregator_origin:
            self.assertEqual(len(sources_view["company_sources"]), 2)
            native_sources = [
                row for row in sources_view["company_sources"]
                if row["id"] == seeded_source["id"]
                and row["company_id"] == discovery_queued["company_id"]
            ]
            self.assertEqual(len(native_sources), 1)
            self.assertEqual(
                {
                    (row["provider"], row["tenant"], row["quality"]["source_endpoint"])
                    for row in sources_view["company_sources"]
                },
                {
                    ("remotive", "default", REMOTIVE_API_URL),
                    (
                        "greenhouse",
                        "acme",
                        seeded_source["quality"]["source_endpoint"],
                    ),
                },
            )
            self.assertEqual(
                {row["id"] for row in sources_view["company_sources"]},
                {request_row["company_source_id"], seeded_source["id"]},
            )
            company_source = native_sources[0]
        else:
            self.assertEqual(len(sources_view["company_sources"]), 1)
            company_source = sources_view["company_sources"][0]
        self.assertEqual(company_source["company_id"], discovery_queued["company_id"])
        self.assertEqual(company_source["company_name"], "Example Systems Inc.")
        self.assertEqual(
            company_source["provider"],
            "greenhouse" if aggregator_origin else "mock-ats",
        )
        self.assertEqual(
            company_source["tenant"], "acme" if aggregator_origin else "example"
        )
        if company_source_expectation is not None:
            self.assertEqual(company_source["id"], company_source_expectation["id"])
        self.assertEqual(
            company_source["collection_strategy"],
            "API" if aggregator_origin else "FIXTURE",
        )
        self.assertTrue(company_source["discovered_automatically"])
        self.assertTrue(company_source["enabled"])
        self.assertTrue(
            any(
                event["action"] == "COMPANY_SOURCE_DISCOVERED"
                for event in company_source["provenance"]["events"]
            )
        )
        source_card = self.page.locator(f'[data-source-id="{company_source["id"]}"]')
        expect(source_card).to_be_visible()
        expect(source_card).to_contain_text("Example Systems Inc.")
        expect(source_card).to_contain_text(
            "greenhouse / acme" if aggregator_origin else "mock-ats / example"
        )

        # 2. Shortlist ranking via application_priority and Pipeline readiness.
        navigate_to_tab(self.page, "Jobs")
        with self.page.expect_response(
            lambda response: response.request.method == "GET"
            and "/jobs" in response.url
            and "sort=application_priority" in response.url
        ) as shortlisted:
            self.page.get_by_label("Sort", exact=True).select_option(
                "application_priority"
            )
        self.assertEqual(shortlisted.value.status, 200, shortlisted.value.text())
        shortlisted_job = next(
            row
            for row in shortlisted.value.json()["jobs"]
            if row["id"] == self.job["id"]
        )
        self.assertIsNotNone(shortlisted_job["application_priority_score"])
        self.assertIn(shortlisted_job["application_priority_band"], {"HIGH", "NORMAL"})

        job_card = self.page.locator(".job-card").filter(has_text=self.job["title"])
        expect(job_card).to_be_visible()
        job_card.click()
        priority_panel = self.page.get_by_role(
            "region", name="Application priority explanation", exact=True
        )
        expect(priority_panel).to_be_visible()
        expect(priority_panel).to_contain_text("Priority band")
        expect(priority_panel).to_contain_text("Match score")
        expect(priority_panel).to_contain_text("Application priority is advisory only.")
        priority_api = self._api_json(
            f"/profiles/fixture/jobs/{self.job['id']}/application-priority"
        )
        self.assertEqual(priority_api["job_id"], self.job["id"])
        self.assertTrue(priority_api["advisory"])
        self.assertFalse(priority_api["affects_match_score"])

        navigate_to_tab(self.page, "Pipeline")
        self.workbench = self.page.get_by_role("region", name="Pipeline workbench")
        expect(self.workbench).to_be_visible()
        expect(self.workbench).to_contain_text(self.job["title"])
        workbench_snapshot = self._api_json("/profiles/fixture/pipeline-workbench")
        workbench_item = next(
            row
            for row in workbench_snapshot["items"]
            if row["job_id"] == self.job["id"]
        )
        if aggregator_origin:
            self._verify_aggregator_route_review(workbench_item, company_source)
            return
        self.assertEqual(workbench_item["stage"], "READY_TO_PREPARE")
        self.assertTrue(workbench_item["can_prepare"])

        # A cover letter names the company only after the user confirms it.
        confirmed = self.context.request.post(
            f"{self.origin}/profiles/fixture/jobs/{self.job['id']}/fixture-company-identity",
            data={"confirmed_company_name": self.job["company"]},
        )
        self.assertEqual(confirmed.status, 200, confirmed.text())

        # 3. Reviewed document preparation, blocked preflight gate, and re-prepare.
        row = self.workbench.locator("li.fact").filter(
            has=self.page.get_by_role("heading", name=self.job["title"], exact=True)
        )
        with self.page.expect_response(
            lambda response: response.request.method == "POST"
            and "/pipeline-workbench/" in response.url
            and response.url.endswith("/prepare")
        ) as preparing:
            row.get_by_role(
                "button", name="Prepare application documents", exact=True
            ).click()
        self.assertEqual(preparing.value.status, 202, preparing.value.text())
        self.run_worker(preparing.value.json()["operation_id"], refresh_panel=False)
        expect(
            row.get_by_role("button", name="Open existing application", exact=True)
        ).to_be_visible()
        with self.store.engine.connect() as connection:
            self.app_id = connection.execute(
                select(m.applications.c.id).where(
                    m.applications.c.job_id == self.job["id"],
                    m.applications.c.profile_id == "fixture",
                )
            ).scalar_one()

        self.assertEqual(
            {item["kind"] for item in self.client_documents()},
            {"resume", "cover-letter"},
        )
        self.open_application()
        expect(
            self.panel.get_by_role("button", name="Submit to local mock", exact=True)
        ).to_be_disabled()
        consent = self.panel.get_by_label(
            "I approve one fictional mock submission", exact=True
        )
        expect(consent).not_to_be_checked()
        self.assertEqual(self.counts()["submit"], 0)

        self.panel.get_by_role("button", name="Run dry-run", exact=True).click()
        expect(self.panel).to_contain_text("QUEUED")
        blocked_request = self.posts[0]["request_id"]
        blocked_operation = self.operations()[0]["id"]
        self.open_application()
        expect(self.panel).to_contain_text("QUEUED")
        self.assertEqual(len(self.posts), 1, "Reload duplicated the queued request")
        self.run_worker(
            blocked_operation,
            expected_status="BLOCKED",
            expected_receipt_state="BLOCKED",
        )
        expect(
            self.page.get_by_role("status", name="Application state", exact=True)
        ).to_have_attribute("data-application-state", "REVIEW_REQUIRED")
        self.assertEqual(
            self.client_application()["question_preflight"]["result"], "UNKNOWN"
        )
        self.assertEqual(self.client_receipt(blocked_request)["state"], "BLOCKED")
        self.assertEqual(self.counts()["submit"], 0)

        preflight = self.page.get_by_role(
            "region", name="ATS question preflight", exact=True
        )
        preflight.get_by_role("button", name="Review this question", exact=True).click()
        question = self.page.get_by_role(
            "region", name="Application answers", exact=True
        ).get_by_role("group", name="Question 1")
        question.get_by_role("textbox", name="Answer", exact=True).fill(
            "Controlled fictional test application."
        )
        question.get_by_label(
            "I reviewed this exact answer for this job", exact=True
        ).check()
        question.get_by_role("button", name="Save to Answer Bank", exact=True).click()
        confirmation = self.page.locator(
            '[aria-label="Answer Bank confirmation for question 1"]'
        )
        confirmation.get_by_label(
            "I confirm this answer is accurate and may be reused", exact=True
        ).check()
        with self.page.expect_response(
            lambda response: response.request.method == "PUT"
            and response.url == self.origin + "/profiles"
        ) as saved:
            confirmation.get_by_role(
                "button", name="Confirm and save to Answer Bank", exact=True
            ).click()
        self.assertEqual(saved.value.status, 200, saved.value.text())
        saved_profile = self.client_profile()
        reviewed = next(
            item
            for item in saved_profile["answers"]
            if item["text"] == "Controlled fictional test application."
        )
        self.assertTrue(reviewed["verified"] and reviewed["user_approved"])

        old_app = self.client_application()
        old_documents = self.client_documents()
        with self.page.expect_response(
            lambda response: response.request.method == "POST"
            and response.url.endswith("/reprepare")
        ) as resumed:
            self.page.get_by_role(
                "button", name="Resume and prepare current revision", exact=True
            ).click()
        self.assertEqual(resumed.value.status, 200, resumed.value.text())
        self.assertEqual(resumed.value.json()["profile_version"], saved_profile["version"])
        self.assertEqual(
            resumed.value.json()["document_version"], old_app["document_version"] + 1
        )
        self.assertGreaterEqual(len(self.client_documents()), len(old_documents) + 2)

        # 4. Fresh reviewed dry-run -> explicit consent -> single local mock confirm.
        self.panel.get_by_role(
            "button", name="Start a new reviewed run", exact=True
        ).click()
        expect(
            self.panel.get_by_role("button", name="Run dry-run", exact=True)
        ).to_be_enabled()
        expect(
            self.panel.get_by_role("button", name="Submit to local mock", exact=True)
        ).to_be_disabled()
        # Every saved answer on this form is reviewed for this application first.
        record_mock_slot_reviews(self.store, self.app_id, self.fixture)
        with self.page.expect_response(
            lambda response: response.request.method == "POST"
            and response.url.endswith("/mock-run")
        ) as dry_run:
            self.panel.get_by_role("button", name="Run dry-run", exact=True).click()
        self.assertEqual(dry_run.value.status, 202, dry_run.value.text())
        self.assertFalse(dry_run.value.json().get("submit", False))
        self.run_worker(
            dry_run.value.json()["operation_id"], expected_receipt_state="COMPLETED"
        )
        valid_app = self.client_application()
        self.assertEqual(valid_app["state"], "DRY_RUN_COMPLETE")
        self.assertEqual(valid_app["question_preflight"]["result"], "PASS")
        self.assertEqual(self.counts()["submit"], 0)

        self.panel.get_by_role(
            "button", name="Start a new reviewed run", exact=True
        ).click()
        consent = self.panel.get_by_label(
            "I approve one fictional mock submission", exact=True
        )
        submit = self.panel.get_by_role(
            "button", name="Submit to local mock", exact=True
        )
        expect(consent).not_to_be_checked()
        expect(submit).to_be_disabled()
        consent.check()
        expect(submit).to_be_enabled()
        with self.page.expect_response(
            lambda response: response.request.method == "POST"
            and response.url.endswith("/mock-run")
        ) as admitted:
            submit.click()
        self.assertEqual(admitted.value.status, 202, admitted.value.text())
        submission_request = self.posts[-1]["request_id"]
        self.assertTrue(self.posts[-1]["submit"])
        submission_operation = admitted.value.json()["operation_id"]
        self.assertEqual([item["submit"] for item in self.posts], [False, False, True])

        self.open_application()
        expect(self.panel).to_contain_text("QUEUED")
        self.assertEqual(len(self.posts), 3, "Reload duplicated a mock submission")
        try:
            self.run_worker(submission_operation)
        except AssertionError as error:
            failed_app = self.store.application(self.app_id)
            failed_history = read_attempt_history(self.store, "fixture", self.app_id)
            phase_summary = [
                {
                    "state": item["state"],
                    "steps": item["steps"],
                    "error_code": item["error_code"],
                }
                for item in failed_history["attempts"]
            ]
            self.fail(
                f"{error}; persisted_state={failed_app['state']}; "
                f"attempt_phases={phase_summary}"
            )
        expect(
            self.page.get_by_role("status", name="Application state", exact=True)
        ).to_have_attribute("data-application-state", "CONFIRMED")
        final_app = self.client_application()
        self.assertEqual(final_app["state"], "CONFIRMED")
        self.assertEqual(final_app["confirmation"]["submission_count"], 1)
        self.assertEqual(self.client_receipt(submission_request)["state"], "COMPLETED")

        reopened = Store(self.store.url)
        try:
            persisted = reopened.application(self.app_id)
            self.assertEqual(persisted["state"], "CONFIRMED")
            self.assertEqual(persisted["confirmation"], final_app["confirmation"])
            history = read_attempt_history(reopened, "fixture", self.app_id)
            self.assertFalse(history["external_submission_enabled"])
            submitted = [
                item for item in history["attempts"] if item["mode"] == "MOCK_SUBMISSION"
            ]
            self.assertEqual(len(submitted), 1)
            attempt = submitted[0]
            self.assertEqual(attempt["state"], "CONFIRMED")
            self.assertEqual(len(attempt["verified_uploads"]), 2)
            for phase in (
                "NAVIGATE",
                "DETECT_FORM",
                "UPLOAD_RESUME",
                "FILL_CONTACT",
                "FILL_LOCATION",
                "ANSWER_STANDARD",
                "ANSWER_CUSTOM",
                "VALIDATE",
                "SUBMIT",
                "VERIFY_CONFIRMATION",
            ):
                self.assertIn(f"{phase}:COMPLETED", attempt["steps"])
            self.assertEqual(
                attempt["confirmation"]["reference_number"],
                final_app["confirmation"]["reference_number"],
            )
        finally:
            reopened.engine.dispose()

        # 5. Separate durable human-reported tracking and SQLite reopen readback.
        self.open_application()
        expect(
            self.page.get_by_role("status", name="Application state", exact=True)
        ).to_have_attribute("data-application-state", "CONFIRMED")
        tracking = self.page.get_by_role(
            "region", name="Application tracking", exact=True
        )
        tracking.get_by_label("Manual application status", exact=True).select_option(
            "APPLIED"
        )
        with self.page.expect_response(
            lambda response: response.request.method == "PUT"
            and response.url
            == (
                self.origin
                + f"/profiles/fixture/applications/{self.app_id}/tracking/status"
            )
        ) as status_update:
            tracking.get_by_role("button", name="Update status", exact=True).click()
        self.assertEqual(status_update.value.status, 200, status_update.value.text())
        expect(tracking).to_contain_text("Applied")

        reopened = Store(self.store.url)
        try:
            persisted_tracking = read_application_tracking(
                reopened, "fixture", self.app_id
            )
            self.assertEqual(persisted_tracking["status"], "APPLIED")
            self.assertEqual(persisted_tracking["attribution"], "USER_REPORTED")
            self.assertEqual(
                len(
                    [
                        event
                        for event in persisted_tracking["history"]
                        if event["type"] == "status"
                    ]
                ),
                1,
            )
            self.assertEqual(reopened.application(self.app_id)["state"], "CONFIRMED")
        finally:
            reopened.engine.dispose()

        self.open_application()
        expect(
            self.page.get_by_role("status", name="Application state", exact=True)
        ).to_have_attribute("data-application-state", "CONFIRMED")
        expect(
            tracking.get_by_label("Manual application status", exact=True)
        ).to_have_value("APPLIED")
        listed = self._api_json("/applications?profile_id=fixture")
        listed_app = next(
            row for row in listed["applications"] if row["id"] == self.app_id
        )
        self.assertEqual(listed_app["pipeline_status"], "APPLIED")
        self.assertEqual(listed_app["pipeline_attribution"], "USER_REPORTED")
        updated_sources = self._api_json("/company-sources/view?profile_id=fixture")
        updated_native_sources = [
            row for row in updated_sources["company_sources"]
            if row["id"] == company_source["id"]
            and row["company_id"] == discovery_queued["company_id"]
        ]
        self.assertEqual(len(updated_native_sources), 1)
        self.assertEqual(updated_native_sources[0]["applications"], 1)

        # 6. Analytics UI & API linkage, bounded to persisted fixture evidence.
        navigate_to_tab(self.page, "Analytics")
        analytics_panel = self.page.locator("#analytics")
        expect(analytics_panel).to_be_visible()
        expect(
            analytics_panel.get_by_role("article", name="ATS success rate", exact=True)
        ).to_contain_text("100.0%")
        attribution_panel = analytics_panel.get_by_role(
            "region", name="Source attribution analytics", exact=True
        )
        expect(
            analytics_panel.get_by_role(
                "region", name="Company-source effectiveness", exact=True
            )
        ).to_contain_text(
            "Source attribution is unavailable for 2 jobs; effectiveness is unknown."
        )
        expect(attribution_panel).to_contain_text(
            "Unknown source · saved state CONFIRMED"
        )

        report = self._api_json("/profiles/fixture/analytics?days=90")
        self.assertEqual(report["jobs"]["total"], expected_jobs)
        self.assertEqual(report["applications"]["total"], 1)
        self.assertEqual(
            report["ats_success_rate"],
            {"value": 100.0, "numerator": 1, "denominator": 1},
        )
        self.assertEqual(report["interview_rate"]["denominator"], 1)
        self.assertEqual(report["rejection_rate"]["denominator"], 1)
        self.assertEqual(
            report["manual_intervention_rate"],
            {"value": 0.0, "numerator": 0, "denominator": 1},
        )
        self.assertEqual(report["company_source_effectiveness"], [])
        self.assertEqual(report["source_effectiveness"], [])
        self.assertEqual(
            report["source_attribution_coverage"],
            {
                "jobs_with_global_source": 0,
                "jobs_without_global_source": 2,
                "jobs_with_company_source": 0,
                "jobs_without_company_source": 2,
            },
        )
        attribution = self._api_json("/analytics/source-attribution?profile_id=fixture")
        job_analytics = next(
            row for row in attribution["jobs"] if row["job_id"] == self.job["id"]
        )
        self.assertEqual(
            job_analytics["application_source"]["application_state"], "CONFIRMED"
        )
        self.assertIsNone(job_analytics["first_discovered"])
        self.assertIsNone(job_analytics["authoritative_posting"])
        self.assertEqual(
            job_analytics["application_source"],
            {"source": None, "application_state": "CONFIRMED"},
        )
        self.assertEqual(
            attribution["coverage"],
            {
                "total_jobs": 2,
                "sampled_jobs": 2,
                "first_discovered": 0,
                "authoritative_posting": 0,
                "application_source": 0,
            },
        )
        # Profile isolation across applications, company sources, and analytics.
        other_apps = self._api_json("/applications?profile_id=other")
        self.assertFalse(
            any(row["id"] == self.app_id for row in other_apps["applications"])
        )
        other_sources = self._api_json("/company-sources/view?profile_id=other")
        self.assertEqual(other_sources["company_sources"][0]["applications"], 0)
        other_report = self._api_json("/profiles/other/analytics?days=90")
        self.assertEqual(other_report["applications"]["total"], 0)
        other_attribution = self._api_json(
            "/analytics/source-attribution?profile_id=other"
        )
        other_job = next(
            (
                row
                for row in other_attribution["jobs"]
                if row["job_id"] == self.job["id"]
            ),
            None,
        )
        self.assertEqual(other_report["jobs"]["total"], 0)
        # The attribution endpoint intentionally enumerates shared jobs;
        # profile-specific application state must still remain absent.
        self.assertIsNotNone(other_job)
        self.assertIsNone(other_job["application_source"])

        self.assertEqual(self.counts()["submit"], 1)
        self.assertEqual(len(self.posts), 3)
        self.assertFalse(self.external)


    def _verify_aggregator_route_review(self, workbench_item, company_source):
        self.assertEqual(workbench_item["stage"], "NEEDS_REVIEW")
        self.assertEqual(workbench_item["next_action"], "REVIEW_ROUTE")
        self.assertFalse(workbench_item["can_prepare"])
        self.assertIn("ROUTE_REVIEW_REQUIRED", {item["code"] for item in workbench_item["blockers"]})
        row = self.workbench.locator("li.fact").filter(
            has=self.page.get_by_role("heading", name=self.job["title"], exact=True)
        )
        expect(row).to_contain_text("Review application route")
        expect(row.get_by_role("button", name="Prepare application documents", exact=True)).to_have_count(0)
        self.assertEqual(self.store.count("applications"), 0)

        resolution = self.store.job(self.job["id"])["attributes"]["source_resolution"]
        preserved_route_id = resolution["preserved_route_id"]
        self.assertTrue(resolution["route_review_required"])
        self.assertIsNotNone(preserved_route_id)
        navigate_to_tab(self.page, "Jobs")
        self.page.locator(".job-card").filter(has_text=self.job["title"]).click()
        evidence = self.page.get_by_role("region", name="Source value resolution", exact=True)
        expect(evidence).to_contain_text("Application route needs review")
        with self.page.expect_response(
            lambda response: response.request.method == "POST"
            and response.url == self.origin + "/applications"
        ) as preparing:
            evidence.get_by_role("button", name="Prepare using preserved route", exact=True).click()
        self.assertEqual(preparing.value.status, 202, preparing.value.text())
        prepare_request = preparing.value.request.post_data_json
        self.assertEqual(prepare_request["route_mode"], "THIS_ROUTE")
        self.assertEqual(prepare_request["route_id"], preserved_route_id)
        self.app_id = preparing.value.json()["application_id"]
        self.run_worker(preparing.value.json()["operation_id"], refresh_panel=False)
        self.assertEqual({item["kind"] for item in self.client_documents()}, {"resume", "cover-letter"})

        refusal = self.context.request.post(
            f"{self.origin}/profiles/fixture/applications/{self.app_id}/mock-run",
            data={"submit": False, "request_id": "aggregator-real-target-refusal"},
        )
        try:
            self.assertEqual(refusal.status, 409, refusal.text())
            self.assertIn("manual preparation only", refusal.text())
        finally:
            refusal.dispose()

        reopened = Store(self.store.url)
        try:
            persisted = reopened.application(self.app_id)
            self.assertEqual(persisted["state"], "PREPARED")
            self.assertEqual(persisted["target"], "REAL")
            self.assertEqual(persisted["route_id"], preserved_route_id)
            with reopened.engine.connect() as connection:
                lineage = connection.execute(select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == self.aggregator_request_id,
                )).mappings().one()
                sources = connection.execute(select(m.postings.c.source).where(
                    m.postings.c.job_id == persisted["job_id"],
                )).scalars().all()
            self.assertEqual(lineage["company_id"], self.aggregator_company_id)
            self.assertEqual(lineage["trigger_job_id"], persisted["job_id"])
            self.assertEqual(set(sources), {REMOTIVE_API_URL, company_source["quality"]["source_endpoint"]})
            self.assertEqual(read_attempt_history(reopened, "fixture", self.app_id)["attempts"], [])
        finally:
            reopened.engine.dispose()
        self.assertEqual(self.operations(), [])
        self.assertEqual(self.counts()["submit"], 0)
        self.assertFalse(self.external)


if __name__ == "__main__":
    unittest.main()
