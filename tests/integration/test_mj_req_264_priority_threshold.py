"""MJ-REQ-264 / issue 265: normal-intake priority boundary and review safety.

Synthetic SQLite intake through the real collector and matching path. Scores are
derived by the production scorer from structured requirements, not injected.
"""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.monitoring import configure_monitoring, source_version
from services.company_discovery.requests import record_discovery_requests
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.pipeline import mock_skill_evidence
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.contract import (
    CollectionStrategy,
    SearchBatch,
    SourceCapabilities,
    SourceCapability,
    SourceCompany,
    SourceItem,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import SourceAdapterRegistry
from tests.integration.test_spine import PROFILE

PROVIDER = "synthetic_priority"


class _StrictTransport(httpx.MockTransport):
    """Any request is an unsafe egress and fails the test."""

    def __init__(self):
        self.requests = []
        super().__init__(self._reject)

    def _reject(self, request):
        self.requests.append(str(request.url))
        raise AssertionError(f"Synthetic intake performed network I/O: {request.url}")


class _PriorityAdapter:
    """Deterministic structured-skill source with no provider network calls."""

    def __init__(self, rows, *, transport=None, check=None):
        self.rows = {row["requisition"]: row for row in rows}
        self.transport = transport
        self.check = check or (lambda: None)

    def capabilities(self):
        return SourceCapabilities(
            strategy=CollectionStrategy.PUBLIC_JSON,
            features=frozenset({SourceCapability.DISCOVERY}),
        )

    def assert_strict_transport(self):
        if self.transport is not None:
            assert isinstance(self.transport, httpx.MockTransport)

    def search(self):
        # The synthetic adapter performs no provider I/O. The strict transport
        # fails the test if any configured client is used accidentally.
        self.assert_strict_transport()
        items = []
        for row in self.rows.values():
            self.check()
            company = SourceCompany(
                identity_parts=(PROVIDER, row["company_key"]),
                name=row["company_name"],
                domain="",
            )
            items.append(SourceItem({"id": row["requisition"]}, company))
        return SearchBatch(
            endpoint="https://synthetic.example/jobs",
            items=tuple(items),
            complete_inventory=False,
        )

    def normalize(self, raw):
        row = self.rows[raw["id"]]
        title = row["title"]
        description = "Synthetic structured requirements for intake boundary coverage."
        mentions, classified = mock_skill_evidence(row, title, description)
        return {
            "requisition": row["requisition"],
            "title": title,
            "description": description,
            "skills": mentions["labels"],
            "location": "Remote",
            "remote_type": "REMOTE",
            "application_url": f"https://synthetic.example/jobs/{row['requisition']}",
            "attributes": {
                **classified,
                "provider": PROVIDER,
                "tenant": "boundary",
                "native_job_id": row["requisition"],
                "description_status": "SOURCE_PROVIDED",
                "lifecycle_claim": "ACTIVE",
                "normalized_title": title,
                "employment_type": "FULL_TIME",
                "salary_min": None,
                "salary_max": None,
                "salary_period": "UNKNOWN",
                "salary_currency": None,
                "salary_source": "UNAVAILABLE",
                "salary_raw": None,
                "remote_regions": [],
                "remote_indicated": False,
                "fictional": False,
                "submission_capability": "MANUAL_ONLY",
                "application_url_status": "PROVIDER_SUPPLIED",
            },
        }

    def fetch(self, job_id):
        raise SourceError("SOURCE_UNSUPPORTED")

    def health(self):
        return "HEALTHY"


class PriorityThresholdIntakeTests(unittest.TestCase):
    """Exactly-at versus just-below the configured priority threshold."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-264-priority-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'priority.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        profile = deepcopy(PROFILE)
        profile["facts"] = [
            {
                "id": skill.casefold(), "text": skill, "kind": "skill",
                "source": "fictional-test-profile", "verified": True,
                "user_approved": True, "confidence": 100,
            }
            for skill in ("Python", "SQL", "Rust", "Go", "Terraform")
        ]
        profile.setdefault("preferences", {})["company_discovery"] = {
            "company_discovery_enabled": True,
            "minimum_match_for_discovery": 70,
            "priority_match_for_discovery": 90,
            "max_new_company_discoveries_per_hour": 12,
        }
        self.store.save_profile(profile)
        self.profile = self.store.profile("fixture")
        self.rows = []
        self.transport = _StrictTransport()
        self.registry = SourceAdapterRegistry((
            (PROVIDER, lambda source, **kwargs: _PriorityAdapter(
                self.rows, transport=kwargs.get("transport"), check=kwargs.get("check"))),
        ))
        self.source_id = configure_source(
            self.store, "boundary", provider=PROVIDER, registry=self.registry,
        )
        save_search_profile(self.store, dict(
            id="boundary-broad", profile_id="fixture", name="All sources", source_ids=[],
        ))

    def company_id(self, key):
        return identity(PROVIDER, key)

    def add_job(self, key, *, requisition, title, required, preferred=(), nice=()):
        self.rows.append({
            "company_key": key,
            "company_name": f"{key} Synthetic Employer",
            "requisition": requisition,
            "title": title,
            "required_skills": list(required),
            "preferred_skills": list(preferred),
            "nice_to_have_skills": list(nice),
        })
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": self.company_id(key), "name": f"{key} Synthetic Employer", "domain": "",
            })

    def verify_employer(self, key, domain):
        record_company_domain(
            self.store, self.company_id(key), domain,
            "VERIFIED_EXISTING_DOMAIN", ["Synthetic reviewed evidence"],
        )

    def add_healthy_direct_source(self, key, domain):
        self.verify_employer(key, domain)
        source = upsert_company_job_source(
            self.store, company_id=self.company_id(key), provider="rss",
            tenant_identifier=self.company_id(key),
            career_url=f"https://{domain}/careers", feed_url=f"https://{domain}/feed",
            collection_strategy="RSS", enabled=True, discovered_automatically=True,
            confidence=0.9, last_success="2026-11-24T12:00:00+00:00",
        )
        configure_monitoring(self.store, source["id"], source_version(source), 0, 3600)

    def collect(self):
        collect_source(
            self.store, self.source_id, "fixture",
            transport=self.transport, registry=self.registry,
        )

    def request_for(self, key):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.company_id == self.company_id(key),
            )).mappings().one())

    def operations_for(self, key):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.operations).where(
                m.operations.c.entity_id == self.company_id(key),
            )).mappings()]

    @staticmethod
    def stable_request(request):
        """Replay may refresh observation time; identity and authority must not move."""
        return {key: value for key, value in request.items() if key != "last_seen_at"}

    def matched_score(self, key):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.matches.c.score).select_from(
                m.matches.join(m.jobs, m.jobs.c.id == m.matches.c.job_id)).where(
                m.jobs.c.company_id == self.company_id(key),
            )).scalar_one()

    def exact_job(self, key, *, verified=True, healthy=False):
        self.add_job(
            key, requisition=f"{key}-1", title="Exact Threshold Engineer",
            required=["Python", "SQL"], nice=["Terraform", "Docker"],
        )
        if healthy:
            self.add_healthy_direct_source(key, f"{key}.example")
        elif verified:
            self.verify_employer(key, f"{key}.example")

    def below_job(self, key, *, verified=True, healthy=False):
        self.add_job(
            key, requisition=f"{key}-1", title="Just Below Threshold Engineer",
            required=["Python", "SQL", "Rust", "Go"], preferred=["Java"], nice=["Terraform"],
        )
        if healthy:
            self.add_healthy_direct_source(key, f"{key}.example")
        elif verified:
            self.verify_employer(key, f"{key}.example")

    def test_normal_intake_boundary_and_direct_source_matrix(self):
        self.exact_job("exact-no-direct")
        self.below_job("below-no-direct")
        self.exact_job("exact-healthy", healthy=True)
        self.below_job("below-healthy", healthy=True)
        self.exact_job("unverified-exact", verified=False)

        self.collect()

        # The boundary scores come from the production scorer, not injected rows.
        self.assertEqual(self.matched_score("exact-no-direct"), 90.0)
        self.assertEqual(self.matched_score("below-no-direct"), 89.47)

        exact = self.request_for("exact-no-direct")
        self.assertEqual(exact["state"], "QUEUED")
        self.assertEqual(exact["highest_match_score"], 90.0)
        self.assertIn("HIGH_MATCH_JOB", exact["reasons"])
        self.assertEqual(exact["authorization"], "VERIFIED_DOMAIN")
        exact_operations = self.operations_for("exact-no-direct")
        self.assertEqual(len(exact_operations), 1)
        exact_operation = exact_operations[0]
        self.assertEqual(exact_operation["kind"], "COMPANY_DISCOVER")
        self.assertEqual(exact_operation["state"], "QUEUED")
        self.assertEqual(exact_operation["params"]["dispatch_priority"], "HIGH")
        self.assertEqual(exact_operation["params"]["trigger_reason"], "HIGH_MATCH_JOB")
        self.assertEqual(exact_operation["params"]["fetch_mode"], "PUBLIC_HTTPS")
        self.assertEqual(exact_operation["params"]["candidate"]["company_website"],
                         "https://exact-no-direct.example/")
        self.assertEqual(exact_operation["params"]["profile_id"], self.profile["id"])
        self.assertEqual(exact_operation["params"]["profile_version"], self.profile["version"])
        self.assertEqual(exact_operation["params"]["discovery_request_id"], exact["id"])
        self.assertEqual(exact_operation["params"]["discovery_request_revision"], exact["revision"])
        self.assertEqual(exact_operation["id"], exact["operation_id"])

        below = self.request_for("below-no-direct")
        self.assertEqual(below["state"], "QUEUED")
        self.assertEqual(below["highest_match_score"], 89.47)
        self.assertIn("MATCH_ELIGIBLE_JOB", below["reasons"])
        self.assertNotIn("HIGH_MATCH_JOB", below["reasons"])
        below_operations = self.operations_for("below-no-direct")
        self.assertEqual(len(below_operations), 1)
        self.assertEqual(below_operations[0]["params"]["dispatch_priority"], "NORMAL")
        self.assertEqual(below_operations[0]["params"]["trigger_reason"], "MATCH_ELIGIBLE_JOB")

        # Replaying just-below intake keeps normal priority; only the eligible
        # boundary case is ever promoted to durable high-priority work.
        with self.store.engine.begin() as connection:
            below_job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.company_id == below["company_id"])).scalar_one()
            self.assertIsNone(record_discovery_requests(
                connection, [below_job_id], self.profile))
        below_replayed_operations = self.operations_for("below-no-direct")
        self.assertEqual(len(below_replayed_operations), 1)
        self.assertEqual(below_replayed_operations[0]["params"]["dispatch_priority"], "NORMAL")

        # A current healthy direct employer source suppresses automatic discovery
        # at both scores; no review intent or queued operation is created.
        for key in ("exact-healthy", "below-healthy"):
            with self.subTest(key=key):
                with self.store.engine.connect() as connection:
                    self.assertFalse(connection.execute(
                        select(m.company_discovery_requests.c.id).where(
                            m.company_discovery_requests.c.company_id == self.company_id(key),
                        )).first())
                self.assertEqual(self.operations_for(key), [])

        # No verified origin means review only: no operation and no egress.
        pending = self.request_for("unverified-exact")
        self.assertEqual(pending["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(pending["highest_match_score"], 90.0)
        self.assertIn("HIGH_MATCH_JOB", pending["reasons"])
        self.assertIsNone(pending["operation_id"])
        self.assertIsNone(pending["selected_website"])
        self.assertEqual(pending["domain_evidence"], [])
        self.assertEqual(self.operations_for("unverified-exact"), [])
        with self.store.engine.connect() as connection:
            self.assertFalse(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == pending["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_AUTHORIZED",
            )).first())
        self.assertEqual(self.transport.requests, [])

    def test_exact_threshold_high_priority_operation_is_durable_and_replay_safe(self):
        self.exact_job("exact-no-direct")
        self.collect()
        with self.store.engine.connect() as connection:
            request = dict(connection.execute(
                select(m.company_discovery_requests)).mappings().one())
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == request["operation_id"])).mappings().one())
        self.assertEqual(operation["params"]["dispatch_priority"], "HIGH")

        # Repeated normal intake replays the same intent without duplicating work.
        with self.store.engine.begin() as connection:
            job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.company_id == request["company_id"])).scalar_one()
            for _ in range(2):
                self.assertEqual(record_discovery_requests(
                    connection, [job_id], self.profile), None)
        with self.store.engine.connect() as connection:
            replayed = dict(connection.execute(
                select(m.company_discovery_requests)).mappings().one())
            replayed_operations = [dict(row) for row in connection.execute(
                select(m.operations)).mappings()]
        self.assertEqual(self.stable_request(replayed), self.stable_request(request))
        self.assertEqual(replayed_operations, [operation])

        # The queued high-priority operation and its scoped bindings survive reopen.
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{(self.root / 'priority.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        with self.store.engine.connect() as connection:
            reopened = dict(connection.execute(
                select(m.company_discovery_requests)).mappings().one())
            reopened_operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == reopened["operation_id"])).mappings().one())
        self.assertEqual(self.stable_request(reopened), self.stable_request(request))
        self.assertEqual(reopened_operation, operation)
        self.assertEqual(reopened_operation["params"]["dispatch_priority"], "HIGH")

    def test_unverified_origin_replay_stays_pending_without_operation(self):
        self.exact_job("unverified-exact", verified=False)
        self.collect()
        request = self.request_for("unverified-exact")
        self.assertEqual(request["state"], "NEEDS_ORIGIN_REVIEW")

        with self.store.engine.begin() as connection:
            job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.company_id == request["company_id"])).scalar_one()
            for _ in range(2):
                self.assertEqual(record_discovery_requests(
                    connection, [job_id], self.profile), None)
        with self.store.engine.connect() as connection:
            replayed = dict(connection.execute(
                select(m.company_discovery_requests)).mappings().one())
        self.assertEqual(self.stable_request(replayed), self.stable_request(request))
        self.assertIsNone(replayed["operation_id"])
        self.assertEqual(self.operations_for("unverified-exact"), [])

        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{(self.root / 'priority.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        reopened = self.request_for("unverified-exact")
        self.assertEqual(self.stable_request(reopened), self.stable_request(request))
        self.assertEqual(self.operations_for("unverified-exact"), [])
        self.assertEqual(self.transport.requests, [])


if __name__ == "__main__":
    unittest.main()
