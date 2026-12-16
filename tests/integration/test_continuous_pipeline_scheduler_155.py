"""Offline source-policy scheduler lineage for MJ-REQ-155 / #156.

A due source-policy tick must enqueue a DISCOVER parent that can authorize the
joined aggregator bootstrap child. This uses a temporary fictional SQLite
store, the existing raw Remotive fixture intake, an inert in-process queue and
explicit external-I/O traps. No production caller or exported helper class is
imported to auto-collect the fixture.
"""
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from rq.exceptions import NoSuchJobError
from sqlalchemy import select, update

from packages.domain.employer_verification import verification_policy_snapshot
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.aggregator_bootstrap import (
    canonical_digest,
    extract_bootstrap_hint,
    normalized_projection,
)
from services.company_discovery.public_client import PublicCompanyClient
from services.discovery.scheduler import scheduler_tick, source_due_at
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import collect_source, configure_source
from tests.integration.test_remotive import RAW_REMOTIVE_PAYLOAD
from tests.integration.test_spine import PROFILE
from workers.dispatch import dispatch_pending
from workers.tasks import execute_operation


class _Heartbeat:
    def set(self, key, value, ex):
        self.last = (key, value, ex)


class _Queue:
    def __init__(self, name, connection):
        self.name = name

    def enqueue(self, _callable, operation_id, **kwargs):
        _DISPATCHED.append((self.name, _callable, (operation_id,), kwargs))


class _QueueClient:
    def ping(self):
        return True

    def close(self):
        pass


class _QueueProvider:
    @staticmethod
    def from_url(*_args, **_kwargs):
        return _QueueClient()


_DISPATCHED = []


