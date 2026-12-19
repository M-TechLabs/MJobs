"""Real DOM contact-fill fixture; extension permission APIs are explicitly mocked."""
import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import expect, async_playwright


ROOT = Path(__file__).resolve().parents[2]
EXTENSION = ROOT / "apps" / "browser-companion"
ORIGIN = "http://127.0.0.1:12889"


def test_reviewed_contact_values_only_fill_eligible_dom_fields():
    asyncio.run(asyncio.wait_for(_exercise_contact_fill(), timeout=45))


async def _exercise_contact_fill():
    profile = {
        "id": "fixture", "name": "Synthetic Applicant", "email": "applicant@example.test",
        "contact": {"phones": ["555-0100"]},
        "facts": [{"text": "Private career fact must stay out of the page"}],
        "answers": [{"text": "Private saved answer must stay out of the page"}],
    }
    api_reads, external, errors, injections = [], [], [], []
    form = """<!doctype html><title>Owned synthetic employer form</title>
    <style>body{display:flex;gap:20px}iframe{width:460px;height:1000px}form{width:440px}</style>
    <form id="application">
      <label>Name<input id="name" autocomplete="name"></label>
      <label>Email address<input id="email" type="email" autocomplete="email"></label>
      <label>Phone<input id="tel" type="tel" autocomplete="tel"></label>
      <label>Existing email<input id="existing" type="email" autocomplete="email" value="keep@example.test"></label>
      <label>Read only email<input id="readonly" type="email" autocomplete="email" readonly></label>
      <label>Work authorization email<input id="sensitive" type="email" autocomplete="email"></label>
      <label>Emergency contact email<input id="emergency" type="email" autocomplete="email"></label>
      <label style="visibility:hidden">Email<input id="invisible" type="email" autocomplete="email"></label>
      <label style="display:none">Email<input id="hidden" type="email" autocomplete="email"></label>
      <label aria-hidden="true">Email<input id="aria-hidden" type="email" autocomplete="email"></label>
      <fieldset disabled><label>Email<input id="disabled" type="email" autocomplete="email"></label></fieldset>
      <input id="unlabeled" name="email" type="email" autocomplete="email">
      <label>Password<input id="password" type="password" autocomplete="email"></label>
      <button type="submit">Submit application</button>
    </form>
    <iframe id="companion" title="Companion fixture" src="/companion/sidepanel.html"></iframe>
    <script>
      window.fixtureEvents=[]; window.fixtureSubmits=0;
      for(const kind of ['input','change']) document.querySelector('#application').addEventListener(kind,
        event=>window.fixtureEvents.push([event.target.id,kind]));
      document.querySelector('#application').addEventListener('submit',event=>{event.preventDefault();window.fixtureSubmits+=1;});
    </script>"""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 1100, "height": 1100})
        page = await context.new_page()
        page.set_default_timeout(10000)
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def route_request(route):
            url = urlsplit(route.request.url)
            if url.netloc != urlsplit(ORIGIN).netloc:
                external.append(route.request.url)
                await route.abort()
                return
            if url.path == "/employer":
                await route.fulfill(content_type="text/html", body=form)
            elif url.path.startswith("/companion/"):
                name = url.path.removeprefix("/companion/")
                assert name in {"sidepanel.html", "sidepanel.css", "sidepanel.js", "core.js", "draft-review.js"}
                content_type = {".html": "text/html", ".css": "text/css", ".js": "application/javascript"}[Path(name).suffix]
                await route.fulfill(content_type=content_type, body=(EXTENSION / name).read_text(encoding="utf-8"))
            elif url.path.startswith("/profiles"):
                api_reads.append((route.request.method, url.path))
                assert route.request.method == "GET"
                if url.path == "/profiles":
                    body = {"profiles": [{"id": "fixture", "name": "Synthetic Applicant"}, {"id": "other", "name": "Other profile"}]}
                elif url.path.endswith("/document-library"):
                    body = {"uploaded": [], "generated": []}
                elif url.path == "/profiles/fixture":
                    body = profile
                else:
                    raise AssertionError(f"Unexpected API fixture route: {url.path}")
                await route.fulfill(content_type="application/json", body=json.dumps(body))
            else:
                raise AssertionError(f"Unexpected fixture route: {url.path}")

        await context.route("**/*", route_request)

        async def inject(_source, request):
            injections.append(request)
            target = request["target"]
            assert target["tabId"] == 7
            assert request["world"] == "ISOLATED"
            if "documentIds" in target:
                assert target["documentIds"] == ["owned-fixture-document"]
                assert "frameIds" not in target
            else:
                assert target["frameIds"] == [0]
            result = await page.evaluate("request => (0, eval)('(' + request.source + ')')(...(request.args || []))", request)
            return [{"frameId": 0, "documentId": "owned-fixture-document", "result": result}]

        await context.expose_binding("fixtureInject", inject)
        await context.add_init_script("""
            const local={}, session={};
            window.fixtureStorage={local,session};
            const storage=target=>({get:async key=>({[key]:target[key]}),set:async values=>Object.assign(target,values),
              remove:async key=>{delete target[key];}});
            window.chrome={permissions:{request:async()=>true},
              storage:{local:storage(local),session:storage(session)},
              tabs:{query:async()=>[{id:7,url:'http://127.0.0.1:12889/employer'}]},
              scripting:{executeScript:async options=>window.fixtureInject({target:options.target,world:options.world,
                args:options.args,source:options.func.toString()})}};
        """)
        try:
            await page.goto(ORIGIN + "/employer", wait_until="domcontentloaded")
            panel = page.frame_locator("#companion")
            assert api_reads == []
            assert injections == []
            await panel.get_by_label("MJobs API origin", exact=True).fill(ORIGIN)
            await panel.get_by_role("button", name="Connect", exact=True).click()
            await panel.get_by_label("Career profile", exact=True).select_option("fixture")
            await expect(panel.locator("#materials-summary")).to_contain_text("0 uploaded")
            assert ("GET", "/profiles/fixture") not in api_reads
            await panel.get_by_role("button", name="Load profile contact details", exact=True).click()
            await expect(panel.get_by_label("Email", exact=True)).to_have_value("applicant@example.test")
            await panel.get_by_label("Full name", exact=True).fill("Reviewed Applicant")
            await panel.get_by_role("button", name="Fill selected blank fields on this page", exact=True).click()
            await expect(panel.locator("#autofill-status")).to_contain_text("Choose at least one")
            assert injections == []
            await panel.locator("#use-name").check()
            await panel.locator("#use-email").check()
            await panel.get_by_role("button", name="Fill selected blank fields on this page", exact=True).click()
            await expect(panel.locator("#autofill-status")).to_contain_text("Filled 2 blank contact fields")
            await expect(page.locator("#name")).to_have_value("Reviewed Applicant")
            await expect(page.locator("#email")).to_have_value("applicant@example.test")
            await expect(page.locator("#existing")).to_have_value("keep@example.test")
            for field in ("tel", "readonly", "sensitive", "emergency", "invisible", "hidden", "aria-hidden", "disabled", "unlabeled", "password"):
                await expect(page.locator("#" + field)).to_have_value("")
            assert await page.evaluate("window.fixtureEvents") == [["name", "input"], ["name", "change"], ["email", "input"], ["email", "change"]]
            assert await page.evaluate("window.fixtureSubmits") == 0
            assert len(injections) == 2
            assert injections[0].get("args") is None
            assert injections[1]["args"][0] == {"name": "Reviewed Applicant", "email": "applicant@example.test"}
            assert "Private" not in json.dumps(injections)
            companion_frame = page.frame(url=ORIGIN + "/companion/sidepanel.html")
            stored = await companion_frame.evaluate("window.fixtureStorage")
            assert stored == {"local": {"backendOrigin": ORIGIN, "profileId": "fixture"}, "session": {}}
            await panel.get_by_label("Career profile", exact=True).select_option("other")
            await expect(panel.locator("#autofill-fields")).to_be_hidden()
            await expect(panel.get_by_label("Email", exact=True)).to_have_value("")
            assert external == []
            assert errors == []
        finally:
            await context.close()
            await browser.close()
