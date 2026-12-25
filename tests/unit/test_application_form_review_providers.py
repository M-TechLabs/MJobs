from collections.abc import Mapping
import json
from pathlib import Path
import re
import unittest
import unicodedata
from unittest.mock import patch

from services.applications import form_review_providers
from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)
from services.applications.adapters.workday_forms import WORKDAY_FORM_CAPABILITIES
from services.applications.workday_dynamic_review import validate_workday_dynamic_review


_MAIN_TAXONOMY = json.loads(
    (Path(__file__).resolve().parents[2] / "contracts"
     / "semantic_field_taxonomy.v1.json").read_text(encoding="utf-8")
)
_MAIN_NORMALIZE = re.compile(r"[^a-z0-9]+")
_MAIN_COMBINING_MARKS = re.compile(r"[\u0300-\u036f]")
_MAIN_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])|([A-Z]+)([A-Z][a-z])")
_MAIN_SOURCES = (
    "labels", "label", "name", "id", "placeholder", "aria_label", "ariaLabel",
    "nearby_text", "nearbyText", "section_heading", "sectionHeading",
    "fieldset_legend", "fieldsetLegend",
)
_MAIN_CONTEXT_KEYS = ("nearby_text", "section_heading", "fieldset_legend")
_MAIN_CREDENTIAL = re.compile(
    _MAIN_TAXONOMY["context_safety"]["credential_pattern"], re.IGNORECASE)
_MAIN_SENSITIVE = re.compile(
    _MAIN_TAXONOMY["context_safety"]["sensitive_pattern"], re.IGNORECASE)
_MAIN_CREDENTIAL_TYPES = frozenset(
    value.lower()
    for value in _MAIN_TAXONOMY["context_safety"]["credential_input_types"]
)


def _main_normalize(value):
    value = _MAIN_COMBINING_MARKS.sub(
        "", unicodedata.normalize("NFKD", value))
    return _MAIN_NORMALIZE.sub(" ", value.lower()).strip()


def _main_split_camel(match):
    first = match.group(1) or match.group(3)
    second = match.group(2) or match.group(4)
    return f"{first} {second}"


_MAIN_FIELDS = {
    item["id"]: {
        "id": item["id"],
        "classification": item["classification"],
        "aliases": tuple(_main_normalize(alias) for alias in item["aliases"]),
    }
    for item in _MAIN_TAXONOMY["fields"]
}
_MAIN_SENSITIVE_ALIASES = tuple(sorted({
    alias
    for item in _MAIN_FIELDS.values()
    if item["classification"] == "sensitive"
    for alias in item["aliases"]
    if alias
}))


def _main_metadata_values(metadata):
    values = []
    for source in _MAIN_SOURCES:
        value = metadata.get(source)
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, (list, tuple)):
            values.extend(item for item in value if isinstance(item, str))
    return values


def _main_context_sensitivity(metadata):
    """Frozen copy of main's pre-redesign semantic_context_sensitivity."""
    if (not isinstance(metadata, Mapping)
            or metadata.get("unsafe_text_context") is True
            or metadata.get("unsafeTextContext") is True
            or metadata.get("ambiguous") is True):
        return "UNKNOWN"
    declared = metadata.get("sensitivity", "STANDARD")
    if not isinstance(declared, str) or declared not in {
            "STANDARD", "SENSITIVE", "CREDENTIAL"}:
        return "UNKNOWN"
    if declared == "CREDENTIAL" or any(
        isinstance(metadata.get(key), str)
        and metadata[key].strip().lower() in _MAIN_CREDENTIAL_TYPES
        for key in ("input_type", "inputType", "type")
    ):
        return "CREDENTIAL"
    values = _main_metadata_values(metadata)
    options = metadata.get("options", [])
    if not isinstance(options, (list, tuple)):
        return "UNKNOWN"
    for option in options:
        if isinstance(option, str):
            values.append(option)
        elif isinstance(option, Mapping) and isinstance(option.get("label"), str):
            values.append(option["label"])
        else:
            return "UNKNOWN"
    if any(len(value) > 500 for value in values):
        return "UNKNOWN"
    text = _main_normalize(
        _MAIN_CAMEL_BOUNDARY.sub(_main_split_camel, " ".join(values)))
    if _MAIN_CREDENTIAL.search(text):
        return "CREDENTIAL"
    if declared == "SENSITIVE" or _MAIN_SENSITIVE.search(text):
        return "SENSITIVE"
    return "STANDARD"


def _main_alias_in_context(metadata):
    """Frozen copy of main's metadata_contains_sensitive_taxonomy_alias."""
    if not isinstance(metadata, Mapping):
        return False
    values = list(_main_metadata_values(metadata))
    options = metadata.get("options", [])
    if isinstance(options, (list, tuple)):
        for option in options:
            if isinstance(option, str):
                values.append(option)
            elif isinstance(option, Mapping) and isinstance(option.get("label"), str):
                values.append(option["label"])
    for value in values:
        if not isinstance(value, str):
            continue
        text = _main_normalize(
            _MAIN_CAMEL_BOUNDARY.sub(_main_split_camel, value))
        padded = f" {text} "
        if any(f" {alias} " in padded for alias in _MAIN_SENSITIVE_ALIASES):
            return True
    return False


