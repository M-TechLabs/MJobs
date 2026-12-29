"""Generation and automatic use reject unsupported or corrupted assertions."""
import hashlib
import shutil
import unittest
from unittest.mock import patch
from pathlib import Path

from docx import Document
import httpx
from pypdf import PdfReader
from sqlalchemy import select, update

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from services.discovery.pipeline import discover
from services.documents import generate
from services.documents import tailor
from services.documents.history import application_documents
from services.applications.mock_adapter import apply_mock
from tests.integration import test_document_provenance as fixtures
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


class DocumentValidationTests(unittest.TestCase):
    setUp = fixtures.DocumentProvenanceTests.setUp
    tearDown = fixtures.DocumentProvenanceTests.tearDown

    def _replace_document_from_other_application(self, target_app, source_app, kind):
        with self.store.engine.connect() as connection:
            target = dict(connection.execute(select(m.documents).where(
                m.documents.c.application_id == target_app,
                m.documents.c.kind == kind,
            )).mappings().one())
            source = dict(connection.execute(select(m.documents).where(
                m.documents.c.application_id == source_app,
                m.documents.c.kind == kind,
            )).mappings().one())
        for relative in source["files"].values():
            destination = self.root / target_app / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.root / source_app / relative, destination)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == target["id"],
            ).values(
                files=source["files"],
                fact_ids=source["fact_ids"],
                sha256=source["sha256"],
                template=source["template"],
                generation_model=source["generation_model"],
                generation_context=source["generation_context"],
            ))

    def test_materials_prepared_for_another_job_never_reach_browser(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
            jobs = {job["requisition"]: job for job in self.store.jobs("fixture")}
            app_a = generate.prepare(self.store, jobs["A"]["id"], "fixture", self.root)
            app_b = generate.prepare(self.store, jobs["B"]["id"], "fixture", self.root)
            self._replace_document_from_other_application(app_a, app_b, "resume")
            self._replace_document_from_other_application(app_b, app_a, "cover-letter")
            for target in (app_a, app_b):
                with self.subTest(target=target), \
                        patch("services.applications.mock_adapter.sync_playwright") as browser:
                    with self.assertRaises(generate.PreparationError) as error:
                        apply_mock(self.store, target, origin, self.root)
                    browser.assert_not_called()
                    self.assertEqual(error.exception.code, "DOCUMENT_JOB_MISMATCH")
                self.assertEqual(self.store.application(target)["state"], "REVIEW_REQUIRED")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_cover_letter_content_tampering_fails_before_browser(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
            app = generate.prepare(self.store, self.store.jobs()[0]["id"], "fixture", self.root)
            row = next(document for document in application_documents(self.store, app)
                       if document["kind"] == "cover-letter")
            path = self.root / app / row["files"]["docx"]
            document = Document(path)
            document.add_paragraph("Invented certification")
            document.save(path)
            with self.store.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == row["id"],
                ).values(sha256={
                    **row["sha256"],
                    "docx": hashlib.sha256(path.read_bytes()).hexdigest(),
                }))
            with patch("services.applications.mock_adapter.sync_playwright") as browser:
                with self.assertRaises(generate.PreparationError) as error:
                    apply_mock(self.store, app, origin, self.root)
                browser.assert_not_called()
            self.assertEqual(error.exception.code, "UNSUPPORTED_CLAIM")
            self.assertEqual(self.store.application(app)["state"], "REVIEW_REQUIRED")
            self.assertEqual(self.store.count("application_attempts"), 0)
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_swapped_legacy_job_specific_cover_letter_is_flagged_and_rejected(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
            jobs = {job["requisition"]: job for job in self.store.jobs("fixture")}
            app_a = generate.prepare(self.store, jobs["A"]["id"], "fixture", self.root)
            app_b = generate.prepare(self.store, jobs["B"]["id"], "fixture", self.root)
            self._replace_document_from_other_application(app_a, app_b, "cover-letter")
            with self.store.engine.connect() as connection:
                row = dict(connection.execute(select(m.documents).where(
                    m.documents.c.application_id == app_a,
                    m.documents.c.kind == "cover-letter",
                )).mappings().one())
            context = {**row["generation_context"]}
            context.pop("job_id", None)
            self.assertNotIn("id", context["job_snapshot"])
            with self.store.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == row["id"],
                ).values(
                    template="job-specific-approved-facts-v1",
                    generation_context=context,
                ))
            legacy = next(
                document for document in application_documents(self.store, app_a, self.root)
                if document["kind"] == "cover-letter"
            )
            self.assertTrue(legacy["legacy_job_context_missing"])
            with patch("services.applications.mock_adapter.sync_playwright") as browser:
                with self.assertRaises(generate.PreparationError) as error:
                    apply_mock(self.store, app_a, origin, self.root)
                browser.assert_not_called()
            self.assertEqual(error.exception.code, "DOCUMENT_JOB_IDENTITY_MISSING")
            self.assertEqual(self.store.application(app_a)["state"], "REVIEW_REQUIRED")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_swapped_tailored_resume_with_rewritten_job_ids_is_rejected_by_fingerprint(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
            jobs = {job["requisition"]: job for job in self.store.jobs("fixture")}
            app_a = generate.prepare(self.store, jobs["A"]["id"], "fixture", self.root)
            app_b = generate.prepare(self.store, jobs["B"]["id"], "fixture", self.root,
                                     tailor_resume=True)
            self._replace_document_from_other_application(app_a, app_b, "resume")
            with self.store.engine.connect() as connection:
                row = dict(connection.execute(select(m.documents).where(
                    m.documents.c.application_id == app_a,
                    m.documents.c.kind == "resume",
                )).mappings().one())
            context = {**row["generation_context"]}
            audit = {**context["jd_quality_audit"]}
            expected = tailor.target_fingerprint(jobs["A"])
            self.assertNotEqual(context["target_fingerprint"], expected)
            self.assertNotEqual(audit["job_fingerprint"], expected)
            context["job_id"] = jobs["A"]["id"]
            context["job_title"] = jobs["A"]["title"]
            context["job_skills"] = list(jobs["A"]["skills"])
            audit["job_id"] = jobs["A"]["id"]
            context["jd_quality_audit"] = audit
            with self.store.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == row["id"],
                ).values(generation_context=context))
            with patch("services.applications.mock_adapter.sync_playwright") as browser:
                with self.assertRaises(generate.PreparationError) as error:
                    apply_mock(self.store, app_a, origin, self.root)
                browser.assert_not_called()
            self.assertEqual(error.exception.code, "DOCUMENT_JOB_MISMATCH")
            self.assertEqual(self.store.application(app_a)["state"], "REVIEW_REQUIRED")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_swapped_tailored_resume_with_stripped_job_ids_is_rejected(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
            jobs = {job["requisition"]: job for job in self.store.jobs("fixture")}
            app_a = generate.prepare(self.store, jobs["A"]["id"], "fixture", self.root)
            app_b = generate.prepare(self.store, jobs["B"]["id"], "fixture", self.root,
                                     tailor_resume=True)
            self._replace_document_from_other_application(app_a, app_b, "resume")
            with self.store.engine.connect() as connection:
                row = dict(connection.execute(select(m.documents).where(
                    m.documents.c.application_id == app_a,
                    m.documents.c.kind == "resume",
                )).mappings().one())
            context = {**row["generation_context"]}
            context.pop("job_id", None)
            audit = {**context["jd_quality_audit"]}
            audit.pop("job_id", None)
            context["jd_quality_audit"] = audit
            with self.store.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == row["id"],
                ).values(generation_context=context))
            with patch("services.applications.mock_adapter.sync_playwright") as browser:
                with self.assertRaises(generate.PreparationError) as error:
                    apply_mock(self.store, app_a, origin, self.root)
                browser.assert_not_called()
            self.assertEqual(error.exception.code, "DOCUMENT_JOB_IDENTITY_MISSING")
            self.assertEqual(self.store.application(app_a)["state"], "REVIEW_REQUIRED")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_rewritten_job_id_on_wrong_job_cover_letter_is_rejected_by_snapshot(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
            jobs = {job["requisition"]: job for job in self.store.jobs("fixture")}
            app_a = generate.prepare(self.store, jobs["A"]["id"], "fixture", self.root)
            app_b = generate.prepare(self.store, jobs["B"]["id"], "fixture", self.root)
            self._replace_document_from_other_application(app_a, app_b, "cover-letter")
            with self.store.engine.connect() as connection:
                row = dict(connection.execute(select(m.documents).where(
                    m.documents.c.application_id == app_a,
                    m.documents.c.kind == "cover-letter",
                )).mappings().one())
            context = {**row["generation_context"]}
            self.assertEqual(context["job_snapshot"]["title"], jobs["B"]["title"])
            self.assertNotEqual(jobs["B"]["title"], jobs["A"]["title"])
            context["job_id"] = jobs["A"]["id"]
            with self.store.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == row["id"],
                ).values(generation_context=context))
            with patch("services.applications.mock_adapter.sync_playwright") as browser:
                with self.assertRaises(generate.PreparationError) as error:
                    apply_mock(self.store, app_a, origin, self.root)
                browser.assert_not_called()
            self.assertEqual(error.exception.code, "DOCUMENT_JOB_MISMATCH")
            self.assertEqual(self.store.application(app_a)["state"], "REVIEW_REQUIRED")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_legacy_generic_cover_letter_without_job_identity_is_rejected_before_browser(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
            app = generate.prepare(self.store, self.store.jobs()[0]["id"], "fixture", self.root)
            with self.store.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.application_id == app,
                    m.documents.c.kind == "cover-letter",
                ).values(
                    template="verified-facts-v1",
                    generation_model="deterministic-fact-copy-v1",
                    generation_context=None,
                ))
            legacy = next(
                document for document in application_documents(self.store, app, self.root)
                if document["kind"] == "cover-letter"
            )
            self.assertTrue(legacy["legacy_job_context_missing"])
            with patch("services.applications.mock_adapter.sync_playwright") as browser:
                with self.assertRaises(generate.PreparationError) as error:
                    apply_mock(self.store, app, origin, self.root)
                browser.assert_not_called()
            self.assertEqual(error.exception.code, "DOCUMENT_JOB_IDENTITY_MISSING")
            self.assertEqual(self.store.application(app)["state"], "REVIEW_REQUIRED")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_unicode_readback_and_validation_receipts(self):
        self.store.save_profile(dict(PROFILE, facts=[dict(PROFILE['facts'][0], text='Δοκιμή Python Система résumé')]))
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
            verify_discovered_jobs(self.store)
            app = generate.prepare(self.store, self.store.jobs()[0]['id'], 'fixture', self.root)
        for row in application_documents(self.store, app):
            paths = {ext: self.root/app/file for ext,file in row['files'].items()}
            expected = paths['txt'].read_text(encoding='utf-8').split()
            self.assertEqual(' '.join(p.text for p in Document(paths['docx']).paragraphs).split(), expected)
            self.assertEqual(' '.join(p.extract_text() for p in PdfReader(paths['pdf']).pages).split(), expected)
        with self.store.engine.connect() as c:
            receipts = c.execute(select(m.audit).where(m.audit.c.entity_id==app,m.audit.c.action=='DOCUMENTS_VALIDATED')).mappings().all()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]['payload']['validator'], 'exact-approved-facts-v5-claim-preservation')
        self.assertEqual(len(receipts[0]['payload']['documents']), 2)
        for row in application_documents(self.store, app):
            claim_validation = row['generation_context']['claim_validation']
            self.assertEqual(claim_validation['strategy'], 'DETERMINISTIC_EXACT_FACT_PRESERVATION')
            self.assertEqual(claim_validation['keep_drop_authority'], 'TEMPLATE_AND_USER_SELECTION')
            self.assertTrue(claim_validation['claims'])
        for record in receipts[0]['payload']['documents']:
            self.assertIn('claim_validation', record)

    def test_claim_ledger_is_profile_scoped_persisted_and_redacted(self):
        facts = [
            {'id': 'work', 'kind': 'experience',
             'text': 'Applied Python at Northstar Systems from 2020 to 2024; reduced processing time 35 percent.',
             'source': 'synthetic-test-profile', 'verified': True,
             'user_approved': True, 'confidence': 100},
            {'id': 'degree', 'kind': 'education',
             'text': 'Bachelor of Science, North Valley University, 2018.',
             'source': 'synthetic-test-profile', 'verified': True,
             'user_approved': True, 'confidence': 100},
        ]
        self.store.save_profile(dict(PROFILE, facts=facts))
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
            verify_discovered_jobs(self.store)
            job = self.store.jobs()[0]
            application_id = generate.prepare(self.store, job['id'], 'fixture', self.root)
        resume = next(row for row in application_documents(self.store, application_id)
                      if row['kind'] == 'resume')
        evidence = resume['generation_context']['claim_validation']
        by_id = {claim['fact_id']: claim for claim in evidence['claims']}
        self.assertEqual(by_id['work']['kind'], 'experience')
        self.assertIn('EMPLOYER_TEXT_WITHIN_EXPERIENCE_FACT',
                      by_id['work']['protected_fields'])
        self.assertIn('DEGREE_TEXT_WITHIN_EDUCATION_FACT',
                      by_id['degree']['protected_fields'])
        self.assertEqual(by_id['work']['protected_token_counts'], {'dates': 2, 'numbers': 3})
        serialized_evidence = str(evidence)
        self.assertNotIn('Northstar Systems', serialized_evidence)
        self.assertNotIn('North Valley University', serialized_evidence)
        self.assertNotIn('2020', serialized_evidence)
        with self.store.engine.connect() as connection:
            receipt = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == 'DOCUMENTS_VALIDATED')).mappings().one()
        audit_claims = next(row['claim_validation'] for row in receipt['payload']['documents']
                            if row['id'] == resume['id'])
        self.assertEqual(audit_claims, evidence)

        other_facts = [dict(row) for row in facts]
        other_facts[0]['text'] = other_facts[0]['text'].replace(
            'Northstar Systems', 'Southstar Systems')
        self.store.save_profile(dict(PROFILE, id='other', name='Other Fixture', facts=other_facts))
        other_application = generate.prepare(self.store, job['id'], 'other', self.root)
        other_resume = next(row for row in application_documents(self.store, other_application)
                            if row['kind'] == 'resume')
        other_claims = {claim['fact_id']: claim for claim in
                        other_resume['generation_context']['claim_validation']['claims']}
        self.assertEqual(set(other_claims), set(by_id))
        self.assertEqual(other_claims['work']['decision'], 'PRESERVED_EXACT')
        self.assertNotEqual(other_resume['application_id'], resume['application_id'])
        first_text = (self.root / resume['application_id'] /
                      resume['files']['txt']).read_text(encoding='utf-8')
        other_text = (self.root / other_resume['application_id'] /
                      other_resume['files']['txt']).read_text(encoding='utf-8')
        self.assertIn('Northstar Systems', first_text)
        self.assertIn('Southstar Systems', other_text)

    def test_avoid_list_blocks_generated_resume_before_new_revision_and_keeps_history(self):
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
            verify_discovered_jobs(self.store)
            job = self.store.jobs()[0]
            app = generate.prepare(self.store, job['id'], 'fixture', self.root)
            before = application_documents(self.store, app)
            files = {str(path): path.read_bytes() for path in (self.root / app).rglob('*') if path.is_file()}
            self.store.save_profile(dict(PROFILE, preferences={'avoid_terms': ['python']}))
            with self.assertRaises(generate.PreparationError) as error:
                generate.prepare(self.store, job['id'], 'fixture', self.root)
            with patch('services.applications.mock_adapter.sync_playwright') as browser:
                with self.assertRaises(generate.PreparationError) as apply_error:
                    apply_mock(self.store, app, origin, self.root)
                browser.assert_not_called()
            self.assertEqual(apply_error.exception.code, 'AVOID_LIST_BLOCKED')
            self.assertEqual(self.store.application(app)['state'], 'REVIEW_REQUIRED')
        self.assertEqual(error.exception.code, 'AVOID_LIST_BLOCKED')
        self.assertIn('resume', str(error.exception))
        self.assertIn('python', str(error.exception).casefold())
        self.assertNotIn('Northstar Systems', str(error.exception))
        after = application_documents(self.store, app, self.root)
        self.assertEqual([(row['id'], row['version']) for row in after],
                         [(row['id'], row['version']) for row in before])
        self.assertTrue(all('python' in row['avoid_list_error'].casefold()
                            for row in after if row['kind'] in {'resume', 'cover-letter'}))
        self.assertEqual(files, {str(path): path.read_bytes() for path in (self.root / app).rglob('*') if path.is_file()})

    def test_avoid_terms_are_profile_scoped_and_not_copied_into_document_context(self):
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
            verify_discovered_jobs(self.store)
            job = self.store.jobs()[0]
            self.store.save_profile(dict(PROFILE, preferences={'avoid_terms': ['Python']}))
            other_facts = [dict(fact, id=f"other-{fact['id']}") for fact in PROFILE['facts']]
            self.store.save_profile(dict(PROFILE, id='other', name='Other Fixture',
                                         facts=other_facts, preferences={'avoid_terms': []}))
            with self.assertRaises(generate.PreparationError) as error:
                generate.prepare(self.store, job['id'], 'fixture', self.root)
            self.assertEqual(error.exception.code, 'AVOID_LIST_BLOCKED')
            app = generate.prepare(self.store, job['id'], 'other', self.root)
            rows = application_documents(self.store, app)
            for row in rows:
                self.assertNotIn('avoid_terms', row['generation_context'])

    def test_avoid_list_blocks_cover_letter_before_any_revision_is_activated(self):
        self.store.save_profile(dict(PROFILE, preferences={'avoid_terms': ['Application for']}))
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
            verify_discovered_jobs(self.store)
            with self.assertRaises(generate.PreparationError) as error:
                generate.prepare(self.store, self.store.jobs()[0]['id'], 'fixture', self.root)
        self.assertEqual(error.exception.code, 'AVOID_LIST_BLOCKED')
        self.assertIn('cover letter', str(error.exception))
        self.assertIn('Application for', str(error.exception))
        self.assertEqual(self.store.count('documents'), 0)

    def test_unsupported_claim_or_glyph_preserves_prior_documents(self):
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture'); verify_discovered_jobs(self.store); job=self.store.jobs()[0]
            app=generate.prepare(self.store, job['id'], 'fixture', self.root)
            before=application_documents(self.store,app); old_app=self.store.application(app)
            files={str(p):p.read_bytes() for p in (self.root/app).rglob('*') if p.is_file()}
            self.store.save_profile(dict(PROFILE, facts=[dict(PROFILE['facts'][0],text='Python systems')]))
            with patch('services.documents.generate.compose_paragraphs',return_value={'resume':['Alex Fixture','alex@example.test','Invented certification'], 'cover-letter':['Alex Fixture']}):
                with self.assertRaises(generate.PreparationError) as error:
                    generate.prepare(self.store,job['id'],'fixture',self.root)
            self.assertEqual(error.exception.code,'UNSUPPORTED_CLAIM')
            with patch('services.documents.generate.compose_paragraphs', return_value={
                    'resume': ['Alex Fixture', 'alex@example.test',
                               'Python at Northstar Systems from 2025 with a 95 percent success rate'],
                    'cover-letter': ['unused']}):
                with self.assertRaises(generate.PreparationError) as error:
                    generate.prepare(self.store, job['id'], 'fixture', self.root)
            self.assertEqual(error.exception.code, 'UNSUPPORTED_CLAIM')
            self.assertIn('approved facts', str(error.exception))
            self.store.save_profile(dict(PROFILE, facts=[dict(PROFILE['facts'][0],text='Python 中文 systems')]))
            with self.assertRaises(generate.PreparationError) as error:
                generate.prepare(self.store,job['id'],'fixture',self.root)
            self.assertEqual(error.exception.code,'DOCUMENT_UNSUPPORTED_GLYPH')
            self.assertEqual(application_documents(self.store,app),before)
            self.assertEqual(self.store.application(app),old_app)
            self.assertEqual(files,{str(p):p.read_bytes() for p in (self.root/app).rglob('*') if p.is_file()})

    def test_legacy_hash_valid_unsupported_resume_never_reaches_browser(self):
        with fixture_server() as origin:
            discover(self.store,origin,'fixture')
            verify_discovered_jobs(self.store)
            app=generate.prepare(self.store,self.store.jobs()[0]['id'],'fixture',self.root)
            row=next(r for r in application_documents(self.store,app) if r['kind']=='resume')
            path=self.root/app/row['files']['docx']
            doc=Document(path);doc.add_paragraph('Invented certification');doc.save(path)
            with self.store.engine.begin() as c:
                c.execute(update(m.documents).where(m.documents.c.id==row['id']).values(sha256={**row['sha256'],'docx':hashlib.sha256(path.read_bytes()).hexdigest()}))
            with patch('services.applications.mock_adapter.sync_playwright') as browser:
                with self.assertRaises(generate.PreparationError) as error:
                    apply_mock(self.store,app,origin,self.root)
                browser.assert_not_called()
            self.assertEqual(error.exception.code,'UNSUPPORTED_CLAIM')
            self.assertEqual(self.store.application(app)['state'],'REVIEW_REQUIRED')
            generate.prepare(self.store,self.store.application(app)['job_id'],'fixture',self.root)
            self.assertEqual(self.store.application(app)['state'],'PREPARED')
            self.assertEqual(self.store.application(app)['document_version'],2)
