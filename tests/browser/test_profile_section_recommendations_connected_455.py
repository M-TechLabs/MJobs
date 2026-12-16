"""Synthetic loopback Chromium witness for connected profile recommendations (#455)."""
from copy import deepcopy
from pathlib import Path
import tempfile
import threading
import time
from urllib.parse import urlsplit
import unittest

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.profile_section_recommendations import profile_section_recommendation_revisions
from packages.persistence.store import Store


ROOT = Path(__file__).resolve().parents[2]
PROFILE_ID = "fictional-section-recommendations"
PROFILE = {
    "id": PROFILE_ID,
    "name": "Fictional Candidate",
    "email": "fictional@example.test",
    "answers": [],
    "preferences": {"desired_roles": ["Systems Administrator"], "career_goals": ""},
    "facts": [
        {"id": "fact-summary", "kind": "summary",
         "text": "Systems Administrator in fictional environments.",
         "source": "synthetic-profile-summary", "verified": True,
         "user_approved": True, "confidence": 96},
        {"id": "fact-experience", "kind": "experience",
         "text": "Maintained synthetic Linux systems for a fictional team.",
         "source": "synthetic-profile-experience", "verified": True,
         "user_approved": True, "confidence": 94},
        {"id": "fact-unapproved-skill", "kind": "skill",
         "text": "Expert Kubernetes platform architect.",
         "source": "synthetic-pending-skill", "verified": False,
         "user_approved": False, "confidence": 99},
    ],
}


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ProfileSectionRecommendationsConnected455Tests(unittest.TestCase):
    def test_normal_app_review_is_loopback_grounded_and_reopens_durable_decisions(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-section-recommendations-browser-") as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'section-recommendations.sqlite').as_posix()}"
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            profile_version = store.save_profile(deepcopy(PROFILE))
            other = deepcopy(PROFILE)
            other.update(id="fictional-other-profile", name="Other Fictional Candidate",
                         email="other-fictional@example.test")
            store.save_profile(other)

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="PERSONAL")
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            browser = None
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated #455 API did not start")
                    time.sleep(0.02)

                cross_origin_requests = []
                browser_errors = []
                with sync_playwright() as playwright:
                    if not Path(playwright.chromium.executable_path).is_file():
                        self.skipTest("No cached Chromium executable is available")
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()

                    def local_only(route):
                        parts = urlsplit(route.request.url)
                        if (parts.scheme in {"http", "https"}
                                and parts.netloc != urlsplit(origin).netloc):
                            cross_origin_requests.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(10000)
                    page.on("pageerror", lambda error: browser_errors.append(str(error)))
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("id => localStorage.setItem('mjobs-profile', id)", PROFILE_ID)
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value(PROFILE_ID)

                    workspace_tools = page.get_by_text("Workspace tools", exact=True)
                    if not page.get_by_role("button", name="Career Stories", exact=True).is_visible():
                        workspace_tools.click()
                    page.get_by_role("button", name="Career Stories", exact=True).click()
                    region = page.get_by_role("region", name="Profile section recommendations")
                    expect(region).to_be_visible()
                    initial = page.request.get(f"{origin}/profiles/{PROFILE_ID}/section-recommendations")
                    self.assertEqual(initial.status, 200, initial.text())
                    self.assertEqual(initial.json(), {
                        "profile_id": PROFILE_ID, "current": None, "versions": [],
                    })

                    region.get_by_label("Systems Administrator", exact=True).check()
                    region.get_by_label("Current Headline text", exact=True).fill("Fictional original headline")
                    region.get_by_label("Current Skills text", exact=True).fill("Fictional old skills")
                    region.get_by_role("button", name="Review profile sections", exact=True).click()
                    expect(region.get_by_text("Recommendation revision 1", exact=True)).to_be_visible()
                    headline = region.get_by_role("region", name="Headline recommendation")
                    skills = region.get_by_role("region", name="Skills recommendation")
                    expect(headline).to_contain_text("fact-summary")
                    expect(skills).to_contain_text("No approved facts support this section")
                    expect(skills).to_contain_text("NO_APPROVED_FACTS_FOR_SECTION")
                    expect(skills).not_to_contain_text("fact-unapproved-skill")
                    expect(skills).not_to_contain_text("Expert Kubernetes platform architect")

                    headline.get_by_role("button", name="Accept suggestion", exact=True).click()
                    expect(region.get_by_text("Recommendation revision 2", exact=True)).to_be_visible()
                    skills = region.get_by_role("region", name="Skills recommendation")
                    skills.get_by_label("Your edited Skills wording", exact=True).fill(
                        "My fictional user-authored skills wording.")
                    skills.get_by_role("button", name="Save edited wording", exact=True).click()
                    expect(region.get_by_text("Recommendation revision 3", exact=True)).to_be_visible()

                    snapshot = page.request.get(f"{origin}/profiles/{PROFILE_ID}/section-recommendations")
                    self.assertEqual(snapshot.status, 200, snapshot.text())
                    body = snapshot.json()
                    self.assertEqual([row["version"] for row in body["versions"]], [1, 2, 3])
                    current = body["current"]
                    recs = {row["section"]: row for row in current["recommendations"]}
                    self.assertIn("fact-summary", recs["headline"]["fact_ids"])
                    self.assertNotIn("fact-unapproved-skill", {
                        fact_id for row in current["recommendations"] for fact_id in row["fact_ids"]
                    })
                    self.assertEqual(recs["skills"]["fact_ids"], [])
                    self.assertEqual(current["decisions"][recs["headline"]["recommendation_id"]]["decision"],
                                     "ACCEPTED")
                    edited = current["decisions"][recs["skills"]["recommendation_id"]]
                    self.assertEqual(edited["edited_text_validation"], "USER_AUTHORED_UNVALIDATED")
                    self.assertEqual(store.profile(PROFILE_ID)["version"], profile_version)
                    other_history = page.request.get(
                        f"{origin}/profiles/fictional-other-profile/section-recommendations")
                    self.assertEqual(other_history.status, 200, other_history.text())
                    self.assertEqual(other_history.json()["versions"], [])

                    stale = page.request.post(
                        f"{origin}/profiles/{PROFILE_ID}/section-recommendations/decisions",
                        data={"expected_version": 2, "request_id": "stale-browser-revision",
                              "changes": [{"recommendation_id": recs["headline"]["recommendation_id"],
                                           "decision": "REJECTED", "edited_text": None}]},
                    )
                    self.assertEqual(stale.status, 409, stale.text())
                    self.assertEqual(stale.json(), {"detail": {"code": "STALE_REVISION"}})
                    self.assertEqual(cross_origin_requests, [])
                    self.assertEqual(browser_errors, [])
                    context.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "Isolated #455 API did not stop")

            # Re-open via the standard test schema helper to prove durable history readback.
            reopened = Store(database_url)
            reopened.migrate()
            try:
                saved = reopened.profile(PROFILE_ID)
                self.assertEqual(saved["version"], profile_version)
                with reopened.engine.connect() as connection:
                    rows = connection.execute(
                        select(profile_section_recommendation_revisions)
                        .where(profile_section_recommendation_revisions.c.profile_id == PROFILE_ID)
                        .order_by(profile_section_recommendation_revisions.c.version)
                    ).mappings().all()
                self.assertEqual([row["version"] for row in rows], [1, 2, 3])
                recommendations = {row["section"]: row
                                    for row in rows[-1]["recommendations"]}
                decision_id = recommendations["skills"]["recommendation_id"]
                self.assertEqual(rows[-1]["decisions"][decision_id]["edited_text_validation"],
                                 "USER_AUTHORED_UNVALIDATED")
            finally:
                reopened.engine.dispose()
