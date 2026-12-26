"""Targeted Saved Searches presentation checks for UI/UX item 67.

Uses an isolated temporary SQLite FIXTURE database seeded with synthetic saved
searches, a loopback-only FastAPI app, built apps/web/dist and headless
Chromium. No persistent server, external request, write, real profile data or
outbound action is used. Desktop 1440 and mobile 390, light and dark themes,
keyboard focus, progressive disclosure, reduced motion and overflow are
covered.
"""
from __future__ import annotations

from pathlib import Path
import re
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
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


def transition_seconds(value: str) -> float:
    value = value.strip()
    if value.endswith("ms"):
        return float(value[:-2]) / 1000
    if value.endswith("s"):
        return float(value[:-1])
    return 0.0


def computed_contrast(page, selector: str) -> dict:
    return page.evaluate(
        r"""(selector) => {
          const parse = value => (value.match(/\d+(?:\.\d+)?/g) || []).slice(0, 3).map(Number);
          const luminance = rgb => {
            const channels = rgb.map(value => {
              const channel = value / 255;
              return channel <= 0.03928 ? channel / 12.92 : Math.pow((channel + 0.055) / 1.055, 2.4);
            });
            return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
          };
          const element = document.querySelector(selector);
          if (!element) return null;
          const color = parse(getComputedStyle(element).color);
          let node = element;
          let background = null;
          while (node) {
            const candidate = getComputedStyle(node).backgroundColor;
            const values = (candidate.match(/\d+(?:\.\d+)?/g) || []).map(Number);
            if (values.length >= 3 && (values.length < 4 || values[3] > 0.99)) {
              background = values.slice(0, 3);
              break;
            }
            node = node.parentElement;
          }
          if (!background) background = [255, 255, 255];
          const first = luminance(color);
          const second = luminance(background);
          return {
            color,
            background,
            ratio: (Math.max(first, second) + 0.05) / (Math.min(first, second) + 0.05),
          };
        }""",
        selector,
    )


