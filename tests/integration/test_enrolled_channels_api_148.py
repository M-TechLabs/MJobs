"""MJ-REQ-148 channels enrolled through the existing discovery API."""

import os
from copy import deepcopy
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.public_client import PublicCompanyClient
from services.dedupe.routes import load_job_routes
from services.discovery.sources.greenhouse import Greenhouse
from services.discovery.sources.lever import Lever
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation

EMPLOYER = "https://acme.test"
COMPANY_ID = "company-148-api-enrolled"
COMPANY_NAME = "Distinct Channel Co"
JOB_ID = identity("distinct-channels-148-api", "platform-engineer")
TITLE = "Platform Engineer 148"
DESCRIPTION = (
    "Build synthetic services with Python, Rust, Go, Java, Ruby, Kotlin, and Scala."
)
LEVER_REQUISITION = "123e4567-e89b-12d3-a456-426614174000"
GREENHOUSE_URL = "https://job-boards.greenhouse.io/acme/jobs/424242"
LEVER_URL = f"https://jobs.lever.co/acme/{LEVER_REQUISITION}"
GREENHOUSE_ROUTE = "route-gh-148-api"
LEVER_ROUTE = "route-lever-148-api"


def seed_prior_vacancy(store):
    """Seed only the prior same-vacancy routes and verified employer origin."""
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {
            "id": COMPANY_ID, "name": COMPANY_NAME, "domain": "acme.test",
        })
        upsert(connection, m.jobs, {
            "id": JOB_ID, "company_id": COMPANY_ID, "requisition": "424242",
            "title": TITLE, "description": DESCRIPTION, "skills": [],
            "location": "Remote", "remote_type": "REMOTE", "attributes": {},
        })
        for route_id, provider, tenant, requisition, url in (
            (GREENHOUSE_ROUTE, "greenhouse", "acme", "424242", GREENHOUSE_URL),
            (LEVER_ROUTE, "lever", "global:acme", LEVER_REQUISITION, LEVER_URL),
        ):
            upsert(connection, m.routes, {
                "id": route_id, "job_id": JOB_ID, "company_id": COMPANY_ID,
                "provider": provider, "tenant": tenant, "requisition": requisition,
                "url": url,
            })
    record_company_domain(
        store, COMPANY_ID, EMPLOYER, "VERIFIED_EXISTING_DOMAIN",
        ["synthetic employer domain review"],
    )


