"""Store unreviewed base resumes locally; never turn file contents into facts."""
from __future__ import annotations

from contextlib import ExitStack, nullcontext
from io import BytesIO
import hashlib
import os
import stat
from pathlib import Path
import tempfile
import unicodedata
from zipfile import BadZipFile, ZipFile

from sqlalchemy import select

from packages.domain.filesystem_bounds import (
    FilesystemOperationTimeout,
    bounded_filesystem_call,
    bounded_filesystem_cleanup,
)
from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.documents.private_storage import (
    PrivateStorageCreationError, PrivateStorageError, create_private_directory,
    require_private_directory,
    require_private_file_descriptor,
)


MAX_UPLOAD_BYTES = 10 * 1024 * 1024
DOCUMENT_KINDS = ('BASE_RESUME', 'MASTER_RESUME', 'TAILORED_RESUME', 'COVER_LETTER',
                  'APPLICATION_ANSWER_EXPORT', 'SUPPORTING_DOCUMENT', 'CERTIFICATION')
MEDIA_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "txt": "text/plain",
}
FILESYSTEM_TIMEOUT_SECONDS = 5.0


class UploadIntegrityError(ValueError):
    """A stored file no longer matches its durable metadata."""


class UploadStorageTimeout(UploadIntegrityError):
    """Uploaded resume storage work exceeded its bounded deadline."""

    def __init__(self, code="UPLOAD_STORAGE_TIMEOUT"):
        self.code = code
        super().__init__("Uploaded resume storage operation exceeded its time limit")


def _storage_call(fn, *, deadline=None, timeout_code="UPLOAD_STORAGE_TIMEOUT",
                  on_late=None, timeout=None):
    try:
        return bounded_filesystem_call(
            fn,
            timeout=FILESYSTEM_TIMEOUT_SECONDS if timeout is None else timeout,
            deadline=deadline,
            timeout_code=timeout_code,
            on_late=on_late,
        )
    except FilesystemOperationTimeout as error:
        raise UploadStorageTimeout(error.code) from None


def validate_resume(filename: str, media_type: str, data: bytes) -> str:
    if not isinstance(filename, str) or not filename or len(filename) > 200 or filename != filename.strip():
        raise ValueError("Resume filename must be 1 to 200 characters without surrounding space")
    if unicodedata.normalize("NFC", filename) != filename or any(
            character in "/\\:" or unicodedata.category(character).startswith("C") for character in filename):
        raise ValueError("Resume filename contains an unsafe character")
    if filename.endswith(".") or filename in (".", ".."):
        raise ValueError("Resume filename is unsafe")
    extension = filename.rsplit(".", 1)[-1].lower()
    if extension not in MEDIA_TYPES or media_type != MEDIA_TYPES[extension]:
        raise ValueError("Resume extension and MIME type must be matching PDF, DOCX or UTF-8 TXT")
    if not data or len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("Resume must be nonempty and no larger than 10 MiB")
    if extension == "pdf":
        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
            raise ValueError("PDF signature or end marker is invalid")
        if _contains_embedded_pe(data):
            raise ValueError("PDF contains an embedded Windows executable")
    elif extension == "docx":
        try:
            with ZipFile(BytesIO(data)) as archive:
                members = archive.infolist()
                names = {member.filename for member in members}
                if len(members) > 1000 or sum(member.file_size for member in members) > 30 * MAX_UPLOAD_BYTES:
                    raise ValueError("DOCX archive exceeds safe inventory limits")
                if "[Content_Types].xml" not in names or "word/document.xml" not in names:
                    raise ValueError("DOCX document parts are missing")
                if any(member.flag_bits & 1 or member.filename.startswith("/") or "\\" in member.filename or
                       any(part in (".", "..") for part in member.filename.split("/")) for member in members):
                    raise ValueError("DOCX archive contains unsafe entries")
                content_types = archive.getinfo("[Content_Types].xml")
                if content_types.file_size > 1024 * 1024:
                    raise ValueError("DOCX content types are too large")
                types = archive.read("[Content_Types].xml")
                if b"macroEnabled" in types or any(name.lower().endswith("vbaproject.bin") for name in names):
                    raise ValueError("Macro-enabled documents are not accepted as DOCX")
        except BadZipFile as exc:
            raise ValueError("DOCX archive is invalid") from exc
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("TXT resume must be UTF-8") from exc
        if any(ord(character) < 32 and character not in "\r\n\t" for character in text):
            raise ValueError("TXT resume contains binary control characters")
    return extension


