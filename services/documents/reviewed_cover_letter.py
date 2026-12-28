"""Materialize an explicitly approved cover-letter preview for one application."""
from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import re
import shutil
import stat
from pathlib import Path
from uuid import uuid4

from docx import Document
from docx.shared import Pt
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.documents.artifacts import atomic_generate, publish_directory
from services.documents.company_claim_sources import (
    company_claim_sources,
    saved_letter_claim_sources,
)
from services.documents.cover_letter import COVER_LETTER_TEMPLATE, build_cover_letter, require_verified_company, with_verified_company_identity
from services.company_discovery.company_context import company_identity_verified
from services.documents.cover_letter_preview import cover_letter_preview_fingerprint
from services.company_discovery.company_context import approved_company_context_for_job
from services.documents.failure_status import (
    validate_generated_output_bytes,
    validate_generated_outputs,
)
from services.documents.language import (
    resolve_language_metadata,
    set_docx_run_language,
    set_pdf_document_language,
)
from services.documents.render import render_pdf
from services.documents.validation import (
    expected_source_fact_fingerprints,
    validate_assertions,
)
from services.documents.private_storage import (
    PrivateStorageError,
    create_private_directory,
)


class ReviewedCoverLetterError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _company_feed_source_ids(connection, job_id: str, *, lock_postings=False) -> set[str]:
    query = select(m.postings.c.source).where(
        m.postings.c.job_id == job_id,
        m.postings.c.source.like("company-feed:%"),
    ).order_by(m.postings.c.source)
    if lock_postings:
        query = query.with_for_update()
    values = connection.execute(query).scalars()
    return {
        value.removeprefix("company-feed:") for value in values
        if isinstance(value, str) and value.startswith("company-feed:")
        and value.removeprefix("company-feed:")
    }


_ORPHAN_MANIFEST = ".reviewed-cover-letter.json"


