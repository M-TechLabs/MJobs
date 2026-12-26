"""Crash a guest-only headless Chromium process after reading the fixture checkpoint."""
import json
import os
import signal
from pathlib import Path
import subprocess
import sys

from playwright.sync_api import Error, sync_playwright


def run():
    if not __debug__ or Path("/etc/hostname").read_text().strip() != "durability008":
        raise SystemExit("Requires disposable durability guest and assertions")
    snapshot = json.loads(subprocess.check_output(
        [sys.executable, "-m", "tools.verification.progress", "resume"]
    ))
    with sync_playwright() as api:
        browser = api.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("<p>" + snapshot["current_milestone"] + "</p>")
        assert page.inner_text("p") == "vm-009"
        session = browser.new_browser_cdp_session()
        print("headless", browser.version, "vm-009", flush=True)
        events = []
        browser.on("disconnected", lambda _: events.append("disconnected"))
        processes = session.send("SystemInfo.getProcessInfo")["processInfo"]
        pid, = [row["id"] for row in processes if row["type"] == "browser"]
        assert Path(f"/proc/{pid}/exe").resolve().is_relative_to(
            Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]).resolve()
        )
        os.kill(pid, signal.SIGKILL)
        try:
            page.wait_for_timeout(5000)
        except Error:
            pass
        assert not browser.is_connected() and events == ["disconnected"]
        print("SIGKILL disconnected")


if __name__ == "__main__":
    run()
