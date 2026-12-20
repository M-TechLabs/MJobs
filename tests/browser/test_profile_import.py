"""Real local browser/API acceptance for resume-first profile updates."""
from io import BytesIO
from pathlib import Path
from contextlib import contextmanager
import os
from fixtures.browser_ports import bound_browser_socket
from fixtures.resume_scans import scanned_resume
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright, expect
from reportlab.pdfgen import canvas
import uvicorn

from apps.api.main import create_app
from packages.persistence.store import Store
from services.career_profile import ocr
from services.documents.uploads import save_resume
from tests.integration.test_spine import PROFILE
from cli.ui_navigation import navigate_to_tab

ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def dispatch_queued_resume_extractions(store, output_dir, operation_mode="PERSONAL", worker_gate=None):
    """Run the real worker locally for this browser test; no Redis service needed."""
    from apps.api import main as api_main
    from workers.tasks import execute_operation
    real_queue = api_main.queue_durable_extraction
    threads, failures = [], []
    worker_env = {
        "MJOBS_DATABASE_URL": store.engine.url.render_as_string(hide_password=False),
        "MJOBS_OPERATION_MODE": operation_mode,
        "MJOBS_OUTPUT_DIR": str(output_dir),
    }

    def admit_then_start(*args, **kwargs):
        queued = real_queue(*args, **kwargs)
        def run():
            try:
                if worker_gate is not None and not worker_gate.wait(15):
                    raise TimeoutError("browser test did not release queued extraction worker")
                with patch.dict(os.environ, worker_env):
                    execute_operation(queued["operation_id"])
            except BaseException as error:
                failures.append(error)
        thread = threading.Thread(target=run, daemon=True)
        threads.append(thread)
        thread.start()
        return queued

    with patch.object(api_main, "queue_durable_extraction", side_effect=admit_then_start):
        yield
    for thread in threads:
        thread.join(timeout=15)
        if thread.is_alive():
            raise AssertionError("queued resume extraction worker did not settle")
    if failures:
        raise failures[0]


def resume_pdf(extra=''):
    stream = BytesIO()
    pdf = canvas.Canvas(stream)
    text = pdf.beginText(40, 780)
    for line in ['Example Applicant', 'imported@example.invalid', '+1 202 555 0142',
                 'GitHub: github.com/imported-example', 'Portfolio: https://portfolio.example.invalid',
                 'Skills', 'Python, SQL', 'Work History', 'Example Company | Engineer | 2020-2024',
                 'Responsibilities', 'Maintained support@example.invalid routing.',
                 'Technology Experience', 'Linux services', extra]:
        text.textLine(line)
    pdf.drawText(text)
    pdf.save()
    return stream.getvalue()


def fact_editor_with_text(page, expected_text):
    """Resolve the current React fact editor after each controlled rerender."""
    page.wait_for_function(
        "expected => Array.from(document.querySelectorAll('fieldset.fact textarea'))"
        ".some(textarea => textarea.value === expected)",
        arg=expected_text,
    )
    for fact in page.locator('fieldset.fact').all():
        textarea = fact.locator('textarea')
        if textarea.count() == 1 and textarea.input_value() == expected_text:
            return fact
    raise AssertionError(f'No editable career fact has the expected text: {expected_text!r}')