def _main_map_semantic_field(metadata):
    """Frozen copy of main's pre-redesign map_semantic_field."""
    sensitivity = _main_context_sensitivity(metadata)
    if sensitivity not in {"STANDARD", "SENSITIVE"}:
        return None
    matches = set()
    for value in _main_metadata_values(metadata):
        text = _main_normalize(value)
        if not text:
            continue
        padded = f" {text} "
        candidates = []
        for item in _MAIN_FIELDS.values():
            for alias in item["aliases"]:
                needle = f" {alias} "
                start = padded.find(needle)
                while start >= 0:
                    candidates.append((
                        item["id"], start + 1, start + len(needle) - 1))
                    start = padded.find(needle, start + 1)
        furthest_start, furthest_end = -1, -1
        for field_id, start, end in sorted(
                candidates, key=lambda span: (span[1], -span[2])):
            if end > furthest_end or (
                    start == furthest_start and end == furthest_end):
                matches.add(field_id)
            if end > furthest_end:
                furthest_start, furthest_end = start, end
    if len(matches) != 1:
        return None
    field = _MAIN_FIELDS[next(iter(matches))]
    if sensitivity == "SENSITIVE" and field["classification"] != "sensitive":
        return None
    return field


def _main_legacy_sensitivity(field):
    sensitivity = _main_context_sensitivity(field)
    semantic = _main_map_semantic_field(field)
    if (sensitivity == "STANDARD" and semantic
            and semantic["classification"] == "sensitive"):
        sensitivity = "SENSITIVE"
    return sensitivity


def _main_combine_sensitivity(*values):
    if "UNKNOWN" in values:
        return "UNKNOWN"
    if "CREDENTIAL" in values:
        return "CREDENTIAL"
    if "SENSITIVE" in values:
        return "SENSITIVE"
    return "STANDARD"


def _main_merged_sensitivity(field):
    """Frozen copy of main's monotonic merged sensitivity for one field."""
    semantic = _main_map_semantic_field(field)
    sensitivity = _main_context_sensitivity(field)
    if (sensitivity == "STANDARD" and semantic
            and semantic["classification"] == "sensitive"):
        sensitivity = "SENSITIVE"
    base = {key: value for key, value in field.items()
            if key not in _MAIN_CONTEXT_KEYS}
    base_sensitivity = _main_legacy_sensitivity(base)
    context = {"input_type": field.get("input_type")}
    context.update({key: field.get(key) for key in _MAIN_CONTEXT_KEYS
                    if field.get(key) is not None})
    context_sensitivity = _main_legacy_sensitivity(context)
    if _main_alias_in_context(context):
        context_sensitivity = _main_combine_sensitivity(
            context_sensitivity, "SENSITIVE")
    return _main_combine_sensitivity(
        sensitivity, base_sensitivity, context_sensitivity)


def _main_review_reason(metadata):
    sensitivity = _main_merged_sensitivity(metadata)
    if sensitivity == "CREDENTIAL":
        return "CREDENTIAL_FIELD"
    if sensitivity == "SENSITIVE":
        return "SENSITIVE_FIELD"
    return None


