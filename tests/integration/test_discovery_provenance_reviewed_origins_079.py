"""MJ-REQ-079: reviewed-enrollment origin lineage for more default-tenant aggregators.

User-reported (reviewed) attribution is extended to RemoteOK and Arbeitnow; the
verified-receipt path stays limited to the bootstrap-verified aggregators.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from services.company_discovery import sources
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.requests import approve_discovery_request, list_discovery_requests
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.greenhouse import Greenhouse
from tests.integration import test_employer_discovery_provenance as _provenance
from tests.integration.test_remoteok import RAW_REMOTEOK_PAYLOAD
from workers.tasks import execute_operation

ARBEITNOW = json.loads((Path(__file__).parents[1] / "fixtures" / "arbeitnow.json").read_text(encoding="utf-8"))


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


class ReviewedAggregatorOriginTests(unittest.TestCase):
    # Borrow only the fixtures/helpers; the parent's own tests are not re-run here.
    setUp, tearDown, _reopen_and_read_view = _provenance.EmployerDiscoveryProvenanceTests.setUp, \
        _provenance.EmployerDiscoveryProvenanceTests.tearDown, \
        _provenance.EmployerDiscoveryProvenanceTests._reopen_and_read_view

    def _enroll(self, setup):
        collector, body, job_id, label = setup(self)
        collect_source(self.store, collector, "fixture", refresh_matches=False,
                       transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body)))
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
                                           request["revision"], confirm_company_identity=True)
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

    def test_verified_receipt_path_stays_limited_to_bootstrap_aggregators(self):
        self.assertEqual(set(sources._DISCOVERED_FROM_LABELS), {"remotive", "wwr", "yubhub"})
        self.assertEqual(set(sources._REVIEWED_ORIGIN_LABELS) - set(sources._DISCOVERED_FROM_LABELS),
                         {"remoteok", "arbeitnow"})
        self.assertNotIn("testedrecruits", sources._REVIEWED_ORIGIN_LABELS)


if __name__ == "__main__":
    unittest.main()
