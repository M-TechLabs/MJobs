"""Saved-search locale admission stays explicit and evidence-bound (MJ-REF-034)."""
import unittest

from services.discovery.search_locale_admission import (
    SearchLocaleAdmissionError, validate_search_locale_filters,
)
from services.discovery.sources.contract import LocaleCapabilityState
from services.discovery.sources.locale import (
    PROVIDER_LOCALE_METADATA, declared_locale_filter_allowlist,
    declared_locale_metadata,
)


class SearchLocaleAdmissionTests(unittest.TestCase):
    def test_only_declared_providers_participate(self):
        self.assertEqual(set(PROVIDER_LOCALE_METADATA), {
            "arbeitnow", "remoteok", "wwr", "testedrecruits",
        })
        self.assertIsNone(declared_locale_metadata("remotive"))
        self.assertIsNone(declared_locale_metadata(None))
        self.assertIsNone(declared_locale_metadata(7))
        # TestedRecruits truthfully declares that it cannot supply the facts;
        # Remote OK only projects explicit recognized evidence.
        self.assertIs(
            PROVIDER_LOCALE_METADATA["testedrecruits"].country,
            LocaleCapabilityState.UNSUPPORTED)
        self.assertIs(
            PROVIDER_LOCALE_METADATA["remoteok"].country,
            LocaleCapabilityState.PARTIAL)

    def test_country_and_remote_region_filters_are_rejected_per_provider(self):
        sources = [
            {"provider": "testedrecruits"},
            {"provider": "testedrecruits"},
            {"provider": "arbeitnow"},
        ]
        with self.assertRaisesRegex(
                SearchLocaleAdmissionError,
                r"^Unsupported saved-search locale filter: provider testedrecruits "
                r"cannot supply country metadata for CA, GB$"):
            validate_search_locale_filters({"countries": ["GB", "CA", "ca"]}, sources)
        with self.assertRaisesRegex(
                SearchLocaleAdmissionError,
                r"provider testedrecruits cannot supply remote-region metadata for CA"):
            validate_search_locale_filters({"remote_regions": ["CA"]}, sources)

    def test_supported_or_undeclared_providers_do_not_raise(self):
        validate_search_locale_filters({"countries": ["GB"]}, [
            {"provider": "arbeitnow"}, {"provider": "remotive"},
        ])
        validate_search_locale_filters({"remote_regions": ["CA"]}, [
            {"provider": "remoteok"},
        ])
        # No locale filter means no admission decision to make.
        validate_search_locale_filters({}, [{"provider": "testedrecruits"}])
        validate_search_locale_filters(
            {"countries": [], "remote_regions": []},
            [{"provider": "testedrecruits"}])

    def test_partial_providers_expose_only_emittable_filter_values(self):
        for provider in ("arbeitnow", "remoteok", "wwr"):
            with self.subTest(provider=provider):
                allowlist = declared_locale_filter_allowlist(provider)
                self.assertEqual(allowlist.countries, frozenset({"US", "CA", "GB"}))
                self.assertIn("WORLDWIDE", allowlist.remote_regions)
                self.assertNotIn("FR", allowlist.remote_regions)
        remoteok = declared_locale_filter_allowlist("remoteok")
        self.assertIn("California", remoteok.remote_regions)
        self.assertIn("TX", remoteok.remote_regions)
        self.assertIsNone(declared_locale_filter_allowlist("testedrecruits"))
        self.assertIsNone(declared_locale_filter_allowlist("remotive"))

    def test_partial_providers_reject_values_they_never_emit(self):
        for provider in ("remoteok", "arbeitnow", "wwr"):
            with self.subTest(provider=provider, field="countries"):
                with self.assertRaisesRegex(
                        SearchLocaleAdmissionError,
                        rf"provider {provider} does not support requested "
                        rf"country values: DE$"):
                    validate_search_locale_filters(
                        {"countries": ["DE"]}, [{"provider": provider}])
            with self.subTest(provider=provider, field="remote_regions"):
                with self.assertRaisesRegex(
                        SearchLocaleAdmissionError,
                        rf"provider {provider} does not support requested "
                        rf"remote-region values: FR$"):
                    validate_search_locale_filters(
                        {"remote_regions": ["FR"]}, [{"provider": provider}])
            # Emittable controls, including case-insensitive user input, pass.
            validate_search_locale_filters(
                {"countries": ["us", "ca", "gb"], "remote_regions": ["worldwide"]},
                [{"provider": provider}])
        # "DE" is a US state region token for the two adapters that emit state
        # codes; WWR keeps state scope out of the remote-region list.
        validate_search_locale_filters(
            {"remote_regions": ["DE"]},
            [{"provider": "remoteok"}, {"provider": "arbeitnow"}])
        with self.assertRaises(SearchLocaleAdmissionError):
            validate_search_locale_filters(
                {"remote_regions": ["DE"]}, [{"provider": "wwr"}])

    def test_malformed_criteria_values_are_ignored_not_inferred(self):
        validate_search_locale_filters(
            {"countries": "CA", "remote_regions": [None, 7, "  "]},
            [{"provider": "testedrecruits"}])


if __name__ == "__main__":
    unittest.main()
