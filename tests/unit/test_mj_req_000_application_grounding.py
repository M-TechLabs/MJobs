"""MJ-REQ-000: application claims fail closed without approved career facts."""

import unittest

from services.documents.cover_letter import build_cover_letter
from services.documents.errors import PreparationError
from services.documents.tailor import eligible_rows, source_fact_fingerprint
from services.documents.validation import (
    expected_source_fact_fingerprints,
    validate_assertions,
    validate_reviewed_cover_letter_edit,
)


class MJReq000ApplicationGroundingTests(unittest.TestCase):
    def setUp(self):
        self.profile = {
            'name': 'Synthetic Applicant',
            'email': 'applicant@example.test',
            'facts': [{
                'fact_id': 'fact-support-01',
                'kind': 'experience',
                'text': 'Supported internal systems at Example Works from 2021 to 2023.',
                'verified': True,
                'user_approved': True,
                'confidence': 100,
                'source': 'synthetic test fixture',
            }],
        }

    def test_application_claim_requires_approved_fact_reference(self):
        approved = self.profile['facts'][0]['text']
        paragraphs = [
            self.profile['name'],
            'Application for Systems Analyst',
            approved,
        ]
        evidence = validate_assertions(
            'cover-letter', paragraphs, self.profile, ['fact-support-01'],
            job_title='Systems Analyst')
        self.assertEqual(evidence['claims'][0]['decision'], 'PRESERVED_EXACT')

        fabricated = [*paragraphs, 'Certified in AWS Lambda architecture.']
        with self.assertRaises(PreparationError) as raised:
            validate_assertions(
                'cover-letter', fabricated, self.profile, ['fact-support-01'],
                job_title='Systems Analyst')
        self.assertEqual(raised.exception.code, 'UNSUPPORTED_CLAIM')

    def test_unverified_or_unapproved_fact_cannot_ground_application(self):
        unapproved = dict(self.profile['facts'][0], user_approved=False)
        self.profile['facts'] = [unapproved]
        with self.assertRaises(PreparationError) as raised:
            validate_assertions(
                'cover-letter',
                [self.profile['name'], 'Application for Systems Analyst', unapproved['text']],
                self.profile, ['fact-support-01'], job_title='Systems Analyst')
        self.assertEqual(raised.exception.code, 'UNSUPPORTED_CLAIM')

    def test_unverified_or_malformed_fact_fields_fail_closed(self):
        fact = self.profile['facts'][0]
        cases = [
            ('verified string false', dict(fact, verified='false')),
            ('verified integer', dict(fact, verified=1)),
            ('missing verified', {k: v for k, v in fact.items() if k != 'verified'}),
            ('unapproved string', dict(fact, user_approved='true')),
            ('non numeric confidence', dict(fact, confidence='100')),
            ('confidence over bound', dict(fact, confidence=101)),
            ('missing source', dict(fact, source=None)),
            ('blank source', dict(fact, source='  ')),
            ('blank text', dict(fact, text='  ')),
        ]
        for label, row in cases:
            with self.subTest(case=label):
                profile = {
                    'name': self.profile['name'],
                    'email': self.profile['email'],
                    'facts': [row],
                }
                self.assertEqual(eligible_rows(profile), [])
                with self.assertRaises(PreparationError) as raised:
                    validate_assertions(
                        'cover-letter',
                        [profile['name'], 'Application for Systems Analyst', row['text']],
                        profile, [fact['fact_id']], job_title='Systems Analyst')
                self.assertEqual(raised.exception.code, 'UNSUPPORTED_CLAIM')

    def test_malformed_sibling_fact_does_not_leak_into_grounding_or_crash(self):
        valid = self.profile['facts'][0]
        malformed = dict(valid, fact_id='fact-malformed', confidence='high')
        unverified = dict(valid, fact_id='fact-unverified', verified='false')
        profile = {
            **self.profile,
            'facts': [valid, malformed, unverified],
        }
        self.assertEqual(
            [row['fact_id'] for row in eligible_rows(profile)],
            ['fact-support-01'],
        )
        evidence = validate_assertions(
            'cover-letter',
            [profile['name'], 'Application for Systems Analyst', valid['text']],
            profile, ['fact-support-01'], job_title='Systems Analyst')
        self.assertEqual(evidence['claims'][0]['fact_id'], 'fact-support-01')

    def test_cover_letter_builder_ignores_truthy_and_malformed_facts(self):
        fact = self.profile['facts'][0]
        job = {
            'title': 'Systems Analyst',
            'company': 'Example Co',
            'skills': ['systems'],
            'description': 'Responsibilities:\nSupport systems analysis and internal operations.',
            'attributes': {
                'skill_evidence': 'structured_required_skills',
                'required_skills': ['systems'],
            },
        }
        profile = {
            **self.profile,
            'facts': [
                dict(fact, verified='false'),
                dict(fact, fact_id='fact-malformed', confidence='high'),
            ],
        }
        with self.assertRaises(PreparationError) as raised:
            build_cover_letter(profile, job, profile['facts'])
        self.assertEqual(raised.exception.code, 'COVER_LETTER_RELEVANT_FACTS_MISSING')

    def test_reviewed_edit_grounds_applicant_claims_only_in_approved_facts(self):
        fact = self.profile['facts'][0]
        claim = {
            'field': 'summary',
            'text': 'builds regional infrastructure',
            'sources': [{
                'sentence': 'Example Systems builds regional infrastructure.',
                'preceding': ['Kubernetes administration required.'],
                'origin': 'PAGE',
                'cut_off': False,
            }],
        }
        baseline = (
            'I would welcome the opportunity.\n\n'
            'Example Systems builds regional infrastructure.'
        )
        for sentence in (
            'Kubernetes administration required.',
            'Builds regional infrastructure.',
        ):
            with self.subTest(sentence=sentence), self.assertRaises(PreparationError) as raised:
                validate_reviewed_cover_letter_edit(
                    [*baseline.splitlines(), sentence],
                    self.profile, [fact['fact_id']], [claim],
                    baseline_text=baseline,
                )
            self.assertEqual(raised.exception.code, 'UNSUPPORTED_CLAIM')
        accepted = validate_reviewed_cover_letter_edit(
            [*baseline.splitlines(), fact['text']],
            self.profile, [fact['fact_id']], [claim],
            baseline_text=baseline,
        )
        self.assertEqual(accepted['claims'][0]['fact_id'], fact['fact_id'])
        company_statement = validate_reviewed_cover_letter_edit(
            [
                'I would welcome the opportunity.',
                'Example Systems builds regional infrastructure.',
            ],
            self.profile, [fact['fact_id']], [claim],
            baseline_text='I would welcome the opportunity.',
        )
        self.assertEqual(company_statement['company_claims_preserved'], 1)

    def test_retained_fact_fingerprints_are_independent_and_fail_closed(self):
        fact = self.profile['facts'][0]
        expected = expected_source_fact_fingerprints(
            self.profile, [fact['fact_id']])
        self.assertEqual(
            expected,
            {fact['fact_id']: source_fact_fingerprint(fact)},
        )
        unapproved = {
            **self.profile,
            'facts': [dict(fact, user_approved=False)],
        }
        with self.assertRaises(PreparationError) as raised:
            expected_source_fact_fingerprints(unapproved, [fact['fact_id']])
        self.assertEqual(raised.exception.code, 'UNSUPPORTED_CLAIM')

    def test_retained_review_snapshot_stays_truthful_when_approved_facts_change(self):
        from copy import deepcopy

        fact = self.profile['facts'][0]
        original_profile = deepcopy(self.profile)
        original_fingerprints = expected_source_fact_fingerprints(
            original_profile, [fact['fact_id']],
        )
        baseline = 'I would welcome the opportunity.'
        edited = [baseline, fact['text']]
        accepted = validate_reviewed_cover_letter_edit(
            edited, original_profile, [fact['fact_id']], [],
            baseline_text=baseline,
        )
        self.assertEqual(
            accepted['claims'][0]['fact_id'], fact['fact_id'],
        )

        changed_profile = deepcopy(original_profile)
        changed_profile['facts'][0]['text'] = (
            'Changed approved fact wording that is not in the retained letter.'
        )
        changed_fingerprints = expected_source_fact_fingerprints(
            changed_profile, [fact['fact_id']],
        )
        self.assertNotEqual(original_fingerprints, changed_fingerprints)
        with self.assertRaises(PreparationError) as raised:
            validate_reviewed_cover_letter_edit(
                edited, changed_profile, [fact['fact_id']], [],
                baseline_text=baseline,
            )
        self.assertEqual(raised.exception.code, 'UNSUPPORTED_CLAIM')

        revoked_profile = deepcopy(original_profile)
        revoked_profile['facts'][0]['user_approved'] = False
        with self.assertRaises(PreparationError) as revoked:
            expected_source_fact_fingerprints(
                revoked_profile, [fact['fact_id']],
            )
        self.assertEqual(revoked.exception.code, 'UNSUPPORTED_CLAIM')
        self.assertEqual(
            validate_reviewed_cover_letter_edit(
                edited, original_profile, [fact['fact_id']], [],
                baseline_text=baseline,
            )['claims'][0]['fact_id'],
            fact['fact_id'],
        )


if __name__ == '__main__':
    unittest.main()
