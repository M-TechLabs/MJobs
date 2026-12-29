"""MJ-REQ-079: reviewed-enrollment origin lineage for remaining default-tenant sources.

User-reported (reviewed) attribution is extended to RemoteOK, Arbeitnow and
USAJOBS; the verified-receipt path stays limited to the bootstrap-verified
aggregators. The ordering check also runs on disposable PostgreSQL when
MJOBS_TEST_POSTGRES_URL is configured.
"""
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4
from unittest.mock import patch

import httpx
from sqlalchemy import create_engine, select, text, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery import sources
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.requests import approve_discovery_request, list_discovery_requests
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources import usajobs
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.greenhouse import Greenhouse
from tests.integration import test_employer_discovery_provenance as _provenance
from tests.integration.test_remoteok import RAW_REMOTEOK_PAYLOAD
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation

ARBEITNOW = json.loads((Path(__file__).parents[1] / "fixtures" / "arbeitnow.json").read_text(encoding="utf-8"))
USAJOBS_METADATA = json.loads((Path(__file__).parents[1] / "fixtures" / "usajobs_metadata.json").read_text(
    encoding="utf-8"))
USAJOBS_TEXT = json.loads((Path(__file__).parents[1] / "fixtures" / "usajobs_announcement_text.json").read_text(
    encoding="utf-8"))
POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")


from tests.integration.verified_company_fixture import confirmed_company_name
class _USAJobsFixtureDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        instant = cls(2026, 11, 13, 12, tzinfo=timezone.utc)
        return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)


def _remoteok(case):
    body = [RAW_REMOTEOK_PAYLOAD[0], RAW_REMOTEOK_PAYLOAD[1]]
    return configure_source(case.store, "default", provider="remoteok"), body, "2001", "Remote OK"


def _arbeitnow(case):
    body = deepcopy(ARBEITNOW)
    for key, value in body.items():
        if isinstance(value, list):
            body[key] = value[:1]
    return (configure_source(case.store, "default", provider="arbeitnow", rate_limit=600,
                             jitter_seconds=0), body, None, "Arbeitnow")


def _usajobs(case):
    metadata = deepcopy(USAJOBS_METADATA)
    texts = deepcopy(USAJOBS_TEXT)
    control = metadata["data"][0]["usajobsControlNumber"]
    metadata["data"] = [row for row in metadata["data"] if row["usajobsControlNumber"] == control]
    texts["data"] = [row for row in texts["data"] if row["usajobsControlNumber"] == control]
    calendar_patch = patch.object(usajobs, "datetime", _USAJobsFixtureDateTime)
    calendar_patch.start()
    case.addCleanup(calendar_patch.stop)

    def respond(request):
        assert request.method == "GET"
        endpoint = str(request.url).partition("?")[0]
        if endpoint == usajobs.METADATA_URL:
            return httpx.Response(200, json=metadata)
        if endpoint == usajobs.ANNOUNCEMENT_TEXT_URL:
            return httpx.Response(200, json=texts)
        return httpx.Response(404)

    return (configure_source(case.store, "default", provider="usajobs", rate_limit=600,
                             jitter_seconds=0), respond, str(control), "USAJOBS")


