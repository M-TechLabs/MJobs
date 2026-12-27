"""Issue #78 / MJ-REQ-077: disjoint ATS migration CLI and projected hook tests."""
import io
import json
import os
import unittest
from unittest.mock import patch

from sqlalchemy import select, update

from cli.ats_source_migration import main as ats_migration_cli_main
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.ats_migration import (
    record_ats_migration_review,
    source_version,
    validate_ats_migration_configuration,
)
from services.company_discovery.monitoring import configure_monitoring
from workers.dispatch import enqueue_operation
from workers.operations import claim
import tests.integration.test_ats_migration_persisted_78 as persisted


LEVER_JOBS = persisted.LEVER_JOBS
LEVER_CAREERS_HTML = persisted.LEVER_CAREERS_HTML


class AtsMigrationCLI78Tests(unittest.TestCase):
    _BASE = persisted.PersistedAtsMigration78Tests
    setUp = _BASE.setUp
    tearDown = _BASE.tearDown
    _enroll_bound_source = _BASE._enroll_bound_source
    _page = _BASE._page
    _board = _BASE._board
    _fail = _BASE._fail
    _operations = _BASE._operations
    _operation_row = _BASE._operation_row
    _claim_rediscovery = _BASE._claim_rediscovery
    _validate_lever = _BASE._validate_lever
    _pending_reviews = _BASE._pending_reviews
    _history_rows = staticmethod(_BASE._history_rows)
    _block_operation = staticmethod(_BASE._block_operation)

    def _run_cli(self, argv, *, db_url, input_fn=input):
        output, errors = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": db_url}):
            rc = ats_migration_cli_main(
                argv, input_fn=input_fn, output=output, errors=errors
            )
        return rc, output.getvalue(), errors.getvalue()

    def _approve_args(self, source_id, source_version_value, proposal_id, digest,
                      operation_id, attempt, *, monitoring_revision=None):
        argv = [
            "approve",
            "--source-id",
            source_id,
            "--source-version",
            source_version_value,
            "--proposal-id",
            proposal_id,
            "--proposal-sha256",
            digest,
            "--operation-id",
            operation_id,
            "--operation-attempt",
            str(attempt),
        ]
        if monitoring_revision is not None:
            argv.extend(["--monitoring-revision", str(monitoring_revision)])
        return argv

    def test_projected_enrollment_hook_list_inspect_confirm_and_approve_after_reopen(self):
        operation_id, attempt = self._claim_rediscovery()
        db_url = self.store.url
        with self.store.engine.connect() as connection:
            previous = dict(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == self.bound["id"]
                    )
                ).mappings().one()
            )
        history = self._history_rows(self.store)
        validation = self._validate_lever()
        # This is the exact minimal call shape projected for the paused
        # ats_enrollment hook: operation_id only; attempt is derived.
        recorded = record_ats_migration_review(
            self.store,
            previous_source_id=self.bound["id"],
            validation=validation,
            operation_id=operation_id,
            detected_evidence=["ATS_PAGE_EVIDENCE"],
        )
        proposal_id = recorded["proposal_id"]
        digest = recorded["proposal_digest"]
        self.assertEqual(
            recorded["payload"]["monitoring_operation_attempt"], attempt
        )
        self.store.engine.dispose()
        self.store = Store(db_url)
        self._block_operation(self.store, operation_id)

        rc, stdout, stderr = self._run_cli(["list", "--limit", "10"], db_url=db_url)
        self.assertEqual(rc, 0, stderr)
        proposals = json.loads(stdout)["proposals"]
        self.assertEqual(len(proposals), 1, proposals)
        listed = proposals[0]
        self.assertEqual(listed["proposal_id"], proposal_id)
        self.assertEqual(listed["proposal_sha256"], digest)
        self.assertEqual(listed["source_id"], previous["id"])
        self.assertEqual(listed["previous_provider"], "greenhouse")
        self.assertEqual(listed["proposed_provider"], "lever")
        self.assertEqual(listed["proposed_tenant"], "global:example")
        self.assertEqual(listed["proposed_endpoint"], validation["endpoint"])
        self.assertIsNone(listed["monitoring_revision"])
        self.assertEqual(listed["operation_id"], operation_id)
        self.assertEqual(listed["operation_attempt"], attempt)
        self.assertEqual(
            listed["inventory_sha256"], validation["inventory_sha256"]
        )

        rc, stdout, stderr = self._run_cli(
            ["inspect", "--source-id", previous["id"], "--proposal-id", proposal_id],
            db_url=db_url,
        )
        self.assertEqual(rc, 0, stderr)
        inspected = json.loads(stdout)
        self.assertEqual(inspected["proposal_id"], proposal_id)
        self.assertEqual(inspected["proposal_sha256"], digest)
        self.assertEqual(inspected["source_version"], source_version(previous))
        rc, stdout, stderr = self._run_cli(
            [
                "inspect",
                "--source-id",
                previous["id"],
                "--proposal-id",
                "missing-proposal",
            ],
            db_url=db_url,
        )
        self.assertEqual(rc, 2)
        self.assertIn("ATS_MIGRATION_PROPOSAL_NOT_FOUND", stderr)

        approve = self._approve_args(
            previous["id"],
            source_version(previous),
            proposal_id,
            digest,
            operation_id,
            attempt,
        )
        rc, stdout, stderr = self._run_cli(
            approve, db_url=db_url, input_fn=lambda _prompt: "no"
        )
        self.assertEqual(rc, 2)
        self.assertIn("ATS_MIGRATION_APPROVAL_NOT_CONFIRMED", stderr)
        stale = list(approve)
        stale[stale.index("--source-version") + 1] = "0" * 64
        rc, stdout, stderr = self._run_cli(
            stale,
            db_url=db_url,
            input_fn=lambda _prompt: f"approve {proposal_id}",
        )
        self.assertEqual(rc, 2)
        self.assertIn("ATS_MIGRATION_EXPECTED_IDENTITY_STALE", stderr)
        with self.store.engine.connect() as connection:
            self.assertEqual(
                len(
                    list(
                        connection.execute(select(m.company_sources)).mappings()
                    )
                ),
                1,
            )
            self.assertTrue(
                connection.execute(
                    select(m.company_sources.c.enabled).where(
                        m.company_sources.c.id == previous["id"]
                    )
                ).scalar_one()
            )

        rc, stdout, stderr = self._run_cli(
            approve,
            db_url=db_url,
            input_fn=lambda _prompt: f"approve {proposal_id}",
        )
        self.assertEqual(rc, 0, stderr)
        lines = stdout.strip().splitlines()
        self.assertGreaterEqual(len(lines), 2, stdout)
        approval = json.loads(lines[-1])
        self.assertEqual(approval["result"], "APPROVED")
        replacement_id = approval["replacement_source_id"]
        self.assertNotEqual(replacement_id, previous["id"])
        self.assertIsNone(approval["monitoring_revision"])

        self.store.engine.dispose()
        self.store = Store(db_url)
        for table_name, rows in history.items():
            with self.store.engine.connect() as connection:
                table = {
                    "jobs": m.jobs,
                    "postings": m.postings,
                    "snapshots": m.posting_snapshots,
                    "routes": m.routes,
                    "observations": m.source_quality_observations,
                }[table_name]
                after = {
                    row["id"]: dict(row)
                    for row in connection.execute(
                        select(table).order_by(table.c.id)
                    ).mappings()
                }
            for row_id, row in rows.items():
                self.assertEqual(after.get(row_id), row)
        with self.store.engine.connect() as connection:
            old_after = dict(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == previous["id"]
                    )
                ).mappings().one()
            )
            replacement = dict(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == replacement_id
                    )
                ).mappings().one()
            )
            collectors = {
                row["id"]: dict(row)
                for row in connection.execute(select(m.job_sources)).mappings()
            }
        self.assertFalse(old_after["enabled"])
        self.assertTrue(replacement["enabled"])
        self.assertEqual(replacement["provider"], "lever")
        self.assertEqual(
            replacement["collector_source_id"],
            identity("lever", "global:example"),
        )
        self.assertFalse(collectors[previous["collector_source_id"]]["enabled"])
        self.assertTrue(
            collectors[replacement["collector_source_id"]]["enabled"]
        )
        rc, stdout, stderr = self._run_cli(
            approve,
            db_url=db_url,
            input_fn=lambda _prompt: f"approve {proposal_id}",
        )
        self.assertEqual(rc, 2)
        self.assertIn("ATS_MIGRATION_ALREADY_APPLIED", stderr)
        rc, stdout, stderr = self._run_cli(["list"], db_url=db_url)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(json.loads(stdout)["proposals"], [])
        rc, stdout, stderr = self._run_cli(
            ["list", "--limit", "0"], db_url=db_url
        )
        self.assertEqual(rc, 2)
        self.assertIn("ATS_MIGRATION_LIST_LIMIT_INVALID", stderr)

    def test_cli_monitored_migration_requires_and_transfers_monitoring_revision(self):
        configure_monitoring(
            self.store,
            self.bound["id"],
            source_version(self.bound),
            0,
            3600,
            rate_limit=40,
            request_timeout=6,
            concurrency=2,
        )
        db_url = self.store.url
        profile = self.store.profile("fixture")
        operation_id = enqueue_operation(
            self.store,
            "COMPANY_DISCOVER",
            "canonical-employer",
            {
                "candidate": {
                    "company_name": "Example Systems",
                    "company_website": self.bound["career_url"],
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "KNOWN_SOURCE_BROKEN",
                "profile_id": "fixture",
                "profile_version": profile["version"],
                "monitoring_source_id": self.bound["id"],
                "monitoring_revision": 1,
                "request_id": "ats-migration-cli-monitored-78",
            },
        )
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.company_source_monitoring)
                .where(
                    m.company_source_monitoring.c.source_id == self.bound["id"]
                )
                .values(rediscovery_operation_id=operation_id)
            )
        claimed = claim(self.store, operation_id)
        self.assertIsNotNone(claimed)
        attempt = claimed["attempt_count"]
        validation = self._validate_lever()
        recorded = record_ats_migration_review(
            self.store,
            previous_source_id=self.bound["id"],
            validation=validation,
            operation_id=operation_id,
        )
        self.store.engine.dispose()
        self.store = Store(db_url)
        self._block_operation(self.store, operation_id)
        rc, stdout, stderr = self._run_cli(["list"], db_url=db_url)
        self.assertEqual(rc, 0, stderr)
        proposal = json.loads(stdout)["proposals"][0]
        self.assertEqual(proposal["monitoring_revision"], 1)
        approve = self._approve_args(
            self.bound["id"],
            recorded["payload"]["source_version"],
            recorded["proposal_id"],
            recorded["proposal_digest"],
            operation_id,
            attempt,
            monitoring_revision=1,
        )
        missing_revision = self._approve_args(
            self.bound["id"],
            recorded["payload"]["source_version"],
            recorded["proposal_id"],
            recorded["proposal_digest"],
            operation_id,
            attempt,
        )
        rc, stdout, stderr = self._run_cli(
            missing_revision,
            db_url=db_url,
            input_fn=lambda _prompt: f'approve {recorded["proposal_id"]}',
        )
        self.assertEqual(rc, 2)
        self.assertIn("ATS_MIGRATION_EXPECTED_IDENTITY_STALE", stderr)
        rc, stdout, stderr = self._run_cli(
            approve,
            db_url=db_url,
            input_fn=lambda _prompt: f'approve {recorded["proposal_id"]}',
        )
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(json.loads(stdout.strip().splitlines()[-1])["monitoring_revision"], 1)
        self.store.engine.dispose()
        self.store = Store(db_url)
        with self.store.engine.connect() as connection:
            monitors = {
                row["source_id"]: dict(row)
                for row in connection.execute(
                    select(m.company_source_monitoring)
                ).mappings()
            }
        self.assertFalse(monitors[self.bound["id"]]["enabled"])
        self.assertEqual(
            monitors[self.bound["id"]]["last_error"], "MONITOR_SOURCE_REPLACED"
        )
        replacement_id = json.loads(stdout.strip().splitlines()[-1])[
            "replacement_source_id"
        ]
        self.assertTrue(monitors[replacement_id]["enabled"])
        self.assertEqual(monitors[replacement_id]["rate_limit"], 40)
        self.assertEqual(monitors[replacement_id]["request_timeout"], 6)


if __name__ == "__main__":
    unittest.main()
