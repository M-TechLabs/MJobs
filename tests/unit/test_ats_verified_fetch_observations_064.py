"""MJ-REQ-064 typed verified-fetch endpoint observation and detector advice.

Only synthetic responses are used. Nothing is fetched, submitted, enrolled or
persisted by these tests.
"""
import json
from types import SimpleNamespace
import unittest

from services.ats_detection.detector import (
    ATSDetectionAdvisory,
    detect_ats,
    fetched_url_advisory,
    project_verified_fetch_advisory,
)
from services.ats_detection.observations import (
    OBSERVATION_KEYS,
    ROLE_CAREER_PAGE,
    ROLE_DISCOVERY_JOB_FEED,
    ROLE_JOB_FEED_ENDPOINT,
    ROLE_REFRESH_JOB_FEED,
    consume_verify_observation_advisory,
    produce_endpoint_observation,
    produce_verify_observation,
    validate_endpoint_observation,
    validate_verify_observation,
)


SOURCE_ID = "source-1"
COMPANY_ID = "company-1"
PROFILE_ID = "fixture"
OPERATION_ID = "operation-1"
SOURCE_VERSION = "a" * 64
MONITORING_REVISION = 3


def _response(url, *, status=200, history=()):
    return SimpleNamespace(status_code=status, url=url, history=history)


def _history_item(url, *, status=302):
    return SimpleNamespace(status_code=status, url=url)


def _produce(page_detection, response, *, role=ROLE_JOB_FEED_ENDPOINT,
             authorized_url="https://apply.workable.com/acme/jobs.json",
             source_id=SOURCE_ID, company_id=COMPANY_ID, profile_id=PROFILE_ID,
             operation_id=OPERATION_ID, source_version=SOURCE_VERSION,
             monitoring_revision=MONITORING_REVISION):
    return produce_verify_observation(
        role=role,
        page_detection=page_detection,
        response=response,
        authorized_url=authorized_url,
        source_id=source_id,
        company_id=company_id,
        profile_id=profile_id,
        operation_id=operation_id,
        source_version=source_version,
        monitoring_revision=monitoring_revision,
    )


def _page_detection():
    return detect_ats(
        "https://apply.workable.com/acme",
        '<link rel="alternate" type="application/feed+json" href="/acme/jobs.json">',
    )