def seed_fixture(store: Store) -> None:
    store.save_profile({**PROFILE, "name": "Alex Fixture", "email": "alex@example.test"})
    source_id = configure_source(
        store, "synthetic-saved-search-source", provider="greenhouse",
        enabled=True, poll_interval=1800, jitter_seconds=0,
    )
    save_search_profile(store, {
        "id": "synthetic-remote-platform",
        "profile_id": "fixture",
        "name": "Remote platform roles",
        "enabled": True,
        "include_titles": ["Platform Engineer", "Data Engineer"],
        "optional_skills": ["AZURE", "PYTHON"],
        "remote": "REQUIRED",
        "employment_types": ["FULL_TIME"],
        "remote_residence_state": "OK",
        "states": ["OK", "TX"],
        "cities": ["Durant"],
        "work_arrangements": ["REMOTE"],
        "source_ids": [source_id],
        "scheduler": {"enabled": True, "interval_seconds": 3600},
    })
    save_search_profile(store, {
        "id": "synthetic-data-hybrid",
        "profile_id": "fixture",
        "name": "Data engineering hybrid",
        "enabled": False,
        "include_titles": ["Data Engineer", "Analytics Engineer"],
        "required_keywords": ["SQL"],
        "remote": "ANY",
        "employment_types": ["FULL_TIME", "CONTRACT"],
        "states": ["OK"],
        "cities": ["Tulsa"],
        "work_arrangements": ["HYBRID", "ONSITE"],
        "source_ids": [source_id],
        "scheduler": {
            "enabled": True,
            "interval_seconds": 7200,
            "window": {
                "time_zone": "America/Chicago",
                "start_local": "08:00",
                "end_local": "17:00",
            },
        },
    })
    save_search_profile(store, {
        "id": "synthetic-python-snapshot",
        "profile_id": "fixture",
        "name": "Python remote snapshot",
        "enabled": False,
        "job_filters": {
            "q": "python", "remote_type": "REMOTE", "provider": "", "sort": "score",
        },
        "include_titles": [],
        "remote": "ANY",
        "employment_types": [],
        "source_ids": [],
    })


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class SavedSearchPresentation67BrowserTests(unittest.TestCase):
    def test_list_editor_hierarchy_state_mobile_theme_focus_and_reduced_motion(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-item67-saved-searches-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'saved-search-67.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            seed_fixture(store)
            app = create_app(
                store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="critical", timeout_graceful_shutdown=3,
            ))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            external: list[str] = []
            page_errors: list[str] = []
            writes: list[tuple[str, str]] = []
            try:
                deadline = time.monotonic() + 15
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated Saved Searches API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        def local_only(route):
                            request = route.request
                            parsed = urlsplit(request.url)
                            if parsed.netloc != urlsplit(origin).netloc:
                                external.append(request.url)
                                route.abort()
                                return
                            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                                writes.append((request.method, parsed.path))
                                route.abort()
                                return
                            route.continue_()

                        def context_for(theme, viewport, reduced_motion):
                            context = browser.new_context(
                                viewport=viewport,
                                color_scheme=theme,
                                reduced_motion=reduced_motion,
                                service_workers="block",
                            )
                            context.add_init_script(
                                "localStorage.setItem('mjobs-profile', 'fixture');"
                                f"localStorage.setItem('mjobs-theme', '{theme}');"
                                "localStorage.setItem('mjobs-first-run-wizard-hidden:fixture', '1');"
                            )
                            context.route("**/*", local_only)
                            return context

                        def open_sources(context):
                            page = context.new_page()
                            page.set_default_timeout(10000)
                            page.on("pageerror", lambda error: page_errors.append(str(error)))
                            page.goto(origin, wait_until="domcontentloaded")
                            page.wait_for_selector(".sidebar, .mobile-bottom-nav")
                            page.wait_for_function(
                                "() => document.querySelector('#active-profile')?.value === 'fixture'"
                            )
                            if page.locator(".sidebar").is_visible():
                                page.get_by_role("button", name="Sources", exact=True).click()
                            else:
                                page.locator(".mobile-bottom-nav button[aria-expanded]").click()
                                dialog = page.get_by_role("dialog", name="More pages")
                                dialog.locator("button.more-sheet-item").filter(
                                    has=page.locator("strong", has_text=re.compile(r"^Sources$"))
                                ).click()
                            manager = page.locator(".saved-searches-manager")
                            expect(manager).to_be_visible()
                            page.wait_for_function(
                                "() => document.querySelectorAll('.saved-search-entry').length === 3"
                            )
                            page.wait_for_timeout(150)
                            return page, manager

                        def assert_no_overflow(page, label):
                            widths = page.evaluate(
                                "() => ({inner: innerWidth, doc: document.documentElement.scrollWidth, body: document.body.scrollWidth})"
                            )
                            self.assertLessEqual(widths["doc"], widths["inner"], f"{label}: {widths}")
                            self.assertLessEqual(widths["body"], widths["inner"], f"{label}: {widths}")

                        def assert_controls_within_viewport(manager, viewport_width):
                            buttons = manager.locator(
                                ".saved-search-action-new, .saved-search-action-collect, "
                                ".saved-search-action-toggle, .saved-search-action-edit, "
                                ".saved-search-action-schedule, .saved-search-action-delete"
                            )
                            count = buttons.count()
                            self.assertGreater(count, 0)
                            for index in range(count):
                                box = buttons.nth(index).bounding_box()
                                self.assertIsNotNone(box, f"button {index} missing box")
                                self.assertGreater(box["height"], 0, f"button {index}: {box}")
                                self.assertGreaterEqual(box["x"], -0.5, f"button {index}: {box}")
                                self.assertLessEqual(
                                    box["x"] + box["width"], viewport_width + 0.5,
                                    f"button {index} overflows {viewport_width}: {box}",
                                )

                        def reveal_jobs_search_tools_if_present(page):
                            disclosure = page.locator("details.jobs-secondary-tools-disclosure")
                            if disclosure.count() and not disclosure.first.evaluate("el => el.open"):
                                disclosure.first.locator(":scope > summary").click()

                        # Desktop 1440 light: hierarchy, visible run state, grouped editor sections, schedule/policy precedence.
                        light = context_for("light", {"width": 1440, "height": 900}, "no-preference")
                        page, manager = open_sources(light)
                        expect(page.get_by_role("heading", name="Scheduled search profiles")).to_be_visible()
                        expect(manager.get_by_text("Search enabled", exact=True)).to_be_visible()
                        expect(manager.get_by_text("Search paused", exact=True)).to_be_visible()
                        expect(manager.get_by_text("View only", exact=True)).to_be_visible()
                        expect(manager.get_by_role("button", name="New search profile", exact=True)).to_be_visible()
                        expect(manager.get_by_role("button", name="Pause search", exact=True)).to_be_visible()
                        expect(manager.get_by_role("button", name="Resume search", exact=True)).to_be_visible()
                        expect(manager.get_by_role("button", name=re.compile(r"^Collect ")).first).to_be_visible()
                        headers = manager.locator(".record-header [role=columnheader]")
                        expect(headers).to_have_text(["Search and criteria", "Status", "Scope", "Actions"])
                        first_actions = manager.locator(".saved-search-entry").first.locator(
                            ".saved-search-row-actions button"
                        )
                        self.assertEqual(
                            [text.strip() for text in first_actions.all_text_contents()],
                            ["Collect for this search", "Resume search", "Edit search", "Hide schedule", "Delete search"],
                        )
                        # Desktop contracts remain visible by default: schedule region and editor form.
                        schedule = manager.get_by_role("region", name="Schedule “Remote platform roles”")
                        expect(schedule).to_be_visible()
                        expect(schedule).to_contain_text("Editing this schedule does not send a provider request.")
                        form = manager.locator(".saved-search-editor-form")
                        expect(form).to_be_visible()
                        expect(form.get_by_role("button", name="Save search", exact=True)).to_be_visible()
                        disclosures = form.locator(":scope > details.saved-search-disclosure")
                        expect(disclosures).to_have_count(3)
                        self.assertTrue(
                            page.evaluate(
                                "() => [...document.querySelectorAll('.saved-search-editor-form > details.saved-search-disclosure')].every(d => d.open)"
                            )
                        )
                        grouped = page.evaluate(
                            """() => {
                              const items = [...document.querySelectorAll('.saved-search-editor-form > details.saved-search-disclosure')];
                              const optional = getComputedStyle(items[1]);
                              const campaign = getComputedStyle(items[2]);
                              return {
                                optionalBottomLeft: optional.borderBottomLeftRadius,
                                optionalBackground: optional.backgroundColor,
                                campaignTopLeft: campaign.borderTopLeftRadius,
                                campaignTopWidth: campaign.borderTopWidth,
                              };
                            }"""
                        )
                        self.assertEqual(grouped["optionalBottomLeft"], "0px", grouped)
                        self.assertEqual(grouped["campaignTopLeft"], "0px", grouped)
                        self.assertEqual(grouped["campaignTopWidth"], "0px", grouped)
                        self.assertNotIn(grouped["optionalBackground"], {"rgba(0, 0, 0, 0)", "transparent"})
                        expect(form.get_by_text(
                            "These settings are stored with this saved search. Its active schedule and limits still use the existing workspace controls.",
                            exact=True,
                        )).to_be_visible()
                        expect(form.get_by_text(
                            "This preference does not enable the saved-search schedule. Document creation remains user-requested and reviewed.",
                            exact=True,
                        )).to_be_visible()
                        expect(form.get_by_text(
                            "External submission is always off. User review is always required.",
                            exact=True,
                        )).to_be_visible()
                        drawer_bg = page.evaluate(
                            "() => getComputedStyle(document.querySelector('.saved-search-schedule-drawer')).backgroundColor"
                        )
                        body_bg = page.evaluate("() => getComputedStyle(document.body).backgroundColor")
                        self.assertNotEqual(drawer_bg, body_bg)
                        self.assertNotIn(drawer_bg, {"rgba(0, 0, 0, 0)", "transparent"})
                        # Keyboard focus visibility and native disclosure toggle.
                        optional_summary = disclosures.nth(1).locator(":scope > summary")
                        optional_summary.focus()
                        page.keyboard.press("Tab")
                        page.keyboard.press("Shift+Tab")
                        focus_style = page.evaluate(
                            """() => {
                              const style = getComputedStyle(document.activeElement);
                              return {
                                tag: document.activeElement?.tagName,
                                outlineStyle: style.outlineStyle,
                                outlineWidth: style.outlineWidth,
                                visible: document.activeElement?.matches(':focus-visible'),
                              };
                            }"""
                        )
                        self.assertEqual(focus_style["tag"], "SUMMARY", focus_style)
                        self.assertEqual(focus_style["outlineStyle"], "solid", focus_style)
                        self.assertEqual(focus_style["outlineWidth"], "3px", focus_style)
                        self.assertTrue(focus_style["visible"], focus_style)
                        page.keyboard.press("Enter")
                        expect(disclosures.nth(1)).not_to_have_attribute("open", "")
                        expect(disclosures.nth(1).locator(".saved-search-tech-grid")).to_be_hidden()
                        page.keyboard.press("Enter")
                        expect(disclosures.nth(1)).to_have_attribute("open", "")
                        expect(disclosures.nth(1).locator(".saved-search-tech-grid")).to_be_visible()
                        # Focus remains on the schedule toggle control after collapsing/expanding.
                        hide_schedule = manager.locator(".saved-search-entry.is-enabled .saved-search-action-schedule")
                        hide_schedule.focus()
                        page.keyboard.press("Enter")
                        expect(manager.locator(".saved-search-schedule-drawer")).to_have_count(1)
                        self.assertEqual(
                            page.evaluate("() => document.activeElement?.getAttribute('aria-expanded')"),
                            "false",
                        )
                        page.keyboard.press("Enter")
                        schedule = manager.get_by_role("region", name="Schedule “Remote platform roles”")
                        expect(schedule).to_be_visible()
                        self.assertEqual(
                            page.evaluate("() => document.activeElement?.getAttribute('aria-expanded')"),
                            "true",
                        )
                        light_contrast = computed_contrast(
                            page, ".saved-search-editor-form > details.saved-search-disclosure > summary"
                        )
                        self.assertIsNotNone(light_contrast)
                        self.assertGreaterEqual(light_contrast["ratio"], 4.5, light_contrast)
                        status_contrast = computed_contrast(
                            page, ".saved-search-entry.is-enabled .status-chip"
                        )
                        self.assertIsNotNone(status_contrast)
                        self.assertGreaterEqual(status_contrast["ratio"], 4.5, status_contrast)
                        assert_no_overflow(page, "desktop light")
                        # Jobs quick-ledger list retains status first, explicit apply/pause controls and safety note.
                        page.get_by_role("button", name="Jobs", exact=True).click()
                        reveal_jobs_search_tools_if_present(page)
                        ledger = page.locator(".saved-searches-ledger")
                        expect(ledger).to_be_visible()
                        expect(ledger.locator(".record-header [role=columnheader]")).to_have_text(
                            ["Search and criteria", "Status", "Scope", "Actions"]
                        )
                        expect(ledger.get_by_text("Search enabled", exact=True)).to_be_visible()
                        expect(ledger.get_by_text("Search paused", exact=True)).to_be_visible()
                        expect(ledger.get_by_role("button", name="Apply", exact=True)).to_have_count(3)
                        expect(ledger.get_by_role("button", name="Pause", exact=True)).to_be_visible()
                        expect(ledger.get_by_role("button", name="Resume", exact=True)).to_be_visible()
                        expect(ledger.get_by_text(
                            "Manual review only. Saved searches discover postings locally and never submit applications.",
                            exact=True,
                        )).to_be_visible()
                        assert_no_overflow(page, "desktop light quick ledger")
                        light.close()

                        # Desktop 1440 dark: dark tokens render surfaces and states with readable contrast.
                        dark = context_for("dark", {"width": 1440, "height": 900}, "no-preference")
                        dark_page, dark_manager = open_sources(dark)
                        self.assertEqual(
                            dark_page.evaluate("() => document.documentElement.dataset.theme"), "dark"
                        )
                        expect(dark_manager.get_by_text("Search enabled", exact=True)).to_be_visible()
                        expect(dark_manager.get_by_text("Search paused", exact=True)).to_be_visible()
                        expect(dark_manager.get_by_text("View only", exact=True)).to_be_visible()
                        dark_drawer_bg = dark_page.evaluate(
                            "() => getComputedStyle(document.querySelector('.saved-search-schedule-drawer')).backgroundColor"
                        )
                        dark_body_bg = dark_page.evaluate("() => getComputedStyle(document.body).backgroundColor")
                        self.assertNotEqual(dark_drawer_bg, dark_body_bg)
                        self.assertNotEqual(dark_drawer_bg, drawer_bg)
                        dark_contrast = computed_contrast(
                            dark_page, ".saved-search-editor-form > details.saved-search-disclosure > summary"
                        )
                        self.assertIsNotNone(dark_contrast)
                        self.assertGreaterEqual(dark_contrast["ratio"], 4.5, dark_contrast)
                        dark_status_contrast = computed_contrast(
                            dark_page, ".saved-search-entry.is-enabled .status-chip"
                        )
                        self.assertIsNotNone(dark_status_contrast)
                        self.assertGreaterEqual(dark_status_contrast["ratio"], 4.5, dark_status_contrast)
                        assert_no_overflow(dark_page, "desktop dark")
                        dark.close()

                        # Reduced motion: no disclosure transition or smooth scroll, native disclosure still opens.
                        reduced = context_for("light", {"width": 1440, "height": 900}, "reduce")
                        reduced_page, reduced_manager = open_sources(reduced)
                        motion = reduced_page.evaluate(
                            """() => ({
                              summaryTransition: getComputedStyle(document.querySelector('.saved-search-disclosure > summary')).transitionDuration,
                              actionTransition: getComputedStyle(document.querySelector('.saved-search-action-new')).transitionDuration,
                              scrollBehavior: getComputedStyle(document.querySelector('.saved-searches-manager')).scrollBehavior,
                            })"""
                        )
                        self.assertLessEqual(transition_seconds(motion["summaryTransition"]), 0.001, motion)
                        self.assertLessEqual(transition_seconds(motion["actionTransition"]), 0.001, motion)
                        self.assertEqual(motion["scrollBehavior"], "auto", motion)
                        reduced_summary = reduced_manager.locator(
                            ".saved-search-editor-form > details.saved-search-disclosure > summary"
                        ).first
                        reduced_summary.click()
                        expect(
                            reduced_manager.locator(".saved-search-editor-form > details.saved-search-disclosure").first
                        ).not_to_have_attribute("open", "")
                        reduced_summary.click()
                        expect(
                            reduced_manager.locator(".saved-search-editor-form > details.saved-search-disclosure").first
                        ).to_have_attribute("open", "")
                        reduced.close()

                        # Mobile 390 light and dark: explicit controls and run state stay visible, schedules/editor disclose on demand.
                        for theme in ("light", "dark"):
                            mobile = context_for(theme, {"width": 390, "height": 844}, "no-preference")
                            mobile_page, mobile_manager = open_sources(mobile)
                            self.assertEqual(
                                mobile_page.evaluate("() => document.documentElement.dataset.theme"), theme
                            )
                            expect(mobile_manager.get_by_text("Search enabled", exact=True)).to_be_visible()
                            expect(mobile_manager.get_by_text("Search paused", exact=True)).to_be_visible()
                            expect(mobile_manager.get_by_text("View only", exact=True)).to_be_visible()
                            new_button = mobile_manager.get_by_role("button", name="New search profile", exact=True)
                            pause_button = mobile_manager.get_by_role("button", name="Pause search", exact=True)
                            resume_button = mobile_manager.get_by_role("button", name="Resume search", exact=True)
                            for control in (new_button, pause_button, resume_button):
                                expect(control).to_be_visible()
                                box = control.bounding_box()
                                self.assertIsNotNone(box)
                                self.assertGreaterEqual(box["height"], 43.5, box)
                            expect(mobile_manager.get_by_role("button", name=re.compile(r"^Collect ")).first).to_be_visible()
                            assert_controls_within_viewport(mobile_manager, 390)
                            # Mobile defaults keep schedule and editor controls on demand, with run state/actions visible.
                            expect(mobile_manager.locator(".saved-search-schedule")).to_have_count(0)
                            expect(mobile_manager.locator(".saved-search-editor-form")).to_have_count(0)
                            schedule_buttons = mobile_manager.get_by_role("button", name="Schedule", exact=True)
                            expect(schedule_buttons).to_have_count(2)
                            expect(schedule_buttons.first).to_have_attribute("aria-expanded", "false")
                            schedule_buttons.first.focus()
                            mobile_page.keyboard.press("Enter")
                            expect(mobile_manager.get_by_role("region", name="Schedule “Data engineering hybrid”")).to_be_visible()
                            self.assertEqual(
                                mobile_page.evaluate("() => document.activeElement?.textContent?.trim()"),
                                "Hide schedule",
                            )
                            expect(mobile_manager.locator(".saved-search-schedule-drawer")).to_have_count(1)
                            mobile_manager.get_by_role("button", name="Hide schedule", exact=True).click()
                            expect(mobile_manager.locator(".saved-search-schedule")).to_have_count(0)
                            # Explicit create control opens the grouped editor; policy/schedule precedence copy stays visible.
                            show_form = mobile_manager.get_by_role("button", name="Show form", exact=True)
                            expect(show_form).to_have_attribute("aria-expanded", "false")
                            self.assertIsNone(show_form.get_attribute("aria-controls"))
                            expect(mobile_manager.locator("#saved-search-editor-body")).to_have_count(0)
                            new_button.focus()
                            mobile_page.keyboard.press("Enter")
                            mobile_form = mobile_manager.locator(".saved-search-editor-form")
                            expect(mobile_form).to_be_visible()
                            self.assertEqual(
                                mobile_manager.get_by_role("button", name="Hide form", exact=True).get_attribute(
                                    "aria-controls"
                                ),
                                "saved-search-editor-body",
                            )
                            expect(mobile_manager.locator(
                                "#saved-search-editor-body .saved-search-editor-form"
                            )).to_be_visible()
                            expect(mobile_form.get_by_role("button", name="Save search", exact=True)).to_be_visible()
                            mobile_disclosures = mobile_form.locator(":scope > details.saved-search-disclosure")
                            expect(mobile_disclosures).to_have_count(3)
                            self.assertTrue(
                                mobile_page.evaluate(
                                    "() => [...document.querySelectorAll('.saved-search-editor-form > details.saved-search-disclosure')].every(d => d.open)"
                                )
                            )
                            expect(mobile_form.get_by_text(
                                "This preference does not enable the saved-search schedule. Document creation remains user-requested and reviewed.",
                                exact=True,
                            )).to_be_visible()
                            expect(mobile_form.get_by_text(
                                "External submission is always off. User review is always required.",
                                exact=True,
                            )).to_be_visible()
                            save_box = mobile_form.get_by_role("button", name="Save search", exact=True).bounding_box()
                            self.assertIsNotNone(save_box)
                            self.assertGreaterEqual(save_box["height"], 43.5, save_box)
                            hide_form = mobile_manager.get_by_role("button", name="Hide form", exact=True)
                            expect(hide_form).to_be_visible()
                            hide_form.click()
                            expect(mobile_manager.locator(".saved-search-editor-form")).to_have_count(0)
                            collapsed_show_form = mobile_manager.get_by_role("button", name="Show form", exact=True)
                            expect(collapsed_show_form).to_be_visible()
                            self.assertIsNone(collapsed_show_form.get_attribute("aria-controls"))
                            expect(mobile_manager.locator("#saved-search-editor-body")).to_have_count(0)
                            assert_no_overflow(mobile_page, f"mobile {theme}")
                            if theme == "dark":
                                mobile_contrast = computed_contrast(
                                    mobile_page,
                                    ".saved-search-editor-form > details.saved-search-disclosure > summary",
                                ) if mobile_form.count() else None
                                # Re-open briefly for dark contrast after the collapsed state was verified.
                                mobile_manager.get_by_role("button", name="Show form", exact=True).click()
                                expect(mobile_manager.locator(".saved-search-editor-form")).to_be_visible()
                                mobile_contrast = computed_contrast(
                                    mobile_page,
                                    ".saved-search-editor-form > details.saved-search-disclosure > summary",
                                )
                                self.assertIsNotNone(mobile_contrast)
                                self.assertGreaterEqual(mobile_contrast["ratio"], 4.5, mobile_contrast)
                            mobile_page.get_by_role("button", name="Jobs", exact=True).click()
                            reveal_jobs_search_tools_if_present(mobile_page)
                            mobile_ledger = mobile_page.locator(".saved-searches-ledger")
                            expect(mobile_ledger).to_be_visible()
                            expect(mobile_ledger.get_by_text("Search enabled", exact=True)).to_be_visible()
                            expect(mobile_ledger.get_by_text("Search paused", exact=True)).to_be_visible()
                            expect(mobile_ledger.get_by_role("button", name="Apply", exact=True)).to_have_count(3)
                            for control in (
                                mobile_ledger.get_by_role("button", name="Apply", exact=True).first,
                                mobile_ledger.get_by_role("button", name="Pause", exact=True),
                                mobile_ledger.get_by_role("button", name="Resume", exact=True),
                            ):
                                expect(control).to_be_visible()
                                box = control.bounding_box()
                                self.assertIsNotNone(box)
                                self.assertGreaterEqual(box["height"], 43.5, box)
                                self.assertLessEqual(box["x"] + box["width"], 390.5, box)
                            assert_no_overflow(mobile_page, f"mobile {theme} quick ledger")
                            mobile.close()

                        self.assertEqual(external, [], external)
                        self.assertEqual(page_errors, [], page_errors)
                        self.assertEqual(writes, [], writes)
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                try:
                    thread.join(timeout=10)
                finally:
                    sock.close()
                    store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