def test_existing_discovery_api_enrollment_keeps_separate_channel_histories(tmp_path):
    db_url = f"sqlite:///{(tmp_path / 'channels-api.db').as_posix()}"
    dead_origin = "http://127.0.0.1:1"

    def client(store):
        return TestClient(create_app(
            store, dead_origin, tmp_path, "redis://127.0.0.1:1/0",
            operation_mode="PERSONAL",
        ))

    def application_path(application_id):
        return f"/profiles/fixture/applications/{application_id}"

    def read(api, path):
        response = api.get(path)
        assert response.status_code == 200, response.text
        return response.json()

    def page(_self, url, _deadline):
        request = httpx.Request("GET", str(url))
        pages = {
            "/robots.txt": "User-agent: *\nAllow: /",
            "/": '<a rel="careers" href="/careers/greenhouse">Careers</a>',
            "/careers/greenhouse": (
                '<a href="https://job-boards.greenhouse.io/acme">Open jobs</a>'
            ),
            "/careers/lever": '<a href="https://jobs.lever.co/acme">Open jobs</a>',
        }
        body = pages.get(request.url.path)
        if body is None:
            return httpx.Response(404, request=request)
        return httpx.Response(200, text=body, request=request)

    def greenhouse(board, suffix, params=None):
        if board.tenant != "acme":
            raise AssertionError(f"Unexpected Greenhouse tenant {board.tenant}")
        if suffix == "" and params is None:
            return {"name": COMPANY_NAME}
        if suffix == "/jobs" and params == {"content": "true"}:
            return {"jobs": [{
                "id": 424242, "title": TITLE, "content": DESCRIPTION,
                "location": {"name": "Remote"}, "absolute_url": GREENHOUSE_URL,
            }]}
        raise AssertionError(f"Unexpected Greenhouse request {suffix}, {params}")

    def lever(board, suffix, params=None):
        if board.tenant != "global:acme" or suffix or params.get("skip") != 0:
            raise AssertionError(
                f"Unexpected Lever request {board.tenant}, {suffix}, {params}"
            )
        return [{
            "id": LEVER_REQUISITION, "text": TITLE, "descriptionPlain": DESCRIPTION,
            "categories": {"location": "Remote"}, "workplaceType": "remote",
            "hostedUrl": LEVER_URL, "applyUrl": f"{LEVER_URL}/apply",
        }]

    store = Store(db_url)
    request = {
        "job_id": JOB_ID, "profile_id": "fixture",
        "request_id": "enrolled-api-channel-fanout", "route_mode": "ALL_DISTINCT",
    }
    env = {
        "MJOBS_DATABASE_URL": db_url,
        "MJOBS_OUTPUT_DIR": str(tmp_path),
        "MJOBS_MOCK_ORIGIN": dead_origin,
        "MJOBS_OPERATION_MODE": "PERSONAL",
        "MJOBS_NOTIFICATIONS_ENABLED": "0",
    }
    try:
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        profile = deepcopy(PROFILE)
        profile.setdefault("preferences", {})[
            "application_channel_policy"
        ] = "SEPARATE_APPLICATIONS"
        store.save_profile(profile)
        seed_prior_vacancy(store)
        with client(store) as api:
            unverified = api.post("/applications", json=request)
            assert unverified.status_code == 409, unverified.text
            assert unverified.json()["detail"] == "APPLICATION_CHANNEL_EVIDENCE_REQUIRED"
            assert store.count("applications") == 0
            assert store.count("company_ats_tenants") == 0
            assert store.count("company_job_sources") == 0

            with patch.dict(os.environ, env), \
                    patch.object(PublicCompanyClient, "_request_once", page), \
                    patch.object(Greenhouse, "_get", greenhouse), \
                    patch.object(Lever, "_get", lever):
                for website, reason, request_id in (
                    ("https://acme.test/", "USER_ADDED_COMPANY", "enroll-greenhouse"),
                    ("https://acme.test/careers/lever", "NEW_ATS_TENANT", "enroll-lever"),
                ):
                    queued = api.post("/companies/discovery", json={
                        "company_name": COMPANY_NAME,
                        "company_website": website,
                        "reason": reason,
                        "profile_id": "fixture",
                        "request_id": request_id,
                    })
                    assert queued.status_code == 202, queued.text
                    assert queued.json()["status"] == "QUEUED", queued.text
                    result = execute_operation(queued.json()["operation_id"])
                    assert result["status"] == "COMPLETED", result

            with store.engine.connect() as connection:
                tenant_rows = list(connection.execute(
                    select(m.company_ats_tenants).where(
                        m.company_ats_tenants.c.company_id == COMPANY_ID,
                    )
                ).mappings())
                source_rows = list(connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.company_id == COMPANY_ID,
                    )
                ).mappings())
            tenants = {
                row["tenant_identifier"]: row["provider"]
                for row in tenant_rows
            }
            sources = {row["provider"] for row in source_rows}
            assert tenants == {"acme": "greenhouse", "global:acme": "lever"}
            assert sources == {"greenhouse", "lever"}
            assert all(row["confidence"] >= 0.99 for row in tenant_rows)
            assert all(
                any("Verified official career page" in item
                    for item in row["evidence"])
                for row in tenant_rows
            )
            assert all(
                row["discovered_automatically"] and row["enabled"]
                and row["collector_source_id"]
                for row in source_rows
            )
            assert {row["id"]: row["authority"]
                    for row in load_job_routes(store, JOB_ID, "fixture")} == {
                GREENHOUSE_ROUTE: "VERIFIED_ATS",
                LEVER_ROUTE: "VERIFIED_ATS",
            }
            confirmation = api.post(
                f"/profiles/fixture/jobs/{JOB_ID}/company-name-confirmation",
                json={"confirmed_company_name": COMPANY_NAME},
            )
            assert confirmation.status_code == 200, confirmation.text

            accepted = api.post("/applications", json=request)
            assert accepted.status_code == 202, accepted.text
            fanout = accepted.json()
            assert set(fanout["route_ids"]) == {GREENHOUSE_ROUTE, LEVER_ROUTE}
            assert len(set(fanout["application_ids"])) == 2
            with patch.dict(os.environ, env), patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("Preparation cannot submit"),
            ):
                result = execute_operation(fanout["operation_id"])
            assert result["status"] == "COMPLETED", result
            replay = api.post("/applications", json=request)
            assert replay.status_code == 202, replay.text
            assert replay.json()["operation_id"] == fanout["operation_id"]

            expected = {}
            for application_id in fanout["application_ids"]:
                path = application_path(application_id)
                detail = read(api, path)
                provider = "greenhouse" if detail["route_id"] == GREENHOUSE_ROUTE else "lever"
                status = {"greenhouse": "READY", "lever": "SAVED"}[provider]
                note = f"Synthetic {provider} history"
                expected[application_id] = (
                    detail["route_id"], detail["channel_identity"], status, note,
                )
                changed = api.put(f"{path}/tracking/status", json={
                    "status": status, "request_id": "same-status-request-key",
                })
                assert changed.status_code == 200, changed.text
                added = api.post(f"{path}/tracking/notes", json={
                    "text": note, "request_id": "same-note-request-key",
                })
                assert added.status_code == 201, added.text
    finally:
        store.engine.dispose()

    reopened = Store(db_url)
    try:
        assert reopened.count("applications") == 2
        assert reopened.count(m.attempts.name) == 0
        assert {value[0] for value in expected.values()} == {
            GREENHOUSE_ROUTE, LEVER_ROUTE,
        }
        proofs = {value[1] for value in expected.values()}
        assert len(proofs) == 2 and None not in proofs
        document_ids = set()
        with client(reopened) as api:
            for application_id, (route_id, proof, status, note) in expected.items():
                path = application_path(application_id)
                detail = read(api, path)
                assert detail["route_id"] == route_id
                assert detail["channel_identity"] == proof
                history = read(api, f"{path}/tracking")
                assert history["status"] == status
                assert [event["type"] for event in history["history"]] == ["status", "note"]
                assert history["history"][0]["status"] == status
                assert [event["text"] for event in history["notes"]] == [note]
                documents = read(api, f"{path}/documents")["documents"]
                assert {"resume", "cover-letter"} <= {doc["kind"] for doc in documents}
                assert {doc["application_id"] for doc in documents} == {application_id}
                ids = {doc["id"] for doc in documents}
                assert document_ids.isdisjoint(ids)
                document_ids.update(ids)
    finally:
        reopened.engine.dispose()