def _is_reparse(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _has_reparse_component(path: Path) -> bool:
    """Return true when a configured path crosses a filesystem alias."""
    try:
        absolute = path.absolute()
        current = Path(absolute.anchor)
        for part in absolute.parts[1:]:
            current = current / part
            if _is_reparse(current):
                return True
        return False
    except (OSError, RuntimeError, ValueError):
        return True


def _safe_rmtree(path: Path, *, boundary_root: Path, ignore_errors: bool = False) -> None:
    """Remove a directory only while it remains unaliased inside boundary_root."""
    try:
        if _has_reparse_component(path):
            raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
        resolved = path.resolve(strict=False)
        if not resolved.is_relative_to(boundary_root):
            raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
    except ReviewedCoverLetterError:
        if ignore_errors:
            return
        raise
    except (OSError, RuntimeError, ValueError):
        if ignore_errors:
            return
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID") from None
    shutil.rmtree(path, ignore_errors=ignore_errors)


def _artifact_parts(relative: object) -> list[str]:
    """Validate stored slash-separated names before native path normalization."""
    if not isinstance(relative, str) or any(c in relative for c in ("\\", ":", "\x00")):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
    parts = relative.split("/")
    # Empty components include rooted paths. Windows can strip trailing dots
    # and spaces, so reject those aliases as well as literal dot segments.
    if any(part in ("", ".", "..") or part.endswith((".", " ")) for part in parts):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
    return parts


def _saved_artifact_path(application_root: Path, relative: object) -> Path:
    path = application_root.joinpath(*_artifact_parts(relative))
    if _has_reparse_component(path):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID") from None
    if not resolved.is_relative_to(application_root):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
    return path


def _uses_windows_confined_reader() -> bool:
    return os.name == "nt"


def _windows_handle_info(handle, *, directory: bool) -> str:
    """Return a normalized path for a disk handle, refusing uncertain metadata."""
    import ctypes
    from ctypes import wintypes

    class AttributeTagInfo(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("reparse_tag", wintypes.DWORD)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_info = kernel.GetFileInformationByHandleEx
    get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    get_info.restype = wintypes.BOOL
    info = AttributeTagInfo()
    if not get_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise OSError(ctypes.get_last_error(), "file handle metadata unavailable")
    is_directory = bool(info.attributes & 0x10)
    if (info.attributes & 0x400) or is_directory != directory:
        raise ValueError("file handle type is unsafe")
    get_type = kernel.GetFileType
    get_type.argtypes = [wintypes.HANDLE]
    get_type.restype = wintypes.DWORD
    if get_type(handle) != 1:  # FILE_TYPE_DISK
        raise ValueError("file handle is not a disk file")

    get_final = kernel.GetFinalPathNameByHandleW
    get_final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_final.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = get_final(handle, buffer, len(buffer), 0x2)  # normalized NT volume path
    if length == 0 or length >= len(buffer):
        raise OSError(ctypes.get_last_error(), "normalized handle path unavailable")
    return buffer.value.rstrip("\\")


def _read_confined_artifact_windows(application_root: Path, relative: str) -> bytes:
    """Read through checked Windows handles rooted at the configured path."""
    parts = _artifact_parts(relative)

    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                            wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    invalid = ctypes.c_void_p(-1).value
    handles = []

    def open_component(path: Path, *, directory: bool) -> str:
        flags = 0x00200000 | (0x02000000 if directory else 0)
        handle = create_file(str(path), 0x80000000 if not directory else 0x80,
                             0x1, None, 3, flags, None)
        if handle == invalid:
            raise OSError(ctypes.get_last_error(), "confined artifact open failed")
        handles.append(handle)
        return _windows_handle_info(handle, directory=directory)

    try:
        root = Path(application_root).absolute()
        if not root.anchor:
            raise ValueError("artifact root is not absolute")
        current = Path(root.anchor)
        root_final = open_component(current, directory=True)
        for part in root.parts[1:]:
            current = current / part
            child_final = open_component(current, directory=True)
            expected = root_final.rstrip("\\") + "\\" + str(part)
            if child_final.casefold() != expected.casefold():
                raise ValueError("artifact root component identity is indeterminate")
            root_final = child_final
        trusted_root_final = root_final
        for part in parts[:-1]:
            current = current / part
            child_final = open_component(current, directory=True)
            if not child_final.casefold().startswith(
                    (trusted_root_final.rstrip("\\") + "\\").casefold()):
                raise ValueError("artifact directory escapes its root")

        current = current / parts[-1]
        handle = create_file(str(current), 0x80000000, 0x1, None, 3,
                             0x00200000, None)
        if handle == invalid:
            raise OSError(ctypes.get_last_error(), "confined artifact open failed")
        handles.append(handle)
        final_path = _windows_handle_info(handle, directory=False)
        if not final_path.casefold().startswith(
                (trusted_root_final.rstrip("\\") + "\\").casefold()):
            raise ValueError("artifact file escapes its root")

        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        handles.remove(handle)
        try:
            stream = os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise
        with stream:
            data = stream.read()
            if _windows_handle_info(handle, directory=False) != final_path:
                raise ValueError("artifact handle identity changed")
        return data
    finally:
        for handle in reversed(handles):
            kernel.CloseHandle(handle)


def _read_confined_artifact_posix(application_root: Path, relative: str) -> bytes:
    """Read a saved artifact through a no-follow descriptor-relative walk."""
    parts = _artifact_parts(relative)

    nofollow = getattr(os, "O_NOFOLLOW", None)
    directory_flag = getattr(os, "O_DIRECTORY", None)
    if (not nofollow or not directory_flag or os.open not in getattr(os, "supports_dir_fd", ())):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")

    directory_flags = os.O_RDONLY | directory_flag | nofollow | getattr(os, "O_CLOEXEC", 0)
    file_flags = (os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
                  | getattr(os, "O_CLOEXEC", 0))
    descriptors: list[int] = []

    def open_directory(name: str, parent_fd: int | None = None) -> int:
        kwargs = {} if parent_fd is None else {"dir_fd": parent_fd}
        descriptor = os.open(name, directory_flags, **kwargs)
        descriptors.append(descriptor)
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
        return descriptor

    try:
        root = Path(application_root).absolute()
        if not root.anchor:
            raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
        current_fd = open_directory(root.anchor)
        for component in root.parts[1:]:
            current_fd = open_directory(component, current_fd)
        for component in parts[:-1]:
            current_fd = open_directory(component, current_fd)

        file_fd = os.open(parts[-1], file_flags, dir_fd=current_fd)
        descriptors.append(file_fd)
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_CONTENT_CHANGED")
        with os.fdopen(file_fd, "rb", closefd=False) as stream:
            return stream.read()
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID") from None
        raise
    finally:
        close_error = None
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError as error:
                close_error = close_error or error
        if close_error is not None:
            raise close_error


def _validate_saved_artifacts(output_dir: str | Path, application_id: str,
                              record: dict) -> None:
    configured_root = Path(output_dir)
    windows_reader = _uses_windows_confined_reader()
    # Every platform needs the canonical identity grammar before a request-derived
    # value can name a filesystem component; the POSIX reader walks the same path.
    if (not isinstance(application_id, str)
            or re.fullmatch(r"[0-9a-f]{64}", application_id) is None):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
    # Application IDs are identity() digests. Reconstruct the validated path
    # component so request text never becomes a filesystem path directly.
    application_path_id = f"{int(application_id, 16):064x}"
    if windows_reader:
        configured_root = configured_root.absolute()
    configured_application_root = configured_root / application_path_id
    if (_has_reparse_component(configured_root)
            or _has_reparse_component(configured_application_root)):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
    try:
        root = configured_root.resolve()
        application_root = configured_application_root.resolve()
    except (OSError, RuntimeError, ValueError):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID") from None
    if not application_root.is_relative_to(root):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")

    files = record.get("files")
    expected_hashes = record.get("sha256")
    if not isinstance(files, dict) or not isinstance(expected_hashes, dict):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_CONTENT_CHANGED")
    for extension in ("docx", "pdf", "txt"):
        _saved_artifact_path(application_root, files.get(extension))
        expected_hash = expected_hashes.get(extension)
        try:
            if windows_reader:
                data = _read_confined_artifact_windows(
                    configured_application_root, files[extension],
                )
            else:
                data = _read_confined_artifact_posix(application_root, files[extension])
            actual_hash = hashlib.sha256(data).hexdigest()
        except ReviewedCoverLetterError:
            raise
        except ValueError:
            if windows_reader:
                raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID") from None
            raise
        except OSError:
            raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_CONTENT_CHANGED") from None
        if (not isinstance(expected_hash, str) or len(expected_hash) != 64
                or actual_hash != expected_hash):
            raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_CONTENT_CHANGED")


def _write_orphan_manifest(staging: Path, record: dict) -> None:
    context = record["generation_context"]
    payload = {
        "schema_version": 1,
        "document_id": record["id"],
        "application_id": record["application_id"],
        "version": record["version"],
        "profile_version": record["profile_version"],
        "preview_sha256": context["reviewed_preview_sha256"],
        "request_id": context["approval_request_id"],
        "files": record["files"],
        "sha256": record["sha256"],
    }
    encoded = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ) + "\n"
    atomic_generate(
        staging / _ORPHAN_MANIFEST,
        lambda path: path.write_text(encoded, encoding="utf-8", newline="\n"),
    )


def _reconcile_matching_orphan(
    destination: Path,
    record: dict,
    paragraphs: list[str],
    *,
    configured_application_root: Path | None = None,
    relative: str | None = None,
) -> dict:
    try:
        if (_has_reparse_component(destination)
                or _is_reparse(destination)
                or not destination.is_dir()):
            raise ValueError("review directory is unavailable")
        expected_names = {
            *(Path(relative_path).name for relative_path in record["files"].values()),
            _ORPHAN_MANIFEST,
        }
        children = list(destination.iterdir())
        if ({child.name for child in children} != expected_names
                or any(_is_reparse(child) or not child.is_file() for child in children)):
            raise ValueError("review directory contents differ")
        windows_reader = (
            _uses_windows_confined_reader()
            and configured_application_root is not None
            and relative is not None
        )
        if windows_reader:
            manifest_bytes = _read_confined_artifact_windows(
                configured_application_root, f"{relative}/{_ORPHAN_MANIFEST}",
            )
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        else:
            manifest = json.loads((destination / _ORPHAN_MANIFEST).read_text(encoding="utf-8"))
        context = record["generation_context"]
        expected = {
            "schema_version": 1,
            "document_id": record["id"],
            "application_id": record["application_id"],
            "version": record["version"],
            "profile_version": record["profile_version"],
            "preview_sha256": context["reviewed_preview_sha256"],
            "request_id": context["approval_request_id"],
            "files": record["files"],
        }
        if (not isinstance(manifest, dict)
                or {key: manifest.get(key) for key in expected} != expected
                or set(manifest) != {*expected, "sha256"}
                or not isinstance(manifest.get("sha256"), dict)
                or set(manifest["sha256"]) != {"docx", "pdf", "txt"}):
            raise ValueError("review manifest identity differs")
        paths = {
            extension: destination / Path(record["files"][extension]).name
            for extension in ("docx", "pdf", "txt")
        }
        data_by_ext: dict[str, bytes] = {}
        for extension, path in paths.items():
            expected_hash = manifest["sha256"].get(extension)
            if windows_reader:
                data = _read_confined_artifact_windows(
                    configured_application_root, record["files"][extension],
                )
            else:
                data = path.read_bytes()
            if (not isinstance(expected_hash, str) or len(expected_hash) != 64
                    or hashlib.sha256(data).hexdigest() != expected_hash):
                raise ValueError("review artifact hash differs")
            data_by_ext[extension] = data
        txt_content = data_by_ext["txt"].decode("utf-8")
        if not windows_reader:
            txt_content = txt_content.replace("\r\n", "\n").replace("\r", "\n")
        if txt_content != "\n".join(paragraphs) + "\n":
            raise ValueError("review text differs")
        if [paragraph.text for paragraph in Document(io.BytesIO(data_by_ext["docx"])).paragraphs] != paragraphs:
            raise ValueError("review document differs")
        validate_generated_output_bytes(data_by_ext, expected_sha256=manifest["sha256"])
        return {**record, "sha256": dict(manifest["sha256"])}
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_ORPHAN_MISMATCH") from None


def materialize_reviewed_preview(
    store,
    output_dir: str | Path,
    *,
    profile: dict,
    job: dict,
    application_id: str,
    expected_base_document_version: int,
    preview: dict,
    preview_sha256: str,
    request_id: str,
    reviewed_text: str | None = None,
) -> dict:
    """Persist one immutable future-version row without promoting the application."""
    if (not isinstance(application_id, str)
            or re.fullmatch(r"[0-9a-f]{64}", application_id) is None):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
    # Application IDs are identity() digests. Reconstruct the validated path
    # component so request text never becomes a filesystem path directly.
    application_path_id = f"{int(application_id, 16):064x}"
    text = preview["preview_text"] if reviewed_text is None else reviewed_text
    if (not isinstance(text, str) or not text.strip() or len(text) > 20000
            or "\r" in text or "\x00" in text
            or hashlib.sha256(text.encode("utf-8")).hexdigest() != preview_sha256):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PREVIEW_MISMATCH")
    preferred_fact_ids = None
    ai_task = preview.get("ai_task")
    if isinstance(ai_task, dict) and ai_task.get("status") == "READY":
        selected = ai_task.get("selected_fact_ids")
        if (not isinstance(selected, list) or not selected
                or any(not isinstance(fact_id, str) or not fact_id.strip()
                       for fact_id in selected)
                or len(set(selected)) != len(selected)
                or preview.get("fact_ids") != selected):
            raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PREVIEW_MISMATCH")
        preferred_fact_ids = list(selected)
    application = store.application(application_id)
    if application["profile_id"] != profile["id"] or application["job_id"] != job["id"]:
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_SCOPE_MISMATCH")
    if application["document_version"] != expected_base_document_version:
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_BASE_STALE")

    target_version = expected_base_document_version + 1
    document_id = identity(
        "reviewed-cover-letter", application_id,
        expected_base_document_version, target_version,
    )
    language_metadata = resolve_language_metadata(
        store, profile["id"], job["id"], application_id=application_id,
    )
    with store.engine.connect() as identity_connection:
        require_verified_company(company_identity_verified(
            identity_connection, job["id"], job["company_id"], profile["id"],
            job.get("company")))
    generated_paragraphs, generated_context = build_cover_letter(
        profile, with_verified_company_identity(job), profile["facts"], preview["style"], preview["length"],
        preferred_fact_ids=preferred_fact_ids,
    )
    if ("\n\n".join(generated_paragraphs) != preview["preview_text"]
            or generated_context["fact_ids"] != preview["fact_ids"]):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PREVIEW_MISMATCH")
    source_fact_fingerprints = expected_source_fact_fingerprints(
        profile, generated_context["fact_ids"],
    )
    if preview.get("source_fact_fingerprints") != source_fact_fingerprints:
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PREVIEW_MISMATCH")
    trusted_company_context = generated_context.get("company_context")
    trusted_company_claims = (
        company_claim_sources(trusted_company_context)
        if trusted_company_context else []
    )
    if (trusted_company_context
            and trusted_company_context.get("content_origin") == "GENERATED"
            and not all(claim["sources"] for claim in trusted_company_claims)):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PREVIEW_MISMATCH")
    if preview.get("company_claims") != trusted_company_claims:
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PREVIEW_MISMATCH")
    paragraphs = generated_paragraphs if reviewed_text is None else text.splitlines()
    context = {
        **generated_context,
        **language_metadata,
        "review_status": "APPROVED",
        "approval_request_id": request_id,
        "reviewed_preview_sha256": preview_sha256,
        "base_document_version": expected_base_document_version,
        "profile_id": profile["id"],
        "profile_version": profile["version"],
        "job_id": job["id"],
        "job_fingerprint": preview["job_fingerprint"],
        "style": preview["style"],
        "length": preview["length"],
        "source_fact_fingerprints": source_fact_fingerprints,
        "company_claims": preview.get("company_claims", []),
        "provenance_schema": 1,
    }
    if preferred_fact_ids is not None:
        context["ai_selected_fact_ids"] = list(preferred_fact_ids)
    if reviewed_text is None:
        claim_validation = validate_assertions(
            "cover-letter", paragraphs, profile, generated_context["fact_ids"], job["title"],
            COVER_LETTER_TEMPLATE, generation_context=context,
        )
    else:
        from services.documents.validation import validate_reviewed_cover_letter_edit
        claim_validation = validate_reviewed_cover_letter_edit(
            paragraphs, profile, generated_context["fact_ids"], preview.get("company_claims"),
            baseline_text=preview.get("preview_text"),
        )
        context["user_edited"] = True
        context["edited_text_sha256"] = preview_sha256
        context["generated_preview_sha256"] = hashlib.sha256(
            preview["preview_text"].encode("utf-8"),
        ).hexdigest()
    context["claim_validation"] = claim_validation

    configured_root = Path(output_dir)
    configured_application_root = configured_root / application_path_id
    relative = f"{profile['version']}/reviewed-{document_id}"
    configured_destination = configured_application_root / relative
    # Check the lexical path before resolve() hides aliases. Fresh approval must
    # enforce the same boundary as saved-artifact replay, even for in-root targets.
    if _has_reparse_component(configured_destination):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
    try:
        output_root = configured_root.resolve()
        application_root = configured_application_root.resolve()
        destination = configured_destination.resolve()
    except (OSError, RuntimeError, ValueError):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID") from None
    if (not application_root.is_relative_to(output_root)
            or not destination.is_relative_to(application_root)):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
    staging = destination.with_name(f".{destination.name}.staging-{uuid4().hex}")
    if _has_reparse_component(staging):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
    if os.name == "nt":
        try:
            # Verification failure can leave this unique leaf empty. Do not
            # widen cleanup here; no sensitive writer has run at this point.
            create_private_directory(
                staging, create_parents=True, create_only=True,
            )
        except PrivateStorageError:
            raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID") from None
    else:
        staging.mkdir(parents=True, exist_ok=False)
    published = False
    try:
        document = Document()
        document.styles["Normal"].font.name = "Arial"
        document.styles["Normal"].font.size = Pt(11)
        for text in paragraphs:
            paragraph = document.add_paragraph(text)
            for run in paragraph.runs:
                set_docx_run_language(run, language_metadata["document_language"])
        paths = {
            "docx": staging / "cover-letter.docx",
            "pdf": staging / "cover-letter.pdf",
            "txt": staging / "cover-letter.txt",
        }
        atomic_generate(paths["docx"], document.save)
        atomic_generate(paths["txt"], lambda path: path.write_text(
            "\n".join(paragraphs) + "\n", encoding="utf-8", newline="\n",
        ))
        atomic_generate(paths["pdf"], lambda path: render_pdf(path, paragraphs))
        set_pdf_document_language(paths["pdf"], language_metadata["document_language"])
        validate_generated_outputs(paths)
        record = {
            "id": document_id,
            "application_id": application_id,
            "kind": "cover-letter",
            "version": target_version,
            "profile_version": profile["version"],
            "files": {kind: f"{relative}/{path.name}" for kind, path in paths.items()},
            "fact_ids": generated_context["fact_ids"],
            "sha256": {kind: hashlib.sha256(path.read_bytes()).hexdigest()
                       for kind, path in paths.items()},
            "template": COVER_LETTER_TEMPLATE,
            "created_at": now(),
            "generation_model": "deterministic-reviewed-preview-v1",
            "generation_context": context,
        }
        _write_orphan_manifest(staging, record)
        with store.engine.begin() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            # Keep prepare's profile/job/application order, but acquire source
            # locks before canonical job/posting locks to match feed ingestion.
            current_profile_version = connection.execute(
                select(m.profiles.c.version).where(
                    m.profiles.c.id == profile["id"],
                ).with_for_update(),
            ).scalar_one_or_none()
            candidate_source_ids = _company_feed_source_ids(connection, job["id"])
            locked_sources = []
            if candidate_source_ids:
                locked_sources = list(connection.execute(select(m.company_sources).where(
                    m.company_sources.c.id.in_(candidate_source_ids),
                ).order_by(m.company_sources.c.id).with_for_update()).mappings())
            if {row["id"] for row in locked_sources} != candidate_source_ids:
                raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_CONTEXT_STALE")
            current_job = connection.execute(
                select(m.jobs, m.companies.c.name.label("company")).select_from(
                    m.jobs.join(m.companies, m.jobs.c.company_id == m.companies.c.id)
                ).where(m.jobs.c.id == job["id"]).with_for_update(),
            ).mappings().one_or_none()
            if current_job is not None:
                # A link can change while waiting for source locks. Recheck
                # under posting locks and fail stale without locking a newly
                # observed source after the canonical job is held.
                locked_source_ids = _company_feed_source_ids(
                    connection, job["id"], lock_postings=True,
                )
                if locked_source_ids != candidate_source_ids:
                    raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_CONTEXT_STALE")
                if any(row["company_id"] != current_job["company_id"]
                       for row in locked_sources):
                    raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_CONTEXT_STALE")
                for source_id in sorted(candidate_source_ids):
                    connection.execute(select(m.company_contexts.c.id).where(
                        m.company_contexts.c.company_source_id == source_id,
                    ).order_by(m.company_contexts.c.version.desc()).limit(1)
                     .with_for_update()).first()
            locked = dict(connection.execute(select(m.applications).where(
                m.applications.c.id == application_id,
            ).with_for_update()).mappings().one())
            if (locked["profile_id"] != profile["id"] or locked["job_id"] != job["id"]):
                raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_SCOPE_MISMATCH")
            if locked["document_version"] != expected_base_document_version:
                raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_BASE_STALE")
            current_context = (approved_company_context_for_job(
                connection, job["id"], job["company_id"], profile["id"], store=store,
            ) if current_job is not None else None)
            if (current_profile_version != profile["version"]
                    or current_job is None
                    or cover_letter_preview_fingerprint(
                        dict(current_job), approved_company_context=current_context,
                    ) != preview["job_fingerprint"]):
                raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_CONTEXT_STALE")
            existing = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == application_id,
                m.documents.c.version == target_version,
                m.documents.c.kind == "cover-letter",
            )).mappings())
            if existing:
                if len(existing) != 1 or existing[0]["id"] != document_id:
                    raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_VERSION_CONFLICT")
                saved = dict(existing[0])
                saved_context = saved.get("generation_context")
                if (not isinstance(saved_context, dict)
                        or saved_context.get("review_status") != "APPROVED"
                        or saved_context.get("approval_request_id") != request_id
                        or saved_context.get("reviewed_preview_sha256") != preview_sha256):
                    raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_VERSION_CONFLICT")
                try:
                    saved_fingerprints = expected_source_fact_fingerprints(
                        profile, saved.get("fact_ids"),
                    )
                except ValueError:
                    raise ReviewedCoverLetterError(
                        "COVER_LETTER_REVIEW_CONTENT_CHANGED",
                    ) from None
                saved_claims = saved_letter_claim_sources({
                    **saved, "profile_id": application["profile_id"],
                })
                if (saved_context.get("provenance_schema") != 1
                        or saved_context.get("source_fact_fingerprints")
                        != saved_fingerprints
                        or saved_claims is None
                        or saved_context.get("company_claims") != saved_claims):
                    raise ReviewedCoverLetterError(
                        "COVER_LETTER_REVIEW_CONTENT_CHANGED",
                    )
                _validate_saved_artifacts(output_dir, application_id, saved)
                _safe_rmtree(staging, boundary_root=application_root)
                return _result(saved, replayed=True)
            if (_has_reparse_component(configured_destination)
                    or _has_reparse_component(staging)):
                raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_PATH_INVALID")
            if destination.exists() or _is_reparse(destination):
                record = _reconcile_matching_orphan(
                    destination,
                    record,
                    paragraphs,
                    configured_application_root=configured_application_root.absolute(),
                    relative=relative,
                )
            else:
                publish_directory(staging, destination)
                published = True
            connection.execute(m.documents.insert().values(**record))
        return _result(record, replayed=False)
    except Exception:
        if published:
            _safe_rmtree(destination, boundary_root=application_root, ignore_errors=True)
        raise
    finally:
        _safe_rmtree(staging, boundary_root=application_root, ignore_errors=True)


