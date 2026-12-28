"""Unicode-safe persistence, parsing, search, and export checks for multilingual UI."""
import csv
import json
import tempfile
import unicodedata
import unittest
from pathlib import Path

from packages.persistence import models as m
from packages.persistence.store import Store
from services.data_export import (
    export_jobs_csv,
    export_profile_backup,
    export_profile_json,
)
from services.discovery.search_semantics import evaluate_search, filter_jobs
from services.career_profile.extraction import extract_resume, extract_resume_text


class MultilingualUnicodeTests(unittest.TestCase):
    def test_resume_parsing_preserves_non_english_unicode(self):
        text = (
            "Zoë Núñez\n"
            "SKILLS\n"
            "Développement logiciel, 数据分析, 日本語\n"
            "EXPERIENCE\n"
            "Built résumé tools for München teams and 東京 partners.\n"
        )

        parsed_text = extract_resume_text(text.encode("utf-8"), "txt")
        result = extract_resume(text.encode("utf-8"), "txt", "synthetic-unicode-resume")

        self.assertEqual(parsed_text["status"], "READY_FOR_REVIEW")
        self.assertEqual(parsed_text["text"], text)
        fact_text = [fact["text"] for fact in result["facts"]]
        for skill in ("Développement logiciel", "数据分析", "日本語"):
            self.assertIn(skill, fact_text)
        self.assertIn("Built résumé tools for München teams and 東京 partners.", fact_text)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-unicode-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'unicode.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.profile_id = "profile-unicode"
        self.profile = {
            "id": self.profile_id,
            "name": "Ana Íñiguez 東京 🚀",
            "email": "ana@example.test",
            "facts": [{
                "id": "languages",
                "text": "Análisis de datos — Größe, mañana, 日本語, 🚀",
                "kind": "skill",
                "source": "Perfil revisado",
                "verified": True,
                "user_approved": True,
                "confidence": 100,
            }],
            "answers": [{
                "id": "spanish",
                "text": "Sí, hablo español y japonés (日本語).",
                "source": "Perfil revisado",
                "verified": True,
                "user_approved": True,
                "confidence": 100,
            }],
        }
        self.store.save_profile(self.profile)
        profile_version = self.store.profile(self.profile_id)["version"]
        self.job = {
            "title": "Ingeniera de Datos — Análisis",
            "company": "Compañía Ñandú",
            "description": "Buscamos análisis de datos y experiencia con 日本語.",
            "skills": ["Análisis de datos", "Python"],
            "location": "Remoto — España",
            "attributes": {},
        }
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="company-unicode", name="Compañía Ñandú",
                domain="compania.example.invalid",
            ))
            connection.execute(m.jobs.insert().values(
                id="job-unicode", company_id="company-unicode", requisition="REQ-Á",
                title=self.job["title"], description=self.job["description"],
                skills=self.job["skills"], location=self.job["location"],
                remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.matches.insert().values(
                id="match-unicode", job_id="job-unicode", profile_id=self.profile_id,
                profile_version=profile_version, score=91.0,
                missing=[], components={},
            ))

    def test_unicode_profile_roundtrips_through_storage_and_json_backup_exports(self):
        profile = self.store.profile(self.profile_id)
        self.assertEqual(profile["name"], "Ana Íñiguez 東京 🚀")
        self.assertEqual(profile["facts"][0]["text"], self.profile["facts"][0]["text"])
        self.assertEqual(profile["answers"][0]["text"], self.profile["answers"][0]["text"])

        exported = export_profile_json(self.store, self.profile_id)
        self.assertIn("Análisis de datos", exported)
        self.assertIn("東京", exported)
        self.assertNotIn("\\u6771", exported)
        parsed = json.loads(exported)
        self.assertEqual(parsed["profile"]["name"], profile["name"])
        self.assertEqual(parsed["facts"][0]["text"], self.profile["facts"][0]["text"])
        self.assertEqual(parsed["profile_versions"][0]["answers"][0]["text"],
                         self.profile["answers"][0]["text"])

        backup = export_profile_backup(self.store, self.profile_id)
        self.assertEqual(backup["profile"]["name"], profile["name"])
        self.assertEqual(backup["facts"][0]["text"], self.profile["facts"][0]["text"])
        self.assertEqual(backup["jobs"][0]["title"], self.job["title"])
        self.assertEqual(backup["jobs"][0]["company"], self.job["company"])

    def test_unicode_jobs_csv_export_preserves_original_text(self):
        rows = list(csv.DictReader(export_jobs_csv(self.store, self.profile_id).splitlines()))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], self.job["title"])
        self.assertEqual(rows[0]["company"], self.job["company"])
        self.assertEqual(rows[0]["description"], self.job["description"])
        self.assertEqual(rows[0]["location"], self.job["location"])

    def test_unicode_search_uses_casefold_and_preserves_source_fields(self):
        criteria = {
            "required_keywords": ["ANÁLISIS DE DATOS", "日本語"],
            "exact_phrases": ["Compañía Ñandú"],
            "optional_keywords": ["Größe"],
        }
        result = evaluate_search(criteria, self.job)
        self.assertTrue(result["matched"], result)
        filtered = filter_jobs([self.job], criteria)
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["title"], self.job["title"])
        self.assertEqual(filtered[0]["company"], self.job["company"])
        self.assertEqual(filtered[0]["description"], self.job["description"])
        self.assertEqual(filtered[0]["search_evidence"]["optional_matches"], [])

    def test_unicode_search_matches_equivalent_nfc_and_nfd_forms_without_mutating_source(self):
        nfd_job = {
            **self.job,
            "title": unicodedata.normalize("NFD", self.job["title"]),
            "company": unicodedata.normalize("NFD", self.job["company"]),
            "description": unicodedata.normalize("NFD", self.job["description"]),
            "location": unicodedata.normalize("NFD", self.job["location"]),
        }
        nfc_criteria = {
            "required_keywords": [
                unicodedata.normalize("NFC", "ANÁLISIS DE DATOS"),
                unicodedata.normalize("NFC", "Compañía Ñandú"),
            ],
            "exact_phrases": [unicodedata.normalize("NFC", "Compañía Ñandú")],
            "optional_keywords": [unicodedata.normalize("NFC", "Ingeniera de Datos")],
        }
        self.assertTrue(evaluate_search(nfc_criteria, nfd_job)["matched"])
        filtered = filter_jobs([nfd_job], nfc_criteria)
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["title"], nfd_job["title"])
        self.assertEqual(filtered[0]["company"], nfd_job["company"])
        self.assertEqual(filtered[0]["description"], nfd_job["description"])

        nfd_criteria = {
            "required_keywords": [unicodedata.normalize("NFD", "ANÁLISIS DE DATOS")],
            "exact_phrases": [unicodedata.normalize("NFD", "Compañía Ñandú")],
        }
        self.assertTrue(evaluate_search(nfd_criteria, self.job)["matched"])

        excluded = evaluate_search(
            {**nfc_criteria, "excluded_keywords": [unicodedata.normalize("NFC", "COMPAÑÍA ÑANDÚ")]},
            nfd_job,
        )
        self.assertFalse(excluded["matched"], excluded)
        self.assertIn("EXCLUDED_KEYWORD", " ".join(excluded["reasons"]))

    def test_unicode_search_prefilter_matches_equivalent_nfc_and_nfd_forms(self):
        from services.discovery.cheap_prefilter import prefilter_postings

        nfd_job = {
            **self.job,
            "title": unicodedata.normalize("NFD", self.job["title"]),
            "company": unicodedata.normalize("NFD", self.job["company"]),
            "description": unicodedata.normalize("NFD", self.job["description"]),
            "skills": [unicodedata.normalize("NFD", skill) for skill in self.job["skills"]],
            "location": unicodedata.normalize("NFD", self.job["location"]),
        }
        criteria = {
            "include_titles": [unicodedata.normalize("NFC", "Ingeniera de Datos — Análisis")],
            "required_keywords": [unicodedata.normalize("NFC", "ANÁLISIS DE DATOS")],
            "exact_phrases": [unicodedata.normalize("NFC", "Compañía Ñandú")],
        }
        result = prefilter_postings([nfd_job], criteria)
        self.assertEqual(result["candidates"], [nfd_job])
        self.assertEqual(result["rejected"], [])
        filtered = filter_jobs(result["candidates"], criteria)
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["title"], nfd_job["title"])
        self.assertEqual(filtered[0]["company"], nfd_job["company"])
        self.assertEqual(filtered[0]["description"], nfd_job["description"])

        excluded = prefilter_postings(
            [nfd_job],
            {**criteria, "excluded_keywords": [unicodedata.normalize("NFC", "COMPAÑÍA ÑANDÚ")]},
        )
        self.assertEqual(excluded["candidates"], [])
        self.assertEqual(excluded["rejected"], [nfd_job])


if __name__ == "__main__":
    unittest.main()
