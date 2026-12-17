"""Synthetic durable receipt recovery for professional contact create and note actions."""
from pathlib import Path
import tempfile
import unittest

from packages.persistence.store import Store, identity
from services.tracking.professional_contacts import (
    add_professional_contact_interaction,
    create_professional_contact,
    delete_professional_contact,
    read_professional_contact_receipt,
)
from tests.integration.test_spine import PROFILE


class ProfessionalContactReceiptTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-contact-receipt-")
        database = Path(self.directory.name) / "contacts.sqlite"
        self.store = Store(f"sqlite:///{database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "fixture-other", "email": "other@example.test"})

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def create(self, request_id="create-action-1"):
        return create_professional_contact(self.store, "fixture", {
            "name": "Synthetic Contact", "role": "Synthetic role",
            "organization": "Example Works", "email": "synthetic@example.test",
            "source_type": "USER_ENTERED", "source_url": "",
            "follow_up_at": None, "follow_up_state": "NONE",
        }, request_id)

    def test_committed_create_receipt_is_opaque_and_profile_scoped(self):
        contact = self.create()
        receipt = read_professional_contact_receipt(self.store, "fixture", "create", "create-action-1")
        self.assertEqual(receipt, {
            "status": "committed", "operation": "create", "profile_id": "fixture",
            "request_id": "create-action-1", "contact_id": contact["id"],
        })
        self.assertNotIn("name", receipt)
        with self.assertRaises(LookupError):
            read_professional_contact_receipt(self.store, "fixture-other", "create", "create-action-1")
        with self.assertRaises(ValueError):
            read_professional_contact_receipt(self.store, "fixture", "update", "create-action-1")

    def test_committed_note_receipt_requires_exact_profile_operation_and_contact(self):
        contact = self.create()
        add_professional_contact_interaction(self.store, "fixture", contact["id"], {
            "kind": "NOTE", "occurred_at": "2026-12-14T12:00:00Z", "text": "Synthetic private note",
        }, "note-action-1")
        receipt = read_professional_contact_receipt(
            self.store, "fixture", "note", "note-action-1", contact["id"])
        self.assertEqual(receipt["contact_id"], contact["id"])
        self.assertEqual(receipt["operation"], "note")
        self.assertEqual(receipt["interaction_id"], identity(
            "professional-contact-interaction", "fixture", contact["id"], "note-action-1"))
        self.assertNotIn("Synthetic private note", str(receipt))
        add_professional_contact_interaction(self.store, "fixture", contact["id"], {
            "kind": "NOTE", "occurred_at": "2026-12-14T12:00:00Z", "text": "Synthetic private note",
        }, "note-action-2")
        second_receipt = read_professional_contact_receipt(
            self.store, "fixture", "note", "note-action-2", contact["id"])
        self.assertNotEqual(receipt["interaction_id"], second_receipt["interaction_id"])
        with self.assertRaises(LookupError):
            read_professional_contact_receipt(
                self.store, "fixture-other", "note", "note-action-1", contact["id"])
        with self.assertRaises(LookupError):
            read_professional_contact_receipt(
                self.store, "fixture", "note", "note-action-1", "different-contact")
        with self.assertRaises(LookupError):
            read_professional_contact_receipt(
                self.store, "fixture", "note", "foreign-request-id", contact["id"])
        delete_professional_contact(self.store, "fixture", contact["id"])
        with self.assertRaises(LookupError):
            read_professional_contact_receipt(
                self.store, "fixture", "note", "note-action-1", contact["id"])

    def test_deleted_contact_keeps_create_outcome_uncertain(self):
        contact = self.create()
        delete_professional_contact(self.store, "fixture", contact["id"])
        with self.assertRaises(LookupError):
            read_professional_contact_receipt(self.store, "fixture", "create", "create-action-1")

    def test_distinct_action_ids_create_distinct_contacts(self):
        first = self.create("create-action-1")
        second = self.create("create-action-2")
        self.assertNotEqual(first["id"], second["id"])
        self.assertNotEqual(
            read_professional_contact_receipt(self.store, "fixture", "create", "create-action-1")["contact_id"],
            read_professional_contact_receipt(self.store, "fixture", "create", "create-action-2")["contact_id"],
        )


if __name__ == "__main__":
    unittest.main()
