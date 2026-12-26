"""Navigation helpers for browser journeys using the MJobs web UI."""

SETTINGS_DESTINATION_ALIASES = {
    "Settings": "AI Settings",
    "AI Settings": "AI Settings",
}


def navigate_to_tab(page, name):
    """Use primary navigation when available, otherwise open Workspace tools."""
    destination = SETTINGS_DESTINATION_ALIASES.get(name)
    main_nav = page.get_by_role("navigation", name="Main navigation")
    main_button = main_nav.get_by_role("button", name=name, exact=False)
    if destination is not None and not main_button.count():
        # Settings is the rendered destination for the preserved AI Settings route alias.
        main_button = main_nav.locator(
            f'button[data-navigation-destination="{destination}"]')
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
                f'button.more-sheet-item[data-navigation-destination="{destination or name}"]').click()
            return

    workspace_tools = page.locator("details.workspace-tools")
    if not workspace_tools.evaluate("element => element.open"):
        workspace_tools.locator("summary").click()
    page.get_by_role("navigation", name="Workspace tools").get_by_role(
        "button", name=name, exact=True).click()
