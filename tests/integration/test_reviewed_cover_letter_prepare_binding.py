"""Prepare-time binding for an explicitly reviewed cover-letter revision.

Browser and adapter upload remain outside this precursor test surface.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import event, select, update
from sqlalchemy.engine import Connection

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.applications.upload_integrity import snapshot_prepared
from services.discovery.pipeline import discover
from tests.integration.verified_company_fixture import verify_job_company
from services.company_discovery.company_context import review_company_context, save_company_context
from services.company_discovery.company_context_refresh import (
    refresh_company_context,
    review_generated_company_context,
)
from services.company_discovery.domains import record_company_domain
from services.company_discovery.sources import upsert_company_job_source
from services.documents import reviewed_cover_letter
from services.documents.cover_letter_preview import (
    approved_company_context_job,
    cover_letter_preview_fingerprint,
)
from services.documents.generate import prepare
from services.documents.history import application_documents
from services.documents.reviewed_cover_letter import materialize_reviewed_preview
from tests.integration.test_spine import PROFILE


class ReviewedCoverLetterPrepareBindingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-reviewed-cover-letter-")
        self.root = Path(self.temporary.name)
        self.output = self.root / "documents"
        self.store = Store(f"sqlite:///{(self.root / 'reviewed-cover-letter.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        self.job = next(row for row in self.store.jobs("fixture")
                        if row["requisition"] == "B")
        verify_job_company(self.store, self.job)
        self.job = next(row for row in self.store.jobs("fixture")
                        if row["requisition"] == "B")
        self.application_id = prepare(
            self.store, self.job["id"], "fixture", self.output,
        )
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.output,
            operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temporary.cleanup()

    def _approve(self, *, request_id="reviewed-cover-letter-1", style="warm"):
        profile = self.store.profile("fixture")
        job_response = self.client.get(
            f"/jobs/{self.job['id']}", params={"profile_id": "fixture"},
        )
        self.assertEqual(job_response.status_code, 200, job_response.text)
        fingerprint = job_response.json()["cover_letter_preview_fingerprint"]
        preview = self.client.post(
            f"/profiles/fixture/jobs/{self.job['id']}/cover-letter-preview",
            json={
                "expected_profile_version": profile["version"],
                "expected_job_fingerprint": fingerprint,
                "style": style,
                "length": "concise",
            },
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        preview_sha256 = hashlib.sha256(
            preview.json()["preview_text"].encode("utf-8")
        ).hexdigest()
        base = self.store.application(self.application_id)
        approved = self.client.post(
            f"/profiles/fixture/applications/{self.application_id}/cover-letter-reviews",
            json={
                "expected_profile_version": profile["version"],
                "expected_job_fingerprint": fingerprint,
                "expected_base_document_version": base["document_version"],
                "style": style,
                "length": "concise",
                "preview_sha256": preview_sha256,
                "request_id": request_id,
            },
        )
        return approved, base, profile

    def _attach_reviewed_context(self):
        domain = "fixture-company.example"
        career_url = f"https://careers.{domain}/jobs"
        feed_url = f"https://careers.{domain}/jobs.xml"
        source = upsert_company_job_source(
            self.store, company_id=self.job["company_id"], provider="rss",
            tenant_identifier="reviewed-preview-fixture", career_url=career_url,
            feed_url=feed_url, collection_strategy="RSS", confidence=0.90,
        )
        record_company_domain(
            self.store, self.job["company_id"], domain,
            "VERIFIED_EXISTING_DOMAIN", ["synthetic local reviewed-preview fixture"],
        )
        with self.store.engine.begin() as connection:
            posting = connection.execute(select(m.postings).where(
                m.postings.c.job_id == self.job["id"]
            )).mappings().one()
            connection.execute(update(m.postings).where(
                m.postings.c.id == posting["id"]
            ).values(source="company-feed:" + source["id"], source_url=feed_url))
        content = "Fixture Systems maintains reviewed regional infrastructure services."
        context = save_company_context(
            self.store, source["id"], text=content,
            source_url=f"https://careers.{domain}/about/company",
            request_id="reviewed-prepare-context-v1",
        )
        review_company_context(
            self.store, context["id"], approved=True,
            content_sha256=context["content_sha256"],
            company_source_id=source["id"],
        )
        cached_attributes = dict(self.job.get("attributes") or {})
        cached_attributes["approved_company_context"] = {
            "content": "FORGED PREPARE CACHE TEXT",
            "user_approved": True,
        }
        with self.store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == self.job["id"]).values(
                attributes=cached_attributes,
            ))
        return source, context

    def _attach_generated_reviewed_context(self):
        domain = "fixture-company.example"
        career_url = f"https://careers.{domain}/jobs"
        feed_url = f"https://careers.{domain}/jobs.xml"
        source = upsert_company_job_source(
            self.store, company_id=self.job["company_id"], provider="rss",
            tenant_identifier="reviewed-generated-preview-fixture", career_url=career_url,
            feed_url=feed_url, collection_strategy="RSS", confidence=0.90,
        )
        record_company_domain(
            self.store, self.job["company_id"], domain,
            "VERIFIED_EXISTING_DOMAIN", ["synthetic local reviewed-generated fixture"],
        )
        with self.store.engine.begin() as connection:
            posting = connection.execute(select(m.postings).where(
                m.postings.c.job_id == self.job["id"]
            )).mappings().one()
            connection.execute(update(m.postings).where(
                m.postings.c.id == posting["id"]
            ).values(source="company-feed:" + source["id"], source_url=feed_url))

        class SyntheticClient:
            def get(self, url):
                request = httpx.Request("GET", url)
                return httpx.Response(
                    200, content=b"Example Systems builds regional infrastructure.",
                    headers={"content-type": "text/plain"}, request=request,
                )

        profile_version = self.store.profile("fixture")["version"]
        revision = refresh_company_context(
            self.store, source["id"], profile_id="fixture",
            expected_profile_version=profile_version, expected_revision=0,
            request_id="reviewed-generated-context-v1",
            source_url=f"https://careers.{domain}/about",
            summarize=lambda _evidence: {
                "company_name": self.job["company"],
                "industry": "Regional infrastructure",
                "summary": "Example Systems builds regional infrastructure.",
                "key_signals": ["Regional infrastructure"],
            },
            client=SyntheticClient(),
        )
        approved = review_generated_company_context(
            self.store, revision["id"], profile_id="fixture",
            company_source_id=source["id"], approved=True,
            content_sha256=revision["content_sha256"],
        )
        self.assertTrue(approved["user_approved"])
        return source, approved

    def _reprepare(self, reviewed, base, profile):
        return self.client.post(
            f"/profiles/fixture/applications/{self.application_id}/reprepare",
            json={
                "expected_document_version": base["document_version"],
                "expected_application_profile_version": base["profile_version"],
                "expected_profile_version": profile["version"],
                "expected_state": base["state"],
                "reviewed_cover_letter_document_id": reviewed["document_id"],
                "reviewed_cover_letter_sha256": reviewed["preview_sha256"],
            },
        )

    def _synthetic_reviewed_files(self):
        application_root = self.output / self.application_id
        artifact_root = application_root / "reviewed-synthetic-control"
        artifact_root.mkdir(parents=True, exist_ok=True)
        files = {}
        hashes = {}
        for extension in ("docx", "pdf", "txt"):
            relative = f"reviewed-synthetic-control/cover-letter.{extension}"
            data = f"synthetic {extension} receipt".encode("ascii")
            (application_root / relative).write_bytes(data)
            files[extension] = relative
            hashes[extension] = hashlib.sha256(data).hexdigest()
        return {"files": files, "sha256": hashes}

    @unittest.skipUnless(os.name == "nt", "Windows saved-artifact handle check")
    def test_windows_saved_artifacts_accept_synthetic_handle_bound_files(self):
        self.assertEqual(os.name, "nt")
        record = self._synthetic_reviewed_files()
        reviewed_cover_letter._validate_saved_artifacts(
            self.output, self.application_id, record,
        )

    @unittest.skipUnless(os.name == "nt", "Windows configured-root check")
    def test_windows_reader_receives_configured_root_not_resolved_probe(self):
        configured_root = self.output.absolute()
        configured_application_root = configured_root / self.application_id
        redirected_root = self.root / "synthetic-resolved-root"
        redirected_application_root = redirected_root / self.application_id
        real_resolve = type(configured_root).resolve

        def resolve(path, *args, **kwargs):
            if path == configured_root:
                return redirected_root
            if path == configured_application_root:
                return redirected_application_root
            return real_resolve(path, *args, **kwargs)

        data = b"synthetic receipt"
        files = {extension: f"cover-letter.{extension}"
                 for extension in ("docx", "pdf", "txt")}
        hashes = {extension: hashlib.sha256(data).hexdigest() for extension in files}
        with (patch.object(type(configured_root), "resolve", autospec=True, side_effect=resolve),
              patch.object(reviewed_cover_letter, "_read_confined_artifact_windows",
                           return_value=data) as read):
            reviewed_cover_letter._validate_saved_artifacts(
                self.output, self.application_id,
                {"files": files, "sha256": hashes},
            )
        self.assertEqual(read.call_args_list[0].args[0], configured_application_root)
        self.assertNotEqual(read.call_args_list[0].args[0], redirected_application_root)

    @unittest.skipUnless(os.name == "nt", "Windows saved-artifact metadata check")
    def test_windows_saved_artifact_metadata_refusal_is_sanitized(self):
        self.assertEqual(os.name, "nt")
        record = self._synthetic_reviewed_files()
        with (patch.object(reviewed_cover_letter, "_windows_handle_info",
                           side_effect=ValueError("private synthetic metadata")),
              self.assertRaises(reviewed_cover_letter.ReviewedCoverLetterError) as caught):
            reviewed_cover_letter._validate_saved_artifacts(
                self.output, self.application_id, record,
            )
        self.assertEqual(caught.exception.code, "COVER_LETTER_REVIEW_PATH_INVALID")

    def test_non_windows_saved_artifacts_use_posix_reader_and_preserve_hash_checks(self):
        record = self._synthetic_reviewed_files()
        with (patch.object(reviewed_cover_letter, "_uses_windows_confined_reader",
                           return_value=False),
              patch.object(reviewed_cover_letter, "_read_confined_artifact_posix",
                           side_effect=lambda root, relative: (Path(root) / relative).read_bytes()) as read,
              patch.object(reviewed_cover_letter, "_read_confined_artifact_windows",
                           side_effect=AssertionError("Windows reader called")) as reader):
            reviewed_cover_letter._validate_saved_artifacts(
                self.output, self.application_id, record,
            )
            bad_record = {
                **record,
                "sha256": {key: "0" * 64 for key in record["sha256"]},
            }
            with self.assertRaises(reviewed_cover_letter.ReviewedCoverLetterError) as caught:
                reviewed_cover_letter._validate_saved_artifacts(
                    self.output, self.application_id, bad_record,
                )
            self.assertEqual(caught.exception.code,
                             "COVER_LETTER_REVIEW_CONTENT_CHANGED")
        self.assertEqual(read.call_count, 4)
        reader.assert_not_called()

    def test_posix_confined_reader_walks_descriptors_and_reads_regular_file(self):
        import io
        import stat
        from types import SimpleNamespace

        nofollow, directory_flag, nonblock = 0x10000, 0x20000, 0x40000
        opened_paths = []
        closed_descriptors = []
        descriptor_modes = {}
        next_descriptor = iter(range(100, 120))
        contents = b"synthetic reviewed artifact"

        def fake_open(path, flags, *args, **kwargs):
            descriptor = next(next_descriptor)
            opened_paths.append((path, flags, kwargs.get("dir_fd"), descriptor))
            descriptor_modes[descriptor] = (
                stat.S_IFDIR if flags & directory_flag else stat.S_IFREG
            )
            return descriptor

        with (patch.object(os, "O_NOFOLLOW", nofollow, create=True),
              patch.object(os, "O_DIRECTORY", directory_flag, create=True),
              patch.object(os, "O_NONBLOCK", nonblock, create=True),
              patch.object(os, "open", side_effect=fake_open) as open_call):
            with patch.object(os, "supports_dir_fd", set(os.supports_dir_fd) | {open_call}):
                with (patch.object(os, "fstat", side_effect=lambda fd: SimpleNamespace(
                        st_mode=descriptor_modes[fd])),
                      patch.object(os, "fdopen", side_effect=lambda *_args, **_kwargs:
                                   io.BytesIO(contents)),
                      patch.object(os, "close", side_effect=closed_descriptors.append)):
                    result = reviewed_cover_letter._read_confined_artifact_posix(
                        Path("C:/synthetic-root/application"),
                        "profile/reviewed/document.txt",
                    )

        self.assertEqual(result, contents)
        self.assertGreaterEqual(len(opened_paths), 6)
        self.assertTrue(all(flags & nofollow for _path, flags, _parent, _fd in opened_paths))
        self.assertTrue(all(parent is not None for _path, _flags, parent, _fd in opened_paths[1:]))
        self.assertTrue(opened_paths[-1][1] & nonblock)
        self.assertFalse(opened_paths[-1][1] & directory_flag)
        self.assertEqual(closed_descriptors, [row[3] for row in reversed(opened_paths)])

    @unittest.skipUnless(
        os.name == "posix" and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd,
        "Native POSIX descriptor-relative open support required",
    )
    def test_posix_confined_reader_reads_temporary_regular_artifact(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-reviewed-posix-read-") as temporary:
            application_root = Path(temporary) / "application"
            relative = "profile/reviewed/cover-letter.txt"
            artifact = application_root / relative
            artifact.parent.mkdir(parents=True)
            expected = b"synthetic ordinary saved artifact\n"
            artifact.write_bytes(expected)

            actual = reviewed_cover_letter._read_confined_artifact_posix(
                application_root, relative,
            )

            self.assertEqual(actual, expected)

    def test_posix_confined_reader_rejects_static_unsafe_relative_paths_before_open(self):
        for relative in ("../outside.txt", "/outside.txt", "review\\outside.txt"):
            with self.subTest(relative=relative), patch.object(os, "open") as open_call:
                with self.assertRaises(reviewed_cover_letter.ReviewedCoverLetterError) as caught:
                    reviewed_cover_letter._read_confined_artifact_posix(
                        Path("C:/synthetic-root/application"), relative,
                    )
                self.assertEqual(caught.exception.code, "COVER_LETTER_REVIEW_PATH_INVALID")
                open_call.assert_not_called()

    def test_posix_confined_reader_closes_handles_when_leaf_is_not_regular(self):
        import stat
        from types import SimpleNamespace

        nofollow, directory_flag = 0x10000, 0x20000
        opened_descriptors = []
        closed_descriptors = []
        descriptor_modes = {}
        next_descriptor = iter(range(200, 220))

        def fake_open(_path, flags, *args, **kwargs):
            descriptor = next(next_descriptor)
            opened_descriptors.append(descriptor)
            descriptor_modes[descriptor] = (
                stat.S_IFDIR if flags & directory_flag else stat.S_IFIFO
            )
            return descriptor

        with (patch.object(os, "O_NOFOLLOW", nofollow, create=True),
              patch.object(os, "O_DIRECTORY", directory_flag, create=True),
              patch.object(os, "open", side_effect=fake_open) as open_call):
            with patch.object(os, "supports_dir_fd", set(os.supports_dir_fd) | {open_call}):
                with (patch.object(os, "fstat", side_effect=lambda fd: SimpleNamespace(
                        st_mode=descriptor_modes[fd])),
                      patch.object(os, "close", side_effect=closed_descriptors.append)):
                    with self.assertRaises(reviewed_cover_letter.ReviewedCoverLetterError) as caught:
                        reviewed_cover_letter._read_confined_artifact_posix(
                            Path("C:/synthetic-root/application"),
                            "profile/reviewed/document.txt",
                        )

        self.assertEqual(caught.exception.code, "COVER_LETTER_REVIEW_CONTENT_CHANGED")
        self.assertEqual(closed_descriptors, list(reversed(opened_descriptors)))

    def test_saved_artifact_validation_preserves_scope_error_before_reader(self):
        files = {extension: f"../outside/cover-letter.{extension}"
                 for extension in ("docx", "pdf", "txt")}
        hashes = {extension: "0" * 64 for extension in files}
        with patch.object(reviewed_cover_letter, "_read_confined_artifact_windows") as read:
            with self.assertRaises(reviewed_cover_letter.ReviewedCoverLetterError) as caught:
                reviewed_cover_letter._validate_saved_artifacts(
                    self.output, self.application_id,
                    {"files": files, "sha256": hashes},
                )
        self.assertEqual(caught.exception.code, "COVER_LETTER_REVIEW_PATH_INVALID")
        read.assert_not_called()

    def test_saved_artifact_validation_refuses_noncanonical_application_ids_on_every_platform(self):
        record = self._synthetic_reviewed_files()
        invalid_ids = (
            None, 1, "", "a" * 63, "a" * 65, "g" * 64, "AB" * 32,
            "../" + self.application_id, self.application_id + "/suffix",
            "..\\" + self.application_id, "C:\\documents\\" + self.application_id,
            "/" + self.application_id[1:], self.application_id + "\n",
        )
        for windows_reader in (False, True):
            with (patch.object(reviewed_cover_letter, "_uses_windows_confined_reader",
                               return_value=windows_reader),
                  patch.object(reviewed_cover_letter, "_has_reparse_component",
                               side_effect=AssertionError("path inspected")) as inspect,
                  patch.object(reviewed_cover_letter, "_read_confined_artifact_posix",
                               side_effect=AssertionError("POSIX reader called")) as posix,
                  patch.object(reviewed_cover_letter, "_read_confined_artifact_windows",
                               side_effect=AssertionError("Windows reader called")) as windows):
                for invalid_id in invalid_ids:
                    with self.subTest(windows_reader=windows_reader,
                                      application_id=invalid_id):
                        with self.assertRaises(
                                reviewed_cover_letter.ReviewedCoverLetterError) as caught:
                            reviewed_cover_letter._validate_saved_artifacts(
                                self.output, invalid_id, record,
                            )
                        self.assertEqual(caught.exception.code,
                                         "COVER_LETTER_REVIEW_PATH_INVALID")
                inspect.assert_not_called()
                posix.assert_not_called()
                windows.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows handle cleanup check")
    def test_windows_reader_closes_handle_when_metadata_is_indeterminate(self):
        import ctypes
        from unittest.mock import MagicMock

        kernel = MagicMock()
        kernel.CreateFileW.return_value = 31337
        with (patch.object(ctypes, "WinDLL", return_value=kernel),
              patch.object(reviewed_cover_letter, "_windows_handle_info",
                           side_effect=ValueError("indeterminate metadata")),
              patch("msvcrt.open_osfhandle") as wrap_handle):
            with self.assertRaises(ValueError):
                reviewed_cover_letter._read_confined_artifact_windows(
                    Path("C:/synthetic-root"), "receipt.txt",
                )
        wrap_handle.assert_not_called()
        kernel.CloseHandle.assert_called_once_with(31337)

    @unittest.skipUnless(os.name == "nt", "Windows descriptor cleanup check")
    def test_windows_reader_closes_descriptor_when_fdopen_fails(self):
        import ctypes
        import msvcrt
        from unittest.mock import MagicMock

        kernel = MagicMock()
        next_handle = iter((401, 402, 403))
        kernel.CreateFileW.side_effect = lambda *args: next(next_handle)
        final_paths = iter((
            "\\Device\\HarddiskVolume1",
            "\\Device\\HarddiskVolume1\\synthetic-root",
            "\\Device\\HarddiskVolume1\\synthetic-root\\receipt.txt",
        ))
        with (patch.object(ctypes, "WinDLL", return_value=kernel),
              patch.object(reviewed_cover_letter, "_windows_handle_info",
                           side_effect=lambda *_args, **_kwargs: next(final_paths)),
              patch.object(msvcrt, "open_osfhandle", return_value=515),
              patch.object(reviewed_cover_letter.os, "fdopen", side_effect=OSError("fdopen refused")),
              patch.object(reviewed_cover_letter.os, "close") as close_fd):
            with self.assertRaises(OSError):
                reviewed_cover_letter._read_confined_artifact_windows(
                    Path("C:/synthetic-root"), "receipt.txt",
                )
        close_fd.assert_called_once_with(515)
        self.assertEqual(kernel.CloseHandle.call_count, 2)

    def _crash_after_review_directory_publish(self):
        class SimulatedProcessCrash(BaseException):
            pass

        original_execute = Connection.execute

        def crash_on_document_insert(connection, statement, *args, **kwargs):
            if (getattr(statement, "is_insert", False)
                    and getattr(statement, "table", None) is m.documents):
                raise SimulatedProcessCrash("after directory publication")
            return original_execute(connection, statement, *args, **kwargs)

        with (patch.object(Connection, "execute", new=crash_on_document_insert),
              self.assertRaises(SimulatedProcessCrash)):
            self._approve(request_id="reviewed-cover-letter-crash-window")

    def _assert_fresh_review_rejects_directory_alias(self, component):
        """Exercise real junctions on Windows and symlinks on POSIX."""
        profile = self.store.profile("fixture")
        base = self.store.application(self.application_id)
        application_root = self.output / self.application_id
        version_root = application_root / str(profile["version"])
        document_id = identity(
            "reviewed-cover-letter", self.application_id,
            base["document_version"], base["document_version"] + 1,
        )
        candidates = {
            "output": self.output,
            "application": application_root,
            "version": version_root,
            "destination": version_root / f"reviewed-{document_id}",
        }
        original = candidates[component]
        target = original.with_name(original.name + "-alias-target")
        existed = original.exists()
        if existed:
            original.rename(target)
        else:
            target.mkdir(parents=True)
            (target / "sentinel.txt").write_bytes(b"synthetic unrelated document")

        def files():
            return {
                str(path.relative_to(target)): (
                    None if path.is_dir() else path.read_bytes()
                )
                for path in target.rglob("*")
            }

        def database(store):
            with store.engine.connect() as connection:
                return {
                    table.name: [dict(row) for row in
                                 connection.execute(select(table)).mappings()]
                    for table in m.metadata.sorted_tables
                }

        try:
            if os.name == "nt":
                linked = subprocess.run(
                    ["cmd", "/d", "/c", "mklink", "/J", str(original), str(target)],
                    check=False, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(linked.returncode, 0,
                                 "Synthetic directory junction could not be created")
                self.assertTrue(original.is_junction())
            else:
                original.symlink_to(target, target_is_directory=True)
                self.assertTrue(original.is_symlink())
            before_files = files()
            before_database = database(self.store)
            with patch.object(reviewed_cover_letter, "Document",
                              wraps=reviewed_cover_letter.Document) as generate:
                approved, _, _ = self._approve(
                    request_id=f"reviewed-cover-letter-alias-{component}",
                )
            self.assertEqual(approved.status_code, 422, approved.text)
            self.assertEqual(approved.json()["detail"]["code"],
                             "COVER_LETTER_REVIEW_PATH_INVALID")
            generate.assert_not_called()
            self.assertEqual(files(), before_files)
            self.assertEqual(database(self.store), before_database)
            reopened = Store(str(self.store.engine.url))
            try:
                self.assertEqual(database(reopened), before_database)
            finally:
                reopened.engine.dispose()
        finally:
            if os.name == "nt" and original.is_junction():
                original.rmdir()
            elif original.is_symlink():
                original.unlink()
            if existed:
                target.rename(original)
            else:
                shutil.rmtree(target)

        # Removing the alias permits an ordinary approval and idempotent replay.
        approved, _, _ = self._approve(
            request_id=f"reviewed-cover-letter-alias-{component}",
        )
        self.assertEqual(approved.status_code, 201, approved.text)
        replay, _, _ = self._approve(
            request_id=f"reviewed-cover-letter-alias-{component}",
        )
        self.assertEqual(replay.status_code, 201, replay.text)
        self.assertEqual(replay.json()["document_id"], approved.json()["document_id"])
        self.assertTrue(replay.json()["replayed"])

    def test_approval_refuses_noncanonical_application_path_ids_before_lookup(self):
        profile = self.store.profile("fixture")
        preview = {"preview_text": "Synthetic preview"}
        digest = hashlib.sha256(preview["preview_text"].encode("utf-8")).hexdigest()
        invalid_ids = (
            None, 1, True, "", "a" * 63, "a" * 65, "g" * 64, "AB" * 32,
            "../" + self.application_id, self.application_id + "/suffix",
            "C:\\documents\\" + self.application_id, self.application_id + "\n",
        )
        with (patch.object(self.store, "application") as lookup,
              patch.object(reviewed_cover_letter, "Document") as generate):
            for invalid_id in invalid_ids:
                with self.subTest(application_id=invalid_id):
                    with self.assertRaises(
                            reviewed_cover_letter.ReviewedCoverLetterError) as caught:
                        materialize_reviewed_preview(
                            self.store, self.output, profile=profile, job=self.job,
                            application_id=invalid_id, expected_base_document_version=1,
                            preview=preview, preview_sha256=digest,
                            request_id="reviewed-invalid-path-token",
                        )
                    self.assertEqual(caught.exception.code, "COVER_LETTER_REVIEW_PATH_INVALID")
            lookup.assert_not_called()
            generate.assert_not_called()

    def test_fresh_review_rejects_aliased_output_directory_before_writes(self):
        self._assert_fresh_review_rejects_directory_alias("output")

    def test_fresh_review_rejects_aliased_application_directory_before_writes(self):
        self._assert_fresh_review_rejects_directory_alias("application")

    def test_fresh_review_rejects_aliased_version_directory_before_writes(self):
        self._assert_fresh_review_rejects_directory_alias("version")

    def test_fresh_review_rejects_aliased_destination_directory_before_writes(self):
        self._assert_fresh_review_rejects_directory_alias("destination")

    @unittest.skipUnless(os.name == "nt", "native private DACL verification requires Windows")
    def test_review_staging_leaf_is_private_and_keeps_dacl_after_publish(self):
        from services.documents.private_storage import require_private_directory

        real_atomic_generate = reviewed_cover_letter.atomic_generate
        real_create_private_directory = reviewed_cover_letter.create_private_directory
        staging_paths = []
        private_creations = []

        def create_private_stage(path, **kwargs):
            private_creations.append((Path(path), kwargs))
            return real_create_private_directory(path, **kwargs)

        def verify_stage_before_write(path, writer):
            staging = Path(path).parent
            require_private_directory(staging)
            staging_paths.append(staging)
            return real_atomic_generate(path, writer)

        with (patch.object(reviewed_cover_letter, "create_private_directory",
                           side_effect=create_private_stage),
              patch.object(reviewed_cover_letter, "atomic_generate",
                           side_effect=verify_stage_before_write)):
            approved, _base, _profile = self._approve(
                request_id="reviewed-cover-letter-private-stage",
            )

        self.assertEqual(approved.status_code, 201, approved.text)
        self.assertGreaterEqual(len(staging_paths), 4)  # three formats and orphan manifest
        self.assertEqual(len({str(path) for path in staging_paths}), 1)
        self.assertEqual(private_creations, [(staging_paths[0], {
            "create_parents": True, "create_only": True,
        })])
        with self.store.engine.connect() as connection:
            record = dict(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == "cover-letter",
            ).order_by(m.documents.c.version.desc()).limit(1)).mappings().one())
        published = self.output / self.application_id / record["files"]["docx"]
        require_private_directory(published.parent)

    @unittest.skipUnless(os.name == "nt", "native create-only Windows behavior")
    def test_review_staging_collision_preserves_marker_before_writers(self):
        from services.documents.private_storage import (
            create_private_directory, require_private_directory,
        )

        profile = self.store.profile("fixture")
        base = self.store.application(self.application_id)
        version_root = self.output / self.application_id / str(profile["version"])
        document_id = identity(
            "reviewed-cover-letter", self.application_id,
            base["document_version"], base["document_version"] + 1,
        )
        staging = version_root / f".reviewed-{document_id}.staging-collision"
        create_private_directory(staging)
        require_private_directory(staging)
        marker = staging / "sentinel.txt"
        marker.write_bytes(b"synthetic preexisting staging marker")
        before = marker.read_bytes()
        token = type("StagingToken", (), {"hex": "collision"})()

        with (patch.object(reviewed_cover_letter, "uuid4", return_value=token),
              patch.object(reviewed_cover_letter, "Document") as document_writer,
              patch.object(reviewed_cover_letter, "atomic_generate") as file_writer):
            approved, _base, _profile = self._approve(
                request_id="reviewed-cover-letter-staging-collision",
            )

        self.assertEqual(approved.status_code, 422, approved.text)
        self.assertEqual(approved.json()["detail"]["code"],
                         "COVER_LETTER_REVIEW_PATH_INVALID")
        document_writer.assert_not_called()
        file_writer.assert_not_called()
        self.assertEqual(marker.read_bytes(), before)
        with self.store.engine.connect() as connection:
            rows = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == base["document_version"] + 1,
                m.documents.c.kind == "cover-letter",
            )).mappings())
        self.assertEqual(rows, [])

    def test_review_approval_materializes_one_future_revision_without_promoting_it(self):
        source, context = self._attach_reviewed_context()
        approved, base, _profile = self._approve()

        self.assertEqual(approved.status_code, 201, approved.text)
        result = approved.json()
        self.assertEqual(result["application_id"], self.application_id)
        self.assertEqual(result["base_document_version"], base["document_version"])
        self.assertEqual(result["version"], base["document_version"] + 1)
        self.assertRegex(result["preview_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(self.store.application(self.application_id)["document_version"],
                         base["document_version"])
        with self.store.engine.connect() as connection:
            rows = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == base["document_version"] + 1,
                m.documents.c.kind == "cover-letter",
            )).mappings())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], result["document_id"])
        self.assertEqual(rows[0]["generation_context"]["review_status"], "APPROVED")
        snapshot = rows[0]["generation_context"]["job_snapshot"]
        saved_context = snapshot["attributes"]["approved_company_context"]
        self.assertEqual(saved_context["company_source_id"], source["id"])
        self.assertEqual(saved_context["id"], context["id"])
        self.assertEqual(saved_context["content_sha256"], context["content_sha256"])
        self.assertEqual(snapshot["attributes"]["company_identity"], "VERIFIED")
        self.assertNotIn("description", snapshot)
        saved_text = (self.output / self.application_id / rows[0]["files"]["txt"])
        self.assertIn(context["content"], saved_text.read_text(encoding="utf-8"))

    def test_reprepare_promotes_exact_reviewed_revision_and_manifest_survives_reopen(self):
        source, context = self._attach_reviewed_context()
        approved, base, profile = self._approve()
        self.assertEqual(approved.status_code, 201, approved.text)
        reviewed = approved.json()
        replay, _, _ = self._approve()
        self.assertEqual(replay.status_code, 201, replay.text)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["document_id"], reviewed["document_id"])

        response = self._reprepare(reviewed, base, profile)

        self.assertEqual(response.status_code, 200, response.text)
        promoted = response.json()
        self.assertEqual(promoted["document_version"], reviewed["version"])
        with self.store.engine.connect() as connection:
            current = [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == reviewed["version"],
            )).mappings()]
            self.assertEqual(connection.execute(select(m.attempts.c.id)).all(), [])
        self.assertEqual({row["kind"] for row in current}, {"resume", "cover-letter"})
        letters = [row for row in current if row["kind"] == "cover-letter"]
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0]["id"], reviewed["document_id"])
        saved_context = letters[0]["generation_context"]["company_context"]
        self.assertEqual(saved_context["company_source_id"], source["id"])
        self.assertEqual(saved_context["id"], context["id"])
        self.assertEqual(saved_context["content_sha256"], context["content_sha256"])
        self.assertEqual(letters[0]["generation_context"]["reviewed_preview_sha256"],
                         reviewed["preview_sha256"])
        pdf = self.output / self.application_id / letters[0]["files"]["pdf"]
        txt = self.output / self.application_id / letters[0]["files"]["txt"]
        self.assertIn(context["content"], txt.read_text(encoding="utf-8"))
        manifest = snapshot_prepared(letters[0], pdf).manifest()
        self.assertEqual(manifest["document_id"], reviewed["document_id"])
        self.assertEqual(manifest["sha256"], letters[0]["sha256"]["pdf"])
        self.assertEqual(promoted["state"], "PREPARED")
        self.assertIsNone(promoted["confirmation"])

        reopened = Store(str(self.store.engine.url))
        try:
            self.assertEqual(reopened.application(self.application_id)["document_version"],
                             reviewed["version"])
            with reopened.engine.connect() as connection:
                rows = list(connection.execute(select(m.documents).where(
                    m.documents.c.application_id == self.application_id,
                    m.documents.c.version == reviewed["version"],
                )).mappings())
            self.assertEqual({row["id"] for row in rows},
                             {row["id"] for row in current})
        finally:
            reopened.engine.dispose()

    def test_reviewed_letter_and_reprepare_preserve_declared_spanish_languages(self):
        prepare(
            self.store, self.job["id"], "fixture", self.output,
            source_language="es-MX", document_language="es",
        )
        approved, base, profile = self._approve(
            request_id="reviewed-cover-letter-spanish-languages",
        )
        self.assertEqual(approved.status_code, 201, approved.text)
        reviewed = approved.json()
        with self.store.engine.connect() as connection:
            letter = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == reviewed["document_id"],
            )).mappings().one())
        self.assertEqual(letter["generation_context"]["source_language"], "es-mx")
        self.assertEqual(letter["generation_context"]["document_language"], "es")
        self._assert_language_artifacts(letter, "es")

        response = self._reprepare(reviewed, base, profile)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["document_version"], reviewed["version"])
        with self.store.engine.connect() as connection:
            promoted = [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == reviewed["version"],
            )).mappings()]
        self.assertEqual({row["kind"] for row in promoted}, {"resume", "cover-letter"})
        for row in promoted:
            with self.subTest(kind=row["kind"]):
                self.assertEqual(
                    row["generation_context"]["source_language"], "es-mx",
                )
                self.assertEqual(
                    row["generation_context"]["document_language"], "es",
                )
                self._assert_language_artifacts(row, "es")

    def _assert_language_artifacts(self, row, language_tag):
        from docx import Document
        from docx.oxml.ns import qn
        from pypdf import PdfReader

        docx = Document(str(self.output / self.application_id / row["files"]["docx"]))
        self.assertTrue(docx.paragraphs)
        for paragraph in docx.paragraphs:
            for run in paragraph.runs:
                language = run._element.rPr.find(qn("w:lang"))
                self.assertIsNotNone(language)
                self.assertEqual(language.get(qn("w:val")), language_tag)
        pdf = PdfReader(str(self.output / self.application_id / row["files"]["pdf"]))
        self.assertEqual(str(pdf.trailer["/Root"]["/Lang"]), language_tag)

    def test_reviewed_generated_context_approval_then_reprepare_does_not_go_stale(self):
        source, context = self._attach_generated_reviewed_context()
        approved, base, profile = self._approve()

        self.assertEqual(approved.status_code, 201, approved.text)
        reviewed = approved.json()
        with self.store.engine.connect() as connection:
            rows = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == base["document_version"] + 1,
                m.documents.c.kind == "cover-letter",
            )).mappings())
        self.assertEqual(len(rows), 1)
        stored = rows[0]["generation_context"]
        saved_context = stored["company_context"]
        self.assertEqual(saved_context["company_source_id"], source["id"])
        self.assertEqual(saved_context["id"], context["id"])
        self.assertEqual(saved_context["content_origin"], "GENERATED")
        self.assertEqual(saved_context["content_status"], "SOURCE_GROUNDED")
        self.assertEqual(saved_context["revision"], 1)
        self.assertEqual(saved_context["source_snapshot_sha256"],
                         context["source_snapshot_sha256"])
        self.assertNotIn("rendered_content", saved_context)
        self.assertEqual(
            stored["job_snapshot"]["attributes"]["approved_company_context"],
            saved_context,
        )
        saved_text = (self.output / self.application_id / rows[0]["files"]["txt"])
        letter_text = saved_text.read_text(encoding="utf-8")
        self.assertIn("AI-GENERATED; SOURCE-GROUNDED", letter_text)
        self.assertIn("Example Systems builds regional infrastructure.", letter_text)
        self.assertIn("https://careers.fixture-company.example/about", letter_text)

        response = self._reprepare(reviewed, base, profile)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["document_version"], reviewed["version"])
        with self.store.engine.connect() as connection:
            promoted = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == reviewed["version"],
            )).mappings())
        self.assertEqual({row["kind"] for row in promoted}, {"resume", "cover-letter"})
        letter = next(row for row in promoted if row["kind"] == "cover-letter")
        self.assertEqual(letter["id"], reviewed["document_id"])
        self.assertEqual(letter["generation_context"]["company_context"]["id"],
                         context["id"])
        self.assertNotIn(
            "rendered_content",
            letter["generation_context"]["company_context"],
        )

    def test_materialize_rejects_preview_company_claims_not_from_trusted_context(self):
        self._attach_generated_reviewed_context()
        profile = self.store.profile("fixture")
        job_response = self.client.get(
            f"/jobs/{self.job['id']}", params={"profile_id": "fixture"},
        )
        self.assertEqual(job_response.status_code, 200, job_response.text)
        fingerprint = job_response.json()["cover_letter_preview_fingerprint"]
        preview_response = self.client.post(
            f"/profiles/fixture/jobs/{self.job['id']}/cover-letter-preview",
            json={
                "expected_profile_version": profile["version"],
                "expected_job_fingerprint": fingerprint,
                "style": "warm",
                "length": "concise",
            },
        )
        self.assertEqual(
            preview_response.status_code, 200, preview_response.text,
        )
        preview = preview_response.json()
        self.assertTrue(preview["company_claims"])
        preview["company_claims"] = []
        current_job = next(
            row for row in self.store.jobs("fixture")
            if row["id"] == self.job["id"]
        )
        hydrated_job, _context = approved_company_context_job(
            self.store, current_job, "fixture",
        )
        base = self.store.application(self.application_id)
        with self.assertRaises(
                reviewed_cover_letter.ReviewedCoverLetterError) as raised:
            materialize_reviewed_preview(
                self.store,
                self.output,
                profile=profile,
                job=hydrated_job,
                application_id=self.application_id,
                expected_base_document_version=base["document_version"],
                preview=preview,
                preview_sha256=hashlib.sha256(
                    preview["preview_text"].encode("utf-8"),
                ).hexdigest(),
                request_id="reviewed-cover-letter-forged-company-claims",
            )
        self.assertEqual(
            raised.exception.code, "COVER_LETTER_REVIEW_PREVIEW_MISMATCH",
        )

    def test_reprepare_rejects_tampered_retained_company_claims(self):
        self._attach_generated_reviewed_context()
        approved, base, profile = self._approve()
        self.assertEqual(approved.status_code, 201, approved.text)
        reviewed = approved.json()
        with self.store.engine.connect() as connection:
            saved = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == reviewed["document_id"],
            )).mappings().one())
        context = deepcopy(saved["generation_context"])
        self.assertTrue(context["company_claims"])
        context["company_claims"] = []
        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == saved["id"],
            ).values(generation_context=context))

        response = self._reprepare(reviewed, base, profile)

        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()["detail"]["code"],
            "COVER_LETTER_REVIEW_SELECTION_STALE",
        )
        self.assertEqual(
            self.store.application(self.application_id)["document_version"],
            base["document_version"],
        )

    def test_reviewed_provenance_survives_reopen_and_refuses_malformed_context(self):
        self._attach_generated_reviewed_context()
        approved, base, profile = self._approve(
            request_id="reviewed-cover-letter-reopen", style="warm",
        )
        self.assertEqual(approved.status_code, 201, approved.text)
        reviewed = approved.json()
        with self.store.engine.connect() as connection:
            saved = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == reviewed["document_id"],
            )).mappings().one())
        original_context = deepcopy(saved["generation_context"])
        self.assertEqual(original_context["provenance_schema"], 1)
        self.assertTrue(original_context["company_claims"])
        before_text = next(
            row for row in application_documents(
                self.store, self.application_id, self.output,
            )
            if row["id"] == reviewed["document_id"]
        )["preview_text"]

        url = str(self.store.engine.url)
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(url)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.output,
            operation_mode="FIXTURE",
        ))
        reopened = {
            row["id"]: row for row in application_documents(
                self.store, self.application_id, self.output,
            )
        }
        letter = reopened[reviewed["document_id"]]
        self.assertIsNone(letter["preview_error"])
        self.assertEqual(letter["preview_text"], before_text)
        self.assertEqual(
            letter["company_claims"], original_context["company_claims"],
        )
        self.assertEqual(
            letter["generation_context"]["source_fact_fingerprints"],
            original_context["source_fact_fingerprints"],
        )
        self.assertEqual(
            letter["generation_context"]["company_claims"],
            original_context["company_claims"],
        )

        malformed_contexts = [
            ("context-string", "malformed"),
            ("job-snapshot-string", {
                **original_context, "job_snapshot": "malformed",
            }),
            ("company-claims-string", {
                **original_context, "company_claims": "malformed",
            }),
            ("provenance-schema-missing", {
                key: value for key, value in original_context.items()
                if key != "provenance_schema"
            }),
        ]
        for label, context in malformed_contexts:
            with self.subTest(case=label):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == saved["id"],
                    ).values(generation_context=context))
                refused = self._reprepare(reviewed, base, profile)
                self.assertEqual(refused.status_code, 422, refused.text)
                self.assertEqual(
                    refused.json()["detail"]["code"],
                    "COVER_LETTER_REVIEW_SELECTION_STALE",
                )
                self.assertEqual(
                    self.store.application(self.application_id)["document_version"],
                    base["document_version"],
                )

        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == saved["id"],
            ).values(generation_context=original_context))
        promoted = self._reprepare(reviewed, base, profile)
        self.assertEqual(promoted.status_code, 200, promoted.text)
        self.assertEqual(promoted.json()["document_version"], reviewed["version"])

    def test_approval_replay_is_idempotent_but_competing_request_conflicts(self):
        approved, base, _profile = self._approve()
        self.assertEqual(approved.status_code, 201, approved.text)

        replay, _, _ = self._approve()
        self.assertEqual(replay.status_code, 201, replay.text)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["document_id"], approved.json()["document_id"])

        competing, _, _ = self._approve(
            request_id="reviewed-cover-letter-2", style="direct",
        )
        self.assertEqual(competing.status_code, 409, competing.text)
        self.assertEqual(competing.json()["detail"]["code"],
                         "COVER_LETTER_REVIEW_VERSION_CONFLICT")
        self.assertEqual(self.store.application(self.application_id)["document_version"],
                         base["document_version"])

    def test_approval_replay_rejects_each_deleted_saved_artifact(self):
        approved, _base, _profile = self._approve()
        self.assertEqual(approved.status_code, 201, approved.text)
        with self.store.engine.connect() as connection:
            saved = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == approved.json()["document_id"],
            )).mappings().one())

        for extension in ("docx", "pdf", "txt"):
            with self.subTest(extension=extension):
                path = self.output / self.application_id / saved["files"][extension]
                original = path.read_bytes()
                path.unlink()
                try:
                    replay, _, _ = self._approve()
                    self.assertEqual(replay.status_code, 422, replay.text)
                    self.assertEqual(replay.json()["detail"]["code"],
                                     "COVER_LETTER_REVIEW_CONTENT_CHANGED")
                finally:
                    path.write_bytes(original)

    def test_approval_replay_rejects_each_modified_saved_artifact(self):
        approved, _base, _profile = self._approve()
        self.assertEqual(approved.status_code, 201, approved.text)
        with self.store.engine.connect() as connection:
            saved = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == approved.json()["document_id"],
            )).mappings().one())

        for extension in ("docx", "pdf", "txt"):
            with self.subTest(extension=extension):
                path = self.output / self.application_id / saved["files"][extension]
                original = path.read_bytes()
                path.write_bytes(original + b"modified")
                try:
                    replay, _, _ = self._approve()
                    self.assertEqual(replay.status_code, 422, replay.text)
                    self.assertEqual(replay.json()["detail"]["code"],
                                     "COVER_LETTER_REVIEW_CONTENT_CHANGED")
                finally:
                    path.write_bytes(original)

    def test_approval_replay_rejects_saved_path_redirect_outside_application(self):
        approved, _base, _profile = self._approve()
        self.assertEqual(approved.status_code, 201, approved.text)
        document_id = approved.json()["document_id"]
        with self.store.engine.connect() as connection:
            saved = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == document_id,
            )).mappings().one())
        redirected = {**saved["files"], "docx": "../redirected-cover-letter.docx"}
        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == document_id,
            ).values(files=redirected))

        replay, _, _ = self._approve()

        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertEqual(replay.json()["detail"]["code"],
                         "COVER_LETTER_REVIEW_PATH_INVALID")

    def test_stale_and_foreign_approval_fail_before_materialization(self):
        profile = self.store.profile("fixture")
        foreign_profile = deepcopy(PROFILE)
        foreign_profile.update({"id": "foreign", "name": "Foreign fixture",
                                "email": "foreign@example.invalid"})
        self.store.save_profile(foreign_profile)
        fingerprint = cover_letter_preview_fingerprint(self.job)
        preview = self.client.post(
            f"/profiles/fixture/jobs/{self.job['id']}/cover-letter-preview",
            json={"expected_profile_version": profile["version"],
                  "expected_job_fingerprint": fingerprint},
        ).json()
        body = {
            "expected_profile_version": profile["version"],
            "expected_job_fingerprint": fingerprint,
            "expected_base_document_version": 999,
            "preview_sha256": hashlib.sha256(
                preview["preview_text"].encode("utf-8")
            ).hexdigest(),
            "request_id": "reviewed-cover-letter-stale",
        }
        stale = self.client.post(
            f"/profiles/fixture/applications/{self.application_id}/cover-letter-reviews",
            json=body,
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        foreign = self.client.post(
            f"/profiles/foreign/applications/{self.application_id}/cover-letter-reviews",
            json=body,
        )
        self.assertEqual(foreign.status_code, 404, foreign.text)

    def _assert_approval_drift_rejected(self, name, table, predicate, values):
        def drift_then_materialize(*args, **kwargs):
            with self.store.engine.begin() as connection:
                connection.execute(update(table).where(predicate).values(**values))
            return materialize_reviewed_preview(*args, **kwargs)

        with patch(
            "apps.api.cover_letter_preview.materialize_reviewed_preview",
            side_effect=drift_then_materialize,
        ):
            response, base, _profile = self._approve(
                request_id=f"reviewed-cover-letter-{name}-drift",
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"],
                         "COVER_LETTER_REVIEW_CONTEXT_STALE")
        with self.store.engine.connect() as connection:
            future = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == base["document_version"] + 1,
            )).mappings())
        self.assertEqual(future, [])

    def test_profile_drift_during_approval_fails_before_insert(self):
        self._assert_approval_drift_rejected(
            "profile", m.profiles, m.profiles.c.id == "fixture",
            {"version": "f" * 64},
        )

    def test_job_drift_during_approval_fails_before_insert(self):
        self._assert_approval_drift_rejected(
            "job", m.jobs, m.jobs.c.id == self.job["id"],
            {"title": "Changed during approval"},
        )

    def test_approval_uses_prepare_lock_order(self):
        locked_tables = []
        self._attach_reviewed_context()

        def observe_lock(_connection, clause, _multiparams, _params, _options):
            if getattr(clause, "_for_update_arg", None) is None:
                return
            statement = str(clause)
            for name in ("career_profiles", "company_job_sources", "canonical_jobs",
                         "job_postings", "company_contexts", "applications"):
                if name in statement:
                    locked_tables.append(name)
                    break

        event.listen(self.store.engine, "before_execute", observe_lock)
        try:
            approved, _base, _profile = self._approve()
        finally:
            event.remove(self.store.engine, "before_execute", observe_lock)
        self.assertEqual(approved.status_code, 201, approved.text)
        indices = [locked_tables.index(name) for name in (
            "career_profiles", "company_job_sources", "canonical_jobs",
            "job_postings", "company_contexts", "applications",
        )]
        self.assertEqual(indices, sorted(indices))

    def test_changed_feed_source_binding_fails_stale_after_source_lock(self):
        self._attach_reviewed_context()
        real_source_ids = reviewed_cover_letter._company_feed_source_ids
        calls = []

        def changed_binding(connection, job_id, *, lock_postings=False):
            result = real_source_ids(connection, job_id, lock_postings=lock_postings)
            calls.append(lock_postings)
            if lock_postings:
                return result | {"synthetic-changed-source"}
            return result

        before = self.store.count("documents")
        with patch.object(reviewed_cover_letter, "_company_feed_source_ids",
                          side_effect=changed_binding):
            response, base, _profile = self._approve(
                request_id="reviewed-cover-letter-binding-drift",
            )

        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"],
                         "COVER_LETTER_REVIEW_CONTEXT_STALE")
        self.assertEqual(calls, [False, True])
        self.assertEqual(self.store.count("documents"), before)
        with self.store.engine.connect() as connection:
            future = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == base["document_version"] + 1,
            )).mappings())
        self.assertEqual(future, [])

    def test_concurrent_approval_replay_and_reprepare_complete_without_deadlock(self):
        approved, base, profile = self._approve()
        self.assertEqual(approved.status_code, 201, approved.text)
        reviewed = approved.json()
        barrier = Barrier(2)
        approval_body = {
            "expected_profile_version": profile["version"],
            "expected_job_fingerprint": cover_letter_preview_fingerprint(self.job),
            "expected_base_document_version": base["document_version"],
            "style": "warm",
            "length": "concise",
            "preview_sha256": reviewed["preview_sha256"],
            "request_id": "reviewed-cover-letter-1",
        }

        def replay():
            barrier.wait(timeout=5)
            return self.client.post(
                f"/profiles/fixture/applications/{self.application_id}/cover-letter-reviews",
                json=approval_body,
            )

        def reprepare():
            barrier.wait(timeout=5)
            return self._reprepare(reviewed, base, profile)

        with ThreadPoolExecutor(max_workers=2) as executor:
            replay_future = executor.submit(replay)
            reprepare_future = executor.submit(reprepare)
            replay_response = replay_future.result(timeout=10)
            reprepare_response = reprepare_future.result(timeout=10)
        self.assertIn(replay_response.status_code, (201, 409), replay_response.text)
        self.assertEqual(reprepare_response.status_code, 200, reprepare_response.text)
        with self.store.engine.connect() as connection:
            promoted = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == reviewed["version"],
            )).mappings())
        self.assertEqual(sorted(row["kind"] for row in promoted),
                         ["cover-letter", "resume"])

    def test_unreviewed_foreign_or_changed_artifact_fails_closed(self):
        approved, base, profile = self._approve()
        self.assertEqual(approved.status_code, 201, approved.text)
        reviewed = approved.json()
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == reviewed["document_id"],
            )).mappings().one())
        original_context = dict(original["generation_context"])
        wrong_application = self._reprepare(
            {**reviewed, "document_id": "0" * 64}, base, profile,
        )
        self.assertEqual(wrong_application.status_code, 422, wrong_application.text)
        self.assertEqual(self.store.application(self.application_id)["document_version"],
                         base["document_version"])
        for mutation, value in (("unreviewed", {"review_status": "DRAFT"}),
                                ("foreign-job", {"job_id": "foreign-job"})):
            with self.subTest(mutation=mutation):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == reviewed["document_id"],
                    ).values(generation_context={**original_context, **value}))
                response = self._reprepare(reviewed, base, profile)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(self.store.application(self.application_id)["document_version"],
                                 base["document_version"])
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == reviewed["document_id"],
                    ).values(generation_context=original_context))

        path = self.output / self.application_id / original["files"]["pdf"]
        original_bytes = path.read_bytes()
        for mutation in ("missing-file", "changed-file"):
            with self.subTest(mutation=mutation):
                path.unlink()
                if mutation == "changed-file":
                    path.write_bytes(original_bytes + b"changed")
                response = self._reprepare(reviewed, base, profile)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(self.store.application(self.application_id)["document_version"],
                                 base["document_version"])
                path.write_bytes(original_bytes)

    def test_failed_promotion_rolls_back_resume_and_retry_promotes_once(self):
        approved, base, profile = self._approve()
        self.assertEqual(approved.status_code, 201, approved.text)
        reviewed = approved.json()

        with (patch("services.documents.generate._generate_document_artifact",
                    side_effect=RuntimeError("synthetic generation failure")),
              self.assertRaises(RuntimeError)):
            self._reprepare(reviewed, base, profile)
        self.assertEqual(self.store.application(self.application_id)["document_version"],
                         base["document_version"])
        generated_root = (self.output / self.application_id / profile["version"]
                          / str(reviewed["version"]))
        self.assertFalse(generated_root.exists())
        with self.store.engine.connect() as connection:
            future = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == reviewed["version"],
            )).mappings())
        self.assertEqual([row["kind"] for row in future], ["cover-letter"])

        retry = self._reprepare(reviewed, base, profile)
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertTrue(generated_root.is_dir())
        with self.store.engine.connect() as connection:
            promoted = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == reviewed["version"],
            )).mappings())
        self.assertEqual(sorted(row["kind"] for row in promoted),
                         ["cover-letter", "resume"])

    def test_crash_after_review_publish_reconciles_matching_orphan_on_retry(self):
        self._crash_after_review_directory_publish()
        application = self.store.application(self.application_id)
        with self.store.engine.connect() as connection:
            future = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == application["document_version"] + 1,
            )).mappings())
        self.assertEqual(future, [])
        review_root = self.output / self.application_id / application["profile_version"]
        orphan_directories = list(review_root.glob("reviewed-*"))
        self.assertEqual(len(orphan_directories), 1)

        retry, _base, _profile = self._approve(
            request_id="reviewed-cover-letter-crash-window",
        )
        self.assertEqual(retry.status_code, 201, retry.text)
        with self.store.engine.connect() as connection:
            recovered = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == application["document_version"] + 1,
                m.documents.c.kind == "cover-letter",
            )).mappings())
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["id"], retry.json()["document_id"])
        self.assertEqual(list(review_root.glob("reviewed-*")), orphan_directories)

    def test_crash_orphan_with_changed_bytes_fails_closed(self):
        self._crash_after_review_directory_publish()
        application = self.store.application(self.application_id)
        review_root = self.output / self.application_id / application["profile_version"]
        orphan = next(review_root.glob("reviewed-*"))
        pdf = orphan / "cover-letter.pdf"
        pdf.write_bytes(pdf.read_bytes() + b"changed after crash")

        retry, _base, _profile = self._approve(
            request_id="reviewed-cover-letter-crash-window",
        )
        self.assertEqual(retry.status_code, 422, retry.text)
        self.assertEqual(retry.json()["detail"]["code"],
                         "COVER_LETTER_REVIEW_ORPHAN_MISMATCH")
        with self.store.engine.connect() as connection:
            future = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == application["document_version"] + 1,
            )).mappings())
        self.assertEqual(future, [])

    def test_safe_rmtree_preserves_aliased_or_outside_target(self):
        target = self.root / "synthetic-preserved-target"
        target.mkdir(parents=True, exist_ok=True)
        sentinel = target / "sentinel.txt"
        sentinel.write_bytes(b"synthetic preserved bytes")
        application_root = self.output / self.application_id
        application_root.mkdir(parents=True, exist_ok=True)
        alias = application_root / "aliased-dir"
        try:
            if os.name == "nt":
                linked = subprocess.run(
                    ["cmd", "/d", "/c", "mklink", "/J", str(alias), str(target)],
                    check=False, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(linked.returncode, 0,
                                 "Synthetic directory junction could not be created")
            else:
                alias.symlink_to(target, target_is_directory=True)
            with self.assertRaises(reviewed_cover_letter.ReviewedCoverLetterError) as caught:
                reviewed_cover_letter._safe_rmtree(
                    alias, boundary_root=application_root, ignore_errors=False,
                )
            self.assertEqual(caught.exception.code, "COVER_LETTER_REVIEW_PATH_INVALID")
            reviewed_cover_letter._safe_rmtree(
                alias, boundary_root=application_root, ignore_errors=True,
            )
            self.assertEqual(sentinel.read_bytes(), b"synthetic preserved bytes")
            with self.assertRaises(reviewed_cover_letter.ReviewedCoverLetterError) as outside:
                reviewed_cover_letter._safe_rmtree(
                    target, boundary_root=application_root, ignore_errors=False,
                )
            self.assertEqual(outside.exception.code, "COVER_LETTER_REVIEW_PATH_INVALID")
            self.assertEqual(sentinel.read_bytes(), b"synthetic preserved bytes")
        finally:
            if os.name == "nt" and alias.is_junction():
                alias.rmdir()
            elif alias.is_symlink():
                alias.unlink()
            shutil.rmtree(target, ignore_errors=True)

    def test_orphan_reconcile_rejects_destination_alias_and_preserves_target(self):
        profile = self.store.profile("fixture")
        base = self.store.application(self.application_id)
        document_id = identity(
            "reviewed-cover-letter", self.application_id,
            base["document_version"], base["document_version"] + 1,
        )
        version_root = self.output / self.application_id / str(profile["version"])
        version_root.mkdir(parents=True, exist_ok=True)
        destination = version_root / f"reviewed-{document_id}"
        target = version_root / "synthetic-orphan-alias-target"
        target.mkdir(parents=True, exist_ok=True)
        sentinel = target / "sentinel.txt"
        sentinel.write_bytes(b"synthetic target")
        try:
            if os.name == "nt":
                linked = subprocess.run(
                    ["cmd", "/d", "/c", "mklink", "/J", str(destination), str(target)],
                    check=False, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(linked.returncode, 0,
                                 "Synthetic directory junction could not be created")
            else:
                destination.symlink_to(target, target_is_directory=True)
            with patch.object(reviewed_cover_letter, "_read_confined_artifact_windows") as reader:
                with self.assertRaises(reviewed_cover_letter.ReviewedCoverLetterError) as caught:
                    reviewed_cover_letter._reconcile_matching_orphan(
                        destination,
                        {"files": {"docx": "cover-letter.docx", "pdf": "cover-letter.pdf",
                                   "txt": "cover-letter.txt"}},
                        ["Synthetic"],
                        configured_application_root=self.output / self.application_id,
                        relative=f"{profile['version']}/reviewed-{document_id}",
                    )
            self.assertEqual(caught.exception.code, "COVER_LETTER_REVIEW_ORPHAN_MISMATCH")
            reader.assert_not_called()
            self.assertEqual(sentinel.read_bytes(), b"synthetic target")
        finally:
            if os.name == "nt" and destination.is_junction():
                destination.rmdir()
            elif destination.is_symlink():
                destination.unlink()
            shutil.rmtree(target, ignore_errors=True)

    @unittest.skipUnless(os.name == "nt", "Windows confined orphan read check")
    def test_crash_orphan_reconcile_uses_windows_confined_reader(self):
        self._crash_after_review_directory_publish()
        with patch.object(
                reviewed_cover_letter,
                "_read_confined_artifact_windows",
                wraps=reviewed_cover_letter._read_confined_artifact_windows,
        ) as reader:
            retry, _base, _profile = self._approve(
                request_id="reviewed-cover-letter-crash-window",
            )
        self.assertEqual(retry.status_code, 201, retry.text)
        self.assertEqual(reader.call_count, 4)

    def test_orphan_reconcile_validates_in_memory_without_second_content_read(self):
        self._crash_after_review_directory_publish()
        application = self.store.application(self.application_id)
        review_root = self.output / self.application_id / application["profile_version"]
        orphan = next(review_root.glob("reviewed-*"))

        read_bytes_calls: list[Path] = []
        read_text_calls: list[Path] = []
        orig_read_bytes = Path.read_bytes
        orig_read_text = Path.read_text

        def tracked_read_bytes(path_self: Path, *args, **kwargs):
            if path_self.parent == orphan:
                read_bytes_calls.append(path_self)
            return orig_read_bytes(path_self, *args, **kwargs)

        def tracked_read_text(path_self: Path, *args, **kwargs):
            if path_self.parent == orphan:
                read_text_calls.append(path_self)
            return orig_read_text(path_self, *args, **kwargs)

        with (patch.object(
                reviewed_cover_letter,
                "validate_generated_outputs",
                wraps=reviewed_cover_letter.validate_generated_outputs,
              ) as path_validator,
              patch.object(Path, "read_bytes", tracked_read_bytes),
              patch.object(Path, "read_text", tracked_read_text)):
            retry, _base, _profile = self._approve(
                request_id="reviewed-cover-letter-crash-window",
            )
        self.assertEqual(retry.status_code, 201, retry.text)
        # Only staging is validated by path; orphan reconciliation validates bytes in memory.
        self.assertEqual(path_validator.call_count, 1)
        validated_paths = path_validator.call_args.args[0]
        self.assertFalse(any(Path(p).parent == orphan for p in validated_paths.values()))
        if reviewed_cover_letter._uses_windows_confined_reader():
            self.assertEqual(read_text_calls, [])
            self.assertEqual(read_bytes_calls, [])
        else:
            # The POSIX reader opens the orphan manifest once as text and each of the
            # three artifacts once as bytes; nothing is read a second time.
            self.assertEqual(read_text_calls, [orphan / reviewed_cover_letter._ORPHAN_MANIFEST])
            self.assertEqual(len(read_bytes_calls), 3)

    def test_orphan_reconcile_refuses_malformed_or_mismatched_format_with_matching_hash(self):
        self._crash_after_review_directory_publish()
        application = self.store.application(self.application_id)
        review_root = self.output / self.application_id / application["profile_version"]
        orphan = next(review_root.glob("reviewed-*"))
        manifest_path = orphan / reviewed_cover_letter._ORPHAN_MANIFEST
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        pdf_path = orphan / "cover-letter.pdf"
        malformed_pdf = b"%PDF-1.4\nmalformed-synthetic-body"
        pdf_path.write_bytes(malformed_pdf)
        manifest["sha256"]["pdf"] = hashlib.sha256(malformed_pdf).hexdigest()
        manifest_path.write_text(
            json.dumps(manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        retry, _base, _profile = self._approve(
            request_id="reviewed-cover-letter-crash-window",
        )
        self.assertEqual(retry.status_code, 422, retry.text)
        self.assertEqual(retry.json()["detail"]["code"],
                         "COVER_LETTER_REVIEW_ORPHAN_MISMATCH")

    def test_orphan_reconcile_preserves_windows_crlf_refusal_and_posix_newline_compat(self):
        self._crash_after_review_directory_publish()
        application = self.store.application(self.application_id)
        review_root = self.output / self.application_id / application["profile_version"]
        orphan = next(review_root.glob("reviewed-*"))
        manifest_path = orphan / reviewed_cover_letter._ORPHAN_MANIFEST
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        txt_path = orphan / "cover-letter.txt"
        crlf_txt = (
            txt_path.read_bytes()
            .decode("utf-8")
            .replace("\r\n", "\n")
            .replace("\n", "\r\n")
            .encode("utf-8")
        )
        txt_path.write_bytes(crlf_txt)
        manifest["sha256"]["txt"] = hashlib.sha256(crlf_txt).hexdigest()
        manifest_path.write_text(
            json.dumps(manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        if os.name == "nt":
            win_retry, _base, _profile = self._approve(
                request_id="reviewed-cover-letter-crash-window",
            )
            self.assertEqual(win_retry.status_code, 422, win_retry.text)
            self.assertEqual(win_retry.json()["detail"]["code"],
                             "COVER_LETTER_REVIEW_ORPHAN_MISMATCH")

        with patch.object(reviewed_cover_letter, "_uses_windows_confined_reader", return_value=False):
            posix_retry, _base, _profile = self._approve(
                request_id="reviewed-cover-letter-crash-window",
            )
        self.assertEqual(posix_retry.status_code, 201, posix_retry.text)

    def test_pre_publish_alias_refuses_publish_and_cleanup_deletion(self):
        real_check = reviewed_cover_letter._has_reparse_component
        calls = {"count": 0}

        def alias_appears_before_publish(path):
            calls["count"] += 1
            if calls["count"] >= 3:
                return True
            return real_check(path)

        with (patch.object(reviewed_cover_letter, "_has_reparse_component",
                           side_effect=alias_appears_before_publish),
              patch.object(reviewed_cover_letter, "publish_directory") as publish,
              patch.object(reviewed_cover_letter.shutil, "rmtree") as rmtree):
            approved, base, _profile = self._approve(
                request_id="reviewed-cover-letter-pre-publish-alias",
            )
        self.assertEqual(approved.status_code, 422, approved.text)
        self.assertEqual(approved.json()["detail"]["code"], "COVER_LETTER_REVIEW_PATH_INVALID")
        publish.assert_not_called()
        rmtree.assert_not_called()
        with self.store.engine.connect() as connection:
            future = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.version == base["document_version"] + 1,
            )).mappings())
        self.assertEqual(future, [])


if __name__ == "__main__":
    unittest.main()
