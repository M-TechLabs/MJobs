"""Process-boundary witness for first-party KNOWN_SOURCE_BROKEN rediscovery (#57).

Two owned Python interpreters share only a temporary SQLite database and an
append-only observation file. The first process enrolls a verified first-party
source, records one structural source failure through the production collector
and exits cleanly with the rediscovery operation still queued. The second
process reopens the database, observes that durable queued state, resumes the
operation through the production worker with synthetic in-process transport,
verifies idempotent replay, and exits cleanly.

Synthetic local fixtures and transport doubles only; no network or provider is
touched. This proves durable clean-process handoff and resume. It does not
prove real crashes, forced termination, signal handling, process death while a
lease is live, lease expiry recovery, or the held reviewed-source branch.
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import func, select

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.domains import record_company_domain
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]

_ENROLL_AND_FAIL_CHILD = r"""
import json
import os
import socket
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import func, select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.source_failure import validate_source_broken_dispatch
from services.company_discovery.triggers import queue_company_discovery
from services.discovery.sources.collect import collect_source
from services.discovery.sources.greenhouse import Greenhouse
from workers.tasks import execute_operation

database_url, observation_path = sys.argv[1:3]
candidate = {
    "company_name": "Example Systems",
    "company_website": "https://employer.example/",
}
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

def page(_client, url, _deadline):
    request = httpx.Request("GET", url)
    pages = {
        "/robots.txt": "User-agent: *\nAllow: /",
        "/": '<a rel="careers" href="/careers">Careers</a>',
        "/careers": markup,
    }
    if request.url.path not in pages:
        return httpx.Response(404, request=request)
    return httpx.Response(200, text=pages[request.url.path], request=request)

def board(_adapter, suffix, params=None):
    return {"name": "Provider display name"} if not suffix else {"jobs": jobs}

def fail_get(_adapter, suffix, params=None):
    from services.discovery.sources.errors import SourceError
    raise SourceError("SOURCE_HTTP_404")

def trap(*_args, **_kwargs):
    raise AssertionError("unexpected network access in seed process")

def observe(payload):
    with Path(observation_path).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())

store = Store(database_url)
try:
    with patch.object(socket, "create_connection", side_effect=trap), \
            patch.object(socket, "getaddrinfo", side_effect=trap), \
            patch.object(PublicCompanyClient, "_request_once", page), \
            patch.object(Greenhouse, "_get", board):
        queued = queue_company_discovery(
            store, candidate, "USER_ADDED_COMPANY",
            profile_id="fixture", public=True,
        )
        assert queued["status"] == "QUEUED", queued
        enrollment = execute_operation(queued["operation_id"])
        assert enrollment["status"] == "COMPLETED", enrollment

    with store.engine.begin() as connection:
        bound = dict(connection.execute(select(m.company_sources)).mappings().one())
        collector = dict(connection.execute(select(m.job_sources)).mappings().one())
        connection.execute(update(m.operations).where(
            m.operations.c.state.in_(("QUEUED", "RUNNING")),
        ).values(state="CANCELLED", cancel_requested=True))
        connection.execute(update(m.job_sources).where(
            m.job_sources.c.id == collector["id"],
        ).values(last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None))

    with patch.object(socket, "create_connection", side_effect=trap), \
            patch.object(socket, "getaddrinfo", side_effect=trap), \
            patch.object(Greenhouse, "_get", fail_get):
        try:
            collect_source(store, collector["id"], "fixture")
        except Exception as failure:
            assert "SOURCE_HTTP_404" in str(failure) or "SOURCE_COLLECTION_FAILED" in str(failure), failure
        else:
            raise AssertionError("structural source failure did not raise")

    with store.engine.connect() as connection:
        operations = [dict(row) for row in connection.execute(select(m.operations).where(
            m.operations.c.kind == "COMPANY_DISCOVER",
            m.operations.c.params["trigger_reason"].as_string() == "KNOWN_SOURCE_BROKEN",
        )).mappings()]
        assert len(operations) == 1, operations
        operation = operations[0]
        assert operation["state"] == "QUEUED", operation
        assert operation["attempt_count"] == 0, operation
        assert operation["retry_count"] == 0, operation
        assert validate_source_broken_dispatch(connection, store, operation)
        tables = (
            m.companies, m.company_sources, m.job_sources, m.postings,
            m.jobs, m.routes, m.company_domains, m.company_discovery_requests,
            m.operations,
        )
        counts = {
            table.name: connection.execute(
                select(func.count()).select_from(table)
            ).scalar_one()
            for table in tables
        }
    observe({
        "stage": "enroll_and_fail",
        "pid": os.getpid(),
        "operation_id": operation["id"],
        "operation_params": operation["params"],
        "source_id": bound["id"],
        "collector_id": collector["id"],
        "enrollment_status": enrollment["status"],
        "counts": counts,
    })
