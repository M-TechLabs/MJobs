"""Prove real local OCR and API review boundaries in an isolated app container."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import threading
import time
from urllib.parse import urlsplit
from unittest.mock import patch

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright, expect
import uvicorn

from apps.api.main import create_app
from fixtures.resume_scans import scanned_resume
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from cli.ui_navigation import navigate_to_tab
from workers.tasks import execute_operation


def finish_queued_extraction(client, store, root, profile_id, resume_id, admitted):
    operation_id = admitted.get('operation_id')
    request_id = admitted.get('request_id')
    assert isinstance(operation_id, str) and operation_id
    assert isinstance(request_id, str) and request_id
    with patch.dict('os.environ', {
            'MJOBS_DATABASE_URL': store.engine.url.render_as_string(hide_password=False),
            'MJOBS_OUTPUT_DIR': str(root),
            'MJOBS_OPERATION_MODE': 'PERSONAL'}):
        execution = execute_operation(operation_id)
    assert execution['status'] == 'COMPLETED', execution
    endpoint = f'/profiles/{profile_id}/resumes/{resume_id}/extract/queued/{operation_id}'
    response = client.get(endpoint)
    assert response.status_code == 200, response.text
    readback = response.json()
    assert readback['operation_id'] == operation_id, readback
    assert readback['request_id'] == request_id, readback
    assert readback['state'] == 'COMPLETED', readback
    assert 'result' in readback, readback
    return readback


def browser_review(store, root, resume_id):
    """Use the built UI with a temporary API and the actual OCR tools."""
    app = create_app(store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0', operation_mode='PERSONAL')
    sock = bound_browser_socket()
    origin = 'http://127.0.0.1:'+str(sock.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
    thread = threading.Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic()+15
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError('Isolated OCR browser API failed to start')
            time.sleep(.02)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                context = browser.new_context()
                external = []
                def local_only(route):
                    if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                        external.append(route.request.url)
                        route.abort()
                    else:
                        route.continue_()
                context.route('**/*', local_only)
                page = context.new_page()
                page.goto(origin)
                page.evaluate("localStorage.setItem('mjobs-profile','ocr-synthetic')")
                page.reload()
                navigate_to_tab(page, "Profile")
                extraction_path = f'/profiles/ocr-synthetic/resumes/{resume_id}/extract/queued'
                with page.expect_response(lambda response:
                        response.request.method == 'POST'
                        and urlsplit(response.url).path == extraction_path) as admission_event:
                    row = page.locator('.document').filter(has=page.locator(
                        f'a[href="/profiles/ocr-synthetic/resumes/{resume_id}"]'))
                    row.get_by_role('button', name='Extract and review', exact=True).click()
                admission_response = admission_event.value
                assert admission_response.status == 202, admission_response.status
                admitted = admission_response.json()
                with TestClient(app) as client:
                    readback = finish_queued_extraction(
                        client, store, root, 'ocr-synthetic', resume_id, admitted)
                review = page.get_by_role('region', name='Resume extraction review')
                expect(review.get_by_text('OCR text may contain mistakes.', exact=False)).to_be_visible(timeout=60000)
                expect(review.get_by_text('Unverified suggestion · confidence 70%', exact=True).first).to_be_visible()
                assert store.profile('ocr-synthetic')['facts'] == []
                python_fact = next(fact for fact in readback['result']['facts'] if fact['text'] == 'Python')
                python_suggestion = review.locator('label.fact-suggestion').filter(has_text='Python').first
                python_suggestion.locator('input[type="checkbox"]').check()
                expect(python_suggestion.locator('input[type="checkbox"]')).to_be_checked()
                page.get_by_role('button', name='Add selected to profile editor', exact=True).click()
                page.get_by_role('button', name='Save profile', exact=True).click()
                expect(page.get_by_role('status').filter(has_text='Profile saved')).to_be_visible()
                page.reload()
                navigate_to_tab(page, "Profile")
                expect(page.get_by_role('textbox', name='Fact text', exact=True).first).to_be_visible()
                saved_profile = store.profile('ocr-synthetic')
                assert [fact['text'] for fact in saved_profile['facts']] == [python_fact['text']]
                assert all(not fact['verified'] and not fact['user_approved']
                           and fact['confidence'] == 70 for fact in saved_profile['facts'])
                assert saved_profile['email'] == 'example@example.invalid'
                assert not external, external
                assert store.count('applications') == 0
                context.close()
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        assert not thread.is_alive()


def run():
    checks = []
    browser_resume_id = None
    with tempfile.TemporaryDirectory(prefix='mjobs-ocr-acceptance-') as directory:
        root = Path(directory)
        store = Store(f'sqlite:///{(root/"test.db").as_posix()}')
        store.migrate()
        store.bind_workspace_mode('PERSONAL')
        profile = dict(id='ocr-synthetic', name='Example Applicant', email='example@example.invalid', facts=[], answers=[])
        try:
            with TestClient(create_app(store, 'http://127.0.0.1:1', root,
                                       operation_mode='PERSONAL')) as client:
                assert client.put('/profiles', json=profile).status_code == 200
                before = store.profile(profile['id'])
                for mixed in (False, True):
                    data = scanned_resume(mixed=mixed)
                    response = client.post('/profiles/ocr-synthetic/resumes', content=data,
                        headers={'X-Filename':'synthetic-scan.pdf', 'Content-Type':'application/pdf'})
                    assert response.status_code == 201, response.text
                    uploaded = response.json()
                    endpoint = f"/profiles/ocr-synthetic/resumes/{uploaded['id']}/extract"
                    admission = client.post(endpoint)
                    assert admission.status_code == 202, admission.text
                    readback = finish_queued_extraction(
                        client, store, root, 'ocr-synthetic', uploaded['id'], admission.json())
                    result = readback['result']
                    assert result['status'] == 'READY_FOR_REVIEW', result
                    # OCR is uncertain (this fixture can read SQL as SOL).
                    # Verify actual recognition, dates and review gates without
                    # silently correcting or treating imperfect text as truth.
                    assert 'Python' in {fact['text'] for fact in result['facts']}, result
                    assert any('2020 - 2024' in fact['text'] for fact in result['facts']), result
                    assert all(not f['verified'] and not f['user_approved'] and f['confidence'] <= 70
                               for f in result['facts']), result
                    if mixed:
                        assert result['contact']['email'] == profile['email'], result
                    assert store.profile(profile['id']) == before
                    assert client.get('/profiles/ocr-synthetic/resumes/'+uploaded['id']).content == data
                    browser_resume_id = uploaded['id']
                    checks.append({'document':'mixed native/scanned' if mixed else 'scanned',
                                   'result':'PASS','pending_fact_count':len(result['facts']),
                                   'synthetic_recognized_text':[f['text'] for f in result['facts']]})
            browser_review(store, root, browser_resume_id)
            checks.append({'document':'scanned resume browser review, explicit save and reload', 'result':'PASS'})
        finally:
            store.engine.dispose()
    return {'result':'PASS','timestamp':datetime.now(timezone.utc).isoformat(),
            'command':'python -m cli.profile_ocr_e2e','target':'Isolated Linux app image, real Poppler/Tesseract, SQLite API and Chromium UI',
            'checks':checks,'profile_mutated_by_extraction':False,'external_submission_enabled':False,
            'acceptance_limits':{'issue_132_application_form_ocr':'NOT_RUN'}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--evidence', type=Path)
    args = parser.parse_args()
    evidence = run()
    if args.evidence:
        args.evidence.parent.mkdir(parents=True, exist_ok=True)
        args.evidence.write_text(json.dumps(evidence, indent=2)+'\n', encoding='utf-8')
    print(json.dumps(evidence, indent=2))