def _contains_embedded_pe(data: bytes) -> bool:
    """Reject a Windows PE image hidden inside an otherwise PDF-looking upload."""
    offset = 0
    while True:
        dos = data.find(b"MZ", offset)
        if dos < 0:
            return False
        offset = dos + 2
        if dos + 0x40 > len(data):
            continue
        pe_offset = int.from_bytes(data[dos + 0x3C:dos + 0x40], "little")
        pe = dos + pe_offset
        # A PE signature plus its 20-byte COFF header is enough to distinguish
        # an executable image from incidental "MZ" text in a document.
        if pe_offset >= 0x40 and pe + 24 <= len(data) and data[pe:pe + 4] == b"PE\0\0":
            return True


def _require_private_entry(info, *, directory: bool = False) -> None:
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_type(info.st_mode):
        raise UploadIntegrityError("Uploaded resume storage path is unavailable or unsafe")
    if os.name == "posix" and stat.S_IMODE(info.st_mode) & 0o077:
        raise UploadIntegrityError("Uploaded resume storage is not private")


def _directory_flags() -> int:
    return (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) |
            getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _uploads_root_sync(output_dir: str | Path, *, create: bool) -> Path:
    try:
        root = Path(output_dir).resolve()
        uploads = root / "uploads"
        if create:
            if os.name == "nt":
                # Keep the configured root's historical creation behavior; the
                # sensitive app-owned uploads leaf receives its DACL atomically.
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    create_private_directory(uploads)
                except PrivateStorageCreationError:
                    raise UploadIntegrityError(
                        "Uploaded resume storage path is unavailable or unsafe") from None
                except PrivateStorageError:
                    raise UploadIntegrityError(
                        "Uploaded resume storage is not private") from None
            else:
                uploads.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not uploads.is_dir() or uploads.is_symlink() or uploads.resolve().parent != root:
            raise UploadIntegrityError("Uploaded resume storage path is unavailable or unsafe")
        if os.name == "posix":
            descriptor = os.open(uploads, _directory_flags())
            try:
                _require_private_entry(os.fstat(descriptor), directory=True)
            finally:
                os.close(descriptor)
        else:
            try:
                require_private_directory(uploads)
            except PrivateStorageError:
                raise UploadIntegrityError("Uploaded resume storage is not private") from None
        return uploads
    except OSError as error:
        raise UploadIntegrityError("Uploaded resume storage path is unavailable or unsafe") from error


def _uploads_root(output_dir: str | Path, *, create: bool, deadline=None,
                  timeout_code="UPLOAD_STORAGE_TIMEOUT") -> Path:
    return _storage_call(
        lambda: _uploads_root_sync(output_dir, create=create),
        deadline=deadline,
        timeout_code=timeout_code,
    )


def _read_original_sync(uploads: Path, filename: str, expected_size: int,
                        expected_sha256: str) -> bytes:
    """Read the exact original through one bounded, privately admitted descriptor."""
    if type(expected_size) is not int or not 1 <= expected_size <= MAX_UPLOAD_BYTES:
        raise UploadIntegrityError("Uploaded resume size changed")
    if (not isinstance(filename, str) or not filename or filename in (".", "..") or
            any(character in filename for character in ("/", "\\", ":", "\0")) or
            Path(filename).name != filename):
        raise UploadIntegrityError("Uploaded resume storage path is unavailable or unsafe")
    path = uploads / filename
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) |
             getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        if path.is_symlink():
            raise UploadIntegrityError("Uploaded resume storage path is unavailable or unsafe")
        with ExitStack() as resources:
            directory_descriptor = None
            if os.name == "posix":
                directory_descriptor = os.open(uploads, _directory_flags())
                resources.callback(os.close, directory_descriptor)
                _require_private_entry(os.fstat(directory_descriptor), directory=True)
                descriptor = os.open(filename, flags, dir_fd=directory_descriptor)
            else:
                descriptor = os.open(path, flags)
            resources.callback(os.close, descriptor)
            info = os.fstat(descriptor)
            _require_private_entry(info)
            try:
                require_private_file_descriptor(descriptor)
            except PrivateStorageError:
                raise UploadIntegrityError("Uploaded resume storage is not private") from None
            if info.st_size != expected_size:
                raise UploadIntegrityError("Uploaded resume size changed")
            stream = resources.enter_context(os.fdopen(descriptor, "rb", closefd=False))
            data = stream.read(expected_size + 1)
            after = os.fstat(descriptor)
            _require_private_entry(after)
            if after.st_size != expected_size or len(data) != expected_size:
                raise UploadIntegrityError("Uploaded resume size changed")
            if directory_descriptor is not None:
                _require_private_entry(os.fstat(directory_descriptor), directory=True)
            if hashlib.sha256(data).hexdigest() != expected_sha256:
                raise UploadIntegrityError("Uploaded resume checksum changed")
            return data
    except OSError as error:
        raise UploadIntegrityError("Uploaded resume storage path is unavailable or unsafe") from error


