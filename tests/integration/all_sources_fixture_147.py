"""Self-contained synthetic fixtures for #148 (MJ-REQ-147) all-sources tests.

Local SQLite and TestClient only. No provider calls, real applications, or
imports from fixtures owned by other open pull requests.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import tempfile
import unittest
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert

PROFILE = {
    "id": "fixture",
    "name": "Alex Fixture",
    "email": "alex@example.test",
    "answers": [
        {
            "id": key,
            "text": value,
            "source": "fictional-test-profile",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        }
        for key, value in (
            ("country", "United States"),
            ("remote", "yes"),
            ("fixture_question", "Controlled fictional test application."),
        )
    ],
    "facts": [
        {
            "id": fact_id,
            "text": fact_id.capitalize(),
            "kind": "skill",
            "source": "fictional-test-profile",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        }
        for fact_id in ("python", "sql")
    ],
}

COMPANY_ID = "company-all-sources-147"
COMPANY_NAME = "All Sources Synthetic Employer"
JOB_REQUISITION = "424242"
JOB_ID = identity("all-sources-147", "job")
LEVER_REQUISITION = "123e4567-e89b-12d3-a456-426614174000"
ROUTE_GH = "route-gh-all-sources-147"
ROUTE_GH_ALIAS = "route-gh-alias-all-sources-147"
ROUTE_GH_DICE = "route-gh-dice-all-sources-147"
ROUTE_GH_HIRING = "route-gh-hiring-all-sources-147"
ROUTE_LEVER = "route-lever-all-sources-147"
ROUTE_UNPROVEN = "route-unproven-all-sources-147"
DESTINATION_KEY = f"ats:{COMPANY_ID}:greenhouse:acme:{JOB_REQUISITION}"


def _is_loopback_host(host: object) -> bool:
    if not isinstance(host, str):
        return False
    normalized = host.strip().casefold()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


@contextmanager
def block_outside_network():
    """Fail immediately if Python attempts any non-loopback socket connect."""
    blocked: list[object] = []
    real_connect = socket.socket.connect
    real_create_connection = socket.create_connection

    def guarded_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
            host = address[0]
            if not _is_loopback_host(host):
                blocked.append(address)
                raise AssertionError(f"Outside network access blocked: {address!r}")
        return real_connect(sock, address)

    def guarded_create_connection(address, *args, **kwargs):
        if isinstance(address, tuple) and address:
            host = address[0]
            if not _is_loopback_host(host):
                blocked.append(address)
                raise AssertionError(f"Outside network access blocked: {address!r}")
        return real_create_connection(address, *args, **kwargs)

    with (
        patch.object(socket.socket, "connect", guarded_connect),
        patch.object(socket, "create_connection", guarded_create_connection),
    ):
        yield blocked


class AllSourcesFixture147(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-all-sources-147-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.origin = "http://127.0.0.1:1"
        self.url = f"sqlite:///{(self.root / 'all-sources-147.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile.setdefault("preferences", {})[
            "application_channel_policy"
        ] = "SEPARATE_APPLICATIONS"
        self.store.save_profile(profile)
        self.profile_version = self.store.profile("fixture")["version"]
        self.job_id = JOB_ID
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": COMPANY_ID,
                "name": COMPANY_NAME,
                "domain": "acme.test",
            })
            upsert(connection, m.company_domains, {
                "id": "domain-all-sources-147",
                "company_id": COMPANY_ID,
                "domain": "acme.test",
                "verified": True,
                "confidence": 1.0,
                "verification_method": "MANUAL",
                "first_seen_at": "2026-01-01T00:00:00Z",
                "evidence": ["https://acme.test"],
            })
            for tenant_id, provider, tenant in (
                ("tenant-gh-all-sources-147", "greenhouse", "acme"),
                ("tenant-lever-all-sources-147", "lever", "global:acme"),
            ):
                upsert(connection, m.company_ats_tenants, {
                    "id": tenant_id,
                    "company_id": COMPANY_ID,
                    "provider": provider,
                    "tenant_identifier": tenant,
                    "organization_identifier": tenant,
                    "board_identifier": tenant,
                    "confidence": 0.95,
                    "evidence": [f"https://{provider}.example/{tenant}"],
                    "first_seen_at": "2026-01-01T00:00:00Z",
                    "last_seen_at": "2026-01-01T00:00:00Z",
                })
            upsert(connection, m.jobs, {
                "id": self.job_id,
                "company_id": COMPANY_ID,
                "requisition": JOB_REQUISITION,
                "title": "Platform Engineer",
                "description": "Build reliable services with Python and SQL.",
                "skills": ["Python", "SQL"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            for route_id, provider, tenant, requisition, url in (
                (ROUTE_GH, "greenhouse", "acme", JOB_REQUISITION,
                 "https://job-boards.greenhouse.io/acme/jobs/424242"),
                (ROUTE_GH_ALIAS, "job-board", "board", JOB_REQUISITION,
                 "https://redirect.example/apply/a"),
                (ROUTE_GH_DICE, "greenhouse", "acme", "dice-opaque-424242",
                 "https://boards.greenhouse.io/acme/jobs/424242?utm_source=dice"),
                (ROUTE_GH_HIRING, "greenhouse", "acme", "hiring-opaque-424242",
                 "https://job-boards.greenhouse.io/acme/jobs/424242?gh_src=hiringcafe"),
                (ROUTE_LEVER, "lever", "global:acme", LEVER_REQUISITION,
                 f"https://jobs.lever.co/acme/{LEVER_REQUISITION}"),
                (ROUTE_UNPROVEN, "job-board", "board", "OTHER-1",
                 "https://redirect.example/apply/other"),
            ):
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": self.job_id,
                    "company_id": COMPANY_ID,
                    "provider": provider,
                    "tenant": tenant,
                    "requisition": requisition,
                    "url": url,
                })
            for posting_id, source, url in (
                ("listing-dice-all-sources-147", "dice",
                 "https://boards.greenhouse.io/acme/jobs/424242?utm_source=dice"),
                ("listing-hiring-all-sources-147", "hiringcafe",
                 "https://job-boards.greenhouse.io/acme/jobs/424242?gh_src=hiringcafe"),
                ("listing-remote-all-sources-147", "remoterocket",
                 "https://redirect.example/apply/a"),
                ("listing-company-all-sources-147", "company-page",
                 "https://job-boards.greenhouse.io/acme/jobs/424242"),
            ):
                upsert(connection, m.postings, {
                    "id": posting_id,
                    "job_id": self.job_id,
                    "source": source,
                    "source_job_id": f"{source}-424242",
                    "source_url": f"https://{source}.example.invalid/424242",
                    "application_url": url,
                    "raw": {"source": source, "synthetic": True},
                    "fetched_at": "2026-12-20T12:00:00Z",
                })
        self.environment = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def client(self):
        return TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        ))

    def remove_routes(self, *route_ids):
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.routes).where(m.routes.c.id.in_(route_ids)))

    def snapshot(self):
        tables = {
            "applications": m.applications,
            "attempts": m.attempts,
            "operations": m.operations,
            "documents": m.documents,
            "audit": m.audit,
            "application_route_choices": m.application_route_choices,
        }
        with self.store.engine.connect() as connection:
            return {
                name: [
                    dict(row)
                    for row in connection.execute(
                        select(table).order_by(table.c.id),
                    ).mappings()
                ]
                for name, table in tables.items()
            }
