"""Render the tracked Career Ledger dashboard/jobs design mockups.

Bounded local-only review helper: opens the tracked static mockup HTML files
with non-loopback HTTP(S) requests aborted, captures the listed viewport
states, and fails on horizontal overflow or page errors. Output defaults to
the tracked screenshots folder; pass --out to write to a new directory without
overwriting the committed mockup captures.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent

CAPTURES = [
    ("dashboard", "default", "dashboard"),
    ("dashboard", "no-profile", "dashboard-no-profile"),
    ("dashboard", "setup-zero", "dashboard-setup-0-of-10"),
    ("dashboard", "blocked", "dashboard-setup-blocked"),
    ("dashboard", "degraded", "dashboard-services-degraded"),
    ("dashboard", "more-active", "dashboard-more-active"),
    ("dashboard", "setup-zero", "dashboard-setup-expand"),
    ("dashboard", "default&theme=dark", "dashboard-dark"),
    ("jobs", "default", "jobs"),
    ("jobs", "detail", "jobs-detail"),
    ("jobs", "empty", "jobs-empty"),
    ("jobs", "loading", "jobs-loading"),
    ("jobs", "source-error", "jobs-source-stale"),
    ("jobs", "degraded", "jobs-services-degraded"),
    ("jobs", "input-error", "jobs-invalid-search"),
    ("jobs", "long-data", "jobs-long-data"),
    ("jobs", "default&theme=dark", "jobs-dark"),
]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--out",
        default=str(ROOT / "screenshots"),
        help="Output directory for captured screenshots",
    )
    args = parser.parse_args()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    configured_chrome = os.environ.get("CHROME_PATH")
    chrome = configured_chrome or r"C:\Program Files\Google\Chrome\Application\chrome.exe"

    errors: list[str] = []
    with sync_playwright() as playwright:
        launch_kwargs: dict = {"headless": True, "args": ["--no-sandbox"]}
        if Path(chrome).is_file():
            launch_kwargs["executable_path"] = chrome
        browser = playwright.chromium.launch(**launch_kwargs)
        try:
            for file, state, name in CAPTURES:
                for view, width, height in [("desktop", 1440, 900), ("mobile", 390, 844)]:
                    page = browser.new_page(
                        viewport={"width": width, "height": height},
                        device_scale_factor=1,
                    )
                    page.route("https://**/*", lambda route: route.abort())
                    page.route("http://**/*", lambda route: route.abort())
                    page_errors: list[str] = []
                    page.on("pageerror", lambda error, bucket=page_errors: bucket.append(str(error)))
                    url = (ROOT / f"{file}.html").as_uri() + "?state=" + state
                    page.goto(url, wait_until="networkidle")
                    page.screenshot(path=str(out / f"{name}-{view}.png"))
                    if file == "dashboard" and state == "setup-zero":
                        page.locator("#continue-setup").click()
                        page.screenshot(path=str(out / f"dashboard-setup-expanded-{view}.png"))
                        if view == "desktop":
                            page.screenshot(
                                path=str(out / "dashboard-setup-expanded-full.png"),
                                full_page=True,
                            )
                    if file == "dashboard" and state == "more-active":
                        page.locator(
                            "#more-open" if view == "mobile" else "#more-open-desktop"
                        ).click()
                        page.screenshot(path=str(out / f"dashboard-more-sheet-{view}.png"))
                    dims = page.evaluate(
                        "({width: innerWidth, height: innerHeight, "
                        "scrollWidth: document.documentElement.scrollWidth, "
                        "bodyWidth: document.body.scrollWidth})"
                    )
                    if dims["scrollWidth"] > width or dims["bodyWidth"] > width:
                        errors.append(f"{name}-{view} overflow {dims}")
                    if page_errors:
                        errors.append(f"{name}-{view} JS {page_errors}")
                    print(f"{name}-{view}: {dims}")
                    page.close()
        finally:
            browser.close()
    if errors:
        raise SystemExit("\n".join(errors))


if __name__ == "__main__":
    main()
