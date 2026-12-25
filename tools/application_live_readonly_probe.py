"""Run value-free application form checks on public ATS pages without interaction.

Inputs are explicit public HTTPS job URLs. The probe checks robots.txt, uses a
fresh cookie-free headless context with JavaScript disabled, and permits only
GET/HEAD requests to the exact ATS host. It never fills, clicks, uploads, or
submits a form. Results omit prompt text and applicant values.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from urllib.parse import urlsplit
import urllib.error
import urllib.request
import urllib.robotparser

from services.applications.provider_registry import providers, get_provider


USER_AGENT = "MJobsReadOnlyApplicationValidator/1.0"
NOT_PROVEN_BY_READ_ONLY = (
    "required_fields_are_complete_for_this_applicant",
    "identity_matches_this_applicant",
    "contact_information_matches_this_applicant",
    "selected_resume_is_correct_and_accepted",
    "selected_cover_letter_is_correct_and_accepted",
    "all_known_questions_have_correct_answers",
    "no_mandatory_errors_remain_after_applicant_values_are_entered",
    "no_hidden_sensitive_question_or_later_captcha_will_appear",
    "configured_automation_policy_authorizes_submission",
    "submission_was_accepted_or_completed",
)


class _SameHostRobotsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject a robots redirect before urllib issues the redirected request."""

    def __init__(self, origin_host: str):
        super().__init__()
        self.origin_host = origin_host.casefold()

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = urlsplit(newurl)
            port = target.port
        except ValueError:
            raise ValueError("ROBOTS_REDIRECT_BLOCKED") from None
        if (target.scheme != "https" or (target.hostname or "").casefold() != self.origin_host
                or target.username is not None or target.password is not None
                or port not in (None, 443)):
            raise ValueError("ROBOTS_REDIRECT_BLOCKED") from None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_robots(url: str, *, timeout: float = 15.0) -> urllib.robotparser.RobotFileParser:
    parsed = urlsplit(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    request = urllib.request.Request(robots_url, headers={"User-Agent": USER_AGENT})
    try:
        opener = urllib.request.build_opener(
            _SameHostRobotsRedirectHandler(parsed.hostname or ""))
        with opener.open(request, timeout=timeout) as response:
            final = urlsplit(response.geturl())
            if (response.status != 200 or final.scheme != "https"
                    or (final.hostname or "").casefold() != parsed.hostname.casefold()):
                raise ValueError("ROBOTS_UNAVAILABLE")
            content = response.read(512 * 1024 + 1)
    except (OSError, urllib.error.URLError, TimeoutError):
        raise ValueError("ROBOTS_UNAVAILABLE") from None
    if len(content) > 512 * 1024:
        raise ValueError("ROBOTS_TOO_LARGE")
    parser = urllib.robotparser.RobotFileParser()
    parser.set_url(robots_url)
    parser.parse(content.decode("utf-8", errors="replace").splitlines())
    if not parser.can_fetch(USER_AGENT, url):
        raise ValueError("ROBOTS_DISALLOWED")
    return parser


def _detect(url: str):
    matches = []
    for provider in providers():
        adapter = get_provider(provider)
        if adapter is None:
            continue
        try:
            normalized = adapter.normalize_route({"provider": provider, "url": url})
        except Exception:
            normalized = None
        if normalized is not None:
            matches.append((provider, adapter, normalized))
    # generic_html is an intentional catch-all and must not make an exact ATS
    # route ambiguous when one native provider has a strict host/shape match.
    native_matches = [match for match in matches if match[0] != "generic_html"]
    if len(native_matches) == 1:
        return native_matches[0]
    if native_matches:
        return None
    if len(matches) != 1:
        return None
    return matches[0]


def _public_read_request_allowed(
        method: str, url: str, origin_host: str,
        robots: urllib.robotparser.RobotFileParser) -> bool:
    parsed = urlsplit(url)
    return (method.upper() in {"GET", "HEAD"} and parsed.scheme == "https"
            and (parsed.hostname or "").casefold() == origin_host.casefold()
            and parsed.username is None and parsed.password is None
            and robots.can_fetch(USER_AGENT, url))


def probe_url(url: str, *, browser_factory=None) -> dict:
    """Detect, inspect and validate one explicit public ATS URL without actions."""
    result = {
        "requested_url": url,
        "detected_provider": None,
        "detection": "NOT_RUN",
        "analysis": {"status": "NOT_RUN", "reason": None, "field_count": None},
        "validation": {"status": "NOT_RUN", "reason": None},
        "submission": "NOT_ATTEMPTED",
        "criteria_not_proven_by_read_only_probe": list(NOT_PROVEN_BY_READ_ONLY),
        "requires_submission_to_prove": ["submission_was_accepted_or_completed"],
    }
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment):
        result["detection"] = "REJECTED_URL"
        result["analysis"]["reason"] = "PUBLIC_CLEAN_HTTPS_URL_REQUIRED"
        return result
    detected = _detect(url)
    if detected is None:
        result["detection"] = "UNSUPPORTED_OR_AMBIGUOUS"
        result["analysis"]["reason"] = "NO_UNIQUE_PROVIDER_ROUTE"
        return result
    provider, adapter, normalized = detected
    result["detected_provider"] = provider
    result["detection"] = "PASS"
    result["canonical_url"] = normalized.get("url")
    try:
        robots = _read_robots(url)
    except ValueError as exc:
        result["analysis"]["reason"] = str(exc)
        return result

    if browser_factory is None:
        from playwright.sync_api import sync_playwright
        playwright_context = sync_playwright()
    else:
        playwright_context = browser_factory()

    try:
        with playwright_context as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(
                    java_script_enabled=False,
                    accept_downloads=False,
                    service_workers="block",
                    user_agent=USER_AGENT,
                )
                context.clear_cookies()
                page = context.new_page()
                origin_host = parsed.hostname.casefold()

                def restrict_request(route):
                    if not _public_read_request_allowed(
                            route.request.method, route.request.url, origin_host, robots):
                        route.abort()
                    else:
                        route.continue_()

                context.route("**/*", restrict_request)
                response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
                final = urlsplit(page.url)
                if response is None:
                    result["analysis"]["reason"] = "PUBLIC_PAGE_NO_RESPONSE"
                    return result
                if response.status < 200 or response.status >= 400:
                    result["analysis"]["reason"] = "PUBLIC_PAGE_HTTP_ERROR"
                    return result
                if (final.scheme != "https" or (final.hostname or "").casefold() != origin_host):
                    result["analysis"]["reason"] = "PUBLIC_PAGE_REDIRECT_BLOCKED"
                    return result
                if adapter.normalize_route({"provider": provider, "url": page.url}) is None:
                    result["analysis"]["reason"] = "PUBLIC_PAGE_ROUTE_CHANGED"
                    return result
                analysis = adapter.analyze_page(page)
                if not isinstance(analysis, dict):
                    result["analysis"]["reason"] = "FORM_ANALYSIS_UNAVAILABLE"
                    return result
                result["analysis"] = {
                    "status": analysis.get("status") if analysis.get("status") in {
                        "PASS", "REVIEW_REQUIRED", "UNKNOWN", "USER_INTERVENTION_REQUIRED"
                    } else "UNKNOWN",
                    "reason": analysis.get("reason") if isinstance(analysis.get("reason"), str) else None,
                    "field_count": len(analysis.get("fields", []))
                    if isinstance(analysis.get("fields"), list) else None,
                }
                validate = getattr(adapter, "validate_page", None)
                if not callable(validate):
                    result["validation"] = {"status": "NOT_SUPPORTED", "reason": "NO_PROVIDER_VALIDATOR"}
                else:
                    validation = validate(page, analysis)
                    result["validation"] = {
                        "status": validation.get("status") if isinstance(validation, dict)
                        and validation.get("status") in {"PASS", "REVIEW_REQUIRED", "UNKNOWN"}
                        else "UNKNOWN",
                        "reason": validation.get("reason") if isinstance(validation, dict)
                        and isinstance(validation.get("reason"), str) else None,
                    }
                context.close()
            finally:
                browser.close()
    except Exception:
        # Exception strings can include URL data or page content; keep evidence fixed and safe.
        result["analysis"]["reason"] = "READ_ONLY_PROBE_FAILED"
    return result


