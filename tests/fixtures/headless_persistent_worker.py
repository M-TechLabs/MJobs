"""Test-owned worker launcher for a real headless persistent browser profile.

Wraps the public worker entry point in a fresh interpreter. It does not change
production behavior: it only asserts every Playwright launch is explicitly
headless and records the real browser process identity while the context is
live so the caller can verify that process stops before the next launch.
"""
import json
import os
import sys
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def _browser_identity(context, profile):
    from playwright.sync_api import Error as PlaywrightError

    from services.applications.browser_process import _host_identity, _read_process

    session = context.browser.new_browser_cdp_session()
    try:
        processes = session.send("SystemInfo.getProcessInfo").get("processInfo", [])
        roots = [item["id"] for item in processes if item.get("type") == "browser"]
        if (len(roots) != 1 or type(roots[0]) is not int
                or not 0 < roots[0] <= 0xFFFFFFFF):
            raise AssertionError("BROWSER_ROOT_IDENTITY_UNAVAILABLE")
    finally:
        try:
            session.detach()
        except PlaywrightError:
            pass
    current = _read_process(roots[0])
    if current is None or current[1] != "LIVE":
        raise AssertionError("BROWSER_PROCESS_NOT_LIVE")
    normalized = os.path.normcase(str(Path(profile).resolve()))
    return {
        "pid": roots[0],
        "created": current[0],
        "host": _host_identity(),
        "profile_sha256": sha256(normalized.encode()).hexdigest(),
    }


def main():
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    operation_id = config["operation_id"]
    receipt_path = Path(config["receipt_path"])
    launches = []
    result = None
    failure_type = None

    import playwright.sync_api as playwright_api

    from services.applications.browser_process import process_status

    original_manager = playwright_api.sync_playwright

    class Chromium:
        def __init__(self, chromium):
            self._chromium = chromium

        def launch_persistent_context(self, user_data_dir, **kwargs):
            if kwargs.get("headless") is not True:
                raise AssertionError("HEADLESS_LAUNCH_REQUIRED")
            context = self._chromium.launch_persistent_context(user_data_dir, **kwargs)
            try:
                identity = _browser_identity(context, user_data_dir)
                status = process_status(identity)
            except (playwright_api.Error, OSError, AssertionError,
                    ValueError, TypeError, KeyError, AttributeError):
                try:
                    context.close()
                except playwright_api.Error:
                    pass
                raise AssertionError("BROWSER_IDENTITY_UNAVAILABLE") from None
            launches.append({
                "kind": "persistent",
                "headless": True,
                "identity": identity,
                "status_at_launch": status,
            })
            return context

        def launch(self, **kwargs):
            if kwargs.get("headless") is not True:
                raise AssertionError("HEADLESS_LAUNCH_REQUIRED")
            browser = self._chromium.launch(**kwargs)
            launches.append({"kind": "ephemeral", "headless": True})
            return browser

    class Manager:
        def __enter__(self):
            self._manager = original_manager()
            playwright = self._manager.__enter__()
            return SimpleNamespace(chromium=Chromium(playwright.chromium))

        def __exit__(self, *args):
            return self._manager.__exit__(*args)

    playwright_api.sync_playwright = Manager
    try:
        from services.applications import mock_adapter
        from workers.tasks import execute_operation
        mock_adapter.sync_playwright = Manager
        result = execute_operation(operation_id)
    except BaseException as error:
        failure_type = type(error).__name__
        raise
    finally:
        receipt = {"launches": launches, "result": result}
        if failure_type is not None:
            receipt["failure_type"] = failure_type
        temporary = receipt_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(receipt, sort_keys=True), encoding="utf-8")
        temporary.replace(receipt_path)
    if isinstance(result, dict):
        print(json.dumps({"status": result.get("status")}))


if __name__ == "__main__":
    main()