class ProfileImportCorrectionApiTests(unittest.TestCase):
    """Run durable import and correction coverage without requiring web/dist."""

    def test_corrected_extracted_fact_is_verified_and_survives_fresh_readback(self):
        with tempfile.TemporaryDirectory(prefix='mjobs-profile-correction-api-') as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'profile.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode('PERSONAL')
            store.save_profile(PROFILE)
            client = TestClient(create_app(
                store, 'http://127.0.0.1:1', root, operation_mode='PERSONAL'))
            try:
                upload = client.post(
                    f"/profiles/{PROFILE['id']}/resumes", content=resume_pdf(),
                    headers={'X-Filename': 'base.pdf', 'Content-Type': 'application/pdf'})
                self.assertEqual(upload.status_code, 201, upload.text)
                resume_id = upload.json()['id']
                extraction_endpoint = f"/profiles/{PROFILE['id']}/resumes/{resume_id}/extract"
                admitted = client.post(extraction_endpoint)
                self.assertEqual(admitted.status_code, 202, admitted.text)

                from workers.tasks import execute_operation
                with patch.dict(os.environ, {
                    'MJOBS_DATABASE_URL': store.url,
                    'MJOBS_OUTPUT_DIR': str(root),
                    'MJOBS_OPERATION_MODE': 'PERSONAL',
                }):
                    self.assertEqual(
                        execute_operation(admitted.json()['operation_id'])['status'], 'COMPLETED')
                extracted = client.get(
                    extraction_endpoint + '/queued/' + admitted.json()['operation_id'])
                self.assertEqual(extracted.status_code, 200, extracted.text)
                facts = extracted.json()['result']['facts']
                responsibility = next(fact for fact in facts if fact['kind'] == 'responsibility')
                self.assertFalse(responsibility['verified'])
                self.assertFalse(responsibility['user_approved'])
                corrected_text = 'Maintained support routing for a fictional service team.'
                responsibility.update(
                    text=corrected_text,
                    source='Applicant correction after reviewing the uploaded resume',
                    verified=True,
                    user_approved=True,
                )
                current = client.get(f"/profiles/{PROFILE['id']}")
                self.assertEqual(current.status_code, 200, current.text)
                payload = dict(PROFILE, expected_version=current.json()['version'], facts=facts)
                saved = client.put('/profiles', json=payload)
                self.assertEqual(saved.status_code, 200, saved.text)

                reopened = Store(store.url)
                try:
                    persisted = reopened.profile(PROFILE['id'])
                    corrected = next(fact for fact in persisted['facts']
                                     if fact['kind'] == 'responsibility')
                    self.assertEqual(corrected['text'], corrected_text)
                    self.assertEqual(corrected['source'],
                                     'Applicant correction after reviewing the uploaded resume')
                    self.assertTrue(corrected['verified'])
                    self.assertTrue(corrected['user_approved'])
                    pending = [fact for fact in persisted['facts'] if fact['id'] != corrected['id']]
                    self.assertTrue(pending)
                    self.assertTrue(all(not fact['verified'] and not fact['user_approved']
                                        for fact in pending))
                finally:
                    reopened.engine.dispose()
            finally:
                client.close()
                store.engine.dispose()


