"""Deterministic claim checks, format corruption and concurrent font use."""
import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from docx import Document
from pypdf import PdfReader
from services.documents import tailor
from services.documents.cover_letter import _approved_company_context
from services.documents.errors import PreparationError
from services.documents.render import render_pdf
from services.documents.validation import (
    cover_letter_has_job_identity, validate_assertions,
    validate_document_job_binding, validate_formats,
)


class DocumentValidationUnitTests(unittest.TestCase):
    def test_empty_job_identity_is_not_present_and_resume_requires_bound_fingerprint(self):
        job = {
            "id": "job-a", "title": "Engineer", "company": "Example",
            "skills": ["Python"], "description": "Build Python systems.",
            "attributes": {},
        }
        self.assertFalse(cover_letter_has_job_identity({
            "job_id": "", "job_snapshot": {"id": "   "},
        }))
        with self.assertRaises(PreparationError) as error:
            validate_document_job_binding({
                "kind": "cover-letter",
                "generation_context": {
                    "job_id": "",
                    "job_snapshot": {"title": "Engineer"},
                },
            }, job)
        self.assertEqual(error.exception.code, "DOCUMENT_JOB_IDENTITY_MISSING")

        fingerprint = tailor.target_fingerprint(job)
        validate_document_job_binding({
            "kind": "resume",
            "generation_context": {
                "jd_quality_audit": {
                    "job_id": "job-a", "job_fingerprint": fingerprint,
                },
            },
        }, job)
        for context, code in (
            ({"jd_quality_audit": {"job_fingerprint": fingerprint}},
             "DOCUMENT_JOB_IDENTITY_MISSING"),
            ({"job_id": "job-a",
              "jd_quality_audit": {"job_id": "job-a", "job_fingerprint": "0" * 64}},
             "DOCUMENT_JOB_MISMATCH"),
            ({"job_id": "",
              "jd_quality_audit": {"job_id": "job-a", "job_fingerprint": fingerprint}},
             "DOCUMENT_JOB_MISMATCH"),
        ):
            with self.subTest(context=context), self.assertRaises(PreparationError) as error:
                validate_document_job_binding({
                    "kind": "resume", "generation_context": context,
                }, job)
            self.assertEqual(error.exception.code, code)

    def test_verified_company_label_does_not_break_or_loosen_job_binding(self):
        job = {
            "id": "job-a", "title": "Engineer", "company": "Example Systems",
            "skills": ["Python"], "description": "Build Python systems.",
            "attributes": {},
        }

        def letter(company, identity):
            return {"kind": "cover-letter", "generation_context": {
                "job_id": "job-a",
                "job_snapshot": {**job, "company": company,
                                 "attributes": {"company_identity": identity}},
            }}

        validate_document_job_binding(letter("Example Systems", "VERIFIED"), job)
        for company, identity in (("Other Employer", "VERIFIED"),
                                  ("Example Systems", "USER_ENTERED_UNVERIFIED")):
            with self.subTest(company=company, identity=identity), \
                    self.assertRaises(PreparationError) as error:
                validate_document_job_binding(letter(company, identity), job)
            self.assertEqual(error.exception.code, "DOCUMENT_JOB_MISMATCH")

    def test_non_string_company_context_source_url_is_rejected_without_attribute_error(self):
        content = "Example builds regional infrastructure."
        context = {
            "id": "context-1", "company_id": "company-1",
            "company_source_id": "source-1", "content_origin": "USER_PROVIDED",
            "content_status": "UNVERIFIED", "version": 1,
            "source_host": "example.test", "content": content,
            "source_url": 123, "verified_domain": "example.test",
            "source_identity_method": "VERIFIED_EXISTING_DOMAIN",
            "identity_status": "VERIFIED",
            "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
            "reviewed_at": "2026-01-01", "user_reviewed": True,
            "user_approved": True,
        }
        job = {
            "id": "job-a", "title": "Engineer", "company": "Example Systems",
            "skills": ["Python"], "description": "Build Python systems.",
            "attributes": {"approved_company_context": context},
        }
        self.assertIsNone(_approved_company_context(job, "profile"))
        with self.assertRaises(PreparationError) as error:
            validate_document_job_binding({
                "kind": "cover-letter",
                "generation_context": {
                    "job_id": "job-a",
                    "job_snapshot": {
                        "title": "Different title", "company": "Example Systems",
                        "skills": ["Python"],
                        "description": "Build Python systems.",
                    },
                },
            }, job, profile_id="profile")
        self.assertEqual(error.exception.code, "DOCUMENT_JOB_MISMATCH")

    def test_claim_evidence_records_protected_experience_and_education_fields(self):
        profile = {'name': 'Alex', 'email': 'alex@example.test', 'facts': [
            {'fact_id': 'work', 'kind': 'experience',
             'text': 'Managed Northstar Systems from 2020 to 2024; restored service 35 percent faster.',
             'verified': True, 'user_approved': True, 'confidence': 100, 'source': 'fixture'},
            {'fact_id': 'degree', 'kind': 'education',
             'text': 'Bachelor of Science, North Valley University, 2018.',
             'verified': True, 'user_approved': True, 'confidence': 100, 'source': 'fixture'},
        ]}
        evidence = validate_assertions(
            'resume',
            ['Alex', 'alex@example.test', profile['facts'][0]['text'], profile['facts'][1]['text']],
            profile, ['work', 'degree'])

        self.assertEqual(evidence['strategy'], 'DETERMINISTIC_EXACT_FACT_PRESERVATION')
        claims = {claim['fact_id']: claim for claim in evidence['claims']}
        self.assertEqual(set(claims), {'work', 'degree'})
        self.assertEqual(claims['work']['kind'], 'experience')
        self.assertEqual(claims['degree']['kind'], 'education')
        self.assertEqual(claims['work']['decision'], 'PRESERVED_EXACT')
        self.assertEqual(claims['work']['protected_fields'], [
            'FACT_TEXT', 'DATE_TOKENS', 'NUMERIC_TOKENS',
            'EMPLOYER_TEXT_WITHIN_EXPERIENCE_FACT'])
        self.assertEqual(claims['work']['protected_token_counts'], {'dates': 2, 'numbers': 3})
        self.assertNotIn('token_sha256', claims['work'])
        self.assertNotIn('fact_sha256', claims['work'])
        self.assertNotIn('text', claims['work'])

    def test_claim_mutations_to_metrics_dates_employers_or_degrees_are_rejected(self):
        text = 'Managed Northstar Systems from 2020 to 2024; restored service 35 percent faster.'
        profile = {'name': 'Alex', 'email': 'alex@example.test', 'facts': [
            {'fact_id': 'work', 'kind': 'experience', 'text': text,
             'verified': True, 'user_approved': True, 'confidence': 100, 'source': 'fixture'},
            {'fact_id': 'degree', 'kind': 'education',
             'text': 'Bachelor of Science, North Valley University, 2018.',
             'verified': True, 'user_approved': True, 'confidence': 100, 'source': 'fixture'},
        ]}
        mutations = [
            'Managed Northstar Systems from 2020 to 2025; restored service 35 percent faster.',
            'Managed Northstar Systems from 2020 to 2024; restored service 45 percent faster.',
            'Managed Southstar Systems from 2020 to 2024; restored service 35 percent faster.',
            'Bachelor of Arts, North Valley University, 2018.',
            'Bachelor of Science, South Valley University, 2018.',
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation), self.assertRaises(PreparationError) as error:
                if mutation.startswith('Bachelor'):
                    paragraphs = ['Alex', 'alex@example.test', text, mutation]
                else:
                    paragraphs = ['Alex', 'alex@example.test', mutation,
                                  profile['facts'][1]['text']]
                validate_assertions('resume', paragraphs, profile, ['work', 'degree'])
            self.assertEqual(error.exception.code, 'UNSUPPORTED_CLAIM')

    def test_assertions_reject_unapproved_ids_added_prose_and_changed_identity(self):
        profile={'name':'Alex','email':'alex@example.test','facts':[
            {'fact_id':'skill','text':'Python','verified':True,'user_approved':True,'confidence':100,'source':'fixture'},
            {'fact_id':'pending','text':'SQL','verified':True,'user_approved':False,'confidence':100,'source':'fixture'}]}
        for paragraphs,ids in [(['Alex','alex@example.test','SQL'],['pending']),
                (['Alex','alex@example.test','Python expert'],['skill']),
                (['Other','alex@example.test','Python'],['skill']),
                (['Alex','alex@example.test','Python','Python'],['skill','skill'])]:
            with self.subTest(paragraphs=paragraphs),self.assertRaises(PreparationError) as error:
                validate_assertions('resume',paragraphs,profile,ids)
            self.assertEqual(error.exception.code,'UNSUPPORTED_CLAIM')

    def test_parallel_pdf_rendering_and_format_corruption(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            texts=['Δοκιμή Система résumé '+str(i) for i in range(8)]
            def render(i):
                path=root/f'{i}.pdf';render_pdf(path,[texts[i]])
                return PdfReader(path).pages[0].extract_text().strip()
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertEqual(list(pool.map(render,range(8))),texts)
            paths={'pdf':root/'0.pdf','docx':root/'test.docx','txt':root/'test.txt'}
            doc=Document();doc.add_paragraph(texts[0]);doc.save(paths['docx'])
            paths['txt'].write_text(texts[0]+'\n',encoding='utf-8')
            validate_formats(paths,[texts[0]])
            for fmt in ('txt','pdf','docx'):
                original=paths[fmt].read_bytes()
                if fmt=='txt':paths[fmt].write_text('Changed\n',encoding='utf-8')
                elif fmt=='pdf':render_pdf(paths[fmt],['Changed'])
                else:
                    doc=Document();doc.add_paragraph('Changed');doc.save(paths[fmt])
                with self.subTest(format=fmt),self.assertRaises(PreparationError) as error:
                    validate_formats(paths,[texts[0]])
                self.assertEqual(error.exception.code,'DOCUMENT_CONTENT_MISMATCH')
                paths[fmt].write_bytes(original)
