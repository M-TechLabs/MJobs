"""MJ-REQ-056 REPEATED_AGGREGATOR_APPEARANCE: deterministic, bounded, no-network trigger.

Synthetic payloads only. Socket egress is patched to fail so any fetch is an error.
"""
import copy
import socket
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import event, select, update

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery import repeated_aggregator as rule
from services.company_discovery.aliases import record_company_alias
from services.company_discovery.domains import record_company_domain
from services.company_discovery.requests import _REQUEST_TRIGGER_PRIORITY, record_discovery_request
from services.company_discovery.triggers import TRIGGERS
from services.discovery.sources.collect import collect_source, configure_source
from services.operations.progress import operation_public_record
from tests.integration.test_remoteok import RAW_REMOTEOK_PAYLOAD
from tests.integration.test_remotive import RAW_REMOTIVE_PAYLOAD
from tests.integration.test_spine import PROFILE

REASON = "REPEATED_AGGREGATOR_APPEARANCE"
COMPANY = "Acme Cloud"  # Remotive's first company in the shared fixture


def test_every_company_discovery_trigger_survives_public_projection():
    for reason in TRIGGERS | set(_REQUEST_TRIGGER_PRIORITY):
        record = operation_public_record({"params": {"trigger_reason": reason}})
        assert record["params"]["trigger_reason"] == reason


def _remoteok(company=COMPANY, count=1):
    payload = [copy.deepcopy(RAW_REMOTEOK_PAYLOAD[0])]
    for index in range(count):
        row = copy.deepcopy(RAW_REMOTEOK_PAYLOAD[1])
        row.update(company=company, id=str(2100 + index),
                   position=f"Senior Backend Engineer {index}",
                   slug=f"acme-backend-{index}",
                   url=f"https://remoteok.com/remote-jobs/acme-backend-{index}",
                   apply_url=f"https://remoteok.com/remote-jobs/acme-backend-{index}")
        payload.append(row)
    return payload


def _remotive(count=1):
    payload = copy.deepcopy(RAW_REMOTIVE_PAYLOAD)
    template = payload["jobs"][0]
    payload["jobs"] = []
    for index in range(count):
        row = copy.deepcopy(template)
        row.update(id=1100 + index, title=f"Python Engineer {index}",
                   url=f"https://remotive.com/remote-jobs/software-dev/acme-{index}")
        payload["jobs"].append(row)
    return payload


