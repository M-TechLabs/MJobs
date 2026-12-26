"""Persistent BrowserProfile lifecycle for the optional local MCP runtime."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from services.applications import browser_profiles
from services.applications.application_adapter import ConfiguredPrivateBrowserProfile
from services.applications.browser_mcp_contract import (
    BrowserMcpPolicy, proposal_payload,
)
from services.applications.browser_mcp_runtime import (
    FIXTURE_ORIGIN, FixtureBrowserMcpRuntime, PlaywrightFixtureSession,
)


class FakeBrowserSession:
    def __init__(self):
        self.closed = False

    def page_path(self):
        return "/application/contact"

    def validate_target(self, target):
        if target == "fixture://mjobs/application/contact":
            return "/application/contact"
        raise ValueError("BROWSER_MCP_TARGET_NOT_ALLOWED")

    def page_summary(self):
        return {
            "kind": "page_summary",
            "page_path": "/application/contact",
            "fixture_url": "fixture://mjobs/application/contact",
            "title": "MJobs local application fixture",
            "form_count": 1,
            "field_count": 1,
        }

    def form_structure(self):
        return {
            "kind": "form_structure",
            "page_path": "/application/contact",
            "fixture_url": "fixture://mjobs/application/contact",
            "status": "PASS",
            "reason": None,
            "fields": [],
        }

    def field_exists(self, field_name):
        return field_name == "email"

    def navigate(self, path):
        pass

    def fill(self, field_name, value):
        pass

    def close(self):
        self.closed = True


class FakeOwnedSession:
    def __init__(self, events, *, end_result=True):
        self.events = events
        self.end_result = end_result
        self.end_calls = []
        self.abandon_calls = []

    def end(self):
        self.events.append("end")
        self.end_calls.append("end")
        return self.end_result

    def abandon(self):
        self.events.append("abandon")
        self.abandon_calls.append("abandon")


class FakePage:
    def __init__(self):
        self.url = "about:blank"
        self.default_timeout = None
        self.navigation_timeout = None

    def set_default_timeout(self, value):
        self.default_timeout = value

    def set_default_navigation_timeout(self, value):
        self.navigation_timeout = value

    def goto(self, url, **kwargs):
        self.url = url


class FakeContext:
    def __init__(self, events, *, close_error=None):
        self.events = events
        self.pages = [FakePage()]
        self.routes = []
        self.close_error = close_error

    def route(self, pattern, handler):
        self.routes.append(pattern)

    def new_page(self):
        page = FakePage()
        self.pages.append(page)
        return page

    def close(self):
        self.events.append("context.close")
        if self.close_error is not None:
            raise self.close_error


class FakeChromium:
    def __init__(self, events, context):
        self.events = events
        self.context = context
        self.launch_calls = []
        self.launch_error = None

    def launch_persistent_context(self, user_data_dir, **kwargs):
        self.events.append("launch")
        self.launch_calls.append((user_data_dir, kwargs))
        if self.launch_error is not None:
            raise self.launch_error
        return self.context


class FakePlaywright:
    def __init__(self, chromium, events):
        self.chromium = chromium
        self.events = events

    def start(self):
        return self

    def stop(self):
        self.events.append("stop")


def _policy():
    return BrowserMcpPolicy(enabled=True)


def test_runtime_accepts_configured_private_profile_without_identity_leak():
    profile = ConfiguredPrivateBrowserProfile("op-private-marker", "app-private-marker")
    session = FakeBrowserSession()
    runtime = FixtureBrowserMcpRuntime(
        session=session, policy=_policy(),
        capabilities=frozenset({"read_page_summary"}),
        browser_profile=profile,
    )
    try:
        proposal = runtime.propose("mjobs.read", {"resource": "page_summary"})
        assert proposal.profile_scope == "CONFIGURED_PRIVATE_PROFILE"
        payload = proposal_payload(proposal)
        assert payload["profile_scope"] == "CONFIGURED_PRIVATE_PROFILE"
        serialized = json.dumps(payload)
        assert "op-private-marker" not in serialized
        assert "app-private-marker" not in serialized
    finally:
        runtime.close()
    assert session.closed is True


def test_runtime_configured_private_factory_requires_matching_application_root(tmp_path):
    application_id = "app-private-402"
    root = tmp_path / application_id
    root.mkdir()
    created = []

    def factory(*, application_root):
        created.append(application_root)
        return FakeBrowserSession()

    profile = ConfiguredPrivateBrowserProfile("op-private-402", application_id)
    capabilities = frozenset({"read_page_summary"})
    runtime = FixtureBrowserMcpRuntime(
        session_factory=factory, policy=_policy(),
        capabilities=capabilities, browser_profile=profile,
        application_root=root,
    )
    assert created == [root]
    runtime.close()

    with pytest.raises(ValueError, match="^BROWSER_MCP_PROFILE_BINDING_INVALID$"):
        FixtureBrowserMcpRuntime(
            session_factory=factory, policy=_policy(),
            capabilities=capabilities, browser_profile=profile,
        )
    other = tmp_path / "other-application"
    other.mkdir()
    with pytest.raises(ValueError, match="^BROWSER_MCP_PROFILE_BINDING_INVALID$"):
        FixtureBrowserMcpRuntime(
            session_factory=factory, policy=_policy(),
            capabilities=capabilities, browser_profile=profile,
            application_root=other,
        )
    with pytest.raises(ValueError, match="^BROWSER_MCP_PROFILE_BINDING_INVALID$"):
        FixtureBrowserMcpRuntime(
            session_factory=factory, policy=_policy(),
            capabilities=capabilities, browser_profile=profile,
            application_root=Path(application_id),
        )
    assert created == [root]


def test_runtime_maps_factory_failure_to_static_code_without_path_leak(tmp_path):
    application_id = "app-factory-failure"
    root = tmp_path / application_id
    root.mkdir()
    profile = ConfiguredPrivateBrowserProfile("op-factory", application_id)
    capabilities = frozenset({"read_page_summary"})

    def profile_unavailable(*, application_root):
        raise ValueError("BROWSER_MCP_PROFILE_UNAVAILABLE")

    with pytest.raises(ValueError, match="^BROWSER_MCP_PROFILE_UNAVAILABLE$"):
        FixtureBrowserMcpRuntime(
            session_factory=profile_unavailable, policy=_policy(),
            capabilities=capabilities, browser_profile=profile,
            application_root=root,
        )

    def leaking(*, application_root):
        raise RuntimeError(f"synthetic failure at {root}")

    with pytest.raises(ValueError) as error:
        FixtureBrowserMcpRuntime(
            session_factory=leaking, policy=_policy(),
            capabilities=capabilities, browser_profile=profile,
            application_root=root,
        )
    assert str(error.value) == "BROWSER_MCP_RUNTIME_UNAVAILABLE"
    assert str(root) not in str(error.value)


def test_persistent_session_uses_owned_profile_and_records_metadata_after_end(tmp_path):
    application_id = "app-persistent-402"
    root = tmp_path / application_id
    root.mkdir()
    profile_path = root / "browser-profile" / "review"
    events = []
    owned = FakeOwnedSession(events)
    context = FakeContext(events)
    chromium = FakeChromium(events, context)
    driver = FakePlaywright(chromium, events)
    calls = {}
    recorded = []

    def fake_profile_path(application_root, *, initialize=False):
        events.append("profile_path")
        calls["root"] = application_root
        calls["initialize"] = initialize
        return profile_path

    def fake_begin(profile):
        events.append("begin")
        calls["profile"] = profile
        return owned

    def fake_record(application_root, profile, *, provider, site):
        events.append("metadata")
        recorded.append((application_root, profile, provider, site))
        return True

    with patch.object(browser_profiles, "browser_profile_path", fake_profile_path), \
            patch.object(browser_profiles, "begin_owned_browser_session", fake_begin), \
            patch("playwright.sync_api.sync_playwright", return_value=driver), \
            patch("services.applications.browser_profile_metadata.record_browser_profile_use",
                  fake_record):
        session = PlaywrightFixtureSession(application_root=root, timeout_ms=5000)
        assert calls == {
            "root": root, "initialize": True, "profile": profile_path,
        }
        assert chromium.launch_calls == [(
            str(profile_path),
            {
                "headless": True, "args": browser_profiles.HEADLESS_PROFILE_ARGS,
                "service_workers": "block", "timeout": 5000,
            },
        )]
        assert context.routes == ["**/*"]
        assert events[:3] == ["profile_path", "begin", "launch"]
        session.close()
        session.close()
    assert owned.end_calls == ["end"]
    assert owned.abandon_calls == []
    assert recorded == [(root, profile_path, "browser-mcp", FIXTURE_ORIGIN)]
    assert events == [
        "profile_path", "begin", "launch",
        "context.close", "end", "metadata", "stop",
    ]


def test_persistent_session_launch_failure_abandons_without_path_leak(tmp_path):
    application_id = "app-launch-failure"
    root = tmp_path / application_id
    root.mkdir()
    profile_path = root / "browser-profile" / "review"
    events = []
    owned = FakeOwnedSession(events)
    context = FakeContext(events)
    chromium = FakeChromium(events, context)
    chromium.launch_error = RuntimeError(f"synthetic launch failure for {root}")
    driver = FakePlaywright(chromium, events)
    recorded = []

    def fake_record(*args, **kwargs):
        recorded.append((args, kwargs))
        return True

    with patch.object(browser_profiles, "browser_profile_path",
                      lambda *args, **kwargs: profile_path), \
            patch.object(browser_profiles, "begin_owned_browser_session",
                         lambda profile: owned), \
            patch("playwright.sync_api.sync_playwright", return_value=driver), \
            patch("services.applications.browser_profile_metadata.record_browser_profile_use",
                  fake_record):
        with pytest.raises(ValueError) as error:
            PlaywrightFixtureSession(application_root=root, timeout_ms=5000)
    assert str(error.value) == "BROWSER_MCP_RUNTIME_UNAVAILABLE"
    assert str(root) not in str(error.value)
    assert owned.abandon_calls == ["abandon"]
    assert owned.end_calls == []
    assert recorded == []
    assert events == ["launch", "abandon", "stop"]


def test_persistent_session_profile_refusal_fails_closed_before_launch(tmp_path):
    application_id = "app-profile-refusal"
    root = tmp_path / application_id
    root.mkdir()
    with patch.object(browser_profiles, "browser_profile_path",
                      side_effect=browser_profiles.BrowserProfileUnsafe()), \
            patch("playwright.sync_api.sync_playwright") as playwright:
        with pytest.raises(ValueError, match="^BROWSER_MCP_PROFILE_UNAVAILABLE$"):
            PlaywrightFixtureSession(application_root=root, timeout_ms=5000)
    playwright.assert_not_called()

    profile_path = root / "browser-profile" / "review"
    with patch.object(browser_profiles, "browser_profile_path",
                      lambda *args, **kwargs: profile_path), \
            patch.object(browser_profiles, "begin_owned_browser_session",
                         side_effect=browser_profiles.BrowserProfileUnsafe()), \
            patch("playwright.sync_api.sync_playwright") as playwright:
        with pytest.raises(ValueError, match="^BROWSER_MCP_PROFILE_UNAVAILABLE$"):
            PlaywrightFixtureSession(application_root=root, timeout_ms=5000)
    playwright.assert_not_called()


@pytest.mark.parametrize("failure", ["close", "end_false"])
def test_persistent_session_unconfirmed_exit_abandons_and_skips_metadata(
        tmp_path, failure):
    application_id = f"app-unconfirmed-{failure}"
    root = tmp_path / application_id
    root.mkdir()
    profile_path = root / "browser-profile" / "review"
    events = []
    owned = FakeOwnedSession(events, end_result=failure != "end_false")
    close_error = RuntimeError(f"close failed at {root}") if failure == "close" else None
    context = FakeContext(events, close_error=close_error)
    chromium = FakeChromium(events, context)
    driver = FakePlaywright(chromium, events)
    recorded = []

    def fake_record(*args, **kwargs):
        recorded.append((args, kwargs))
        return True

    with patch.object(browser_profiles, "browser_profile_path",
                      lambda *args, **kwargs: profile_path), \
            patch.object(browser_profiles, "begin_owned_browser_session",
                         lambda profile: owned), \
            patch("playwright.sync_api.sync_playwright", return_value=driver), \
            patch("services.applications.browser_profile_metadata.record_browser_profile_use",
                  fake_record):
        session = PlaywrightFixtureSession(application_root=root, timeout_ms=5000)
        session.close()
    assert recorded == []
    if failure == "close":
        assert owned.abandon_calls == ["abandon"]
        assert owned.end_calls == []
    else:
        assert owned.end_calls == ["end"]
        assert owned.abandon_calls == []
    assert events[-1] == "stop"


def test_persistent_session_rejects_relative_application_root():
    with pytest.raises(ValueError, match="^BROWSER_MCP_PROFILE_BINDING_INVALID$"):
        PlaywrightFixtureSession(application_root=Path("relative-application"))
