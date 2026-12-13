"""Synthetic ACL-policy controls and a read-only native Windows fixture check."""
import os
from pathlib import Path
import struct
import tempfile
import unittest

from services.documents.private_storage import (
    PrivateStorageError, _parse_acl_ace_sids, _parse_self_relative_descriptor,
    create_private_directory, require_private_directory,
    require_private_file_descriptor, verify_acl_policy,
)
from tests.integration.private_storage_fixture import PrivateTemporaryDirectory


class PrivateDocumentStorageAclPolicyTests(unittest.TestCase):
    USER = b"synthetic-user-sid"
    SYSTEM = b"synthetic-system-sid"
    ADMINS = b"synthetic-admins-sid"
    CREATOR = b"synthetic-creator-owner-sid"
    OTHER = b"synthetic-broad-principal-sid"

    def allowed(self, trustees, *, owner=None, directory=False):
        return verify_acl_policy(
            self.USER if owner is None else owner,
            trustees,
            current_user_sid=self.USER,
            system_sid=self.SYSTEM,
            administrators_sid=self.ADMINS,
            creator_owner_sid=self.CREATOR,
            directory=directory,
        )

    def test_current_user_and_os_maintenance_principals_are_accepted(self):
        trustees = [(0, 0, self.USER), (0, 0, self.SYSTEM), (0, 0, self.ADMINS)]
        self.assertTrue(self.allowed(trustees))

    def test_inherit_only_creator_owner_is_allowed_only_on_directories(self):
        trustees = [(0, 0, self.USER), (0, 0x0B, self.CREATOR)]
        self.assertTrue(self.allowed(trustees, directory=True))
        self.assertFalse(self.allowed(trustees, directory=False))

    def test_broad_missing_owner_deny_and_unknown_grants_fail_closed(self):
        self.assertFalse(self.allowed([(0, 0, self.USER), (0, 0, self.OTHER)]))
        self.assertTrue(self.allowed([(0, 0, self.USER)], owner=self.SYSTEM))
        self.assertTrue(self.allowed([(0, 0, self.USER)], owner=self.ADMINS))
        self.assertFalse(self.allowed([(0, 0, self.USER)], owner=self.OTHER))
        self.assertFalse(self.allowed([(0, 0, self.USER)], owner=b""))
        self.assertFalse(self.allowed([(1, 0, self.USER)]))
        self.assertFalse(self.allowed([(9, 0, self.USER)]))
        self.assertFalse(self.allowed([]))

    @staticmethod
    def acl_with(ace, *, acl_size=None, count=1):
        size = 8 + len(ace) if acl_size is None else acl_size
        return (b"\x02\x00" + struct.pack("<H", size)
                + struct.pack("<H", count) + b"\x00\x00" + ace)

    def bounded_reader(self, acl, reads):
        def read(offset, length):
            self.assertGreaterEqual(offset, 8)
            self.assertGreaterEqual(length, 0)
            self.assertLessEqual(offset + length, len(acl))
            reads.append((offset, length))
            return acl[offset:offset + length]
        return read

    def parse_fixture(self, acl, *, bytes_in_use=None, bytes_free=0, reported_count=1):
        header = acl[:8]
        in_use = len(acl) if bytes_in_use is None else bytes_in_use
        reads = []

        trustees = _parse_acl_ace_sids(
            header, bytes_in_use=in_use, bytes_free=bytes_free,
            reported_count=reported_count, read_range=self.bounded_reader(acl, reads),
        )
        return trustees, reads

    def test_valid_simple_ace_reads_only_bounded_sid_bytes(self):
        sid = b"\x01\x01" + b"\x00" * 6 + b"\x01\x00\x00\x00"
        ace = b"\x00\x00" + struct.pack("<H", 20) + b"\xff\x01\x1f\x00" + sid
        trustees, reads = self.parse_fixture(self.acl_with(ace))
        self.assertEqual(trustees, [(0, 0, sid)])
        self.assertEqual(reads, [(8, 4), (16, 8), (16, len(sid))])

    def test_bad_ace_size_flags_and_count_reject_before_sid_read(self):
        malformed_sizes = (
            b"\x00\x00\x0f\x00" + b"\x00" * 4 + b"\x01\x01" + b"\x00" * 6,
            b"\x00\x00\x40\x00" + b"\x00" * 4 + b"\x01\x01" + b"\x00" * 6,
        )
        for ace in malformed_sizes:
            with self.subTest(ace_size=int.from_bytes(ace[2:4], "little")):
                reads = []
                acl = self.acl_with(ace, acl_size=24)

                with self.assertRaises(PrivateStorageError):
                    _parse_acl_ace_sids(
                        acl[:8], bytes_in_use=len(acl), bytes_free=24 - len(acl),
                        reported_count=1, read_range=self.bounded_reader(acl, reads),
                    )
                self.assertEqual(reads, [(8, 4)])

        bad_flags = b"\x00\x20\x14\x00" + b"\x00" * 4 + b"\x01\x01" + b"\x00" * 10
        acl = self.acl_with(bad_flags, acl_size=28)
        reads = []
        with self.assertRaises(PrivateStorageError):
            _parse_acl_ace_sids(
                acl[:8], bytes_in_use=len(acl), bytes_free=0, reported_count=1,
                read_range=self.bounded_reader(acl, reads),
            )
        self.assertEqual(reads, [(8, 4)])

        valid_short_ace = b"\x00\x00\x14\x00" + b"\x00" * 4 + b"\x01\x01" + b"\x00" * 10
        count_acl = self.acl_with(valid_short_ace)
        reads = []
        with self.assertRaises(PrivateStorageError):
            _parse_acl_ace_sids(
                count_acl[:8], bytes_in_use=len(count_acl), bytes_free=0,
                reported_count=2,
                read_range=self.bounded_reader(count_acl, reads),
            )
        self.assertEqual(reads, [])

        malformed_sid = b"\x00\x00\x14\x00" + b"\x00" * 4 + b"\x01\x0f" + b"\x00" * 6
        sid_acl = self.acl_with(malformed_sid)
        reads = []
        with self.assertRaises(PrivateStorageError):
            _parse_acl_ace_sids(
                sid_acl[:8], bytes_in_use=len(sid_acl), bytes_free=0,
                reported_count=1,
                read_range=self.bounded_reader(sid_acl, reads),
            )
        self.assertEqual(reads, [(8, 4)])

    @staticmethod
    def relative_descriptor(*, owner_offset=20, dacl_offset=32, acl_size=28,
                            ace_count=1, control=0x8004, acl_revision=2,
                            acl_flags=0, owner_count=1):
        owner_sid = b"\x01" + bytes([owner_count]) + b"\x00" * (6 + 4 * owner_count)
        acl = (bytes([acl_revision, acl_flags]) + struct.pack("<H", acl_size)
               + struct.pack("<H", ace_count) + b"\x00\x00"
               + b"\x00\x00\x14\x00" + b"\x00" * 4
               + b"\x01\x01" + b"\x00" * 10)
        total = max(owner_offset + len(owner_sid), dacl_offset + len(acl))
        header = (b"\x01\x00" + struct.pack("<H", control)
                  + struct.pack("<IIII", owner_offset, 0, 0, dacl_offset))
        result = bytearray(total)
        result[:20] = header
        result[owner_offset:owner_offset + len(owner_sid)] = owner_sid
        result[dacl_offset:dacl_offset + len(acl)] = acl
        return bytes(result)

    def test_relative_descriptor_rejects_truncated_owner_acl_flags_and_count(self):
        valid = self.relative_descriptor()
        owner, acl_header, dacl_offset, acl_size = _parse_self_relative_descriptor(valid)
        self.assertEqual(len(owner), 12)
        self.assertEqual(dacl_offset + acl_size, len(valid))
        self.assertEqual(int.from_bytes(acl_header[4:6], "little"), 1)

        short_owner = bytearray(valid)
        struct.pack_into("<I", short_owner, 4, 55)
        short_dacl_header = bytearray(valid)
        struct.pack_into("<I", short_dacl_header, 16, 57)
        oversized_acl = bytearray(valid)
        struct.pack_into("<H", oversized_acl, 34, 100)
        excessive_count = bytearray(valid)
        struct.pack_into("<H", excessive_count, 36, 0xFFFF)
        malformed = (
            valid[:31],  # DACL header is outside the caller-bounded buffer.
            bytes(short_owner),  # Owner SID crosses buffer end.
            bytes(short_dacl_header),  # DACL header crosses buffer end.
            bytes(oversized_acl),  # ACL crosses buffer.
            self.relative_descriptor(acl_flags=1),
            bytes(excessive_count),
        )
        for descriptor in malformed:
            with self.subTest(length=len(descriptor)):
                with self.assertRaisesRegex(PrivateStorageError,
                                            "^DOCUMENT_STORAGE_NOT_PRIVATE$"):
                    _parse_self_relative_descriptor(descriptor)


