"""Explicit language metadata for generated materials; never translates source text."""

import re
from io import BytesIO

from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, TextStringObject
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, identity

_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
MAX_LANGUAGE_TAG_LENGTH = 64


def document_language_metadata(
    source_language: str, document_language: str | None = None,
) -> dict[str, str]:
    """Declare source/output language, falling back to source when output is omitted."""
    if document_language is None:
        document_language = source_language
    values = {
        "source_language": source_language,
        "document_language": document_language,
    }
    for field, value in values.items():
        if (not isinstance(value, str)
                or len(value) > MAX_LANGUAGE_TAG_LENGTH
                or not _LANGUAGE_TAG.fullmatch(value)):
            raise ValueError(f"{field} must be a valid language tag")
    return {field: value.lower() for field, value in values.items()}


def stored_language_tag(value: object) -> str | None:
    """Read one explicit valid stored language tag without inference or translation."""
    try:
        return document_language_metadata(value, value)["document_language"]
    except ValueError:
        return None


def stored_document_language(value: object) -> str | None:
    """Read one explicit stored document language tag without inference or translation."""
    return stored_language_tag(value)


def stored_generation_document_language(generation_context: object) -> str | None:
    """Return only the explicit document_language stored in generation_context."""
    if not isinstance(generation_context, dict):
        return None
    return stored_document_language(generation_context.get("document_language"))


def declared_application_language_metadata(
    store_or_connection, profile_id: str, job_id: str, *,
    application_id: str | None = None,
) -> dict[str, str] | None:
    """Read declared source/document languages from the current application revision."""
    if isinstance(store_or_connection, Store):
        with store_or_connection.engine.connect() as connection:
            return declared_application_language_metadata(
                connection, profile_id, job_id, application_id=application_id,
            )
    connection = store_or_connection
    resolved_application_id = application_id or identity(job_id, profile_id)
    application = connection.execute(select(
        m.applications.c.document_version, m.applications.c.profile_version,
    ).where(
        m.applications.c.id == resolved_application_id,
        m.applications.c.profile_id == profile_id,
        m.applications.c.job_id == job_id,
    ).limit(1)).mappings().one_or_none()
    if application is None:
        return None
    documents = connection.execute(select(
        m.documents.c.kind, m.documents.c.generation_context,
    ).where(
        m.documents.c.application_id == resolved_application_id,
        m.documents.c.version == application["document_version"],
    )).mappings().all()
    for document in sorted(documents, key=lambda row: 0 if row["kind"] == "resume" else 1):
        context = document["generation_context"]
        if not isinstance(context, dict):
            continue
        if "source_language" not in context or "document_language" not in context:
            continue
        try:
            return document_language_metadata(
                context["source_language"], context["document_language"],
            )
        except ValueError:
            continue
    events = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == resolved_application_id,
        m.audit.c.action == "DOCUMENTS_PREPARED",
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())).scalars().all()
    for payload in events:
        if (not isinstance(payload, dict)
                or payload.get("profile_version") != application["profile_version"]
                or payload.get("document_version") != application["document_version"]):
            continue
        config = payload.get("preparation_config")
        if not isinstance(config, dict):
            continue
        source_language = config.get("source_language")
        document_language = config.get("document_language")
        if source_language is None or document_language is None:
            continue
        try:
            return document_language_metadata(source_language, document_language)
        except ValueError:
            continue
    return None


def resolve_language_metadata(
    store_or_connection, profile_id: str, job_id: str,
    source_language: str | None = None,
    document_language: str | None = None,
    *, application_id: str | None = None,
) -> dict[str, str]:
    """Use explicit languages, else the application declaration, else English."""
    if source_language is None and document_language is None:
        declared = declared_application_language_metadata(
            store_or_connection, profile_id, job_id,
            application_id=application_id,
        )
        if declared is not None:
            return declared
        return document_language_metadata("en", None)
    if source_language is None:
        declared = declared_application_language_metadata(
            store_or_connection, profile_id, job_id,
            application_id=application_id,
        )
        source_language = (
            declared["source_language"] if declared is not None else "en"
        )
    return document_language_metadata(source_language, document_language)


def set_docx_run_language(run, language_tag: str) -> None:
    """Mark generated DOCX text with its declared language for readers/tools."""
    properties = run._element.get_or_add_rPr()
    language = OxmlElement("w:lang")
    language.set(qn("w:val"), language_tag)
    properties.append(language)


def set_pdf_document_language(path, language_tag: str) -> None:
    """Add the declared language to the PDF catalog without changing page text."""
    reader = PdfReader(path)
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    writer.root_object[NameObject("/Lang")] = TextStringObject(language_tag)
    output = BytesIO()
    writer.write(output)
    path.write_bytes(output.getvalue())
