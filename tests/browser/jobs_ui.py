"""Reveal helpers for Jobs-screen progressive disclosure in browser acceptance tests."""
from playwright.sync_api import expect


def open_job_filters(page):
    """Open the desktop Jobs advanced-filter disclosure through its real button."""
    trigger = page.locator(".jobs-filters-trigger")
    expect(trigger).to_be_visible()
    if trigger.get_attribute("aria-expanded") != "true":
        trigger.click()
    expect(trigger).to_have_attribute("aria-expanded", "true")
    expect(page.locator(".jobs-filters-advanced")).to_be_visible()


def open_job_tools(page):
    """Open the Jobs secondary Search tools and history disclosure."""
    details = page.locator("details.jobs-secondary-tools-disclosure")
    expect(details).to_be_visible()
    if details.get_attribute("open") is None:
        details.locator("summary").first.click()
    expect(details).to_have_attribute("open", "")
    expect(details.locator(".jobs-secondary-tools")).to_be_visible()


def expand_job_setup(page):
    """Expand the Jobs compact first-run setup summary when it is the active form."""
    continue_button = page.get_by_role("button", name="Continue setup", exact=True)
    if continue_button.count() and continue_button.is_visible():
        continue_button.click()
        expect(page.get_by_role("region", name="First-run setup")).to_have_class(
            "setup-strip is-expanded")
