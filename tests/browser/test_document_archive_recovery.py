"""Browser acceptance for revision archive history, restore, and API failures."""
import hashlib
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from services.documents.uploads import save_resume
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / 'apps/web/dist/index.html').is_file(), 'Build apps/web before browser acceptance')
class DocumentArchiveRecoveryBrowserTests(unittest.TestCase):
    def test_specific_uploaded_revision_archives_restores_and_preserves_bytes(self):
        with tempfile.TemporaryDirectory(prefix='mjobs-document-archive-recovery-') as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode('PERSONAL')
            store.save_profile(dict(PROFILE))

            prior_revision_bytes = b'Synthetic earlier cover letter revision\n'
            original_bytes = b'Synthetic archive recovery revision bytes\n'
            control_bytes = b'Synthetic cover letter that remains active\n'
            prior_revision = save_resume(
                store, root, PROFILE['id'], 'reviewed-cover-letter.txt', 'text/plain',
                prior_revision_bytes, document_kind='COVER_LETTER',
                label='Archive recovery target',
            )
            archived_revision = save_resume(
                store, root, PROFILE['id'], 'reviewed-cover-letter.txt', 'text/plain',
                original_bytes, series_id=prior_revision['series_id'],
                document_kind='COVER_LETTER',
            )
            active_control = save_resume(
                store, root, PROFILE['id'], 'active-cover-letter.txt', 'text/plain',
                control_bytes, document_kind='COVER_LETTER',
                label='Archive recovery control',
            )
            base_resume_bytes = b'Synthetic base resume version 1\n'
            edited_base_resume_bytes = b'Synthetic edited base resume revision\n'
            base_resume = save_resume(
                store, root, PROFILE['id'], 'archive-recovery-base-resume-v1.txt',
                'text/plain', base_resume_bytes, document_kind='BASE_RESUME',
                label='Archive recovery base resume',
            )
            base_resume_digest = base_resume['sha256']
            edited_base_resume_digest = hashlib.sha256(edited_base_resume_bytes).hexdigest()
            self.assertEqual(base_resume['version'], 1)
            self.assertEqual(hashlib.sha256(base_resume_bytes).hexdigest(), base_resume_digest)
            self.assertEqual(archived_revision['version'], 2)
            self.assertNotEqual(archived_revision['revision_id'], active_control['revision_id'])
            before_digest = hashlib.sha256(original_bytes).hexdigest()
            app = create_app(
                store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0',
                operation_mode='PERSONAL',
            )
            sock = bound_browser_socket()
            origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
            thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail('Isolated document archive API did not start')
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context(accept_downloads=True)
                    external = []

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route('**/*', local_only)
                    page = context.new_page()
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(origin, wait_until='domcontentloaded')
                    page.evaluate("localStorage.setItem('mjobs-profile','fixture')")
                    page.reload(wait_until='domcontentloaded')
                    page.get_by_role('button', name='Documents', exact=True).click()
                    expect(page.get_by_role('heading', name='Review and manage your saved documents.', exact=True)).to_be_visible()
                    library = page.get_by_role('region', name='Document library', exact=True)
                    revised_button = library.get_by_role(
                        'button',
                        name='Upload revised version of Archive recovery target',
                        exact=False,
                    ).first
                    with page.expect_file_chooser() as chooser_info:
                        revised_button.click()
                    chooser_info.value.set_files({
                        'name': 'archive-recovery-edited.txt',
                        'mimeType': 'text/plain',
                        'buffer': b'Synthetic edited cover letter revision\n',
                    })
                    library.get_by_role('button', name='Store document', exact=True).click()
                    expect(library.get_by_text('Version 3 · archive-recovery-edited.txt', exact=True)).to_be_visible()
                    base_resume_revision = library.get_by_role(
                        'button',
                        name='Upload revised version of Archive recovery base resume version 1',
                        exact=True,
                    )
                    with page.expect_file_chooser() as chooser_info:
                        base_resume_revision.click()
                    chooser_info.value.set_files({
                        'name': 'archive-recovery-base-resume-edited.txt',
                        'mimeType': 'text/plain',
                        'buffer': edited_base_resume_bytes,
                    })
                    library.get_by_role('button', name='Store document', exact=True).click()
                    expect(library.get_by_text(
                        'Version 2 · archive-recovery-base-resume-edited.txt', exact=True,
                    )).to_be_visible()

                    archive = page.get_by_role('region', name='Document archive', exact=True)
                    prior_name = 'cover letter: Archive recovery target · version 1'
                    target_name = 'cover letter: Archive recovery target · version 2'
                    control_name = 'cover letter: Archive recovery control · version 1'
                    prior_target = archive.get_by_role('article', name=prior_name, exact=True)
                    target = archive.get_by_role('article', name=target_name, exact=True)
                    control = archive.get_by_role('article', name=control_name, exact=True)
                    expect(prior_target.get_by_text('Active', exact=True)).to_be_visible()
                    expect(target.get_by_text('Active', exact=True)).to_be_visible()
                    expect(control.get_by_text('Active', exact=True)).to_be_visible()

                    def download_revision(revision_id):
                        response = context.request.get(
                            f'{origin}/profiles/fixture/document-library/{revision_id}',
                        )
                        self.assertEqual(response.status, 200, response.text())
                        return response.body()

                    self.assertEqual(download_revision(archived_revision['revision_id']), original_bytes)
                    self.assertEqual(hashlib.sha256(
                        download_revision(archived_revision['revision_id']),
                    ).hexdigest(), before_digest)

                    archive_url = (
                        f"**/profiles/fixture/document-library/{archived_revision['revision_id']}/archive"
                    )
                    with page.expect_response(
                        lambda response: response.request.method == 'POST'
                        and response.url.endswith(
                            f"/document-library/{archived_revision['revision_id']}/archive"
                        ),
                    ) as archive_response:
                        target.get_by_role(
                            'button',
                            name='Archive cover letter Archive recovery target · version 2 for profile fixture',
                            exact=True,
                        ).click()
                    self.assertEqual(archive_response.value.status, 200, archive_response.value.text())
                    expect(target.get_by_text('Archived', exact=True)).to_be_visible()
                    expect(prior_target.get_by_text('Active', exact=True)).to_be_visible()
                    expect(control.get_by_text('Active', exact=True)).to_be_visible()
                    active_rows = context.request.get(
                        f'{origin}/profiles/fixture/document-library',
                    ).json()['uploaded']
                    active_ids = {row['revision_id'] for row in active_rows}
                    self.assertNotIn(archived_revision['revision_id'], active_ids)
                    self.assertIn(prior_revision['revision_id'], active_ids)
                    self.assertIn(active_control['revision_id'], active_ids)
                    self.assertEqual(download_revision(archived_revision['revision_id']), original_bytes)

                    # A failed request must preserve active state, show the error, and not retry.
                    failed_archive_url = (
                        f"**/profiles/fixture/document-library/{active_control['revision_id']}/archive"
                    )
                    failed_archive_attempts = []

                    def fail_archive(route):
                        failed_archive_attempts.append(route.request.url)
                        route.fulfill(
                            status=503, content_type='application/json',
                            body='{"detail":"Synthetic archive failure"}',
                        )

                    page.route(failed_archive_url, fail_archive)
                    with page.expect_response(
                        lambda response: response.request.method == 'POST'
                        and response.url.endswith(
                            f"/document-library/{active_control['revision_id']}/archive"
                        ),
                    ) as failed_response:
                        control.get_by_role(
                            'button',
                            name='Archive cover letter Archive recovery control · version 1 for profile fixture',
                            exact=True,
                        ).click()
                    self.assertEqual(failed_response.value.status, 503)
                    self.assertEqual(len(failed_archive_attempts), 1)
                    expect(page.get_by_role('alert')).to_contain_text('Synthetic archive failure')
                    expect(control.get_by_text('Active', exact=True)).to_be_visible()
                    expect(control.get_by_role(
                        'button',
                        name='Archive cover letter Archive recovery control · version 1 for profile fixture',
                        exact=True,
                    )).to_be_visible()
                    active_rows = context.request.get(
                        f'{origin}/profiles/fixture/document-library',
                    ).json()['uploaded']
                    self.assertIn(active_control['revision_id'], {
                        row['revision_id'] for row in active_rows
                    })
                    page.unroute(failed_archive_url)

                    page.reload(wait_until='domcontentloaded')
                    page.get_by_role('button', name='Documents', exact=True).click()
                    archive = page.get_by_role('region', name='Document archive', exact=True)
                    target = archive.get_by_role('article', name=target_name, exact=True)
                    prior_target = archive.get_by_role('article', name=prior_name, exact=True)
                    control = archive.get_by_role('article', name=control_name, exact=True)
                    expect(target.get_by_text('Archived', exact=True)).to_be_visible()
                    expect(prior_target.get_by_text('Active', exact=True)).to_be_visible()
                    expect(control.get_by_text('Active', exact=True)).to_be_visible()
                    self.assertEqual(download_revision(archived_revision['revision_id']), original_bytes)

                    with page.expect_response(
                        lambda response: response.request.method == 'POST'
                        and response.url.endswith(
                            f"/document-library/{archived_revision['revision_id']}/restore"
                        ),
                    ) as restore_response:
                        target.get_by_role(
                            'button',
                            name='Restore cover letter Archive recovery target · version 2 for profile fixture',
                            exact=True,
                        ).click()
                    self.assertEqual(restore_response.value.status, 200, restore_response.value.text())
                    expect(target.get_by_text('Active', exact=True)).to_be_visible()
                    page.reload(wait_until='domcontentloaded')
                    page.get_by_role('button', name='Documents', exact=True).click()
                    archive = page.get_by_role('region', name='Document archive', exact=True)
                    restored = archive.get_by_role('article', name=target_name, exact=True)
                    expect(restored.get_by_text('Active', exact=True)).to_be_visible()
                    expect(archive.get_by_role(
                        'article', name=prior_name, exact=True,
                    ).get_by_text('Active', exact=True)).to_be_visible()
                    restored_bytes = download_revision(archived_revision['revision_id'])
                    self.assertEqual(restored_bytes, original_bytes)
                    self.assertEqual(hashlib.sha256(restored_bytes).hexdigest(), before_digest)

                    uploaded_rows = context.request.get(
                        f'{origin}/profiles/fixture/document-library',
                    ).json()['uploaded']
                    base_resume_revisions = sorted(
                        (row for row in uploaded_rows if row['series_id']==base_resume['series_id']),
                        key=lambda row:row['version'],
                    )
                    self.assertEqual([row['version'] for row in base_resume_revisions], [1, 2])
                    self.assertEqual(base_resume_revisions[0]['revision_id'], base_resume['revision_id'])
                    self.assertNotEqual(
                        base_resume_revisions[1]['revision_id'],
                        base_resume_revisions[0]['revision_id'],
                    )
                    self.assertEqual(base_resume_revisions[0]['sha256'], base_resume_digest)
                    self.assertEqual(base_resume_revisions[1]['sha256'], edited_base_resume_digest)

                    resume_v1_name = 'resume: Archive recovery base resume · version 1'
                    resume_v2_name = 'resume: Archive recovery base resume · version 2'
                    resume_v1 = archive.get_by_role('article', name=resume_v1_name, exact=True)
                    resume_v2 = archive.get_by_role('article', name=resume_v2_name, exact=True)
                    expect(resume_v1.get_by_text('Active', exact=True)).to_be_visible()
                    expect(resume_v2.get_by_text('Active', exact=True)).to_be_visible()

                    resume_v2_digest = base_resume_revisions[1]['sha256']
                    with page.expect_response(
                        lambda response: response.request.method == 'POST'
                        and response.url.endswith(
                            f"/document-library/{base_resume_revisions[1]['revision_id']}/archive"
                        ),
                    ) as resume_archive_response:
                        resume_v2.get_by_role(
                            'button',
                            name='Archive resume Archive recovery base resume · version 2 for profile fixture',
                            exact=True,
                        ).click()
                    self.assertEqual(
                        resume_archive_response.value.status,
                        200,
                        resume_archive_response.value.text(),
                    )
                    expect(resume_v2.get_by_text('Archived', exact=True)).to_be_visible()

                    page.reload(wait_until='domcontentloaded')
                    page.get_by_role('button', name='Documents', exact=True).click()
                    archive = page.get_by_role('region', name='Document archive', exact=True)
                    resume_v1 = archive.get_by_role('article', name=resume_v1_name, exact=True)
                    resume_v2 = archive.get_by_role('article', name=resume_v2_name, exact=True)
                    expect(resume_v2.get_by_text('Archived', exact=True)).to_be_visible()
                    expect(resume_v1.get_by_text('Active', exact=True)).to_be_visible()
                    active_rows = context.request.get(
                        f'{origin}/profiles/fixture/document-library',
                    ).json()['uploaded']
                    active_ids = {row['revision_id'] for row in active_rows}
                    self.assertIn(base_resume_revisions[0]['revision_id'], active_ids)
                    self.assertNotIn(base_resume_revisions[1]['revision_id'], active_ids)
                    archived_resume_bytes = download_revision(
                        base_resume_revisions[1]['revision_id'],
                    )
                    self.assertEqual(archived_resume_bytes, edited_base_resume_bytes)
                    self.assertEqual(
                        hashlib.sha256(archived_resume_bytes).hexdigest(),
                        resume_v2_digest,
                    )

                    with page.expect_response(
                        lambda response: response.request.method == 'POST'
                        and response.url.endswith(
                            f"/document-library/{base_resume_revisions[1]['revision_id']}/restore"
                        ),
                    ) as resume_restore_response:
                        resume_v2.get_by_role(
                            'button',
                            name='Restore resume Archive recovery base resume · version 2 for profile fixture',
                            exact=True,
                        ).click()
                    self.assertEqual(
                        resume_restore_response.value.status,
                        200,
                        resume_restore_response.value.text(),
                    )
                    expect(resume_v2.get_by_text('Active', exact=True)).to_be_visible()
                    page.reload(wait_until='domcontentloaded')
                    page.get_by_role('button', name='Documents', exact=True).click()
                    archive = page.get_by_role('region', name='Document archive', exact=True)
                    resume_v1 = archive.get_by_role('article', name=resume_v1_name, exact=True)
                    resume_v2 = archive.get_by_role('article', name=resume_v2_name, exact=True)
                    expect(resume_v2.get_by_text('Active', exact=True)).to_be_visible()
                    expect(resume_v1.get_by_text('Active', exact=True)).to_be_visible()
                    restored_resume_bytes = download_revision(
                        base_resume_revisions[1]['revision_id'],
                    )
                    self.assertEqual(restored_resume_bytes, edited_base_resume_bytes)
                    self.assertEqual(
                        hashlib.sha256(restored_resume_bytes).hexdigest(),
                        resume_v2_digest,
                    )

                    library = page.get_by_role('region', name='Document library', exact=True)
                    base_resume_group = library.get_by_role(
                        'region', name='Archive recovery base resume collection', exact=True,
                    )
                    expect(base_resume_group.get_by_role(
                        'link', name='Download original version 1', exact=True,
                    )).to_be_visible()
                    expect(base_resume_group.get_by_role(
                        'link', name='Download original version 2', exact=True,
                    )).to_be_visible()
                    uploaded_rows = context.request.get(
                        f'{origin}/profiles/fixture/document-library',
                    ).json()['uploaded']
                    base_resume_revisions = sorted(
                        (row for row in uploaded_rows if row['series_id']==base_resume['series_id']),
                        key=lambda row:row['version'],
                    )
                    self.assertEqual([row['version'] for row in base_resume_revisions], [1, 2])
                    self.assertEqual(base_resume_revisions[0]['revision_id'], base_resume['revision_id'])
                    self.assertNotEqual(
                        base_resume_revisions[1]['revision_id'],
                        base_resume_revisions[0]['revision_id'],
                    )
                    self.assertEqual(base_resume_revisions[0]['sha256'], base_resume_digest)
                    self.assertEqual(base_resume_revisions[1]['sha256'], edited_base_resume_digest)
                    original_base_resume_download = download_revision(base_resume['revision_id'])
                    edited_base_resume_download = download_revision(
                        base_resume_revisions[1]['revision_id'],
                    )
                    self.assertEqual(original_base_resume_download, base_resume_bytes)
                    self.assertEqual(
                        hashlib.sha256(original_base_resume_download).hexdigest(),
                        base_resume_digest,
                    )
                    self.assertEqual(edited_base_resume_download, edited_base_resume_bytes)
                    self.assertEqual(
                        hashlib.sha256(edited_base_resume_download).hexdigest(),
                        edited_base_resume_digest,
                    )
                    self.assertFalse(external)
                    self.assertEqual(errors, [])
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), 'Isolated document archive API must stop')


if __name__ == '__main__':
    unittest.main()