@unittest.skipUnless((ROOT / 'apps/web/dist/index.html').is_file(), 'Build apps/web before browser acceptance')
class ProfileImportBrowserTests(unittest.TestCase):
    def complete_queued_profile_match(self, store, output_dir, response, profile_id):
        """Consume this fixture's committed rescore synchronously, without a Redis worker."""
        from packages.persistence import models as m
        from workers import tasks

        self.assertEqual(response.status, 202, response.text())
        admitted = response.json()
        self.assertEqual(admitted['state'], 'QUEUED')
        operation_id = admitted['operation_id']
        with store.engine.connect() as connection:
            operation = connection.execute(m.operations.select().where(
                m.operations.c.id == operation_id)).mappings().one()
            extracting = connection.execute(m.operations.select().where(
                m.operations.c.kind == 'RESUME_EXTRACT_QUEUED',
                m.operations.c.state.in_(['QUEUED', 'RUNNING']))).mappings().all()
        self.assertEqual(extracting, [], 'Extraction workers must settle before matching')
        self.assertEqual(operation['kind'], 'DISCOVER')
        self.assertEqual(operation['entity_id'], profile_id)
        self.assertEqual(operation['state'], 'QUEUED')
        self.assertEqual(set(operation['params']),
                         {'profile_version', 'rescore_only', 'request_id'})
        self.assertIs(operation['params']['rescore_only'], True)
        self.assertEqual(operation['params']['profile_version'], store.profile(profile_id)['version'])
        self.assertTrue(operation['params']['request_id'])

        # The real rescore reads only stored jobs. A collection dispatch is a
        # fixture failure, even if a future implementation would catch its error.
        with patch.dict(os.environ, {
            'MJOBS_DATABASE_URL': store.url,
            'MJOBS_OPERATION_MODE': 'PERSONAL',
            'MJOBS_OUTPUT_DIR': str(output_dir),
        }), patch.object(tasks, 'collect_source', side_effect=AssertionError(
                'Profile rescore must not collect a source')) as collect, \
             patch.object(tasks, 'discover', side_effect=AssertionError(
                'Profile rescore must not discover jobs')) as discover:
            result = tasks.execute_operation(operation_id)
        collect.assert_not_called()
        discover.assert_not_called()
        self.assertEqual(result['status'], 'COMPLETED', result)
        with store.engine.connect() as connection:
            completed = connection.execute(m.operations.select().where(
                m.operations.c.id == operation_id)).mappings().one()
            finished = connection.execute(m.audit.select().where(
                m.audit.c.entity_id == operation_id,
                m.audit.c.action == 'OPERATION_ATTEMPT_FINISHED')).mappings().all()
        self.assertEqual(completed['state'], 'COMPLETED')
        self.assertEqual(completed['attempt_count'], 1)
        self.assertEqual(completed['progress'], 100)
        self.assertIsNone(completed['error'])
        self.assertEqual(len(finished), 1)
        return operation_id

    def test_browser_cancel_stops_resume_extract_without_profile_change(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser-cancel.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode('PERSONAL')
            store.save_profile(PROFILE)
            uploaded = save_resume(store, root, PROFILE['id'], 'base.pdf', 'application/pdf', resume_pdf())
            before = store.profile(PROFILE['id'])
            app = create_app(store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0', operation_mode='PERSONAL')
            sock = bound_browser_socket()
            origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
            thread = threading.Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True)
            started, cancelled = threading.Event(), threading.Event()

            def block_until_cancelled(data, format, source, cancellation_event):
                started.set()
                deadline = time.monotonic() + 5
                from workers.tasks import OperationCancelled
                try:
                    while not cancellation_event.is_set() and time.monotonic() < deadline:
                        time.sleep(0.005)
                except OperationCancelled:
                    cancelled.set()
                    raise
                raise AssertionError('explicit browser cancellation did not reach extraction work')

            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail('Isolated browser cancellation API did not start')
                    time.sleep(0.02)
                from services.career_profile import durable_extraction
                with patch.object(durable_extraction, 'extract_resume', side_effect=block_until_cancelled):
                    with sync_playwright() as pw:
                        browser = pw.chromium.launch(headless=True)
                        page = browser.new_page()
                        page.goto(origin, wait_until='domcontentloaded')
                        navigate_to_tab(page, "Profile")
                        page.locator('#active-profile').select_option(PROFILE['id'])
                        row = page.locator('[data-resume-version="1"]')
                        expect(row).to_be_visible()
                        with dispatch_queued_resume_extractions(store, root):
                            row.get_by_role('button', name='Extract and review').click()
                            self.assertTrue(started.wait(5), 'browser extraction request did not start')
                            row.get_by_role('button', name='Cancel extraction', exact=True).click()
                            expect(page.get_by_role('status').filter(has_text='cancellation requested')).to_be_visible()
                            self.assertTrue(cancelled.wait(5), 'browser cancel control did not stop extraction work')
                            self.assertEqual(store.profile(PROFILE['id']), before)
                            self.assertEqual(store.count('applications'), 0)
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive())

    def test_import_review_preferences_and_resume_history_persist(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode('PERSONAL')
            app = create_app(store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0', operation_mode='PERSONAL')
            sock = bound_browser_socket()
            origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
            thread = threading.Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail('Isolated browser API did not start')
                    time.sleep(0.02)
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    context = browser.new_context(viewport={'width':1365,'height':1000})
                    external, errors = [], []
                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()
                    context.route('**/*', local_only)
                    page = context.new_page()
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(origin, wait_until='domcontentloaded')
                    navigate_to_tab(page, "Profile")
                    page.get_by_label('Full name', exact=True).fill('Original Applicant')
                    page.get_by_label('Email', exact=True).fill('original@example.invalid')
                    phones = page.get_by_label('Phone numbers (one per line)')
                    phones.fill('+1 202 555 0100')
                    phones.press('End')
                    phones.press('Enter')
                    phones.press_sequentially('+1 202 555 0101')
                    expect(phones).to_have_value('+1 202 555 0100\n+1 202 555 0101')
                    page.get_by_label('Desired roles (one per line)').fill('Engineer\nConsultant')
                    page.get_by_label('Work authorization details').fill('Authorized in the United States')
                    page.get_by_label('Sponsorship needs').select_option('NOT_REQUIRED')
                    contacts = {
                        'first_name': ('First name', 'Original'),
                        'middle_name': ('Middle name', 'Q'),
                        'last_name': ('Last name', 'Applicant'),
                        'preferred_name': ('Preferred name', 'Ori'),
                        'city': ('City', 'Tulsa'),
                        'state': ('State or province', 'OK'),
                        'postal_code': ('Postal code', '74101'),
                        'country': ('Country', 'US'),
                        'linkedin': ('LinkedIn', 'https://linkedin.com/in/example'),
                        'github': ('GitHub', 'https://github.com/example'),
                        'portfolio': ('Portfolio', 'https://example.invalid'),
                    }
                    for label, value in contacts.values():
                        page.get_by_label(label, exact=True).fill(value)
                    page.get_by_role('button', name='Save profile', exact=True).click()
                    expect(page.get_by_role('status').filter(has_text='Profile saved')).to_be_visible()
                    # Saving persists first; the dropdown options arrive via the
                    # subsequent profile-list readback. Wait on that actual state.
                    expect(page.locator('#active-profile')).not_to_have_value('')
                    profile_id = page.locator('#active-profile').input_value()
                    self.assertEqual(store.profile(profile_id)['facts'], [])
                    self.assertEqual(store.profile(profile_id)['preferences']['desired_roles'], ['Engineer','Consultant'])
                    page.get_by_label('Choose a resume (up to 10 MiB)').set_input_files(
                        {'name':'base.pdf','mimeType':'application/pdf','buffer':resume_pdf()})
                    page.get_by_label('Resume label', exact=True).fill('Engineering')
                    page.get_by_role('button', name='Store resume', exact=True).click()
                    expect(page.get_by_role('status').filter(has_text='Resume stored locally')).to_be_visible()
                    worker_gate = threading.Event()
                    with dispatch_queued_resume_extractions(store, root, worker_gate=worker_gate):
                        page.get_by_role('button', name='Extract and review', exact=True).click()
                        deadline = time.monotonic() + 5
                        while store.count('worker_operations') < 1 and time.monotonic() < deadline:
                            time.sleep(0.02)
                        self.assertEqual(store.count('worker_operations'), 1)
                        page.reload(wait_until='domcontentloaded')
                        navigate_to_tab(page, "Profile")
                        row = page.locator('[data-resume-version="1"]')
                        expect(row.get_by_role('button', name='Cancel extraction', exact=True)).to_be_visible()
                        self.assertEqual(store.count('worker_operations'), 1)
                        worker_gate.set()
                        review = page.get_by_role('region', name='Resume extraction review')
                        expect(review).to_be_visible()
                        self.assertTrue(all(not box.is_checked() for box in review.locator('input[type=checkbox]').all()))
                    expect(review.get_by_label('Add contact email', exact=False)).not_to_be_checked()
                    expect(review.get_by_label('Add contact github', exact=False)).not_to_be_checked()
                    expect(review.get_by_text('Maintained support@example.invalid routing.', exact=False)).to_be_visible()
                    expect(review.get_by_text('Dates to review: 2020 to 2024.', exact=False)).to_be_visible()
                    expect(review.get_by_text('responsibility', exact=True)).to_be_visible()
                    career_suggestions = review.locator('label.fact-suggestion:has(strong) input[type="checkbox"]')
                    self.assertGreater(career_suggestions.count(), 0)
                    for index in range(career_suggestions.count()):
                        self.assertFalse(career_suggestions.nth(index).is_checked())
                        career_suggestions.nth(index).check()
                    review.get_by_label('Add contact email', exact=False).check()
                    review.get_by_label('Add contact phones', exact=False).check()
                    review.get_by_label('Add contact github', exact=False).check()
                    page.get_by_role('button', name='Add selected to profile editor', exact=True).click()
                    expect(page.get_by_label('Full name', exact=True)).to_have_value('Original Applicant')
                    expect(page.get_by_label('Email', exact=True)).to_have_value('imported@example.invalid')
                    expect(page.get_by_label('Sponsorship needs')).to_have_value('NOT_REQUIRED')
                    expect(page.get_by_label('Work authorization details')).to_have_value('Authorized in the United States')
                    expect(phones).to_have_value('+1 202 555 0142')
                    contacts['github'] = ('GitHub', 'https://github.com/imported-example')
                    expect(page.get_by_label('GitHub', exact=True)).to_have_value(contacts['github'][1])
                    expect(page.get_by_label('Portfolio', exact=True)).to_have_value(contacts['portfolio'][1])
                    page.get_by_role('button', name='Save profile', exact=True).click()
                    expect(page.get_by_role('status').filter(has_text='Profile saved')).to_be_visible()
                    saved = store.profile(profile_id)
                    count = len(saved['facts'])
                    self.assertGreaterEqual(count, 3)
                    self.assertEqual(saved['preferences']['work_authorization'], 'Authorized in the United States')
                    self.assertEqual(saved['preferences']['sponsorship_needs'], 'NOT_REQUIRED')
                    self.assertEqual(saved['answers'], [])
                    for key, (_label, value) in contacts.items():
                        self.assertEqual(saved['contact'][key], value)
                    self.assertTrue(all(not f['verified'] and not f['user_approved'] for f in saved['facts']))
                    self.assertEqual(next(f for f in saved['facts'] if f['kind']=='responsibility')['text'],
                                     'Maintained support@example.invalid routing.')
                    self.assertIn('Example Company | Engineer | 2020-2024', [f['text'] for f in saved['facts']])
                    page.reload(wait_until='domcontentloaded')
                    navigate_to_tab(page, "Profile")
                    expect(page.get_by_label('Email', exact=True)).to_have_value('imported@example.invalid')
                    expect(page.get_by_label('Sponsorship needs')).to_have_value('NOT_REQUIRED')
                    expect(page.get_by_label('Work authorization details')).to_have_value('Authorized in the United States')
                    with dispatch_queued_resume_extractions(store, root):
                        page.get_by_role('button', name='Extract and review', exact=True).click()
                        expect(review).to_be_visible()
                        repeated_suggestions = review.locator(
                            'label.fact-suggestion:has(strong) input[type="checkbox"]')
                        for index in range(repeated_suggestions.count()):
                            repeated_suggestions.nth(index).check()
                    page.get_by_role('button', name='Add selected to profile editor', exact=True).click()
                    page.get_by_role('button', name='Save profile', exact=True).click()
                    expect(page.get_by_role('status').filter(has_text='Profile saved')).to_be_visible()
                    self.assertEqual(len(store.profile(profile_id)['facts']), count)
                    # Correct one imported fact, then explicitly verify and
                    # approve only that reviewed wording. Other extracted
                    # facts remain pending after the same durable save.
                    corrected_text = 'Maintained support routing for a fictional service team.'
                    original_text = 'Maintained support@example.invalid routing.'
                    responsibility = fact_editor_with_text(page, original_text)
                    responsibility.locator('textarea').fill(corrected_text)
                    responsibility = fact_editor_with_text(page, corrected_text)
                    responsibility.get_by_label('Evidence / source', exact=True).fill(
                        'Applicant correction after reviewing the uploaded resume')
                    responsibility = fact_editor_with_text(page, corrected_text)
                    responsibility.locator('input[type="checkbox"]').nth(0).check()
                    responsibility = fact_editor_with_text(page, corrected_text)
                    responsibility.locator('input[type="checkbox"]').nth(1).check()
                    with page.expect_response(lambda response: response.request.method == 'POST'
                            and response.url == origin + '/matches') as corrected_match:
                        with page.expect_response(lambda response: response.request.method == 'PUT'
                                and response.url == origin + '/profiles') as corrected_save:
                            page.get_by_role('button', name='Save profile', exact=True).click()
                    self.assertEqual(corrected_save.value.status, 200, corrected_save.value.text())
                    match_operations = [self.complete_queued_profile_match(
                        store, root, corrected_match.value, profile_id)]
                    expect(page.get_by_role('status').filter(has_text='Profile saved')).to_be_visible()
                    corrected_profile = store.profile(profile_id)
                    corrected_fact = next(f for f in corrected_profile['facts']
                                          if f['kind'] == 'responsibility')
                    self.assertEqual(corrected_fact['text'], corrected_text)
                    self.assertEqual(corrected_fact['source'],
                                     'Applicant correction after reviewing the uploaded resume')
                    self.assertTrue(corrected_fact['verified'])
                    self.assertTrue(corrected_fact['user_approved'])
                    remaining_pending = [f for f in corrected_profile['facts']
                                         if f['id'] != corrected_fact['id']]
                    self.assertTrue(remaining_pending)
                    self.assertTrue(all(not f['verified'] and not f['user_approved']
                                        for f in remaining_pending))
                    page.reload(wait_until='domcontentloaded')
                    navigate_to_tab(page, "Profile")
                    corrected_after_reload = fact_editor_with_text(page, corrected_text)
                    expect(corrected_after_reload.locator('textarea')).to_have_value(corrected_text)
                    expect(corrected_after_reload.locator('input[type="checkbox"]').nth(0)).to_be_checked()
                    expect(corrected_after_reload.locator('input[type="checkbox"]').nth(1)).to_be_checked()
                    page.get_by_label('Resume collection', exact=True).select_option(label='Engineering')
                    page.get_by_label('Choose a resume (up to 10 MiB)').set_input_files(
                        {'name':'updated.pdf','mimeType':'application/pdf','buffer':resume_pdf('Built documented systems.')})
                    page.get_by_role('button', name='Store resume', exact=True).click()
                    expect(page.locator('[data-resume-version="2"]')).to_be_visible()
                    expect(page.locator('[data-resume-version="1"]')).to_be_visible()
                    page.get_by_label('Choose a resume (up to 10 MiB)').set_input_files(
                        {'name':'scanned.pdf','mimeType':'application/pdf','buffer':scanned_resume(mixed=True)})
                    page.get_by_role('button', name='Store resume', exact=True).click()
                    scanned = page.locator('[data-resume-version="3"]')
                    expect(scanned).to_be_visible()
                    profile_before_failed_ocr = store.profile(profile_id)
                    with patch.object(ocr, 'RESOURCE_LIMITS_AVAILABLE', True), \
                         patch.object(ocr.shutil, 'which', side_effect=lambda name:'/synthetic/'+name), \
                         patch.object(ocr, '_run_tool', side_effect=ocr.OCRToolFailure(7, 64, False)):
                        with dispatch_queued_resume_extractions(store, root):
                            scanned.get_by_role('button', name='Extract and review', exact=True).click()
                            review = page.get_by_role('region', name='Resume extraction review')
                            expect(review.get_by_text('Extraction review: READY FOR REVIEW', exact=True)).to_be_visible()
                            expect(review.get_by_text('OCR tool exited with status 7', exact=False)).to_be_visible()
                            expect(review.get_by_text('Diagnostic output was captured and omitted for privacy.', exact=False)).to_be_visible()
                    expect(review).to_be_visible()
                    self.assertEqual(store.profile(profile_id), profile_before_failed_ocr)
                    page.reload(wait_until='domcontentloaded')
                    navigate_to_tab(page, "Profile")
                    expect(page.locator('[data-resume-version="2"]')).to_be_visible()
                    self.assertEqual(page.locator('[data-resume-series]').count(), 1)
                    page.set_viewport_size({'width':390,'height':844})
                    # The viewport protocol returns before Chromium's responsive
                    # layout has settled. Assert the actual eventual geometry.
                    expect(page.locator('html')).to_have_js_property('scrollWidth', 390)
                    self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), 390)
                    self.assertEqual(errors, [])
                    self.assertEqual(external, [])
                    self.assertEqual(store.count('applications'), 0)
                    page.get_by_role('button', name='Add fact', exact=True).click()
                    technology = page.locator('fieldset.fact').last
                    technology.get_by_role('combobox').select_option('technology_experience')
                    technology.get_by_label('Fact text', exact=True).fill('Maintained Linux services for two years')
                    technology.get_by_label('Evidence / source', exact=True).fill('User supplied career history')
                    with page.expect_response(lambda response: response.request.method == 'POST'
                            and response.url == origin + '/matches') as technology_match:
                        page.get_by_role('button', name='Save profile', exact=True).click()
                    match_operations.append(self.complete_queued_profile_match(
                        store, root, technology_match.value, profile_id))
                    expect(page.get_by_role('status').filter(has_text='Profile saved')).to_be_visible()
                    page.reload(wait_until='domcontentloaded')
                    navigate_to_tab(page, "Profile")
                    fact = next(f for f in store.profile(profile_id)['facts'] if f['text'] == 'Maintained Linux services for two years')
                    self.assertEqual(fact['kind'], 'technology_experience')
                    self.assertEqual(fact['text'], 'Maintained Linux services for two years')
                    self.assertFalse(fact['verified'])
                    self.assertFalse(fact['user_approved'])
                    from packages.persistence import models as m
                    with store.engine.connect() as connection:
                        operations = connection.execute(m.operations.select()).mappings().all()
                        rescored = connection.execute(m.audit.select().where(
                            m.audit.c.entity_id == profile_id,
                            m.audit.c.action == 'MATCHES_RECALCULATED')).mappings().all()
                    matches = [operation for operation in operations if operation['kind'] == 'DISCOVER']
                    self.assertEqual(len(set(match_operations)), 2)
                    self.assertEqual({operation['id'] for operation in matches}, set(match_operations))
                    self.assertEqual(len(matches), 2)
                    self.assertTrue(all(operation['state'] == 'COMPLETED'
                                        and operation['attempt_count'] == 1 for operation in matches))
                    self.assertEqual(len(rescored), 2)
                    self.assertEqual({operation['kind'] for operation in operations},
                                     {'DISCOVER', 'RESUME_EXTRACT_QUEUED'})
                    for table in ('job_sources', 'canonical_jobs', 'applications',
                                  'application_attempts', 'ai_evaluation_runs'):
                        self.assertEqual(store.count(table), 0, table)
                    self.assertEqual(errors, [])
                    self.assertEqual(external, [])
                    page.get_by_role('button', name='New profile', exact=True).click()
                    expect(page.get_by_label('Full name', exact=True)).to_have_value('')
                    expect(page.locator('#active-profile')).to_have_value('')
                    expect(page.get_by_label('Choose a resume (up to 10 MiB)')).to_have_count(0)
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive())
