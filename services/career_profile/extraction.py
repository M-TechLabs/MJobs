"""Bounded, deterministic native extraction for user supplied resumes."""
from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile
import xml.etree.ElementTree as ET

from services.career_profile.ocr import ResumeProcessCleanupUnproved, reap_owned_process


MAX_INPUT_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 300_000
MAX_PDF_PAGES = 100
MAX_DOCX_MEMBERS = 1_000
MAX_DOCX_UNCOMPRESSED = 30 * 10 * 1024 * 1024
MAX_DOCX_XML_BYTES = 2 * 1024 * 1024
NATIVE_PARSER_TIMEOUT = 15
MAX_PARSER_OUTPUT_BYTES = 2 * 1024 * 1024
NATIVE_PARSER_TIMEOUT_WARNING = 'Resume parser exceeded its time limit'
NATIVE_PARSER_START_FAILURE_WARNING = 'Resume parser could not start'


class ResumeExtractionCancelled(Exception):
    """The extraction was stopped before producing a review result."""


def _check_extraction_cancelled(cancellation_event):
    if cancellation_event is not None and cancellation_event.is_set():
        raise ResumeExtractionCancelled()


def _checked_rows(rows, cancellation_event):
    # Durable workers may do a control read on each check. Poll in batches
    # instead of reading the operation row for every fact or contact line.
    for index, row in enumerate(rows):
        if index % 256 == 0:
            _check_extraction_cancelled(cancellation_event)
        yield index, row


class _CancellationFence:
    """Carry failed control checks through parser/OCR's local stop protocol."""

    def __init__(self, event):
        self.event = event
        self.failure = None
        self.stopped = False

    def is_set(self):
        if self.stopped:
            return True
        try:
            self.stopped = bool(self.event.is_set())
        except Exception as failure:
            # Optional parser/OCR fallbacks may handle OSError or Exception.
            # Stop through their explicit cancellation path, then restore the
            # original failure at the public extraction boundary.
            self.failure = failure
            self.stopped = True
        return self.stopped


def _close_owned_stream(stream):
    """Close a pipe from the thread that owns it; errors cannot change the outcome."""
    try:
        stream.close()
    except (OSError, ValueError):
        pass


def _helpers_finished(*threads):
    """Bounded join of owned pipe helpers; a helper still blocked is not finished."""
    for thread in threads:
        thread.join(timeout=1)
    return not any(thread.is_alive() for thread in threads)


def _run_parser_process(command, data, cancelled=None, timeout=NATIVE_PARSER_TIMEOUT,
                        env=None, output_limit=MAX_PARSER_OUTPUT_BYTES):
    """Run a parser child with a wall deadline, cancellation, and bounded output."""
    if cancelled is not None and cancelled.is_set():
        raise ResumeExtractionCancelled()
    deadline = time.monotonic() + timeout
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, cwd=Path(__file__).resolve().parents[2],
                               env=env, shell=False)
    output = bytearray()
    output_exceeded = threading.Event()

    def read_output():
        # The reader owns stdout. It closes the stream only after its own
        # blocking read has returned, so the main thread never closes a pipe
        # that a held lock could keep blocked.
        try:
            while True:
                chunk = process.stdout.read(min(64 * 1024, output_limit + 1 - len(output)))
                if not chunk:
                    return
                output.extend(chunk)
                if len(output) > output_limit:
                    output_exceeded.set()
                    if process.poll() is None:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                    return
        finally:
            _close_owned_stream(process.stdout)

    def write_input():
        # The writer owns stdin and closes it on every exit path.
        try:
            process.stdin.write(data)
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            _close_owned_stream(process.stdin)

    output_reader = threading.Thread(target=read_output, daemon=True)
    input_writer = threading.Thread(target=write_input, daemon=True)
    output_reader.start()
    input_writer.start()
    pending = None
    try:
        while process.poll() is None:
            if cancelled is not None and cancelled.is_set():
                raise ResumeExtractionCancelled()
            if output_exceeded.is_set():
                raise ValueError('Resume parser exceeded its output limit')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            time.sleep(min(0.01, remaining))
        process.wait()
        if not _helpers_finished(output_reader, input_writer):
            raise ResumeProcessCleanupUnproved()
        if output_exceeded.is_set() or len(output) > output_limit:
            raise ValueError('Resume parser exceeded its output limit')
        if cancelled is not None and cancelled.is_set():
            raise ResumeExtractionCancelled()
        return subprocess.CompletedProcess(command, process.returncode, bytes(output))
    except BaseException as error:
        pending = error
        raise
    finally:
        # Persisted worker cancellation/deadline fences can raise their own
        # exceptions from is_set(). Every exit reaps this owned child first. An
        # unproven reap or a helper still blocked on a held pipe is refused,
        # chained to any in-flight cancellation, and never reported as clean.
        # Stream handles stay owned by their helper threads, which close them.
        reap_owned_process(process, pending)
        if not isinstance(pending, ResumeProcessCleanupUnproved) and not _helpers_finished(
                output_reader, input_writer):
            raise ResumeProcessCleanupUnproved() from pending