finally:
    store.engine.dispose()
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
requests = []
boards = []

def page(_client, url, _deadline):
    requests.append(str(url))
    request = httpx.Request("GET", url)
    pages = {
        "/robots.txt": "User-agent: *\nAllow: /",
        "/": '<a rel="careers" href="/careers">Careers</a>',
        "/careers": markup,
    }
    if request.url.path not in pages:
        return httpx.Response(404, request=request)
    return httpx.Response(200, text=pages[request.url.path], request=request)

def board(_adapter, suffix, params=None):
    boards.append(str(suffix))
    return {"name": "Provider display name"} if not suffix else {"jobs": jobs}

def forbid(*_args, **_kwargs):
    raise AssertionError("completed recovery replay attempted egress")

def trap(*_args, **_kwargs):
    raise AssertionError("unexpected network access in resume process")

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
            patch.object(PublicCompanyClient, "_request_once", page), \
            patch.object(Greenhouse, "_get", board):
        first = execute_operation(operation_id)
    requests_after_first = len(requests)
    boards_after_first = len(boards)
    with patch.object(socket, "create_connection", side_effect=trap), \
            patch.object(socket, "getaddrinfo", side_effect=trap), \
            patch.object(PublicCompanyClient, "_request_once", forbid), \
            patch.object(Greenhouse, "_get", forbid):
        replay = execute_operation(operation_id)
    observe({
        "stage": "resume",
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
        "requests_before_replay": requests_after_first,
        "boards_before_replay": boards_after_first,
        "requests_after_replay": len(requests),
        "boards_after_replay": len(boards),
        "requested_urls": requests,
    })
finally:
    store.engine.dispose()
