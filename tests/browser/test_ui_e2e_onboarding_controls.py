"""Chromium-only selectors used by the connected onboarding journey."""
from contextlib import contextmanager
import unittest

from playwright.sync_api import sync_playwright

from cli import ui_e2e


@contextmanager
def prepared_application_control_page(outcome, delay_ms=0):
    """Model the shared busy gate through queued preparation and UI refresh."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context(offline=True, service_workers="block")
            unexpected_requests = []

            def forbid_request(route):
                unexpected_requests.append(route.request.method)
                route.abort()

            context.route("**/*", forbid_request)
            page = context.new_page()
            page.set_default_timeout(45000)
            page.set_content("""
              <header>
                <label for="active-profile">Active profile</label><select id="active-profile"><option>Fixture</option></select>
                <button id="new-profile">New profile</button>
              </header>
              <section id="job">
                <h2>Why this match?</h2>
                <label><input type="checkbox">Order approved skills for this job</label>
                <button id="prepare">Prepare Application</button>
              </section>
              <p id="status" role="status"></p>
              <p id="error" role="alert"></p>
              <section id="application"></section>
              <script>
                window.preparationCount = 0;
                window.dryRunCount = 0;
                document.getElementById('prepare').onclick = () => {
                  window.preparationCount += 1;
                  document.getElementById('new-profile').disabled = true;
                  document.getElementById('active-profile').disabled = true;
                  document.getElementById('prepare').disabled = true;
                  document.getElementById('status').textContent = 'Preparing factual documents…';
                  if (window.preparationOutcome === 'PENDING') return;
                  setTimeout(() => {
                    if (window.preparationOutcome === 'FAILED') {
                      document.getElementById('error').textContent = 'FAILED: PREPARATION_FAILED';
                    } else {
                      document.getElementById('job').replaceChildren();
                      document.getElementById('application').innerHTML =
                        '<h2>Application details</h2><button id="dry-run" disabled>Run dry-run</button>';
                      document.getElementById('dry-run').onclick = () => {window.dryRunCount += 1;};
                    }
                    // action() stays busy through refresh/loadJobs after showApp().
                    setTimeout(() => {
                      document.getElementById('new-profile').disabled = false;
                      document.getElementById('active-profile').disabled = false;
                      document.getElementById('status').textContent = '';
                      const dryRun = document.getElementById('dry-run');
                      if (dryRun && window.preparationOutcome !== 'DRY_RUN_DISABLED') {
                        dryRun.disabled = false;
                      }
                    }, 50);
                  }, window.preparationDelay);
                };
              </script>
            """)
            page.evaluate("([outcome, delay]) => {window.preparationOutcome = outcome; "
                          "window.preparationDelay = delay;}", [outcome, delay_ms])
            yield page
            assert unexpected_requests == [], "Control fixture attempted a network request"
        finally:
            browser.close()


class OnboardingBrowserControlTests(unittest.TestCase):
    def test_prepare_waits_past_default_expect_timeout_for_action_completion(self):
        with prepared_application_control_page("COMPLETED", 6500) as page:
            page.get_by_role("button", name="Prepare Application", exact=True).click()

            ui_e2e.wait_for_prepared_application_ui(page)

            self.assertEqual(page.evaluate("window.preparationCount"), 1)
            self.assertTrue(page.get_by_label("Active profile", exact=True).is_enabled())
            self.assertTrue(page.get_by_role("heading", name="Application details", exact=True).is_visible())
            self.assertTrue(page.get_by_role("button", name="Run dry-run", exact=True).is_enabled())

    def test_prepare_keeps_success_and_does_not_click_the_dry_run(self):
        with prepared_application_control_page("COMPLETED") as page:
            page.get_by_role("button", name="Prepare Application", exact=True).click()

            ui_e2e.wait_for_prepared_application_ui(page)

            self.assertEqual(page.evaluate("window.preparationCount"), 1)
            self.assertEqual(page.evaluate("window.dryRunCount"), 0)
            self.assertEqual(page.get_by_role("alert").inner_text(), "")

    def test_prepare_terminal_failure_does_not_pass_after_busy_clears(self):
        with prepared_application_control_page("FAILED") as page:
            page.get_by_role("button", name="Prepare Application", exact=True).click()

            with self.assertRaisesRegex(AssertionError, "Application details"):
                ui_e2e.wait_for_prepared_application_ui(page)

            self.assertTrue(page.get_by_role("button", name="New profile", exact=True).is_enabled())
            self.assertEqual(page.get_by_role("alert").inner_text(), "FAILED: PREPARATION_FAILED")

    def test_prepare_that_never_completes_stays_bounded(self):
        with prepared_application_control_page("PENDING") as page:
            page.get_by_role("button", name="Prepare Application", exact=True).click()

            with self.assertRaisesRegex(AssertionError, "New profile"):
                ui_e2e.wait_for_prepared_application_ui(page, timeout=120)

            self.assertTrue(page.get_by_role("button", name="New profile", exact=True).is_disabled())
            self.assertEqual(page.get_by_role("heading", name="Application details", exact=True).count(), 0)
            self.assertEqual(page.evaluate("window.preparationCount"), 1)

    def test_prepare_still_requires_enabled_dry_run_after_navigation(self):
        with prepared_application_control_page("DRY_RUN_DISABLED") as page:
            page.get_by_role("button", name="Prepare Application", exact=True).click()

            with self.assertRaisesRegex(AssertionError, "Run dry-run"):
                ui_e2e.wait_for_prepared_application_ui(page)

            self.assertTrue(page.get_by_role("heading", name="Application details", exact=True).is_visible())
            self.assertTrue(page.get_by_role("button", name="Run dry-run", exact=True).is_disabled())

    def test_answer_bank_confirmation_locator_targets_aria_labeled_div(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                page.set_content("""
                  <fieldset role="group" aria-label="Question 1">
                    <div class="provenance" aria-label="Answer Bank confirmation for question 1">
                      <label><input type="checkbox" aria-label="I confirm this answer is accurate and may be suggested for review"></label>
                    </div>
                  </fieldset>
                """)
                group = page.get_by_role("group", name="Question 1")
                confirmation = ui_e2e.answer_bank_confirmation_locator(group, 1)
                self.assertEqual(confirmation.count(), 1)
                self.assertEqual(
                    group.get_by_role("region", name="Answer Bank confirmation for question 1").count(), 0)
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