def _read_original(uploads: Path, filename: str, expected_size: int, expected_sha256: str,
                   *, deadline=None, timeout_code="UPLOAD_STORAGE_TIMEOUT") -> bytes:
    return _storage_call(
        lambda: _read_original_sync(uploads, filename, expected_size, expected_sha256),
        deadline=deadline,
        timeout_code=timeout_code,
    )


def list_resumes(store, profile_id: str, *, document_kind: str | None = 'BASE_RESUME') -> list[dict]:
    store.profile(profile_id)
    with store.engine.connect() as connection:
        statement = select(m.uploaded_resumes,
            m.resume_revisions.c.series_id, m.resume_revisions.c.label, m.resume_revisions.c.version,
            m.resume_revisions.c.id.label('revision_id'), m.resume_revisions.c.document_kind,
            m.resume_revisions.c.created_at.label('version_created_at')).join(
            m.resume_revisions, m.resume_revisions.c.upload_id == m.uploaded_resumes.c.id).where(
            m.uploaded_resumes.c.profile_id == profile_id, m.resume_revisions.c.profile_id == profile_id)
        if document_kind is not None:
            statement = statement.where(m.resume_revisions.c.document_kind == document_kind)
        return [dict(row) for row in connection.execute(statement.order_by(
            m.resume_revisions.c.created_at.desc(), m.resume_revisions.c.version.desc())).mappings()]


def _remove_uncommitted_destination(store, profile_id: str, identifier: str,
                                    destination: Path, link_identity) -> None:
    """Remove a late-linked destination only while no committed row owns it.

    Destination creation and metadata commit are serialized by the profile row
    lock on PostgreSQL (``FOR UPDATE``) and ``BEGIN IMMEDIATE`` on SQLite.
    Taking the same lock here means a retry either commits first and is
    observed, or waits until this cleanup finishes and then links its own
    verified staged copy. If authority cannot be proven, fail closed and keep
    the file rather than deleting a committed upload.
    """
    try:
        with store.engine.begin() as connection:
            if connection.dialect.name == 'sqlite':
                connection.exec_driver_sql('BEGIN IMMEDIATE')
            connection.execute(select(m.profiles.c.id).where(
                m.profiles.c.id == profile_id).with_for_update()).one_or_none()
            committed = connection.execute(select(m.uploaded_resumes.c.id).where(
                m.uploaded_resumes.c.id == identifier,
                m.uploaded_resumes.c.profile_id == profile_id,
            ).limit(1)).first()
            if committed is not None:
                return
            try:
                current = os.lstat(destination)
            except OSError:
                return
            if not stat.S_ISREG(current.st_mode):
                return
            if link_identity is not None and not os.path.samestat(link_identity, current):
                return
            try:
                destination.unlink(missing_ok=True)
            except OSError:
                pass
    except Exception:
        # Never delete a destination when committed authority cannot be read.
        return