@unittest.skipUnless(os.name == "nt", "requires native Windows security APIs")
class NativePrivateDocumentAclTests(unittest.TestCase):
    def test_disposable_private_temp_directory_and_empty_file_are_read_only_checked(self):
        temporary = PrivateTemporaryDirectory(prefix="mjobs-private-acl-",
                                              broad_users_read=True)
        try:
            root = Path(temporary.name)
            target = root / "documents"
            create_private_directory(target)
            require_private_directory(target)
            payload = target / "synthetic-empty.txt"
            with payload.open("x+b") as stream:
                # The exact empty file handle is checked before any fixture data
                # is written. The helper must not alter the inherited ACL.
                require_private_file_descriptor(stream.fileno())
                stream.write(b"synthetic only")
        finally:
            temporary.cleanup()

    @unittest.skipUnless(os.name == "nt", "requires native Windows security APIs")
    def test_disposable_broad_grant_is_refused_before_any_fixture_write(self):
        temporary = PrivateTemporaryDirectory(
            prefix="mjobs-broad-acl-", broad_users_read=True)
        try:
            target = Path(temporary.name)
            sentinel = target / "must-not-be-created.txt"
            with self.assertRaisesRegex(PrivateStorageError,
                                        "^DOCUMENT_STORAGE_NOT_PRIVATE$"):
                require_private_directory(target)
            self.assertFalse(sentinel.exists())
        finally:
            temporary.cleanup()
