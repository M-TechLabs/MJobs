"""Real renderer bounds run in Integration, which installs pinned Chromium."""
from services.discovery.sources import browser_runtime as runtime
from services.discovery.sources.browser_bounds import BrowserBudget
from tests.unit.test_browser_driver_bounds_004 import Check


def test_renderer_output_is_refused_before_values_cross_protocol():
    # Do not skip missing Chromium here: Integration installs it, so a missing
    # executable is a broken fixture contract rather than optional coverage.
    with runtime.bounded_playwright(BrowserBudget(Check(), 5)) as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content('<main>' + 'é' * 1000 + '</main>')
        assert page.evaluate(runtime.CONTENT_SCRIPT, 1000) is None
        assert 'é' * 1000 in page.evaluate(runtime.CONTENT_SCRIPT, 4000)
        page.set_content('<script type="application/ld+json">' + 'x' * 2000 + '</script>')
        assert page.evaluate(runtime.SCRIPTS_SCRIPT, 1000) is None
        assert page.evaluate(runtime.SCRIPTS_SCRIPT, 3000) == ['x' * 2000]
        page.set_content('<script type="application/ld+json">{}</script>' * 65)
        assert page.evaluate(runtime.SCRIPTS_SCRIPT, 3000) is None
        browser.close()
