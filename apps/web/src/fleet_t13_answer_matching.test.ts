import {describe, expect, it} from 'vitest';
import {answerQuestionKey, matchingSavedAnswers, suggestAnswers, type AnswerSuggestionPolicy,
  type ReusableAnswerCandidate} from './answer-matching';

const question = 'Can you work weekends?';
const saved = (id: string, text: string, confidence = 100): ReusableAnswerCandidate => ({
  id, question, text, confidence, source: 'Synthetic user entry', verified: true, user_approved: true,
});

// Advisory question matches are suggestions only; suggestAnswers never auto-reuses.
const approved = (label: string, answers: ReusableAnswerCandidate[], policy?: AnswerSuggestionPolicy) =>
  matchingSavedAnswers(label, answers, policy);

describe('Team 13 legacy answer review gates', () => {
  it('never automatically reuses an approved-looking saved answer', () => {
    const answers = [saved('yes', 'Yes')];
    expect(suggestAnswers(question, answers, undefined, answers.map(answer => ({
      question, question_key: answerQuestionKey(question), text: answer.text.trim(), fact_ids: [],
    })))).toEqual([]);
    expect(approved(question, answers)).toHaveLength(1);
  });

  it('withholds conflicting eligible answers rather than selecting a ranked value', () => {
    expect(approved(question, [saved('yes', 'Yes'), saved('no', 'No')])).toEqual([]);
  });

  it('applies the configured policy before evaluating conflicts', () => {
    expect(approved(question, [saved('high', 'Yes'), saved('low', 'No', 90)], {
      minimum_saved_answer_confidence: 95, minimum_question_match_confidence: 0.75,
    }).map(row => row.answer.id)).toEqual(['high']);
    expect(approved('Are you available to work weekends?', [saved('exact', 'Yes')], {
      minimum_saved_answer_confidence: 80, minimum_question_match_confidence: 1,
    })).toEqual([]);
  });

  it('checks conflicts before truncating the ranked candidate list', () => {
    expect(approved(question, [saved('a', 'Yes'), saved('b', 'Yes'),
      saved('c', 'Yes'), saved('z', 'No')])).toEqual([]);
  });

  it('retains aligned rank and ignores unapproved conflicts', () => {
    const paraphrase = {...saved('semantic', 'Yes'), question: 'Are you available to work weekends?'};
    const unapproved = {...saved('unapproved', 'No'), user_approved: false};
    expect(approved(question, [paraphrase, saved('exact', ' Yes '), unapproved])
      .map(row => [row.answer.id, row.match.method])).toEqual([
      ['exact', 'EXACT_NORMALIZATION'], ['semantic', 'CURATED_SEMANTIC'],
    ]);
  });

  it.each(['What is your social security number?', 'What is your national origin?',
    'Have you been arrested?', 'Are you 18 years or older?', 'What is your expected salary?',
    'Are you over 18?', 'Are you 18+?', 'Do you have a medical condition?',
    'Have you ever been convicted of a misdemeanor?', 'Are you eligible for employment?',
    'Do you certify that the information provided is true and complete?',
    'I certify that all information provided is true and complete.',
    'Can you legally work in the United States?', 'Are you older than 18?',
    'Have you ever been found guilty of a crime?', 'Will you need immigration support?',
    'Are you currently subject to any non-competition agreement?',
    'Can you work in the United States?', 'What is your salary?',
    'What is your desired salary?', 'What compensation are you targeting?'])(
    'withholds known sensitive or legal wording: %s', label => {
    const candidates = [{...saved('private', 'Synthetic private response'), question: label}];
    expect(approved(label, candidates)).toEqual([]);
    expect(suggestAnswers(label, candidates)).toEqual([]);
  });
});
