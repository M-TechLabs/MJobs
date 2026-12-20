"""Navigation helpers for browser journeys using the MJobs web UI."""


def navigate_to_tab(page, name):
    """Use primary navigation when available, otherwise open Workspace tools."""
    main_button = page.get_by_role("navigation", name="Main navigation").get_by_role(
        "button", name=name, exact=False)
    if main_button.count():
        main_button.click()
        return

    viewport = page.viewport_size
    if isinstance(viewport, dict) and viewport.get("width", 0) <= 780:
        mobile_more = page.locator("nav.mobile-bottom-nav button[aria-expanded]")
        if mobile_more.count():
            if mobile_more.get_attribute("aria-expanded") != "true":
                mobile_more.click()
            page.get_by_role("dialog", name="More pages").locator(
                f'button.more-sheet-item[data-navigation-destination="{name}"]').click()
            return

    workspace_tools = page.locator("details.workspace-tools")
    if not workspace_tools.evaluate("element => element.open"):
        workspace_tools.locator("summary").click()
    page.get_by_role("navigation", name="Workspace tools").get_by_role(
        "button", name=name, exact=True).click()
