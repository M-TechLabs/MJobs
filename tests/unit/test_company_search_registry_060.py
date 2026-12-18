import unittest

from services.company_discovery.search import (
    DEFAULT_WEB_DISCOVERY_PROVIDER_REGISTRY,
    DisabledWebDiscoveryProvider,
    WebDiscoveryProviderConfig,
    WebDiscoveryProviderRegistration,
    WebDiscoveryProviderRegistry,
    web_discovery_config_revision,
)


PROFILE = {"id": "profile-current", "version": "profile-version-1"}
PROVIDER_ID = "a" * 32


class _SyntheticProvider:
    def __init__(self, provider_id):
        self.provider_id = provider_id

    def search(self, query, *, limit):
        raise AssertionError("registry lookup must not perform provider search")


def _registration(provider_id=PROVIDER_ID, config=None, factory=None):
    if config is None:
        config = WebDiscoveryProviderConfig(result_limit=3)
    if factory is None:
        factory = lambda explicit_config: _SyntheticProvider(provider_id)
    return WebDiscoveryProviderRegistration(provider_id, config, factory)


def _approval(registration, profile=None):
    profile = profile or PROFILE
    return {
        "schema_version": 1,
        "approved": True,
        "profile_id": profile["id"],
        "profile_version": profile["version"],
        "provider_id": registration.opaque_id,
        "config_revision": registration.config_revision,
    }


class CompanySearchRegistryTests(unittest.TestCase):
    def test_default_registry_is_empty_and_returns_disabled_provider(self):
        approval = {
            "schema_version": 1,
            "approved": True,
            "profile_id": PROFILE["id"],
            "profile_version": PROFILE["version"],
            "provider_id": PROVIDER_ID,
            "config_revision": "0" * 64,
        }

        provider = DEFAULT_WEB_DISCOVERY_PROVIDER_REGISTRY.provider_for_approval(PROFILE, approval)

        self.assertIsInstance(provider, DisabledWebDiscoveryProvider)

    def test_config_revision_is_deterministic_and_rejects_free_form_or_nested_values(self):
        first = WebDiscoveryProviderConfig(result_limit=3)
        equivalent = WebDiscoveryProviderConfig(result_limit=3)
        changed = WebDiscoveryProviderConfig(result_limit=4)

        self.assertEqual(web_discovery_config_revision(first), web_discovery_config_revision(equivalent))
        self.assertNotEqual(web_discovery_config_revision(first), web_discovery_config_revision(changed))
        unsafe_configs = (
            {"result_limit": 3},
            {"result_limit": 3, "endpoint": "https://search.invalid"},
            {"nested": {"credential": "fake-token"}},
            {"adapter": "https://search.invalid"},
            "opaque-host:443",
            "//search.invalid/path",
            "custom-scheme:provider",
            {"options": {"authorization": "Bearer fake-token"}},
        )
        for unsafe in unsafe_configs:
            with self.subTest(unsafe_type=type(unsafe).__name__):
                with self.assertRaisesRegex(ValueError, "COMPANY_SEARCH_CONFIG_INVALID"):
                    web_discovery_config_revision(unsafe)
                with self.assertRaisesRegex(ValueError, "COMPANY_SEARCH_CONFIG_INVALID"):
                    WebDiscoveryProviderRegistration(PROVIDER_ID, unsafe, lambda config: _SyntheticProvider(PROVIDER_ID))
        with self.assertRaises(TypeError):
            WebDiscoveryProviderConfig(result_limit=3, endpoint="https://search.invalid")
        for invalid_limit in (True, 0, 21, "3"):
            with self.subTest(invalid_limit=invalid_limit):
                with self.assertRaisesRegex(ValueError, "COMPANY_SEARCH_CONFIG_INVALID"):
                    WebDiscoveryProviderConfig(result_limit=invalid_limit)

    def test_exact_profile_and_config_approval_is_the_only_factory_path(self):
        factory_calls = []
        config = WebDiscoveryProviderConfig(result_limit=3)

        def factory(explicit_config):
            factory_calls.append(explicit_config)
            return _SyntheticProvider(PROVIDER_ID)

        registration = _registration(config=config, factory=factory)
        registry = WebDiscoveryProviderRegistry([registration])

        provider = registry.provider_for_approval(PROFILE, _approval(registration))

        self.assertEqual(provider.provider_id, PROVIDER_ID)
        self.assertEqual(factory_calls, [config])

    def test_absent_foreign_stale_unknown_malformed_and_ambiguous_approval_never_call_factory(self):
        factory_calls = []
        registration = _registration(factory=lambda config: factory_calls.append(config))
        registry = WebDiscoveryProviderRegistry([registration])
        valid = _approval(registration)
        foreign_profile = {"id": "other-profile", "version": PROFILE["version"]}
        stale_profile = {"id": PROFILE["id"], "version": "profile-version-2"}
        cases = (
            (PROFILE, None),
            (PROFILE, dict(valid, profile_id="other-profile")),
            (stale_profile, valid),
            (PROFILE, dict(valid, provider_id="b" * 32)),
            (PROFILE, dict(valid, config_revision="0" * 64)),
            (PROFILE, dict(valid, unexpected=True)),
            (PROFILE, dict(valid, approved=False)),
            (PROFILE, [valid, valid]),
            (foreign_profile, valid),
        )

        for profile, approval in cases:
            with self.subTest(profile=profile, approval_type=type(approval).__name__):
                provider = registry.provider_for_approval(profile, approval)
                self.assertIsInstance(provider, DisabledWebDiscoveryProvider)
        self.assertEqual(factory_calls, [])

    def test_duplicate_registry_identifier_is_ambiguous_and_never_calls_factory(self):
        factory_calls = []
        first = _registration(factory=lambda config: factory_calls.append("first"))
        second = _registration(config=WebDiscoveryProviderConfig(result_limit=4),
                               factory=lambda config: factory_calls.append("second"))
        registry = WebDiscoveryProviderRegistry([first, second])

        provider = registry.provider_for_approval(PROFILE, _approval(first))

        self.assertIsInstance(provider, DisabledWebDiscoveryProvider)
        self.assertEqual(factory_calls, [])


if __name__ == "__main__":
    unittest.main()
