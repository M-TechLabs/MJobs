"""Explicit language metadata for generated materials; never translates source text."""

import re
from io import BytesIO

from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, TextStringObject

_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")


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
        if not isinstance(value, str) or not _LANGUAGE_TAG.fullmatch(value):
            raise ValueError(f"{field} must be a valid language tag")
    return {field: value.lower() for field, value in values.items()}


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