class ContinuousPipelineScheduler155Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-scheduler-155-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.url = f"sqlite:///{(self.root / 'scheduler.sqlite').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.source_id = configure_source(
            self.store, "default", provider="remotive", rate_limit=1,
        )
        self.rows = [deepcopy(RAW_REMOTIVE_PAYLOAD["jobs"][0])]

    def _activate_v2(self):
        current = self.store.profile("fixture")
        profile = deepcopy(PROFILE)
        profile["preferences"] = deepcopy(current["preferences"])
        profile["preferences"].setdefault("company_discovery", {}).update(
            company_discovery_enabled=True,
            employer_verification=dict(
                version=1, mode="GREENHOUSE_RECIPROCAL_V1", activation_id=None,
            ),
        )
        self.store.save_profile(profile, expected_version=current["version"])
        self.rows[0]["description"] += (
            '<a href="https://job-boards.greenhouse.io/acme/jobs/1001">Apply</a>'
        )
        return self.store.profile("fixture")

    def _add_search_profile(self, *, profile_id="fixture", search_id="scheduler-155",
                            name="Scheduler 155"):
        save_search_profile(self.store, {
            "id": search_id,
            "profile_id": profile_id,
            "name": name,
            "enabled": True,
            "include_titles": ["Engineer"],
            "remote": "ANY",
            "employment_types": [],
            "source_ids": [self.source_id],
        })

    def _add_secondary_profile(self):
        profile = deepcopy(PROFILE)
        profile.update(id="fixture-secondary", email="secondary@example.test")
        self.store.save_profile(profile)
        self._add_search_profile(
            profile_id="fixture-secondary",
            search_id="scheduler-155-secondary",
            name="Scheduler 155 Secondary",
        )
        return "fixture-secondary"

    def _install_external_io_traps(self, stack):
        targets = (
            "socket.getaddrinfo",
            "socket.create_connection",
            "socket.socket.connect",
            "subprocess.Popen",
            "subprocess.run",
            "httpx.HTTPTransport.handle_request",
            "httpx.AsyncHTTPTransport.handle_async_request",
            "services.company_discovery.aggregator_workflow.corroborate_aggregator_job",
            "services.company_discovery.public_resolution.resolve_public_company",
        )
        for target in targets:
            stack.enter_context(patch(
                target,
                side_effect=AssertionError(f"forbidden external I/O: {target}"),
            ))
        stack.enter_context(patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("forbidden employer client request"),
        ))

    def test_due_scheduler_tick_dispatches_parent_and_bootstrap_child_with_durable_review(self):
        self._activate_v2()
        self._add_search_profile()
        expected_raw = deepcopy(self.rows[0])
        profile_version = self.store.profile("fixture")["version"]
        source_id = self.source_id
        database_url = self.url
        at = datetime.now(timezone.utc)
        _DISPATCHED.clear()
        requests = []

        def feed(request):
            requests.append((request.method, request.url.host, request.url.path))
            self.assertEqual(
                (request.method, request.url.host, request.url.path),
                ("GET", "remotive.com", "/api/remote-jobs"),
            )
            return httpx.Response(200, json={
                "jobs": deepcopy(self.rows), "job-count": len(self.rows),
            })

        def collect_with_fixture_transport(store, requested_source, profile_id, **kwargs):
            self.assertEqual(requested_source, source_id)
            self.assertEqual(profile_id, "fixture")
            self.assertEqual(kwargs.get("profile_version"), profile_version)
            return collect_source(
                store, requested_source, profile_id,
                transport=httpx.MockTransport(feed), **kwargs,
            )

        with ExitStack() as traps:
            self._install_external_io_traps(traps)
            traps.enter_context(patch("workers.dispatch.Redis", _QueueProvider))
            traps.enter_context(patch("workers.dispatch.Queue", _Queue))
            traps.enter_context(patch(
                "workers.dispatch.Job.fetch", side_effect=NoSuchJobError("fixture"),
            ))
            traps.enter_context(patch(
                "workers.tasks.collect_source", side_effect=collect_with_fixture_transport,
            ))
            traps.enter_context(patch.dict(os.environ, {
                "MJOBS_DATABASE_URL": database_url,
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_OUTPUT_DIR": str(self.root),
                "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            }))
            tick = scheduler_tick(self.store, _Heartbeat(), at=at, interval_seconds=5)
            self.assertEqual(tick["saved_searches"]["scheduled"], [])
            self.assertEqual([row["source_id"] for row in tick["scheduled"]], [source_id])
            parent_id = tick["scheduled"][0]["operation_id"]
            self.assertEqual(parent_id, identity(
                "operation-task", "DISCOVER", f"collect:{source_id}:initial",
            ))
            repeat_tick = scheduler_tick(
                self.store, _Heartbeat(), at=at, interval_seconds=5,
            )
            self.assertEqual(repeat_tick["scheduled"], [])
            with self.store.engine.connect() as connection:
                parent = connection.execute(select(m.operations).where(
                    m.operations.c.id == parent_id)).mappings().one()
            self.assertEqual(
                (parent["kind"], parent["entity_id"], parent["state"]),
                ("DISCOVER", "fixture", "QUEUED"),
            )
            self.assertEqual(parent["params"]["scheduler"], "source-policy-v1")
            self.assertEqual(parent["params"]["profile_ids"], ["fixture"])
            expected_request_id = identity(
                "source-policy-parent-request-v1",
                source_id, "initial", "fixture", profile_version,
            )
            self.assertEqual(parent["params"].get("profile_version"), profile_version)
            self.assertEqual(parent["params"].get("request_id"), expected_request_id)

            first_dispatch = dispatch_pending(self.store, "redis://fixture/0")
            self.assertEqual(first_dispatch, {"status": "DISPATCHED", "count": 1})
            parent_job = _DISPATCHED[0]
            self.assertEqual(parent_job[:3], (
                "mjobs-discovery", "workers.tasks.execute_operation", (parent_id,),
            ))
            self.assertEqual(parent_job[3]["job_id"], parent_id)
            self.assertEqual(execute_operation(*parent_job[2])["status"], "COMPLETED")
            self.assertEqual(requests, [("GET", "remotive.com", "/api/remote-jobs")])
            with self.store.engine.connect() as connection:
                parent_after_worker = connection.execute(select(m.operations).where(
                    m.operations.c.id == parent_id)).mappings().one()
            self.assertEqual(
                (parent_after_worker["kind"], parent_after_worker["state"]),
                ("DISCOVER", "COMPLETED"),
            )
            self.assertEqual(scheduler_tick(
                self.store, _Heartbeat(), at=at, interval_seconds=5,
            )["scheduled"], [])

            reopened = Store(database_url)
            self.addCleanup(reopened.engine.dispose)
            current_profile = reopened.profile("fixture")
            self.assertEqual(current_profile["version"], profile_version)
            with reopened.engine.connect() as connection:
                posting = connection.execute(select(
                    m.jobs.c.id.label("job_id"), m.jobs.c.company_id,
                    m.jobs.c.attributes.label("job_attributes"),
                    m.matches.c.score, m.posting_value_candidates.c.id.label("candidate_id"),
                    m.posting_value_candidates.c.normalized,
                    m.posting_value_candidates.c.application_url,
                    m.posting_snapshots.c.raw, m.posting_snapshots.c.sha256,
                ).select_from(
                    m.jobs
                    .join(m.postings, m.postings.c.job_id == m.jobs.c.id)
                    .join(m.posting_snapshots,
                          m.posting_snapshots.c.posting_id == m.postings.c.id)
                    .join(m.posting_value_candidates,
                          m.posting_value_candidates.c.posting_id == m.postings.c.id)
                    .join(m.matches, m.matches.c.job_id == m.jobs.c.id)
                ).where(
                    m.jobs.c.title == expected_raw["title"],
                    m.matches.c.profile_id == "fixture",
                    m.matches.c.profile_version == current_profile["version"],
                    m.posting_value_candidates.c.normalized["attributes"]["source_id"].as_string()
                    == source_id,
                )).mappings().one()
                request = connection.execute(select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.trigger_job_id == posting["job_id"]
                )).mappings().one_or_none()
                parent_after_reopen = connection.execute(select(m.operations).where(
                    m.operations.c.id == parent_id)).mappings().one()

            selected_candidate_id = (posting["job_attributes"].get("source_resolution") or {}).get(
                "selected_candidate_id")
            self.assertEqual(posting["normalized"]["attributes"]["company_name"], "Acme Cloud")
            self.assertEqual(posting["normalized"]["attributes"]["source_id"], source_id)
            self.assertEqual(selected_candidate_id, posting["candidate_id"])
            self.assertGreaterEqual(posting["score"], 60)
            self.assertEqual(posting["raw"], expected_raw)
            self.assertIsNotNone(
                request,
                "the selected current-profile posting should retain its review request",
            )
            self.assertEqual(request["candidate_id"], selected_candidate_id)
            self.assertEqual(request["profile_id"], current_profile["id"])
            self.assertEqual(request["profile_version"], current_profile["version"])
            self.assertEqual(request["company_id"], posting["company_id"])
            parent_request_id = parent_after_reopen["params"].get("request_id")
            self.assertRegex(
                parent_request_id or "", r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
                "source-policy scheduler must bind a request ID for V2 parent proof",
            )
            self.assertEqual(
                parent_after_reopen["params"]["profile_version"],
                current_profile["version"],
            )
            self.assertEqual(parent_request_id, expected_request_id)

            evidence = request["domain_evidence"]
            self.assertTrue(
                evidence,
                "the scheduler-created parent must carry request_id before V2 proof can be bound",
            )
            pending = evidence[0]
            binding = pending["binding"]
            normalized = dict(posting["normalized"], application_url=posting["application_url"])
            verification_policy = verification_policy_snapshot(current_profile)
            self.assertEqual(pending["schema"], "AGGREGATOR_BOOTSTRAP_PENDING_V2")
            self.assertEqual(binding["candidate_id"], selected_candidate_id)
            self.assertEqual(binding["trigger_job_id"], posting["job_id"])
            self.assertEqual(binding["profile_id"], current_profile["id"])
            self.assertEqual(binding["profile_version"], current_profile["version"])
            self.assertEqual(binding["parent_operation_id"], parent_id)
            self.assertEqual(
                binding["parent_operation_attempt"],
                parent_after_reopen["attempt_count"],
            )
            self.assertEqual(
                binding["parent_request_id"],
                parent_after_reopen["params"]["request_id"],
            )
            self.assertEqual(binding["raw_sha256"], posting["sha256"])
            self.assertEqual(
                binding["normalized_sha256"],
                canonical_digest(normalized_projection(normalized)),
            )
            self.assertEqual(binding["verification_policy"], verification_policy)
            self.assertEqual(
                binding["verification_policy_sha256"],
                canonical_digest(verification_policy),
            )
            self.assertEqual(pending["hint"], extract_bootstrap_hint(expected_raw, normalized))
            self.assertEqual(pending["sha256"], canonical_digest({
                key: value for key, value in pending.items() if key != "sha256"
            }))

            with self.store.engine.connect() as connection:
                child_ids = list(connection.execute(select(m.operations.c.id).where(
                    m.operations.c.kind == "COMPANY_DISCOVER",
                    m.operations.c.state == "QUEUED",
                )).scalars())
            self.assertEqual(
                len(child_ids), 1,
                "ordinary collection should stage one guarded child",
            )
            with self.store.engine.connect() as connection:
                child_before_dispatch = connection.execute(select(m.operations).where(
                    m.operations.c.id == child_ids[0])).mappings().one()
            self.assertEqual(
                (child_before_dispatch["kind"], child_before_dispatch["state"]),
                ("COMPANY_DISCOVER", "QUEUED"),
            )
            child_dispatch = dispatch_pending(self.store, "redis://fixture/0")
            self.assertEqual(child_dispatch, {"status": "DISPATCHED", "count": 1})
            child_job = _DISPATCHED[-1]
            self.assertEqual(child_job[:3], (
                "mjobs-company-discovery", "workers.tasks.execute_operation", (child_ids[0],),
            ))
            self.assertEqual(child_job[3]["job_id"], child_ids[0])
            with self.store.engine.connect() as connection:
                child_after_dispatch = connection.execute(select(m.operations).where(
                    m.operations.c.id == child_ids[0])).mappings().one()
            self.assertEqual(
                (child_after_dispatch["kind"], child_after_dispatch["state"]),
                ("COMPANY_DISCOVER", "QUEUED"),
            )
            self.assertEqual(
                child_after_dispatch["params"]["discovery_request_id"],
                request["id"],
            )
            self.assertEqual(
                child_after_dispatch["params"]["aggregator_bootstrap_pending_sha256"],
                pending["sha256"],
            )

        with reopened.engine.connect() as connection:
            child = connection.execute(select(m.operations).where(
                m.operations.c.id == child_ids[0])).mappings().one()
            watched_sources = connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == posting["company_id"],
                m.company_sources.c.collector_source_id == source_id,
            )).mappings().all()
            watched_monitoring = connection.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == watched_sources[0]["id"],
            )).mappings().all() if watched_sources else []
            automatic_monitoring = connection.execute(
                select(m.company_source_monitoring.c.source_id)
                .join(m.company_sources,
                      m.company_sources.c.id == m.company_source_monitoring.c.source_id)
                .where(m.company_sources.c.company_id == posting["company_id"],
                       m.company_sources.c.discovered_automatically.is_(True))).all()
        self.assertEqual(request["authorization"], "AGGREGATOR_BOOTSTRAP_PENDING")
        self.assertEqual(child["state"], "QUEUED")
        self.assertEqual(len(watched_sources), 1)
        watched_source = watched_sources[0]
        self.assertEqual(watched_source["provider"], "remotive")
        self.assertEqual(watched_source["collector_source_id"], source_id)
        self.assertEqual(watched_source["origin"], "USER_WATCHED")
        self.assertFalse(watched_source["discovered_automatically"])
        self.assertEqual(
            watched_monitoring, [],
            "the watched Remotive source is not employer monitoring authority",
        )
        self.assertEqual(
            automatic_monitoring, [],
            "pending aggregator evidence cannot create monitored automatic employer sources",
        )
        self.assertEqual(
            reopened.profile("fixture")["preferences"]["company_discovery"]
            ["employer_verification"]["mode"],
            "GREENHOUSE_RECIPROCAL_V1",
        )

    def test_missing_current_snapshot_keeps_ordinary_collection_unbound(self):
        self._add_search_profile()
        secondary = self._add_secondary_profile()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.profiles).where(
                m.profiles.c.id == "fixture").values(version="f" * 64))
        with ExitStack() as traps:
            self._install_external_io_traps(traps)
            traps.enter_context(patch(
                "services.discovery.scheduler._source_profile_ids",
                return_value=["fixture", secondary],
            ))
            tick = scheduler_tick(
                self.store, _Heartbeat(),
                at=datetime.now(timezone.utc), interval_seconds=5,
            )
        self.assertEqual(tick["saved_searches"]["scheduled"], [])
        self.assertEqual([row["source_id"] for row in tick["scheduled"]], [self.source_id])
        operation_id = tick["scheduled"][0]["operation_id"]
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
        self.assertEqual(operation["entity_id"], "fixture")
        self.assertEqual(operation["params"]["scheduler"], "source-policy-v1")
        self.assertEqual(operation["params"]["profile_ids"], ["fixture", secondary])
        self.assertNotIn("profile_version", operation["params"])
        self.assertNotIn("request_id", operation["params"])

    def test_stale_same_window_due_tick_keeps_original_outbox_without_second_parent(self):
        self._add_search_profile()
        at = datetime.now(timezone.utc)
        original_version = self.store.profile("fixture")["version"]
        with self.store.engine.connect() as connection:
            source = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == self.source_id)).mappings().one()
        self.assertLessEqual(
            source_due_at(source), at,
            "the repeated tick source remains due",
        )
        with ExitStack() as traps:
            self._install_external_io_traps(traps)
            first = scheduler_tick(
                self.store, _Heartbeat(), at=at, interval_seconds=5,
            )
            parent_id = first["scheduled"][0]["operation_id"]
            with self.store.engine.connect() as connection:
                original_parent = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == parent_id)).mappings().one())
            with self.store.engine.begin() as connection:
                connection.execute(update(m.profiles).where(
                    m.profiles.c.id == "fixture").values(version="e" * 64))
            second = scheduler_tick(
                self.store, _Heartbeat(), at=at, interval_seconds=5,
            )
        self.assertEqual(second["scheduled"], [])
        self.assertIn(
            {"source_id": self.source_id, "reason": "ACTIVE_OPERATION"},
            second["skipped"],
        )
        with self.store.engine.connect() as connection:
            operation_ids = list(connection.execute(
                select(m.operations.c.id)).scalars())
            parent = connection.execute(select(m.operations).where(
                m.operations.c.id == parent_id)).mappings().one()
        self.assertEqual(operation_ids, [parent_id])
        self.assertEqual(dict(parent), original_parent)
        self.assertEqual(parent["id"], identity(
            "operation-task", "DISCOVER",
            f"collect:{self.source_id}:initial",
        ))
        with self.store.engine.connect() as connection:
            current_version = connection.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == "fixture")).scalar_one()
        self.assertEqual(parent["params"]["profile_version"], original_version)
        self.assertNotEqual(parent["params"]["profile_version"], current_version)
        self.assertEqual(parent["params"]["request_id"], identity(
            "source-policy-parent-request-v1",
            self.source_id, "initial", "fixture", original_version,
        ))

    def test_foreign_or_ambiguous_primary_does_not_enqueue_or_switch_to_valid_profile(self):
        self._add_search_profile()
        secondary = self._add_secondary_profile()
        selections = (
            ["0-foreign-profile", "fixture"],
            [secondary, "fixture"],
        )
        for selected in selections:
            with self.subTest(selected=selected), ExitStack() as traps:
                self._install_external_io_traps(traps)
                traps.enter_context(patch(
                    "services.discovery.scheduler._source_profile_ids",
                    return_value=selected,
                ))
                tick = scheduler_tick(
                    self.store, _Heartbeat(),
                    at=datetime.now(timezone.utc), interval_seconds=5,
                )
                self.assertEqual(tick["scheduled"], [])
                expected_reason = (
                    "FOREIGN_PRIMARY_PROFILE"
                    if selected[0] == "0-foreign-profile"
                    else "AMBIGUOUS_PRIMARY_PROFILE"
                )
                self.assertIn(
                    {"source_id": self.source_id, "reason": expected_reason},
                    tick["skipped"],
                )
                with self.store.engine.connect() as connection:
                    self.assertEqual(list(connection.execute(
                        select(m.operations.c.id)).scalars()), [])


if __name__ == "__main__":
    unittest.main()