"""


class SourceRediscoveryProcessResume57Tests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-source-rediscovery-process-57-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.observation_path = self.root / "process-observations.jsonl"
        self.database_url = (
            f"sqlite:///{(self.root / 'rediscovery-process.db').as_posix()}"
        )
        store = Store(self.database_url)
        try:
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(copy.deepcopy(PROFILE))
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "canonical-employer",
                    "name": "Example Systems",
                    "domain": "",
                })
            record_company_domain(
                store, "canonical-employer", "employer.example",
                "FIRST_PARTY_JOB_LINK", ["verified original posting"],
            )
            save_search_profile(store, {
                "id": "all-sources",
                "profile_id": "fixture",
                "name": "All employers",
                "enabled": True,
                "source_ids": [],
            })
        finally:
            store.engine.dispose()

    def _environment(self):
        python_path = str(ROOT)
        if os.environ.get("PYTHONPATH"):
            python_path += os.pathsep + os.environ["PYTHONPATH"]
        return {
            **{
                key: os.environ[key] for key in (
                    "PATH", "SYSTEMROOT", "SystemDrive", "WINDIR", "TEMP",
                    "TMP", "LOCALAPPDATA", "APPDATA",
                ) if key in os.environ
            },
            "PYTHONPATH": python_path,
            "PYTHONUTF8": "1",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(self.root / "outputs"),
        }

    def _run_process(self, script, *arguments):
        completed = subprocess.run(
            [sys.executable, "-c", script, self.database_url, *arguments],
            cwd=ROOT,
            env=self._environment(),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(
            completed.returncode, 0,
            f"child failed:\nstdout={completed.stdout}\nstderr={completed.stderr}",
        )
        return completed

    def _observation(self, stage):
        self.assertTrue(self.observation_path.exists(),
                        "child process wrote no durable observation")
        rows = [
            json.loads(line)
            for line in self.observation_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        matches = [row for row in rows if row.get("stage") == stage]
        self.assertEqual(len(matches), 1, rows)
        return matches[0]

    def _counts(self, store):
        tables = (
            m.companies, m.company_sources, m.job_sources, m.postings,
            m.jobs, m.routes, m.company_domains, m.company_discovery_requests,
            m.operations,
        )
        with store.engine.connect() as connection:
            return {
                table.name: connection.execute(
                    select(func.count()).select_from(table)
                ).scalar_one()
                for table in tables
            }

    def test_clean_process_handoff_resumes_queued_source_rediscovery(self):
        self._run_process(
            _ENROLL_AND_FAIL_CHILD, str(self.observation_path),
        )
        seed = self._observation("enroll_and_fail")
        self.assertEqual(seed["enrollment_status"], "COMPLETED")
        self.assertIs(type(seed["pid"]), int)
        self.assertGreater(seed["pid"], 0)

        self._run_process(
            _RESUME_CHILD, seed["operation_id"], str(self.observation_path),
        )
        resume = self._observation("resume")
        self.assertIs(type(resume["pid"]), int)
        self.assertGreater(resume["pid"], 0)
        self.assertNotEqual(seed["pid"], resume["pid"])

        # The second interpreter saw only durable state written by the first.
        self.assertEqual(resume["seen_before"], {
            "state": "QUEUED",
            "attempt_count": 0,
            "retry_count": 0,
            "error": None,
            "lease_expires_at": None,
            "params": seed["operation_params"],
        })
        self.assertEqual(resume["first"]["status"], "COMPLETED", resume["first"])
        self.assertIsNone(resume["first"].get("error_category"))
        self.assertEqual(
            resume["replay"]["status"], "ALREADY_CLAIMED_OR_CAPACITY",
            resume["replay"],
        )
        # The resumed operation actually used synthetic transport once.
        self.assertGreater(resume["requests_before_replay"], 0)
        self.assertGreater(resume["boards_before_replay"], 0)
        self.assertTrue(resume["requested_urls"])
        self.assertTrue(all(
            url.startswith("https://employer.example/")
            for url in resume["requested_urls"]
        ), resume["requested_urls"])
        # Terminal replay added no synthetic requests.
        self.assertEqual(
            resume["requests_after_replay"], resume["requests_before_replay"],
        )
        self.assertEqual(
            resume["boards_after_replay"], resume["boards_before_replay"],
        )

        reopened = Store(self.database_url)
        try:
            with reopened.engine.connect() as connection:
                operation = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == seed["operation_id"],
                )).mappings().one())
                source = dict(connection.execute(select(m.company_sources).where(
                    m.company_sources.c.id == seed["source_id"],
                )).mappings().one())
                collector = dict(connection.execute(select(m.job_sources).where(
                    m.job_sources.c.id == seed["collector_id"],
                )).mappings().one())
                broken_queue_audits = connection.execute(select(m.audit).where(
                    m.audit.c.action == "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED",
                )).mappings().all()
                lease_recoveries = connection.execute(select(m.audit).where(
                    m.audit.c.action == "LEASE_RECOVERY",
                )).mappings().all()
                finished = connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == seed["operation_id"],
                    m.audit.c.action == "OPERATION_ATTEMPT_FINISHED",
                )).mappings().all()
            self.assertEqual(operation["state"], "COMPLETED")
            self.assertEqual(operation["attempt_count"], 1)
            self.assertEqual(operation["retry_count"], 0)
            self.assertIsNone(operation["error"])
            self.assertIsNone(operation["lease_expires_at"])
            self.assertEqual(operation["params"], seed["operation_params"])
            self.assertEqual(operation["recovery_metadata"], {"action": "NONE"})

            self.assertTrue(source["enabled"])
            self.assertTrue(source["discovered_automatically"])
            self.assertEqual(source["collector_source_id"], seed["collector_id"])
            self.assertEqual(collector["health_status"], "HEALTHY")
            self.assertEqual(collector["consecutive_failures"], 0)
            self.assertIsNone(collector["last_error"])
            self.assertIsNone(collector["last_failure_kind"])
            self.assertIsNone(collector["backoff_until"])

            self.assertEqual(len(broken_queue_audits), 1)
            self.assertEqual(len(lease_recoveries), 0)
            self.assertEqual(len(finished), 1)
            self.assertEqual(finished[0]["payload"]["state"], "COMPLETED")
            self.assertEqual(finished[0]["payload"]["attempt_count"], 1)
            self.assertEqual(self._counts(reopened), seed["counts"])
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