class RepeatedAggregatorTrigger57Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-repeated-agg-57-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(f"sqlite:///{(Path(self.temp.name) / 'agg.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        for target, message in ((socket.create_connection, "socket"), (socket.getaddrinfo, "DNS")):
            guard = patch.object(socket, target.__name__,
                                 side_effect=AssertionError(f"trigger attempted {message}"))
            guard.start()
            self.addCleanup(guard.stop)

    def _collect(self, provider, payload, profile_id="fixture"):
        source_id = configure_source(self.store, "default", provider=provider)
        with self.store.engine.begin() as connection:  # clear the polite re-collect cooldown
            connection.execute(update(m.job_sources).where(m.job_sources.c.id == source_id).values(
                last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None))
        collect_source(self.store, source_id, profile_id, transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=payload)))
        return source_id

    def _requests(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(m.company_discovery_requests)).mappings()]

    def _company_ids(self, name=COMPANY):
        with self.store.engine.connect() as connection:
            return sorted(connection.execute(select(m.companies.c.id).where(
                m.companies.c.name == name)).scalars())

    def _company_id(self, provider="remoteok"):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.company_sources.c.company_id).where(
                m.company_sources.c.provider == provider)).scalars().first()

    def _link_verified(self):
        """Verified alias evidence that the per-aggregator company ids are one employer."""
        for provider in ("remotive", "remoteok"):
            record_company_alias(self.store, self._company_id(provider), COMPANY,
                                 "BRAND", "synthetic reviewed evidence", ["synthetic"], verified=True)

    def _reintake(self, provider="remoteok", profile_id="fixture"):
        profile = self.store.profile(profile_id)
        company_id = self._company_id(provider)
        with self.store.engine.begin() as connection:
            job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.company_id == company_id)).scalars().first()
            return record_discovery_request(connection, job_id, profile)

    def _evidence(self, provider="remoteok"):
        with self.store.engine.connect() as connection:
            return rule.repeated_aggregator_evidence(
                connection, self._company_id(provider), datetime.now(timezone.utc).isoformat())

    def _with_reason(self):
        return [row for row in self._requests() if REASON in row["reasons"]]

    # --- threshold boundary -------------------------------------------------
    def test_single_aggregator_single_posting_does_not_fire(self):
        self._collect("remotive", _remotive(1))
        self.assertIsNone(self._evidence("remotive"))
        self.assertEqual(self._with_reason(), [])

    def test_two_verified_same_employer_aggregators_fire_through_ordinary_intake(self):
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok())
        self.assertEqual(self._with_reason(), [])  # unverified look-alikes do not count
        self._link_verified()
        self.assertEqual(self._evidence()["distinct_aggregators"], 2)
        self._reintake()  # the ordinary intake entry point, no explicit reason
        fired = self._with_reason()
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["profile_id"], "fixture")
        self.assertIsNone(fired[0]["operation_id"])  # review-only: no fetch authority
        self.assertEqual(fired[0]["state"], "NEEDS_ORIGIN_REVIEW")

    def test_three_distinct_postings_fire_but_two_do_not(self):
        self._collect("remoteok", _remoteok(count=2))
        self.assertIsNone(self._evidence())
        self.assertEqual(self._with_reason(), [])
        self._collect("remoteok", _remoteok(count=3))
        self.assertEqual(self._evidence()["distinct_postings"], 3)
        self.assertTrue(self._with_reason())

    def test_same_posting_recollected_by_one_aggregator_never_counts_twice(self):
        self._collect("remoteok", _remoteok(count=1))
        self._collect("remoteok", _remoteok(count=1))
        self._collect("remoteok", _remoteok(count=1))
        self.assertIsNone(self._evidence())
        self.assertEqual(self._with_reason(), [])

    # --- bounded window -----------------------------------------------------
    def test_observations_outside_the_window_do_not_count(self):
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok())
        self._link_verified()
        self.assertIsNotNone(self._evidence())
        stale = (datetime.now(timezone.utc) - timedelta(days=rule.WINDOW_DAYS + 1)).isoformat()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.posting_value_candidates).values(observed_at=stale))
        self.assertIsNone(self._evidence())

    # --- durability / idempotence ------------------------------------------
    def test_repeat_events_are_idempotent_and_survive_restart(self):
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok())
        self._link_verified()
        first = self._reintake()
        second = self._reintake()
        self.assertEqual(first, second)
        before = [row["id"] for row in self._with_reason()]
        reopened = Store(self.store.engine.url.render_as_string(hide_password=False))
        self.addCleanup(reopened.engine.dispose)
        with reopened.engine.connect() as connection:
            after = [row["id"] for row in connection.execute(
                select(m.company_discovery_requests)).mappings() if REASON in row["reasons"]]
        self.assertEqual(before, after)
        self.assertEqual(len(after), 1)
        self.assertEqual(self._operations(), [])

    def test_reviewed_repeated_aggregator_request_preserves_trigger_readback(self):
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok())
        self._link_verified()
        self._reintake()
        fired = self._with_reason()
        self.assertEqual(len(fired), 1)
        self.assertIn(REASON, fired[0]["reasons"])
        from services.company_discovery.requests import (
            approve_discovery_request, list_discovery_requests,
        )
        from services.operations.progress import operation_public_record
        queued = approve_discovery_request(
            self.store, fired[0]["id"], "https://acme-repeated.example/",
            fired[0]["revision"],
        )
        operation = next(
            row for row in self._operations() if row["id"] == queued["operation_id"]
        )
        self.assertEqual(operation["params"]["trigger_reason"], REASON)
        self.assertEqual(
            operation_public_record(operation)["params"]["trigger_reason"], REASON,
        )
        readback = next(
            row for row in list_discovery_requests(
                self.store, profile_id="fixture",
            ) if row["id"] == fired[0]["id"]
        )
        self.assertEqual(readback["reasons"], fired[0]["reasons"])
        self.assertEqual(readback["status"], "QUEUED")

    def test_reviewed_repeated_aggregator_trigger_survives_match_eligible_reason(self):
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok())
        self._link_verified()
        with self.store.engine.begin() as connection:
            job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.company_id == self._company_id(),
            )).scalars().first()
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == "fixture",
            ).values(score=70))
        self._reintake()
        fired = self._with_reason()
        self.assertEqual(len(fired), 1)
        self.assertIn(REASON, fired[0]["reasons"])
        self.assertIn("MATCH_ELIGIBLE_JOB", fired[0]["reasons"])
        other = copy.deepcopy(PROFILE)
        other["id"] = "repeated-other-profile"
        self.store.save_profile(other)
        from services.company_discovery.requests import (
            approve_discovery_request, list_discovery_requests,
        )
        from services.operations.progress import operation_public_record
        queued = approve_discovery_request(
            self.store, fired[0]["id"], "https://acme-repeated.example/",
            fired[0]["revision"],
        )
        operation = next(
            row for row in self._operations() if row["id"] == queued["operation_id"]
        )
        self.assertEqual(operation["params"]["trigger_reason"], REASON)
        self.assertEqual(operation["params"]["profile_id"], "fixture")
        self.assertEqual(
            operation["params"]["profile_version"],
            self.store.profile("fixture")["version"],
        )
        self.assertEqual(operation["params"]["dispatch_priority"], "NORMAL")
        self.assertEqual(
            operation_public_record(operation)["params"]["trigger_reason"], REASON,
        )
        readback = next(
            row for row in list_discovery_requests(
                self.store, profile_id="fixture",
            ) if row["id"] == fired[0]["id"]
        )
        self.assertEqual(readback["reasons"], fired[0]["reasons"])
        self.assertEqual(readback["status"], "QUEUED")
        self.assertEqual(
            list_discovery_requests(self.store, profile_id="repeated-other-profile"),
            [],
        )

    def _operations(self):
        with self.store.engine.connect() as connection:
            return list(connection.execute(select(m.operations).where(
                m.operations.c.kind == "COMPANY_DISCOVER")).mappings())

    # --- negative controls ---------------------------------------------------
    def test_same_name_without_verified_link_never_counts(self):
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok())
        self.assertNotEqual(self._company_id("remotive"), self._company_id("remoteok"))
        self.assertIsNone(self._evidence("remoteok"))
        self.assertIsNone(self._evidence("remotive"))
        self.assertEqual(self._reintake(), self._reintake())
        self.assertEqual(self._with_reason(), [])

    def test_unverified_alias_does_not_link(self):
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok())
        for provider in ("remotive", "remoteok"):
            record_company_alias(self.store, self._company_id(provider), COMPANY,
                                 "BRAND", "synthetic", [], verified=False)
        self.assertIsNone(self._evidence())

    def test_unrelated_company_and_non_aggregator_provider_never_count(self):
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok(company="Unrelated Harbor"))
        record_company_alias(self.store, self._company_id("remotive"), COMPANY,
                             "BRAND", "synthetic", ["synthetic"], verified=True)
        self.assertIsNone(self._evidence())
        self.assertFalse(rule.is_aggregator_provider("greenhouse"))
        self.assertFalse(rule.is_aggregator_provider("lever"))

    def test_missing_company_identity_yields_no_evidence(self):
        with self.store.engine.connect() as connection:
            for missing in (None, "", "no-such-company"):
                self.assertIsNone(rule.repeated_aggregator_evidence(
                    connection, missing, datetime.now(timezone.utc).isoformat()))

    def test_profile_opt_out_suppresses_the_trigger(self):
        profile = copy.deepcopy(PROFILE)
        profile.setdefault("preferences", {})["company_discovery"] = {
            "company_discovery_enabled": False}
        self.store.save_profile(profile)
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok())
        self._link_verified()
        self.assertIsNotNone(self._evidence())
        self._reintake()
        self.assertEqual(self._requests(), [])

    def test_no_profile_scope_no_trigger(self):
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok())
        self._link_verified()
        with self.store.engine.begin() as connection:
            connection.execute(m.company_discovery_requests.delete())
            job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.company_id == self._company_id())).scalars().first()
            record_discovery_request(connection, job_id, None)
        self.assertEqual(self._with_reason(), [])

    def test_explicit_reason_path_is_unchanged_and_other_profile_stays_isolated(self):
        other = copy.deepcopy(PROFILE)
        other["id"] = "second-profile"
        self.store.save_profile(other)
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok())
        self._link_verified()
        self._reintake()
        self.assertEqual({row["profile_id"] for row in self._with_reason()}, {"fixture"})

    def test_trigger_never_creates_operations_or_network(self):
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok())
        self._link_verified()
        self._reintake()
        self.assertTrue(self._with_reason())
        self.assertEqual(self._operations(), [])  # socket guard is active in setUp

    def test_exact_employer_origin_already_read_directly_is_not_queued(self):
        self._collect("remoteok", _remoteok(count=3))
        company_id = self._company_id()
        self.assertIsNotNone(self._evidence())  # threshold is met, yet the guard still wins
        record_company_domain(self.store, company_id, "acme-employer.example",
                              "VERIFIED_EXISTING_DOMAIN", ["Synthetic reviewed evidence"])
        with self.store.engine.begin() as connection:
            connection.execute(m.company_discovery_requests.delete())
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.company_id == company_id).values(
                    endpoint="https://acme-employer.example/jobs", enabled=True,
                    last_success=datetime.now(timezone.utc).isoformat()))
        self.assertIsNone(self._reintake())
        self.assertEqual(self._requests(), [])

    # --- verified identity clusters -----------------------------------------
    def test_verified_alias_and_domain_cluster_is_transitive_and_ignores_unverified_links(self):
        with self.store.engine.begin() as connection:
            for company_id in ("cluster-a", "cluster-b", "cluster-c", "cluster-d", "cluster-e"):
                upsert(connection, m.companies, {
                    "id": company_id, "name": company_id, "domain": "",
                })
        # A --verified alias-- B --verified alias-- C --verified domain-- E
        record_company_alias(self.store, "cluster-a", "Alpha Brand", "BRAND",
                             "synthetic", ["synthetic"], verified=True)
        record_company_alias(self.store, "cluster-b", "Alpha Brand", "BRAND",
                             "synthetic", ["synthetic"], verified=True)
        record_company_alias(self.store, "cluster-b", "Beta Holdings", "LEGAL",
                             "synthetic", ["synthetic"], verified=True)
        record_company_alias(self.store, "cluster-c", "Beta Holdings", "LEGAL",
                             "synthetic", ["synthetic"], verified=True)
        record_company_alias(self.store, "cluster-c", "Alpha Brand", "BRAND",
                             "synthetic", ["synthetic"], verified=True)  # cycle
        record_company_domain(self.store, "cluster-c", "cluster-employer.example",
                              "VERIFIED_EXISTING_DOMAIN", ["synthetic reviewed domain"])
        record_company_domain(self.store, "cluster-e", "cluster-employer.example",
                              "VERIFIED_EXISTING_DOMAIN", ["synthetic reviewed domain"])
        # Unverified alias and domain rows must never bridge another company.
        record_company_alias(self.store, "cluster-d", "Alpha Brand", "BRAND",
                             "synthetic", [], verified=False)
        with self.store.engine.connect() as connection:
            self.assertEqual(
                rule.employer_cluster(connection, "cluster-a"),
                ["cluster-a", "cluster-b", "cluster-c", "cluster-e"],
            )
            self.assertEqual(
                rule.employer_cluster(connection, "cluster-d"),
                ["cluster-d"],
            )

    def test_transitive_verified_cluster_fires_cross_aggregator_trigger(self):
        self._collect("remotive", _remotive(1))
        self._collect("remoteok", _remoteok())
        remotive_id = self._company_id("remotive")
        remoteok_id = self._company_id("remoteok")
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "bridge-employer", "name": "Bridge Employer", "domain": "",
            })
        # The aggregator rows are provably one employer only through the bridge.
        record_company_alias(self.store, remotive_id, COMPANY, "BRAND",
                             "synthetic", ["synthetic"], verified=True)
        record_company_alias(self.store, "bridge-employer", COMPANY, "BRAND",
                             "synthetic", ["synthetic"], verified=True)
        record_company_domain(self.store, "bridge-employer", "bridge-employer.example",
                              "VERIFIED_EXISTING_DOMAIN", ["synthetic reviewed domain"])
        record_company_domain(self.store, remoteok_id, "bridge-employer.example",
                              "VERIFIED_EXISTING_DOMAIN", ["synthetic reviewed domain"])
        with self.store.engine.connect() as connection:
            self.assertEqual(
                rule.employer_cluster(connection, remotive_id),
                sorted([remotive_id, "bridge-employer", remoteok_id]),
            )
            evidence = rule.repeated_aggregator_evidence(
                connection, remoteok_id, datetime.now(timezone.utc).isoformat())
        self.assertEqual(evidence["distinct_aggregators"], 2)
        self._reintake("remoteok")
        fired = self._with_reason()
        self.assertEqual(len(fired), 1)
        self.assertIsNone(fired[0]["operation_id"])
        self.assertEqual(self._operations(), [])

    def test_verified_cluster_expansion_is_bounded_by_hops_and_company_cap(self):
        with self.store.engine.begin() as connection:
            for index in range(10):
                upsert(connection, m.companies, {
                    "id": f"hop-{index}", "name": f"Hop {index}", "domain": "",
                })
        for index in range(9):
            for company_id in (f"hop-{index}", f"hop-{index + 1}"):
                record_company_alias(self.store, company_id, f"Bridge {index}", "BRAND",
                                     "synthetic", ["synthetic"], verified=True)
        with self.store.engine.connect() as connection:
            self.assertEqual(
                rule.employer_cluster(connection, "hop-0"),
                [f"hop-{index}" for index in range(rule.MAX_CLUSTER_HOPS + 1)],
            )
        with self.store.engine.begin() as connection:
            for index in range(70):
                upsert(connection, m.companies, {
                    "id": f"cap-{index:03d}", "name": f"Cap {index}", "domain": "",
                })
        for index in range(70):
            record_company_alias(self.store, f"cap-{index:03d}", "Shared Large Brand",
                                 "BRAND", "synthetic", ["synthetic"], verified=True)
        statements = []

        def record(_connection, _cursor, statement, *_):
            statements.append(statement)

        with self.store.engine.connect() as connection:
            event.listen(connection, "before_cursor_execute", record)
            bounded = rule.employer_cluster(connection, "cap-000")
        self.assertEqual(len(bounded), rule.MAX_CLUSTER_COMPANIES)
        # The database, not Python, bounds each neighbor fetch.
        self.assertTrue(statements)
        for statement in statements:
            self.assertIn("ORDER BY", statement)
            self.assertIn("LIMIT", statement)
        self.assertEqual(
            bounded, sorted(f"cap-{index:03d}" for index in range(rule.MAX_CLUSTER_COMPANIES)))


if __name__ == "__main__":
    unittest.main()