class ReviewedAggregatorOriginTests(unittest.TestCase):
    # Borrow only the fixtures/helpers; the parent's own tests are not re-run here.
    setUp, tearDown, _reopen_and_read_view = _provenance.EmployerDiscoveryProvenanceTests.setUp, \
        _provenance.EmployerDiscoveryProvenanceTests.tearDown, \
        _provenance.EmployerDiscoveryProvenanceTests._reopen_and_read_view

    def _enroll(self, setup):
        collector, body, job_id, label = setup(self)
        transport = body if callable(body) else (lambda request: httpx.Response(200, json=body))
        collect_source(self.store, collector, "fixture", refresh_matches=False,
                       transport=httpx.MockTransport(transport))
        request = list_discovery_requests(self.store)[0]
        with self.store.engine.connect() as connection:
            candidate_id = connection.execute(select(m.company_discovery_requests.c.candidate_id).where(
                m.company_discovery_requests.c.id == request["id"])).scalar_one()
            candidate = connection.execute(select(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == candidate_id)).mappings().one()
        native = candidate["normalized"]["attributes"]["native_job_id"]
        job_id = str(native) if job_id is None else job_id
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"])).mappings().one()
            from packages.persistence.store import upsert
            upsert(connection, m.routes, {
                "id": "reviewed-employer-original-route", "job_id": row["trigger_job_id"],
                "company_id": row["company_id"], "provider": "greenhouse", "tenant": "reviewed",
                "requisition": "101", "url": "https://job-boards.greenhouse.io/reviewed/jobs/101"})
        pages = {"/robots.txt": "User-agent: *\nAllow: /",
                 "/": '<a rel="careers" href="/careers">Careers</a>',
                 "/careers": '<a href="https://job-boards.greenhouse.io/reviewed">Open jobs</a>'}
        jobs = [{"id": 101, "title": "Python Engineer", "content": "<p>Python remote role</p>",
                 "location": {"name": "Remote"},
                 "absolute_url": "https://job-boards.greenhouse.io/reviewed/jobs/101"}]

        def fetch_page(client, url, deadline):
            req = httpx.Request("GET", url)
            return httpx.Response(200 if req.url.path in pages else 404,
                                  text=pages.get(req.url.path, ""), request=req)

        def fetch_board(adapter, suffix, params=None):
            return {"name": "Different provider display name"} if not suffix else {"jobs": jobs}

        queued = approve_discovery_request(self.store, request["id"], "https://employer.example/",
                                           request["revision"], confirm_company_identity=True, confirmed_company_name=confirmed_company_name(self.store, request))
        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", fetch_page), \
                patch.object(Greenhouse, "_get", fetch_board):
            result = execute_operation(queued["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        self.store.engine.dispose()
        return request, candidate, job_id, label

    def _event(self, profile_id="fixture"):
        rows = self._reopen_and_read_view(profile_id=profile_id)
        view = next(row for row in rows if row["tenant"] == "reviewed")
        return next(e for e in view["provenance"]["events"] if e["action"] == "COMPANY_SOURCE_DISCOVERED")

    def _check(self, setup):
        _request, candidate, job_id, label = self._enroll(setup)
        self.assertEqual(self._event()["details"]["discovered_from"],
                         {"origin_label": label, "job_id": job_id})
        # Unscoped and foreign-profile readbacks stay unknown.
        self.assertNotIn("discovered_from", self._event(None)["details"])
        # Missing collector source_id stamp -> unknown (negative control).
        normalized = deepcopy(candidate["normalized"])
        normalized["attributes"].pop("source_id")
        self._with_candidate(candidate["id"], normalized)
        self.assertNotIn("discovered_from", self._event()["details"])
        # Native ID that disagrees with the public requisition -> unknown.
        normalized = deepcopy(candidate["normalized"])
        normalized["attributes"]["native_job_id"] = "different-id"
        self._with_candidate(candidate["id"], normalized)
        self.assertNotIn("discovered_from", self._event()["details"])
        # Unsupported provider label -> unknown (no label invented).
        normalized = deepcopy(candidate["normalized"])
        normalized["attributes"]["provider"] = "unlisted"
        self._with_candidate(candidate["id"], normalized)
        self.assertNotIn("discovered_from", self._event()["details"])
        self._with_candidate(candidate["id"], candidate["normalized"])
        self.assertEqual(self._event()["details"]["discovered_from"],
                         {"origin_label": label, "job_id": job_id})

    def _with_candidate(self, candidate_id, normalized):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == candidate_id).values(normalized=normalized))

    def test_remoteok_reviewed_origin_lineage(self):
        self._check(_remoteok)

    def test_arbeitnow_reviewed_origin_lineage(self):
        self._check(_arbeitnow)

    def test_usajobs_reviewed_origin_lineage(self):
        self._check(_usajobs)

    def test_provenance_event_ordering_tie_breaks_by_id_and_unlinked_history_stays_unknown(self):
        _request, _candidate, job_id, label = self._enroll(_usajobs)
        rows = self._reopen_and_read_view(profile_id="fixture")
        view = next(row for row in rows if row["tenant"] == "reviewed")
        events = view["provenance"]["events"]
        linked = next(event for event in events if event["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertEqual(linked["details"]["discovered_from"],
                         {"origin_label": label, "job_id": job_id})
        with self.store.engine.connect() as connection:
            source_audit = dict(connection.execute(select(m.audit).where(
                m.audit.c.id == linked["id"])).mappings().one())
        legacy_payload = dict(source_audit["payload"])
        legacy_payload.pop("discovery_request_id", None)
        legacy_payload.pop("discovery_operation_id", None)
        tie_id = "z" * 64
        older_id = "y" * 64
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id=tie_id, entity_id=source_audit["entity_id"], action="COMPANY_SOURCE_DISCOVERED",
                payload=legacy_payload, timestamp=source_audit["timestamp"]))
            connection.execute(m.audit.insert().values(
                id=older_id, entity_id=source_audit["entity_id"], action="COMPANY_SOURCE_DISCOVERED",
                payload=legacy_payload, timestamp="2000-01-01T00:00:00+00:00"))
        rows = self._reopen_and_read_view(profile_id="fixture")
        view = next(row for row in rows if row["tenant"] == "reviewed")
        events = view["provenance"]["events"]
        ordered_keys = [(event["timestamp"], event["id"]) for event in events]
        self.assertEqual(ordered_keys, sorted(ordered_keys, reverse=True))
        ids = [event["id"] for event in events]
        self.assertIn(tie_id, ids)
        self.assertIn(linked["id"], ids)
        self.assertIn(older_id, ids)
        self.assertLess(ids.index(tie_id), ids.index(linked["id"]))
        self.assertLess(ids.index(linked["id"]), ids.index(older_id))
        by_id = {event["id"]: event for event in events}
        self.assertNotIn("discovered_from", by_id[tie_id]["details"])
        self.assertEqual(by_id[linked["id"]]["details"]["discovered_from"],
                         {"origin_label": label, "job_id": job_id})
        self.assertNotIn("discovered_from", by_id[older_id]["details"])

    def test_verified_receipt_path_stays_limited_to_bootstrap_aggregators(self):
        self.assertEqual(set(sources._DISCOVERED_FROM_LABELS), {"remotive", "wwr", "yubhub"})
        self.assertEqual(set(sources._REVIEWED_ORIGIN_LABELS) - set(sources._DISCOVERED_FROM_LABELS),
                         {"remoteok", "arbeitnow", "usajobs"})
        self.assertNotIn("testedrecruits", sources._REVIEWED_ORIGIN_LABELS)