def save_resume(store, output_dir: str | Path, profile_id: str, filename: str,
                media_type: str, data: bytes, *, series_id: str | None = None, label: str | None = None,
                document_kind: str = 'BASE_RESUME') -> dict:
    store.profile(profile_id)
    if document_kind not in DOCUMENT_KINDS:
        raise ValueError('Unsupported document type')
    extension = validate_resume(filename, media_type, data)
    if label is not None and (not label.strip() or len(label) > 200 or any(unicodedata.category(c).startswith('C') for c in label)):
        raise ValueError('Resume name must be 1 to 200 visible characters')
    digest = hashlib.sha256(data).hexdigest()
    identifier = identity("uploaded-resume", profile_id, digest)
    requested_series = series_id
    series_id = series_id or (identifier if document_kind == 'BASE_RESUME' else identity('document-series', document_kind, identifier))
    uploads = _uploads_root(output_dir, create=True)
    staged_path = None
    completed = False
    try:
        def stage_upload():
            path = None
            try:
                with tempfile.NamedTemporaryFile(
                        dir=uploads, prefix=".upload-", delete=False) as staged:
                    path = Path(staged.name)
                    if os.name == "nt":
                        try:
                            require_private_file_descriptor(staged.fileno())
                        except PrivateStorageError:
                            raise UploadIntegrityError(
                                "Uploaded resume storage is not private") from None
                    staged.write(data)
                    staged.flush()
                    os.fsync(staged.fileno())
                return path
            except BaseException:
                if path is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise

        def cleanup_late_stage(result, failure):
            if result is not None:
                try:
                    Path(result).unlink(missing_ok=True)
                except OSError:
                    pass

        staged_path = _storage_call(
            stage_upload, on_late=cleanup_late_stage,
        )
        with store.engine.begin() as connection:
            # Serialize metadata lookup, authoritative format selection, and file
            # creation so mixed-extension repeats cannot create alternate paths.
            if connection.dialect.name == 'sqlite':
                connection.exec_driver_sql('BEGIN IMMEDIATE')
            connection.execute(select(m.profiles.c.id).where(m.profiles.c.id == profile_id).with_for_update()).one()
            last_query = connection.execute(select(m.resume_revisions).where(
                m.resume_revisions.c.profile_id == profile_id, m.resume_revisions.c.series_id == series_id).order_by(
                m.resume_revisions.c.version.desc()).limit(1)).mappings()
            last = last_query.one() if requested_series else last_query.one_or_none()
            if last and last['document_kind'] != document_kind:
                raise ValueError('Document type does not match the existing collection')
            existing = connection.execute(select(m.uploaded_resumes).where(
                m.uploaded_resumes.c.id == identifier, m.uploaded_resumes.c.profile_id == profile_id
            )).mappings().one_or_none()
            authoritative_extension = existing["format"] if existing else extension
            if authoritative_extension not in MEDIA_TYPES:
                raise UploadIntegrityError("Uploaded resume format metadata is unsafe")
            destination = uploads / f"{identifier}.{authoritative_extension}"
            link_identity = []

            def link_destination():
                try:
                    os.link(staged_path, destination)
                except FileExistsError:
                    return False
                try:
                    link_identity.append(os.lstat(destination))
                except OSError:
                    link_identity.append(None)
                os.chmod(destination, 0o600)
                return True

            def cleanup_late_link(result, failure):
                if not link_identity:
                    return
                _remove_uncommitted_destination(
                    store, profile_id, identifier, destination, link_identity[-1],
                )

            try:
                created = _storage_call(
                    link_destination, on_late=cleanup_late_link,
                )
            except UploadStorageTimeout:
                raise
            except BaseException:
                # A synchronous failure happens while this save still holds the
                # serializing transaction lock, so no retry can own the link.
                if link_identity:
                    try:
                        destination.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise
            if not created:
                _read_original(uploads, destination.name, len(data), digest)
            record = dict(existing) if existing else {"id": identifier, "profile_id": profile_id,
                "filename": filename, "format": extension, "media_type": media_type,
                "size_bytes": len(data), "sha256": digest, "status": "STORED_UNREVIEWED", "created_at": now()}
            if existing is None:
                upsert(connection, m.uploaded_resumes, record)
            record = dict(connection.execute(select(m.uploaded_resumes).where(
                m.uploaded_resumes.c.id == identifier, m.uploaded_resumes.c.profile_id == profile_id)).mappings().one())
            revision_id = identity('resume-revision', profile_id, series_id, identifier)
            revision = connection.execute(select(m.resume_revisions).where(m.resume_revisions.c.id == revision_id)).mappings().one_or_none()
            if revision is None:
                revision = {'id':revision_id, 'profile_id':profile_id, 'upload_id':identifier, 'series_id':series_id,
                            'label':last['label'] if last else (label or filename).strip(),
                            'version':last['version'] + 1 if last else 1, 'created_at':now(), 'document_kind':document_kind}
                upsert(connection, m.resume_revisions, revision)
            result = {**record, **{key:revision[key] for key in ('series_id','label','version','document_kind')},
                      'revision_id':revision['id'], 'version_created_at':revision['created_at']}
        completed = True
        return result
    except OSError as error:
        raise UploadIntegrityError("Uploaded resume storage path is unavailable or unsafe") from error
    finally:
        if staged_path is not None:
            try:
                bounded_filesystem_cleanup(
                    lambda: staged_path.unlink(missing_ok=True),
                )
            except OSError as error:
                # Preserve an earlier integrity/permission refusal. A cleanup-only
                # failure may leave a private temporary; never expose its path.
                if completed:
                    raise UploadIntegrityError("Uploaded resume storage path is unavailable or unsafe") from error

def read_resume(store, output_dir: str | Path, profile_id: str, identifier: str, *,
                document_kind: str = 'BASE_RESUME', connection=None,
                deadline=None, timeout_code="UPLOAD_STORAGE_TIMEOUT") -> tuple[dict, bytes]:
    with (nullcontext(connection) if connection is not None else store.engine.connect()) as connection:
        connection.execute(select(m.resume_revisions.c.id).where(
            m.resume_revisions.c.profile_id == profile_id, m.resume_revisions.c.upload_id == identifier,
            m.resume_revisions.c.document_kind == document_kind).limit(1)).one()
        record = dict(connection.execute(select(m.uploaded_resumes).where(
            m.uploaded_resumes.c.id == identifier, m.uploaded_resumes.c.profile_id == profile_id)).mappings().one())
    if record["format"] not in MEDIA_TYPES:
        raise UploadIntegrityError("Uploaded resume format metadata is unsafe")
    uploads = _uploads_root(
        output_dir, create=False, deadline=deadline, timeout_code=timeout_code,
    )
    filename = f"{record['id']}.{record['format']}"
    return record, _read_original(
        uploads, filename, record["size_bytes"], record["sha256"],
        deadline=deadline, timeout_code=timeout_code,
    )
