import React, { Children, isValidElement, type ReactElement, type ReactNode } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  draftApplicationAnswerWithAi,
  matchApplicationAnswers,
  type ApplicationAnswerMatchScope,
} from './application-answer-matching-client';
import { ApplicationAnswerMatching, ApplicationAnswerDraftNotice } from './application-answer-matching';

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
  question: 'Have you used Python and SQL?',
};

const draft = {
  answer: 'Synthetic AI draft grounded only in approved facts.',
  cited_fact_ids: ['python', 'sql'],
  task: 'free_form_answers',
  provider: 'openai',
  model: 'synthetic-answer',
  review_required: true,
  saved: false,
  approved: false,
};

const response = {
  profile_id: scope.profileId,
  application_id: scope.applicationId,
  question: scope.question,
  candidates: [],
  story_references: [],
  ai_draft_status: 'READY',
  ai_draft: draft,
};

afterEach(() => vi.unstubAllGlobals());

describe('application answer AI draft client', () => {
  it.each([scope.question, 'When were you born?', 'Have you ever been incarcerated?',
    'Do you have a valid green card?', 'Are you currently pregnant?', 'Do you need reasonable accommodation?',
    'Do you need a permit for this software position?', 'How old will you be on your first day?',
    'Would your outside work conflict with this software role?', 'Country',
  ])('refuses a draft locally without any fetch for %s', async question => {
    const fetchMock = vi.fn<typeof fetch>();
    const request = {...scope, question};
    await expect(draftApplicationAnswerWithAi(request, () => request, fetchMock))
      .rejects.toMatchObject({code:'AI_DRAFTING_DISABLED'});
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('rejects malformed AI draft fields and never treats them as approved', async () => {
    const malformed = [
      response, // Even a formerly valid READY payload must fail closed.
      { ...response, ai_draft_status: 'INVALID' },
      { ...response, ai_draft_status: 'READY', ai_draft: null },
      { ...response, ai_draft_status: 'READY', ai_draft: { ...draft, saved: true } },
      { ...response, ai_draft_status: 'READY', ai_draft: { ...draft, approved: true } },
      { ...response, ai_draft_status: 'READY', ai_draft: { ...draft, cited_fact_ids: [] } },
      { ...response, ai_draft_status: 'DISABLED', ai_draft: draft },
    ];
    const fetchMock = vi.fn<typeof fetch>();
    vi.stubGlobal('fetch', fetchMock);
    for (const payload of malformed) {
      fetchMock.mockResolvedValueOnce(Response.json(payload));
      await expect(matchApplicationAnswers(scope, () => scope))
        .rejects.toMatchObject({ code: 'INVALID_RESPONSE' });
    }
  });

  it('rejects stale AI metadata even when no text is supplied', async () => {
    for (const status of ['DISABLED', 'UNAVAILABLE']) {
      const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
        ...response, ai_draft_status: status, ai_draft: null,
      }));
      await expect(matchApplicationAnswers(scope, () => scope, fetchMock))
        .rejects.toMatchObject({ code: 'INVALID_RESPONSE' });
    }
  });
});

describe('application answer AI draft UI', () => {
  const baseProps = {
    profileId: scope.profileId,
    applicationId: scope.applicationId,
    question: scope.question,
    response: null,
    onFindMatches: vi.fn(),
    onSelectDraft: vi.fn(),
  };

  it('explains the hold in an accessible note', () => {
    const markup = renderToStaticMarkup(<ApplicationAnswerDraftNotice />);
    expect(markup).toContain('role="note"');
    expect(markup).toContain('AI drafting is off until an allowed-question policy is approved.');
  });

  it.each(['loading', 'READY', 'DISABLED', 'UNAVAILABLE'])(
    'never exposes or applies stale drafts in state %s', aiDraftStatus => {
      const onDraftWithAi = vi.fn();
      const onUseAiDraft = vi.fn();
      const props = { ...baseProps, aiDraftStatus, aiDraft: draft, onDraftWithAi, onUseAiDraft };
      const markup = renderToStaticMarkup(<ApplicationAnswerMatching {...props} />);
      expect(markup).toContain('AI drafting is off');
      expect(markup).not.toContain('Draft answer with AI');
      expect(markup).not.toContain('Use AI draft');
      expect(markup).not.toContain(draft.answer);
      expect(markup).not.toContain(draft.model);
      const buttons = findButtons(ApplicationAnswerMatching(props));
      expect(buttons.some(button => button.props['aria-label']?.includes('AI'))).toBe(false);
      expect(onDraftWithAi).not.toHaveBeenCalled();
      expect(onUseAiDraft).not.toHaveBeenCalled();
    });
});