@unittest.skipUnless(POSTGRES_URL, "Set MJOBS_TEST_POSTGRES_URL to a disposable loopback mjobs_test database")
class ReviewedAggregatorOriginPostgresTests(ReviewedAggregatorOriginTests):
    """Run the reviewed-origin lineage and ordering checks against PostgreSQL."""

    def setUp(self):
        from tests.integration.test_lever_form_review_flow import _disposable_postgres_url

        url = _disposable_postgres_url(POSTGRES_URL)
        self.schema = "mjobs_origin_079_" + uuid4().hex
        self.admin = create_engine(url)
        self.addCleanup(self._drop_schema)
        with self.admin.begin() as connection:
            connection.execute(text('CREATE SCHEMA "' + self.schema + '"'))
        self.url = url.update_query_dict({
            "options": "-csearch_path=" + self.schema + " -clock_timeout=5000 -cstatement_timeout=30000",
        }).render_as_string(hide_password=False)
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.url}):
            from alembic import command
            from alembic.config import Config
            command.upgrade(Config("alembic.ini"), "head")
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-origin-079-")
        self.root = Path(self.temp.name)
        self.store = Store(self.url)
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(deepcopy(PROFILE))
        save_search_profile(self.store, {
            "id": "all-sources",
            "profile_id": "fixture",
            "name": "All employers",
            "enabled": True,
            "source_ids": [],
        })
        self.env = {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(self.root / "outputs"),
        }

    def _drop_schema(self):
        try:
            suffix = self.schema.removeprefix("mjobs_origin_079_")
            if (not self.schema.startswith("mjobs_origin_079_") or len(suffix) != 32
                    or any(char not in "0123456789abcdef" for char in suffix)):
                raise ValueError("Unexpected disposable provenance schema")
            with self.admin.begin() as connection:
                connection.execute(text('DROP SCHEMA IF EXISTS "' + self.schema + '" CASCADE'))
        finally:
            self.admin.dispose()


if __name__ == "__main__":
    unittest.main()