class VerifiedFetchObservation064Tests(unittest.TestCase):
    def test_actual_completed_endpoint_response_produces_minimal_bound_observation(self):
        page = _page_detection()
        self.assertEqual((page.status, page.provider), ("MATCH", "workable"))
        endpoint = _response(
            "https://apply.workable.com/acme/jobs.json?token=secret",
            history=(_history_item("https://apply.workable.com/acme"),),
        )
        observation = _produce(page, endpoint)
        self.assertIsNotNone(observation)
        self.assertEqual(set(observation), OBSERVATION_KEYS)
        self.assertEqual(observation, {
            "version": 1,
            "role": ROLE_JOB_FEED_ENDPOINT,
            "company_source_id": SOURCE_ID,
            "company_id": COMPANY_ID,
            "profile_id": PROFILE_ID,
            "operation_id": OPERATION_ID,
            "source_version": SOURCE_VERSION,
            "monitoring_revision": MONITORING_REVISION,
            "provider": "workable",
            "signal": "FETCHED_URL",
            "advisory": True,
        })
        serialized = json.dumps(observation).casefold()
        for forbidden in ("cookie", "authorization", "headers", "body", "query",
                          "userinfo", "token", "acme", "jobs.json",
                          "tenant", "enrollment"):
            self.assertNotIn(forbidden, serialized)
        self.assertTrue(validate_verify_observation(
            observation, expected_role=ROLE_JOB_FEED_ENDPOINT,
            source_id=SOURCE_ID, company_id=COMPANY_ID, profile_id=PROFILE_ID,
            operation_id=OPERATION_ID, source_version=SOURCE_VERSION,
            monitoring_revision=MONITORING_REVISION))

    def test_consumer_projects_typed_observation_advice_without_changing_detection(self):
        observation = _produce(_page_detection(), _response(
            "https://apply.workable.com/acme/jobs.json"))
        detection = detect_ats("https://apply.workable.com/acme/jobs.json")
        before = (detection.status, detection.provider, detection.confidence,
                  detection.visible_careers_url, detection.evidence, detection.candidates,
                  detection.application_supported, detection.tenant,
                  detection.authoritative_enrollment)
        advisory = consume_verify_observation_advisory(
            observation, detection,
            expected_role=ROLE_JOB_FEED_ENDPOINT,
            expected_binding={
                "company_source_id": SOURCE_ID,
                "company_id": COMPANY_ID,
                "profile_id": PROFILE_ID,
                "operation_id": OPERATION_ID,
                "source_version": SOURCE_VERSION,
                "monitoring_revision": MONITORING_REVISION,
            },
        )
        self.assertEqual(advisory, ATSDetectionAdvisory(provider="workable"))
        self.assertEqual((advisory.provider, advisory.signal, advisory.advisory),
                         ("workable", "FETCHED_URL", True))
        self.assertEqual((
            detection.status, detection.provider, detection.confidence,
            detection.visible_careers_url, detection.evidence, detection.candidates,
            detection.application_supported, detection.tenant,
            detection.authoritative_enrollment), before)
        self.assertEqual(consume_verify_observation_advisory(observation), advisory)

    def test_producer_rejects_unvisited_hints_generic_markup_and_ambiguous_detection(self):
        markup_hint = detect_ats(
            "https://verify.example/careers",
            '<link rel="preconnect" href="https://boards.greenhouse.io">',
        )
        self.assertEqual((markup_hint.status, markup_hint.provider),
                         ("MATCH", "greenhouse"))
        self.assertIn("NETWORK_ENDPOINT", markup_hint.evidence)
        self.assertIsNone(_produce(
            markup_hint,
            _response("https://verify.example/jobs.json"),
            authorized_url="https://verify.example/jobs.json",
        ))
        ambiguous = detect_ats(
            "https://verify.example/careers",
            '<link rel="preconnect" href="https://boards.greenhouse.io">'
            '<link rel="preconnect" href="https://jobs.lever.co">',
        )
        self.assertEqual(ambiguous.status, "AMBIGUOUS")
        self.assertIsNone(_produce(
            ambiguous, _response("https://apply.workable.com/acme/jobs.json")))
        generic = detect_ats("https://verify.example/careers", "<h1>Careers</h1>")
        self.assertEqual(generic.status, "NO_MATCH")
        self.assertIsNone(_produce(
            generic, _response("https://apply.workable.com/acme/jobs.json")))
        workable = _page_detection()
        self.assertIsNone(_produce(
            workable, _response("https://verify.example/jobs.json"),
            authorized_url="https://verify.example/jobs.json"))

    def test_producer_rejects_mismatched_page_and_endpoint_evidence(self):
        workable = _page_detection()
        lever = detect_ats("https://jobs.lever.co/acme")
        self.assertEqual((lever.status, lever.provider), ("MATCH", "lever"))
        self.assertIsNone(_produce(lever, _response(
            "https://apply.workable.com/acme/jobs.json")))
        # A cross-origin endpoint is not part of the authorized fetch boundary.
        self.assertIsNone(_produce(workable, _response(
            "https://attacker.example/acme/jobs.json")))
        marker = detect_ats(
            "https://verify.example/careers",
            '<link rel="preconnect" href="https://boards.greenhouse.io">',
        )
        # The same-origin Workday-shaped path is not URL-only provider evidence.
        self.assertIsNone(_produce(
            marker,
            _response("https://verify.example/wday/cxs/acme/External/jobs"),
            authorized_url="https://verify.example/wday/cxs/acme/External/jobs",
        ))

    def test_producer_requires_success_same_origin_and_bounded_redirect_history(self):
        page = _page_detection()
        url = "https://apply.workable.com/acme/jobs.json"
        for status in (200, 204):
            with self.subTest(status=status):
                self.assertIsNotNone(_produce(page, _response(url, status=status)))
        for status in (199, 302, 404, 500):
            with self.subTest(status=status):
                self.assertIsNone(_produce(page, _response(url, status=status)))
        for history in (
            (_history_item("https://attacker.example/acme"),),
            (_history_item(url, status=200),),
            tuple(_history_item("https://apply.workable.com/acme") for _ in range(4)),
        ):
            with self.subTest(history=history):
                self.assertIsNone(_produce(page, _response(url, history=history)))
        for final_url in (
            "http://apply.workable.com/acme/jobs.json",
            "https://apply.workable.com/acme/jobs.json#fragment",
            "https://apply.workable.com:8443/acme/jobs.json",
            "https://user:password@apply.workable.com/acme/jobs.json",
            "javascript://apply.workable.com/acme/jobs.json",
            "https://apply.workable.com.attacker.example/acme/jobs.json",
            "",
        ):
            with self.subTest(final_url=final_url):
                self.assertIsNone(_produce(page, _response(final_url)))
        for authorized_url in (
            "javascript://apply.workable.com/acme/jobs.json",
            "https://user:password@apply.workable.com/acme/jobs.json",
            "https://apply.workable.com:8443/acme/jobs.json",
            "https://[invalid/acme",
        ):
            with self.subTest(authorized_url=authorized_url):
                self.assertIsNone(_produce(page, _response(url),
                                           authorized_url=authorized_url))

    def test_producer_validates_role_and_exact_scope_bindings(self):
        page = _page_detection()
        response = _response("https://apply.workable.com/acme/jobs.json")
        for role in ("", "VERIFY_UNKNOWN", ROLE_CAREER_PAGE + "_X", None):
            with self.subTest(role=role):
                self.assertIsNone(_produce(page, response, role=role))
        self.assertIsNotNone(_produce(page, response, role=ROLE_CAREER_PAGE))
        for field, value in (
            ("source_id", ""), ("source_id", " source"), ("company_id", None),
            ("profile_id", ""), ("operation_id", "op\x00"), ("profile_id", "p" * 129),
            ("source_version", "A" * 64), ("source_version", "a" * 63),
            ("monitoring_revision", True), ("monitoring_revision", 0),
            ("monitoring_revision", "3"),
        ):
            with self.subTest(field=field, value=value):
                kwargs = {field: value}
                self.assertIsNone(_produce(page, response, **kwargs))

    def test_consumer_rejects_injected_tampered_or_unbound_observations(self):
        observation = _produce(_page_detection(), _response(
            "https://apply.workable.com/acme/jobs.json"))
        workable_detection = detect_ats("https://apply.workable.com/acme/jobs.json")
        for raw in (
            None, "https://boards.greenhouse.io/acme", {"provider": "workable"},
            {"url": "https://apply.workable.com/acme/jobs.json"},
            [observation], 7,
        ):
            with self.subTest(raw=type(raw).__name__):
                self.assertIsNone(consume_verify_observation_advisory(
                    raw, workable_detection))
        self.assertEqual(consume_verify_observation_advisory(
            observation, workable_detection), ATSDetectionAdvisory(provider="workable"))
        for field, value in (
            ("version", True), ("version", 2), ("role", ROLE_CAREER_PAGE),
            ("role", "VERIFY_UNKNOWN"), ("monitoring_revision", True),
            ("monitoring_revision", "3"),
            ("provider", "unknown-provider"), ("provider", "lever"),
            ("signal", "NETWORK_ENDPOINT"), ("advisory", False), ("advisory", 1),
        ):
            with self.subTest(field=field, value=value):
                tampered = dict(observation)
                tampered[field] = value
                self.assertIsNone(consume_verify_observation_advisory(
                    tampered, workable_detection,
                    expected_role=ROLE_JOB_FEED_ENDPOINT))
        binding = {
            "company_source_id": SOURCE_ID,
            "company_id": COMPANY_ID,
            "profile_id": PROFILE_ID,
            "operation_id": OPERATION_ID,
            "source_version": SOURCE_VERSION,
            "monitoring_revision": MONITORING_REVISION,
        }
        for field, value in (
            ("company_source_id", "other-source"),
            ("company_id", "other-company"), ("profile_id", "foreign-profile"),
            ("operation_id", "other-operation"), ("source_version", "b" * 64),
            ("monitoring_revision", 4),
        ):
            with self.subTest(binding_field=field):
                tampered = dict(observation)
                tampered[field] = value
                self.assertIsNone(consume_verify_observation_advisory(
                    tampered, workable_detection, expected_binding=binding))
        injected = dict(observation, url="https://apply.workable.com/acme/jobs.json")
        self.assertIsNone(consume_verify_observation_advisory(
            injected, workable_detection))
        missing = dict(observation)
        missing.pop("provider")
        self.assertIsNone(consume_verify_observation_advisory(
            missing, workable_detection))
        mismatched = dict(observation, provider="greenhouse")
        self.assertIsNone(consume_verify_observation_advisory(
            mismatched, workable_detection))
        for binding in (
            {"company_source_id": "other-source"},
            {"operation_id": "other-operation"},
            {"unknown_field": "x"},
            {"profile_id": "foreign-profile"},
            {},
            "not-a-mapping",
        ):
            with self.subTest(binding=binding):
                self.assertIsNone(consume_verify_observation_advisory(
                    observation, workable_detection, expected_binding=binding))
        self.assertIsNone(consume_verify_observation_advisory(
            observation, workable_detection, expected_role=ROLE_CAREER_PAGE))

    def test_consumer_rejects_markup_only_mismatched_and_ambiguous_detections(self):
        observation = _produce(_page_detection(), _response(
            "https://apply.workable.com/acme/jobs.json"))
        markup_hint = detect_ats(
            "https://verify.example/careers",
            '<link rel="preconnect" href="https://boards.greenhouse.io">',
        )
        ambiguous = detect_ats(
            "https://verify.example/careers",
            '<link rel="preconnect" href="https://boards.greenhouse.io">'
            '<link rel="preconnect" href="https://jobs.lever.co">',
        )
        no_match = detect_ats("https://verify.example/careers")
        workday_path = detect_ats(
            "https://verify.example/careers",
            redirect_chain=["https://verify.example/wday/cxs/acme/External/jobs"],
        )
        self.assertEqual(workday_path.status, "NO_MATCH")
        for detection in (markup_hint, ambiguous, no_match, workday_path):
            with self.subTest(status=detection.status):
                self.assertIsNone(consume_verify_observation_advisory(
                    observation, detection))
        markup_observation = dict(observation, provider="greenhouse")
        self.assertIsNone(consume_verify_observation_advisory(
            markup_observation, markup_hint))

    def test_detector_advisory_projection_accepts_only_typed_agreement(self):
        detection = detect_ats("https://apply.workable.com/acme")
        observed = ATSDetectionAdvisory(provider="workable")
        before = (detection.status, detection.provider, detection.confidence,
                  detection.evidence, detection.candidates,
                  detection.application_supported, detection.authoritative_enrollment)
        projected = project_verified_fetch_advisory(detection, observed)
        self.assertEqual(projected, ATSDetectionAdvisory(provider="workable"))
        self.assertEqual(projected, fetched_url_advisory(detection))
        self.assertEqual((detection.status, detection.provider, detection.confidence,
                          detection.evidence, detection.candidates,
                          detection.application_supported,
                          detection.authoritative_enrollment), before)
        for raw in (None, "workable", {"provider": "workable"}, 1, ["workable"]):
            with self.subTest(raw=type(raw).__name__):
                self.assertIsNone(project_verified_fetch_advisory(detection, raw))
        self.assertIsNone(project_verified_fetch_advisory(
            detection, ATSDetectionAdvisory(provider="lever")))
        markup_hint = detect_ats(
            "https://verify.example/careers",
            '<link rel="preconnect" href="https://boards.greenhouse.io">',
        )
        self.assertIsNone(project_verified_fetch_advisory(
            markup_hint, ATSDetectionAdvisory(provider="greenhouse")))
        ambiguous = detect_ats(
            "https://verify.example/careers",
            '<link rel="preconnect" href="https://boards.greenhouse.io">'
            '<link rel="preconnect" href="https://jobs.lever.co">',
        )
        for provider in ("greenhouse", "lever"):
            self.assertIsNone(project_verified_fetch_advisory(
                ambiguous, ATSDetectionAdvisory(provider=provider)))
        self.assertIsNone(project_verified_fetch_advisory(
            detect_ats("https://verify.example/careers"),
            ATSDetectionAdvisory(provider="workable")))

    def test_refresh_and_discovery_endpoint_observations_are_scoped_and_consumable(self):
        page = _page_detection()
        response = _response("https://apply.workable.com/acme/jobs.json")
        detection = detect_ats("https://apply.workable.com/acme/jobs.json")
        refresh = produce_endpoint_observation(
            role=ROLE_REFRESH_JOB_FEED,
            page_detection=page,
            response=response,
            authorized_url="https://apply.workable.com/acme/jobs.json",
            source_id=SOURCE_ID,
            company_id=COMPANY_ID,
            profile_id=PROFILE_ID,
            operation_id=OPERATION_ID,
            source_version=SOURCE_VERSION,
            monitoring_revision=MONITORING_REVISION,
        )
        self.assertEqual(set(refresh), OBSERVATION_KEYS)
        self.assertEqual(refresh["role"], ROLE_REFRESH_JOB_FEED)
        self.assertTrue(validate_endpoint_observation(
            refresh, expected_role=ROLE_REFRESH_JOB_FEED,
            source_id=SOURCE_ID, company_id=COMPANY_ID, profile_id=PROFILE_ID,
            operation_id=OPERATION_ID, source_version=SOURCE_VERSION,
            monitoring_revision=MONITORING_REVISION))
        self.assertFalse(validate_endpoint_observation(
            refresh, expected_role=ROLE_JOB_FEED_ENDPOINT,
            source_id=SOURCE_ID, company_id=COMPANY_ID, profile_id=PROFILE_ID,
            operation_id=OPERATION_ID, source_version=SOURCE_VERSION,
            monitoring_revision=MONITORING_REVISION))
        self.assertEqual(consume_verify_observation_advisory(
            refresh, detection, expected_role=ROLE_REFRESH_JOB_FEED), ATSDetectionAdvisory("workable"))
        for revision in (None, 2):
            discovery = produce_endpoint_observation(
                role=ROLE_DISCOVERY_JOB_FEED,
                page_detection=page,
                response=response,
                authorized_url="https://apply.workable.com/acme/jobs.json",
                source_id=SOURCE_ID,
                company_id=COMPANY_ID,
                profile_id=PROFILE_ID,
                operation_id=OPERATION_ID,
                source_version=SOURCE_VERSION,
                monitoring_revision=revision,
            )
            self.assertIsNotNone(discovery)
            self.assertEqual(set(discovery), OBSERVATION_KEYS)
            self.assertEqual(discovery["monitoring_revision"], revision)
            self.assertTrue(validate_endpoint_observation(
                discovery, expected_role=ROLE_DISCOVERY_JOB_FEED,
                source_id=SOURCE_ID, company_id=COMPANY_ID, profile_id=PROFILE_ID,
                operation_id=OPERATION_ID, source_version=SOURCE_VERSION,
                monitoring_revision=revision))
            self.assertEqual(consume_verify_observation_advisory(
                discovery, detection, expected_role=ROLE_DISCOVERY_JOB_FEED,
                expected_binding={
                    "company_source_id": SOURCE_ID, "company_id": COMPANY_ID,
                    "profile_id": PROFILE_ID, "operation_id": OPERATION_ID,
                    "source_version": SOURCE_VERSION,
                    "monitoring_revision": revision,
                }), ATSDetectionAdvisory("workable"))
        for role, revision in (
            (ROLE_REFRESH_JOB_FEED, None),
            (ROLE_REFRESH_JOB_FEED, 0),
            (ROLE_REFRESH_JOB_FEED, True),
            (ROLE_DISCOVERY_JOB_FEED, 0),
            (ROLE_DISCOVERY_JOB_FEED, True),
            (ROLE_DISCOVERY_JOB_FEED, "2"),
        ):
            with self.subTest(role=role, revision=revision):
                self.assertIsNone(_produce(page, response, role=role,
                                           monitoring_revision=revision))
        discovery = produce_endpoint_observation(
            role=ROLE_DISCOVERY_JOB_FEED,
            page_detection=page,
            response=response,
            authorized_url="https://apply.workable.com/acme/jobs.json",
            source_id=SOURCE_ID,
            company_id=COMPANY_ID,
            profile_id=PROFILE_ID,
            operation_id=OPERATION_ID,
            source_version=SOURCE_VERSION,
            monitoring_revision=None,
        )
        self.assertFalse(validate_endpoint_observation(
            dict(discovery, monitoring_revision=1),
            expected_role=ROLE_DISCOVERY_JOB_FEED,
            source_id=SOURCE_ID, company_id=COMPANY_ID, profile_id=PROFILE_ID,
            operation_id=OPERATION_ID, source_version=SOURCE_VERSION,
            monitoring_revision=None))
        self.assertIsNone(consume_verify_observation_advisory(
            dict(discovery, monitoring_revision=1), detection,
            expected_binding={"monitoring_revision": None}))
        self.assertIsNone(consume_verify_observation_advisory(
            dict(discovery, provider="lever"), detection,
            expected_role=ROLE_DISCOVERY_JOB_FEED))
        self.assertIsNone(consume_verify_observation_advisory(
            dict(discovery, role=ROLE_JOB_FEED_ENDPOINT), detection,
            expected_role=ROLE_DISCOVERY_JOB_FEED))


if __name__ == "__main__":
    unittest.main()
