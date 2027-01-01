"""Ordinary approved-request discovery recovery across an expired worker lease (#57).

Reuses the existing synthetic blocked-redirect fixture. An approved
NEW_ATS_TENANT discovery request queues one ordinary COMPANY_DISCOVER
operation; a separate Python process claims it and exits abruptly before any
provider work. The parent expires the lease, proves a single recovery through
the production recovery path, checks the public profile progress readback, and
a fresh process completes the same request exactly once with mocked local
transports only. No network, Redis, PostgreSQL, browser or provider is used.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.domains import record_company_domain
from services.dedupe.route_redirects import RouteRedirectProbeClient
from tests.integration import test_company_redirect_discovery_57 as fixture
from tests.integration.test_remotive import RAW_REMOTIVE_PAYLOAD
from tests.integration.test_spine import PROFILE
from workers.operations import recover_expired


ROOT = Path(__file__).resolve().parents[2]

_CLAIM_THEN_EXIT_CHILD = r"""
import json
import os
import sys
from pathlib import Path

from packages.persistence.store import Store
from workers.operations import claim

database_url, operation_id, observation_path = sys.argv[1:4]
store = Store(database_url)
try:
    claimed = claim(store, operation_id)
    assert claimed is not None, "ordinary discovery operation was not claimable"
    assert claimed["state"] == "RUNNING", claimed
    assert claimed["attempt_count"] == 1, claimed
    assert claimed["lease_expires_at"], claimed
    with Path(observation_path).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "stage": "ordinary_claimed_then_abrupt_exit",
            "pid": os.getpid(),
            "state": claimed["state"],
            "attempt_count": claimed["attempt_count"],
            "lease_expires_at": claimed["lease_expires_at"],
        }, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
finally:
    store.engine.dispose()
# Deliberately bypass Python cleanup and worker finalization after the claim
# transaction commits. No provider request has started in this child.
os._exit(73)
"""

_RESUME_CHILD = r"""
import json
import os
import socket
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.public_client import PublicCompanyClient
from services.dedupe.route_redirects import RouteRedirectProbeClient
from workers.tasks import execute_operation

database_url, operation_id, observation_path = sys.argv[1:4]
pages = {
    "/robots.txt": "User-agent: *\nAllow: /",
    "/": '<a rel="careers" href="/careers">Careers</a>',
    "/careers": '<link rel="alternate" type="application/feed+json" href="/jobs.json">',
    "/jobs.json": (
        '{"version":"https://jsonfeed.org/version/1.1","items":['
        '{"id":"extra-role","title":"Python Engineer",'
        '"content_text":"Python SQL","url":"https://acme57.example/jobs/extra-role"}]}'
    ),
    "/jobs/extra-role": "<html>No structured evidence</html>",
}
requests = []

def response(_client, url, _deadline):
    requests.append(str(url))
    request = httpx.Request("GET", url)
    payload = pages.get(request.url.path)
    if payload is None:
        return httpx.Response(404, request=request)
    return httpx.Response(200, text=payload, request=request)

def forbid(*_args, **_kwargs):
    raise AssertionError("completed recovery replay attempted egress")

def trap(*_args, **_kwargs):
    raise AssertionError("unexpected network access in ordinary resume process")

def observe(payload):
    with Path(observation_path).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())

store = Store(database_url)
try:
    with store.engine.connect() as connection:
        before = dict(connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id,
        )).mappings().one())
    with patch.object(socket, "create_connection", side_effect=trap), \
            patch.object(socket, "getaddrinfo", side_effect=trap), \
            patch.object(PublicCompanyClient, "_request_once", response), \
            patch.object(RouteRedirectProbeClient, "_request_once", trap), \
            patch.object(RouteRedirectProbeClient, "_load_robots", trap):
        first = execute_operation(operation_id)
    requests_after_first = len(requests)
    with patch.object(socket, "create_connection", side_effect=trap), \
            patch.object(socket, "getaddrinfo", side_effect=trap), \
            patch.object(PublicCompanyClient, "_request_once", forbid), \
            patch.object(RouteRedirectProbeClient, "_request_once", forbid), \
            patch.object(RouteRedirectProbeClient, "_load_robots", forbid):
        replay = execute_operation(operation_id)
    observe({
        "stage": "ordinary_resume",
        "pid": os.getpid(),
        "seen_before": {
            "state": before["state"],
            "attempt_count": before["attempt_count"],
            "retry_count": before["retry_count"],
            "error": before["error"],
            "lease_expires_at": before["lease_expires_at"],
            "params": before["params"],
        },
        "first": first,
        "replay": replay,
        "requests": requests,
        "requests_after_first": requests_after_first,
        "requests_after_replay": len(requests),
    })
finally:
    store.engine.dispose()
"""


_BROKEN_SOURCE_RESUME_CHILD = r"""
import json
import os
import socket
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.public_client import PublicCompanyClient
from services.discovery.sources.greenhouse import Greenhouse
from workers.tasks import execute_operation

database_url, operation_id, observation_path = sys.argv[1:4]
markup = (
    '<script src="https://boards.greenhouse.io/embed/job_board/js?for=example">'
    '</script>'
)
jobs = [{
    "id": 101,
    "title": "Python Engineer",
    "content": "<p>Python remote role</p>",
    "location": {"name": "Remote"},
    "absolute_url": "https://job-boards.greenhouse.io/example/jobs/101",
}]
pages = {
    "/robots.txt": "User-agent: *\nAllow: /",
    "/": '<a rel="careers" href="/careers">Careers</a>',
    "/careers": markup,
}
requests = []

def response(_client, url, _deadline):
    requests.append(str(url))
    request = httpx.Request("GET", url)
    payload = pages.get(request.url.path)
    if payload is None:
        return httpx.Response(404, request=request)
    return httpx.Response(200, text=payload, request=request)

def board(_adapter, suffix, params=None):
    return {"name": "Provider display name"} if not suffix else {"jobs": jobs}

def forbid(*_args, **_kwargs):
    raise AssertionError("completed broken-source replay attempted egress")

def trap(*_args, **_kwargs):
    raise AssertionError("unexpected network access in broken-source resume process")

def observe(payload):
    with Path(observation_path).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())

store = Store(database_url)
try:
    with store.engine.connect() as connection:
        before = dict(connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id,
        )).mappings().one())
        source_before = dict(connection.execute(select(m.company_sources)).mappings().one())
    with patch.object(socket, "create_connection", side_effect=trap), \
            patch.object(socket, "getaddrinfo", side_effect=trap), \
            patch.object(PublicCompanyClient, "_request_once", response), \
            patch.object(Greenhouse, "_get", board):
        first = execute_operation(operation_id)
    requests_after_first = len(requests)
    with patch.object(socket, "create_connection", side_effect=trap), \
            patch.object(socket, "getaddrinfo", side_effect=trap), \
            patch.object(PublicCompanyClient, "_request_once", forbid), \
            patch.object(Greenhouse, "_get", forbid):
        replay = execute_operation(operation_id)
    with store.engine.connect() as connection:
        source_after = dict(connection.execute(select(m.company_sources)).mappings().one())
        collector_after = dict(connection.execute(select(m.job_sources)).mappings().one())
    observe({
        "stage": "broken_source_resume",
        "pid": os.getpid(),
        "seen_before": {
            "state": before["state"],
            "attempt_count": before["attempt_count"],
            "retry_count": before["retry_count"],
            "error": before["error"],
            "lease_expires_at": before["lease_expires_at"],
            "params": before["params"],
        },
        "first": first,
        "replay": replay,
        "requests": requests,
        "requests_after_first": requests_after_first,
        "requests_after_replay": len(requests),
        "source_before": source_before,
        "source_after": source_after,
        "collector_after": collector_after,
    })
finally:
    store.engine.dispose()
