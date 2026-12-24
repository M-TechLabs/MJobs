import io
import unittest
import subprocess
import sys
import threading
import time
from unittest.mock import patch
from zipfile import ZipFile

from services.career_profile import extraction
from services.career_profile.extraction import extract_resume


class _UnreapableParser:
    """A parser child that never exits and whose bounded reap cannot complete."""

    def __init__(self):
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO()
        self.killed = False
        self.wait_timeouts = []

    def poll(self):
        return None

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        raise subprocess.TimeoutExpired('parser', timeout)


class _ScriptedParser:
    """A scripted parser child; no real process is ever launched."""

    def __init__(self, stdout, exited=True):
        self.stdin = io.BytesIO()
        self.stdout = stdout
        self.exited = exited
        self.returncode = 0

    def poll(self):
        return 0 if self.exited else None

    def kill(self):
        self.exited = True

    def wait(self, timeout=None):
        return 0


class _BlockingStdout:
    """A pipe whose reader stays blocked until the test releases it."""

    def __init__(self):
        self.release = threading.Event()
        self.closed_by = []

    def read(self, size=-1):
        self.release.wait(10)
        return b''

    def close(self):
        self.closed_by.append(threading.current_thread())


class _CancelAfterStart:
    def __init__(self):
        self.calls = 0

    def is_set(self):
        self.calls += 1
        return self.calls > 1


