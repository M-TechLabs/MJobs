"""Headless Chromium proof for Workday mixed-label sensitive-name markup (#129)."""
import json
import unittest

from playwright.sync_api import sync_playwright

from services.applications.adapters.workday_forms import (
    analyze_workday_form_html,
    requires_workday_human_review,
)


HTML = """<!doctype html><html><body><form>
  <label for="q1">Email</label>
  <input id="q1" name="desiredSalary" type="text"
         value="SYNTHETIC_PRIVATE_129_SALARY"
         data-workday-conditional="false" data-workday-repeatable="false">
  <label for="q2">Email</label>
  <input id="q2" name="passwordConfirmation" type="text"
         value="SYNTHETIC_PRIVATE_129_PASSWORD"
         data-workday-conditional="false" data-workday-repeatable="false">
  <label for="q3">Website</label>
  <input id="q3" name="homepage" type="text"
         data-workday-conditional="false" data-workday-repeatable="false">
</form></body></html>"""


class WorkdayMixedName129BrowserTests(unittest.TestCase):
    def test_browser_serialized_workday_markup_requires_sensitive_review(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=[
                    "--disable-background-networking",
                    "--host-resolver-rules=MAP * ~NOTFOUND",
                ],
            )
            try:
                context = browser.new_context()
                requests = []

                def block(route):
                    requests.append(route.request.url)
                    route.abort()

                context.route("**/*", block)
                page = context.new_page()
                page.set_content(HTML, wait_until="load")
                page.evaluate("""() => {
                  window.__workday129Events = [];
                  const form = document.querySelector('form');
                  for (const name of ['click', 'input', 'change', 'submit']) {
                    form.addEventListener(
                      name, () => window.__workday129Events.push(name), true);
                  }
                }""")

                result = analyze_workday_form_html(page.content())
                events = page.evaluate("window.__workday129Events")
                q1_value = page.locator("#q1").input_value()
                q2_value = page.locator("#q2").input_value()
                context.close()
            finally:
                browser.close()

        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "SENSITIVE_FIELD")
        by_id = {field["id"]: field for field in result["fields"]}
        self.assertEqual(by_id["q1"]["name"], "desiredSalary")
        self.assertEqual(by_id["q1"]["sensitivity"], "SENSITIVE")
        self.assertTrue(by_id["q1"]["requires_human_review"])
        self.assertEqual(by_id["q2"]["name"], "passwordConfirmation")
        self.assertEqual(by_id["q2"]["sensitivity"], "CREDENTIAL")
        self.assertTrue(by_id["q2"]["requires_human_review"])
        self.assertEqual(by_id["q3"]["name"], "homepage")
        self.assertEqual(by_id["q3"]["sensitivity"], "STANDARD")
        self.assertFalse(by_id["q3"]["requires_human_review"])
        self.assertTrue(requires_workday_human_review(result))
        serialized = json.dumps(result)
        self.assertNotIn("SYNTHETIC_PRIVATE_129_SALARY", serialized)
        self.assertNotIn("SYNTHETIC_PRIVATE_129_PASSWORD", serialized)
        self.assertEqual(events, [])
        self.assertEqual(requests, [])
        self.assertEqual(q1_value, "SYNTHETIC_PRIVATE_129_SALARY")
        self.assertEqual(q2_value, "SYNTHETIC_PRIVATE_129_PASSWORD")


if __name__ == "__main__":
    unittest.main()
