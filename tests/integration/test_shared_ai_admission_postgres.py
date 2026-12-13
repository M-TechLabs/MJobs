"""Real PostgreSQL arbitration proofs for shared AI admission (opt-in only).

Set MJOBS_SHARED_ADMISSION_POSTGRES_URL to an explicitly disposable loopback
mjobs_test database to run these tests. No provider transport is involved.
"""
from __future__ import annotations

import os
from pathlib import Path
import time
import unittest
from threading import Event
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from unittest.mock import patch

from fixtures.postgres_ci_template import disposable_url
from services.ai.shared_admission import (
    AdmissionLimitScope,
    SharedAdmissionRejected,
    SharedAdmissionUnavailableError,
)
from services.ai.shared_admission_store import (
    SQLAlchemySharedAdmissionAuthority,
    _digest,
    _leases,
    _lease_scopes,
    _rates,
    _scope,
)


POSTGRES_URL = os.environ.get("MJOBS_SHARED_ADMISSION_POSTGRES_URL")
WINDOW_SECONDS = 1_000_000_000.0
ROOT = Path(__file__).resolve().parents[2]
PREVIOUS_REVISION = "20261212sc01"
ADMISSION_REVISION = "20261213ai01"


@unittest.skipUnless(
    POSTGRES_URL,
    "Set MJOBS_SHARED_ADMISSION_POSTGRES_URL to a disposable loopback mjobs_test database",
)
class SharedAIAdmissionPostgreSQLTests(unittest.TestCase):
    """Two independently pooled authorities arbitrate in a private schema."""

    def setUp(self):
        base = disposable_url(POSTGRES_URL)
        self.schema = "mjobs_admission_" + uuid4().hex
        self.schema_created = False
        self.admin = create_engine(base, hide_parameters=True, pool_pre_ping=True)
        self.engine_a = None
        self.engine_b = None
        self.addCleanup(self._cleanup)

        with self.admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.schema_created = True
        scoped = base.update_query_dict({
            "options": f"-csearch_path={self.schema} -clock_timeout=5000 -cstatement_timeout=30000",
        }).render_as_string(hide_password=False)
        # Distinct SQLAlchemy engines and pools must still observe one ledger.
        self.engine_a = create_engine(scoped, hide_parameters=True, pool_pre_ping=True)
        self.engine_b = create_engine(scoped, hide_parameters=True, pool_pre_ping=True)
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "migrations"))
        config.set_main_option("sqlalchemy.url", scoped.replace("%", "%%"))
        # Model an existing installation at sc01, then apply the real migration
        # under this test's isolated schema search_path.
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": scoped}):
            command.stamp(config, PREVIOUS_REVISION)
            command.upgrade(config, ADMISSION_REVISION)
        self.authority_a = SQLAlchemySharedAdmissionAuthority(self.engine_a)
        self.authority_b = SQLAlchemySharedAdmissionAuthority(self.engine_b)

    def _cleanup(self):
        # Dispose every pool before dropping only the schema this instance made.
        for engine in (self.engine_a, self.engine_b):
            if engine is not None:
                engine.dispose()
        try:
            if self.schema_created:
                with self.admin.begin() as connection:
                    connection.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
                self.schema_created = False
        finally:
            self.admin.dispose()

    @staticmethod
    def limits(*, workspace_concurrency=4, provider_concurrency=4,
               workspace_rate=None, provider_rate=None):
        return (
            AdmissionLimitScope("workspace", workspace_concurrency, workspace_rate),
            AdmissionLimitScope("provider", provider_concurrency, provider_rate),
        )

    def acquire(self, authority, token, *, provider="openai-compatible", workspace="workspace-a",
                limits=None, timeout=0.0, lease_seconds=30.0, cancellation_event=None):
        return authority.acquire(
            workspace_id=workspace,
            provider=provider,
            owner_token=token,
            timeout_seconds=timeout,
            lease_seconds=lease_seconds,
            limits=limits or self.limits(),
            rate_window_seconds=WINDOW_SECONDS,
            cancellation_event=cancellation_event,
        )

    def test_independent_engines_enforce_workspace_and_provider_concurrency(self):
        workspace_limited = self.limits(workspace_concurrency=1, provider_concurrency=3)
        held = self.acquire(self.authority_a, "workspace-holder", provider="openai-compatible",
                            limits=workspace_limited)
        with self.assertRaises(SharedAdmissionRejected) as workspace_error:
            self.acquire(self.authority_b, "workspace-denied", provider="ollama",
                         limits=workspace_limited)
        self.assertEqual(workspace_error.exception.kind, "concurrency")
        self.assertIsNone(self._lease_state("workspace-denied"))
        held.release()

        provider_limited = self.limits(workspace_concurrency=3, provider_concurrency=1)
        held = self.acquire(self.authority_a, "provider-holder", limits=provider_limited)
        with self.assertRaises(SharedAdmissionRejected) as provider_error:
            self.acquire(self.authority_b, "provider-denied", limits=provider_limited)
        self.assertEqual(provider_error.exception.kind, "concurrency")
        self.assertIsNone(self._lease_state("provider-denied"))
        held.release()

    def test_migrated_authority_refuses_before_provider_then_reacquires_after_owner_release(self):
        limits = self.limits(workspace_concurrency=1, provider_concurrency=1)
        owner = self.acquire(self.authority_a, "migration-owner", limits=limits)

        # Admission refusal is decided by the shared ledger; no provider object
        # or transport participates in this oracle.
        with self.assertRaises(SharedAdmissionRejected) as rejected:
            self.acquire(self.authority_b, "migration-refused", limits=limits)
        self.assertEqual(rejected.exception.kind, "concurrency")
        self.assertIsNone(self._lease_state("migration-refused"))

        owner.release()
        replacement = self.acquire(self.authority_b, "migration-replacement", limits=limits)
        self.assertEqual(self._lease_state("migration-owner"), "released")
        self.assertEqual(self._lease_state("migration-replacement"), "active")
        replacement.release()

    def test_rate_refusal_rolls_back_workspace_reservation_atomically(self):
        limits = self.limits(workspace_rate=3, provider_rate=1)
        dispatched = self.acquire(self.authority_a, "rate-dispatched", limits=limits)
        dispatched.mark_dispatched()

        with self.assertRaises(SharedAdmissionRejected) as rejected:
            self.acquire(self.authority_b, "rate-denied", limits=limits)
        self.assertEqual(rejected.exception.kind, "rate")
        self.assertIsNone(self._lease_state("rate-denied"))

        # The workspace rate row is processed before provider refusal. Its
        # attempted reservation must have rolled back with the denied request.
        workspace_key = self._rate_row("rate-dispatched", "workspace")
        self.assertEqual((workspace_key["reserved"], workspace_key["dispatched"]), (0, 1))

    def test_cancellation_releases_reserved_rate_and_stale_owner_is_fenced(self):
        limits = self.limits(workspace_rate=3, provider_rate=3)
        cancelled = Event()
        cancelled.set()
        with self.assertRaises(SharedAdmissionUnavailableError):
            self.acquire(self.authority_a, "cancel-before-admission", limits=limits,
                         cancellation_event=cancelled)
        self.assertIsNone(self._lease_state("cancel-before-admission"))

        lease = self.acquire(self.authority_a, "cancelled-owner", limits=limits)
        lease.release()
        self.assertEqual(self._lease_state("cancelled-owner"), "released")
        with self.assertRaises(SharedAdmissionUnavailableError):
            lease.mark_dispatched()
        for scope in ("workspace", "provider"):
            row = self._rate_row("cancelled-owner", scope)
            self.assertEqual((row["reserved"], row["dispatched"]), (0, 0))

        # Expiry/recovery retires an undispatched owner; neither stale dispatch
        # nor stale release can reclaim its authority.
        stale = self.acquire(self.authority_a, "expired-owner", limits=limits)
        with self.engine_a.begin() as connection:
            connection.execute(_leases.update().where(
                _leases.c.owner_token == "expired-owner"
            ).values(expires_at=0))
        replacement = self.acquire(self.authority_b, "replacement-owner", limits=limits)
        with self.assertRaises(SharedAdmissionUnavailableError):
            stale.mark_dispatched()
        with self.assertRaises(SharedAdmissionUnavailableError):
            stale.release()
        replacement.release()

    def test_expired_pre_dispatch_recovers_but_expired_dispatched_stays_concurrent(self):
        limits = self.limits(workspace_concurrency=1, provider_concurrency=1,
                             workspace_rate=4, provider_rate=4)
        reserved = self.acquire(self.authority_a, "pre-dispatch-expired", limits=limits)
        with self.engine_a.begin() as connection:
            connection.execute(_leases.update().where(
                _leases.c.owner_token == "pre-dispatch-expired"
            ).values(expires_at=0))
        replacement = self.acquire(self.authority_b, "pre-dispatch-replacement", limits=limits)
        self.assertEqual(self._lease_state("pre-dispatch-expired"), "expired")
        self.assertEqual(self._lease_state("pre-dispatch-replacement"), "active")
        # Acquiring the replacement proves that the expired pre-dispatch owner
        # no longer consumes concurrency. Its new reservation can share the
        # same aggregate rate row, so assert refunds only after it is released.
        replacement.release()
        for scope in ("workspace", "provider"):
            for token in ("pre-dispatch-expired", "pre-dispatch-replacement"):
                row = self._rate_row(token, scope)
                self.assertEqual((row["reserved"], row["dispatched"]), (0, 0))
        with self.assertRaises(SharedAdmissionUnavailableError):
            reserved.mark_dispatched()

        dispatched = self.acquire(self.authority_a, "still-dispatched", limits=limits)
        dispatched.mark_dispatched()
        with self.engine_a.begin() as connection:
            connection.execute(_leases.update().where(
                _leases.c.owner_token == "still-dispatched"
            ).values(expires_at=0))
        with self.assertRaises(SharedAdmissionRejected) as blocked:
            self.acquire(self.authority_b, "must-not-overlap", limits=limits)
        self.assertEqual(blocked.exception.kind, "concurrency")
        self.assertIsNone(self._lease_state("must-not-overlap"))
        self.assertEqual(self._lease_state("still-dispatched"), "dispatched")

    def test_lock_contention_refuses_within_the_admission_deadline(self):
        self.acquire(self.authority_a, "seed-lock-rows").release()
        blocker = self.admin.connect()
        transaction = blocker.begin()
        try:
            blocker.execute(text(
                f'LOCK TABLE "{self.schema}".ai_admission_scope_locks IN ACCESS EXCLUSIVE MODE'
            ))
            started = time.monotonic()
            with self.assertRaises(SharedAdmissionUnavailableError):
                self.acquire(self.authority_b, "lock-contender", timeout=0.15)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 1.0)
            self.assertIsNone(self._lease_state("lock-contender"))
        finally:
            transaction.rollback()
            blocker.close()
        # The lock timeout is transaction-local and the independent engine recovers.
        self.acquire(self.authority_b, "after-lock-release").release()

    def _lease_state(self, token):
        with self.engine_b.connect() as connection:
            return connection.execute(select(_leases.c.state).where(
                _leases.c.owner_token == token
            )).scalar_one_or_none()

    def _rate_row(self, token, scope_name):
        workspace_key = _digest("workspace:workspace-a")
        provider_key = _digest("provider:openai-compatible")
        limit = AdmissionLimitScope(scope_name, 4, 4)
        scope_key = _scope(workspace_key, limit, provider_key)
        with self.engine_b.connect() as connection:
            window_id = connection.execute(select(_lease_scopes.c.window_id).where(
                _lease_scopes.c.owner_token == token,
                _lease_scopes.c.scope_key == scope_key,
            )).scalar_one_or_none()
            if window_id is None:
                self.fail(f"No admission scope recorded for {token}")
            rows = connection.execute(select(_rates).where(
                _rates.c.scope_key == scope_key,
                _rates.c.window_id == window_id,
            )).mappings().one()
            return rows
