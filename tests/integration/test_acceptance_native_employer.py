"""Bounded native Stripe acceptance through production collection and discovery."""
import json

import httpx
import pytest
from sqlalchemy import select, update

from cli import acceptance_native_employer as stripe
from packages.persistence import models as m
from packages.persistence.store import Store, now
from services.company_discovery.public_client import MAX_REQUESTS, PublicCompanyClient
from services.company_discovery.sources import list_company_source_view
from services.operations.progress import operation_public_record
from tests.integration.test_greenhouse import RAW
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


def test_native_command_loads_provisioned_runtime_database(monkeypatch, tmp_path, capsys):
    credential = tmp_path / "runtime-url"
    database_url = "postgresql+psycopg://mjobs_runtime:pw@postgres/stripe-proof"
    credential.write_text(database_url, encoding="utf-8")
    monkeypatch.delenv("MJOBS_DATABASE_URL", raising=False)
    monkeypatch.setenv("MJOBS_DATABASE_URL_FILE", str(credential))
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
    monkeypatch.setenv("MJOBS_EXTERNAL_SUBMISSIONS_ENABLED", "0")
    monkeypatch.setattr("sys.argv", ["acceptance_native_employer", "start", "profile", "version", "run-id"])

    class RuntimeStore:
        def __init__(self, url):
            assert url == database_url
            self.engine = self

        def assert_workspace_mode(self, mode):
            assert mode == "FIXTURE"

        def dispose(self):
            pass

    def start(store, profile, version, run):
        assert isinstance(store, RuntimeStore)
        assert (profile, version, run) == ("profile", "version", "run-id")
        return {"state": "QUEUED"}

    monkeypatch.setattr(stripe, "Store", RuntimeStore)
    monkeypatch.setattr(stripe, "start", start)
    stripe.main()
    assert json.loads(capsys.readouterr().out) == {"state": "QUEUED"}


