"""Focused SQLite durability checks for the shared admission authority."""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from sqlalchemy import create_engine, select

from services.ai.shared_admission import AdmissionLimitScope, SharedAdmissionRejected, SharedAdmissionUnavailableError
from services.ai.shared_admission_store import (
    SQLAlchemySharedAdmissionAuthority, _lease_scopes, _leases, _rates,
)


LIMITS = (AdmissionLimitScope("workspace", 1, 2), AdmissionLimitScope("provider", 1, 1))


class SQLiteSharedAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.engine = create_engine(
            "sqlite:///" + str(Path(self.directory.name) / "admission.sqlite3"),
            connect_args={"timeout": 5},
        )
        SQLAlchemySharedAdmissionAuthority.create_test_schema(self.engine)
        self.authority = SQLAlchemySharedAdmissionAuthority(self.engine)

    def tearDown(self):
        self.engine.dispose()
        self.directory.cleanup()

    def acquire(self, token, provider="openai"):
        return self.authority.acquire(workspace_id="workspace-fixture", provider=provider,
            owner_token=token, timeout_seconds=0, lease_seconds=5, limits=LIMITS,
            rate_window_seconds=60, cancellation_event=None)

    def test_reserved_rate_token_blocks_then_cancellation_releases(self):
        lease = self.acquire("owner-a")
        with self.assertRaises(SharedAdmissionRejected) as caught:
            self.acquire("owner-b")
        self.assertEqual(caught.exception.kind, "concurrency")
        lease.release()
        lease2 = self.acquire("owner-b")
        lease2.mark_dispatched()
        lease2.release()
        with self.assertRaises(SharedAdmissionRejected) as rate:
            self.acquire("owner-c")
        self.assertEqual(rate.exception.kind, "rate")

    def test_dispatched_lease_keeps_slot_until_release_and_rate_after_release(self):
        lease = self.acquire("owner-a")
        lease.mark_dispatched()
        with self.assertRaises(SharedAdmissionRejected) as caught:
            self.acquire("owner-b")
        self.assertEqual(caught.exception.kind, "concurrency")
        lease.release()
        with self.assertRaises(SharedAdmissionRejected) as rate:
            self.acquire("owner-c")
        self.assertEqual(rate.exception.kind, "rate")

    def test_expired_owner_recovers_capacity_and_stale_token_cannot_dispatch(self):
        lease = self.authority.acquire(workspace_id="workspace-fixture", provider="openai",
            owner_token="stale-owner", timeout_seconds=0, lease_seconds=0.05, limits=LIMITS,
            rate_window_seconds=60, cancellation_event=None)
        time.sleep(0.08)
        recovered = self.acquire("new-owner")
        with self.assertRaises(SharedAdmissionUnavailableError):
            lease.mark_dispatched()
        recovered.release()
        with self.assertRaises(SharedAdmissionUnavailableError):
            lease.release()

    def test_owner_tokens_are_never_reusable(self):
        lease = self.acquire("unique-owner")
        lease.release()
        with self.assertRaises(SharedAdmissionUnavailableError):
            self.acquire("unique-owner")

    def test_concurrent_connections_serialize_workspace_and_provider_limits(self):
        barrier = threading.Barrier(3)
        outcomes = []
        leases = []
        lock = threading.Lock()

        def claim(provider, owner):
            barrier.wait(timeout=3)
            try:
                lease = self.authority.acquire(workspace_id="workspace-fixture", provider=provider,
                    owner_token=owner, timeout_seconds=0, lease_seconds=5, limits=LIMITS,
                    rate_window_seconds=60, cancellation_event=None)
                result = "accepted"
                with lock:
                    leases.append(lease)
            except SharedAdmissionRejected:
                result = "rejected"
            with lock:
                outcomes.append(result)

        workers = [threading.Thread(target=claim, args=(provider, owner))
                   for provider, owner in (("openai", "thread-a"), ("ollama", "thread-b"))]
        for worker in workers:
            worker.start()
        barrier.wait(timeout=3)
        for worker in workers:
            worker.join(timeout=5)
        self.assertEqual(sorted(outcomes), ["accepted", "rejected"])
        for lease in leases:
            lease.release()

    def test_ledger_contains_only_hashes_tokens_and_rate_state(self):
        lease = self.acquire("opaque-token")
        lease.release()
        with self.engine.connect() as connection:
            scopes = connection.execute(select(_lease_scopes.c.scope_key)).scalars().all()
            row = connection.execute(select(_leases)).mappings().one()
            rate = connection.execute(select(_rates)).mappings().all()
        self.assertTrue(all(len(scope) == 64 for scope in scopes))
        self.assertNotIn("workspace-fixture", repr(row))
        self.assertEqual(row["owner_token"], "opaque-token")
        self.assertEqual(len(rate), 2)


if __name__ == "__main__":
    unittest.main()
