"""Career Stories progressive disclosure, state visibility and keyboard coverage (item 67).

Isolated loopback FastAPI app, disposable sanitized SQLite fixture, headless
Chromium and local-only request routing. Verifies the retained primary story
action and review/reuse state, the latest-first revision history with native
closed disclosures, semantic keyboard focus, dark/light rendering, reduced
motion and 1440/390 no-overflow behavior without API writes or external
requests.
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
from services.career_profile.story_bank import create_story, review_story, revise_story


ROOT = Path(__file__).resolve().parents[2]

PROFILE = {
    "id": "fixture",
    "name": "Morgan Example",
    "email": "morgan@example.invalid",
    "facts": [
        {
            "id": "fact-reporting",
            "text": "Improved reporting reliability for a synthetic analytics team.",
            "kind": "accomplishment",
            "source": "Synthetic fixture work history",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        },
        {
            "id": "fact-toolkit",
            "text": "Built a maintainable analysis toolkit in Python.",
            "kind": "skill",
            "source": "Synthetic fixture work history",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        },
        {
            "id": "fact-ops",
            "text": "Documented an on-call runbook for synthetic Linux services.",
            "kind": "accomplishment",
            "source": "Synthetic fixture work history",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        },
    ],
    "answers": [
        {
            "id": key,
            "text": value,
            "source": "Synthetic fixture work history",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        }
        for key, value in (
            ("country", "United States"),
            ("remote", "yes"),
            ("fixture_question", "Controlled fictional test application."),
        )
    ],
}


def encode_story_text(situation: str, task: str, action: str, result: str) -> str:
    import json

    return "MJobs-Career-Story/1\n" + json.dumps(
        {
            "type": "mjobs.career-story",
            "version": 1,
            "situation": situation,
            "task": task,
            "action": action,
            "result": result,
        },
        ensure_ascii=False,
    )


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
    store.save_profile(PROFILE)
    reporting = {
        "kind": "STAR_STORY",
        "title": "Improved reporting reliability",
        "fact_ids": ["fact-reporting"],
        "tags": ["reporting"],
        "allowed_uses": ["RESUME", "INTERVIEW_PREPARATION"],
    }
    situation = "A synthetic reporting pipeline delivered stale dashboards to an analytics team."
    task = "Reduce stale data without disrupting the scheduled runbook."
    action = "Added freshness checks, retry alerts, and a compact validation step."
    first = create_story(
        store,
        "fixture",
        {
            **reporting,
            "text": encode_story_text(
                situation,
                task,
                action,
                "Stale dashboards were detected before business review.",
            ),
        },
    )
    review_story(store, "fixture", first["story_id"], True, None, 1)
    revise_story(
        store,
        "fixture",
        first["story_id"],
        {
            **reporting,
            "text": encode_story_text(
                situation,
                task,
                action,
                "Stale dashboards were detected earlier and the on-call runbook was documented.",
            ),
        },
        1,
    )
    create_story(
        store,
        "fixture",
        {
            "kind": "STAR_STORY",
            "title": "Built a maintainable analysis toolkit",
            "text": encode_story_text(
                "A synthetic team repeated the same manual spreadsheet checks each week.",
                "Make the checks repeatable without adding maintenance drag.",
                "Built a small Python toolkit with documented fixtures and clear ownership.",
                "The team reused the checks and kept the toolkit current.",
            ),
            "fact_ids": ["fact-toolkit"],
            "tags": ["tooling"],
            "allowed_uses": ["RESUME", "COVER_LETTER"],
        },
    )
    approved = create_story(
        store,
        "fixture",
        {
            "kind": "STAR_STORY",
            "title": "Documented an on-call runbook",
            "text": encode_story_text(
                "A synthetic Linux service had recurring alert patterns.",
                "Give the next on-call engineer a clear response path.",
                "Documented the alert causes, safe checks, and escalation steps.",
                "Handoffs used the runbook and avoided guesswork.",
            ),
            "fact_ids": ["fact-ops"],
            "tags": ["operations"],
            "allowed_uses": ["INTERVIEW_PREPARATION"],
        },
    )
    review_story(store, "fixture", approved["story_id"], True, None, 1)


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class CareerStoriesDisclosureBrowserTests(unittest.TestCase):
    def test_progressive_disclosure_state_keyboard_theme_width_and_reduced_motion(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-item67-stories-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'stories.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            seed_fixture(store)
            app = create_app(
                store,
                "http://127.0.0.1:1",
                root,
                "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(
                uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3)
            )
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True
            )
            thread.start()
            external: list[str] = []
            page_errors: list[str] = []
            writes: list[tuple[str, str]] = []
            try:
                deadline = time.monotonic() + 15
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated Career Stories API did not start")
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

                        def open_bank(context):
                            page = context.new_page()
                            page.set_default_timeout(10000)
                            page.on(
                                "pageerror",
                                lambda error: page_errors.append(str(error)),
                            )
                            page.goto(origin, wait_until="domcontentloaded")
                            page.wait_for_selector(".sidebar, .mobile-bottom-nav")
                            page.wait_for_function(
                                "() => document.querySelector('#active-profile')?.value === 'fixture'"
                            )
                            if page.locator(".sidebar").is_visible():
                                tools = page.get_by_text("Workspace tools", exact=True)
                                if not page.get_by_role(
                                    "button", name="Career Stories", exact=True
                                ).is_visible():
                                    tools.click()
                                page.get_by_role(
                                    "button", name="Career Stories", exact=True
                                ).click()
                            else:
                                more = page.locator(
                                    ".mobile-bottom-nav button[aria-expanded]"
                                )
                                more.click()
                                dialog = page.get_by_role("dialog", name="More pages")
                                dialog.locator("button.more-sheet-item").filter(
                                    has=page.locator(
                                        "strong",
                                        has_text=re.compile(r"^Career Stories$"),
                                    )
                                ).click()
                            bank = page.get_by_role(
                                "region", name="Career story bank", exact=True
                            )
                            expect(bank).to_be_visible()
                            bank.get_by_role(
                                "button",
                                name="Improved reporting reliability",
                                exact=True,
                            ).click()
                            page.wait_for_timeout(150)
                            return page, bank

                        # Desktop 1440 light: primary action/state visible, latest-first history, keyboard disclosure.
                        light = context_for(
                            "light", {"width": 1440, "height": 900}, "no-preference"
                        )
                        page, bank = open_bank(light)
                        new_button = bank.get_by_role(
                            "button", name="New career story", exact=True
                        )
                        expect(new_button).to_have_class(re.compile(r"ui-button-secondary"))
                        save_button = bank.get_by_role(
                            "button", name="Save as new revision", exact=True
                        )
                        expect(save_button).to_have_class(re.compile(r"ui-button-primary"))
                        state = bank.locator(".career-story-editor-state")
                        expect(state).to_contain_text("Pending")
                        expect(state).to_contain_text("Unavailable for reuse")
                        self.assertIsNone(
                            page.evaluate(
                                "() => document.querySelector('.career-story-editor-state')?.closest('details') || null"
                            )
                        )

                        articles = bank.locator("article.career-story-revision")
                        expect(articles).to_have_count(2)
                        expect(articles.nth(0)).to_have_attribute(
                            "aria-label", "Revision 2"
                        )
                        expect(articles.nth(1)).to_have_attribute(
                            "aria-label", "Revision 1"
                        )
                        expect(
                            articles.nth(0).locator(".career-story-revision-head")
                        ).to_contain_text("STORY REVIEW STATUS: PENDING")
                        expect(
                            articles.nth(0).locator(".career-story-revision-head")
                        ).to_contain_text("UNAVAILABLE FOR REUSE")

                        disclosures = bank.locator(
                            "details.career-story-revision-disclosure"
                        )
                        expect(disclosures).to_have_count(2)
                        self.assertTrue(
                            page.evaluate(
                                "() => [...document.querySelectorAll('.career-story-revision-disclosure')].every(d => !d.open)"
                            )
                        )
                        for index in range(2):
                            expect(disclosures.nth(index).locator(":scope > summary")).to_be_visible()

                        current = articles.nth(0)
                        review_box = current.get_by_role(
                            "checkbox",
                            name="I reviewed Revision 2 and confirm it is accurate",
                            exact=True,
                        )
                        expect(review_box).to_be_visible()
                        expect(
                            current.get_by_role(
                                "button", name="Review this revision", exact=True
                            )
                        ).to_be_visible()
                        expect(
                            current.get_by_role(
                                "button",
                                name="Edit Revision 2 as new revision",
                                exact=True,
                            )
                        ).to_be_visible()
                        self.assertTrue(
                            page.evaluate(
                                """() => {
                                  const current = document.querySelector('article.career-story-revision');
                                  return !!current && [...current.querySelectorAll('input[type=checkbox], button')].every(el => !el.closest('details'));
                                }"""
                            )
                        )

                        # Secondary story detail stays hidden until the native disclosure is opened by keyboard.
                        detail_text = "A synthetic reporting pipeline delivered stale dashboards to an analytics team."
                        detail_value = current.locator(".career-story-star-dl dd").filter(
                            has_text=detail_text
                        ).first
                        expect(detail_value).to_be_hidden()
                        summary = disclosures.nth(0).locator(":scope > summary")
                        summary.focus()
                        page.keyboard.press("Tab")
                        page.keyboard.press("Shift+Tab")
                        self.assertEqual(
                            page.evaluate("() => document.activeElement?.tagName"),
                            "SUMMARY",
                        )
                        focus_style = page.evaluate(
                            """() => {
                              const style = getComputedStyle(document.activeElement);
                              return {
                                outlineStyle: style.outlineStyle,
                                outlineWidth: style.outlineWidth,
                                outlineColor: style.outlineColor,
                                visible: document.activeElement?.matches(':focus-visible'),
                              };
                            }"""
                        )
                        self.assertEqual(focus_style["outlineStyle"], "solid")
                        self.assertEqual(focus_style["outlineWidth"], "3px")
                        self.assertNotIn(focus_style["outlineColor"], {"rgba(0, 0, 0, 0)", "transparent"})
                        self.assertTrue(focus_style["visible"])
                        page.keyboard.press("Enter")
                        expect(disclosures.nth(0)).to_have_attribute("open", "")
                        expect(detail_value).to_be_visible()
                        expect(current.locator(".career-story-fact-text").first).to_contain_text(
                            "Improved reporting reliability for a synthetic analytics team."
                        )
                        expect(
                            current.locator(".career-story-provenance-meta").filter(
                                has_text="Provenance: Synthetic fixture work history"
                            ).first
                        ).to_be_visible()
                        expect(
                            current.get_by_text(
                                "Story provenance references: fact-reporting", exact=False
                            )
                        ).to_be_visible()
                        fingerprint = current.locator(
                            "details.career-story-fingerprint-details summary"
                        )
                        expect(fingerprint).to_be_visible()
                        fingerprint.click()
                        expect(
                            current.locator(".career-story-fingerprint")
                        ).to_contain_text("Linked fact fingerprint: ")

                        # Arrow/Home/End keyboard focus works on the saved story list buttons.
                        story_buttons = bank.locator("button.career-story-select-button")
                        expect(story_buttons).to_have_count(3)
                        story_titles = page.evaluate(
                            "() => [...document.querySelectorAll('button.career-story-select-button strong')].map(el => el.textContent)"
                        )
                        story_buttons.nth(1).focus()
                        page.keyboard.press("Home")
                        self.assertEqual(
                            page.evaluate(
                                "() => document.activeElement?.querySelector('strong')?.textContent"
                            ),
                            story_titles[0],
                        )
                        page.keyboard.press("End")
                        self.assertEqual(
                            page.evaluate(
                                "() => document.activeElement?.querySelector('strong')?.textContent"
                            ),
                            story_titles[-1],
                        )
                        page.keyboard.press("ArrowUp")
                        self.assertEqual(
                            page.evaluate(
                                "() => document.activeElement?.querySelector('strong')?.textContent"
                            ),
                            story_titles[-2],
                        )
                        light_contrast = computed_contrast(
                            page,
                            ".career-story-revision-disclosure .career-story-disclosure-title",
                        )
                        self.assertIsNotNone(light_contrast)
                        self.assertGreaterEqual(light_contrast["ratio"], 4.5, light_contrast)
                        widths = page.evaluate(
                            "() => ({inner: innerWidth, doc: document.documentElement.scrollWidth, body: document.body.scrollWidth})"
                        )
                        self.assertLessEqual(widths["doc"], widths["inner"], widths)
                        self.assertLessEqual(widths["body"], widths["inner"], widths)
                        light.close()

                        # Desktop 1440 dark: designed dark tokens render the same states and closed disclosures.
                        dark = context_for(
                            "dark", {"width": 1440, "height": 900}, "no-preference"
                        )
                        dark_page, dark_bank = open_bank(dark)
                        self.assertEqual(
                            dark_page.evaluate("() => document.documentElement.dataset.theme"),
                            "dark",
                        )
                        expect(dark_bank.locator(".career-story-editor-state")).to_contain_text(
                            "Pending"
                        )
                        expect(
                            dark_bank.locator("details.career-story-revision-disclosure")
                        ).to_have_count(2)
                        dark_summary = dark_bank.locator(
                            "details.career-story-revision-disclosure > summary"
                        ).first
                        expect(dark_summary).to_be_visible()
                        dark_summary.click()
                        expect(
                            dark_bank.locator(
                                "details.career-story-revision-disclosure"
                            ).first
                        ).to_have_attribute("open", "")
                        dark_contrast = computed_contrast(
                            dark_page,
                            "details.career-story-revision-disclosure[open] .career-story-disclosure-title",
                        )
                        self.assertIsNotNone(dark_contrast)
                        self.assertGreaterEqual(dark_contrast["ratio"], 4.5, dark_contrast)
                        dark.close()

                        # Reduced motion removes the disclosure transition; details still open immediately.
                        reduced = context_for(
                            "light", {"width": 1440, "height": 900}, "reduce"
                        )
                        reduced_page, reduced_bank = open_bank(reduced)
                        transition = reduced_page.evaluate(
                            "() => getComputedStyle(document.querySelector('.career-story-disclosure-icon')).transitionDuration"
                        )
                        transition_seconds = float(transition.rstrip("s")) if transition.endswith("s") else 0.0
                        self.assertLessEqual(transition_seconds, 0.001, transition)
                        reduced_bank.locator(
                            "details.career-story-revision-disclosure > summary"
                        ).first.click()
                        expect(
                            reduced_bank.locator(
                                "details.career-story-revision-disclosure"
                            ).first
                        ).to_have_attribute("open", "")
                        reduced.close()

                        # Mobile 390 light and dark: More-sheet navigation, touch summary height and no overflow.
                        for theme in ("light", "dark"):
                            mobile = context_for(
                                theme, {"width": 390, "height": 844}, "no-preference"
                            )
                            mobile_page, mobile_bank = open_bank(mobile)
                            self.assertEqual(
                                mobile_page.evaluate(
                                    "() => document.documentElement.dataset.theme"
                                ),
                                theme,
                            )
                            summary_box = mobile_bank.locator(
                                "details.career-story-revision-disclosure > summary"
                            ).first.bounding_box()
                            self.assertIsNotNone(summary_box)
                            self.assertGreaterEqual(summary_box["height"], 44)
                            expect(
                                mobile_bank.get_by_role(
                                    "button", name="Save as new revision", exact=True
                                )
                            ).to_have_class(re.compile(r"ui-button-primary"))
                            mobile_bank.locator(
                                "details.career-story-revision-disclosure > summary"
                            ).first.click()
                            expect(
                                mobile_bank.locator(
                                    "details.career-story-revision-disclosure"
                                ).first
                            ).to_have_attribute("open", "")
                            mobile_widths = mobile_page.evaluate(
                                "() => ({inner: innerWidth, doc: document.documentElement.scrollWidth, body: document.body.scrollWidth})"
                            )
                            self.assertLessEqual(
                                mobile_widths["doc"], mobile_widths["inner"], mobile_widths
                            )
                            self.assertLessEqual(
                                mobile_widths["body"], mobile_widths["inner"], mobile_widths
                            )
                            mobile.close()
                    finally:
                        browser.close()
                self.assertEqual(external, [], external)
                self.assertEqual(page_errors, [], page_errors)
                self.assertEqual(writes, [], writes)
            finally:
                server.should_exit = True
                try:
                    thread.join(timeout=10)
                finally:
                    sock.close()
                    store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
