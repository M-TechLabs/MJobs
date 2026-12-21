"""Real mounted search selection, frozen advisory work, reload and stale preview."""
import os
import threading
import time
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from tests.integration import test_selected_search_ai as fixture
from cli.ui_navigation import navigate_to_tab


class SelectedSearchAIBrowserTests(fixture.SelectedSearchAIHarness):
    def test_selection_stale_preview_worker_and_history_reload(self):
        from services.ai.usage_receipt import capture_attempt

        class ZeroUsageRouter(self.router):
            def generate_structured(self, **kwargs):
                result = super().generate_structured(**kwargs)
                capture_attempt({
                    'provider': 'synthetic', 'model': 'fixture', 'status': 'SUCCESS',
                    'request_sent': True, 'prompt_tokens': 0, 'completion_tokens': 0,
                    'estimated_cost': 0, 'cost_provenance': 'PRICE_TABLE_ESTIMATE',
                })
                return result

        self.router = ZeroUsageRouter
        self.store.save_ai_cost_policy('fixture', {
            **self.store.ai_cost_policy('fixture'), 'max_document_candidates': 1})
        budget_environment = patch.dict(os.environ, {
            'MJOBS_AI_TASK_BUDGETS_USD': '{"job_scoring": 4.0}',
            'MJOBS_AI_PROVIDER_BUDGETS_USD': '{"openai-compatible": 8.0}',
            'MJOBS_AI_BUDGET_WARNING_THRESHOLD': '0.6',
            'MJOBS_AI_SHARED_ADMISSION_REQUIRED': 'false',
        }, clear=False)
        telemetry_engine = patch('services.ai.telemetry._DEFAULT_ENGINE', None)
        sock = bound_browser_socket()
        origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(create_app(self.store, 'http://127.0.0.1:1',
            self.root, 'redis://127.0.0.1:1/0', operation_mode='PERSONAL'), log_level='error'))
        thread = threading.Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True)
        try:
            budget_environment.start()
            telemetry_engine.start()
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail('Synthetic API did not start')
                time.sleep(.02)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                try:
                    page = browser.new_page()
                    external = []
                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url); route.abort()
                        else:
                            route.continue_()
                    page.route('**/*', local_only)
                    page.goto(origin, wait_until='domcontentloaded')
                    page.locator('#active-profile').select_option('fixture')
                    navigate_to_tab(page, "AI Settings")
                    panel = page.get_by_role('region',name='AI cost controls',exact=True)
                    with self.store.engine.begin() as connection:
                        connection.execute(update(m.jobs).where(m.jobs.c.id == self.cloud).values(skills=[]))
                    panel.get_by_role('button',name='Preview AI work plan',exact=True).click()
                    grounded = panel.get_by_role('region',name='Planned AI candidates',exact=True)
                    expect(grounded).to_contain_text('current approved skill evidence')
                    expect(grounded).to_contain_text('Infrastructure engineer')
                    expect(grounded).to_contain_text('1 job has unknown skill coverage')
                    grounded.get_by_text('Why this candidate was selected',exact=True).click()
                    expect(grounded).to_contain_text('Approved skill evidence coverage: 100%')
                    expect(grounded).to_contain_text('not qualification')
                    self.assertEqual(self.calls, [])
                    selector = panel.get_by_label('AI candidate search',exact=True)
                    selector.select_option('systems')
                    evaluate = panel.get_by_role('button',name='Evaluate planned AI candidates',exact=True)
                    expect(evaluate).to_be_disabled()
                    panel.get_by_role('button',name='Preview AI work plan',exact=True).click()
                    preview = panel.get_by_role('region',name='Planned AI candidates',exact=True)
                    expect(preview).to_contain_text('Infrastructure engineer')
                    selector.select_option('cloud')
                    expect(evaluate).to_be_disabled()
                    expect(preview).to_have_count(0)
                    panel.get_by_role('button',name='Preview AI work plan',exact=True).click()
                    expect(preview).to_contain_text('Infrastructure engineer')
                    self.assertEqual(self.calls,[])
                    with self.store.engine.begin() as c:
                        c.execute(update(m.search_profiles).where(m.search_profiles.c.id=='cloud').values(name='Cloud revised'))
                    evaluate.click()
                    expect(panel).to_contain_text('the previous plan is stale')
                    expect(evaluate).to_be_disabled()
                    panel.get_by_role('button',name='Preview AI work plan',exact=True).click()
                    expect(preview).to_contain_text('Cloud revised')
                    evaluate.click()
                    expect(panel.get_by_role('region',name='Durable AI evaluations')).to_contain_text('QUEUED')
                    with self.store.engine.connect() as c:
                        operation=c.execute(select(m.operations.c.id).where(m.operations.c.kind=='AI_EVALUATE_QUEUED')).scalar_one()
                    with self.store.engine.begin() as c:
                        c.execute(update(m.search_profiles).where(m.search_profiles.c.id=='cloud').values(name='Changed after admission'))
                    self.assertEqual(self.run_worker(operation)['status'],'COMPLETED')
                    saved_run = self.client.get('/profiles/fixture/ai-cost-plan/evaluations').json()['runs'][0]
                    self.assertEqual(saved_run['usage']['attempt_count'], 1)
                    self.assertEqual(saved_run['usage']['sent_attempt_count'], 1)
                    self.assertEqual(saved_run['usage']['prompt_tokens'], 0)
                    self.assertEqual(saved_run['usage']['completion_tokens'], 0)
                    self.assertEqual(saved_run['usage']['estimated_cost_usd'], 0.0)
                    self.assertEqual(saved_run['usage']['token_provenance'], 'COMPLETE')
                    self.assertEqual(saved_run['usage']['cost_provenance'], 'COMPLETE')
                    page.reload(wait_until='domcontentloaded')
                    navigate_to_tab(page, "AI Settings")
                    history=page.get_by_role('region',name='AI evaluation history',exact=True)
                    expect(history).to_contain_text('Cloud revised')
                    expect(history).to_contain_text('Infrastructure engineer')
                    expect(history).to_contain_text('Per-run completed evaluation attempts: 1')
                    expect(history).to_contain_text('Fallback attempts: 0')
                    expect(history).to_contain_text('Prompt tokens: 0 · Completion tokens: 0 · Estimated cost: $0.00')
                    aggregate = page.get_by_role('region', name='Profile AI evaluation usage', exact=True)
                    expect(aggregate).to_contain_text('Completed evaluation runs: 1 of the latest 100')
                    expect(aggregate.get_by_label('Profile AI usage totals', exact=True)).to_contain_text(
                        'Attempts: 1 · Sent attempts: 1 · Fallback attempts: 0 · Prompt tokens: 0 · Completion tokens: 0')
                    expect(aggregate.get_by_label('Profile AI usage totals', exact=True)).to_contain_text(
                        'Estimated cost: $0.00')
                    budget_gates = aggregate.get_by_role(
                        'region', name='Configured AI budget warning gates', exact=True)
                    expect(budget_gates).to_contain_text(
                        'Enforcement scope: Process-local only')
                    expect(budget_gates).to_contain_text(
                        'job_scoring: ceiling $4.00 · warning gate (60%) $2.40')
                    expect(budget_gates).to_contain_text(
                        'openai-compatible: ceiling $8.00 · warning gate (60%) $4.80')
                    expect(budget_gates).to_contain_text('not a shared cross-worker ledger')
                    expect(budget_gates).to_contain_text(
                        "other profiles' spend, or live worker spend totals")
                    expect(history).not_to_contain_text('Changed after admission')
                    history.get_by_text('Why this candidate was selected',exact=True).click()
                    expect(history).to_contain_text('ai_intensity: 5')
                    self.run_worker(operation)
                    self.assertEqual(len(self.calls),1)
                    consent = history.get_by_role('checkbox', name='I reviewed this AI result and approve document preparation')
                    expect(consent).to_be_enabled()
                    consent.check()
                    history.get_by_role('button', name='Confirm review and open job', exact=True).click()
                    expect(page.get_by_role('status').filter(has_text='Review saved. Confirm document preparation on the job page')).to_be_visible()
                    navigate_to_tab(page, "AI Settings")
                    expect(history.get_by_role('button', name='Prepare reviewed documents', exact=True)).to_be_enabled()
                    with self.store.engine.begin() as connection:
                        connection.execute(update(m.jobs).where(m.jobs.c.id == self.systems).values(
                            description='Changed synthetic posting after evaluation and review.'))
                    page.reload(wait_until='domcontentloaded')
                    navigate_to_tab(page, "AI Settings")
                    expect(history).to_contain_text('Job or profile changed')
                    expect(history.get_by_role('button', name='Prepare reviewed documents', exact=True)).to_have_count(0)
                    expect(history.get_by_role('checkbox')).to_have_count(0)
                    rejected = self.client.post('/applications', json={
                        'profile_id': 'fixture', 'job_id': self.systems, 'ai_evaluation_run_id': operation})
                    self.assertEqual(rejected.status_code, 409, rejected.text)
                    self.assertEqual(rejected.json()['detail'], 'AI_EVALUATION_JOB_CHANGED')
                    with self.store.engine.begin() as connection:
                        connection.execute(update(m.ai_job_evaluations).where(
                            m.ai_job_evaluations.c.run_id == operation).values(job_fingerprint=None))
                    page.reload(wait_until='domcontentloaded')
                    navigate_to_tab(page, "AI Settings")
                    expect(history).to_contain_text('Input freshness cannot be verified')
                    expect(history.get_by_role('button', name='Prepare reviewed documents', exact=True)).to_have_count(0)
                    page.locator('#active-profile').select_option('other')
                    expect(history).to_contain_text('No saved AI evaluations for this profile')
                    expect(history).not_to_contain_text('Per-run completed evaluation attempts: 1')
                    expect(aggregate).to_contain_text('Completed evaluation runs: 0 of the latest 100')
                    expect(aggregate.get_by_label('Profile AI usage totals', exact=True)).to_contain_text(
                        'Attempts: 0 · Sent attempts: 0 · Fallback attempts: 0')
                    expect(aggregate).not_to_contain_text('Providers in this sample:')
                    expect(budget_gates).to_contain_text(
                        'job_scoring: ceiling $4.00 · warning gate (60%) $2.40')
                    expect(budget_gates).to_contain_text(
                        'openai-compatible: ceiling $8.00 · warning gate (60%) $4.80')
                    expect(budget_gates).to_contain_text('Enforcement scope: Process-local only')
                    expect(budget_gates).to_contain_text('not a shared cross-worker ledger')
                    expect(budget_gates).to_contain_text(
                        "other profiles' spend, or live worker spend totals")
                    self.assertEqual(len(self.calls), 1)
                    page.locator('#active-profile').select_option('fixture')
                    panel.get_by_label('AI candidate search',exact=True).select_option('')
                    panel.get_by_role('button',name='Preview AI work plan',exact=True).click()
                    expect(panel.get_by_role('region',name='Planned AI candidates')).to_contain_text('current approved skill evidence')
                    evaluate.click()
                    expect(panel.get_by_role('region',name='Durable AI evaluations')).to_contain_text('QUEUED')
                    with self.store.engine.connect() as connection:
                        grounded_operation = connection.execute(select(m.operations.c.id).where(
                            m.operations.c.kind == 'AI_EVALUATE_QUEUED',
                            m.operations.c.id != operation)).scalar_one()
                    self.assertEqual(self.run_worker(grounded_operation)['status'], 'COMPLETED')
                    page.reload(wait_until='domcontentloaded')
                    navigate_to_tab(page, "AI Settings")
                    grounded_history = history.get_by_role('region',name='AI evaluation results',exact=True).filter(
                        has=page.get_by_role('heading',name='Infrastructure engineer · Synthetic Company',exact=True)
                    ).filter(has_text='Saved search: Cloud revised')
                    expect(grounded_history).to_contain_text('Input freshness cannot be verified')
                    grounded_history.get_by_text('Why this candidate was selected',exact=True).click()
                    expect(grounded_history).to_contain_text('Approved skill evidence baseline: 100')
                    # Historical results use a stored baseline and explicitly mark
                    # freshness unknown; the live candidate preview above separately
                    # asserts skill coverage and the "not qualification" disclaimer.
                    expect(grounded_history).to_contain_text('ai_intensity: 5')
                    expect(grounded_history).to_contain_text('No verified posting quotes were recorded')
                    self.assertEqual(len(self.calls), 2)
                    self.assertEqual(external,[])
                finally:
                    browser.close()
        finally:
            try:
                server.should_exit=True;thread.join(timeout=10);sock.close()
                self.assertFalse(thread.is_alive(),'Synthetic API must stop')
            finally:
                telemetry_engine.stop()
                budget_environment.stop()