def _result(record: dict, *, replayed: bool) -> dict:
    context = record["generation_context"]
    return {
        "application_id": record["application_id"],
        "document_id": record["id"],
        "base_document_version": context["base_document_version"],
        "version": record["version"],
        "preview_sha256": context["reviewed_preview_sha256"],
        "sha256": record["sha256"],
        "replayed": replayed,
    }


def resolve_reviewed_cover_letter(
    connection,
    output_dir: str | Path,
    *,
    application: dict,
    profile: dict,
    job: dict,
    document_id: str,
    preview_sha256: str,
) -> dict:
    """Resolve and re-hash the exact approved future-version document row."""
    rows = list(connection.execute(select(m.documents).where(
        m.documents.c.application_id == application["id"],
        m.documents.c.version == application["document_version"] + 1,
        m.documents.c.kind == "cover-letter",
    )).mappings())
    if len(rows) != 1 or rows[0]["id"] != document_id:
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_SELECTION_INVALID")
    row = dict(rows[0])
    raw_context = row.get("generation_context")
    if raw_context is None:
        context = {}
    elif isinstance(raw_context, dict):
        context = raw_context
    else:
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_SELECTION_STALE")
    if (context.get("provenance_schema") != 1
            or context.get("review_status") != "APPROVED"
            or context.get("base_document_version") != application["document_version"]
            or context.get("profile_id") != application["profile_id"]
            or context.get("profile_version") != profile["version"]
            or context.get("job_id") != application["job_id"]
            or context.get("job_fingerprint") != cover_letter_preview_fingerprint(
                job, approved_company_context=(job.get("attributes") or {}).get(
                    "approved_company_context"),
            )
            or context.get("reviewed_preview_sha256") != preview_sha256):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_SELECTION_STALE")
    try:
        expected_fingerprints = expected_source_fact_fingerprints(
            profile, row.get("fact_ids"),
        )
    except ValueError:
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_SELECTION_STALE") from None
    if context.get("source_fact_fingerprints") != expected_fingerprints:
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_SELECTION_STALE")
    expected_claims = saved_letter_claim_sources({
        **row, "profile_id": application["profile_id"],
    })
    if (expected_claims is None
            or context.get("company_claims") != expected_claims):
        raise ReviewedCoverLetterError("COVER_LETTER_REVIEW_SELECTION_STALE")
    _validate_saved_artifacts(output_dir, application["id"], row)
    return row
