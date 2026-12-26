import React, { Children, isValidElement, type ReactElement, type ReactNode } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import type {
  ApplicationAnswerMatchCandidate,
  ApplicationAnswerMatchResponse,
  ApplicationAnswerMatchScope,
  ApplicationAnswerSuggestionDraft,
} from './application-answer-matching-client';
import {
  ApplicationAnswerMatching,
  type ApplicationAnswerMatchingProps,
} from './application-answer-matching';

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
    const current = child.type === 'button' ? [child] : [];
    return [...current, ...findButtons(child.props.children)];
  });
}

const scope: ApplicationAnswerMatchScope = {
  profileId: 'profile-1',
  applicationId: 'application-1',
  question: 'Country',
};

const candidate: ApplicationAnswerMatchCandidate = {
  answer_id: 'answer-1',
  question: 'COUNTRY?',
  text: 'Canada',
  source: 'Reviewed profile answer',
  confidence: 94,
  verified: true,
  user_approved: true,
  method: 'EXACT_NORMALIZATION',
  score: 1,
  explanation: 'The contact labels match exactly.',
};

const response: ApplicationAnswerMatchResponse = {
  scope,
  profile_id: scope.profileId,
  application_id: scope.applicationId,
  question: scope.question,
  candidates: [candidate],
};

const baseProps: ApplicationAnswerMatchingProps = {
  profileId: scope.profileId,
  applicationId: scope.applicationId,
  question: scope.question,
  response: null,
  onFindMatches: vi.fn(),
  onRetry: vi.fn(),
  onSelectDraft: vi.fn(),
};

