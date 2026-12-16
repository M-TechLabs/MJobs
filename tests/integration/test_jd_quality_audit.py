"""Prepared resumes persist the local JD audit with their fact provenance."""
from copy import deepcopy
import hashlib
from io import BytesIO
import unittest
from unittest.mock import patch

from docx import Document
from pypdf import PdfReader

from sqlalchemy import select, update

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.documents.history import application_documents
from services.documents.errors import PreparationError
from services.documents.quality_audit import audit_saved_resume
from services.documents.tailor import target_fingerprint
from tests.integration import test_document_provenance as fixtures
from tests.integration.test_spine import PROFILE


class JDQualityAuditIntegrationTests(unittest.TestCase):
    setUp = fixtures.DocumentProvenanceTests.setUp
    tearDown = fixtures.DocumentProvenanceTests.tearDown

    def test_prepared_resume_persists_versioned_audit_and_receipt_binding(self):
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
            job = self.store.jobs()[0]
            with self.store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == job['id']).values(
                    skills=['Python', 'SQL', 'Kubernetes']))

            application_id = prepare(
                self.store, job['id'], 'fixture', self.root, tailor_resume=True)

        resume = next(row for row in application_documents(self.store, application_id)
                      if row['kind'] == 'resume')
        audit = resume['generation_context']['jd_quality_audit']
        saved_job = self.store.job(job['id'])
        self.assertEqual(audit['schema_version'], 1)
        self.assertEqual(audit['max_regenerations'], 1)
        self.assertEqual(audit['regeneration_count'], 0)
        self.assertEqual(audit['factual_validation'], 'PASS')
        self.assertEqual(audit['job_id'], job['id'])
        self.assertEqual(audit['job_fingerprint'], target_fingerprint(saved_job))
        self.assertEqual(audit['profile_version'], self.store.profile('fixture')['version'])
        self.assertEqual(audit['application_id'], application_id)
        self.assertEqual(audit['document_id'], resume['id'])
        self.assertEqual(audit['document_version'], resume['version'])
        self.assertEqual(audit['artifact_sha256'], resume['sha256'])
        self.assertEqual(audit['before']['keyword_mentions'], [
            {'term': 'Python', 'fact_ids': ['python']},
            {'term': 'SQL', 'fact_ids': ['sql']},
        ])
        self.assertEqual(audit['before']['unsupported_gaps'], ['Kubernetes'])
        self.assertEqual(audit['after'], audit['before'])
        self.assertNotIn('facts_used', audit)

        with self.store.engine.connect() as connection:
            receipt = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == 'DOCUMENTS_VALIDATED')).mappings().one()
        resume_receipt = next(row for row in receipt['payload']['documents']
                              if row['id'] == resume['id'])
        self.assertEqual(resume_receipt['jd_quality_audit'], audit)
        self.assertEqual(resume_receipt['sha256'], resume['sha256'])

        reopened = type(self.store)(self.store.url)
        try:
            reopened_resume = next(row for row in application_documents(reopened, application_id)
                                   if row['id'] == resume['id'])
            self.assertEqual(reopened_resume['generation_context']['jd_quality_audit'], audit)
        finally:
            reopened.engine.dispose()

    def test_prepare_regenerates_supported_omission_and_binds_final_artifacts(self):
        profile = dict(PROFILE, facts=[
            dict(PROFILE['facts'][0]),
            dict(PROFILE['facts'][1], id='sql-experience', kind='experience',
                 text='Built SQL automation for nightly reports.'),
        ])
        self.store.save_profile(profile)
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
            job = self.store.jobs()[0]
            with self.store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == job['id']).values(
                    skills=['Python', 'SQL']))

            # The fixture injects a deterministic first-pass omission to exercise
            # prepare()'s real local regeneration adapter and publication path.
            from services.documents import generate
            select_bullets = generate.tailor.select_bullet_rows

            def omit_supported_fact(rows, target_job):
                selected, evidence = select_bullets(rows, target_job)
                self.assertIn('sql-experience', [row['fact_id'] for row in selected])
                evidence = dict(evidence)
                evidence['selected_bullet_fact_ids'] = []
                evidence['omitted_bullet_fact_ids'] = ['sql-experience']
                evidence['adjusted'] = True
                return [row for row in selected if row['fact_id'] != 'sql-experience'], evidence

            with patch('services.documents.generate.tailor.select_bullet_rows',
                       side_effect=omit_supported_fact):
                application_id = prepare(
                    self.store, job['id'], 'fixture', self.root, tailor_resume=True)

        resume = next(row for row in application_documents(
            self.store, application_id, self.root) if row['kind'] == 'resume')
        audit = resume['generation_context']['jd_quality_audit']
        self.assertEqual(audit['regeneration_count'], 1)
        self.assertEqual(audit['max_regenerations'], 1)
        self.assertEqual(audit['before']['supported_gaps'], [
            {'term': 'SQL', 'fact_ids': ['sql-experience']},
        ])
        self.assertEqual(audit['after']['supported_gaps'], [])
        self.assertEqual(audit['after']['keyword_mentions'], [
            {'term': 'Python', 'fact_ids': ['python']},
            {'term': 'SQL', 'fact_ids': ['sql-experience']},
        ])
        self.assertEqual(resume['fact_ids'], ['python', 'sql-experience'])
        self.assertEqual(resume['generation_context']['regenerated_fact_ids'],
                         ['sql-experience'])
        self.assertEqual(resume['generation_context']['claim_validation']['claims'][-1]['fact_id'],
                         'sql-experience')
        self.assertEqual(audit['document_id'], resume['id'])
        self.assertEqual(audit['document_version'], resume['version'])
        self.assertEqual(audit['artifact_sha256'], resume['sha256'])

        application_root = self.root / application_id
        outputs = {}
        for format, relative in resume['files'].items():
            data = (application_root / relative).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), resume['sha256'][format])
            self.assertEqual(audit['artifact_sha256'][format], resume['sha256'][format])
            outputs[format] = data
        txt = outputs['txt'].decode('utf-8')
        docx = '\n'.join(row.text for row in Document(BytesIO(outputs['docx'])).paragraphs)
        pdf = '\n'.join(page.extract_text() for page in PdfReader(
            BytesIO(outputs['pdf'])).pages)
        self.assertIn('Built SQL automation for nightly reports.', txt)
        self.assertIn('Built SQL automation for nightly reports.', docx)
        self.assertIn('Built SQL automation for nightly reports.', pdf)
        self.assertEqual(txt.strip(), docx.strip())

        with self.store.engine.connect() as connection:
            receipt = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == 'DOCUMENTS_VALIDATED')).mappings().one()
        resume_receipt = next(row for row in receipt['payload']['documents']
                              if row['id'] == resume['id'])
        self.assertEqual(resume_receipt['fact_ids'], resume['fact_ids'])
        self.assertEqual(resume_receipt['sha256'], resume['sha256'])
        self.assertEqual(resume_receipt['jd_quality_audit'], audit)

    def test_failed_regenerated_factual_receipt_preserves_prior_revision(self):
        profile = dict(PROFILE, facts=[
            dict(PROFILE['facts'][0]),
            dict(PROFILE['facts'][1], id='sql-experience', kind='experience',
                 text='Built SQL automation for nightly reports.'),
        ])
        self.store.save_profile(profile)
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
            job = self.store.jobs()[0]
            with self.store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == job['id']).values(
                    skills=['Python']))

            # Save a valid synthetic revision before making SQL a target skill.
            application_id = prepare(
                self.store, job['id'], 'fixture', self.root, tailor_resume=True)
            prior_resume = next(row for row in application_documents(
                self.store, application_id, self.root) if row['kind'] == 'resume')
            self.assertEqual(prior_resume['version'], 1)
            app_before = self.store.application(application_id)
            prior_artifacts = {
                format: (self.root / application_id / relative).read_bytes()
                for format, relative in prior_resume['files'].items()
            }
            prior_hashes = {
                format: hashlib.sha256(data).hexdigest()
                for format, data in prior_artifacts.items()
            }
            self.assertEqual(prior_hashes, prior_resume['sha256'])
            prior_audit = deepcopy(prior_resume['generation_context']['jd_quality_audit'])
            with self.store.engine.connect() as connection:
                prior_receipt = connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == 'DOCUMENTS_VALIDATED')).mappings().one()['payload']

            with self.store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == job['id']).values(
                    skills=['Python', 'SQL']))

            from services.documents import generate
            select_bullets = generate.tailor.select_bullet_rows
            original_validate = generate.validate_assertions
            original_audit = generate.audit_and_regenerate
            regeneration_calls = {'count': 0}
            selector_calls = {'count': 0}
            validation_calls = {'count': 0}

            def omit_supported_fact(rows, target_job):
                selected, evidence = select_bullets(rows, target_job)
                self.assertIn('sql-experience', [row['fact_id'] for row in selected])
                evidence = dict(evidence)
                evidence['selected_bullet_fact_ids'] = []
                evidence['omitted_bullet_fact_ids'] = ['sql-experience']
                evidence['adjusted'] = True
                selector_calls['count'] += 1
                return [row for row in selected if row['fact_id'] != 'sql-experience'], evidence

            def count_regeneration(*args, **kwargs):
                regenerate = kwargs['regenerate_candidate']

                def counted_regeneration(*regen_args, **regen_kwargs):
                    regeneration_calls['count'] += 1
                    return regenerate(*regen_args, **regen_kwargs)

                kwargs['regenerate_candidate'] = counted_regeneration
                return original_audit(*args, **kwargs)

            def reject_regenerated_candidate(*args, **kwargs):
                validation_calls['count'] += 1
                if validation_calls['count'] == 2:
                    raise PreparationError(
                        'UNSUPPORTED_CLAIM',
                        'Synthetic regenerated factual receipt rejection',
                    )
                return original_validate(*args, **kwargs)

            expected = {
                'application_id': application_id,
                'document_version': app_before['document_version'],
                'application_profile_version': app_before['profile_version'],
                'state': app_before['state'],
                'profile_version': self.store.profile('fixture')['version'],
            }
            with patch('services.documents.generate.tailor.select_bullet_rows',
                       side_effect=omit_supported_fact), \
                    patch('services.documents.generate.audit_and_regenerate',
                          side_effect=count_regeneration), \
                    patch('services.documents.generate.validate_assertions',
                          side_effect=reject_regenerated_candidate):
                with self.assertRaises(PreparationError) as raised:
                    prepare(
                        self.store, job['id'], 'fixture', self.root,
                        tailor_resume=True, reprepare_expected=expected,
                    )

        self.assertEqual(raised.exception.code, 'UNSUPPORTED_CLAIM')
        # Initial candidate and its single regenerated candidate were validated;
        # no second feedback/regeneration pass was attempted.
        self.assertEqual(validation_calls['count'], 2)
        self.assertEqual(selector_calls['count'], 1)
        self.assertEqual(regeneration_calls['count'], 1)
        app_after = self.store.application(application_id)
        self.assertEqual(app_after['document_version'], app_before['document_version'])
        self.assertEqual(app_after['state'], app_before['state'])
        resume_after = next(row for row in application_documents(
            self.store, application_id, self.root) if row['kind'] == 'resume')
        self.assertEqual(resume_after['id'], prior_resume['id'])
        self.assertEqual(resume_after['version'], prior_resume['version'])
        self.assertEqual(resume_after['generation_context']['jd_quality_audit'], prior_audit)
        self.assertEqual(resume_after['sha256'], prior_hashes)
        for format, relative in resume_after['files'].items():
            artifact = (self.root / application_id / relative).read_bytes()
            self.assertEqual(artifact, prior_artifacts[format])
            self.assertEqual(hashlib.sha256(artifact).hexdigest(), prior_hashes[format])
        with self.store.engine.connect() as connection:
            receipt_after = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == 'DOCUMENTS_VALIDATED')).mappings().one()['payload']
        self.assertEqual(receipt_after, prior_receipt)
        self.assertEqual(resume_after['generation_context']['jd_quality_audit'], prior_audit)

        # Close the live engine, then reopen from the same database URL so the
        # rejected regeneration is proven against persisted state only.
        self.store.engine.dispose()
        reopened = type(self.store)(self.store.url)
        try:
            reopened_app = reopened.application(application_id)
            self.assertEqual(reopened_app['document_version'], app_before['document_version'])
            self.assertEqual(reopened_app['state'], app_before['state'])
            reopened_resume = next(row for row in application_documents(
                reopened, application_id, self.root) if row['kind'] == 'resume')
            self.assertEqual(reopened_resume['id'], prior_resume['id'])
            self.assertEqual(reopened_resume['version'], prior_resume['version'])
            self.assertEqual(reopened_resume['sha256'], prior_hashes)
            self.assertEqual(
                reopened_resume['generation_context']['jd_quality_audit'], prior_audit)
            for format, relative in reopened_resume['files'].items():
                artifact = (self.root / application_id / relative).read_bytes()
                self.assertEqual(artifact, prior_artifacts[format])
                self.assertEqual(hashlib.sha256(artifact).hexdigest(), prior_hashes[format])
            with reopened.engine.connect() as connection:
                reopened_receipt = connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == 'DOCUMENTS_VALIDATED')).mappings().one()['payload']
            self.assertEqual(reopened_receipt, prior_receipt)
        finally:
            reopened.engine.dispose()

    def test_explicit_selection_and_reviewed_rewrite_disable_regeneration(self):
        profile = dict(PROFILE, facts=[
            dict(PROFILE['facts'][0]),
            dict(PROFILE['facts'][1], id='sql-experience', kind='experience',
                 text='Built query automation for nightly reports.'),
        ])
        self.store.save_profile(profile)
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
            job = self.store.jobs()[0]
            with self.store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == job['id']).values(
                    skills=['Python', 'query']))

            explicit_app = prepare(
                self.store, job['id'], 'fixture', self.root,
                tailor_resume=True, tailor_fact_ids=['python'])
            explicit_resume = next(row for row in application_documents(
                self.store, explicit_app, self.root) if row['kind'] == 'resume')
            explicit_audit = explicit_resume['generation_context']['jd_quality_audit']
            self.assertEqual(explicit_audit['regeneration_count'], 0)
            self.assertEqual(explicit_audit['added_fact_ids'], [])
            self.assertEqual(explicit_audit['before']['supported_gaps'], [
                {'term': 'query', 'fact_ids': ['sql-experience']},
            ])
            self.assertEqual(explicit_audit['after'], explicit_audit['before'])

            rewritten_app = prepare(
                self.store, job['id'], 'fixture', self.root,
                tailor_resume=True,
                tailor_fact_ids=['python', 'sql-experience'],
                tailor_fact_rewrites=[{
                    'fact_id': 'sql-experience',
                    'text': 'Built automated nightly reports.',
                    'reviewed': True,
                }])
            rewritten_resume = next(row for row in application_documents(
                self.store, rewritten_app, self.root) if row['kind'] == 'resume')
            rewritten_audit = rewritten_resume['generation_context']['jd_quality_audit']
            self.assertEqual(rewritten_audit['regeneration_count'], 0)
            self.assertEqual(rewritten_audit['added_fact_ids'], [])
            self.assertEqual(rewritten_audit['after']['keyword_mentions'], [
                {'term': 'Python', 'fact_ids': ['python']},
            ])
            self.assertEqual(rewritten_audit['after']['source_supported_unmentioned'], [
                {'term': 'query', 'fact_ids': ['sql-experience']},
            ])

    def test_saved_resume_audit_rejects_unsupported_claims_and_mismatched_jd_audit(self):
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
            job = self.store.jobs()[0]
            with self.store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == job['id']).values(
                    skills=['Python', 'NET']))
            application_id = prepare(
                self.store, job['id'], 'fixture', self.root, tailor_resume=True)

        resume = next(row for row in application_documents(
            self.store, application_id, self.root) if row['kind'] == 'resume')

        dot_net = audit_saved_resume(resume, 'Python and .NET.', validation_state='VALIDATED')
        self.assertEqual(dot_net['status'], 'AVAILABLE')
        self.assertEqual(dot_net['present_terms'], ['Python'])
        self.assertEqual(dot_net['missing_terms'], ['NET'])

        bad_claim = deepcopy(resume)
        bad_claim['generation_context']['claim_validation']['claims'][0]['decision'] = 'UNATTESTED'
        claim_result = audit_saved_resume(bad_claim, resume['preview_text'], validation_state='VALIDATED')
        self.assertEqual(claim_result['status'], 'UNAVAILABLE')
        self.assertEqual(claim_result['reason'], 'DOCUMENT_NOT_VALIDATED')
        self.assertEqual(claim_result['factual_validation'], 'NOT_VALIDATED')

        for bad_value in ({'nested': 'object'}, ['array'], 1, True, None):
            with self.subTest(bad_claim_value=repr(bad_value)):
                bad_strategy = deepcopy(resume)
                bad_strategy['generation_context']['claim_validation']['strategy'] = bad_value
                strategy_result = audit_saved_resume(
                    bad_strategy, resume['preview_text'], validation_state='VALIDATED')
                self.assertEqual(strategy_result['status'], 'UNAVAILABLE')
                self.assertEqual(strategy_result['reason'], 'DOCUMENT_NOT_VALIDATED')
                self.assertEqual(strategy_result['factual_validation'], 'NOT_VALIDATED')

                bad_decision = deepcopy(resume)
                bad_decision['generation_context']['claim_validation']['claims'][0]['decision'] = bad_value
                decision_result = audit_saved_resume(
                    bad_decision, resume['preview_text'], validation_state='VALIDATED')
                self.assertEqual(decision_result['status'], 'UNAVAILABLE')
                self.assertEqual(decision_result['reason'], 'DOCUMENT_NOT_VALIDATED')
                self.assertEqual(decision_result['factual_validation'], 'NOT_VALIDATED')

        bad_jd_status = deepcopy(resume)
        bad_jd_status['generation_context']['jd_quality_audit']['factual_validation'] = 'FAIL'
        jd_status_result = audit_saved_resume(bad_jd_status, resume['preview_text'], validation_state='VALIDATED')
        self.assertEqual(jd_status_result['status'], 'UNAVAILABLE')
        self.assertEqual(jd_status_result['reason'], 'DOCUMENT_NOT_VALIDATED')
        self.assertEqual(jd_status_result['factual_validation'], 'NOT_VALIDATED')

        bad_jd_version = deepcopy(resume)
        bad_jd_version['generation_context']['jd_quality_audit']['document_version'] = True
        jd_version_result = audit_saved_resume(
            bad_jd_version, resume['preview_text'], validation_state='VALIDATED')
        self.assertEqual(jd_version_result['status'], 'UNAVAILABLE')
        self.assertEqual(jd_version_result['reason'], 'TARGET_SNAPSHOT_INVALID')

        bad_jd_binding = deepcopy(resume)
        bad_jd_binding['generation_context']['jd_quality_audit']['document_id'] = 'other-doc'
        jd_binding_result = audit_saved_resume(bad_jd_binding, resume['preview_text'], validation_state='VALIDATED')
        self.assertEqual(jd_binding_result['status'], 'UNAVAILABLE')
        self.assertEqual(jd_binding_result['reason'], 'TARGET_SNAPSHOT_INVALID')

        bad_resp_flag = deepcopy(resume)
        bad_resp_flag['responsibility_context_valid'] = None
        resp_result = audit_saved_resume(bad_resp_flag, resume['preview_text'], validation_state='VALIDATED')
        self.assertEqual(resp_result['status'], 'UNAVAILABLE')
        self.assertEqual(resp_result['reason'], 'TARGET_SNAPSHOT_INVALID')


if __name__ == '__main__':
    unittest.main()
