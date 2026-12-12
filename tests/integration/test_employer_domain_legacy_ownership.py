"""MJ-REQ-060: legacy Unicode/IDNA domain ownership compatibility over SQLite reopen."""
import tempfile
import unittest
from pathlib import Path

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.domains import (
    lock_domain_evidence,
    normalize_domain,
    record_company_domain,
    resolve_verified_company_domain,
)
from services.company_discovery.public_resolution import resolve_public_company
from services.company_discovery.public_client import PublicFetchError


class EmployerDomainLegacyOwnershipTests(unittest.TestCase):
    def _seed_legacy_unicode_owner(self, db_url):
        store = Store(db_url)
        try:
            store.migrate()
            with store.engine.begin() as connection:
                for company_id, name in (("owner-a", "Muenchen GmbH"), ("owner-b", "Impostor Corp")):
                    upsert(connection, m.companies, {"id": company_id, "name": name, "domain": ""})
                upsert(connection, m.company_domains, {
                    "id": identity("owner-a", "münchen.example"),
                    "company_id": "owner-a",
                    "domain": "münchen.example",
                    "confidence": 0.99,
                    "verified": True,
                    "verification_method": "FIRST_PARTY_JOB_LINK",
                    "first_seen_at": "2026-10-01T00:00:00Z",
                    "last_verified_at": "2026-10-01T00:00:00Z",
                    "evidence": ["legacy verified unicode record"],
                })
        finally:
            store.engine.dispose()

    def test_legacy_unicode_row_preserves_owner_and_spelling_across_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            db_url = f"sqlite:///{(Path(directory) / 'legacy_domains.db').as_posix()}"
            self._seed_legacy_unicode_owner(db_url)

            reopened = Store(db_url)
            try:
                self.assertEqual(normalize_domain("https://www.münchen.example/jobs"), "münchen.example")
                self.assertEqual(normalize_domain("https://xn--mnchen-3ya.example/jobs"), "xn--mnchen-3ya.example")

                # Same-owner replay via Unicode and Punycode updates the original row in place.
                unicode_replay = record_company_domain(
                    reopened, "owner-a", "https://www.münchen.example/careers",
                    "FIRST_PARTY_JOB_LINK", ["unicode replay"],
                )
                punycode_replay = record_company_domain(
                    reopened, "owner-a", "https://xn--mnchen-3ya.example/careers",
                    "ATS_COMPANY_METADATA", ["punycode replay"],
                )
                downgrade_attempt = record_company_domain(
                    reopened, "owner-a", "https://xn--mnchen-3ya.example/careers",
                    "PUBLIC_METADATA", ["weaker observation"],
                )

                expected_id = identity("owner-a", "münchen.example")
                for row in (unicode_replay, punycode_replay, downgrade_attempt):
                    self.assertEqual(row["id"], expected_id)
                    self.assertEqual(row["domain"], "münchen.example")
                    self.assertTrue(row["verified"])

                self.assertEqual(
                    punycode_replay["evidence"],
                    ["legacy verified unicode record", "unicode replay", "punycode replay"],
                )

                # Other-owner lookup via either spelling sees owner-a's existing lock row.
                with reopened.engine.begin() as connection:
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                    for probe in ("https://münchen.example/", "https://xn--mnchen-3ya.example/"):
                        rows = lock_domain_evidence(connection, probe)
                        self.assertEqual(len(rows), 1)
                        self.assertEqual(rows[0]["company_id"], "owner-a")
                        self.assertTrue(any(row["company_id"] != "owner-b" for row in rows))
            finally:
                reopened.engine.dispose()

            verified_after_reopen = Store(db_url)
            try:
                with verified_after_reopen.engine.connect() as connection:
                    all_rows = list(connection.execute(m.company_domains.select()).mappings())
                self.assertEqual(len(all_rows), 1)
                self.assertEqual(all_rows[0]["id"], identity("owner-a", "münchen.example"))
                self.assertEqual(all_rows[0]["domain"], "münchen.example")

                resolved = resolve_verified_company_domain(verified_after_reopen, "owner-a")
                self.assertEqual(resolved["status"], "VERIFIED")
                self.assertEqual(resolved["domain"], "münchen.example")
            finally:
                verified_after_reopen.engine.dispose()

    def test_duplicate_equivalent_owner_rows_fail_closed_as_ambiguous(self):
        with tempfile.TemporaryDirectory() as directory:
            db_url = f"sqlite:///{(Path(directory) / 'ambiguous_domains.db').as_posix()}"
            self._seed_legacy_unicode_owner(db_url)

            store = Store(db_url)
            try:
                with store.engine.begin() as connection:
                    upsert(connection, m.company_domains, {
                        "id": identity("owner-a", "xn--mnchen-3ya.example"),
                        "company_id": "owner-a",
                        "domain": "xn--mnchen-3ya.example",
                        "confidence": 0.99,
                        "verified": True,
                        "verification_method": "FIRST_PARTY_JOB_LINK",
                        "first_seen_at": "2026-10-02T00:00:00Z",
                        "last_verified_at": "2026-10-02T00:00:00Z",
                        "evidence": ["duplicate punycode row"],
                    })
                with self.assertRaisesRegex(ValueError, "COMPANY_DOMAIN_AMBIGUOUS"):
                    record_company_domain(
                        store, "owner-a", "münchen.example", "FIRST_PARTY_JOB_LINK", ["replay"],
                    )
            finally:
                store.engine.dispose()

    def test_equivalent_spellings_preserve_distinct_company_evidence_across_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            db_url = f"sqlite:///{(Path(directory) / 'distinct_owners.db').as_posix()}"
            self._seed_legacy_unicode_owner(db_url)

            store = Store(db_url)
            try:
                # A second company may independently record the same canonical host,
                # as with plain ASCII domains; equivalent spellings must not merge owners.
                unicode_row = record_company_domain(
                    store, "owner-b", "https://www.münchen.example/jobs",
                    "FIRST_PARTY_JOB_LINK", ["second owner Unicode evidence"],
                )
                punycode_row = record_company_domain(
                    store, "owner-b", "https://xn--mnchen-3ya.example/careers",
                    "ATS_COMPANY_METADATA", ["second owner Punycode evidence"],
                )
                self.assertEqual(unicode_row["id"], punycode_row["id"])
                self.assertEqual(unicode_row["domain"], "münchen.example")
                self.assertEqual(punycode_row["evidence"], [
                    "second owner Unicode evidence", "second owner Punycode evidence",
                ])
            finally:
                store.engine.dispose()

            reopened = Store(db_url)
            try:
                with reopened.engine.connect() as connection:
                    rows = list(connection.execute(m.company_domains.select()).mappings())
                self.assertEqual({row["company_id"] for row in rows}, {"owner-a", "owner-b"})
                self.assertEqual(
                    {row["company_id"]: row["domain"] for row in rows},
                    {"owner-a": "münchen.example", "owner-b": "münchen.example"},
                )
                self.assertEqual(resolve_verified_company_domain(reopened, "owner-b")["status"], "VERIFIED")
            finally:
                reopened.engine.dispose()

    def test_public_resolution_matches_unicode_and_punycode_owner_across_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            db_url = f"sqlite:///{(Path(directory) / 'public_resolution.db').as_posix()}"
            self._seed_legacy_unicode_owner(db_url)

            reopened = Store(db_url)
            try:
                for website in (
                    "https://münchen.example/jobs",
                    "https://xn--mnchen-3ya.example/jobs",
                ):
                    resolved = resolve_public_company(
                        reopened, {"company_name": "Claimed", "company_website": website},
                    )
                    self.assertEqual(resolved["company_id"], "owner-a")
                    self.assertFalse(resolved["is_new"])
            finally:
                reopened.engine.dispose()

    def test_public_resolution_requires_review_for_two_equivalent_verified_owners(self):
        with tempfile.TemporaryDirectory() as directory:
            db_url = f"sqlite:///{(Path(directory) / 'public_conflict.db').as_posix()}"
            self._seed_legacy_unicode_owner(db_url)

            store = Store(db_url)
            try:
                record_company_domain(
                    store, "owner-b", "xn--mnchen-3ya.example",
                    "FIRST_PARTY_JOB_LINK", ["second verified owner"],
                )
            finally:
                store.engine.dispose()

            reopened = Store(db_url)
            try:
                for website in (
                    "https://münchen.example/jobs",
                    "https://xn--mnchen-3ya.example/jobs",
                ):
                    with self.assertRaisesRegex(PublicFetchError, "COMPANY_IDENTITY_REVIEW_REQUIRED"):
                        resolve_public_company(
                            reopened, {"company_name": "Claimed", "company_website": website},
                        )
            finally:
                reopened.engine.dispose()

    def test_unverified_equivalent_owner_does_not_make_public_resolution_ambiguous(self):
        with tempfile.TemporaryDirectory() as directory:
            db_url = f"sqlite:///{(Path(directory) / 'public_unverified.db').as_posix()}"
            self._seed_legacy_unicode_owner(db_url)

            store = Store(db_url)
            try:
                record_company_domain(
                    store, "owner-b", "xn--mnchen-3ya.example",
                    "PUBLIC_METADATA", ["unverified second owner"],
                )
            finally:
                store.engine.dispose()

            reopened = Store(db_url)
            try:
                for website in (
                    "https://münchen.example/jobs",
                    "https://xn--mnchen-3ya.example/jobs",
                ):
                    resolved = resolve_public_company(
                        reopened, {"company_name": "Claimed", "company_website": website},
                    )
                    self.assertEqual(resolved["company_id"], "owner-a")
            finally:
                reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
