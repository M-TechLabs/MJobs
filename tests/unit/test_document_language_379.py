import unittest

from services.documents.language import (
    document_language_metadata,
    stored_document_language,
    stored_generation_document_language,
)


class DocumentLanguageMetadataTests(unittest.TestCase):
    def test_non_english_source_and_document_language_are_explicit(self):
        self.assertEqual(document_language_metadata("es-MX", "es"), {
            "source_language": "es-mx",
            "document_language": "es",
        })

    def test_omitted_document_language_falls_back_to_source_language(self):
        self.assertEqual(document_language_metadata("es-MX"), {
            "source_language": "es-mx",
            "document_language": "es-mx",
        })
        self.assertEqual(document_language_metadata("es", "fr"), {
            "source_language": "es",
            "document_language": "fr",
        })

    def test_invalid_or_implicit_language_values_are_rejected(self):
        for value in ("", "English", "en_US", "en--US", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                document_language_metadata(value, "es")

    def test_language_tags_are_bounded_to_the_readback_length(self):
        maximum = "en" + "-aa" * 18 + "-bbb" * 2
        self.assertEqual(len(maximum), 64)
        self.assertEqual(document_language_metadata(maximum, "es"), {
            "source_language": maximum,
            "document_language": "es",
        })
        for value in ("es" + "-ab" * 21, maximum + "-cc"):
            self.assertGreater(len(value), 64)
            with self.subTest(length=len(value)), self.assertRaises(ValueError):
                document_language_metadata(value, "es")

    def test_stored_language_readers_return_only_explicit_valid_tags(self):
        self.assertEqual(stored_document_language("ES-MX"), "es-mx")
        for value in (None, "", "English", "es_ES", 7, "a" * 65, ["es"]):
            with self.subTest(value=value):
                self.assertIsNone(stored_document_language(value))
        self.assertEqual(
            stored_generation_document_language({
                "source_language": "es-mx",
                "document_language": "ES",
            }),
            "es",
        )
        for context in (
            {"source_language": "es-mx"},
            {"document_language": "es_ES"},
            {"document_language": "a" * 65},
            {"document_language": 7},
            None,
            ["es"],
        ):
            with self.subTest(context=context):
                self.assertIsNone(stored_generation_document_language(context))
