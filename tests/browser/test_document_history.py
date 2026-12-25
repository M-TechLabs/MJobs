"""Real local browser exposes historical facts and checksum-backed downloads."""
import hashlib
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, expect
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from packages.persistence import models as m
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.documents.history import application_documents
from services.company_discovery.fixture_identity import confirm_fixture_company_identity
from tests.integration.test_spine import PROFILE
from sqlalchemy import select, update


class DocumentHistoryBrowserTests(unittest.TestCase):
    def test_saved_resume_feedback_audit_is_mounted_from_local_preparation_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root/'feedback-history.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode('FIXTURE')
            profile = dict(PROFILE, facts=[
                dict(PROFILE['facts'][0]),
                dict(PROFILE['facts'][1], id='sql-experience', kind='experience',
                     text='Built SQL automation for nightly reports.'),
            ])
            store.save_profile(profile)
            with fixture_server() as fixture:
                discover(store, fixture, 'fixture')
                job = store.jobs()[0]
                with store.engine.begin() as connection:
                    connection.execute(update(m.jobs).where(m.jobs.c.id == job['id']).values(
                        skills=['Python', 'SQL']))

                # Match the integration witness: omit one fictional approved fact
                # on the first selector pass and let prepare() perform feedback.
                from services.documents import generate
                select_bullets = generate.tailor.select_bullet_rows

                def omit_supported_fact(rows, target_job):
                    selected, evidence = select_bullets(rows, target_job)
                    self.assertIn('sql-experience', [row['fact_id'] for row in selected])
                    evidence = dict(evidence)
                    evidence['selected_bullet_fact_ids'] = []
                    evidence['omitted_bullet_fact_ids'] = ['sql-experience']
                    evidence['adjusted'] = True
                    return [row for row in selected if row['fact_id'] != 'sql-experience'], evidence

                with patch('services.documents.generate.tailor.select_bullet_rows',
                           side_effect=omit_supported_fact):
                    application_id = prepare(
                        store, job['id'], 'fixture', root, tailor_resume=True)

            prepared_resume = next(row for row in application_documents(
                store, application_id, root) if row['kind'] == 'resume')
            with store.engine.connect() as connection:
                receipt = connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == 'DOCUMENTS_VALIDATED')).mappings().one()
            receipt_resume = next(row for row in receipt['payload']['documents']
                                  if row['id'] == prepared_resume['id'])
            self.assertEqual(receipt_resume['jd_quality_audit'],
                             prepared_resume['generation_context']['jd_quality_audit'])
            self.assertEqual(receipt_resume['sha256'], prepared_resume['sha256'])

            app = create_app(store, 'http://127.0.0.1:1', root,
                             'redis://127.0.0.1:1/0', operation_mode='FIXTURE')
            sock = bound_browser_socket()
            origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
            thread = threading.Thread(
                target=run_owned_browser_server, args=(server,),
                kwargs={'sockets': [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail('Document feedback history API did not start')
                    time.sleep(.02)
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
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
                    page.evaluate("localStorage.setItem('mjobs-profile','fixture')")
                    page.reload()
                    page.get_by_role('navigation', name='Main navigation', exact=True).get_by_role(
                        'button', name='Documents', exact=True).click()
                    library = page.get_by_role('region', name='Document library', exact=True)
                    library.get_by_role(
                        'button',
                        name=f"Open saved application for {job['title']} at {job['company']}",
                        exact=True,
                    ).click()
                    expect(page.get_by_role('heading', name='Application details', exact=True)).to_be_visible()

                    history = context.request.get(
                        f'{origin}/profiles/fixture/applications/{application_id}/documents')
                    self.assertEqual(history.status, 200)
                    saved_resume = next(row for row in history.json()['documents']
                                        if row['kind'] == 'resume')
                    audit = saved_resume['regeneration_audit']
                    self.assertEqual(audit['status'], 'AVAILABLE')
                    self.assertEqual(audit['regeneration_count'], 1)
                    self.assertEqual(audit['max_regenerations'], 1)
                    self.assertEqual(audit['added_fact_count'], 1)
                    self.assertEqual(audit['before']['supported_omitted_terms'], ['SQL'])
                    self.assertEqual(audit['after']['supported_omitted_terms'], [])
                    self.assertEqual(audit['after']['mentioned_terms'], ['Python', 'SQL'])

                    document = page.get_by_role('region', name='resume version 1', exact=True)
                    audit_view = document.get_by_role(
                        'region', name='Preparation keyword feedback', exact=True)
                    expect(audit_view).to_contain_text('Feedback passes used: 1 of 1.')
                    expect(audit_view).to_contain_text('Approved facts added by feedback: 1.')
                    before = audit_view.get_by_role('region', name='Before feedback', exact=True)
                    after = audit_view.get_by_role('region', name='After feedback', exact=True)
                    expect(before).to_contain_text('Approved facts used: 1')
                    expect(before.get_by_role(
                        'region', name='Before feedback: supported by an approved fact that was not included',
                        exact=True)).to_contain_text('SQL')
                    expect(after).to_contain_text('Approved facts used: 2')
                    expect(after.get_by_role(
                        'region', name='After feedback: supported by an approved fact that was not included',
                        exact=True)).to_contain_text('None.')
                    expect(after.get_by_role(
                        'region', name='After feedback: terms mentioned through approved facts',
                        exact=True)).to_contain_text('SQL')

                    audit_text = audit_view.inner_text()
                    for private_fact_id in saved_resume['fact_ids']:
                        self.assertNotIn(private_fact_id, audit_text)
                    for evidence_hash in saved_resume['sha256'].values():
                        self.assertNotIn(evidence_hash, audit_text)
                    page.reload()
                    expect(page.get_by_role('heading', name='Application details', exact=True)).to_be_visible()
                    reloaded_audit = page.get_by_role('region', name='resume version 1', exact=True).get_by_role(
                        'region', name='Preparation keyword feedback', exact=True)
                    expect(reloaded_audit).to_contain_text('Feedback passes used: 1 of 1.')
                    expect(reloaded_audit.get_by_role('region', name='After feedback', exact=True)).to_contain_text('SQL')
                    self.assertFalse(external)
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive())

    def test_cover_letter_comparison_uses_only_validated_same_application_previews(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root/'comparison.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode('FIXTURE')
            store.save_profile(dict(PROFILE, facts=[PROFILE['facts'][0]]))
            with fixture_server() as fixture:
                discover(store, fixture, 'fixture')
            jobs = store.jobs()
            first_job = next(row for row in jobs if row['requisition'] == 'B')
            confirm_fixture_company_identity(store, 'fixture', first_job['id'], first_job['company'])
            application_id = prepare(store, first_job['id'], 'fixture', root)
            first_rows = application_documents(store, application_id, root)
            first_letter = next(row for row in first_rows if row['kind'] == 'cover-letter')
            first_text = (root / application_id / first_letter['files']['txt']).read_bytes()
            prepare(store, first_job['id'], 'fixture', root, cover_letter_style='warm', cover_letter_length='detailed')
            revisions = [row for row in application_documents(store, application_id, root) if row['kind'] == 'cover-letter']
            second_letter = next(row for row in revisions if row['version'] == 2)
            second_path = root / application_id / second_letter['files']['txt']
            other_job = next(row for row in jobs if row['id'] != first_job['id'])
            confirm_fixture_company_identity(store, 'fixture', other_job['id'], other_job['company'])
            other_application_id = prepare(store, other_job['id'], 'fixture', root)
            other_letter = next(row for row in application_documents(store, other_application_id, root)
                                if row['kind'] == 'cover-letter')
            prepare(store, other_job['id'], 'fixture', root, cover_letter_style='warm', cover_letter_length='detailed')
            other_revisions = [row for row in application_documents(store, other_application_id, root)
                               if row['kind'] == 'cover-letter']
            other_second_letter = next(row for row in other_revisions if row['version'] == 2)
            app = create_app(store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0', operation_mode='FIXTURE')
            sock = bound_browser_socket()
            origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
            thread = threading.Thread(target=run_owned_browser_server, args=(server,), kwargs={'sockets':[sock]}, daemon=True)
            thread.start()
            try:
                deadline=time.monotonic()+10
                while not server.started:
                    if not thread.is_alive() or time.monotonic()>deadline:
                        self.fail('Document comparison API did not start')
                    time.sleep(.02)
                with sync_playwright() as pw:
                    browser=pw.chromium.launch(headless=True)
                    context=browser.new_context(accept_downloads=True)
                    external=[]
                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url);route.abort()
                        else:
                            route.continue_()
                    context.route('**/*',local_only)
                    page=context.new_page();page.goto(origin)
                    page.evaluate("localStorage.setItem('mjobs-profile','fixture')")
                    page.reload();page.get_by_role('navigation',name='Main navigation',exact=True).get_by_role(
                        'button',name='Applications',exact=False).click()
                    page.locator('.job-card').filter(has_text=first_job['title']).first.click()
                    earlier=page.get_by_label('Earlier cover-letter version',exact=True)
                    later=page.get_by_label('Later cover-letter version',exact=True)
                    expect(earlier.locator('option')).to_have_count(2)
                    self.assertEqual({option.get_attribute('value') for option in earlier.locator('option').all()},
                                     {first_letter['id'],second_letter['id']})
                    self.assertNotIn(other_letter['id'], {option.get_attribute('value') for option in earlier.locator('option').all()})
                    earlier.select_option(first_letter['id']);later.select_option(second_letter['id'])
                    comparison=page.get_by_role('region',name='Compare cover-letter revisions',exact=True)
                    page.get_by_role('button',name='Compare selected cover letters',exact=True).click()
                    result=page.get_by_role('region',name='Cover-letter comparison result',exact=True)
                    expect(result.get_by_text('Cover letter · v1',exact=True)).to_be_visible()
                    expect(result.get_by_text('Cover letter · v2',exact=True)).to_be_visible()
                    expect(result).to_contain_text(first_letter['preview_text'])
                    expect(result).to_contain_text(second_letter['preview_text'])
                    changes=page.get_by_role('region',name='Cover-letter changes',exact=True)
                    removed=changes.get_by_role('listitem').filter(has_text='I am applying for this position based on the evidence below.')
                    added=changes.get_by_role('listitem').filter(has_text='I would be glad to discuss how the evidence below fits this position.')
                    expect(removed.get_by_text('Removed',exact=True)).to_be_visible()
                    expect(added.get_by_text('Added',exact=True)).to_be_visible()
                    with page.expect_download() as event:
                        page.get_by_role('region',name='cover-letter version 1',exact=True).get_by_role('link',name='Download TXT',exact=True).click()
                    self.assertEqual(Path(event.value.path()).read_bytes(),first_text)

                    page.locator('.job-card').filter(has_text=other_job['title']).first.click()
                    other_result=page.get_by_role('region',name='Cover-letter comparison result',exact=True)
                    expect(other_result).to_have_count(0)
                    self.assertNotIn(first_letter['preview_text'],page.locator('body').inner_text())
                    expect(page.get_by_label('Earlier cover-letter version',exact=True).locator('option')).to_have_count(2)
                    page.get_by_label('Earlier cover-letter version',exact=True).select_option(other_letter['id'])
                    page.get_by_label('Later cover-letter version',exact=True).select_option(other_second_letter['id'])
                    page.get_by_role('button',name='Compare selected cover letters',exact=True).click()
                    expect(other_result).to_contain_text(other_letter['preview_text'])
                    expect(other_result).to_contain_text(other_second_letter['preview_text'])
                    page.locator('.job-card').filter(has_text=first_job['title']).first.click()
                    result=page.get_by_role('region',name='Cover-letter comparison result',exact=True)
                    expect(result).to_have_count(0)
                    self.assertNotIn(other_letter['preview_text'],page.locator('body').inner_text())
                    page.get_by_label('Earlier cover-letter version',exact=True).select_option(first_letter['id'])
                    page.get_by_label('Later cover-letter version',exact=True).select_option(second_letter['id'])
                    page.get_by_role('button',name='Compare selected cover letters',exact=True).click()
                    expect(result).to_contain_text(first_letter['preview_text'])

                    current_profile=store.profile('fixture')
                    current_profile['preferences']={**current_profile.get('preferences',{}),'avoid_terms':['Application']}
                    store.save_profile(current_profile)
                    validated_history=context.request.get(f'{origin}/profiles/fixture/applications/{application_id}/documents').json()['documents']
                    self.assertTrue(next(row for row in validated_history if row['id']==second_letter['id'])['avoid_list_error'])
                    page.get_by_role('button',name='Compare selected cover letters',exact=True).click()
                    expect(comparison.get_by_role('alert')).to_contain_text('Cover-letter validation failed')
                    expect(result).to_have_count(0)
                    current_profile=store.profile('fixture')
                    current_profile['preferences']={**current_profile.get('preferences',{}),'avoid_terms':[]}
                    store.save_profile(current_profile)
                    page.get_by_role('button',name='Compare selected cover letters',exact=True).click()
                    expect(result).to_contain_text(first_letter['preview_text'])

                    endpoint=f'**/profiles/fixture/applications/{application_id}/documents'
                    page.route(endpoint,lambda route: route.fulfill(status=503,content_type='application/json',body='{"detail":"history read unavailable"}'))
                    page.get_by_role('button',name='Compare selected cover letters',exact=True).click()
                    expect(comparison.get_by_role('alert')).to_contain_text('history read unavailable')
                    page.unroute(endpoint)

                    second_path.write_text(second_letter['preview_text']+'\nCorrupted text.\n',encoding='utf-8')
                    page.get_by_role('button',name='Compare selected cover letters',exact=True).click()
                    expect(comparison.get_by_role('alert')).to_contain_text('Cover-letter validation failed')
                    second_path.unlink()
                    page.get_by_role('button',name='Compare selected cover letters',exact=True).click()
                    expect(comparison.get_by_role('alert')).to_contain_text('Cover-letter validation failed')
                    self.assertEqual(store.application(application_id)['document_version'],2)
                    page.get_by_role('button',name='Documents',exact=True).click()
                    generated_library=page.get_by_role('region',name='Document library',exact=True)
                    generated_library.get_by_role(
                        'button',
                        name=f"Open saved application for {first_job['title']} at {first_job['company']}",
                        exact=True,
                    ).click()
                    expect(page.get_by_role('heading',name='Application details',exact=True)).to_be_visible()
                    expect(page.get_by_role('button',name='Resume and prepare current revision',exact=True)).to_be_visible()
                    self.assertEqual(store.application(application_id)['document_version'],2)
                    self.assertFalse(external)
                    context.close();browser.close()
            finally:
                server.should_exit=True;thread.join(timeout=10);sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive())

    def test_original_facts_and_three_downloads_survive_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root/'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode('FIXTURE')
            store.save_profile(dict(PROFILE, facts=[PROFILE['facts'][0]]))
            with fixture_server() as fixture:
                discover(store, fixture, 'fixture')
            job = store.jobs()[0]
            confirm_fixture_company_identity(store, 'fixture', job['id'], job['company'])
            app_id = prepare(store, job['id'], 'fixture', root)
            application_before = store.application(app_id)
            original_documents = {
                row['kind']: row for row in application_documents(store, app_id, root)
                if row['kind'] in ('resume', 'cover-letter')
            }
            self.assertEqual(set(original_documents), {'resume', 'cover-letter'})
            original_downloads = {
                kind: (root / app_id / row['files']['txt']).read_bytes()
                for kind, row in original_documents.items()
            }
            changed_fact = dict(PROFILE['facts'][0], id='changed-python', text='Changed Python fact')
            store.save_profile(dict(PROFILE, facts=[PROFILE['facts'][0], changed_fact]))
            self.assertNotEqual(store.profile('fixture')['version'], application_before['profile_version'])
            row = next(r for r in application_documents(store, app_id) if r['kind']=='resume')
            app = create_app(store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0', operation_mode='FIXTURE')
            sock = bound_browser_socket()
            origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
            thread = threading.Thread(target=run_owned_browser_server, args=(server,), kwargs={'sockets':[sock]}, daemon=True)
            thread.start()
            try:
                deadline=time.monotonic()+10
                while not server.started:
                    if not thread.is_alive() or time.monotonic()>deadline:
                        self.fail('Document browser API did not start')
                    time.sleep(.02)
                with sync_playwright() as pw:
                    browser=pw.chromium.launch(headless=True)
                    context=browser.new_context(accept_downloads=True)
                    external=[]
                    browser_requests=[]
                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url);route.abort()
                        else:
                            route.continue_()
                    context.route('**/*',local_only)
                    page=context.new_page()
                    page.on('request',lambda request: browser_requests.append((request.method,urlsplit(request.url).path)))
                    page.goto(origin)
                    page.evaluate("localStorage.setItem('mjobs-profile','fixture')")
                    for _ in range(2):
                        page.reload()
                        page.get_by_role('navigation',name='Main navigation',exact=True).get_by_role(
                            'button',name='Applications',exact=False).click()
                        page.locator('.job-card').first.click()
                        document=page.get_by_role('region',name='resume version 1',exact=True)
                        document.get_by_text('Generation details and facts',exact=True).click()
                        expect(document.get_by_text('Generation method: deterministic-fact-copy-v2',exact=True)).to_be_visible()
                        expect(document.get_by_text('Source: fictional-test-profile',exact=False)).to_be_visible()
                        expect(document).not_to_contain_text('Changed Python fact')
                        for fmt in ('pdf','docx','txt'):
                            link=document.get_by_role('link',name='Download '+fmt.upper(),exact=True)
                            self.assertIn('/profiles/fixture/documents/',link.get_attribute('href'))
                            with page.expect_download() as event:
                                link.click()
                            data=Path(event.value.path()).read_bytes()
                            self.assertEqual(hashlib.sha256(data).hexdigest(),row['sha256'][fmt])
                    self.assertFalse(external)
                    profile_before=store.profile('fixture')
                    page.get_by_role('navigation',name='Main navigation',exact=True).get_by_role(
                        'button',name='Documents',exact=True).click()
                    library=page.get_by_role('region',name='Document library',exact=True)
                    expect(library.get_by_text('Generated application documents',exact=True)).to_be_visible()
                    expect(library.get_by_role('region',name='resume version 1',exact=True)).to_be_visible()
                    kinds=('BASE_RESUME','MASTER_RESUME','TAILORED_RESUME','COVER_LETTER',
                           'APPLICATION_ANSWER_EXPORT','SUPPORTING_DOCUMENT','CERTIFICATION')
                    for kind in kinds:
                        library.get_by_label('Document type',exact=True).select_option(kind)
                        library.get_by_label('Document label',exact=True).fill(kind+' example')
                        library.get_by_label('Choose a document',exact=False).set_input_files(
                            {'name':'synthetic.txt','mimeType':'text/plain','buffer':b'Original synthetic library file'})
                        library.get_by_role('button',name='Store document',exact=True).click()
                        group=library.get_by_role('region',name=kind+' example collection',exact=True)
                        expect(group.get_by_role('link',name='Download original version 1',exact=True)).to_be_visible()
                        expect(library.get_by_role('button',name='Refresh library',exact=True)).to_be_enabled()
                    library.get_by_label('Document collection',exact=True).select_option(label='CERTIFICATION example')
                    library.get_by_label('Choose a document',exact=False).set_input_files(
                        {'name':'revised.txt','mimeType':'text/plain','buffer':b'Revised synthetic library file'})
                    library.get_by_role('button',name='Store document',exact=True).click()
                    group=library.get_by_role('region',name='CERTIFICATION example collection',exact=True)
                    expect(group.get_by_role('link',name='Download original version 2',exact=True)).to_be_visible()
                    expect(library.get_by_role('button',name='Refresh library',exact=True)).to_be_enabled()
                    browser_requests.clear()
                    library.get_by_role(
                        'button',
                        name=f"Open saved application for {job['title']} at {job['company']}",
                        exact=True,
                    ).click()
                    expect(page.get_by_role('heading',name='Application details',exact=True)).to_be_visible()
                    prepare_button=page.get_by_role('button',name='Resume and prepare current revision',exact=True)
                    expect(prepare_button).to_be_visible()
                    reprepare_path=f'/profiles/fixture/applications/{app_id}/reprepare'
                    with page.expect_response(
                        lambda response: response.request.method=='POST'
                        and urlsplit(response.url).path==reprepare_path
                    ) as reprepare_response:
                        prepare_button.click()
                    response=reprepare_response.value
                    error_code='UNKNOWN'
                    if response.status>=400:
                        try:
                            detail=response.json().get('detail')
                        except (AttributeError,ValueError):
                            detail=None
                        code=detail.get('code') if isinstance(detail,dict) else None
                        if (isinstance(code,str) and code.isascii() and code.isupper()
                                and 0<len(code)<=80 and code.replace('_','').isalnum()):
                            error_code=code
                    self.assertEqual(response.status,200,
                                     f"Reprepare returned HTTP {response.status} ({error_code})")
                    self.assertEqual(reprepare_response.value.json()['id'],app_id)
                    regenerated_application=store.application(app_id)
                    self.assertEqual(regenerated_application['id'],app_id)
                    self.assertEqual(regenerated_application['document_version'],2)
                    self.assertEqual(regenerated_application['profile_version'],store.profile('fixture')['version'])
                    regenerated_documents=application_documents(store,app_id,root)
                    for kind,original in original_documents.items():
                        revisions=sorted((doc for doc in regenerated_documents if doc['kind']==kind),
                                         key=lambda doc:doc['version'])
                        self.assertEqual([doc['version'] for doc in revisions],[1,2])
                        self.assertEqual(revisions[0]['id'],original['id'])
                        self.assertNotEqual(revisions[1]['id'],revisions[0]['id'])
                        self.assertEqual(revisions[0]['sha256'],original['sha256'])
                        self.assertEqual(revisions[1]['profile_version'],store.profile('fixture')['version'])
                        self.assertEqual((root / app_id / revisions[0]['files']['txt']).read_bytes(),
                                         original_downloads[kind])
                    self.assertEqual(
                        [(method,path) for method,path in browser_requests if method=='POST'],
                        [('POST',reprepare_path)],
                    )
                    self.assertFalse(any('submit' in path.lower() for _,path in browser_requests))
                    page.reload()
                    expect(page.get_by_role('heading',name='Application details',exact=True)).to_be_visible()
                    page.get_by_role('navigation',name='Main navigation',exact=True).get_by_role(
                        'button',name='Documents',exact=True).click()
                    generated_documents=page.get_by_role('region',name='Document library',exact=True)
                    for kind in ('resume','cover-letter'):
                        expect(generated_documents.get_by_role('region',name=f'{kind} version 1',exact=True)).to_be_visible()
                        expect(generated_documents.get_by_role('region',name=f'{kind} version 2',exact=True)).to_be_visible()
                        with page.expect_download() as event:
                            generated_documents.get_by_role(
                                'region',name=f'{kind} version 1',exact=True
                            ).get_by_role('link',name='Download TXT',exact=True).click()
                        self.assertEqual(Path(event.value.path()).read_bytes(),original_downloads[kind])
                    group=page.get_by_role('region',name='CERTIFICATION example collection',exact=True)
                    expect(page.get_by_role('region',name='Document library',exact=True)).to_be_visible()
                    expect(group.get_by_role('link',name='Download original version 1',exact=True)).to_be_visible()
                    expect(group.get_by_role('link',name='Download original version 2',exact=True)).to_be_visible()
                    for version,data in [(1,b'Original synthetic library file'),(2,b'Revised synthetic library file')]:
                        with page.expect_download() as event:
                            group.get_by_role('link',name=f'Download original version {version}',exact=True).click()
                        self.assertEqual(Path(event.value.path()).read_bytes(),data)
                    self.assertEqual(store.profile('fixture'),profile_before)
                    self.assertEqual(len(context.request.get(origin+'/profiles/fixture/resumes').json()['resumes']),1)
                    self.assertFalse(external)
                    context.close();browser.close()
            finally:
                server.should_exit=True;thread.join(timeout=10);sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive())
