"""Navigation helpers used by the connected browser acceptance journey."""
from unittest.mock import Mock, call

from cli.ui_navigation import navigate_to_tab


def _page_for_workspace_tab(*, visible):
    page = Mock()
    main_navigation = Mock()
    main_button = Mock()
    main_button.count.return_value = 0
    main_navigation.get_by_role.return_value = main_button
    workspace_navigation = Mock()
    workspace_button = Mock()
    workspace_navigation.get_by_role.return_value = workspace_button
    disclosure = Mock()
    page.get_by_role.side_effect = [main_navigation, workspace_navigation]
    details = Mock()
    details.evaluate.return_value = visible
    details.locator.return_value = disclosure
    page.locator.return_value = details
    return page, main_navigation, workspace_navigation, workspace_button, disclosure, details


def test_navigate_to_primary_tab_matches_button_with_visible_count():
    page = Mock()
    main_navigation = Mock()
    primary_button = Mock()
    primary_button.count.return_value = 1
    main_navigation.get_by_role.return_value = primary_button
    page.get_by_role.return_value = main_navigation

    navigate_to_tab(page, "Jobs")

    page.get_by_role.assert_called_once_with("navigation", name="Main navigation")
    main_navigation.get_by_role.assert_called_once_with("button", name="Jobs", exact=False)
    primary_button.click.assert_called_once_with()
    page.locator.assert_not_called()


def test_navigate_to_tab_opens_collapsed_workspace_tools_before_clicking_profile():
    page, main_navigation, workspace_navigation, workspace_button, disclosure, details = (
        _page_for_workspace_tab(visible=False))

    navigate_to_tab(page, "Profile")

    main_navigation.get_by_role.assert_called_once_with("button", name="Profile", exact=False)
    main_navigation.get_by_role.return_value.count.assert_called_once_with()
    page.locator.assert_called_once_with("details.workspace-tools")
    details.evaluate.assert_called_once_with("element => element.open")
    details.locator.assert_called_once_with("summary")
    disclosure.click.assert_called_once_with()
    workspace_navigation.get_by_role.assert_called_once_with("button", name="Profile", exact=True)
    workspace_button.click.assert_called_once_with()


def test_navigate_to_tab_does_not_toggle_open_workspace_tools_closed():
    page, _, workspace_navigation, workspace_button, disclosure, details = (
        _page_for_workspace_tab(visible=True))

    navigate_to_tab(page, "Profile")

    assert page.get_by_role.call_args_list == [
        call("navigation", name="Main navigation"),
        call("navigation", name="Workspace tools"),
    ]
    details.evaluate.assert_called_once_with("element => element.open")
    details.locator.assert_not_called()
    disclosure.click.assert_not_called()
    workspace_navigation.get_by_role.assert_called_once_with("button", name="Profile", exact=True)
    workspace_button.click.assert_called_once_with()


def test_navigate_to_tab_uses_mobile_more_menu_for_workspace_profile():
    page = Mock()
    page.viewport_size = {"width": 390, "height": 844}
    main_navigation = Mock()
    main_button = Mock()
    main_button.count.return_value = 0
    main_navigation.get_by_role.return_value = main_button
    mobile_dialog = Mock()
    mobile_profile = Mock()
    mobile_dialog.locator.return_value = mobile_profile
    page.get_by_role.side_effect = [main_navigation, mobile_dialog]
    mobile_more = Mock()
    mobile_more.count.return_value = 1
    mobile_more.get_attribute.return_value = "false"
    page.locator.return_value = mobile_more

    navigate_to_tab(page, "Profile")

    page.locator.assert_called_once_with("nav.mobile-bottom-nav button[aria-expanded]")
    page.get_by_role.assert_has_calls([
        call("navigation", name="Main navigation"),
        call("dialog", name="More pages"),
    ])
    mobile_dialog.locator.assert_called_once_with(
        'button.more-sheet-item[data-navigation-destination="Profile"]')
    mobile_more.click.assert_called_once_with()
    mobile_profile.click.assert_called_once_with()


def test_navigate_to_tab_uses_open_mobile_more_menu_without_toggling_it():
    page = Mock()
    page.viewport_size = {"width": 390, "height": 844}
    main_navigation = Mock()
    main_button = Mock()
    main_button.count.return_value = 0
    main_navigation.get_by_role.return_value = main_button
    mobile_dialog = Mock()
    mobile_profile = Mock()
    mobile_dialog.locator.return_value = mobile_profile
    page.get_by_role.side_effect = [main_navigation, mobile_dialog]
    mobile_more = Mock()
    mobile_more.count.return_value = 1
    mobile_more.get_attribute.return_value = "true"
    page.locator.return_value = mobile_more

    navigate_to_tab(page, "Profile")

    mobile_more.get_attribute.assert_called_once_with("aria-expanded")
    mobile_more.click.assert_not_called()
    mobile_dialog.locator.assert_called_once_with(
        'button.more-sheet-item[data-navigation-destination="Profile"]')
    mobile_profile.click.assert_called_once_with()