_EMAIL = re.compile(r"(?i)(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+(?![\w.-])")
_PHONE = re.compile(r"(?<!\w)\+?[\d(). -]{10,24}(?!\w)")
_LINKEDIN = re.compile(r"(?i)(?:https?://)?(?:www\.)?linkedin\.com/in/[A-Za-z0-9][A-Za-z0-9_-]*")
_GITHUB = re.compile(r"(?i)(?:https?://)?(?:www\.)?github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}")
_HEADINGS = {
    "summary": "summary", "professional summary": "summary", "profile": "summary",
    "experience": "experience", "work experience": "experience", "employment": "experience",
    "work history": "experience", "employment history": "experience",
    "professional experience": "experience", "responsibilities": "responsibility",
    "technology experience": "technology_experience",
    "skills": "skill", "technical skills": "skill", "core skills": "skill",
    "education": "education", "certifications": "certification", "certification": "certification",
    "projects": "project", "accomplishments": "accomplishment", "achievements": "accomplishment",
}

_MONTHS = ('january', 'february', 'march', 'april', 'may', 'june', 'july',
           'august', 'september', 'october', 'november', 'december')
_MONTH_TOKEN = '(?:' + '|'.join(month[:3] + '(?:' + month[3:] + ')?' if len(month) > 3 else month
                              for month in _MONTHS) + r')\.?'
_YEAR_TOKEN = r'(?:19|20)\d{2}'
_DATE_TOKEN = (rf'(?:{_YEAR_TOKEN}-(?:0[1-9]|1[0-2])|(?:0?[1-9]|1[0-2])/{_YEAR_TOKEN}|'
               rf'{_MONTH_TOKEN}\s+{_YEAR_TOKEN}|{_YEAR_TOKEN})')
_DATE_RANGE = re.compile(rf'(?<![\w/.–—-])(?P<start>{_DATE_TOKEN})\s*(?:[-–—]|\bto\b)\s*'
                         rf'(?P<end>{_DATE_TOKEN}|present|current)(?![\w/–—-]|\.\w)', re.IGNORECASE)


