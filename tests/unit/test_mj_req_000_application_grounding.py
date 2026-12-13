"""MJ-REQ-000: application claims fail closed without approved career facts."""

import unittest

from services.documents.errors import PreparationError
from services.documents.validation import validate_assertions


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


if __name__ == '__main__':
    unittest.main()
