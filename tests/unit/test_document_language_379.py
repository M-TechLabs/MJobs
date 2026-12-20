import unittest

from services.documents.language import document_language_metadata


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