def test_navigate_to_tab_falls_back_when_mobile_more_menu_is_missing():
    page, _, workspace_navigation, workspace_button, _, details = (
        _page_for_workspace_tab(visible=True))
    page.viewport_size = {"width": 390, "height": 844}
    missing_mobile_more = Mock()
    missing_mobile_more.count.return_value = 0
    page.locator.side_effect = [missing_mobile_more, details]

    navigate_to_tab(page, "Profile")

    missing_mobile_more.click.assert_not_called()
    workspace_navigation.get_by_role.assert_called_once_with("button", name="Profile", exact=True)
    workspace_button.click.assert_called_once_with()
    details.locator.assert_not_called()


def test_navigate_to_tab_scopes_profile_destination_to_mobile_more_dialog():
    page = Mock()
    page.viewport_size = {"width": 390, "height": 844}
    main_navigation = Mock()
    main_button = Mock()
    main_button.count.return_value = 0
    main_navigation.get_by_role.return_value = main_button
    mobile_dialog = Mock()
    mobile_profile = Mock()
    mobile_dialog.locator.return_value = mobile_profile
    page.get_by_role.side_effect = [main_navigation, mobile_dialog]
    mobile_more = Mock()
    mobile_more.count.return_value = 1
    mobile_more.get_attribute.return_value = "true"
    page.locator.return_value = mobile_more

    navigate_to_tab(page, "Profile")

    page.locator.assert_called_once_with("nav.mobile-bottom-nav button[aria-expanded]")
    mobile_dialog.locator.assert_called_once_with(
        'button.more-sheet-item[data-navigation-destination="Profile"]')
    mobile_profile.click.assert_called_once_with()


def test_navigate_to_tab_resolves_ai_settings_alias_through_main_destination():
    page = Mock()
    main_navigation = Mock()
    named_button = Mock()
    named_button.count.return_value = 0
    alias_button = Mock()
    alias_button.count.return_value = 1
    main_navigation.get_by_role.return_value = named_button
    main_navigation.locator.return_value = alias_button
    page.get_by_role.return_value = main_navigation

    navigate_to_tab(page, "AI Settings")

    page.get_by_role.assert_called_once_with("navigation", name="Main navigation")
    main_navigation.get_by_role.assert_called_once_with(
        "button", name="AI Settings", exact=False)
    main_navigation.locator.assert_called_once_with(
        'button[data-navigation-destination="AI Settings"]')
    alias_button.click.assert_called_once_with()
    page.locator.assert_not_called()


def test_navigate_to_tab_keeps_workspace_path_without_alias_locator_fallback():
    page, main_navigation, workspace_navigation, workspace_button, disclosure, details = (
        _page_for_workspace_tab(visible=False))

    navigate_to_tab(page, "Profile")

    main_navigation.locator.assert_not_called()
    page.locator.assert_called_once_with("details.workspace-tools")
    workspace_navigation.get_by_role.assert_called_once_with(
        "button", name="Profile", exact=True)
    workspace_button.click.assert_called_once_with()


def test_navigate_to_tab_resolves_settings_alias_to_mobile_more_destination():
    page = Mock()
    page.viewport_size = {"width": 390, "height": 844}
    main_navigation = Mock()
    named_button = Mock()
    named_button.count.return_value = 0
    alias_button = Mock()
    alias_button.count.return_value = 0
    main_navigation.get_by_role.return_value = named_button
    main_navigation.locator.return_value = alias_button
    mobile_dialog = Mock()
    mobile_settings = Mock()
    mobile_dialog.locator.return_value = mobile_settings
    page.get_by_role.side_effect = [main_navigation, mobile_dialog]
    mobile_more = Mock()
    mobile_more.count.return_value = 1
    mobile_more.get_attribute.return_value = "true"
    page.locator.return_value = mobile_more

    navigate_to_tab(page, "Settings")

    main_navigation.locator.assert_called_once_with(
        'button[data-navigation-destination="AI Settings"]')
    page.locator.assert_called_once_with("nav.mobile-bottom-nav button[aria-expanded]")
    mobile_dialog.locator.assert_called_once_with(
        'button.more-sheet-item[data-navigation-destination="AI Settings"]')
    mobile_settings.click.assert_called_once_with()