class ApplicationFormReviewProvidersTests(unittest.TestCase):
    greenhouse_route = "https://job-boards.greenhouse.io/example/jobs/1234"
    lever_route = "https://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000"
    recruitee_route = "https://example.recruitee.com/o/software-engineer"
    workday_route = (
        "https://example.wd5.myworkdayjobs.com/en-US/Careers/job/Engineer_R123"
    )

    def test_normalizes_supported_routes_with_existing_adapters(self):
        self.assertEqual(normalize_application_route("GREENHOUSE", self.greenhouse_route), {
            "provider": "greenhouse",
            "tenant": "example",
            "requisition": "1234",
            "url": "https://boards.greenhouse.io/example/jobs/1234",
        })
        self.assertEqual(normalize_application_route("lever", self.lever_route), {
            "provider": "lever",
            "tenant": "example",
            "requisition": "123e4567-e89b-12d3-a456-426614174000",
            "url": self.lever_route,
        })

    def test_normalizes_recruitee_route_through_provider_registry(self):
        self.assertEqual(normalize_application_route("Recruitee", self.recruitee_route), {
            "provider": "recruitee",
            "tenant": "example",
            "requisition": "software-engineer",
            "url": self.recruitee_route,
        })

    def test_dispatches_recruitee_form_review_and_fails_closed_for_custom_fields(self):
        analyzed = analyze_application_form(
            "recruitee",
            '<form><label for="email">Email address</label>'
            '<input id="email" name="email" type="email" value="PRIVATE_VALUE"></form>',
            route_url=self.recruitee_route,
        )
        review_required = analyze_application_form(
            "recruitee",
            '<form><label for="q">Describe your experience</label>'
            '<textarea id="q" name="custom_question">PRIVATE_ANSWER</textarea></form>',
            route_url=self.recruitee_route,
        )

        self.assertEqual(analyzed, {
            "status": "ANALYZED", "reason": None,
            "fields": [{"id": "email", "name": "email", "type": "email",
                        "required": False, "review_reason": None}],
        })
        self.assertNotIn("PRIVATE_VALUE", json.dumps(analyzed))
        self.assertEqual(review_required["status"], "REVIEW_REQUIRED")
        self.assertEqual(review_required["fields"][0]["review_reason"], "UNKNOWN_QUESTION")
        self.assertNotIn("PRIVATE_ANSWER", json.dumps(review_required))

    def test_recruitee_dispatch_requires_review_for_prompt_not_in_its_allowlist(self):
        report = analyze_application_form(
            "recruitee",
            '<form><label for="phone_type">Phone type</label>'
            '<input id="phone_type" name="phone_type" type="text"></form>',
            route_url=self.recruitee_route,
        )

        self.assertEqual(report, {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "phone_type", "name": "phone_type", "type": "text",
                "required": False, "review_reason": "UNKNOWN_QUESTION",
            }],
        })

    def test_analyzes_greenhouse_html_without_returning_values_or_page_text(self):
        html = (
            '<form><label for="email">Email address</label>'
            '<input id="email" name="email" type="email" required value="PRIVATE_VALUE">'
            '</form>'
        )

        report = analyze_application_form("greenhouse", html, route_url=self.greenhouse_route)

        self.assertEqual(report, {
            "status": "ANALYZED", "reason": None,
            "fields": [{"id": "email", "name": "email", "type": "email",
                        "required": True, "review_reason": None}],
        })
        self.assertNotIn("PRIVATE_VALUE", json.dumps(report))
        self.assertNotIn("Email address", json.dumps(report))

    def test_static_context_sources_promote_review_for_static_providers(self):
        routes = (
            ("greenhouse", self.greenhouse_route),
            ("lever", self.lever_route),
            ("recruitee", self.recruitee_route),
            ("ashby", "https://jobs.ashbyhq.com/fixture/engineering-123"),
            ("icims", "https://careers-example.icims.com/jobs/6534/hr-it-project-manager/job"),
        )
        snippets = (
            ("heading", "<section><h2>Social Security number</h2>", "</section>",
             "Social Security number"),
            ("legend", "<fieldset><legend>Work authorization</legend>", "</fieldset>",
             "Work authorization"),
            ("nearby", "<p>Candidate password</p>", "", "Candidate password"),
        )
        for provider, route_url in routes:
            for source, prefix, suffix, marker in snippets:
                with self.subTest(provider=provider, source=source):
                    html = (
                        f"<form>{prefix}"
                        '<input id="email" name="email" type="text">'
                        f"{suffix}</form>"
                    )
                    report = analyze_application_form(
                        provider, html, route_url=route_url,
                    )
                    self.assertEqual(report["status"], "REVIEW_REQUIRED")
                    self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                    expected_reason = (
                        "CREDENTIAL_FIELD" if source == "nearby" else "SENSITIVE_FIELD"
                    )
                    self.assertEqual(report["fields"][0]["review_reason"],
                                     expected_reason)
                    self.assertNotIn(marker, json.dumps(report))

    def test_split_sensitive_context_stays_flagged_across_static_providers(self):
        routes = (
            ("greenhouse", self.greenhouse_route),
            ("lever", self.lever_route),
            ("recruitee", self.recruitee_route),
            ("ashby", "https://jobs.ashbyhq.com/fixture/engineering-123"),
            ("icims", "https://careers-example.icims.com/jobs/6534/hr-it-project-manager/job"),
            ("generic_html", "https://careers.example/jobs/42"),
        )
        contexts = (
            ("password", "CREDENTIAL_FIELD"),
            ("pass word", "CREDENTIAL_FIELD"),
            ("pass<!-- x -->word", "CREDENTIAL_FIELD"),
            ("Pass<br>word", "CREDENTIAL_FIELD"),
            ("SSN", "SENSITIVE_FIELD"),
            ("S SN", "SENSITIVE_FIELD"),
            ("S<!-- x -->SN", "SENSITIVE_FIELD"),
            ("S<br>SN", "SENSITIVE_FIELD"),
        )
        sources = (
            ("nearby", "<p>{context}</p>{control}"),
            ("heading", "<section><h2>{context}</h2>{control}</section>"),
            ("legend", "<fieldset><legend>{context}</legend>{control}</fieldset>"),
        )
        for provider, route_url in routes:
            for context, expected_reason in contexts:
                for source, wrapper in sources:
                    with self.subTest(provider=provider, context=context, source=source):
                        control = '<input id="q" name="q" type="text">'
                        html = "<form>" + wrapper.format(
                            context=context, control=control,
                        ) + "</form>"
                        report = analyze_application_form(
                            provider, html, route_url=route_url,
                        )
                        self.assertEqual(report["status"], "REVIEW_REQUIRED")
                        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                        self.assertEqual(report["fields"][0]["review_reason"],
                                         expected_reason)
                        self.assertNotIn(context, json.dumps(report))

    def test_any_boundary_depth_and_taxonomy_aliases_stay_flagged_across_providers(self):
        routes = (
            ("greenhouse", self.greenhouse_route),
            ("lever", self.lever_route),
            ("recruitee", self.recruitee_route),
            ("ashby", "https://jobs.ashbyhq.com/fixture/engineering-123"),
            ("icims",
             "https://careers-example.icims.com/jobs/6534/hr-it-project-manager/job"),
            ("generic_html", "https://careers.example/jobs/42"),
        )
        contexts = (
            ("pas<br>sw<br>ord", "CREDENTIAL_FIELD"),
            ("p<!-- a -->a<br>s<span>s</span>w<!-- b -->ord",
             "CREDENTIAL_FIELD"),
            ("api<!-- x --><br>key", "CREDENTIAL_FIELD"),
            ("s<!-- x -->s<!-- x -->n", "SENSITIVE_FIELD"),
            ("s<br>s<br>n", "SENSITIVE_FIELD"),
            ("so<br>cial<!-- x --> se<br>curity num<br>ber",
             "SENSITIVE_FIELD"),
            ("da<br>te of<br>bi<br>rth", "SENSITIVE_FIELD"),
            ("tra<br>vel", "SENSITIVE_FIELD"),
            ("tr<!-- x -->a<br>vel", "SENSITIVE_FIELD"),
            ("res<br>ume", "SENSITIVE_FIELD"),
            ("upload re<br>sum<br>e", "SENSITIVE_FIELD"),
            ("will<br>ing to tr<!-- x -->avel", "SENSITIVE_FIELD"),
            ("cover<br> letter", "SENSITIVE_FIELD"),
        )
        sources = (
            ("nearby", "<p>{context}</p>{control}"),
            ("heading", "<section><h2>{context}</h2>{control}</section>"),
            ("legend",
             "<fieldset><legend>{context}</legend>{control}</fieldset>"),
            ("label", '<label for="q">{context}</label>{control}'),
        )
        for provider, route_url in routes:
            for context, expected_reason in contexts:
                for source, wrapper in sources:
                    with self.subTest(provider=provider, context=context,
                                      source=source):
                        control = '<input id="q" name="q" type="text">'
                        html = "<form>" + wrapper.format(
                            context=context, control=control) + "</form>"
                        report = analyze_application_form(
                            provider, html, route_url=route_url)
                        self.assertEqual(report["status"], "REVIEW_REQUIRED")
                        self.assertEqual(report["reason"],
                                         "FORM_REQUIRES_HUMAN_REVIEW")
                        self.assertEqual(report["fields"][0]["review_reason"],
                                         expected_reason)
                        self.assertNotIn(context, json.dumps(report))

    def test_classification_is_never_weaker_than_main_across_static_providers(self):
        routes = (
            ("greenhouse", self.greenhouse_route),
            ("lever", self.lever_route),
            ("recruitee", self.recruitee_route),
            ("ashby", "https://jobs.ashbyhq.com/fixture/engineering-123"),
            ("icims",
             "https://careers-example.icims.com/jobs/6534/hr-it-project-manager/job"),
            ("generic_html", "https://careers.example/jobs/42"),
        )
        sensitive_aliases = sorted({
            alias
            for item in _MAIN_TAXONOMY["fields"]
            if item["classification"] == "sensitive"
            for alias in item["aliases"]
        })
        terms = tuple(dict.fromkeys((
            "password", "passcode", "credential", "api key", "apikey", "token",
            "cookie", "secret", "private key", "race", "ethnicity", "gender",
            "sex", "sexual orientation", "disability", "veteran", "religion",
            "date of birth", "birth date", "social security number",
            "social security", "ssn", "national id", "national origin", "age",
            "marital", "citizenship", "citizen", "work authorization",
            "eligible to work", "right to work", "visa", "sponsorship",
            "criminal", "conviction", "felony", "salary expectation",
            "salary expectations", "conflict of interest",
            *sensitive_aliases,
        )))
        sources = (
            ("label",
             lambda term: (
                 f'<form><label for="q">{term}</label>'
                 '<input id="q" name="q" type="text"></form>',
                 {"labels": [term], "name": "q", "id": "q",
                  "input_type": "text"},
             )),
            ("name",
             lambda term: (
                 f'<form><input id="q" name="{term.replace(" ", "_")}" '
                 'type="text"></form>',
                 {"name": term.replace(" ", "_"), "id": "q",
                  "input_type": "text"},
             )),
            ("heading",
             lambda term: (
                 f'<form><section><h2>{term}</h2>'
                 '<input id="q" name="q" type="text"></section></form>',
                 {"name": "q", "id": "q", "input_type": "text",
                  "section_heading": term},
             )),
            ("legend",
             lambda term: (
                 f'<form><fieldset><legend>{term}</legend>'
                 '<input id="q" name="q" type="text"></fieldset></form>',
                 {"name": "q", "id": "q", "input_type": "text",
                  "fieldset_legend": term},
             )),
            ("nearby",
             lambda term: (
                 f'<form><p>{term}</p>'
                 '<input id="q" name="q" type="text"></form>',
                 {"name": "q", "id": "q", "input_type": "text",
                  "nearby_text": term},
             )),
            ("options",
             lambda term: (
                 f'<form><select id="q" name="q">'
                 f'<option>{term}</option></select></form>',
                 {"tag": "select", "name": "q", "id": "q",
                  "input_type": "select", "options": [term]},
             )),
        )
        label_flagged_terms = set()
        for provider, route_url in routes:
            for term in terms:
                for source, build in sources:
                    if source == "options" and provider == "generic_html":
                        # Main's generic HTML parser never extracts option
                        # labels, so it does not flag option-only cases there.
                        continue
                    html, metadata = build(term)
                    baseline = _main_review_reason(metadata)
                    if baseline not in {"CREDENTIAL_FIELD", "SENSITIVE_FIELD"}:
                        continue
                    if source == "label":
                        label_flagged_terms.add(term)
                    with self.subTest(provider=provider, term=term,
                                      source=source, baseline=baseline):
                        report = analyze_application_form(
                            provider, html, route_url=route_url)
                        self.assertEqual(report["status"], "REVIEW_REQUIRED")
                        self.assertEqual(report["reason"],
                                         "FORM_REQUIRES_HUMAN_REVIEW")
                        self.assertEqual(report["fields"][0]["review_reason"],
                                         baseline)
                        if source != "name":
                            self.assertNotIn(term, json.dumps(report))
        # Every sensitive term and taxonomy alias must be flagged by the main
        # oracle in the label source.
        self.assertEqual(label_flagged_terms, set(terms))

        legacy_heading_cases = (
            (
                '<form><h2>Social Security number</h2>'
                '<input id="first" name="first" type="text">'
                '<h2>Contact details</h2>'
                '<input id="second" name="second" type="text"></form>',
                ("first", "second"),
            ),
            (
                '<form><input id="before" name="before" type="text">'
                '<h2>Social Security number</h2>'
                '<input id="after" name="after" type="text"></form>',
                ("before", "after"),
            ),
        )
        for provider, route_url in routes:
            for markup, sensitive_ids in legacy_heading_cases:
                with self.subTest(provider=provider, markup=markup[:80]):
                    report = analyze_application_form(
                        provider, markup, route_url=route_url)
                    by_id = {field["id"]: field for field in report["fields"]}
                    for field_id in sensitive_ids:
                        self.assertEqual(
                            by_id[field_id]["review_reason"],
                            "SENSITIVE_FIELD",
                        )

    def test_context_alias_conflict_cannot_demote_sensitive_provider_field(self):
        html = (
            '<form><label for="q1">Willing to travel</label>'
            '<p>Contact email</p>'
            '<input id="q1" name="q1" type="text"></form>'
        )
        routes = (
            ("greenhouse", self.greenhouse_route),
            ("lever", self.lever_route),
            ("recruitee", self.recruitee_route),
            ("ashby", "https://jobs.ashbyhq.com/fixture/engineering-123"),
            ("icims", "https://careers-example.icims.com/jobs/6534/hr-it-project-manager/job"),
            ("generic_html", "https://careers.example/jobs/42"),
        )
        for provider, route_url in routes:
            with self.subTest(provider=provider):
                report = analyze_application_form(
                    provider, html, route_url=route_url,
                )
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                self.assertEqual(report["fields"][0]["review_reason"],
                                 "SENSITIVE_FIELD")
                self.assertNotIn("Contact email", json.dumps(report))

    def test_analyzes_lever_markup_into_the_same_value_free_report_shape(self):
        markup = (
            '<form><label for="name">Full name</label>'
            '<input id="name" name="full_name" type="text" value="PRIVATE_VALUE">'
            '</form>'
        )

        report = analyze_application_form("lever", markup, route_url=self.lever_route)

        self.assertEqual(report, {
            "status": "ANALYZED", "reason": None,
            "fields": [{"id": "name", "name": "full_name", "type": "text",
                        "required": False, "review_reason": None}],
        })
        self.assertNotIn("PRIVATE_VALUE", json.dumps(report))
        self.assertNotIn("Full name", json.dumps(report))

    def test_workday_dispatch_calls_its_own_local_html_analyzer(self):
        html = '<form><input id="email" name="email" type="email" required></form>'
        with patch.object(
                form_review_providers, "analyze_workday_form_html",
                wraps=form_review_providers.analyze_workday_form_html) as analyzer:
            report = analyze_application_form("workday", html, route_url=self.workday_route)

        analyzer.assert_called_once_with(html)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED")

    def test_workday_required_blank_label_projects_distinct_safe_review_reason(self):
        for label in ("", "   "):
            with self.subTest(label=label):
                report = analyze_application_form(
                    "workday",
                    f'<form><input id="custom-question-1" name="custom_question" '
                    f'type="text" required aria-label="{label}" '
                    'data-workday-conditional="false" data-workday-repeatable="false"></form>',
                    route_url=self.workday_route,
                )
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "MANUAL_REVIEW_REQUIRED")
                self.assertEqual(report["fields"][0]["review_reason"],
                                 "UNLABELED_REQUIRED_FIELD")
                self.assertNotIn("value", report["fields"][0])
                self.assertNotIn("answer", report["fields"][0])
                self.assertNotIn("aria-label", json.dumps(report))
                self.assertFalse(WORKDAY_FORM_CAPABILITIES["autofill"])
                self.assertFalse(WORKDAY_FORM_CAPABILITIES["submission"])

    def test_workday_projects_visible_metadata_and_never_returns_control_values(self):
        html = (
            '<form><label for="email">Email address</label>'
            '<input id="email" name="email" type="email" required value="PRIVATE_INPUT">'
            '<label for="country">Country</label><select id="country" name="country">'
            '<option value="private-option" selected>PRIVATE_SELECTED</option></select>'
            '<label for="note">Additional details</label>'
            '<textarea id="note" name="note">PRIVATE_ANSWER</textarea></form>'
        )

        report = analyze_application_form("workday", html, route_url=self.workday_route)

        self.assertEqual({key: report[key] for key in ("status", "reason", "fields")}, {
            "status": "REVIEW_REQUIRED", "reason": "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED",
            "fields": [
                {"id": "email", "name": "email", "type": "email", "required": True,
                 "review_reason": "UNKNOWN_QUESTION"},
                {"id": "country", "name": "country", "type": "select", "required": False,
                 "review_reason": "UNKNOWN_QUESTION"},
                {"id": "note", "name": "note", "type": "textarea", "required": False,
                 "review_reason": "UNKNOWN_QUESTION"},
            ],
        })
        self.assertEqual(set(report), {"status", "reason", "fields", "dynamic_review"})
        self.assertEqual(validate_workday_dynamic_review(report["dynamic_review"]),
                         report["dynamic_review"])
        serialized = json.dumps(report)
        for secret in ("PRIVATE_INPUT", "private-option", "PRIVATE_SELECTED", "PRIVATE_ANSWER",
                       "Email address", "Additional details"):
            self.assertNotIn(secret, serialized)

    def test_workday_conditional_repeated_sensitive_and_unknown_semantics_fail_closed(self):
        html = (
            '<form><label for="country">Country</label>'
            '<select id="country" name="country" data-workday-conditional="false" '
            'data-workday-repeatable="false"></select>'
            '<label for="region">Region</label><input id="region" name="region" '
            'data-workday-conditional="true" data-workday-conditional-on="country" '
            'data-workday-repeatable="false">'
            '<label for="employer">Employer</label><input id="employer" name="employer" '
            'data-workday-conditional="false" data-workday-repeatable="true" '
            'data-workday-repeatable-group="experience">'
            '<label for="ssn">Social Security number</label><input id="ssn" name="ssn">'
            '<label for="custom">Custom item</label><input id="custom" name="custom" '
            'type="workday-widget"></form>'
        )

        report = analyze_application_form("workday", html, route_url=self.workday_route)

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        reasons = {field["id"]: field["review_reason"] for field in report["fields"]}
        self.assertEqual(reasons["region"], "UNKNOWN_QUESTION")
        self.assertEqual(reasons["employer"], "UNKNOWN_QUESTION")
        self.assertEqual(reasons["ssn"], "SENSITIVE_FIELD")
        self.assertEqual(reasons["custom"], "UNSUPPORTED_FIELD_TYPE")
        self.assertNotIn("Social Security number", json.dumps(report))

    def test_workday_unobserved_dynamic_semantics_and_malformed_markup_review(self):
        no_dynamic_evidence = analyze_application_form(
            "workday", '<form><input id="email" name="email" type="email"></form>',
            route_url=self.workday_route,
        )
        malformed = analyze_application_form("workday", "<form><input", route_url=self.workday_route)
        missing = analyze_application_form("workday", "<div>not a form</div>",
                                           route_url=self.workday_route)
        self.assertEqual(no_dynamic_evidence["fields"][0]["review_reason"], "UNKNOWN_QUESTION")
        self.assertEqual(malformed["status"], "REVIEW_REQUIRED")
        self.assertEqual(missing["reason"], "NO_FORM")
        self.assertEqual(missing["fields"], [])

    def test_lever_requiredness_is_known_only_when_static_markup_states_it(self):
        report = analyze_application_form(
            "lever",
            '<form><input id="email" name="email" type="email" required>'
            '<input id="phone" name="phone" type="tel" aria-required="true">'
            '<input id="first-name" name="first_name" aria-required="false">'
            '<input id="website" name="website"></form>',
            route_url=self.lever_route,
        )

        self.assertEqual(report["status"], "ANALYZED")
        self.assertEqual([field["required"] for field in report["fields"]],
                         [True, True, False, False])

    def test_unknown_custom_lever_prompts_require_review_and_do_not_leak_copy_or_values(self):
        markup = (
            '<form><input id="email" name="email" type="email">'
            '<label for="custom_q_982">What should we know about you?</label>'
            '<textarea id="custom_q_982" name="custom_q_982">PRIVATE_ANSWER</textarea></form>'
        )

        report = analyze_application_form("lever", markup, route_url=self.lever_route)

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertIn("UNKNOWN_QUESTION", [field["review_reason"] for field in report["fields"]])
        self.assertNotIn("What should we know about you?", json.dumps(report))
        self.assertNotIn("PRIVATE_ANSWER", json.dumps(report))

    def test_lever_malformed_raw_text_comments_and_nested_markup_never_leak_values(self):
        raw_tags = (
            "textarea", "title", "xmp", "iframe", "noembed", "noframes",
            "style", "script", "noscript", "template",
        )
        malformed = (
            ("space", "</ {tag}>"),
            ("vt", "</{tag}\x0b>"),
            ("nul", "</{tag}\x00>"),
            ("attr", '</{tag} attr=">">'),
        )
        probes = []
        for tag in raw_tags:
            for variant, template in malformed:
                markup = (
                    f'<form><{tag} name="cover">PRIVATE_ANSWER '
                    f'{template.format(tag=tag)}'
                    f'<input id="PRIVATE_ID" name="PRIVATE_NAME"></{tag}>'
                    '<input id="email" name="email" type="email"></form>'
                )
                probes.append((f"{tag}_{variant}", markup, tag, variant))
        for name, markup in (
            (
                "comment_dash_space",
                '<form><!-- -- ><input id="PRIVATE_ID" name="PRIVATE_NAME">-->'
                '<input id="email" name="email" type="email"></form>',
            ),
            (
                "comment_unclosed",
                '<form><!-- unclosed <input id="PRIVATE_ID" name="PRIVATE_NAME">',
            ),
            (
                "nested_template",
                '<form><template><template></template><input id="PRIVATE_ID" '
                'name="PRIVATE_NAME"></template>'
                '<input id="email" name="email" type="email"></form>',
            ),
            (
                "nested_noscript",
                '<form><noscript><noscript></noscript><input id="PRIVATE_ID" '
                'name="PRIVATE_NAME"></noscript>'
                '<input id="email" name="email" type="email"></form>',
            ),
            (
                "script_escaped",
                '<form><script><!-- escaped <input id="PRIVATE_ID" '
                'name="PRIVATE_NAME"> --></script>'
                '<input id="email" name="email" type="email"></form>',
            ),
        ):
            probes.append((name, markup, None, None))

        for name, markup, tag, variant in probes:
            with self.subTest(name=name):
                report = analyze_application_form(
                    "lever", markup, route_url=self.lever_route,
                )
                serialized = json.dumps(report)
                for secret in (
                    "PRIVATE_ANSWER", "PRIVATE_ID", "PRIVATE_NAME", "PRIVATE_VALUE",
                ):
                    self.assertNotIn(secret, serialized)
                if tag is None or tag in {"noscript", "template"} or variant == "attr":
                    self.assertEqual(report["status"], "REVIEW_REQUIRED")
                    self.assertEqual(report["reason"], "MARKUP_PARSE_FAILED")
                    self.assertEqual(report["fields"], [])
                elif tag == "textarea":
                    self.assertEqual(report["status"], "REVIEW_REQUIRED")
                    self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                    self.assertEqual(
                        [field["name"] for field in report["fields"]],
                        ["cover", "email"],
                    )
                else:
                    self.assertEqual(report["status"], "ANALYZED")
                    self.assertIsNone(report["reason"])
                    self.assertEqual(
                        [field["name"] for field in report["fields"]],
                        ["email"],
                    )

    def test_unrecognized_select_question_requires_review(self):
        report = analyze_application_form(
            "lever",
            '<form><label for="q">Choose your preferred arrangement</label>'
            '<select id="q" name="custom_arrangement"><option value="x">Private option</option></select></form>',
            route_url=self.lever_route,
        )

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["fields"][0]["review_reason"], "UNKNOWN_QUESTION")
        self.assertNotIn("Private option", json.dumps(report))

    def test_visible_custom_prompt_overrides_a_familiar_identifier(self):
        report = analyze_application_form(
            "lever",
            '<form><label for="email">Describe your availability</label>'
            '<input id="email" name="email" type="email"></form>',
            route_url=self.lever_route,
        )

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["fields"][0]["review_reason"], "UNKNOWN_QUESTION")
        self.assertNotIn("Describe your availability", json.dumps(report))

    def test_lever_known_label_cannot_override_custom_accessible_prompts(self):
        blocked = (
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" '
            'aria-label="Why do you want to work here?"></form>',
            '<form><label>Email'
            '<input name="email" type="email" '
            'placeholder="Why do you want to work here?"></label></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" placeholder="Email" '
            'aria-label="Why do you want to work here?"></form>',
        )
        for markup in blocked:
            with self.subTest(markup=markup):
                report = analyze_application_form(
                    "lever", markup, route_url=self.lever_route,
                )
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["fields"][0]["review_reason"], "UNKNOWN_QUESTION")
                self.assertNotIn("Why do you want to work here?", json.dumps(report))
        allowed = analyze_application_form(
            "lever",
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" placeholder="Email" '
            'aria-label="Email address"></form>',
            route_url=self.lever_route,
        )
        self.assertEqual(allowed["status"], "ANALYZED")
        self.assertIsNone(allowed["fields"][0]["review_reason"])

    def test_lever_challenge_and_non_native_interactive_widgets_fail_closed(self):
        challenge = analyze_application_form(
            "lever", '<form><div class="cf-turnstile">PRIVATE_CHALLENGE</div>'
            '<input id="email" name="email" type="email"></form>',
            route_url=self.lever_route,
        )
        widget = analyze_application_form(
            "lever", '<form><input id="email" name="email" type="email">'
            '<div role="combobox" aria-label="Work preference">Private options</div></form>',
            route_url=self.lever_route,
        )

        self.assertEqual(challenge["status"], "REVIEW_REQUIRED")
        self.assertEqual(challenge["reason"], "CHALLENGE_PROTECTED")
        self.assertEqual(widget["status"], "REVIEW_REQUIRED")
        self.assertEqual(widget["reason"], "UNSUPPORTED_INTERACTIVE_CONTROL")
        self.assertNotIn("PRIVATE_CHALLENGE", json.dumps(challenge))
        self.assertNotIn("Private options", json.dumps(widget))

    def test_lever_requires_one_unambiguous_form_boundary(self):
        no_form = analyze_application_form(
            "lever", '<input id="email" name="email" type="email">',
            route_url=self.lever_route,
        )
        multiple_forms = analyze_application_form(
            "lever", '<form><input id="email" name="email" type="email"></form>'
            '<form><input id="newsletter" name="email" type="email"></form>',
            route_url=self.lever_route,
        )
        outside_control = analyze_application_form(
            "lever", '<form><input id="email" name="email" type="email"></form>'
            '<input id="outside" name="newsletter_email" type="email">',
            route_url=self.lever_route,
        )

        self.assertEqual(no_form["status"], "REVIEW_REQUIRED")
        self.assertEqual(no_form["reason"], "NO_FORM")
        self.assertEqual(multiple_forms["status"], "REVIEW_REQUIRED")
        self.assertEqual(multiple_forms["reason"], "AMBIGUOUS_FORM")
        self.assertEqual(outside_control["status"], "REVIEW_REQUIRED")
        self.assertEqual(outside_control["reason"], "AMBIGUOUS_FORM")
        self.assertEqual(no_form["fields"], [])
        self.assertEqual(multiple_forms["fields"], [])
        self.assertEqual(outside_control["fields"], [])

    def test_sensitive_fields_require_human_review_for_both_providers(self):
        greenhouse = analyze_application_form(
            "greenhouse", '<form><input id="ssn" name="ssn"></form>',
            route_url=self.greenhouse_route,
        )
        lever = analyze_application_form(
            "lever", '<form><label for="birth">Date of birth</label>'
            '<input id="birth" name="birth_date"></form>',
            route_url=self.lever_route,
        )

        self.assertEqual(greenhouse["status"], "REVIEW_REQUIRED")
        self.assertEqual(greenhouse["fields"][0]["review_reason"], "SENSITIVE_FIELD")
        self.assertEqual(lever["status"], "REVIEW_REQUIRED")
        self.assertEqual(lever["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(lever["fields"][0]["review_reason"], "SENSITIVE_FIELD")
        self.assertNotIn("Date of birth", json.dumps(lever))

    def test_ambiguous_lever_controls_require_human_review(self):
        report = analyze_application_form(
            "lever", '<form><input id="same" name="email">'
            '<input id="same" name="other"></form>',
            route_url=self.lever_route,
        )

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "AMBIGUOUS_CONTROL_IDENTITY")
        self.assertEqual([field["review_reason"] for field in report["fields"]],
                         ["AMBIGUOUS_FIELD", "AMBIGUOUS_FIELD"])

    def test_unsupported_providers_and_routes_return_fixed_codes(self):
        self.assertEqual(analyze_application_form(
            "unknown", "<form></form>", route_url=self.greenhouse_route,
        ), {"status": "REVIEW_REQUIRED", "reason": "PROVIDER_UNSUPPORTED", "fields": []})
        self.assertEqual(analyze_application_form(
            "lever", "<form></form>", route_url="https://jobs.lever.co.attacker.test/a/b",
        ), {"status": "REVIEW_REQUIRED", "reason": "ROUTE_UNSUPPORTED", "fields": []})
        self.assertIsNone(normalize_application_route("ashby", self.lever_route))

    def test_route_normalization_rejects_credentials_ports_and_unknown_paths(self):
        invalid_routes = (
            ("greenhouse", "https://user@boards.greenhouse.io/example/jobs/1234"),
            ("greenhouse", "https://boards.greenhouse.io:8443/example/jobs/1234"),
            ("lever", "https://jobs.lever.co:443/example/123e4567-e89b-12d3-a456-426614174000"),
            ("lever", "https://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000/unknown"),
        )
        for provider, route_url in invalid_routes:
            with self.subTest(provider=provider, route_url=route_url):
                self.assertIsNone(normalize_application_route(provider, route_url))


if __name__ == "__main__":
    unittest.main()
