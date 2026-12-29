"""Complete declarations without widening source authorization or calling providers."""
from copy import deepcopy
import json
import os
import unittest
from unittest.mock import patch

from services.company_discovery.capabilities import company_source_capabilities, feed_capabilities
from services.discovery.sources.contract import CollectionStrategy, SourceCapabilities, SourceCapability
from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY, source_adapter


class CompanySourceCapabilityTests(unittest.TestCase):
    def assert_declaration(self, declaration, *, has_locale=False):
        flags = {feature.value.casefold() for feature in SourceCapability}
        expected_keys = flags | {"strategy", "capabilities"}
        if has_locale:
            expected_keys.add("locale_metadata")
        self.assertEqual(set(declaration), expected_keys)
        self.assertIn(declaration["strategy"], {strategy.value for strategy in CollectionStrategy})
        self.assertTrue(all(type(declaration[flag]) is bool for flag in flags))
        self.assertEqual(declaration["capabilities"], sorted(
            feature.value for feature in SourceCapability if declaration[feature.value.casefold()]))

    def test_feed_declarations_include_supported_and_unsupported_flags(self):
        for strategy, expected in (
            ("RSS", "FEED"), ("FEED", "FEED"), ("PUBLIC_JSON", "PUBLIC_JSON"),
            ("PUBLIC_HTML", "PUBLIC_HTML"),
        ):
            with self.subTest(strategy=strategy):
                declaration = feed_capabilities(strategy).as_dict()
                self.assert_declaration(declaration)
                self.assertEqual(declaration["strategy"], expected)
                self.assertEqual(set(declaration["capabilities"]), {
                    "DISCOVERY", "JOB_DETAIL", "SALARY", "REMOTE_METADATA", "APPLICATION_REDIRECT"})
                self.assertFalse(declaration["direct_application"])
                self.assertFalse(declaration["application_status"])
        for strategy in (None, [], {}, 1, "API", "UNKNOWN"):
            with self.subTest(unsupported=strategy):
                declaration = feed_capabilities(strategy).as_dict()
                self.assert_declaration(declaration)
                self.assertEqual(declaration["strategy"], "DISABLED")
                self.assertEqual(declaration["capabilities"], [])

    def test_every_registered_collector_preserves_its_own_declaration(self):
        providers = set(DEFAULT_SOURCE_ADAPTER_REGISTRY.providers())
        self.assertEqual(providers, {
            "greenhouse", "lever", "remotive", "remoteok", "wwr", "arbeitnow", "usajobs", "testedrecruits",
            "yubhub", "recruitee", "workable", "smartrecruiters", "browser", "accessibility", "remoterocketship",
        })
        # The explicit Remote Rocketship preview never becomes a linked collector.
        for provider in sorted(providers - {"remoterocketship"}):
            with self.subTest(provider=provider):
                tenant = ("default" if provider in {"arbeitnow", "usajobs", "yubhub"} else
                          "global:acme" if provider == "lever" else
                          "7/acme-company" if provider == "testedrecruits" else "acme")
                origins = json.dumps({"acme": "http://127.0.0.1:8765"})
                with patch.dict(os.environ, {"MJOBS_BROWSER_COLLECTION_ORIGINS": origins}):
                    declaration = source_adapter({"provider": provider, "tenant": tenant}).capabilities().as_dict()
                collector = dict(id="collector", provider=provider, tenant=tenant, enabled=False,
                                 strategy=declaration["strategy"], capabilities=declaration)
                source = dict(provider=provider, tenant=tenant, collector_source_id="collector",
                              collection_strategy=declaration["strategy"], enabled=False)
                actual = company_source_capabilities(source, collector).as_dict()
                self.assert_declaration(actual, has_locale="locale_metadata" in declaration)
                self.assertEqual(actual, declaration)
                if provider in {"wwr", "arbeitnow", "usajobs", "yubhub"}:
                    self.assertFalse(actual["salary"])
                if provider == "browser":
                    self.assertEqual(actual["strategy"], "BROWSER")
                    self.assertEqual(actual["capabilities"], ["DISCOVERY"])
                    self.assertTrue(actual["discovery"])
                    self.assertFalse(actual["job_detail"])
                    self.assertFalse(actual["salary"])
                    self.assertFalse(actual["remote_metadata"])
                    self.assertFalse(actual["application_redirect"])
                    self.assertFalse(actual["direct_application"])
                    self.assertFalse(actual["application_status"])
                if provider == "accessibility":
                    self.assertEqual(actual["strategy"], "ACCESSIBILITY")
                    self.assertEqual(actual["capabilities"], ["DISCOVERY"])
                    self.assertTrue(actual["discovery"])
                    self.assertFalse(actual["job_detail"])
                    self.assertFalse(actual["salary"])
                    self.assertFalse(actual["remote_metadata"])
                    self.assertFalse(actual["application_redirect"])
                    self.assertFalse(actual["direct_application"])
                    self.assertFalse(actual["application_status"])

    def test_malformed_or_mismatched_link_never_falls_back_to_generic_feed_support(self):
        source = dict(provider="rss", tenant="legacy", collector_source_id="collector",
                      collection_strategy="PUBLIC_JSON")
        declaration = feed_capabilities("PUBLIC_JSON").as_dict()
        collector = dict(id="collector", provider="rss", tenant="legacy",
                         strategy="PUBLIC_JSON", capabilities=declaration)
        broken = [None, [], {}, {**declaration, "salary": 1}, {**declaration, "salary": "true"},
                  {**declaration, "capabilities": ["DISCOVERY", "DISCOVERY"]},
                  {**declaration, "capabilities": [{}]}, {**declaration, "capabilities": [[]]},
                  {**declaration, "capabilities": ["INVENTED"]}, {**declaration, "strategy": "UNKNOWN"},
                  {**declaration, "direct_application": True}, {**declaration, "private": "not public"}]
        locale = dict(version=1, country="PARTIAL", currency="UNSUPPORTED", remote="PARTIAL")
        malformed_locale = [
            None, [], {**locale, "version": True}, {**locale, "version": 2},
            {**locale, "remote": "INVENTED"}, {**locale, "unexpected": "private"},
        ]
        broken.extend({**declaration, "locale_metadata": value} for value in malformed_locale)
        for value in broken:
            with self.subTest(declaration=value):
                self.assertEqual(company_source_capabilities(
                    source, {**collector, "capabilities": value}).as_dict(), feed_capabilities(None).as_dict())
        for key, value in (("id", "other"), ("provider", "other"), ("tenant", "other"), ("strategy", "FEED")):
            with self.subTest(binding=key):
                self.assertEqual(company_source_capabilities(
                    source, {**collector, key: value}).features, frozenset())
        self.assertEqual(company_source_capabilities(source).features, frozenset())
        self.assertEqual(company_source_capabilities({**source, "collection_strategy": "RSS"}, collector).features,
                         frozenset())

    def test_saved_extension_support_is_not_inferred_from_provider_name(self):
        declared = SourceCapabilities(CollectionStrategy.PUBLIC_HTML, frozenset({SourceCapability.DISCOVERY}))
        collector = dict(id="extension", provider="trusted_extension", tenant="acme",
                         strategy="PUBLIC_HTML", capabilities=declared.as_dict())
        source = dict(provider="trusted_extension", tenant="acme", collector_source_id="extension",
                      collection_strategy="PUBLIC_HTML")
        self.assertEqual(company_source_capabilities(source, collector), declared)
        copied = deepcopy(declared.as_dict())
        copied["discovery"] = False
        self.assertEqual(company_source_capabilities(source, {**collector, "capabilities": copied}).features,
                         frozenset())

    def test_fixture_declaration_requires_exact_fixture_source_type(self):
        fixture = company_source_capabilities({'provider':'mock-ats', 'collection_strategy':'FIXTURE'}).as_dict()
        self.assert_declaration(fixture)
        self.assertEqual(fixture['strategy'], 'API')
        self.assertTrue(fixture['discovery'])
        self.assertFalse(fixture['direct_application'])
        self.assertFalse(fixture['application_status'])
        for source in ({'provider':'mock-ats', 'collection_strategy':'API'},
                       {'provider':'unknown', 'collection_strategy':'FIXTURE'}):
            self.assertEqual(company_source_capabilities(source).features, frozenset())
