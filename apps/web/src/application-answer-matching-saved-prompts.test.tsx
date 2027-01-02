import React, { Children, isValidElement, type ReactElement, type ReactNode } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  matchApplicationAnswers,
  selectApplicationAnswerSuggestion,
  type ApplicationAnswerMatchCandidate,
  type ApplicationAnswerMatchResponse,
  type ApplicationAnswerMatchScope,
  type ApplicationAnswerSuggestionDraft,
} from './application-answer-matching-client';
import { ApplicationAnswerMatching } from './application-answer-matching';

function findButtons(node: ReactNode): ReactElement<{
  children?: ReactNode;
  onClick?: () => void;
  'aria-label'?: string;
  disabled?: boolean;
}>[] {
  return Children.toArray(node).flatMap(child => {
    if (!isValidElement<{
      children?: ReactNode;
      onClick?: () => void;
      'aria-label'?: string;
      disabled?: boolean;
    }>(child)) return [];
    return [...(child.type === 'button' ? [child] : []), ...findButtons(child.props.children)];
  });
}

const ordinaryScope: ApplicationAnswerMatchScope = {
  profileId: 'saved-prompt-profile',
  applicationId: 'saved-prompt-application',
  question: 'Which clinical software have you used?',
};

const savedCandidate = (question: string): ApplicationAnswerMatchCandidate => ({
  answer_id: 'reviewed-saved-answer',
  question,
  text: 'Synthetic experience with clinical systems.',
  source: 'Synthetic approved professional answer',
  confidence: 98,
  verified: true,
  user_approved: true,approved:true,
  method: 'FUZZY',
  score: 0.9,
  explanation: 'Synthetic high-confidence saved-question match.',
});

const responseFor = (
  scope: ApplicationAnswerMatchScope,
  candidates: ApplicationAnswerMatchCandidate[],
): ApplicationAnswerMatchResponse => ({
  scope,
  profile_id: scope.profileId,
  application_id: scope.applicationId,
  question: scope.question,
  candidates,
  story_references: [],
});

// These professional/personal boundaries come from the current Python
// test_answer_reuse_sensitive_boundary and answer-export boundary cases.
const professionalQuestions = [
  "Which medical software have you used?",
  "Have you used medical software?",
  "What medical software did you use?",
  "Do you use medical software at work?",
  "Which medical software have you used in clinical practice?",
  "Have you used medical software in your role?",
  "Which medical software do you use in a clinical setting?",
  "Which medical software do you use to manage patient diabetes?",
  "Which medical software do you use to manage your diabetes registry while traveling?",
  "Which medical software do you use to monitor patient blood pressure?",
  "Which medical software do you use to track your migraine patients?",
  "Which medical software do you use to manage patient care plans?",
  "Which medical software do you use to track your clinic registry?",
  "Which medical software do you use to monitor patient records?",
  "Which medical software do you use to document patient outcomes?",
  "Which medical software do you use to monitor patient symptoms?",
  "Which medical software do you use to manage clinical workflows?",
  "Which medical software do you use to monitor clinic records?",
  "Which medical software do you use to record clinical documentation?",
  "Do you research asthma?",
  "Do you have asthma patients that you monitor at work?",
  "Do you have Python experience and have you treated patients for asthma?",
  "Which color palettes have you used for interface design?",
  " \tWHICH medical software HAVE YOU USED?\r\n",
  "Which medical software do you use to\tmonitor\tpatient records?",
  "Which medical software have you used ?",
  "\tWhich medical software have you used\t?\r\n"
];
const privateQuestions = [
  "Do you use medical software?",
  "What medical software do you use?",
  "Which medical software have you used to track your own medical condition?",
  "Which medical software do you use to manage your diabetes?",
  "Which medical software do you use to manage your diabetes while traveling?",
  "Which medical software do you use to monitor your blood pressure?",
  "Which medical software do you use to track your migraines during the day?",
  "Which medical software do you use to manage your chronic pain?",
  "Which medical software do you use to track your fatigue after work?",
  "Which medical software do you use to monitor patient records and your recovery?",
  "Which medical software do you use to document patient outcomes alongside personal recovery?",
  "Which medical software have you used to record symptoms you experience?",
  "Have you used medical software to manage a condition you experience?",
  "Which medical software do you use to monitor your clinical symptoms?",
  "Which medical software do you use to manage clinical symptoms?",
  "Which medical software do you use to monitor your clinical records?",
  "Which medical software do you use to monitor your patient records?",
  "Which medical software do you use to track your clinical depression?",
  "Which medical software do you use to record your clinical history?",
  "Which medical software do you use to document your patient history?",
  "Which medical software do you use to manage your patient portal?",
  "Which medical software do you use to manage patient portal access?",
  "Which medical software have you used at work and do you have asthma?",
  "Which medical software have you used at work? What is your race?",
  "Which medical software do you use to monitor veteran patients?",
  "Which medical software do you use to track disability registry?",
  "Do you have asthma?",
  "Do you have asthma that affects your work?",
  "Do you have Python experience and have you been treated for asthma?",
  "What is your blood pressure?",
  "What is your race?",
  "Are you legally authorized to work in the United States?",
  "Which medical software do you use to monitor per\u017fonal patients?",
  "Which medical software do you use to monitor your a\u017f patients?",
  "Which medical software do you use to monitor your\u017f patients?",
  "\ufeffWhich medical software have you used?",
  "Which medical software have you used?\ufeff",
  "\u00a0Which medical software have you used?",
  "Which medical\u00a0software have you used?",
  "Which medical software have you used\u202f?",
  "Which medical software do you use to manage your\u2007diabetes registry?",
  "Which medical software have you used?\u2028",
  "Which medical software have you used at work\u00a0and do you have asthma?",
  "Which medical software do you use to monitor patient records\ufeff and your recovery?",
  "Which medical software do you use to monitor patient records\u001c?",
  "Which medical software have you used?\u0085"
];

