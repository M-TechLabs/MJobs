"""Mounted usage readback from a synthetic queued evaluation and durable receipt."""
import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from services.ai import telemetry
from services.ai.providers import OpenAICompatibleProvider
from services.ai.tasks import AITaskRouter
from tests.integration import test_ai_usage_aggregate_385 as usage_fixture


@pytest.mark.skipif(not (Path(__file__).resolve().parents[2] / 'apps/web/dist/index.html').is_file(),
                    reason='Build apps/web before browser acceptance')
def test_mounted_profile_usage_reads_durable_synthetic_receipt():
    case = usage_fixture.AIUsageAggregateTests(methodName='runTest')
    case.setUp()
    try:
        calls = []
        payload = {'choices': [{'message': {'content': json.dumps({
            'category': 'STRONG', 'rationale': 'Synthetic advisory result.', 'job_evidence': [],
        })}}], 'usage': {'prompt_tokens': 120, 'completion_tokens': 30, 'cost': 0.000123}}
        provider = OpenAICompatibleProvider(client_factory=lambda **kwargs: httpx.Client(
            transport=httpx.MockTransport(lambda request: calls.append(request)
                                          or httpx.Response(200, json=payload)), **kwargs))

        class SyntheticRouter:
            def __init__(self, configuration):
                self.router = AITaskRouter(configuration, provider_factory=lambda _name: provider,
                                           fallback_chains={})

            def generate_structured(self, **kwargs):
                return self.router.generate_structured(**kwargs)

        case.router = SyntheticRouter
        case.h.router = SyntheticRouter
        env = {'MJOBS_AI_TASK_BUDGETS_USD': '{"job_scoring":0.001}',
               'MJOBS_AI_PROVIDER_BUDGETS_USD': '{"openai-compatible":0.001}',
               'MJOBS_AI_BUDGET_WARNING_THRESHOLD': '0.5',
               'MJOBS_AI_SHARED_ADMISSION_REQUIRED': 'false'}
        with patch.dict(os.environ, env), patch.object(telemetry, '_DEFAULT_ENGINE', None):
            case._complete_run('mounted-usage-385-0001')
            assert len(calls) == 1
            sock = bound_browser_socket()
            origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(
                create_app(case.h.store, 'http://127.0.0.1:1', case.h.root,
                           'redis://127.0.0.1:1/0', operation_mode='PERSONAL'), log_level='error'))
            thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        raise AssertionError('Fixture server did not start')
                    time.sleep(0.02)
                external, errors = [], []
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    context = browser.new_context(viewport={'width': 1280, 'height': 900})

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
                    page.locator('#active-profile').select_option('fixture')
                    with page.expect_response(lambda response: urlsplit(response.url).path ==
                                              '/profiles/fixture/ai-cost-plan/usage') as usage_response:
                        navigate_to_tab(page, 'AI Settings')
                    usage = usage_response.value.json()
                    assert usage['actual_billed_cost_usd'] == 0.000123
                    assert usage['actual_billed_cost_provenance'] == 'PROVIDER_REPORTED_USAGE_COST'
                    assert 'Synthetic advisory result' not in json.dumps(usage)
                    region = page.get_by_role('region', name='Profile AI evaluation usage')
                    expect(region).to_contain_text('Prompt tokens: 120')
                    expect(region).to_contain_text('Completion tokens: 30')
                    expect(region).to_contain_text('Estimated cost: $0.0006')
                    expect(region).to_contain_text('job_scoring: ceiling $0.001')
                    page.reload(wait_until='domcontentloaded')
                    navigate_to_tab(page, 'AI Settings')
                    expect(region).to_contain_text('Estimated cost: $0.0006')
                    page.locator('#active-profile').select_option('other')
                    expect(region).to_contain_text('Completed evaluation runs: 0')
                    expect(region).not_to_contain_text('$0.0006')
                    page.set_viewport_size({'width': 390, 'height': 844})
                    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                    context.close()
                    browser.close()
                assert len(calls) == 1
                assert not external
                assert not errors
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
    finally:
        case.doCleanups()
