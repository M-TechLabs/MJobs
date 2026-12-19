"""Mobile Activity layout regression: long RQ worker names and audit event types wrap at 390px."""
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
STYLE = (ROOT / "apps" / "web" / "src" / "style.css").read_text(encoding="utf-8")
WORKER_NAME = "0123456789abcdef0123456789abcdef"
AUDIT_EVENT_TYPE = "APPLICATION_CONFIRMATION_CHECKED"


class ActivityMobileOverflowTests(unittest.TestCase):
    def test_long_worker_name_and_audit_event_type_do_not_overflow_390px(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844})
                page.set_content(f"""<!doctype html>
                  <html><head><style>{STYLE}</style></head><body>
                  <div class="layout"><main>
                    <section class="panel worker-health" aria-label="Worker health">
                      <h2>Worker health</h2>
                      <h3>Worker processes</h3>
                      <ul aria-label="Worker processes"><li>
                        <strong>{WORKER_NAME}</strong>
                        <p>busy · mjobs-ai · Worker heartbeat: 2026-12-19 04:00</p>
                      </li></ul>
                    </section>
                    <section class="panel" aria-label="Audit history">
                      <h2>Audit history</h2>
                      <ol aria-label="Audit history"><li>
                        <time>2026-12-19 04:00</time> · <strong>Application confirmation checked</strong>
                        <span class="muted"> · {AUDIT_EVENT_TYPE}</span>
                      </li></ol>
                    </section>
                  </main></div>
                  </body></html>""")
                wrapping = page.evaluate("""() => ({
                    worker: getComputedStyle(document.querySelector(
                        '.worker-health li strong')).overflowWrap,
                    audit: getComputedStyle(document.querySelector(
                        '.panel[aria-label="Audit history"] li')).overflowWrap,
                })""")
                self.assertEqual(wrapping, {"worker": "anywhere", "audit": "anywhere"})
                overflow = page.evaluate("""() => ({
                    width: innerWidth,
                    scrollWidth: document.documentElement.scrollWidth,
                    outside: [...document.querySelectorAll('body *')]
                        .filter(el => el.getBoundingClientRect().right > innerWidth + 0.5)
                        .slice(0, 12)
                        .map(el => ({tag: el.tagName, cls: el.className,
                            right: el.getBoundingClientRect().right})),
                })""")
                self.assertEqual(overflow["outside"], [], overflow)
                self.assertLessEqual(overflow["scrollWidth"], overflow["width"], overflow)
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