describe('saved answer prompt boundaries', () => {
  it.each(professionalQuestions)('keeps a safe professional saved question as a review-required suggestion: %s', async question => {
    const scope = { ...ordinaryScope, question: question.replace(/medical software/gi, 'clinical software') };
    const candidate = savedCandidate(question);
    const response = responseFor(scope, [candidate]);
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json(response));

    const result = await matchApplicationAnswers(scope, () => scope, fetcher);
    expect(result.candidates).toEqual([candidate]);
    expect(selectApplicationAnswerSuggestion(candidate, response.scope, scope))
      .toMatchObject({ ok: true, draft: {
        saved_question: question, text: candidate.text, reviewed: false, review_required: true,
      } });
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ method: 'POST', body: JSON.stringify({ question: scope.question }) });

    const onSelectDraft = vi.fn<(draft: ApplicationAnswerSuggestionDraft) => void>();
    const props = {
      profileId: scope.profileId, applicationId: scope.applicationId, question: scope.question,
      response, onFindMatches: vi.fn(), onSelectDraft,
    };
    const markup = renderToStaticMarkup(<ApplicationAnswerMatching {...props} />);
    const buttons = findButtons(ApplicationAnswerMatching(props))
      .filter(button => button.props['aria-label']?.startsWith('Select answer as draft:'));
    expect(markup).toContain(question);
    expect(markup).toContain(candidate.text);
    expect(markup).toContain('Review required for this application');
    expect(buttons).toHaveLength(1);
    expect(buttons[0].props.disabled).toBe(false);
    expect(onSelectDraft).not.toHaveBeenCalled();
    buttons[0].props.onClick?.();
    expect(onSelectDraft).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      saved_question: question, text: candidate.text, reviewed: false,
    }));
  });

  it.each(privateQuestions)('withholds a private or ambiguous saved prompt across all three gates: %s', async question => {
    const safe = savedCandidate(ordinaryScope.question);
    const sensitive = {
      ...safe, answer_id: 'private-saved-answer', question,
      text: 'Private synthetic response', source: 'Private synthetic source',
      explanation: 'Private synthetic explanation',
    };
    const response = responseFor(ordinaryScope, [sensitive, safe]);
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json(response));

    expect(selectApplicationAnswerSuggestion(sensitive, ordinaryScope, ordinaryScope))
      .toEqual({ ok: false, reason: 'SENSITIVE_QUESTION' });
    const result = await matchApplicationAnswers(ordinaryScope, () => ordinaryScope, fetcher);
    expect(result.candidates).toEqual([safe]);
    expect(result.story_references).toEqual([]);

    const onSelectDraft = vi.fn<(draft: ApplicationAnswerSuggestionDraft) => void>();
    const props = {
      profileId: ordinaryScope.profileId, applicationId: ordinaryScope.applicationId,
      question: ordinaryScope.question, response, onFindMatches: vi.fn(), onSelectDraft,
    };
    const markup = renderToStaticMarkup(<ApplicationAnswerMatching {...props} />);
    const buttons = findButtons(ApplicationAnswerMatching(props))
      .filter(button => button.props['aria-label']?.startsWith('Select answer as draft:'));
    expect(markup).not.toContain(question);
    expect(markup).not.toContain(sensitive.text);
    expect(markup).not.toContain(sensitive.source);
    expect(markup).not.toContain(sensitive.explanation);
    expect(markup).toContain(safe.text);
    expect(buttons).toHaveLength(1);
    expect(onSelectDraft).not.toHaveBeenCalled();
    buttons[0].props.onClick?.();
    expect(onSelectDraft).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      answer_id: safe.answer_id, saved_question: safe.question, reviewed: false, review_required: true,
    }));
  });

  it('retains the existing active-question gate independently of the saved-question exception', async () => {
    const scope = { ...ordinaryScope, question: 'Which medical software have you used?' };
    const fetcher = vi.fn<typeof fetch>();

    await expect(matchApplicationAnswers(scope, () => scope, fetcher))
      .rejects.toMatchObject({ code: 'SENSITIVE_QUESTION' });
    expect(selectApplicationAnswerSuggestion(savedCandidate(ordinaryScope.question), scope, scope))
      .toEqual({ ok: false, reason: 'SENSITIVE_QUESTION' });
    expect(fetcher).not.toHaveBeenCalled();
  });
});