def _review_date_range(text: str) -> dict | None:
    """Project one unambiguous literal range; never infer tenure or missing dates."""
    matches = list(_DATE_RANGE.finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    # A spaced chain can otherwise look like one valid pair plus a stray date.
    if re.match(rf'\s*(?:[-–—,;]|\bto\b)\s*(?:{_DATE_TOKEN}|present|current)',
                text[match.end():], re.IGNORECASE):
        return None
    if re.search(rf'{_DATE_TOKEN}\s*[,;]\s*$', text[:match.start()], re.IGNORECASE):
        return None

    def normalize(value):
        value = value.lower().rstrip('.')
        if value in {'present', 'current'}:
            return 'PRESENT'
        if re.fullmatch(_YEAR_TOKEN, value):
            return value
        if re.fullmatch(r'\d{4}-\d{2}', value):
            return value
        if '/' in value:
            month, year = value.split('/')
        else:
            month_name, year = value.split()
            month = next(index for index, name in enumerate(_MONTHS, 1) if name.startswith(month_name.rstrip('.')))
        return f'{year}-{int(month):02d}'

    start, end = normalize(match['start']), normalize(match['end'])
    if end != 'PRESENT' and (start[:4] > end[:4] or
                            len(start) == len(end) == 7 and start > end):
        return None
    return {'raw': match[0], 'start': start, 'end': end}


def _empty_contact() -> dict:
    return {"name": None, "email": None, "phones": [], "linkedin": None, "city": None,
            "state": None, "postal_code": None, "country": None, "address_line1": None,
            "github": None, "portfolio": None}


def _page_has_images(page):
    """Inspect bounded resource metadata without decoding embedded image pixels."""
    pending, visited = [(page, 0)], set()
    while pending and len(visited) < 200:
        obj, depth = pending.pop()
        resources = obj.get('/Resources', {}).get_object() if hasattr(obj.get('/Resources', {}), 'get_object') else obj.get('/Resources', {})
        xobjects = resources.get('/XObject', {})
        xobjects = xobjects.get_object() if hasattr(xobjects, 'get_object') else xobjects
        for reference in list(xobjects.values())[:200]:
            if len(visited) >= 200:
                break
            value = reference.get_object()
            if id(value) in visited:
                continue
            visited.add(id(value))
            if value.get('/Subtype') == '/Image':
                return True
            if value.get('/Subtype') == '/Form' and depth < 4:
                pending.append((value, depth+1))
    return False


def _native_pdf_pages(data: bytes) -> tuple[list[str], list[str], list[int]]:
    """Extract native PDF text and scanned page numbers in the bounded child."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(BytesIO(data), strict=False)
        if reader.is_encrypted:
            try:
                if reader.decrypt("") == 0:
                    return [], ["PDF is encrypted and requires a password"], []
            except Exception:
                return [], ["PDF is encrypted and requires a password"], []
        if len(reader.pages) > MAX_PDF_PAGES:
            raise ValueError("Resume exceeds the supported page limit")
        chunks = []
        total = 0
        warnings = []
        scanned = []
        for number, page in enumerate(reader.pages, 1):
            try:
                page_text = page.extract_text() or ""
                remaining = MAX_TEXT_CHARS - total
                if remaining <= 0:
                    warnings.append("PDF text exceeded the supported extraction limit")
                    break
                if len(page_text) > remaining:
                    page_text = page_text[:remaining]
                    warnings.append("PDF text exceeded the supported extraction limit")
                is_scanned = not page_text.strip() and _page_has_images(page)
                chunks.append(page_text)
                total += len(page_text)
                if is_scanned:
                    scanned.append(number)
            except Exception:
                chunks.append("")
                warnings.append("Some PDF page text could not be extracted")
        bounded = []
        for chunk in chunks:
            remaining = MAX_TEXT_CHARS - sum(map(len, bounded))
            if remaining <= 0:
                warnings.append('PDF text exceeded the supported extraction limit')
                break
            bounded.append(chunk[:remaining])
            if len(chunk) > remaining:
                warnings.append('PDF text exceeded the supported extraction limit')
                break
        chunks = bounded
        return chunks, warnings, scanned
    except ValueError:
        raise
    except Exception:
        return [], ["PDF could not be read"], []


def _native_pdf(data: bytes, cancelled=None) -> tuple[str, list[str], bool, bool]:
    pages, warnings, scanned = _run_native_parser(data, 'pdf', cancelled=cancelled)
    recognized = {}
    if scanned:
        from services.career_profile.ocr import OCRCancelled, ocr_pdf_pages
        try:
            if cancelled is None:
                recognized, ocr_warnings = ocr_pdf_pages(data, scanned)
            else:
                recognized, ocr_warnings = ocr_pdf_pages(data, scanned, cancelled)
        except OCRCancelled:
            raise ResumeExtractionCancelled() from None
        except ResumeProcessCleanupUnproved:
            # An unreaped OCR child must stop the whole extraction, never fall
            # back to native text as if the child were gone.
            raise
        except Exception:
            # OCR is optional enrichment. A helper failure must never erase
            # native text already recovered from the same document.
            recognized, ocr_warnings = {}, ['Local OCR failed. Native text remains available for review.']
        warnings.extend(ocr_warnings)
        # The native parser returns one chunk per source page. Empty pages are
        # represented by empty strings and therefore retain positional indices.
        for number, value in recognized.items():
            if 1 <= number <= len(pages):
                pages[number-1] = value
        if recognized:
            warnings.append('OCR text may contain mistakes. Verify all extracted facts and contact details before use.')
    text = '\n'.join(pages)
    return text, warnings, bool(scanned), bool(recognized)


def _parser_environment() -> dict[str, str]:
    """Keep credentials and application-specific environment out of parser children."""
    allowed = ('PATH', 'SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR', 'LANG', 'LC_ALL')
    return {key: os.environ[key] for key in allowed if key in os.environ}


def _run_native_parser(data: bytes, kind: str, cancelled=None) -> tuple[list[str], list[str], list[int]]:
    try:
        result = _run_parser_process(
            [sys.executable, '-m', 'services.career_profile.parser_worker', kind],
            data, cancelled=cancelled, timeout=NATIVE_PARSER_TIMEOUT,
            env=_parser_environment())
    except ResumeExtractionCancelled:
        raise
    except subprocess.TimeoutExpired:
        return [], [NATIVE_PARSER_TIMEOUT_WARNING], []
    except OSError:
        return [], [NATIVE_PARSER_START_FAILURE_WARNING], []
    if result.returncode != 0 or len(result.stdout) > MAX_PARSER_OUTPUT_BYTES:
        return [], ['Resume parser could not read the document'], []
    try:
        response = json.loads(result.stdout.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return [], ['Resume parser could not read the document'], []
    if not isinstance(response, dict):
        return [], ['Resume parser could not read the document'], []
    if response.get('error') in {'page_limit', 'archive_limit', 'xml_limit'}:
        message = {'page_limit': 'Resume exceeds the supported page limit',
                   'archive_limit': 'Resume archive exceeds the supported resource limit',
                   'xml_limit': 'Resume XML part exceeds the supported resource limit'}[response['error']]
        raise ValueError(message)
    try:
        pages, warnings, scanned = response['pages'], response['warnings'], response['scanned']
        if (not isinstance(pages, list) or len(pages) > MAX_PDF_PAGES or
                any(not isinstance(page, str) for page in pages) or
                sum(map(len, pages)) > MAX_TEXT_CHARS or
                not isinstance(warnings, list) or len(warnings) > 100 or
                any(not isinstance(item, str) or len(item) > 200 for item in warnings) or
                not isinstance(scanned, list) or len(scanned) > MAX_PDF_PAGES or
                any(type(page) is not int or not 1 <= page <= MAX_PDF_PAGES for page in scanned)):
            raise ValueError('invalid parser response')
        return pages, warnings, scanned
    except (KeyError, TypeError, ValueError):
        return [], ['Resume parser could not read the document'], []


def _native_docx(data: bytes) -> tuple[str, list[str]]:
    try:
        with ZipFile(BytesIO(data)) as archive:
            members = archive.infolist()
            names = {item.filename for item in members}
            if len(members) > MAX_DOCX_MEMBERS or sum(item.file_size for item in members) > MAX_DOCX_UNCOMPRESSED:
                raise ValueError("Resume archive exceeds the supported resource limit")
            if "word/document.xml" not in names or "[Content_Types].xml" not in names:
                return "", ["DOCX document parts are missing"]
            if any(item.flag_bits & 1 or item.filename.startswith("/") or "\\" in item.filename or
                   any(part in (".", "..") for part in item.filename.split("/")) for item in members):
                return "", ["DOCX archive contains unsafe entries"]
            if archive.getinfo('word/document.xml').file_size > MAX_DOCX_XML_BYTES:
                raise ValueError('Resume XML part exceeds the supported resource limit')
            with archive.open('word/document.xml') as part:
                xml = part.read(MAX_DOCX_XML_BYTES + 1)
            if len(xml) > MAX_DOCX_XML_BYTES:
                raise ValueError('Resume XML part exceeds the supported resource limit')
            root = ET.fromstring(xml)
            ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            paragraphs = []
            for paragraph in root.findall(".//w:p", ns):
                value = "".join(node.text or "" for node in paragraph.findall(".//w:t", ns)).strip()
                if value:
                    paragraphs.append(value)
            return "\n".join(paragraphs), []
    except ValueError:
        raise
    except (BadZipFile, ET.ParseError, KeyError, OSError):
        return "", ["DOCX could not be read"]


def resume_heading_kind(line: str) -> str | None:
    """Recognize an explicit heading; never infer a section from prose."""
    return _HEADINGS.get(re.sub(r"[:\s]+$", "", line.strip()).lower())


def _section_facts(text: str, contact_lines: set[int], cancellation_event) -> list[tuple[str, str]]:
    current = "summary"
    facts: list[tuple[str, str]] = []
    nonempty_lines = (line for line in text.splitlines() if line.strip())
    for index, raw in _checked_rows(nonempty_lines, cancellation_event):
        line = raw.strip()
        if not line:
            continue
        heading = re.sub(r"[:\s]+$", "", line).lower()
        if heading in _HEADINGS:
            current = _HEADINGS[heading]
            continue
        if index in contact_lines:
            continue
        if current == "skill":
            # Split only conventional delimiters; preserve each user supplied token.
            parts = re.split(r"\s*(?:[,;|•])\s*", line)
            facts.extend(("skill", part.strip(" -\t")) for part in parts if part.strip(" -\t"))
        elif current in {"summary", "experience", "responsibility", "education", "certification", "project", "accomplishment", "technology_experience"}:
            facts.append((current, line))
    return facts


def _contact_token(token: str, *, in_header: bool) -> tuple[str, str] | None:
    """Recognize whole contact tokens, never an address/link inside career prose."""
    label = re.fullmatch(r"(?i)(email|e-mail|phone|tel|telephone|mobile|cell|linkedin|github|portfolio|website)\s*:\s*(.+)", token)
    key, value = (label[1].lower(), label[2].strip()) if label else (None, token)
    if not in_header and not label:
        return None
    if key in (None, 'email', 'e-mail') and _EMAIL.fullmatch(value):
        return 'email', value
    if key in (None, 'phone', 'tel', 'telephone', 'mobile', 'cell') and _PHONE.fullmatch(value):
        if 10 <= len(re.sub(r'\D', '', value)) <= 15:
            return 'phones', value
    for field, pattern in (('linkedin', _LINKEDIN), ('github', _GITHUB)):
        if key in (None, field) and pattern.fullmatch(value.rstrip('/')):
            return field, value if value.lower().startswith('http') else 'https://' + value
    if key in ('portfolio', 'website') and len(value) <= 1000:
        try:
            parsed = urlsplit(value)
            if (parsed.scheme in ('http', 'https') and parsed.hostname and not parsed.username
                    and not parsed.password and not any(c.isspace() for c in value)):
                return 'portfolio', value
        except ValueError:
            pass
    return None


def _extract_contact(text: str, cancellation_event) -> tuple[dict, set[int]]:
    contact = _empty_contact()
    used: set[int] = set()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    headings = set(_HEADINGS)
    if lines and lines[0].lower().rstrip(":") not in headings and re.fullmatch(
            r"[A-Za-z][A-Za-z .'-]+", lines[0]) and 2 <= len(lines[0].split()) <= 5 and len(lines[0]) <= 100:
        contact["name"] = lines[0]
        used.add(0)
    header_end = next(
        (i for i, line in _checked_rows(lines, cancellation_event)
         if line.lower().rstrip(':').strip() in headings),
        len(lines),
    )
    has_heading = header_end < len(lines)
    for index, line in _checked_rows(lines[:header_end], cancellation_event):
        line = line.strip()
        explicit_location = re.match(r'(?i)^(?:location|address)\s*:\s*', line)
        if explicit_location:
            line = line[explicit_location.end():]
        elif not has_heading:
            # Without section boundaries an employer line is indistinguishable
            # from a home location. Leave it for explicit manual entry.
            continue
        location = re.match(r"^([^,\n]+),\s*([A-Za-z]{2})(?:\s+(\d{5}(?:-\d{4})?))?$", line)
        if location:
            contact["city"], contact["state"], contact["postal_code"] = location.groups()
            used.add(index)
            break
    phones = []
    for index, line in _checked_rows(lines, cancellation_event):
        tokens = [part.strip() for part in re.split(r'[|•]', line) if part.strip()]
        candidates = [_contact_token(token, in_header=index < header_end) for token in tokens]
        if not has_heading and index not in used and not all(candidates):
            # Without section markers, only the opening contact block supports
            # unlabelled suggestions. Career prose ends that inferred header.
            header_end = min(header_end, index)
            candidates = [_contact_token(token, in_header=False) for token in tokens]
        for candidate in candidates:
            if candidate is None:
                continue
            key, value = candidate
            if key == 'phones':
                phones.append(value)
            elif contact[key] is None:
                contact[key] = value
        if candidates and all(candidates):
            used.add(index)
    contact["phones"] = list(dict.fromkeys(phones))[:5]
    return contact, used


def extract_resume_text(data: bytes, format: str, cancellation_event=None) -> dict:
    """Read bounded local text once, retaining extraction/OCR uncertainty."""
    _check_extraction_cancelled(cancellation_event)
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_INPUT_BYTES:
        raise ValueError("Resume exceeds the supported size limit")
    kind = str(format).lower().lstrip(".")
    control = _CancellationFence(cancellation_event) if cancellation_event is not None else None
    needs_ocr = used_ocr = False
    refused = False
    try:
        if kind == "txt":
            text = bytes(data).decode("utf-8")
            warnings: list[str] = []
        elif kind == "pdf":
            text, warnings, needs_ocr, used_ocr = _native_pdf(bytes(data), control)
        elif kind == "docx":
            pages, warnings, _ = _run_native_parser(bytes(data), 'docx', cancelled=control)
            text = pages[0] if pages else ''
        else:
            return {"status": "UNREADABLE", "warnings": ["Unsupported resume format"], "text": "", "used_ocr": False}
    except UnicodeDecodeError:
        _check_extraction_cancelled(cancellation_event)
        return {"status": "UNREADABLE", "warnings": ["Resume text encoding could not be read"], "text": "", "used_ocr": False}
    except ValueError:
        raise
    except ResumeProcessCleanupUnproved:
        # The fixed refusal must surface even during cancellation; the stop
        # is still forbidding any result, but it must not replace this cause.
        refused = True
        raise
    finally:
        # Cleanup errors can replace the local cancellation exception and enter
        # a parser/OCR fallback. An observed stop still forbids a result.
        if control is not None and control.stopped and not refused:
            if control.failure is not None:
                raise control.failure from None
            raise ResumeExtractionCancelled() from None
    _check_extraction_cancelled(cancellation_event)
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError("Resume text exceeds the supported size limit")
    status = "READY_FOR_REVIEW" if text.strip() else ("NEEDS_OCR" if needs_ocr else "UNREADABLE")
    if not text.strip() and not warnings:
        warnings = ["Resume contains no readable text"]
    return {"status":status,"warnings":warnings,"text":text,"used_ocr":used_ocr}


def extract_resume(data: bytes, format: str, source: str, cancellation_event=None) -> dict:
    """Extract reviewable facts from PDF, DOCX, or UTF-8 TXT bytes."""
    if not isinstance(source, str) or len(source) > 1000:
        raise ValueError("Resume source is too long")
    extraction = extract_resume_text(data, format, cancellation_event)
    text, warnings, used_ocr = extraction['text'], list(extraction['warnings']), extraction['used_ocr']
    contact, contact_lines = _extract_contact(text, cancellation_event)
    pairs = _section_facts(text, contact_lines, cancellation_event)
    facts = []
    seen_ids = set()
    overflow = False
    for _, (fact_kind, fact_text) in _checked_rows(pairs, cancellation_event):
        if len(facts) >= 200:
            overflow = True
            continue
        if len(fact_text) > 10000:
            overflow = True
            continue
        # Responsibilities used to be classified as experience. Retain their
        # established IDs so re-extraction cannot duplicate already-saved facts.
        identity_kind = 'experience' if fact_kind == 'responsibility' else fact_kind
        identifier = "fact_" + sha256((source + "\0" + identity_kind + "\0" + fact_text).encode("utf-8")).hexdigest()[:24]
        if identifier in seen_ids:
            continue
        seen_ids.add(identifier)
        facts.append({"id": identifier, "kind": fact_kind, "text": fact_text, "source": source,
                      "confidence": 70.0 if used_ocr else (90.0 if fact_kind == "skill" else 85.0),
                      "verified": False, "user_approved": False})
    status = extraction['status']
    if not text.strip() and not warnings:
        warnings = ["Resume contains no readable text"]
    if overflow:
        warnings = list(warnings) + ["Some extracted facts exceeded review limits and were omitted"]
    date_ranges = []
    for _, fact in _checked_rows(facts, cancellation_event):
        if fact['kind'] in {'experience', 'education', 'project', 'technology_experience'}:
            period = _review_date_range(fact['text'])
            if period:
                date_ranges.append({'fact_id': fact['id'], **period})
    _check_extraction_cancelled(cancellation_event)
    return {"status": status, "warnings": warnings, "contact": contact, "facts": facts,
            "date_ranges": date_ranges}
