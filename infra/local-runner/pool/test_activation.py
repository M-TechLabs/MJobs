"""Composition order and refusals using synthetic authority; no runtime changes."""
import unittest
from dataclasses import asdict
from types import SimpleNamespace

import test_shared_lifecycle as fixtures
from activation import prepare_pool
from lifecycle import Held


class ActivationTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.SharedLifecycleTests()
        fixture.setUp()
        values = asdict(fixture.contract)
        pair = values.pop("shared_pair")
        self.events = []
        self.backend = fixture.backend
        self.backend.recover = lambda: self.events.append("recover") or []
        self.authority = SimpleNamespace(
            activation_contract=lambda **kw: self.events.append("verify") or
            {"contract": values, "shared_pair": pair},
            receipt_digest=lambda value: "a" * 64,
            consume_release=lambda *args: self.events.append("consume"))
        self.inputs = {"now": 100, "main_sha": "2" * 40, "release": {"nonce": "b" * 64}}

    def prepare(self):
        return prepare_pool(adapter=self.backend, inputs=self.inputs,
                            consumption_directory="unused-fixture", stop_at=1000,
                            authority=self.authority)

    def test_release_consumed_before_journal_ownership(self):
        pool = self.prepare()
        self.assertEqual(self.events, ["verify", "consume", "recover"])
        self.assertEqual(pool.contract.main_sha, self.inputs["main_sha"])
        self.assertEqual(self.backend.calls, [])

    def test_failed_verification_or_consumption_never_recovers(self):
        def refuse(*args, **kwargs):
            raise ValueError("private receipt details")
        for method in ("activation_contract", "consume_release"):
            with self.subTest(method=method):
                self.setUp()
                setattr(self.authority, method, refuse)
                with self.assertRaises(Held) as raised:
                    self.prepare()
                self.assertNotIn("private", str(raised.exception))
                self.assertNotIn("recover", self.events)

    def test_current_main_mismatch_refuses_before_consumption(self):
        self.inputs["main_sha"] = "3" * 40
        with self.assertRaises(Held):
            self.prepare()
        self.assertEqual(self.events, ["verify"])
