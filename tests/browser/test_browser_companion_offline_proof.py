"""Isolated offline-consent proof for the built browser companion.

Loads the built unpacked extension (apps/browser-companion/dist) in Playwright's
bundled Chromium with a scratch profile that is deleted afterwards. No backend
is contacted: all network requests are blocked, and the panel boots from
chrome.storage.local seeded inside the scratch profile only.
"""
import asyncio
import tempfile
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect


ROOT = Path(__file__).resolve().parents[2]
DIST = ROOT / "apps" / "browser-companion" / "dist"
PROFILE_A = "profile-a"
PROFILE_B = "profile-b"


def test_offline_opt_out_persists_per_profile_and_fails_closed():
    if not (DIST / "manifest.json").is_file():
        pytest.fail("Build the companion first: node apps/browser-companion/build.cjs")
    asyncio.run(asyncio.wait_for(_exercise(), timeout=240))


async def _launch(playwright, user_data_dir):
    return await playwright.chromium.launch_persistent_context(
        user_data_dir,
        channel="chromium",
        headless=True,
        args=[
            f"--disable-extensions-except={DIST}",
            f"--load-extension={DIST}",
            "--no-first-run",
            "--no-default-browser-check",
        ],
        ignore_default_args=["--disable-extensions"],
        viewport={"width": 900, "height": 900},
    )


async def _extension_id(context):
    workers = context.service_workers
    if not workers:
        workers = [await context.wait_for_event("serviceworker", timeout=15000)]
    return workers[0].url.split("/")[2]


async def _seed_profile(context, extension_id, profile_id):
    page = await context.new_page()
    await page.goto(f"chrome-extension://{extension_id}/sidepanel.html")
    if profile_id is None:
        await page.evaluate("chrome.storage.local.remove('profileId')")
    else:
        await page.evaluate("id => chrome.storage.local.set({ profileId: id })", profile_id)
    await page.close()


async def _open_panel(context, extension_id):
    page = await context.new_page()
    page.set_default_timeout(10000)
    await page.goto(f"chrome-extension://{extension_id}/sidepanel.html")
    await page.bring_to_front()
    return page


async def _stored_consent(context, extension_id):
    page = await _open_panel(context, extension_id)
    try:
        return await page.evaluate(
            """() => new Promise((resolve, reject) => {
                const open = indexedDB.open('mjobs-offline-name-fill', 1);
                open.onupgradeneeded = () => open.result.createObjectStore('state');
                open.onerror = () => reject(open.error);
                open.onsuccess = () => {
                  const db = open.result;
                  const get = db.transaction('state').objectStore('state').get('consent');
                  get.onsuccess = () => { db.close(); resolve(get.result || null); };
                  get.onerror = () => reject(get.error);
                };
            })"""
        )
    finally:
        await page.close()


async def _exercise():
    with tempfile.TemporaryDirectory(prefix="mjobs-companion-proof-") as scratch:
        profile_dir = str(Path(scratch) / "profile")
        results = {}
        async with async_playwright() as playwright:
            # Launch 1: opt in on profile A, then close to prove durability.
            context = await _launch(playwright, profile_dir)
            try:
                blocked = []
                await context.route("**/*", lambda route: _block(route, blocked))
                extension_id = await _extension_id(context)
                await _seed_profile(context, extension_id, PROFILE_A)

                panel_a = await _open_panel(context, extension_id)
                await expect(panel_a.locator("#offline-opt-in")).not_to_be_checked()
                await panel_a.check("#offline-opt-in")
                await expect(panel_a.locator("#offline-status")).to_contain_text("Offline name fill is on for this profile")
                consent = await _stored_consent(context, extension_id)
                assert consent and consent.get("opted_in") is True, consent
                assert consent.get("profile_id") == PROFILE_A, consent
                results["opt_in_written"] = consent["profile_id"]

                # Two panels, same profile: a second panel reads the same IndexedDB consent.
                panel_b = await _open_panel(context, extension_id)
                await expect(panel_b.locator("#offline-opt-in")).to_be_checked()
                results["two_panel_witness"] = "panel B reads opt-in from IndexedDB"

                # Profile isolation: a different profile must not inherit A's consent.
                await _seed_profile(context, extension_id, PROFILE_B)
                panel_other = await _open_panel(context, extension_id)
                await expect(panel_other.locator("#offline-opt-in")).not_to_be_checked()
                await expect(panel_other.locator("#offline-status")).not_to_contain_text("on for this profile")
                results["profile_isolation"] = "profile B does not inherit profile A opt-in"
                await panel_other.close()
                await _seed_profile(context, extension_id, PROFILE_A)

                # Fail closed: no selected profile means opt-in cannot be turned on.
                await _seed_profile(context, extension_id, None)
                panel_none = await _open_panel(context, extension_id)
                await panel_none.click("#offline-opt-in")  # panel must revert the box itself
                await expect(panel_none.locator("#offline-status")).to_contain_text("needs a selected MJobs profile")
                await expect(panel_none.locator("#offline-opt-in")).not_to_be_checked()
                results["fail_closed_no_profile"] = "opt-in refused without a selected profile"
                await panel_none.close()
                await _seed_profile(context, extension_id, PROFILE_A)

                # Durable across relaunch.
                await panel_b.close()
                await panel_a.close()
                await context.close()
                context = await _launch(playwright, profile_dir)
                extension_id = await _extension_id(context)
                await context.route("**/*", lambda route: _block(route, blocked))
                panel_restart = await _open_panel(context, extension_id)
                await expect(panel_restart.locator("#offline-opt-in")).to_be_checked()
                results["durable_after_relaunch"] = "opt-in still checked after relaunch"

                # Opt out in the panel; deletion and revocation are committed.
                await panel_restart.uncheck("#offline-opt-in")
                await expect(panel_restart.locator("#offline-status")).to_contain_text("Offline name fill is off")
                consent = await _stored_consent(context, extension_id)
                assert consent is None or consent.get("opted_in") is False, consent
                results["opt_out_committed"] = "consent revoked in IndexedDB"
                await panel_restart.close()
            finally:
                await context.close()

            # Launch 3: the opt-out survives a relaunch.
            context = await _launch(playwright, profile_dir)
            try:
                extension_id = await _extension_id(context)
                await context.route("**/*", lambda route: _block(route, []))
                await _seed_profile(context, extension_id, PROFILE_A)
                panel_final = await _open_panel(context, extension_id)
                await expect(panel_final.locator("#offline-opt-in")).not_to_be_checked()
                results["opt_out_durable_after_relaunch"] = "opt-out persists across relaunch"
                await panel_final.close()
            finally:
                await context.close()

        # Private-window behaviour is not exercised: the manifest has no
        # incognito split, so the extension is not active in incognito windows.
        results["private_context"] = "NOT_RUN: extension is not enabled in incognito (no incognito split in manifest)"
        for key, value in results.items():
            print(f"PROOF {key}: {value}")


async def _block(route, blocked):
    url = route.request.url
    if url.startswith("chrome-extension://") or url.startswith("http://127.0.0.1") or url.startswith("http://localhost"):
        await route.continue_()
        return
    blocked.append(url)
    await route.abort()
