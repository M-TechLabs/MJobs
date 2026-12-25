"""Workday's bounded upload contract accepts immutable snapshots only."""
import hashlib
import unittest

from services.applications.upload_integrity import (
    MAX_PREPARED_BYTES,
    UploadSnapshot,
    snapshot_bytes,
)
from services.applications.adapters.workday_uploads import preflight_workday_uploads


class WorkdayUploadPreflightTests(unittest.TestCase):
    def snapshot(self, kind="resume", content=b"%PDF-synthetic", **changes):
        values = {
            "kind": kind,
            "document_id": f"synthetic-{kind}",
            "filename": f"{kind}.pdf",
            "media_type": "application/pdf",
            "content": content,
            "expected_sha256": hashlib.sha256(content).hexdigest(),
        }
        values.update(changes)
        return snapshot_bytes(**values)

    def supporting(self, document_id="supporting-a",
                   content=b"Synthetic supporting evidence", **changes):
        values = {
            "kind": "supporting-document",
            "document_id": document_id,
            "filename": "evidence.txt",
            "media_type": "text/plain",
            "content": content,
            "expected_sha256": hashlib.sha256(content).hexdigest(),
        }
        values.update(changes)
        return snapshot_bytes(**values)

    def test_required_resume_returns_digest_only_manifest(self):
        resume = self.snapshot()

        result = preflight_workday_uploads(
            [{"kind": "resume", "required": True, "ambiguous": False}],
            [resume],
        )

        self.assertEqual(result, [resume.manifest()])
        self.assertNotIn("filename", result[0])
        self.assertNotIn("content", result[0])

    def test_optional_cover_letter_may_be_absent(self):
        resume = self.snapshot()
        fields = [
            {"kind": "resume", "required": True, "ambiguous": False},
            {"kind": "cover-letter", "required": False, "ambiguous": False},
        ]
        self.assertEqual(preflight_workday_uploads(fields, [resume]), [resume.manifest()])

    def test_required_and_unmatched_fields_fail_closed(self):
        resume = self.snapshot()
        cases = [
            ([{"kind": "resume", "required": True, "ambiguous": False}], [],
             "WORKDAY_UPLOAD_REQUIRED_MISSING"),
            ([{"kind": "resume", "required": True, "ambiguous": False}],
             [self.snapshot("cover-letter", b"%PDF-letter")], "WORKDAY_UPLOAD_SET_INVALID"),
            ([{"kind": "resume", "required": True, "ambiguous": False}],
             [resume, resume], "WORKDAY_UPLOAD_SET_INVALID"),
        ]
        for fields, snapshots, code in cases:
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, code):
                preflight_workday_uploads(fields, snapshots)

    def test_ambiguous_duplicate_and_unknown_fields_fail_closed(self):
        resume = self.snapshot()
        cases = [
            [{"kind": "resume", "required": True, "ambiguous": True}],
            [{"kind": "supporting-document", "required": True, "ambiguous": True}],
            [
                {"kind": "resume", "required": True, "ambiguous": False},
                {"kind": "resume", "required": False, "ambiguous": False},
            ],
            [
                {"kind": "supporting-document", "required": False, "ambiguous": False},
                {"kind": "supporting-document", "required": True, "ambiguous": False},
            ],
            [{"kind": "other", "required": False, "ambiguous": False}],
        ]
        for fields in cases:
            with self.subTest(fields=fields), self.assertRaisesRegex(
                ValueError, "WORKDAY_UPLOAD_FIELDS_INVALID"
            ):
                preflight_workday_uploads(fields, [resume])

    def test_tampered_or_oversized_snapshot_fails_closed(self):
        valid = self.snapshot()
        tampered = UploadSnapshot(
            kind=valid.kind, document_id=valid.document_id,
            filename=valid.filename, media_type=valid.media_type,
            content=b"%PDF-changed", sha256=valid.sha256,
        )
        oversized_bytes = b"%PDF-" + b"x" * MAX_PREPARED_BYTES
        oversized = UploadSnapshot(
            kind="resume", document_id="synthetic-resume", filename="resume.pdf",
            media_type="application/pdf", content=oversized_bytes,
            sha256=hashlib.sha256(oversized_bytes).hexdigest(),
        )
        fields = [{"kind": "resume", "required": True, "ambiguous": False}]
        for snapshot in (tampered, oversized):
            with self.subTest(size=len(snapshot.content)), self.assertRaisesRegex(
                ValueError, "WORKDAY_UPLOAD_SNAPSHOT_INVALID"
            ):
                preflight_workday_uploads(fields, [snapshot])

    def test_supporting_documents_are_preflighted_in_selected_order(self):
        resume = self.snapshot()
        letter = self.snapshot("cover-letter", b"%PDF-letter")
        first = self.supporting("supporting-a", b"Synthetic first evidence")
        second = self.supporting("supporting-b", b"Synthetic second evidence")
        fields = [
            {"kind": "resume", "required": True, "ambiguous": False},
            {"kind": "cover-letter", "required": True, "ambiguous": False},
            {"kind": "supporting-document", "required": False, "ambiguous": False},
        ]

        result = preflight_workday_uploads(fields, [resume, letter, second, first])

        self.assertEqual(
            [item["kind"] for item in result],
            ["resume", "cover-letter", "supporting-document", "supporting-document"],
        )
        self.assertEqual(
            [item["document_id"] for item in result],
            ["synthetic-resume", "synthetic-cover-letter", "supporting-b", "supporting-a"],
        )
        self.assertEqual(
            [item["sha256"] for item in result],
            [resume.sha256, letter.sha256, second.sha256, first.sha256],
        )
        self.assertTrue(all(set(item) == {
            "kind", "document_id", "size_bytes", "sha256"} for item in result))
        self.assertNotIn("evidence.txt", str(result))
        self.assertNotIn("Synthetic first evidence", str(result))

    def test_supporting_document_slot_is_required_only_when_marked(self):
        resume = self.snapshot()
        letter = self.snapshot("cover-letter", b"%PDF-letter")
        optional = [
            {"kind": "resume", "required": True, "ambiguous": False},
            {"kind": "cover-letter", "required": True, "ambiguous": False},
            {"kind": "supporting-document", "required": False, "ambiguous": False},
        ]
        self.assertEqual(preflight_workday_uploads(optional, [resume, letter]),
                         [resume.manifest(), letter.manifest()])
        required = [dict(field) for field in optional]
        required[2]["required"] = True
        with self.assertRaisesRegex(ValueError, "WORKDAY_UPLOAD_REQUIRED_MISSING"):
            preflight_workday_uploads(required, [resume, letter])

    def test_supporting_documents_fail_closed_on_unmatched_or_invalid_sets(self):
        resume = self.snapshot()
        supporting = self.supporting("supporting-a")
        supporting_fields = [
            {"kind": "resume", "required": True, "ambiguous": False},
            {"kind": "supporting-document", "required": False, "ambiguous": False},
        ]
        cases = [
            ([{"kind": "resume", "required": True, "ambiguous": False}],
             [resume, supporting], "WORKDAY_UPLOAD_SET_INVALID"),
            (supporting_fields,
             [resume, supporting, self.supporting("supporting-a", b"other evidence")],
             "WORKDAY_UPLOAD_SET_INVALID"),
            (supporting_fields,
             [resume] + [self.supporting(f"supporting-{index}") for index in range(6)],
             "WORKDAY_UPLOAD_SET_INVALID"),
        ]
        for fields, snapshots, code in cases:
            with self.subTest(code=code, count=len(snapshots)), self.assertRaisesRegex(
                ValueError, code
            ):
                preflight_workday_uploads(fields, snapshots)

    def test_tampered_or_unsupported_supporting_snapshot_fails_closed(self):
        resume = self.snapshot()
        valid = self.supporting("supporting-a")
        fields = [
            {"kind": "resume", "required": True, "ambiguous": False},
            {"kind": "supporting-document", "required": False, "ambiguous": False},
        ]
        tampered = UploadSnapshot(
            kind=valid.kind, document_id=valid.document_id,
            filename=valid.filename, media_type=valid.media_type,
            content=b"changed", sha256=valid.sha256,
        )
        unsupported = UploadSnapshot(
            kind=valid.kind, document_id="supporting-b", filename="evidence.html",
            media_type="text/html", content=b"<html>",
            sha256=hashlib.sha256(b"<html>").hexdigest(),
        )
        for snapshot in (tampered, unsupported):
            with self.subTest(content=snapshot.content), self.assertRaisesRegex(
                ValueError, "WORKDAY_UPLOAD_SNAPSHOT_INVALID"
            ):
                preflight_workday_uploads(fields, [resume, snapshot])

    def test_total_supporting_bytes_are_bounded(self):
        fields = [{"kind": "supporting-document", "required": True, "ambiguous": False}]
        oversized_set = [
            self.supporting(f"supporting-{index}", bytes([index]) * (9 * 1024 * 1024))
            for index in range(3)
        ]
        with self.assertRaisesRegex(ValueError, "WORKDAY_UPLOAD_SET_INVALID"):
            preflight_workday_uploads(fields, oversized_set)


if __name__ == "__main__":
    unittest.main()