"""


class CompanyDiscoveryOrdinaryRecovery57Tests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.CompanyRedirectDiscovery57Tests(methodName="runTest")
        self.addCleanup(self.case.tearDown)
        self.case.setUp()
        self.observation_path = self.case.root / "ordinary-recovery-observations.jsonl"

    def _environment(self):
        python_path = str(ROOT)
        if os.environ.get("PYTHONPATH"):
            python_path += os.pathsep + os.environ["PYTHONPATH"]
        inherited = {
            key: os.environ[key] for key in (
                "PATH", "SYSTEMROOT", "SystemDrive", "WINDIR", "TEMP",
                "TMP", "LOCALAPPDATA", "APPDATA",
            ) if key in os.environ
        }
        return {
            **inherited,
            "PYTHONPATH": python_path,
            "PYTHONUTF8": "1",
            "MJOBS_DATABASE_URL": self.case.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(self.case.root / "outputs"),
        }

    def _run_child(self, script, *arguments):
        return subprocess.run(
            [sys.executable, "-c", script, self.case.store.url, *arguments],
            cwd=ROOT,
            env=self._environment(),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def _observation(self, stage):
        rows = [
            json.loads(line)
            for line in self.observation_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        matched = [row for row in rows if row.get("stage") == stage]
        self.assertEqual(len(matched), 1, rows)
        return matched[0]

    def _operation(self, operation_id):
        with self.case.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())

    def _request(self, request_id):
        with self.case.store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id,
            )).mappings().one())

    def _read_progress(self, operation_id, profile_id="fixture"):
        reopened = Store(self.case.store.url)
        try:
            app = create_app(
                reopened, "http://127.0.0.1:1", self.case.root / "outputs",
                redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL",
            )
            client = TestClient(app)
            try:
                return client.get(
                    f"/profiles/{profile_id}/operations/{operation_id}/progress",
                )
            finally:
                client.close()
        finally:
            reopened.engine.dispose()

    def _read_public(self, path, **params):
        reopened = Store(self.case.store.url)
        try:
            app = create_app(
                reopened, "http://127.0.0.1:1", self.case.root / "outputs",
                redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL",
            )
            client = TestClient(app)
            try:
                return client.get(path, params=params or None)
            finally:
                client.close()
        finally:
            reopened.engine.dispose()

    def _approve_blocked_redirect(self, match_score=50.0):
        with self.case.store.engine.begin() as connection:
            connection.execute(update(m.matches).where(
                m.matches.c.id == "match-57",
            ).values(score=match_score))
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == "cand-57",
            ).values(normalized={"attributes": {
                "source_endpoint": "https://board.example/feed",
            }}))

        def request_once(client, url, deadline):
            return httpx.Response(
                302,
                headers={"location": "https://boards.greenhouse.io/newco/jobs/42"},
                request=httpx.Request("GET", url),
            )

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            blocked = self.case.client.post(
                self.case.endpoint,
                json={"expected_profile_version": self.case.profile["version"]},
            )
        self.assertEqual(blocked.status_code, 200, blocked.text)
        body = blocked.json()
        self.assertEqual(body["status"], "BLOCKED")
        discovery = body["discovery_request"]
        self.assertEqual(discovery["state"], "NEEDS_ORIGIN_REVIEW")
        expected_reasons = (["MATCH_ELIGIBLE_JOB", "NEW_ATS_TENANT"]
                            if match_score >= 60 else ["NEW_ATS_TENANT"])
        self.assertEqual(sorted(discovery["reasons"]), expected_reasons)

        record_company_domain(
            self.case.store, "comp-57", "acme57.example",
            "VERIFIED_EXISTING_DOMAIN", ["Synthetic reviewed evidence"],
        )
        review = self.case.client.post(
            f"/company-discovery/requests/{discovery['id']}/review",
            json={
                "website": "https://acme57.example/",
                "revision": discovery["revision"],
            },
        )
        self.assertEqual(review.status_code, 202, review.text)
        queued = review.json()
        self.assertEqual(queued["status"], "QUEUED")
        self.assertIsNotNone(queued["operation_id"])
        return discovery, queued

    def test_recovery_authorization_refuses_foreign_profile_parameters(self):
        from services.company_discovery.requests import authorize_discovery_request
        from services.company_discovery.public_client import PublicFetchError

        _, queued = self._approve_blocked_redirect()
        operation = self._operation(queued['operation_id'])
        authorize_discovery_request(self.case.store, operation)
        original = operation['params']
        for field, value in (('profile_id', 'foreign-profile-57'),
                             ('profile_version', 'foreign-version-57')):
            with self.subTest(field=field):
                operation['params'] = {**original, field: value}
                with self.assertRaisesRegex(PublicFetchError, 'DISCOVERY_AUTHORIZATION_CHANGED'):
                    authorize_discovery_request(self.case.store, operation)

    def test_reviewed_new_ats_tenant_trigger_survives_match_eligible_reason(self):
        discovery, queued = self._approve_blocked_redirect(match_score=70.0)
        queued_request = self._request(discovery["id"])
        self.assertEqual(
            sorted(queued_request["reasons"]),
            ["MATCH_ELIGIBLE_JOB", "NEW_ATS_TENANT"],
        )
        operation = self._operation(queued["operation_id"])
        self.assertEqual(operation["params"]["trigger_reason"], "NEW_ATS_TENANT")
        self.assertEqual(operation["params"]["dispatch_priority"], "NORMAL")
        public_operation = self._read_public(f"/operations/{queued['operation_id']}")
        self.assertEqual(public_operation.status_code, 200, public_operation.text)
        self.assertEqual(
            public_operation.json()["params"]["trigger_reason"], "NEW_ATS_TENANT",
        )
        request_readback = self._read_public(
            "/company-discovery/requests", profile_id="fixture",
        )
        self.assertEqual(request_readback.status_code, 200, request_readback.text)
        matching = [
            row for row in request_readback.json()["requests"]
            if row["id"] == discovery["id"]
        ]
        self.assertEqual(len(matching), 1, request_readback.json())
        self.assertEqual(
            sorted(matching[0]["reasons"]), ["MATCH_ELIGIBLE_JOB", "NEW_ATS_TENANT"],
        )
        self.assertEqual(matching[0]["highest_match_score"], 70.0)
        foreign_readback = self._read_public(
            "/company-discovery/requests", profile_id="foreign-profile-57",
        )
        self.assertEqual(foreign_readback.status_code, 200, foreign_readback.text)
        self.assertEqual(foreign_readback.json()["requests"], [])
        owned_progress = self._read_progress(queued["operation_id"], "fixture")
        self.assertEqual(owned_progress.status_code, 200, owned_progress.text)
        progress_body = owned_progress.json()
        self.assertEqual(progress_body["operation_id"], queued["operation_id"])
        self.assertEqual(progress_body["operation_type"], "COMPANY_DISCOVER")
        self.assertEqual(progress_body["state"], "QUEUED")
        for private_field in ("params", "error", "recovery_metadata"):
            self.assertNotIn(private_field, progress_body)
        foreign_progress = self._read_progress(
            queued["operation_id"], "foreign-profile-57",
        )
        self.assertEqual(foreign_progress.status_code, 404, foreign_progress.text)
        self.assertEqual(
            foreign_progress.json(), {"detail": {"code": "OPERATION_NOT_FOUND"}},
        )
        owned_operations = self._read_public("/operations", profile_id="fixture")
        self.assertEqual(owned_operations.status_code, 200, owned_operations.text)
        listed = [
            row for row in owned_operations.json()["operations"]
            if row["id"] == queued["operation_id"]
        ]
        self.assertEqual(len(listed), 1, owned_operations.json())
        self.assertEqual(listed[0]["params"]["trigger_reason"], "NEW_ATS_TENANT")
        self.assertEqual(listed[0]["params"]["profile_id"], "fixture")
        foreign_operations = self._read_public(
            "/operations", profile_id="foreign-profile-57",
        )
        self.assertEqual(foreign_operations.status_code, 200, foreign_operations.text)
        self.assertEqual(foreign_operations.json()["operations"], [])
        self.assertEqual(
            foreign_operations.json()["queue_depth"],
            {"queued": 0, "running": 0, "total": 0},
        )

    def test_recovered_foreign_profile_operation_is_blocked_before_discovery(self):
        discovery, queued = self._approve_blocked_redirect()
        request_id, operation_id = discovery['id'], queued['operation_id']
        request_before = self._request(request_id)
        crashed = self._run_child(_CLAIM_THEN_EXIT_CHILD, operation_id, str(self.observation_path))
        self.assertEqual(crashed.returncode, 73, crashed.stderr)
        running = self._operation(operation_id)
        params = {**running['params'], 'profile_id': self.case.foreign_profile['id'],
                  'profile_version': self.case.foreign_profile['version']}
        with self.case.store.engine.begin() as connection:
            before_sources = [dict(row) for row in connection.execute(
                select(m.company_sources).order_by(m.company_sources.c.id)).mappings()]
            before_jobs = [dict(row) for row in connection.execute(
                select(m.jobs).order_by(m.jobs.c.id)).mappings()]
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                params=params, lease_expires_at=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()))
        self.assertEqual(recover_expired(self.case.store), 1)
        resumed = self._run_child(_RESUME_CHILD, operation_id, str(self.observation_path))
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        observation = self._observation('ordinary_resume')
        self.assertEqual(observation['first']['status'], 'BLOCKED')
        self.assertEqual(observation['replay']['status'], 'ALREADY_CLAIMED_OR_CAPACITY')
        self.assertEqual(observation['requests'], [])
        self.assertEqual(self._request(request_id), request_before)
        blocked = self._operation(operation_id)
        self.assertEqual(blocked['state'], 'BLOCKED')
        self.assertEqual(blocked['error'], 'DISCOVERY_AUTHORIZATION_CHANGED')
        with self.case.store.engine.connect() as connection:
            self.assertEqual([dict(row) for row in connection.execute(
                select(m.company_sources).order_by(m.company_sources.c.id)).mappings()], before_sources)
            self.assertEqual([dict(row) for row in connection.execute(
                select(m.jobs).order_by(m.jobs.c.id)).mappings()], before_jobs)
            self.assertEqual(connection.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.action == 'COMPANY_SOURCE_DISCOVERED')).scalar_one(), 0)

    def test_approved_request_recovers_expired_worker_lease_and_completes_once(self):
        discovery, queued = self._approve_blocked_redirect()
        request_id = discovery["id"]
        operation_id = queued["operation_id"]
        pending_request = self._request(request_id)
        pending_operation = self._operation(operation_id)
        self.assertEqual(pending_request["state"], "QUEUED")
        self.assertEqual(pending_request["authorization"], "USER_CANDIDATE")
        self.assertEqual(pending_request["reasons"], ["NEW_ATS_TENANT"])
        self.assertEqual(pending_request["operation_id"], operation_id)
        self.assertEqual(pending_operation["kind"], "COMPANY_DISCOVER")
        self.assertEqual(pending_operation["state"], "QUEUED")
        self.assertEqual(pending_operation["entity_id"], "comp-57")
        # The queued operation preserves the reviewed request's NEW_ATS_TENANT trigger.
        self.assertEqual(pending_operation["params"]["trigger_reason"], "NEW_ATS_TENANT")
        public_operation = self._read_public(f"/operations/{operation_id}")
        self.assertEqual(public_operation.status_code, 200, public_operation.text)
        self.assertEqual(public_operation.json()["params"]["trigger_reason"], "NEW_ATS_TENANT")
        request_readback = self._read_public(
            "/company-discovery/requests", profile_id="fixture",
        )
        self.assertEqual(request_readback.status_code, 200, request_readback.text)
        matching = [
            row for row in request_readback.json()["requests"]
            if row["id"] == request_id
        ]
        self.assertEqual(len(matching), 1, request_readback.json())
        self.assertEqual(matching[0]["reasons"], ["NEW_ATS_TENANT"])
        foreign_readback = self._read_public(
            "/company-discovery/requests", profile_id="foreign-profile-57",
        )
        self.assertEqual(foreign_readback.status_code, 200, foreign_readback.text)
        self.assertEqual(foreign_readback.json()["requests"], [])
        self.assertEqual(pending_operation["params"]["discovery_request_id"], request_id)
        self.assertEqual(
            pending_operation["params"]["discovery_request_revision"],
            pending_request["revision"],
        )
        self.assertEqual(
            pending_operation["params"]["candidate"]["company_website"],
            "https://acme57.example/",
        )
        with self.case.store.engine.connect() as connection:
            before_sources = connection.execute(
                select(func.count()).select_from(m.company_sources),
            ).scalar_one()

        crashed = self._run_child(
            _CLAIM_THEN_EXIT_CHILD, operation_id, str(self.observation_path),
        )
        self.assertEqual(crashed.returncode, 73, crashed.stderr)
        claimed = self._observation("ordinary_claimed_then_abrupt_exit")
        self.assertEqual(claimed["state"], "RUNNING")
        self.assertEqual(claimed["attempt_count"], 1)
        self.assertTrue(claimed["lease_expires_at"])
        running = self._operation(operation_id)
        self.assertEqual(running["state"], "RUNNING")
        self.assertEqual(running["attempt_count"], 1)
        self.assertEqual(running["lease_expires_at"], claimed["lease_expires_at"])
        self.assertEqual(self._request(request_id), pending_request)

        with self.case.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id,
                m.operations.c.state == "RUNNING",
            ).values(lease_expires_at=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()))
        self.assertEqual(recover_expired(self.case.store), 1)
        self.assertEqual(recover_expired(self.case.store), 0)
        recovered = self._operation(operation_id)
        self.assertEqual(recovered["state"], "QUEUED")
        self.assertEqual(recovered["error"], "LEASE_EXPIRED")
        self.assertEqual(recovered["attempt_count"], 1)
        self.assertEqual(recovered["retry_count"], 1)
        self.assertIsNone(recovered["lease_expires_at"])
        self.assertEqual(self._request(request_id), pending_request)
        with self.case.store.engine.connect() as connection:
            self.assertEqual(connection.execute(
                select(func.count()).select_from(m.operations).where(
                    m.operations.c.id == operation_id,
                ),
            ).scalar_one(), 1)
            self.assertEqual(connection.execute(
                select(func.count()).select_from(m.operations).where(
                    m.operations.c.kind == "COMPANY_DISCOVER",
                ),
            ).scalar_one(), 1)

        queued_progress = self._read_progress(operation_id)
        self.assertEqual(queued_progress.status_code, 200, queued_progress.text)
        queued_body = queued_progress.json()
        self.assertEqual(queued_body["operation_id"], operation_id)
        self.assertEqual(queued_body["operation_type"], "COMPANY_DISCOVER")
        self.assertEqual(queued_body["entity_id"], "comp-57")
        self.assertEqual(queued_body["state"], "QUEUED")
        self.assertEqual(queued_body["current_step"], "RECOVERING")
        self.assertEqual(queued_body["recovery_summary"], "RESUME")
        self.assertEqual(queued_body["retry_count"], 1)
        self.assertLess(queued_body["progress"], 100)
        self.assertIsNone(queued_body["completed_at"])
        self.assertIsNone(queued_body["error_category"])
        for private_field in ("params", "error", "recovery_metadata", "manual_auth_owner"):
            self.assertNotIn(private_field, queued_body)
        foreign = self._read_progress(operation_id, "foreign-profile-57")
        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(foreign.json(), {"detail": {"code": "OPERATION_NOT_FOUND"}})

        resumed = self._run_child(
            _RESUME_CHILD, operation_id, str(self.observation_path),
        )
        self.assertEqual(
            resumed.returncode, 0,
            f"resume child failed: {resumed.stdout}\n{resumed.stderr}",
        )
        observation = self._observation("ordinary_resume")
        self.assertNotEqual(observation["pid"], claimed["pid"])
        self.assertEqual(observation["seen_before"]["state"], "QUEUED")
        self.assertEqual(observation["seen_before"]["attempt_count"], 1)
        self.assertEqual(observation["seen_before"]["retry_count"], 1)
        self.assertEqual(observation["seen_before"]["error"], "LEASE_EXPIRED")
        self.assertEqual(observation["first"]["status"], "COMPLETED")
        self.assertEqual(observation["replay"]["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        self.assertEqual(
            observation["requests_after_replay"],
            observation["requests_after_first"],
        )
        self.assertTrue(observation["requests"])

        completed = self._operation(operation_id)
        self.assertEqual(completed["state"], "COMPLETED")
        self.assertEqual(completed["attempt_count"], 2)
        self.assertEqual(completed["retry_count"], 1)
        self.assertIsNone(completed["error"])
        self.assertEqual(self._request(request_id), pending_request)
        with self.case.store.engine.connect() as connection:
            operations = connection.execute(select(m.operations).where(
                m.operations.c.kind == "COMPANY_DISCOVER",
            )).mappings().all()
            leases = connection.execute(select(m.audit).where(
                m.audit.c.action == "LEASE_RECOVERY",
                m.audit.c.entity_id == operation_id,
            )).mappings().all()
            discovered = connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
            )).mappings().all()
            authorized = connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_AUTHORIZED",
                m.audit.c.entity_id == request_id,
            )).mappings().all()
            sources_after = connection.execute(
                select(func.count()).select_from(m.company_sources),
            ).scalar_one()
            jobs_for_company = connection.execute(select(m.jobs.c.requisition).where(
                m.jobs.c.company_id == "comp-57",
            )).scalars().all()
            sources = connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == "comp-57",
            )).mappings().all()
        self.assertEqual(len(operations), 1)
        self.assertEqual(len(leases), 1)
        self.assertEqual(len(discovered), 1)
        self.assertEqual(len(authorized), 1)
        self.assertEqual(sources_after, before_sources + 1)
        self.assertEqual(sorted(jobs_for_company), ["extra-role", "req-57"])
        self.assertTrue(any(
            row["provider"] == "json_feed" and row["enabled"]
            for row in sources
        ))

        completed_progress = self._read_progress(operation_id)
        self.assertEqual(completed_progress.status_code, 200, completed_progress.text)
        completed_body = completed_progress.json()
        self.assertEqual(completed_body["state"], "COMPLETED")
        self.assertEqual(completed_body["current_step"], "COMPLETED")
        self.assertEqual(completed_body["progress"], 100)
        self.assertEqual(completed_body["retry_count"], 1)
        self.assertEqual(completed_body["recovery_summary"], "NONE")
        self.assertIsNotNone(completed_body["completed_at"])
        self.assertIsNone(completed_body["error_category"])


class KnownSourceBrokenRecovery57Tests(unittest.TestCase):
    """KNOWN_SOURCE_BROKEN workflow replay and profile separation (#57)."""

    def setUp(self):
        from tests.integration import test_first_party_source_failure_57 as source_fixture
        self.case = source_fixture.FirstPartySourceFailure57Tests(methodName="runTest")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.observation_path = self.case.root / "broken-source-recovery-observations.jsonl"

    def _environment(self):
        python_path = str(ROOT)
        if os.environ.get("PYTHONPATH"):
            python_path += os.pathsep + os.environ["PYTHONPATH"]
        inherited = {
            key: os.environ[key] for key in (
                "PATH", "SYSTEMROOT", "SystemDrive", "WINDIR", "TEMP",
                "TMP", "LOCALAPPDATA", "APPDATA",
            ) if key in os.environ
        }
        return {
            **inherited,
            **self.case.env,
            "PYTHONPATH": python_path,
            "PYTHONUTF8": "1",
        }

    def _run_child(self, script, *arguments):
        return subprocess.run(
            [sys.executable, "-c", script, self.case.store.url, *arguments],
            cwd=ROOT,
            env=self._environment(),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def _observation(self, stage):
        rows = [
            json.loads(line)
            for line in self.observation_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        matched = [row for row in rows if row.get("stage") == stage]
        self.assertEqual(len(matched), 1, rows)
        return matched[0]

    def _operation(self, operation_id):
        with self.case.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())

    def _read_progress(self, operation_id, profile_id="fixture"):
        reopened = Store(self.case.store.url)
        try:
            app = create_app(
                reopened, "http://127.0.0.1:1", self.case.root / "outputs",
                redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL",
            )
            client = TestClient(app)
            try:
                return client.get(
                    f"/profiles/{profile_id}/operations/{operation_id}/progress",
                )
            finally:
                client.close()
        finally:
            reopened.engine.dispose()

    def _read_public(self, path, **params):
        reopened = Store(self.case.store.url)
        try:
            app = create_app(
                reopened, "http://127.0.0.1:1", self.case.root / "outputs",
                redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL",
            )
            client = TestClient(app)
            try:
                return client.get(path, params=params or None)
            finally:
                client.close()
        finally:
            reopened.engine.dispose()

    def _save_foreign_profile(self):
        foreign = self.case.store.profile("fixture")
        foreign["id"] = "foreign-profile-57"
        self.case.store.save_profile(foreign)
        return self.case.store.profile("foreign-profile-57")

    def _trigger_known_source_broken(self):
        self.case._fail("SOURCE_HTTP_404")
        operations = self.case._operations()
        self.assertEqual(len(operations), 1, operations)
        operation = operations[0]
        self.assertEqual(operation["state"], "QUEUED")
        self.assertEqual(operation["params"]["trigger_reason"], "KNOWN_SOURCE_BROKEN")
        self.assertEqual(operation["params"]["profile_id"], "fixture")
        self.assertEqual(
            operation["params"]["profile_version"],
            self.case.store.profile("fixture")["version"],
        )
        return operation

    def test_known_source_broken_recovers_expired_lease_and_replays_inert(self):
        operation = self._trigger_known_source_broken()
        operation_id = operation["id"]
        self._save_foreign_profile()

        crashed = self._run_child(
            _CLAIM_THEN_EXIT_CHILD, operation_id, str(self.observation_path),
        )
        self.assertEqual(crashed.returncode, 73, crashed.stderr)
        claimed = self._observation("ordinary_claimed_then_abrupt_exit")
        self.assertEqual(claimed["state"], "RUNNING")
        self.assertEqual(claimed["attempt_count"], 1)

        with self.case.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id,
                m.operations.c.state == "RUNNING",
            ).values(lease_expires_at=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()))
        self.assertEqual(recover_expired(self.case.store), 1)
        self.assertEqual(recover_expired(self.case.store), 0)
        recovered = self._operation(operation_id)
        self.assertEqual(recovered["state"], "QUEUED")
        self.assertEqual(recovered["error"], "LEASE_EXPIRED")
        self.assertEqual(recovered["attempt_count"], 1)
        self.assertEqual(recovered["retry_count"], 1)
        self.assertIsNone(recovered["lease_expires_at"])

        owned_progress = self._read_progress(operation_id, "fixture")
        self.assertEqual(owned_progress.status_code, 200, owned_progress.text)
        progress = owned_progress.json()
        self.assertEqual(progress["operation_id"], operation_id)
        self.assertEqual(progress["operation_type"], "COMPANY_DISCOVER")
        self.assertEqual(progress["state"], "QUEUED")
        self.assertEqual(progress["recovery_summary"], "RESUME")
        self.assertEqual(progress["retry_count"], 1)
        for private_field in ("params", "error", "recovery_metadata"):
            self.assertNotIn(private_field, progress)
        foreign_progress = self._read_progress(operation_id, "foreign-profile-57")
        self.assertEqual(foreign_progress.status_code, 404, foreign_progress.text)
        self.assertEqual(
            foreign_progress.json(), {"detail": {"code": "OPERATION_NOT_FOUND"}},
        )
        owned_operations = self._read_public("/operations", profile_id="fixture")
        self.assertEqual(owned_operations.status_code, 200, owned_operations.text)
        listed = [
            row for row in owned_operations.json()["operations"]
            if row["id"] == operation_id
        ]
        self.assertEqual(len(listed), 1, owned_operations.json())
        self.assertEqual(listed[0]["params"]["trigger_reason"], "KNOWN_SOURCE_BROKEN")
        self.assertEqual(listed[0]["params"]["profile_id"], "fixture")
        foreign_operations = self._read_public(
            "/operations", profile_id="foreign-profile-57",
        )
        self.assertEqual(foreign_operations.status_code, 200, foreign_operations.text)
        self.assertEqual(foreign_operations.json()["operations"], [])
        self.assertEqual(
            foreign_operations.json()["queue_depth"],
            {"queued": 0, "running": 0, "total": 0},
        )
        from services.company_discovery.public_client import PublicFetchError
        from services.company_discovery.source_failure import (
            authorize_source_broken_rediscovery,
        )
        authorize_source_broken_rediscovery(self.case.store, recovered)
        tampered = {
            **recovered,
            "params": {**recovered["params"],
                       "profile_id": "foreign-profile-57"},
        }
        with self.assertRaisesRegex(
                PublicFetchError, "DISCOVERY_AUTHORIZATION_CHANGED"):
            authorize_source_broken_rediscovery(self.case.store, tampered)

        resumed = self._run_child(
            _BROKEN_SOURCE_RESUME_CHILD, operation_id, str(self.observation_path),
        )
        self.assertEqual(
            resumed.returncode, 0,
            f"broken-source resume child failed: {resumed.stdout}\n{resumed.stderr}",
        )
        observation = self._observation("broken_source_resume")
        self.assertNotEqual(observation["pid"], claimed["pid"])
        self.assertEqual(observation["seen_before"]["state"], "QUEUED")
        self.assertEqual(observation["seen_before"]["attempt_count"], 1)
        self.assertEqual(observation["seen_before"]["retry_count"], 1)
        self.assertEqual(observation["seen_before"]["error"], "LEASE_EXPIRED")
        self.assertEqual(observation["seen_before"]["params"], operation["params"])
        self.assertEqual(observation["first"]["status"], "COMPLETED")
        self.assertEqual(observation["replay"]["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        self.assertTrue(observation["requests"])
        self.assertEqual(
            observation["requests_after_replay"],
            observation["requests_after_first"],
        )
        for field in (
            "id", "company_id", "provider", "tenant", "endpoint", "career_url",
            "collector_source_id", "enabled", "discovered_automatically",
        ):
            self.assertEqual(
                observation["source_after"][field],
                observation["source_before"][field],
                field,
            )
        self.assertEqual(observation["collector_after"]["health_status"], "HEALTHY")
        self.assertEqual(observation["collector_after"]["consecutive_failures"], 0)
        self.assertIsNone(observation["collector_after"]["last_error"])
        self.assertIsNone(observation["collector_after"]["last_failure_kind"])

        completed = self._operation(operation_id)
        self.assertEqual(completed["state"], "COMPLETED")
        self.assertEqual(completed["attempt_count"], 2)
        self.assertEqual(completed["retry_count"], 1)
        self.assertIsNone(completed["error"])
        self.assertEqual(len(self.case._operations()), 1)
        self.assertEqual(
            len(self.case._audits("COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 1,
        )
        self.assertEqual(len(self.case._audits("LEASE_RECOVERY")), 1)
        self.assertEqual(
            len([
                audit for audit in self.case._audits("COMPANY_SOURCE_DISCOVERED")
                if audit["payload"].get("discovery_operation_id") == operation_id
            ]), 1,
        )
        completed_progress = self._read_progress(operation_id, "fixture")
        self.assertEqual(completed_progress.status_code, 200, completed_progress.text)
        completed_body = completed_progress.json()
        self.assertEqual(completed_body["state"], "COMPLETED")
        self.assertEqual(completed_body["progress"], 100)
        self.assertEqual(completed_body["recovery_summary"], "NONE")
        self.assertIsNone(completed_body["error_category"])
        foreign_after = self._read_progress(operation_id, "foreign-profile-57")
        self.assertEqual(foreign_after.status_code, 404, foreign_after.text)

    def test_known_source_broken_recovery_refuses_foreign_profile_authority(self):
        from services.company_discovery.public_client import PublicFetchError
        from services.company_discovery.source_failure import (
            authorize_source_broken_rediscovery,
            validate_source_broken_dispatch,
        )

        operation = self._trigger_known_source_broken()
        self._save_foreign_profile()
        authorize_source_broken_rediscovery(self.case.store, operation)
        original = operation["params"]
        for field, value in (
            ("profile_id", "foreign-profile-57"),
            ("profile_version", "foreign-version-57"),
        ):
            with self.subTest(field=field):
                tampered = {**operation, "params": {**original, field: value}}
                with self.assertRaisesRegex(
                        PublicFetchError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                    authorize_source_broken_rediscovery(self.case.store, tampered)
                with self.assertRaisesRegex(
                        ValueError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                    with self.case.store.engine.connect() as connection:
                        validate_source_broken_dispatch(
                            connection, self.case.store, tampered,
                        )
        with self.case.store.engine.connect() as connection:
            self.assertTrue(validate_source_broken_dispatch(
                connection, self.case.store, self._operation(operation["id"]),
            ))


class ReviewedKnownSourceBrokenRecovery57Tests(unittest.TestCase):
    """Reviewed first-party source repair after the old source is re-enabled/superseded."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-reviewed-source-recovery-57-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'review-recovery.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(PROFILE)
        from services.discovery.search_profiles import save_search_profile
        from services.discovery.sources.collect import configure_source
        self.aggregator_source = configure_source(
            self.store, "default", provider="remotive",
        )
        self.env = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(self.root / "outputs"),
        }
        save_search_profile(self.store, {
            "id": "all-sources", "profile_id": "fixture",
            "name": "All employers", "enabled": True, "source_ids": [],
        })
        self.jobs = [{
            "id": 101, "title": "Python Engineer",
            "content": "<p>Python remote role</p>",
            "location": {"name": "Remote"},
            "absolute_url": "https://job-boards.greenhouse.io/reviewed/jobs/101",
        }]
        for target, message in (
            (socket.create_connection, "socket"),
            (socket.getaddrinfo, "DNS"),
        ):
            guard = patch.object(
                socket, target.__name__,
                side_effect=AssertionError(
                    f"reviewed source recovery test attempted {message}"
                ),
            )
            guard.start()
            self.addCleanup(guard.stop)

    def _collect(self):
        from services.company_discovery.requests import list_discovery_requests
        from services.discovery.sources.collect import collect_source
        payload = dict(RAW_REMOTIVE_PAYLOAD, jobs=[RAW_REMOTIVE_PAYLOAD["jobs"][0]])
        collect_source(
            self.store, self.aggregator_source, "fixture",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=payload)
            ),
        )
        request = list_discovery_requests(self.store)[0]
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"],
            )).mappings().one()
            self.company_id = row["company_id"]
            upsert(connection, m.routes, {
                "id": "reviewed-employer-original-route",
                "job_id": row["trigger_job_id"],
                "company_id": self.company_id,
                "provider": "greenhouse",
                "tenant": "reviewed",
                "requisition": "101",
                "url": "https://job-boards.greenhouse.io/reviewed/jobs/101",
            })
        return request

    def _page(self, _client, url, _deadline):
        request = httpx.Request("GET", url)
        pages = {
            "/robots.txt": "User-agent: *\nAllow: /",
            "/": '<a rel="careers" href="/careers">Careers</a>',
            "/careers": '<a href="https://job-boards.greenhouse.io/reviewed">Open jobs</a>',
        }
        return httpx.Response(
            200 if request.url.path in pages else 404,
            text=pages.get(request.url.path, ""),
            request=request,
        )

    def _board(self, adapter, suffix, params=None):
        return {"name": "Different provider display name"} if not suffix else {"jobs": self.jobs}

    def _enroll(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.requests import approve_discovery_request
        from services.discovery.sources.greenhouse import Greenhouse
        from tests.integration.verified_company_fixture import confirmed_company_name
        from workers.tasks import execute_operation
        request = self._collect()
        queued = approve_discovery_request(
            self.store, request["id"], "https://employer.example/",
            request["revision"], confirm_company_identity=True,
            confirmed_company_name=confirmed_company_name(self.store, request),
        )
        with patch.dict(os.environ, self.env), \
                patch.object(
                    PublicCompanyClient, "_request_once",
                    lambda client, url, deadline: self._page(client, url, deadline),
                ), \
                patch.object(
                    Greenhouse, "_get",
                    lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
                ):
            result = execute_operation(queued["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        with self.store.engine.connect() as connection:
            source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.tenant == "reviewed",
            )).mappings().one())
        self.request = request
        self.source = source
        self.collector_id = source["collector_source_id"]
        return request, source

    def _fail_normal_queued_run(self, code="SOURCE_HTTP_404"):
        from services.discovery.scheduler import schedule_due_sources
        from services.discovery.sources.errors import SourceError
        from workers.tasks import execute_operation
        from services.discovery.sources.greenhouse import Greenhouse
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.collector_id,
            ).values(last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None))
        scheduled = schedule_due_sources(self.store)["scheduled"]
        target = [row for row in scheduled if row["source_id"] == self.collector_id]
        self.assertEqual(len(target), 1, scheduled)
        with patch.dict(os.environ, self.env), patch.object(
                Greenhouse, "_get", side_effect=SourceError(code)):
            return execute_operation(target[0]["operation_id"])

    def _broken_operations(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.operations).where(
                m.operations.c.kind == "COMPANY_DISCOVER",
                m.operations.c.params["trigger_reason"].as_string() == "KNOWN_SOURCE_BROKEN",
            )).mappings()]

    def _operation(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())

    def _source_row(self, source_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source_id,
            )).mappings().one())

    def _collector(self):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == self.collector_id,
            )).mappings().one())

    def _audits(self, action):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.action == action,
            )).mappings()]

    def _table_counts(self):
        tables = (
            m.companies, m.company_sources, m.job_sources, m.postings, m.jobs,
            m.routes, m.company_domains, m.company_discovery_requests,
        )
        with self.store.engine.connect() as connection:
            return {
                table.name: connection.execute(
                    select(func.count()).select_from(table)
                ).scalar_one()
                for table in tables
            }

    def _read_progress(self, operation_id, profile_id="fixture"):
        reopened = Store(self.store.url)
        try:
            app = create_app(
                reopened, "http://127.0.0.1:1", self.root / "outputs",
                redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL",
            )
            client = TestClient(app)
            try:
                return client.get(
                    f"/profiles/{profile_id}/operations/{operation_id}/progress",
                )
            finally:
                client.close()
        finally:
            reopened.engine.dispose()

    def test_reviewed_source_failure_recovers_after_old_source_re_enabled(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.source_failure import (
            authorize_source_broken_rediscovery, validate_source_broken_dispatch,
        )
        from services.company_discovery.sources import set_company_source_enabled
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.tasks import execute_operation
        _request, source = self._enroll()
        self.assertIsNotNone(source["identity_authorization"])
        self.assertEqual(self.store.count("company_domains"), 0)
        before = self._table_counts()

        set_company_source_enabled(self.store, source["id"], enabled=False)
        set_company_source_enabled(self.store, source["id"], enabled=True)

        result = self._fail_normal_queued_run()
        self.assertNotEqual(result["status"], "COMPLETED")
        self.assertEqual(self._collector()["health_status"], "FAILED")
        operations = self._broken_operations()
        self.assertEqual(len(operations), 1, operations)
        operation = operations[0]
        params = operation["params"]
        self.assertEqual(operation["state"], "QUEUED")
        self.assertEqual(operation["entity_id"], self.company_id)
        self.assertEqual(params["trigger_reason"], "KNOWN_SOURCE_BROKEN")
        self.assertEqual(params["source_broken_id"], source["id"])
        self.assertEqual(params["source_broken_collector_id"], self.collector_id)
        self.assertEqual(params["source_broken_failure_kind"], "STRUCTURAL")
        self.assertEqual(params["candidate"]["ats_provider"], "greenhouse")
        self.assertEqual(params["candidate"]["ats_tenant"], "reviewed")
        self.assertEqual(params["candidate"]["company_website"], source["career_url"])
        self.assertEqual(params["resolution"], {
            "company_id": self.company_id,
            "confidence": 0.99,
            "evidence": ["USER_CONFIRMED_DOMAIN"],
        })
        self.assertEqual(len(self._audits(
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 1)
        authorization = authorize_source_broken_rediscovery(self.store, operation)
        self.assertEqual(authorization, {
            "authorization": "USER_CONFIRMED_DOMAIN",
            "company_id": source["company_id"],
            "source_authorization": {
                key: value for key, value in source["identity_authorization"].items()
                if key != "binding_sha256"
            },
        })
        with self.store.engine.connect() as connection:
            self.assertTrue(validate_source_broken_dispatch(
                connection, self.store, operation))

        # Replaying the same failure episode never rewrites or duplicates the trigger.
        self._fail_normal_queued_run()
        self.assertEqual([row["id"] for row in self._broken_operations()], [operation["id"]])
        self.assertEqual(len(self._audits(
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 1)

        employer_requests = []

        def page(client, url, deadline):
            employer_requests.append(str(url))
            return self._page(client, url, deadline)

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", page), \
                patch.object(
                    Greenhouse, "_get",
                    lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
                ):
            completed = execute_operation(operation["id"])
        self.assertEqual(completed["status"], "COMPLETED", completed)
        self.assertIsNone(completed.get("error_category"))
        self.assertTrue(employer_requests)
        self.assertTrue(all(
            url.startswith("https://employer.example/") for url in employer_requests
        ), employer_requests)
        self.assertEqual(self._table_counts(), before)
        public_origin_id = identity("public-company-origin", "https://employer.example")
        with self.store.engine.connect() as connection:
            saved_operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation["id"],
            )).mappings().one())
            self.assertEqual(saved_operation["state"], "COMPLETED")
            self.assertIsNone(saved_operation["error"])
            restored_source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source["id"],
            )).mappings().one())
            self.assertEqual(restored_source["identity_authorization"],
                             source["identity_authorization"])
            self.assertTrue(restored_source["enabled"])
            self.assertTrue(restored_source["discovered_automatically"])
            self.assertEqual(self._collector()["health_status"], "HEALTHY")
            self.assertTrue(self._collector()["enabled"])
            self.assertEqual(connection.execute(select(func.count()).select_from(
                m.companies,
            ).where(m.companies.c.id == public_origin_id)).scalar_one(), 0)
            detections = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_ATS_DETECTION_REVIEW",
            )).mappings()]
            self.assertEqual(
                {row["entity_id"] for row in detections}, {self.company_id},
            )
            self.assertEqual(connection.execute(select(func.count()).select_from(
                m.audit,
            ).where(m.audit.c.entity_id == public_origin_id)).scalar_one(), 0)
            receipts = [row for row in self._audits("COMPANY_SOURCE_DISCOVERED")
                        if row["payload"].get("discovery_operation_id") == operation["id"]]
            self.assertEqual(len(receipts), 1)
            recovered_receipt = receipts[0]["payload"]
            self.assertEqual(
                recovered_receipt["discovery_method"], "USER_CONFIRMED_ATS_BOARD",
            )
            self.assertFalse(recovered_receipt["independent_verification"])
            self.assertEqual(
                recovered_receipt["discovery_authorization"], "KNOWN_SOURCE_BROKEN",
            )

        forbidden = []

        def forbid_request(*args, **kwargs):
            forbidden.append("request")
            raise AssertionError("completed reviewed recovery replay must not fetch")

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", side_effect=forbid_request), \
                patch.object(Greenhouse, "_get", side_effect=forbid_request):
            replay = execute_operation(operation["id"])
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        self.assertEqual(forbidden, [])
        self.assertEqual(self._table_counts(), before)
        other = PROFILE.copy()
        other["id"] = "reviewed-other-profile"
        self.store.save_profile(other)
        owned = self._read_progress(operation["id"], "fixture")
        self.assertEqual(owned.status_code, 200, owned.text)
        self.assertEqual(owned.json()["state"], "COMPLETED")
        foreign = self._read_progress(operation["id"], "reviewed-other-profile")
        self.assertEqual(foreign.status_code, 404, foreign.text)

    def test_superseded_reviewed_confirmation_refuses_recovery_before_egress(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.source_failure import (
            SourceBrokenAuthorizationError,
            authorize_source_broken_rediscovery, validate_source_broken_dispatch,
        )
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.tasks import execute_operation
        request, _source = self._enroll()
        self._fail_normal_queued_run()
        operation = self._broken_operations()[0]
        # The old review confirmation request is renewed and superseded: its
        # revision advances, its prior operation link is cleared, and its
        # confirmation authorization no longer applies.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"],
            ).values(
                state="NEEDS_ORIGIN_REVIEW",
                revision=request["revision"] + 1,
                authorization=None,
                operation_id=None,
                domain_evidence=[],
            ))
        with self.assertRaisesRegex(
                SourceBrokenAuthorizationError, "DISCOVERY_AUTHORIZATION_CHANGED"):
            authorize_source_broken_rediscovery(self.store, operation)
        with self.store.engine.connect() as connection:
            with self.assertRaisesRegex(ValueError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                validate_source_broken_dispatch(connection, self.store, operation)
        before = self._table_counts()
        forbidden = []

        def forbid(*args, **kwargs):
            forbidden.append("egress")
            raise AssertionError("superseded reviewed recovery attempted egress")

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", side_effect=forbid), \
                patch.object(Greenhouse, "_get", side_effect=forbid):
            result = execute_operation(operation["id"])
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(forbidden, [])
        self.assertEqual(self._table_counts(), before)

    def test_reviewed_source_binding_change_recovery_is_new_and_replay_idempotent(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.requests import source_binding_digest
        from services.company_discovery.source_failure import (
            SourceBrokenAuthorizationError,
            authorize_source_broken_rediscovery,
            queue_broken_source_rediscovery,
        )
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.tasks import execute_operation
        _request, source = self._enroll()
        self.assertEqual(self.store.count("company_domains"), 0)
        # First failure intake queues one operation bound to the original source.
        self._fail_normal_queued_run()
        first = self._broken_operations()[0]
        first_id = first["id"]
        first_fingerprint = first["params"]["source_broken_fingerprint"]
        # Replaying the reviewed-domain failure intake is idempotent while the
        # binding is unchanged.
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        self.assertEqual([row["id"] for row in self._broken_operations()], [first_id])

        # The authorized reviewed source's binding changes before the next safe
        # queue request. The reviewed confirmation is re-bound to the new source
        # fields (same company/identity authorization request and proof).
        new_career_url = "https://employer.example/careers-next"
        with self.store.engine.begin() as connection:
            row = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source["id"],
            )).mappings().one())
            reference = dict(row["identity_authorization"])
            reference["binding_sha256"] = source_binding_digest(
                {**row, "career_url": new_career_url})
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == source["id"],
            ).values(
                career_url=new_career_url,
                identity_authorization=reference,
            ))
        with self.store.engine.connect() as connection:
            rebound = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source["id"],
            )).mappings().one())
        self.assertNotEqual(rebound["career_url"], source["career_url"])
        with self.assertRaisesRegex(
                SourceBrokenAuthorizationError, "DISCOVERY_AUTHORIZATION_CHANGED"):
            authorize_source_broken_rediscovery(self.store, first)

        # The stale first operation is refused before any egress.
        forbidden = []

        def forbid(*args, **kwargs):
            forbidden.append("egress")
            raise AssertionError("stale binding recovery attempted egress")

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", side_effect=forbid), \
                patch.object(Greenhouse, "_get", side_effect=forbid):
            stale_result = execute_operation(first_id)
        self.assertEqual(stale_result["status"], "BLOCKED", stale_result)
        self.assertEqual(stale_result["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(forbidden, [])
        self.assertEqual(self._broken_operations()[0]["state"], "BLOCKED")

        # The next safe queue request binds a distinct operation to the new
        # reviewed binding, and replay of that queue request is idempotent.
        second_id = queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        )
        self.assertIsNotNone(second_id)
        self.assertNotEqual(second_id, first_id)
        operations = self._broken_operations()
        self.assertEqual(len(operations), 2, operations)
        second = next(row for row in operations if row["id"] == second_id)
        self.assertEqual(second["state"], "QUEUED")
        self.assertEqual(second["params"]["candidate"]["company_website"], new_career_url)
        self.assertNotEqual(
            second["params"]["source_broken_fingerprint"], first_fingerprint,
        )
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        self.assertEqual(len(self._broken_operations()), 2)
        self.assertEqual(len(self._audits(
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 2)
        authorization = authorize_source_broken_rediscovery(self.store, second)
        self.assertEqual(authorization["authorization"], "USER_CONFIRMED_DOMAIN")
        self.assertEqual(authorization["company_id"], source["company_id"])
        self.assertEqual(
            authorization["source_authorization"],
            {key: value for key, value in rebound["identity_authorization"].items()
             if key != "binding_sha256"},
        )

        # Execute the new safe operation through the worker with local fixtures.
        def page(client, url, deadline):
            if url.endswith("/careers-next"):
                return httpx.Response(
                    200,
                    text='<a href="https://job-boards.greenhouse.io/reviewed">Open jobs</a>',
                    request=httpx.Request("GET", url),
                )
            return self._page(client, url, deadline)

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", page), \
                patch.object(
                    Greenhouse, "_get",
                    lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
                ):
            completed = execute_operation(second_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        with self.store.engine.connect() as connection:
            restored = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source["id"],
            )).mappings().one())
        self.assertEqual(restored["id"], source["id"])
        self.assertEqual(restored["career_url"], new_career_url)
        self.assertEqual(restored["identity_authorization"],
                         rebound["identity_authorization"])
        self.assertEqual(self._collector()["health_status"], "HEALTHY")
        self.assertEqual(len([
            row for row in self._audits("COMPANY_SOURCE_DISCOVERED")
            if row["payload"].get("discovery_operation_id") == second_id
        ]), 1)
        other = PROFILE.copy()
        other["id"] = "binding-other-profile"
        self.store.save_profile(other)
        owned = self._read_progress(second_id, "fixture")
        self.assertEqual(owned.status_code, 200, owned.text)
        self.assertEqual(owned.json()["state"], "COMPLETED")
        foreign = self._read_progress(second_id, "binding-other-profile")
        self.assertEqual(foreign.status_code, 404, foreign.text)

    def _rebind_reviewed_source(self, source_id, career_url):
        from services.company_discovery.requests import source_binding_digest
        with self.store.engine.begin() as connection:
            row = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source_id,
            )).mappings().one())
            reference = dict(row["identity_authorization"])
            reference["binding_sha256"] = source_binding_digest(
                {**row, "career_url": career_url})
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == source_id,
            ).values(
                career_url=career_url,
                identity_authorization=reference,
            ))
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source_id,
            )).mappings().one())

    def test_both_legacy_and_binding_aware_identities_do_not_inherit_stale_selection(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.source_failure import (
            _authority_id, _task_key,
            authorize_source_broken_rediscovery,
            queue_broken_source_rediscovery,
        )
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.tasks import execute_operation
        _request, source = self._enroll()
        self._fail_normal_queued_run()
        first = self._broken_operations()[0]
        first_id = first["id"]
        profile_version = self.store.profile("fixture")["version"]
        legacy_id = identity("operation-task", "COMPANY_DISCOVER", _task_key(
            source["id"], "fixture", profile_version, source["last_success"],
        ))
        with self.store.engine.begin() as connection:
            queued_audit = dict(connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED",
                m.audit.c.payload["operation_id"].as_string() == first_id,
            )).mappings().one())
            connection.execute(update(m.operations).where(
                m.operations.c.id == first_id,
            ).values(id=legacy_id, state="CANCELLED", cancel_requested=True))
            connection.execute(update(m.audit).where(
                m.audit.c.id == queued_audit["id"],
            ).values(
                id=_authority_id(legacy_id),
                payload={**queued_audit["payload"], "operation_id": legacy_id},
            ))
        # A lone legacy operation still provides same-binding idempotency.
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))

        # The binding changes and is reauthorized; a current binding-aware
        # operation is queued for the new binding.
        changed_career_url = "https://employer.example/careers-next"
        self._rebind_reviewed_source(source["id"], changed_career_url)
        changed_id = queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        )
        self.assertIsNotNone(changed_id)
        self.assertNotEqual(changed_id, legacy_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == changed_id,
            ).values(state="CANCELLED", cancel_requested=True))
        self.assertEqual(len(self._broken_operations()), 2)

        # Reauthorizing the changed binding back to the first binding must not
        # inherit the stale legacy selection now that a binding-aware identity
        # exists for this failure episode.
        rebound = self._rebind_reviewed_source(source["id"], source["career_url"])
        current_id = queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        )
        self.assertIsNotNone(current_id)
        self.assertNotEqual(current_id, legacy_id)
        self.assertNotEqual(current_id, changed_id)
        current = next(row for row in self._broken_operations()
                       if row["id"] == current_id)
        self.assertEqual(current["state"], "QUEUED")
        self.assertEqual(
            current["params"]["candidate"]["company_website"], source["career_url"],
        )
        self.assertEqual(len(self._broken_operations()), 3)
        self.assertEqual(len(self._audits(
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 3)
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        authorization = authorize_source_broken_rediscovery(self.store, current)
        self.assertEqual(authorization["authorization"], "USER_CONFIRMED_DOMAIN")
        self.assertEqual(
            authorization["source_authorization"],
            {key: value for key, value in rebound["identity_authorization"].items()
             if key != "binding_sha256"},
        )

        with patch.dict(os.environ, self.env), \
                patch.object(
                    PublicCompanyClient, "_request_once",
                    lambda client, url, deadline: self._page(client, url, deadline),
                ), \
                patch.object(
                    Greenhouse, "_get",
                    lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
                ):
            completed = execute_operation(current_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        with self.store.engine.connect() as connection:
            restored = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source["id"],
            )).mappings().one())
        self.assertEqual(restored["id"], source["id"])
        self.assertEqual(restored["career_url"], source["career_url"])
        self.assertEqual(restored["identity_authorization"],
                         rebound["identity_authorization"])
        self.assertEqual(self._collector()["health_status"], "HEALTHY")
        other = PROFILE.copy()
        other["id"] = "legacy-other-profile"
        self.store.save_profile(other)
        owned = self._read_progress(current_id, "fixture")
        self.assertEqual(owned.status_code, 200, owned.text)
        self.assertEqual(owned.json()["state"], "COMPLETED")
        foreign = self._read_progress(current_id, "legacy-other-profile")
        self.assertEqual(foreign.status_code, 404, foreign.text)

    def _revoke_reviewed_confirmation(self, request_id):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id,
            ).values(authorization=None, domain_evidence=[]))

    def _restore_reviewed_confirmation_with_new_receipt(self, request_id, source_id):
        from services.company_discovery.requests import (
            _confirmation_record, _source_authorization,
            _source_snapshot_digest, source_binding_digest,
        )
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id,
            )).mappings().one())
            confirmed_name = (request["domain_evidence"][0].get("confirmed_company_name")
                              if request["domain_evidence"] else None)
            if confirmed_name is None:
                confirmed_name = connection.execute(select(m.companies.c.name).where(
                    m.companies.c.id == request["company_id"],
                )).scalar_one()
            review_revision = request["revision"]
            record = _confirmation_record(
                dict(request, revision=review_revision),
                request["selected_website"], confirmed_name,
            )
            new_operation_id = identity(
                "reviewed-source-reapproval", request_id, review_revision,
            )
            company_name = connection.execute(select(m.companies.c.name).where(
                m.companies.c.id == request["company_id"],
            )).scalar_one()
            payload = {
                "operation_id": new_operation_id,
                "authorization": "USER_CONFIRMED_DOMAIN",
                "website": request["selected_website"],
                "domain_evidence": [record],
                "reviewed_revision": review_revision,
                "source_snapshot_sha256": _source_snapshot_digest(request),
            }
            updated_request = {
                **request,
                "revision": review_revision + 1,
                "authorization": "USER_CONFIRMED_DOMAIN",
                "operation_id": new_operation_id,
                "domain_evidence": [record],
                "state": "QUEUED",
            }
            connection.execute(m.operations.insert().values(
                id=new_operation_id,
                kind="COMPANY_DISCOVER",
                entity_id=request["company_id"],
                params={
                    "candidate": {
                        "company_name": company_name,
                        "company_website": request["selected_website"],
                    },
                    "fetch_mode": "PUBLIC_HTTPS",
                    "trigger_reason": "USER_CONFIRMED_DOMAIN",
                    "discovery_request_id": request["id"],
                    "discovery_request_revision": review_revision + 1,
                },
                state="COMPLETED",
                error=None,
                attempt_count=1,
                progress=100,
                current_step="COMPLETED",
                updated_at=datetime.now(timezone.utc).isoformat(),
                completed_at=datetime.now(timezone.utc).isoformat(),
            ))
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id,
            ).values(
                revision=review_revision + 1,
                authorization="USER_CONFIRMED_DOMAIN",
                operation_id=new_operation_id,
                domain_evidence=[record],
                state="QUEUED",
            ))
            connection.execute(m.audit.insert().values(
                id=identity("reviewed-source-reapproval-audit",
                            request_id, review_revision),
                entity_id=request_id,
                action="COMPANY_DISCOVERY_REQUEST_AUTHORIZED",
                payload=payload,
                timestamp=datetime.now(timezone.utc).isoformat(),
            ))
            source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source_id,
            )).mappings().one())
            reference = dict(
                _source_authorization(updated_request),
                binding_sha256=source_binding_digest(source),
            )
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == source_id,
            ).values(identity_authorization=reference))
        return reference

    def _terminal_replay_forbidden(self, operation_id):
        forbidden = []

        def forbid(*args, **kwargs):
            forbidden.append("egress")
            raise AssertionError("terminal failure replay attempted egress")

        from services.company_discovery.public_client import PublicCompanyClient
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.tasks import execute_operation
        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", side_effect=forbid), \
                patch.object(Greenhouse, "_get", side_effect=forbid):
            result = execute_operation(operation_id)
        self.assertIn(
            result["status"], ("ALREADY_CLAIMED_OR_CAPACITY", "BLOCKED"),
            result,
        )
        self.assertEqual(forbidden, [])

    def test_revoked_then_new_receipt_advances_before_terminal_failure_replay(self):
        from services.company_discovery.requests import source_binding_digest
        from services.company_discovery.source_failure import (
            authorize_source_broken_rediscovery,
            queue_broken_source_rediscovery,
        )
        from services.company_discovery.public_client import PublicCompanyClient
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.tasks import execute_operation
        request, source = self._enroll()
        self._fail_normal_queued_run()
        first = self._broken_operations()[0]
        first_id = first["id"]
        first_fingerprint = first["params"]["source_broken_fingerprint"]
        first_receipt = dict(source["identity_authorization"])
        self.assertEqual(source_binding_digest(source), first_receipt["binding_sha256"])

        self._revoke_reviewed_confirmation(request["id"])
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        self.assertEqual(len(self._broken_operations()), 1)
        self.assertEqual(len(self._audits(
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 1)

        with patch.dict(os.environ, self.env):
            terminal = execute_operation(first_id)
        self.assertEqual(terminal["status"], "BLOCKED", terminal)
        self.assertEqual(terminal["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(self._broken_operations()[0]["state"], "BLOCKED")
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        self.assertEqual(len(self._broken_operations()), 1)
        self.assertEqual(len(self._audits(
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 1)

        new_reference = self._restore_reviewed_confirmation_with_new_receipt(
            request["id"], source["id"],
        )
        self.assertNotEqual(new_reference["proof_sha256"],
                            first_receipt["proof_sha256"])
        self.assertNotEqual(new_reference["operation_id"],
                            first_receipt["operation_id"])
        # The prior terminal failure replay stays inert before recovery advances.
        self._terminal_replay_forbidden(first_id)
        self.assertEqual(len(self._broken_operations()), 1)

        second_id = queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        )
        self.assertIsNotNone(second_id)
        self.assertNotEqual(second_id, first_id)
        operations = self._broken_operations()
        self.assertEqual(len(operations), 2)
        second = next(row for row in operations if row["id"] == second_id)
        self.assertEqual(second["state"], "QUEUED")
        self.assertEqual(
            second["params"]["source_broken_fingerprint"], first_fingerprint,
        )
        authorization = authorize_source_broken_rediscovery(self.store, second)
        self.assertEqual(authorization["authorization"], "USER_CONFIRMED_DOMAIN")
        self.assertEqual(
            authorization["source_authorization"],
            {key: value for key, value in new_reference.items()
             if key != "binding_sha256"},
        )
        # Same-restored-receipt replay is idempotent even after cancellation.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == second_id,
            ).values(state="CANCELLED", cancel_requested=True))
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        self.assertEqual(len(self._broken_operations()), 2)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == second_id,
            ).values(state="QUEUED", cancel_requested=False, error=None))

        with patch.dict(os.environ, self.env), \
                patch.object(
                    PublicCompanyClient, "_request_once",
                    lambda client, url, deadline: self._page(client, url, deadline),
                ), \
                patch.object(
                    Greenhouse, "_get",
                    lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
                ):
            completed = execute_operation(second_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        with self.store.engine.connect() as connection:
            restored = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source["id"],
            )).mappings().one())
        self.assertEqual(restored["identity_authorization"], new_reference)
        self.assertEqual(self._collector()["health_status"], "HEALTHY")
        other = PROFILE.copy()
        other["id"] = "restored-other-profile"
        self.store.save_profile(other)
        owned = self._read_progress(second_id, "fixture")
        self.assertEqual(owned.status_code, 200, owned.text)
        self.assertEqual(owned.json()["state"], "COMPLETED")
        foreign = self._read_progress(second_id, "restored-other-profile")
        self.assertEqual(foreign.status_code, 404, foreign.text)

    def test_pre_receipt_terminal_failure_cannot_shadow_restored_approval(self):
        from services.company_discovery.source_failure import (
            _authority_id, _task_key,
            authorize_source_broken_rediscovery,
            queue_broken_source_rediscovery,
        )
        from workers.tasks import execute_operation
        request, source = self._enroll()
        self._fail_normal_queued_run()
        first = self._broken_operations()[0]
        first_id = first["id"]
        profile_version = self.store.profile("fixture")["version"]
        fingerprint = first["params"]["source_broken_fingerprint"]
        legacy_fingerprint_id = identity(
            "operation-task", "COMPANY_DISCOVER", _task_key(
                source["id"], "fixture", profile_version, source["last_success"],
                fingerprint,
            ),
        )
        with self.store.engine.begin() as connection:
            queued_audit = dict(connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED",
                m.audit.c.payload["operation_id"].as_string() == first_id,
            )).mappings().one())
            legacy_payload = {key: value for key, value in queued_audit["payload"].items()
                              if key != "authorization_receipt"}
            legacy_payload["operation_id"] = legacy_fingerprint_id
            connection.execute(update(m.operations).where(
                m.operations.c.id == first_id,
            ).values(id=legacy_fingerprint_id))
            connection.execute(update(m.audit).where(
                m.audit.c.id == queued_audit["id"],
            ).values(
                id=_authority_id(legacy_fingerprint_id),
                payload=legacy_payload,
            ))
        # Valid legacy same-binding replay remains idempotent under the same receipt.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == legacy_fingerprint_id,
            ).values(state="CANCELLED", cancel_requested=True))
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == legacy_fingerprint_id,
            ).values(state="QUEUED", cancel_requested=False, error=None))

        self._revoke_reviewed_confirmation(request["id"])
        with patch.dict(os.environ, self.env):
            terminal = execute_operation(legacy_fingerprint_id)
        self.assertEqual(terminal["status"], "BLOCKED", terminal)
        self.assertEqual(terminal["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        new_reference = self._restore_reviewed_confirmation_with_new_receipt(
            request["id"], source["id"],
        )
        self._terminal_replay_forbidden(legacy_fingerprint_id)
        current_id = queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        )
        self.assertIsNotNone(current_id)
        self.assertNotEqual(current_id, legacy_fingerprint_id)
        current = next(row for row in self._broken_operations()
                       if row["id"] == current_id)
        self.assertEqual(current["state"], "QUEUED")
        authorization = authorize_source_broken_rediscovery(self.store, current)
        self.assertEqual(authorization["authorization"], "USER_CONFIRMED_DOMAIN")
        self.assertEqual(
            authorization["source_authorization"],
            {key: value for key, value in new_reference.items()
             if key != "binding_sha256"},
        )
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        self.assertEqual(len(self._broken_operations()), 2)
        self.assertEqual(len(self._audits(
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 2)

    def test_binding_change_before_resumed_attempt_protects_source_and_owner_state(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.source_failure import (
            authorize_source_broken_rediscovery,
            queue_broken_source_rediscovery,
        )
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.operations import claim, recover_expired
        from workers.tasks import execute_operation
        _request, source = self._enroll()
        self._fail_normal_queued_run()
        first = self._broken_operations()[0]
        first_id = first["id"]
        first_fingerprint = first["params"]["source_broken_fingerprint"]

        claimed = claim(self.store, first_id)
        self.assertEqual((claimed["state"], claimed["attempt_count"]), ("RUNNING", 1))
        self.assertIsNotNone(claimed["lease_expires_at"])

        changed_career_url = "https://employer.example/careers-next"
        rebound = self._rebind_reviewed_source(source["id"], changed_career_url)
        self.assertEqual(rebound["career_url"], changed_career_url)
        self.assertNotEqual(
            rebound["identity_authorization"]["binding_sha256"],
            source["identity_authorization"]["binding_sha256"],
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == first_id,
                m.operations.c.state == "RUNNING",
            ).values(lease_expires_at=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()))
        self.assertEqual(recover_expired(self.store), 1)
        recovered = self._operation(first_id)
        self.assertEqual((recovered["state"], recovered["error"]), ("QUEUED", "LEASE_EXPIRED"))
        self.assertEqual((recovered["attempt_count"], recovered["retry_count"]), (1, 1))
        self.assertEqual(recovered["recovery_metadata"], {"action": "RESUME"})

        with self.store.engine.connect() as connection:
            source_before = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source["id"],
            )).mappings().one())
        collector_before = self._collector()
        tables_before = self._table_counts()
        forbidden = []

        def forbid(*args, **kwargs):
            forbidden.append("egress")
            raise AssertionError("stale resumed attempt attempted egress")

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", side_effect=forbid), \
                patch.object(Greenhouse, "_get", side_effect=forbid):
            stale = execute_operation(first_id)
        self.assertEqual(stale["status"], "BLOCKED", stale)
        self.assertEqual(stale["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(forbidden, [])
        blocked = self._operation(first_id)
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertEqual(blocked["error"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(blocked["attempt_count"], 2)
        self.assertEqual(blocked["retry_count"], 1)
        self.assertEqual(blocked["recovery_metadata"]["action"], "MANUAL_REVIEW")
        self.assertIsNotNone(blocked["completed_at"])
        with self.store.engine.connect() as connection:
            source_after = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source["id"],
            )).mappings().one())
        self.assertEqual(source_after, source_before)
        self.assertEqual(self._collector(), collector_before)
        self.assertEqual(self._table_counts(), tables_before)
        self.assertEqual([
            row for row in self._audits("COMPANY_SOURCE_DISCOVERED")
            if row["payload"].get("discovery_operation_id") == first_id
        ], [])

        other = PROFILE.copy()
        other["id"] = "resumed-other-profile"
        self.store.save_profile(other)
        owned = self._read_progress(first_id, "fixture")
        self.assertEqual(owned.status_code, 200, owned.text)
        progress = owned.json()
        self.assertEqual(progress["state"], "BLOCKED")
        self.assertEqual(progress["retry_count"], 1)
        self.assertEqual(progress["recovery_summary"], "MANUAL_REVIEW")
        self.assertIsNotNone(progress["completed_at"])
        self.assertIsNone(progress["error_category"])
        for private_field in ("params", "error", "recovery_metadata"):
            self.assertNotIn(private_field, progress)
        foreign = self._read_progress(first_id, "resumed-other-profile")
        self.assertEqual(foreign.status_code, 404, foreign.text)
        self._terminal_replay_forbidden(first_id)
        self.assertEqual(self._table_counts(), tables_before)

        second_id = queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        )
        self.assertIsNotNone(second_id)
        self.assertNotEqual(second_id, first_id)
        second = next(row for row in self._broken_operations()
                      if row["id"] == second_id)
        self.assertEqual(second["state"], "QUEUED")
        self.assertNotEqual(
            second["params"]["source_broken_fingerprint"], first_fingerprint,
        )
        self.assertEqual(
            second["params"]["candidate"]["company_website"], changed_career_url,
        )
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        authorization = authorize_source_broken_rediscovery(self.store, second)
        self.assertEqual(authorization["authorization"], "USER_CONFIRMED_DOMAIN")
        self.assertEqual(
            authorization["source_authorization"],
            {key: value for key, value in rebound["identity_authorization"].items()
             if key != "binding_sha256"},
        )

        def page(client, url, deadline):
            if url.endswith("/careers-next"):
                return httpx.Response(
                    200,
                    text='<a href="https://job-boards.greenhouse.io/reviewed">Open jobs</a>',
                    request=httpx.Request("GET", url),
                )
            return self._page(client, url, deadline)

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", page), \
                patch.object(
                    Greenhouse, "_get",
                    lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
                ):
            completed = execute_operation(second_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        with self.store.engine.connect() as connection:
            restored = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source["id"],
            )).mappings().one())
        self.assertEqual(restored["career_url"], changed_career_url)
        self.assertEqual(restored["identity_authorization"],
                         rebound["identity_authorization"])
        self.assertEqual(self._collector()["health_status"], "HEALTHY")
        owned_second = self._read_progress(second_id, "fixture")
        self.assertEqual(owned_second.status_code, 200, owned_second.text)
        self.assertEqual(owned_second.json()["state"], "COMPLETED")
        foreign_second = self._read_progress(second_id, "resumed-other-profile")
        self.assertEqual(foreign_second.status_code, 404, foreign_second.text)

    def test_new_bound_source_after_failure_intake_blocks_stale_retry_before_egress(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.requests import source_binding_digest
        from services.company_discovery.source_failure import (
            SourceBrokenAuthorizationError,
            authorize_source_broken_rediscovery,
            queue_broken_source_rediscovery,
        )
        from services.company_discovery.sources import upsert_company_job_source
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.tasks import execute_operation
        _request, source = self._enroll()
        self._fail_normal_queued_run()
        first = self._broken_operations()[0]
        first_id = first["id"]
        changed_career_url = "https://employer.example/careers-next"
        new_source = upsert_company_job_source(
            self.store,
            company_id=source["company_id"],
            provider=source["provider"],
            tenant_identifier=source["tenant"],
            career_url=changed_career_url,
            public_api_url=source["endpoint"],
            collection_strategy="API",
            confidence=0.99,
            enabled=True,
            discovered_automatically=True,
        )
        with self.store.engine.begin() as connection:
            row = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == new_source["id"],
            )).mappings().one())
            reference = dict(source["identity_authorization"])
            reference["binding_sha256"] = source_binding_digest(row)
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == new_source["id"],
            ).values(
                collector_source_id=self.collector_id,
                identity_authorization=reference,
            ))
        with self.store.engine.connect() as connection:
            sources_before = [dict(row) for row in connection.execute(
                select(m.company_sources).order_by(m.company_sources.c.id),
            ).mappings()]
            collector_before = dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == self.collector_id,
            )).mappings().one())
        tables_before = self._table_counts()
        with self.assertRaisesRegex(
                SourceBrokenAuthorizationError, "DISCOVERY_AUTHORIZATION_CHANGED"):
            authorize_source_broken_rediscovery(self.store, first)
        forbidden = []

        def forbid(*args, **kwargs):
            forbidden.append("egress")
            raise AssertionError("stale bound-source attempt attempted egress")

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", side_effect=forbid), \
                patch.object(Greenhouse, "_get", side_effect=forbid):
            result = execute_operation(first_id)
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(forbidden, [])
        blocked = self._operation(first_id)
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertEqual(blocked["error"], "DISCOVERY_AUTHORIZATION_CHANGED")
        with self.store.engine.connect() as connection:
            sources_after = [dict(row) for row in connection.execute(
                select(m.company_sources).order_by(m.company_sources.c.id),
            ).mappings()]
            collector_after = dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == self.collector_id,
            )).mappings().one())
        self.assertEqual(sources_after, sources_before)
        self.assertEqual(collector_after, collector_before)
        self.assertEqual(self._table_counts(), tables_before)
        self._terminal_replay_forbidden(first_id)
        self.assertEqual(self._table_counts(), tables_before)
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        self.assertEqual(len(self._broken_operations()), 1)
        self.assertEqual(len(self._audits(
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 1)

    def test_terminal_replay_then_fresh_receipt_creates_one_current_recovery(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.requests import source_binding_digest
        from services.company_discovery.source_failure import (
            authorize_source_broken_rediscovery,
            queue_broken_source_rediscovery,
        )
        from services.company_discovery.sources import upsert_company_job_source
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.operations import claim, recover_expired
        from workers.tasks import execute_operation
        request, source = self._enroll()
        self._fail_normal_queued_run()
        first = self._broken_operations()[0]
        first_id = first["id"]
        first_fingerprint = first["params"]["source_broken_fingerprint"]
        source_reference = dict(source["identity_authorization"])

        # The reviewed source loses the single valid binding to a second source
        # bound to the same collector.
        second_source = upsert_company_job_source(
            self.store,
            company_id=source["company_id"],
            provider=source["provider"],
            tenant_identifier=source["tenant"],
            career_url="https://employer.example/careers-other",
            public_api_url=source["endpoint"],
            collection_strategy="API",
            confidence=0.99,
            enabled=True,
            discovered_automatically=True,
        )
        with self.store.engine.begin() as connection:
            row = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == second_source["id"],
            )).mappings().one())
            reference = dict(source_reference)
            reference["binding_sha256"] = source_binding_digest(row)
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == second_source["id"],
            ).values(
                collector_source_id=self.collector_id,
                identity_authorization=reference,
            ))
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        with patch.dict(os.environ, self.env), patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("stale authority attempted egress"),
        ), patch.object(
            Greenhouse, "_get",
            side_effect=AssertionError("stale authority contacted provider"),
        ):
            terminal = execute_operation(first_id)
        self.assertEqual(terminal["status"], "BLOCKED", terminal)
        self.assertEqual(terminal["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(self._broken_operations()[0]["state"], "BLOCKED")

        # The second source is disabled so the reviewed source regains the
        # single valid binding under its prior receipt.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == second_source["id"],
            ).values(collector_source_id=None, enabled=False))
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        self.assertEqual(len(self._broken_operations()), 1)

        # A fresh approved receipt for the same reviewed authority is issued
        # after the terminal failure, before its ordinary replay.
        with self.store.engine.begin() as connection:
            original = dict(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == request["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_AUTHORIZED",
            ).order_by(m.audit.c.timestamp.desc()).limit(1)).mappings().one())
            payload = dict(original["payload"])
            connection.execute(m.audit.insert().values(
                id=identity("fresh-approved-receipt", request["id"]),
                entity_id=request["id"],
                action="COMPANY_DISCOVERY_REQUEST_AUTHORIZED",
                payload=payload,
                timestamp=(datetime.now(timezone.utc) + timedelta(milliseconds=5)).isoformat(),
            ))
        self.assertEqual(
            self._source_row(source["id"])["identity_authorization"], source_reference,
        )
        self._terminal_replay_forbidden(first_id)
        second_id = queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        )
        self.assertIsNotNone(second_id)
        self.assertNotEqual(second_id, first_id)
        operations = self._broken_operations()
        self.assertEqual(len(operations), 2, operations)
        second = next(row for row in operations if row["id"] == second_id)
        self.assertEqual(second["state"], "QUEUED")
        self.assertEqual(
            second["params"]["source_broken_fingerprint"], first_fingerprint,
        )
        self.assertEqual(len(self._audits(
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 2)
        # Later retries use the same operation identity.
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        self.assertEqual(
            sorted(row["id"] for row in self._broken_operations()),
            sorted([first_id, second_id]),
        )
        authorization = authorize_source_broken_rediscovery(self.store, second)
        self.assertEqual(authorization["authorization"], "USER_CONFIRMED_DOMAIN")
        self.assertEqual(
            authorization["source_authorization"],
            {key: value for key, value in source_reference.items()
             if key != "binding_sha256"},
        )

        claimed = claim(self.store, second_id)
        self.assertEqual((claimed["state"], claimed["attempt_count"]), ("RUNNING", 1))
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == second_id,
                m.operations.c.state == "RUNNING",
            ).values(lease_expires_at=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()))
        self.assertEqual(recover_expired(self.store), 1)
        with patch.dict(os.environ, self.env), \
                patch.object(
                    PublicCompanyClient, "_request_once",
                    lambda client, url, deadline: self._page(client, url, deadline),
                ), \
                patch.object(
                    Greenhouse, "_get",
                    lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
                ):
            completed = execute_operation(second_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        operations = self._broken_operations()
        self.assertEqual(
            sorted((row["id"], row["state"]) for row in operations),
            sorted([(first_id, "BLOCKED"), (second_id, "COMPLETED")]),
        )
        restored_source = self._source_row(source["id"])
        self.assertEqual(restored_source["identity_authorization"], source_reference)
        self.assertEqual(self._collector()["health_status"], "HEALTHY")
        other = PROFILE.copy()
        other["id"] = "fresh-receipt-other-profile"
        self.store.save_profile(other)
        owned = self._read_progress(second_id, "fixture")
        self.assertEqual(owned.status_code, 200, owned.text)
        self.assertEqual(owned.json()["state"], "COMPLETED")
        foreign = self._read_progress(second_id, "fresh-receipt-other-profile")
        self.assertEqual(foreign.status_code, 404, foreign.text)
        stale_owned = self._read_progress(first_id, "fixture")
        self.assertEqual(stale_owned.status_code, 200, stale_owned.text)
        self.assertEqual(stale_owned.json()["state"], "BLOCKED")
        stale_foreign = self._read_progress(first_id, "fresh-receipt-other-profile")
        self.assertEqual(stale_foreign.status_code, 404, stale_foreign.text)
        self._terminal_replay_forbidden(second_id)

    def test_authority_change_between_retries_blocks_old_and_separates_new_after_reopen(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.source_failure import (
            SourceBrokenAuthorizationError,
            authorize_source_broken_rediscovery,
            queue_broken_source_rediscovery,
        )
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.operations import claim, recover_expired
        from workers.tasks import execute_operation
        request, source = self._enroll()
        self._fail_normal_queued_run()
        first = self._broken_operations()[0]
        first_id = first["id"]
        first_fingerprint = first["params"]["source_broken_fingerprint"]

        claimed = claim(self.store, first_id)
        self.assertEqual((claimed["state"], claimed["attempt_count"]), ("RUNNING", 1))
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == first_id,
                m.operations.c.state == "RUNNING",
            ).values(lease_expires_at=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()))
        self.assertEqual(recover_expired(self.store), 1)
        retry_pending = self._operation(first_id)
        self.assertEqual(
            (retry_pending["state"], retry_pending["error"],
             retry_pending["attempt_count"], retry_pending["retry_count"]),
            ("QUEUED", "LEASE_EXPIRED", 1, 1),
        )

        # A fresh approval receipt becomes current while the single reviewed
        # binding moves to a new approved careers URL between retries.
        new_reference = self._restore_reviewed_confirmation_with_new_receipt(
            request["id"], source["id"],
        )
        rebound = self._rebind_reviewed_source(
            source["id"], "https://employer.example/careers-next",
        )
        self.assertNotEqual(
            new_reference["operation_id"],
            source["identity_authorization"]["operation_id"],
        )
        self.assertNotEqual(rebound["career_url"], source["career_url"])
        collector_before = self._collector()
        tables_before = self._table_counts()
        with self.assertRaisesRegex(
                SourceBrokenAuthorizationError, "DISCOVERY_AUTHORIZATION_CHANGED"):
            authorize_source_broken_rediscovery(
                self.store, self._operation(first_id),
            )

        forbidden = []

        def forbid(*args, **kwargs):
            forbidden.append("egress")
            raise AssertionError("stale generation attempted egress")

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", side_effect=forbid), \
                patch.object(Greenhouse, "_get", side_effect=forbid):
            stale = execute_operation(first_id)
        self.assertEqual(stale["status"], "BLOCKED", stale)
        self.assertEqual(stale["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(forbidden, [])
        blocked = self._operation(first_id)
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertEqual(blocked["error"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(blocked["attempt_count"], 2)
        self.assertEqual(blocked["retry_count"], 1)
        self.assertEqual(blocked["recovery_metadata"]["action"], "MANUAL_REVIEW")
        self.assertEqual(self._collector(), collector_before)
        self.assertEqual(self._table_counts(), tables_before)
        with self.assertRaisesRegex(
                SourceBrokenAuthorizationError, "DISCOVERY_AUTHORIZATION_CHANGED"):
            authorize_source_broken_rediscovery(self.store, blocked)

        second_id = queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        )
        self.assertIsNotNone(second_id)
        self.assertNotEqual(second_id, first_id)
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        operations = self._broken_operations()
        self.assertEqual(
            sorted((row["id"], row["state"]) for row in operations),
            sorted([(first_id, "BLOCKED"), (second_id, "QUEUED")]),
        )
        second = next(row for row in operations if row["id"] == second_id)
        self.assertNotEqual(
            second["params"]["source_broken_fingerprint"], first_fingerprint,
        )
        self.assertEqual(
            second["params"]["candidate"]["company_website"],
            "https://employer.example/careers-next",
        )
        self.assertEqual(len(self._audits(
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 2)

        # Closing and reopening the Store preserves separation between the
        # blocked old generation and the current queued recovery.
        self.store.engine.dispose()
        reopened = Store(self.store.url)
        self.addCleanup(reopened.engine.dispose)
        self.store = reopened
        with self.store.engine.connect() as connection:
            persisted = {
                row["id"]: dict(row) for row in connection.execute(select(
                    m.operations,
                ).where(
                    m.operations.c.params["trigger_reason"].as_string()
                    == "KNOWN_SOURCE_BROKEN",
                )).mappings()
            }
        self.assertEqual(
            (persisted[first_id]["state"], persisted[first_id]["error"]),
            ("BLOCKED", "DISCOVERY_AUTHORIZATION_CHANGED"),
        )
        self.assertEqual(
            (persisted[second_id]["state"], persisted[second_id]["error"]),
            ("QUEUED", None),
        )
        self.assertEqual(set(persisted), {first_id, second_id})
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        authorization = authorize_source_broken_rediscovery(
            self.store, self._operation(second_id),
        )
        self.assertEqual(authorization["authorization"], "USER_CONFIRMED_DOMAIN")
        self.assertEqual(
            authorization["source_authorization"],
            {key: value for key, value in rebound["identity_authorization"].items()
             if key != "binding_sha256"},
        )
        other = PROFILE.copy()
        other["id"] = "authority-change-other-profile"
        self.store.save_profile(other)
        for operation_id, expected_state in (
                (first_id, "BLOCKED"), (second_id, "QUEUED")):
            owned = self._read_progress(operation_id, "fixture")
            self.assertEqual(owned.status_code, 200, owned.text)
            self.assertEqual(owned.json()["state"], expected_state)
            foreign = self._read_progress(
                operation_id, "authority-change-other-profile",
            )
            self.assertEqual(foreign.status_code, 404, foreign.text)

        def page(client, url, deadline):
            if url.endswith("/careers-next"):
                return httpx.Response(
                    200,
                    text='<a href="https://job-boards.greenhouse.io/reviewed">Open jobs</a>',
                    request=httpx.Request("GET", url),
                )
            return self._page(client, url, deadline)

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", page), \
                patch.object(
                    Greenhouse, "_get",
                    lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
                ):
            completed = execute_operation(second_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        persisted = {
            operation_id: self._operation(operation_id)
            for operation_id in (first_id, second_id)
        }
        self.assertEqual(persisted[first_id]["state"], "BLOCKED")
        self.assertEqual(persisted[second_id]["state"], "COMPLETED")
        self.assertEqual(
            self._source_row(source["id"])["identity_authorization"],
            rebound["identity_authorization"],
        )
        self.assertEqual(self._source_row(source["id"])["career_url"],
                         "https://employer.example/careers-next")
        self.assertEqual(self._collector()["health_status"], "HEALTHY")
        for operation_id, expected_state in (
                (first_id, "BLOCKED"), (second_id, "COMPLETED")):
            owned = self._read_progress(operation_id, "fixture")
            self.assertEqual(owned.status_code, 200, owned.text)
            self.assertEqual(owned.json()["state"], expected_state)
            foreign = self._read_progress(
                operation_id, "authority-change-other-profile",
            )
            self.assertEqual(foreign.status_code, 404, foreign.text)
        self._terminal_replay_forbidden(first_id)

    def test_competing_running_recovery_blocks_authorization_before_enrollment_or_egress(self):
        from services.company_discovery.source_failure import (
            SourceBrokenAuthorizationError,
            authorize_source_broken_rediscovery,
            validate_source_broken_dispatch,
        )
        from workers.operations import claim
        _request, source = self._enroll()
        self._fail_normal_queued_run()
        first = self._broken_operations()[0]
        first_id = first["id"]
        claimed = claim(self.store, first_id)
        self.assertEqual((claimed["state"], claimed["attempt_count"]), ("RUNNING", 1))
        running = self._operation(first_id)
        with self.store.engine.begin() as connection:
            duplicate = dict(running)
            duplicate.update({
                "id": "competing-running-reviewed-recovery-57",
                "state": "RUNNING",
                "error": None,
                "attempt_count": 1,
                "lease_expires_at": None,
                "completed_at": None,
            })
            connection.execute(m.operations.insert().values(**duplicate))
        tables_before = self._table_counts()
        with self.assertRaisesRegex(
                SourceBrokenAuthorizationError, "DISCOVERY_AUTHORIZATION_CHANGED"):
            authorize_source_broken_rediscovery(self.store, running)
        with self.store.engine.connect() as connection:
            with self.assertRaisesRegex(
                    ValueError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                validate_source_broken_dispatch(connection, self.store, running)
        self.assertEqual(self._table_counts(), tables_before)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == "competing-running-reviewed-recovery-57",
            ).values(state="CANCELLED", cancel_requested=True))
        authorization = authorize_source_broken_rediscovery(self.store, running)
        self.assertEqual(authorization["authorization"], "USER_CONFIRMED_DOMAIN")
        self.assertEqual(
            authorization["source_authorization"],
            {key: value for key, value in source["identity_authorization"].items()
             if key != "binding_sha256"},
        )

    def _prepare_recovered_conflicting_recovery(self):
        from services.company_discovery.source_failure import (
            SourceBrokenAuthorizationError,
            authorize_source_broken_rediscovery,
            validate_source_broken_dispatch,
        )
        from workers.operations import claim
        request, source = self._enroll()
        self._restore_reviewed_confirmation_with_new_receipt(
            request["id"], source["id"],
        )
        rebound = self._rebind_reviewed_source(
            source["id"], "https://employer.example/careers-next",
        )
        self._fail_normal_queued_run()
        current = self._broken_operations()[0]
        current_id = current["id"]
        claimed = claim(self.store, current_id)
        self.assertEqual((claimed["state"], claimed["attempt_count"]), ("RUNNING", 1))
        with self.store.engine.begin() as connection:
            conflict = dict(self._operation(current_id))
            conflict.update({
                "id": "competing-recovered-recovery-57",
                "state": "RUNNING",
                "error": None,
                "attempt_count": 1,
                "retry_count": 0,
                "lease_expires_at": (
                    datetime.now(timezone.utc) - timedelta(seconds=1)
                ).isoformat(),
                "completed_at": None,
            })
            connection.execute(m.operations.insert().values(**conflict))
        self.assertEqual(recover_expired(self.store), 1)
        recovered_conflict = self._operation("competing-recovered-recovery-57")
        self.assertEqual(
            (recovered_conflict["state"], recovered_conflict["error"],
             recovered_conflict["attempt_count"], recovered_conflict["retry_count"]),
            ("QUEUED", "LEASE_EXPIRED", 1, 1),
        )
        running = self._operation(current_id)
        with self.assertRaisesRegex(
                SourceBrokenAuthorizationError, "DISCOVERY_AUTHORIZATION_CHANGED"):
            authorize_source_broken_rediscovery(self.store, running)
        with self.store.engine.connect() as connection:
            with self.assertRaisesRegex(
                    ValueError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                validate_source_broken_dispatch(connection, self.store, running)
        return request, source, rebound, current_id, running

    def test_conflicting_recovery_stops_across_reopen_before_fresh_retry(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.source_failure import (
            SourceBrokenAuthorizationError,
            authorize_source_broken_rediscovery,
            queue_broken_source_rediscovery,
        )
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.tasks import execute_operation
        _request, source, rebound, current_id, _running = (
            self._prepare_recovered_conflicting_recovery()
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == "competing-recovered-recovery-57",
            ).values(
                state="CANCELLED", error="CANCEL_REQUESTED", cancel_requested=True,
                completed_at=datetime.now(timezone.utc).isoformat(),
                lease_expires_at=None,
            ))
            connection.execute(update(m.operations).where(
                m.operations.c.id == current_id,
            ).values(lease_expires_at=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()))
        self.store.engine.dispose()
        reopened = Store(self.store.url)
        self.addCleanup(reopened.engine.dispose)
        self.store = reopened
        self.assertEqual(recover_expired(self.store), 1)
        retry_pending = self._operation(current_id)
        self.assertEqual(
            (retry_pending["state"], retry_pending["error"],
             retry_pending["attempt_count"], retry_pending["retry_count"]),
            ("QUEUED", "LEASE_EXPIRED", 1, 1),
        )

        def page(client, url, deadline):
            if url.endswith("/careers-next"):
                return httpx.Response(
                    200,
                    text='<a href="https://job-boards.greenhouse.io/reviewed">Open jobs</a>',
                    request=httpx.Request("GET", url),
                )
            return self._page(client, url, deadline)

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", page), \
                patch.object(
                    Greenhouse, "_get",
                    lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
                ):
            completed = execute_operation(current_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        self.assertEqual(
            self._source_row(source["id"])["identity_authorization"],
            rebound["identity_authorization"],
        )
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        self._terminal_replay_forbidden(current_id)
        self._terminal_replay_forbidden("competing-recovered-recovery-57")
        for operation_id in (current_id, "competing-recovered-recovery-57"):
            with self.assertRaisesRegex(
                    SourceBrokenAuthorizationError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                authorize_source_broken_rediscovery(
                    self.store, self._operation(operation_id),
                )
        owned = self._read_progress(current_id, "fixture")
        self.assertEqual(owned.status_code, 200, owned.text)
        self.assertEqual(owned.json()["state"], "COMPLETED")

    def test_conflicting_recovery_completes_across_reopen_before_fresh_retry(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.source_failure import (
            SourceBrokenAuthorizationError,
            authorize_source_broken_rediscovery,
            queue_broken_source_rediscovery,
        )
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.tasks import execute_operation
        _request, source, _rebound, current_id, _running = (
            self._prepare_recovered_conflicting_recovery()
        )
        timestamp = datetime.now(timezone.utc).isoformat()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == "competing-recovered-recovery-57",
            ).values(
                state="COMPLETED", error=None, cancel_requested=False,
                progress=100, current_step="COMPLETED",
                completed_at=timestamp, lease_expires_at=None,
            ))
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.collector_id,
            ).values(
                health_status="HEALTHY", consecutive_failures=0,
                last_error=None, last_failure_kind=None,
                last_success=timestamp, last_attempt=timestamp,
            ))
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == source["id"],
            ).values(last_success=timestamp, last_validation=timestamp))
            connection.execute(update(m.operations).where(
                m.operations.c.id == current_id,
            ).values(lease_expires_at=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()))
        self.store.engine.dispose()
        reopened = Store(self.store.url)
        self.addCleanup(reopened.engine.dispose)
        self.store = reopened
        self.assertEqual(recover_expired(self.store), 1)
        retry_pending = self._operation(current_id)
        self.assertEqual(
            (retry_pending["state"], retry_pending["error"],
             retry_pending["attempt_count"], retry_pending["retry_count"]),
            ("QUEUED", "LEASE_EXPIRED", 1, 1),
        )
        forbidden = []

        def forbid(*args, **kwargs):
            forbidden.append("egress")
            raise AssertionError("stale authority attempted egress")

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", side_effect=forbid), \
                patch.object(Greenhouse, "_get", side_effect=forbid):
            stale = execute_operation(current_id)
        self.assertEqual(stale["status"], "BLOCKED", stale)
        self.assertEqual(stale["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(forbidden, [])
        blocked = self._operation(current_id)
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertEqual(blocked["error"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(blocked["attempt_count"], 2)
        self.assertEqual(blocked["retry_count"], 1)
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        self._terminal_replay_forbidden(current_id)
        self._terminal_replay_forbidden("competing-recovered-recovery-57")
        for operation_id in (current_id, "competing-recovered-recovery-57"):
            with self.assertRaisesRegex(
                    SourceBrokenAuthorizationError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                authorize_source_broken_rediscovery(
                    self.store, self._operation(operation_id),
                )
        owned = self._read_progress(current_id, "fixture")
        self.assertEqual(owned.status_code, 200, owned.text)
        self.assertEqual(owned.json()["state"], "BLOCKED")

    def test_queued_competing_recovery_binding_loss_finishes_fresh_after_stale_lease_refusal(self):
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.source_failure import (
            SourceBrokenAuthorizationError,
            authorize_source_broken_rediscovery,
            queue_broken_source_rediscovery,
        )
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.operations import claim, recover_expired
        from workers.tasks import execute_operation
        request, source = self._enroll()
        self._restore_reviewed_confirmation_with_new_receipt(
            request["id"], source["id"],
        )
        self._rebind_reviewed_source(
            source["id"], "https://employer.example/careers-next",
        )
        self._fail_normal_queued_run()
        recovered_id = self._broken_operations()[0]["id"]
        claimed = claim(self.store, recovered_id)
        self.assertEqual((claimed["state"], claimed["attempt_count"]), ("RUNNING", 1))
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == recovered_id,
            ).values(lease_expires_at=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()))
        self.assertEqual(recover_expired(self.store), 1)
        recovered = self._operation(recovered_id)
        self.assertEqual(
            (recovered["state"], recovered["error"],
             recovered["attempt_count"], recovered["retry_count"]),
            ("QUEUED", "LEASE_EXPIRED", 1, 1),
        )
        competing_id = "competing-binding-loss-57"
        with self.store.engine.begin() as connection:
            competing = dict(recovered)
            competing.update({
                "id": competing_id,
                "state": "QUEUED",
                "error": None,
                "attempt_count": 0,
                "retry_count": 0,
                "lease_expires_at": None,
                "completed_at": None,
            })
            connection.execute(m.operations.insert().values(**competing))
        # Fresh approval changes the single reviewed binding again; both the
        # recovered lease and the queued competitor still carry the old one.
        self._restore_reviewed_confirmation_with_new_receipt(
            request["id"], source["id"],
        )
        rebound = self._rebind_reviewed_source(
            source["id"], "https://employer.example/careers-other",
        )
        self.store.engine.dispose()
        reopened = Store(self.store.url)
        self.addCleanup(reopened.engine.dispose)
        self.store = reopened
        # The recovered lease still carries the old authority and loses its
        # binding to the new approval; it must refuse typed while still queued.
        with self.assertRaisesRegex(
                SourceBrokenAuthorizationError, "DISCOVERY_AUTHORIZATION_CHANGED"):
            authorize_source_broken_rediscovery(
                self.store, self._operation(recovered_id),
            )

        fresh_id = queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        )
        self.assertIsNotNone(fresh_id)
        self.assertNotIn(fresh_id, {recovered_id, competing_id})
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        operations = {
            row["id"]: row for row in self._broken_operations()
        }
        self.assertEqual(operations[competing_id]["state"], "QUEUED")
        self.assertEqual(operations[fresh_id]["state"], "QUEUED")
        self.assertEqual(operations[fresh_id]["params"]["candidate"]["company_website"],
                         "https://employer.example/careers-other")
        authorization = authorize_source_broken_rediscovery(
            self.store, operations[fresh_id],
        )
        self.assertEqual(authorization["authorization"], "USER_CONFIRMED_DOMAIN")
        self.assertEqual(
            authorization["source_authorization"],
            {key: value for key, value in rebound["identity_authorization"].items()
             if key != "binding_sha256"},
        )

        def page(client, url, deadline):
            if url.endswith("/careers-other"):
                return httpx.Response(
                    200,
                    text='<a href="https://job-boards.greenhouse.io/reviewed">Open jobs</a>',
                    request=httpx.Request("GET", url),
                )
            return self._page(client, url, deadline)

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", page), \
                patch.object(
                    Greenhouse, "_get",
                    lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
                ):
            completed = execute_operation(fresh_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        self.assertEqual(
            self._source_row(source["id"])["identity_authorization"],
            rebound["identity_authorization"],
        )
        self.assertEqual(self._source_row(source["id"])["career_url"],
                         "https://employer.example/careers-other")
        self.assertEqual(self._collector()["health_status"], "HEALTHY")
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector_id, "fixture", "STRUCTURAL",
        ))
        self._terminal_replay_forbidden(fresh_id)

        forbidden = []

        def forbid(*args, **kwargs):
            forbidden.append("egress")
            raise AssertionError("stale authority attempted egress")

        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", side_effect=forbid), \
                patch.object(Greenhouse, "_get", side_effect=forbid):
            stale = execute_operation(recovered_id)
            stale_competing = execute_operation(competing_id)
        self.assertEqual(stale["status"], "BLOCKED", stale)
        self.assertEqual(stale["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(stale_competing["status"], "BLOCKED", stale_competing)
        self.assertEqual(stale_competing["error_category"],
                         "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(forbidden, [])
        blocked_stale = self._operation(recovered_id)
        self.assertEqual(blocked_stale["state"], "BLOCKED")
        self.assertEqual(blocked_stale["error"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(blocked_stale["attempt_count"], 2)
        self.assertEqual(blocked_stale["retry_count"], 1)
        blocked_competitor = self._operation(competing_id)
        self.assertEqual(blocked_competitor["state"], "BLOCKED")
        self.assertEqual(blocked_competitor["error"],
                         "DISCOVERY_AUTHORIZATION_CHANGED")
        for operation_id in (recovered_id, competing_id):
            with self.assertRaisesRegex(
                    SourceBrokenAuthorizationError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                authorize_source_broken_rediscovery(
                    self.store, self._operation(operation_id),
                )
            self._terminal_replay_forbidden(operation_id)
        self.assertEqual(self._operation(recovered_id)["state"], "BLOCKED")
        other = PROFILE.copy()
        other["id"] = "binding-loss-other-profile"
        self.store.save_profile(other)
        for operation_id, expected_state in (
                (recovered_id, "BLOCKED"), (fresh_id, "COMPLETED"),
                (competing_id, "BLOCKED")):
            owned = self._read_progress(operation_id, "fixture")
            self.assertEqual(owned.status_code, 200, owned.text)
            self.assertEqual(owned.json()["state"], expected_state)
            foreign = self._read_progress(operation_id, "binding-loss-other-profile")
            self.assertEqual(foreign.status_code, 404, foreign.text)


if __name__ == "__main__":
    unittest.main()