def run_probe(urls: dict[str, str], *, browser_factory=None) -> dict:
    results = []
    for requested_provider, url in sorted(urls.items()):
        result = probe_url(url, browser_factory=browser_factory)
        result["requested_provider"] = requested_provider
        if result["detected_provider"] not in (None, requested_provider):
            result["detection"] = "PROVIDER_MISMATCH"
            result["analysis"] = {"status": "NOT_RUN", "reason": "PROVIDER_MISMATCH",
                                  "field_count": None}
            result["validation"] = {"status": "NOT_RUN", "reason": "PROVIDER_MISMATCH"}
        results.append(result)
    return {
        "schema_version": 1,
        "checked_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": "PUBLIC_READ_ONLY_GET",
        "acceptance_gap": (
            "Before this slice, application detection and validation evidence covered only "
            "practice and owned test forms; no repeatable public live-form read-only probe "
            "recorded results by provider."
        ),
        "done_definition": (
            "For each supplied public provider URL, enforce robots.txt and same-host GET/HEAD "
            "only, detect the provider, run its existing analyzer and validator without "
            "entering data or submitting, and record sanitized outcomes plus unproven criteria."
        ),
        "results": results,
        "criteria_not_proven_by_read_only_probe": list(NOT_PROVEN_BY_READ_ONLY),
        "requires_submission_to_prove": ["submission_was_accepted_or_completed"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--urls", required=True, type=Path,
                        help="JSON object mapping provider ids to public HTTPS job URLs")
    parser.add_argument("--output", required=True, type=Path,
                        help="Write sanitized JSON results to this path")
    args = parser.parse_args(argv)
    payload = json.loads(args.urls.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not payload or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in payload.items()):
        parser.error("--urls must be a non-empty JSON object of provider ids to URLs")
    result = run_probe(payload)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"results": result["results"],
                      "criteria_not_proven_by_read_only_probe":
                          result["criteria_not_proven_by_read_only_probe"],
                      "requires_submission_to_prove": result["requires_submission_to_prove"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