def test_native_domain_proof_binds_one_posting_and_same_run(monkeypatch, tmp_path):
    database_url = f"sqlite:///{(tmp_path / 'stripe-proof.sqlite').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", database_url)
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
    monkeypatch.setenv("MJOBS_EXTERNAL_SUBMISSIONS_ENABLED", "0")
    monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0)
    store = Store(database_url)
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(PROFILE)
        profile = store.profile("fixture")
        run_id = "mj292-stripe-proof-controlled"
        observed_http = []
        listing = "https://stripe.com/careers/listing/backend-engineer-core-technology/6042172"
        apply = "https://stripe.com/careers/apply/backend-engineer-core-technology/6042172"
        raw = dict(RAW, id=stripe.JOB_ID, company_name=stripe.EMPLOYER, title=stripe.TITLE,
                   absolute_url=stripe.EMPLOYER_URL)
        structured = {
            "@context": "https://schema.org", "@type": "JobPosting",
            "identifier": {"value": str(stripe.JOB_ID)}, "title": stripe.TITLE, "url": listing,
            "hiringOrganization": {"name": stripe.EMPLOYER, "url": "https://stripe.com"},
        }

        def provider(_transport, request):
            observed_http.append((request.method, request.url.path))
            assert request.method == "GET"
            assert request.url.host == "boards-api.greenhouse.io"
            assert str(request.url) == stripe.BOARD_ENDPOINT + "/6042172?pay_transparency=true"
            return httpx.Response(200, json=raw, request=request)

        def employer(_client, url, _deadline):
            request = httpx.Request("GET", url)
            observed_http.append((request.method, request.url.path))
            if request.url.path == "/robots.txt":
                return httpx.Response(200, text="User-agent: *\nAllow: /", request=request)
            if url == stripe.EMPLOYER_URL:
                return httpx.Response(307, headers={"location": listing + "?gh_jid=6042172"}, request=request)
            if url == listing + "?gh_jid=6042172":
                body = (f'<link rel="canonical" href="{listing}">'
                        f'<script type="application/ld+json">{json.dumps(structured)}</script>'
                        f'<a href="{apply}">Apply</a>')
                return httpx.Response(200, text=body, request=request)
            assert request.url.host == "stripe.com"
            if url != apply:
                return httpx.Response(404, request=request)
            frame = '<iframe src="https://job-boards.greenhouse.io/embed/job_app?for=stripe&amp;token=6042172"></iframe>'
            return httpx.Response(200, text=frame, request=request)

        monkeypatch.setattr("httpx.HTTPTransport.handle_request", provider)
        monkeypatch.setattr(PublicCompanyClient, "_request_once", employer)
        before = now()
        admission = stripe.start(store, profile["id"], profile["version"], run_id)
        assert admission["state"] == "QUEUED"
        assert stripe.child_binding(store, profile["id"], profile["version"], run_id) == {"state": "ABSENT"}
        assert execute_operation(admission["operation_id"])["status"] == "COMPLETED"
        waiting = stripe.observe(store, profile["id"], profile["version"], run_id)
        assert waiting["state"] == "PENDING"
        binding = stripe.child_binding(store, profile["id"], profile["version"], run_id)
        with store.engine.connect() as connection:
            child = connection.execute(select(m.operations).where(
                m.operations.c.id == waiting["discovery_operation_id"])).mappings().one()
        public = operation_public_record(dict(child))
        assert "params_sha256" not in public
        assert binding == {"state": "BOUND", "operation_id": waiting["discovery_operation_id"],
                           "public_params": public["params"]}
        assert {"discovery_request_id", "discovery_request_revision",
                "profile_id", "profile_version"} <= set(public["params"])
        assert "native_job_link" not in public["params"]
        assert "fixture_native_acquisition" not in public["params"]
        with store.engine.begin() as connection:
            parent_audit = stripe._exact_event(connection, "SOURCE_COLLECTION_COMPLETE", stripe.SOURCE_ID,
                                               "parent_operation_id", admission["operation_id"])
            event = update(m.audit).where(m.audit.c.id == parent_audit["id"])
            connection.execute(event.values(payload={**parent_audit["payload"], "observation_id": "0" * 32}))
        with pytest.raises(ValueError, match="NATIVE_EMPLOYER_CHILD_SCOPE_CHANGED"):
            stripe.child_binding(store, profile["id"], profile["version"], run_id)
        with store.engine.begin() as connection:
            connection.execute(event.values(payload=parent_audit["payload"]))
        discovery = execute_operation(waiting["discovery_operation_id"])
        assert discovery["status"] == "COMPLETED", (discovery, observed_http)
        assert stripe.child_binding(store, profile["id"], profile["version"], run_id) == binding
        observed = stripe.observe(store, profile["id"], profile["version"], run_id)
        assert observed["state"] == "VERIFIED"
        assert observed["proof"]["domain"] == "stripe.com"
        assert observed["proof"]["discovery_operation_id"] == waiting["discovery_operation_id"]
        assert observed_http[:5] == [
            ("GET", "/v1/boards/stripe/jobs/6042172"), ("GET", "/robots.txt"),
            ("GET", "/jobs/search"), ("GET", "/careers/listing/backend-engineer-core-technology/6042172"),
            ("GET", "/careers/apply/backend-engineer-core-technology/6042172"),
        ]
        assert len(observed_http) <= 1 + MAX_REQUESTS

        with store.engine.begin() as connection:
            selected = select(m.audit).where(m.audit.c.id == observed["proof"]["audit_id"])
            audit = connection.execute(selected).mappings().one()
            original_payload = audit["payload"]
            connection.execute(update(m.audit).where(m.audit.c.id == audit["id"])
                               .values(payload={**original_payload, "snapshot_sha256": "0" * 64}))
        with pytest.raises(ValueError, match="NATIVE_EMPLOYER_RECEIPT_MISMATCH"):
            stripe.observe(store, profile["id"], profile["version"], run_id)
        with store.engine.begin() as connection:
            connection.execute(update(m.audit).where(m.audit.c.id == audit["id"]).values(payload=original_payload))

        cleanup = stripe.disable(store, profile["id"], profile["version"], run_id)
        assert cleanup["state"] == "DISABLED"
        with store.engine.connect() as connection:
            assert connection.execute(select(m.job_sources.c.enabled)).scalar_one() is False
            assert connection.execute(select(m.company_sources.c.enabled)).scalars().all() == [False, False]
            assert connection.execute(select(m.company_domains.c.verified)).scalar_one() is True

        baseline = {"profile_id": profile["id"], "source": {"commit": "a" * 40, "tree": "b" * 40},
                    "external_submission_enabled": False, "selected_application_job_id": "mock-job"}
        public = {**baseline, "acceptance_run_id": run_id, "profile_version": profile["version"],
                  "execution_scope": "LIVE_PUBLIC_READ_ONLY", "observed_real_job_ids": ["public-feed-job"],
                  "timestamp": before, "containment": {"owner": "owner", "token_sha256": "a" * 64}}
        runtime = {"source_manifest_sha256": "b" * 64, "images": {"api": "sha256:" + "a" * 64},
                   "containers": {"api": "c" * 64, "scheduler": "d" * 64}}
        view = stripe.domain_view(list_company_source_view(store, profile["id"]),
                                  observed["proof"]["native_job_link"]["source_id"])
        capture = {"proof": observed["proof"], "cleanup": cleanup, "started_at": before,
                   "finished_at": now(), "domain_view": view,
                   "owner": "owner", "token_sha256": "a" * 64, "api_container_id": "c" * 64,
                   "scheduler_container_id": "d" * 64}
        receipt = stripe.build_receipt(capture, baseline, public, "e" * 64, runtime, run_id)
        observation, lineage = stripe.validate_receipt(receipt, baseline, public, "e" * 64, runtime, run_id)
        assert observation["step"] == 25
        assert lineage["operation_id"] == waiting["discovery_operation_id"]
        invalid_collection = {
            **receipt["proof"]["collection_audit"],
            "payload": {
                **receipt["proof"]["collection_audit"]["payload"],
                "posting_activity": {"new": 2, "unchanged": 0, "updated": 0},
            },
        }
        invalid_proof = {
            **receipt["proof"],
            "collection_audit": invalid_collection,
            "collection_audit_sha256": stripe.canonical_digest(invalid_collection),
        }
        with pytest.raises(ValueError, match="NATIVE_EMPLOYER_PROOF_INVALID"):
            stripe.validate_receipt(
                {**receipt, "proof": invalid_proof}, baseline, public, "e" * 64, runtime, run_id,
            )
        for field, value in (("public_sha256", "f" * 64), ("profile_version", "different"),
                             ("acceptance_run_id", "different"), ("external_submission_enabled", True)):
            with pytest.raises(ValueError, match="NATIVE_EMPLOYER_RUN_SCOPE_CHANGED"):
                stripe.validate_receipt({**receipt, field: value}, baseline, public, "e" * 64, runtime, run_id)
        for state in ("FAILED", "BLOCKED"):
            with pytest.raises(ValueError, match="NATIVE_EMPLOYER_PROOF_INVALID"):
                stripe.validate_receipt(
                    {**receipt, "proof": {**receipt["proof"], "discovery_state": state}},
                    baseline, public, "e" * 64, runtime, run_id,
                )
        with pytest.raises(ValueError, match="NATIVE_EMPLOYER_SOURCE_OR_OPERATION_ALREADY_EXISTS"):
            stripe.start(store, profile["id"], profile["version"], run_id)
    finally:
        store.engine.dispose()