describe('application answer matching picker', () => {
  it('withholds an exact saved candidate and cannot select it as a draft', () => {
    const props = { ...baseProps, response };
    const markup = renderToStaticMarkup(<ApplicationAnswerMatching {...props} />);
    for (const value of [candidate.text, candidate.explanation, candidate.source, 'Select answer as draft', 'Export'])
      expect(markup).not.toContain(value);
    expect(findButtons(ApplicationAnswerMatching(props))
      .some(button => button.props['aria-label'] === 'Select answer as draft: Canada')).toBe(false);
    expect(baseProps.onSelectDraft).not.toHaveBeenCalled();
  });

  it('disables explicit selection below the active profile thresholds and keeps the candidate unreviewed', () => {
    const stricterThresholds = [{ minimumConfidence: 95 }, { minimumMatchScore: 1.01 }];
    for (const thresholds of stricterThresholds) {
      const onSelectDraft = vi.fn<(draft: ApplicationAnswerSuggestionDraft) => void>();
      const props = { ...baseProps, response, ...thresholds, onSelectDraft };
      const markup = renderToStaticMarkup(<ApplicationAnswerMatching {...props} />);
      const selectButton = findButtons(ApplicationAnswerMatching(props))
        .find(button => button.props['aria-label'] === 'Select answer as draft: Canada');

      expect(markup).toContain('Unreviewed draft');
      expect(markup).not.toContain(candidate.text);
      expect(selectButton).toBeUndefined();
      selectButton?.props.onClick?.();
      expect(onSelectDraft).not.toHaveBeenCalled();
    }
    expect(candidate).toMatchObject({ verified: true, user_approved: true });
    expect('reviewed' in candidate).toBe(false);
  });

  it('offers an explicit lookup and never matches automatically on render', () => {
    const onFindMatches = vi.fn();
    const props = { ...baseProps, onFindMatches };
    const markup = renderToStaticMarkup(<ApplicationAnswerMatching {...props} />);

    expect(markup).toContain('Find saved answer matches');
    expect(markup).not.toContain(candidate.text);
    expect(onFindMatches).not.toHaveBeenCalled();
    findButtons(ApplicationAnswerMatching(props))
      .find(button => button.props['aria-label'] === 'Find saved answer matches')?.props.onClick?.();
    expect(onFindMatches).toHaveBeenCalledExactlyOnceWith();
  });

  it('does not render results when profile, application, or question scope is stale', () => {
    const staleResponses: ApplicationAnswerMatchResponse[] = [
      { ...response, profile_id: 'other-profile' },
      { ...response, application_id: 'other-application' },
      { ...response, question: 'A different question?' },
      { ...response, scope: { ...scope, applicationId: 'other-application' } },
    ];

    for (const staleResponse of staleResponses) {
      const markup = renderToStaticMarkup(
        <ApplicationAnswerMatching {...baseProps} response={staleResponse} />,
      );
      expect(markup).toContain('could not be safely matched to this profile, application, and question');
      expect(markup).not.toContain(candidate.text);
      expect(markup).not.toContain('Select answer as draft');
    }
  });

  it('hides invalid or unapproved candidates even if a response is malformed', () => {
    const rejectedCandidates: ApplicationAnswerMatchCandidate[] = [
      { ...candidate, user_approved: false },
      { ...candidate, verified: false },
      { ...candidate, confidence: 79 },
      { ...candidate, score: 0.74 },
    ];

    for (const rejected of rejectedCandidates) {
      const markup = renderToStaticMarkup(
        <ApplicationAnswerMatching {...baseProps} response={{ ...response, candidates: [rejected] }} />,
      );
      expect(markup).toContain('No eligible saved answer matches were found.');
      expect(markup).not.toContain(candidate.text);
    }
  });

  it('shows accessible loading, empty, error, and retry states with no draft side effects', () => {
    const loading = renderToStaticMarkup(<ApplicationAnswerMatching {...baseProps} loading />);
    expect(loading).toContain('role="status"');
    expect(loading).toContain('Loading saved answer matches');

    const empty = renderToStaticMarkup(
      <ApplicationAnswerMatching {...baseProps} response={{ ...response, candidates: [] }} />,
    );
    expect(empty).toContain('No eligible saved answer matches were found.');

    const onRetry = vi.fn();
    const errorProps = { ...baseProps, error: 'Could not load saved answer matches. Try again.', onRetry };
    const markup = renderToStaticMarkup(<ApplicationAnswerMatching {...errorProps} />);
    expect(markup).toContain('role="alert"');
    expect(markup).toContain(errorProps.error);
    findButtons(ApplicationAnswerMatching(errorProps))
      .find(button => button.props['aria-label'] === 'Retry saved answer matches')?.props.onClick?.();
    expect(onRetry).toHaveBeenCalledExactlyOnceWith();
    expect(baseProps.onSelectDraft).not.toHaveBeenCalled();
  });

  it.each([
    'What is your race?',
    'Are you legally authorized to work in the United States?',
    'Do you have a medical condition?',
  ])('hides sensitive saved prompts and the previously eligible candidate: %s', question => {
    const sensitiveCandidate = {
      ...candidate, answer_id: 'private-answer', question,
      text: 'Private synthetic answer', source: 'Private synthetic source',
      explanation: 'Private synthetic explanation',
    };
    const onSelectDraft = vi.fn<(draft: ApplicationAnswerSuggestionDraft) => void>();
    const onFindMatches = vi.fn();
    const props = {
      ...baseProps, onSelectDraft, onFindMatches,
      response: { ...response, candidates: [sensitiveCandidate, candidate] },
    };

    const markup = renderToStaticMarkup(<ApplicationAnswerMatching {...props} />);
    const selectButtons = findButtons(ApplicationAnswerMatching(props))
      .filter(button => button.props['aria-label']?.startsWith('Select answer as draft:'));

    expect(markup).not.toContain(question);
    expect(markup).not.toContain(sensitiveCandidate.text);
    expect(markup).not.toContain(sensitiveCandidate.source);
    expect(markup).not.toContain(sensitiveCandidate.explanation);
    expect(markup).not.toContain(candidate.text);
    expect(markup).not.toContain('Rank 1');
    expect(markup).not.toContain('Rank 2');
    expect(selectButtons).toHaveLength(0);
    expect(onSelectDraft).not.toHaveBeenCalled();
    expect(onFindMatches).not.toHaveBeenCalled();
  });

  it.each([
    'Which clinical software have you used at work?',
    'Which programming languages have you used?',
    'Which color palettes have you used for interface design?',
  ])('withholds professional wording outside the contact list: %s', question => {
    const ordinaryCandidate = { ...candidate, question };
    const onSelectDraft = vi.fn<(draft: ApplicationAnswerSuggestionDraft) => void>();
    const props = {
      ...baseProps, onSelectDraft,
      response: { ...response, candidates: [ordinaryCandidate] },
    };

    const markup = renderToStaticMarkup(<ApplicationAnswerMatching {...props} />);
    const selectButtons = findButtons(ApplicationAnswerMatching(props))
      .filter(button => button.props['aria-label']?.startsWith('Select answer as draft:'));

    expect(markup).not.toContain(question);
    expect(selectButtons).toHaveLength(0);
    expect(onSelectDraft).not.toHaveBeenCalled();
  });

});
