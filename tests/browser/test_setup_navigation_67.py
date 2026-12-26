"""Item 67: ordinary navigation must not inherit a setup or source detail jump."""
from pathlib import Path
import threading
import time

from playwright.sync_api import expect, sync_playwright
import pytest
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


@pytest.fixture
def setup_origin(tmp_path):
    if not (Path(__file__).resolve().parents[2] / "apps/web/dist/index.html").is_file():
        pytest.skip("Build apps/web before browser acceptance")
    store = Store(f"sqlite:///{(tmp_path / 'fixture.db').as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(dict(PROFILE))
    sock = bound_browser_socket()
    origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
    app = create_app(store, origin, tmp_path, "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline
            time.sleep(0.02)
        yield origin
    finally:
        server.should_exit = True
        thread.join(5)
        sock.close()
        store.engine.dispose()
        assert not thread.is_alive()


def _navigate(page, name):
    if page.viewport_size["width"] <= 780:
        page.locator("nav.mobile-bottom-nav button[aria-expanded]").click()
        # Companies and Sources share a surface but have different destinations.
        page.get_by_role("dialog", name="More pages").get_by_text(name, exact=True).click()
    else:
        page.get_by_role("navigation", name="Main navigation").get_by_role("button", name=name).click()
    expect(page.locator("#main-content")).to_be_focused()


def _check_routes(page, origin):
    page.goto(origin, wait_until="domcontentloaded")
    expect(page.locator("#active-profile")).to_have_value("fixture")
    wizard = page.get_by_role("region", name="First-run setup")
    steps = wizard.get_by_role("listitem")
    # Check the fresh summary before deferring it. Jobs and Dashboard have
    # their own layouts, so checking only the initial page misses this state.
    for route in ("Applications", "Settings", "Review Queue", "Documents", "Sources"):
        _navigate(page, route)
        expect(steps).to_have_count(0)
        expect(wizard.get_by_role("button", name="Continue setup", exact=True)).to_be_visible()
        expect(wizard.get_by_role("button", name="Set up later", exact=True)).to_be_visible()
        assert wizard.evaluate("""strip => {
            const bounds = strip.getBoundingClientRect();
            const summary = strip.querySelector('.setup-summary');
            return document.documentElement.scrollWidth <= innerWidth &&
                [...summary.querySelectorAll('.setup-summary-copy, .setup-progress, button')].every(el => {
                    const rect = el.getBoundingClientRect();
                    return rect.left >= bounds.left && rect.right <= bounds.right &&
                        el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight;
                });
        }"""), (route, page.viewport_size)

    _navigate(page, "Jobs")
    wizard.get_by_role("button", name="Set up later").click()

    _navigate(page, "Sources")
    overview = page.get_by_role("heading", name="Sources overview", exact=True)
    expect(overview).to_be_in_viewport(ratio=1)
    add = page.get_by_role("button", name="Add source", exact=True)
    expect(add).to_be_in_viewport(ratio=1)
    add.click()
    provider = page.get_by_label("Source provider", exact=True)
    expect(provider).to_be_focused()
    expect(provider).to_be_in_viewport()
    _navigate(page, "Sources")
    expect(overview).to_be_in_viewport(ratio=1)
    _navigate(page, "Companies")
    expect(page.locator("#companies")).to_be_in_viewport()

    _navigate(page, "Dashboard")
    resume = page.get_by_role("button", name="Resume first-run setup")
    resume.press("Enter")
    expect(steps).to_have_count(10)
    expect(wizard).to_contain_text("External submission stays off")
    wizard.get_by_role("button", name="Keep manual review only").click()
    for route, title in [
        ("Applications", "Applications"),
        ("Settings", "Workspace & AI settings"),
        ("Review Queue", "Applications needing review"),
    ]:
        _navigate(page, route)
        expect(page.get_by_role("heading", name=title, exact=True)).to_be_in_viewport(ratio=1)
        expect(steps).to_have_count(0)
        expect(wizard.get_by_role("button", name="Continue setup")).to_be_visible()
        expect(page.locator(".persistent-safety")).to_contain_text("External submission OFF")

    wizard.get_by_role("button", name="Continue setup").click()
    expect(steps).to_have_count(10)
    _navigate(page, "Settings")
    expect(steps).to_have_count(0)
    _navigate(page, "Review Queue")
    expect(steps).to_have_count(10)
    wizard.get_by_role("button", name="Choose sources").click()
    expect(page.locator('[data-first-run-anchor="enable-sources"]')).to_be_in_viewport()
    expect(steps).to_have_count(10)
    _navigate(page, "Sources")
    expect(overview).to_be_in_viewport(ratio=1)
    expect(steps).to_have_count(0)

    wizard.get_by_role("button", name="Set up later").click()
    _navigate(page, "Dashboard")
    resume.click()
    _navigate(page, "Review Queue")
    expect(steps).to_have_count(0)
    wizard.get_by_role("button", name="Set up later").click()
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#active-profile")).to_have_value("fixture")
    resume.click()
    expect(steps.filter(has_text="Choose automation level")).to_contain_text("Complete")


def test_sources_entry_and_route_scoped_setup(setup_origin):
    unexpected = []

    def read_only(route):
        request = route.request
        if request.url.startswith(setup_origin + "/") and request.method in {"GET", "HEAD", "OPTIONS"}:
            route.continue_()
        else:
            unexpected.append((request.method, request.url))
            route.abort()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            for width, height in [(320, 800), (390, 844), (1440, 900)]:
                context = browser.new_context(
                    viewport={"width": width, "height": height}, service_workers="block",
                    reduced_motion="reduce", locale="en-US",
                )
                context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")
                context.route("**/*", read_only)
                page = context.new_page()
                page.on("pageerror", lambda error: unexpected.append(str(error)))
                _check_routes(page, setup_origin)
                context.close()
                assert not unexpected
        finally:
            browser.close()