class ResumeExtractionTests(unittest.TestCase):
    def test_cancellation_with_unproven_reap_surfaces_refusal_chained_to_cancel(self):
        child = _UnreapableParser()
        with patch.object(extraction.subprocess, 'Popen', return_value=child):
            with self.assertRaises(extraction.ResumeProcessCleanupUnproved) as caught:
                extraction._run_parser_process(['parser'], b'', _CancelAfterStart(), timeout=5)
        self.assertIsInstance(caught.exception.__cause__, extraction.ResumeExtractionCancelled)
        self.assertTrue(child.killed)

    def test_refusal_is_not_replaced_by_the_cancellation_fence(self):
        def refuse(data, cancelled=None):
            # The stop arrives during parsing, after the entry check passed.
            cancelled.is_set()
            raise extraction.ResumeProcessCleanupUnproved()

        with patch.object(extraction, '_native_pdf', side_effect=refuse):
            with self.assertRaises(extraction.ResumeProcessCleanupUnproved):
                extraction.extract_resume_text(b'%PDF- synthetic', 'pdf',
                                               cancellation_event=_CancelAfterStart())

    def test_blocked_stdout_helper_is_refused_and_never_closed_by_the_caller(self):
        stdout = _BlockingStdout()
        child = _ScriptedParser(stdout, exited=True)
        try:
            with patch.object(extraction.subprocess, 'Popen', return_value=child):
                with self.assertRaises(extraction.ResumeProcessCleanupUnproved):
                    extraction._run_parser_process(['parser'], b'', None, timeout=1)
            self.assertEqual(stdout.closed_by, [])
        finally:
            stdout.release.set()
        deadline = time.monotonic() + 2
        while not stdout.closed_by and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(stdout.closed_by), 1)
        self.assertIsNot(stdout.closed_by[0], threading.current_thread())

    def test_completed_helpers_close_their_own_streams_and_return_output(self):
        stdout = io.BytesIO(b'{}')
        child = _ScriptedParser(stdout, exited=True)
        with patch.object(extraction.subprocess, 'Popen', return_value=child):
            result = extraction._run_parser_process(['parser'], b'', None, timeout=5)
        self.assertEqual(result.stdout, b'{}')
        self.assertTrue(stdout.closed)
        self.assertTrue(child.stdin.closed)

    def test_unreapable_parser_child_is_refused_not_reported_as_timeout(self):
        from services.career_profile.ocr import PROCESS_CLEANUP_TIMEOUT
        child = _UnreapableParser()
        with patch.object(extraction.subprocess, 'Popen', return_value=child):
            with self.assertRaises(extraction.ResumeProcessCleanupUnproved):
                extraction._run_parser_process(['parser'], b'', None, timeout=0.01)
        self.assertTrue(child.killed)
        self.assertEqual(child.wait_timeouts, [PROCESS_CLEANUP_TIMEOUT])

    def test_unreaped_child_maps_to_fixed_durable_refusal(self):
        from services.career_profile import durable_extraction
        digest = 'a' * 64
        operation = {'kind': durable_extraction.OPERATION_KIND, 'entity_id': 'resume-1', 'params': {
            'profile_id': 'profile-1', 'resume_id': 'resume-1', 'resume_sha256': digest,
            'request_id': 'intent-' + 'b' * 16, 'extractor_version': durable_extraction.EXTRACTOR_VERSION}}
        record = {'id': 'resume-1', 'sha256': digest, 'format': 'pdf'}
        with patch.object(durable_extraction, 'read_resume', return_value=(record, b'%PDF-')), \
             patch.object(durable_extraction, 'extract_resume',
                          side_effect=extraction.ResumeProcessCleanupUnproved()):
            with self.assertRaises(durable_extraction.DurableExtractionError) as caught:
                durable_extraction.extract_for_operation(None, None, operation, lambda: None)
        self.assertEqual(caught.exception.code, 'RESUME_EXTRACTION_CLEANUP_UNPROVED')

    def test_parser_child_is_killed_promptly_when_cancellation_is_requested(self):
        self.assertTrue(hasattr(extraction, '_run_parser_process'), 'parser process runner must expose cancellation')
        cancelled = threading.Event()
        timer = threading.Timer(0.15, cancelled.set)
        started = time.monotonic()
        timer.start()
        try:
            with self.assertRaises(extraction.ResumeExtractionCancelled):
                extraction._run_parser_process([sys.executable, '-c', 'import time; time.sleep(30)'], b'', cancelled)
        finally:
            timer.cancel()
        self.assertLess(time.monotonic() - started, 2)

    def test_worker_cancellation_exception_reaps_native_child_promptly(self):
        from workers.operations import OperationCancelled
        children = []
        original_popen = subprocess.Popen
        def launch(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            children.append(child)
            return child
        class WorkerCancellation:
            def is_set(self):
                if children:
                    raise OperationCancelled('synthetic persisted cancellation')
                return False
        started = time.monotonic()
        try:
            with patch.object(extraction.subprocess, 'Popen', side_effect=launch):
                with self.assertRaises(OperationCancelled):
                    extraction._run_parser_process(
                        [sys.executable, '-c', 'import time; time.sleep(60)'], b'', WorkerCancellation())
            self.assertLess(time.monotonic() - started, 10)
            self.assertIsNotNone(children[0].poll(), 'cancelled native child remained alive')
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait()

    def test_parser_child_output_limit_terminates_writer(self):
        self.assertTrue(hasattr(extraction, '_run_parser_process'), 'parser process runner must expose output bounds')
        with self.assertRaisesRegex(ValueError, 'output limit'):
            extraction._run_parser_process(
                [sys.executable, '-c', "import sys; sys.stdout.write('x' * 3000000)"],
                b'', threading.Event(), timeout=5)

    def test_native_parser_timeout_fails_closed_without_facts_or_raw_diagnostics(self):
        with patch.object(extraction, '_run_parser_process',
                   side_effect=subprocess.TimeoutExpired('parser', 15, output=b'private resume text')) as run:
            result = extract_resume(b'%PDF- synthetic', 'pdf', 'uploaded.pdf')

        self.assertEqual(result['status'], 'UNREADABLE')
        self.assertEqual(result['facts'], [])
        self.assertEqual(result['contact']['email'], None)
        self.assertTrue(any('time limit' in warning.lower() for warning in result['warnings']))
        self.assertNotIn('private resume text', str(result))
        self.assertEqual(run.call_args.kwargs['timeout'], 15)

    def test_native_parser_child_receives_document_on_stdin_without_application_secrets(self):
        completed = subprocess.CompletedProcess([], 0,
            b'{"pages":["Applicant\\nSkills\\nPython"],"warnings":[],"scanned":[]}')
        with patch.object(extraction, '_run_parser_process', return_value=completed) as run, \
             patch.dict('os.environ', {'DATABASE_URL': 'private-database', 'OPENAI_API_KEY': 'private-key'}):
            result = extract_resume(b'%PDF- private contents', 'pdf', 'uploaded.pdf')

        self.assertIn('Python', [fact['text'] for fact in result['facts']])
        args, kwargs = run.call_args
        self.assertIn('services.career_profile.parser_worker', args[0])
        self.assertEqual(args[0][-1], 'pdf')
        self.assertNotIn(b'private contents', b' '.join(arg.encode() for arg in args[0]))
        self.assertEqual(args[1], b'%PDF- private contents')
        self.assertNotIn('DATABASE_URL', kwargs['env'])
        self.assertNotIn('OPENAI_API_KEY', kwargs['env'])

    def test_native_parser_launch_and_protocol_failures_are_safe_unreadable_results(self):
        outcomes = [OSError('private executable path'),
                    subprocess.CompletedProcess([], 1, b'private parser output'),
                    subprocess.CompletedProcess([], 0, b'not-json')]
        for outcome in outcomes:
            mock_options = ({'side_effect': outcome} if isinstance(outcome, BaseException)
                            else {'return_value': outcome})
            with self.subTest(outcome=type(outcome).__name__), \
                 patch.object(extraction, '_run_parser_process', **mock_options):
                result = extract_resume(b'%PDF- synthetic', 'pdf', 'uploaded.pdf')
            self.assertEqual(result['status'], 'UNREADABLE')
            self.assertEqual(result['facts'], [])
            self.assertEqual(result['contact']['email'], None)
            self.assertNotIn('private', str(result))

    def test_dated_career_facts_have_review_ranges_without_changed_text_or_approval(self):
        lines = ['Example Co | Engineer | Jan 2020 - December 2023',
                 'Other Co | Administrator | 2024 - Present',
                 'Earlier role | 03/2018 - 2019-12']
        result = extract_resume(('Experience\n'+'\n'.join(lines)).encode(), 'txt', 'resume')
        self.assertEqual([f['text'] for f in result['facts']], lines)
        self.assertEqual([(r['start'], r['end']) for r in result['date_ranges']],
                         [('2020-01', '2023-12'), ('2024', 'PRESENT'), ('2018-03', '2019-12')])
        self.assertEqual([r['fact_id'] for r in result['date_ranges']], [f['id'] for f in result['facts']])
        self.assertTrue(all(not f['verified'] and not f['user_approved'] for f in result['facts']))

    def test_uncertain_dates_remain_original_text_without_inferred_chronology(self):
        lines = ['Engineer 2024 - 2020', 'Engineer 2020 - 2022 and 2023 - Present',
                 'Engineer 03/04/2020 - 05/06/2024', 'Engineer 2020-2021-2022',
                 'Engineer approximately 2020 through the pandemic', 'Engineer 2020-13 - 2024-14',
                 'Identifier 12020-20240', 'Engineer 2024-12 - 2024-01', 'Engineer 2020–2021–2022',
                 'Engineer 2020 - 2021 - 2022', 'Engineer 2019 - 2020.05',
                 'Engineer 2020 - 2021.foo', 'Engineer 2020 - 2021, 2022',
                 'Engineer 2019; 2020 - 2021']
        result = extract_resume(('Experience\n'+'\n'.join(lines)).encode(), 'txt', 'resume')
        self.assertEqual([f['text'] for f in result['facts']], lines)
        self.assertEqual(result['date_ranges'], [])

    def test_responsibilities_have_their_own_pending_fact_type(self):
        result = extract_resume(b'Responsibilities\nMaintain Linux servers.\nAchievements\nReduced incidents.',
                                'txt', 'resume')
        self.assertEqual([(f['kind'], f['text']) for f in result['facts']],
                         [('responsibility', 'Maintain Linux servers.'), ('accomplishment', 'Reduced incidents.')])
        # The previous extractor classified this duty as experience. A saved
        # fact must retain its ID when the same upload is extracted again.
        legacy = extract_resume(b'Experience\nMaintain Linux servers.', 'txt', 'resume')['facts'][0]
        self.assertEqual(result['facts'][0]['id'], legacy['id'])

    def test_txt_extracts_contact_sections_and_split_skills(self):
        data = b"""Jane Q. Example\njane@example.com | +1 (312) 555-0199\nLinkedIn: https://www.linkedin.com/in/jane-example\nChicago, IL 60601\n\nSUMMARY\nPlatform engineer with 10 years of experience.\n\nSKILLS\nPython, PostgreSQL; Docker | Kubernetes\n\nEXPERIENCE\n2020 - Present -- Senior Engineer\nBuilt durable systems and reduced incidents by 30%.\n\nEDUCATION\nB.S. Computer Science, State University, 2014\n"""
        result = extract_resume(data, "txt", "base-resume")

        self.assertEqual(result["status"], "READY_FOR_REVIEW")
        self.assertEqual(result["contact"]["email"], "jane@example.com")
        self.assertEqual(result["contact"]["phones"], ["+1 (312) 555-0199"])
        self.assertEqual(result["contact"]["linkedin"], "https://www.linkedin.com/in/jane-example")
        self.assertEqual(result["contact"]["city"], "Chicago")
        self.assertEqual(result["contact"]["state"], "IL")
        skill_text = [fact["text"] for fact in result["facts"] if fact["kind"] == "skill"]
        self.assertEqual(skill_text, ["Python", "PostgreSQL", "Docker", "Kubernetes"])
        self.assertTrue(any(f["kind"] == "experience" and "30%" in f["text"] for f in result["facts"]))
        self.assertTrue(all(f["verified"] is False and f["user_approved"] is False for f in result["facts"]))

    def test_pdf_native_text_is_extracted_and_empty_pdf_is_unreadable(self):
        from reportlab.pdfgen.canvas import Canvas
        from pypdf import PdfWriter

        output = io.BytesIO()
        canvas = Canvas(output, pagesize=(200, 200))
        for y, line in ((180, "Alex Example"), (160, "alex@example.com"), (140, "SKILLS"), (120, "Go, Linux")):
            canvas.drawString(20, y, line)
        canvas.save()
        result = extract_resume(output.getvalue(), "pdf", "uploaded.pdf")
        self.assertEqual(result["status"], "READY_FOR_REVIEW")
        self.assertEqual(result["contact"]["email"], "alex@example.com")

        blank = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.write(blank)
        ocr_result = extract_resume(blank.getvalue(), "pdf", "scan.pdf")
        self.assertEqual(ocr_result["status"], "UNREADABLE")

    def test_docx_native_text_is_extracted(self):
        document_xml = b'''<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Sam Example</w:t></w:r></w:p><w:p><w:r><w:t>sam@example.com</w:t></w:r></w:p><w:p><w:r><w:t>SKILLS</w:t></w:r></w:p><w:p><w:r><w:t>Rust, SQL</w:t></w:r></w:p></w:body></w:document>'''
        content_types = b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types" />'
        data = io.BytesIO()
        with ZipFile(data, "w") as archive:
            archive.writestr("[Content_Types].xml", content_types)
            archive.writestr("word/document.xml", document_xml)
        result = extract_resume(data.getvalue(), "docx", "resume.docx")
        self.assertEqual(result["status"], "READY_FOR_REVIEW")
        self.assertEqual(result["contact"]["email"], "sam@example.com")
        self.assertEqual([f["text"] for f in result["facts"] if f["kind"] == "skill"], ["Rust", "SQL"])

    def test_bad_input_is_unreadable_and_source_is_bounded(self):
        result = extract_resume(b"not a document", "pdf", "resume.pdf")
        self.assertEqual(result["status"], "UNREADABLE")
        with self.assertRaises(ValueError):
            extract_resume(b"hello", "txt", "x" * 1001)

    def test_contact_stays_in_header_and_does_not_promote_dates_or_headings(self):
        text = ("SKILLS\nPython\nEXPERIENCE\n2020 - 2024\nSalary 2020123456\n"
                "Email: person@example.com\nLinkedIn: linkedin.com/in/person\n")
        result = extract_resume(text.encode(), "txt", "resume")
        self.assertIsNone(result["contact"]["name"])
        self.assertEqual(result["contact"]["phones"], [])
        self.assertIsNone(result["contact"]["postal_code"])
        self.assertEqual(result["contact"]["linkedin"], "https://linkedin.com/in/person")
        self.assertFalse(any("person@example.com" in fact["text"] for fact in result["facts"]))

    def test_duplicate_facts_are_unique_and_overflow_is_warned(self):
        text = "SKILLS\nPython, Python\n" + ("PROJECTS\n" + ("x" * 10001))
        result = extract_resume(text.encode(), "txt", "resume")
        self.assertEqual(len(result["facts"]), 1)
        self.assertTrue(any("limits" in warning for warning in result["warnings"]))

    def test_invalid_utf8_is_unreadable(self):
        result = extract_resume(b"\xff\xfe", "txt", "resume")
        self.assertEqual(result["status"], "UNREADABLE")

    def test_skills_and_employer_locations_do_not_become_home_address(self):
        result = extract_resume(b"Example Applicant\nSKILLS\nGo, AI\nEXPERIENCE\nBoston, MA 02101", 'txt', 'resume')
        self.assertIsNone(result['contact']['city'])
        self.assertIsNone(result['contact']['postal_code'])

    def test_short_unheaded_summary_is_preserved_after_contact_name(self):
        result = extract_resume(b"Example Applicant\nExperienced systems administrator\nSKILLS\nLinux", 'txt', 'resume')
        self.assertIn('Experienced systems administrator', [f['text'] for f in result['facts']])

    def test_header_salary_or_identifier_is_not_a_phone(self):
        result = extract_resume(b"Example Applicant\nExpected salary 1000000000\nEmployee ID 3456789012\nSkills\nPython", 'txt', 'resume')
        self.assertEqual(result['contact']['phones'], [])

    def test_unheaded_ambiguous_company_is_not_a_home_location(self):
        result = extract_resume(b"Jane Example\nAcme, OK\nBuilt systems", 'txt', 'resume')
        self.assertIsNone(result['contact']['city'])

    def test_large_compressed_docx_part_is_rejected_before_xml_parse(self):
        from zipfile import ZIP_DEFLATED
        stream = io.BytesIO()
        with ZipFile(stream, 'w', compression=ZIP_DEFLATED) as archive:
            archive.writestr('[Content_Types].xml', '<Types/>')
            archive.writestr('word/document.xml', '<document>'+(' ' * (2 * 1024 * 1024))+'</document>')
        with self.assertRaisesRegex(ValueError, 'XML part'):
            extract_resume(stream.getvalue(), 'docx', 'resume')

    def test_work_history_dates_and_email_responsibility_are_preserved(self):
        result = extract_resume(
            b'Example Applicant\nWork History\nExample Co | Engineer | 2020-2024\n'
            b'Maintained support@example.invalid routing and reduced incidents.\n'
            b'Technology Experience\nLinux administration\n', 'txt', 'uploaded-resume:one')
        self.assertIsNone(result['contact']['email'])
        self.assertIn(('experience', 'Example Co | Engineer | 2020-2024'),
                      [(f['kind'], f['text']) for f in result['facts']])
        self.assertIn(('experience', 'Maintained support@example.invalid routing and reduced incidents.'),
                      [(f['kind'], f['text']) for f in result['facts']])
        self.assertIn(('technology_experience', 'Linux administration'),
                      [(f['kind'], f['text']) for f in result['facts']])
        self.assertTrue(all(not f['verified'] and not f['user_approved'] for f in result['facts']))

    def test_contact_links_are_reviewable_and_body_links_remain_facts(self):
        result = extract_resume(
            b'Example Applicant\napplicant@example.invalid | +1 202 555 0142\n'
            b'GitHub: github.com/example\nPortfolio: https://example.invalid/work\n'
            b'Projects\nBuilt https://github.com/employer/product for support@example.invalid\n',
            'txt', 'uploaded-resume:one')
        self.assertEqual(result['contact']['github'], 'https://github.com/example')
        self.assertEqual(result['contact']['portfolio'], 'https://example.invalid/work')
        self.assertEqual(result['contact']['email'], 'applicant@example.invalid')
        self.assertEqual(result['contact']['phones'], ['+1 202 555 0142'])
        self.assertEqual([(f['kind'], f['text']) for f in result['facts']],
                         [('project', 'Built https://github.com/employer/product for support@example.invalid')])

    def test_unlabelled_body_contact_is_not_attributed_to_applicant(self):
        result = extract_resume(b'Example Applicant\nExperience\nreference@example.invalid\n'
                                b'https://linkedin.com/in/supervisor\n', 'txt', 'resume')
        self.assertIsNone(result['contact']['email'])
        self.assertIsNone(result['contact']['linkedin'])
        self.assertEqual(len(result['facts']), 2)

    def test_unheaded_prose_ends_inferred_contact_header(self):
        result = extract_resume(b'Example Applicant\nManaged client systems.\n'
                                b'supervisor@example.invalid\nhttps://github.com/supervisor\n',
                                'txt', 'resume')
        self.assertIsNone(result['contact']['email'])
        self.assertIsNone(result['contact']['github'])
        self.assertEqual([f['text'] for f in result['facts']],
                         ['Managed client systems.', 'supervisor@example.invalid', 'https://github.com/supervisor'])

    def test_unsafe_contact_links_are_never_suggested(self):
        for link in ('javascript:alert(1)', 'https://user:password@example.invalid',
                     'https://example.invalid/with space'):
            result = extract_resume(('Example Applicant\nPortfolio: '+link+'\nSkills\nPython').encode(), 'txt', 'resume')
            self.assertIsNone(result['contact']['portfolio'])

    def test_native_pdf_and_docx_preserve_reviewable_chronology_and_links(self):
        from reportlab.pdfgen.canvas import Canvas
        from xml.sax.saxutils import escape
        lines = ['Example Applicant', 'GitHub: github.com/example',
                 'Work History', 'Example Co | Engineer | 2020-2024',
                 'Responsibilities', 'Maintained support@example.invalid routing.',
                 'Achievements', 'Reduced incidents by 30%.',
                 'Technology Experience', 'Linux administration']
        pdf = io.BytesIO()
        canvas = Canvas(pdf)
        text = canvas.beginText(40, 780)
        for line in lines:
            text.textLine(line)
        canvas.drawText(text)
        canvas.save()
        docx = io.BytesIO()
        with ZipFile(docx, 'w') as archive:
            archive.writestr('[Content_Types].xml', '<Types/>')
            archive.writestr('word/document.xml',
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>' +
                ''.join('<w:p><w:r><w:t>'+escape(line)+'</w:t></w:r></w:p>' for line in lines) +
                '</w:body></w:document>')
        for format, data in [('pdf', pdf.getvalue()), ('docx', docx.getvalue())]:
            with self.subTest(format=format):
                result = extract_resume(data, format, 'uploaded-resume:two')
                self.assertIsNone(result['contact']['email'])
                self.assertEqual(result['contact']['github'], 'https://github.com/example')
                self.assertEqual([(f['kind'],f['text']) for f in result['facts']], [
                    ('experience', 'Example Co | Engineer | 2020-2024'),
                    ('responsibility', 'Maintained support@example.invalid routing.'),
                    ('accomplishment', 'Reduced incidents by 30%.'),
                    ('technology_experience', 'Linux administration')])
                self.assertTrue(all(f['source'] == 'uploaded-resume:two' and not f['verified']
                                    and not f['user_approved'] for f in result['facts']))
                self.assertEqual(result['date_ranges'], [{'fact_id': result['facts'][0]['id'],
                    'raw': '2020-2024', 'start': '2020', 'end': '2024'}])


if __name__ == "__main__":
    unittest.main()
