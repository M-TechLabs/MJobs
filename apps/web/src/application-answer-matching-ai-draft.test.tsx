import React, { Children, isValidElement, type ReactElement, type ReactNode } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  draftApplicationAnswerWithAi,
  type ApplicationAnswerAiDraft,
  type ApplicationAnswerMatchScope,
} from './application-answer-matching-client';
import { ApplicationAnswerMatching, renderManualAnswerDraft } from './application-answer-matching';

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

const draft: ApplicationAnswerAiDraft = {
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
  it('requests one explicit draft and retains review-required provenance', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(Response.json(response));
    vi.stubGlobal('fetch', fetchMock);

    const result = await draftApplicationAnswerWithAi(scope, () => scope);

    expect(result.ai_draft_status).toBe('READY');
    expect(result.ai_draft).toEqual(draft);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalledWith(
      '/profiles/profile-1/applications/application-1/answers/match',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ question: scope.question, draft_with_ai: true }),
      }),
    );
  });

  it('refuses sensitive drafting before fetch and suppresses stale proposals', async () => {
    const fetchMock = vi.fn<typeof fetch>();
    for (const question of ['Do you need a permit for this software position?',
      'How old will you be on your first day?', 'Would your outside work conflict with this software role?']) {
      const sensitive = {...scope,question};
      await expect(draftApplicationAnswerWithAi(sensitive, () => sensitive, fetchMock))
        .rejects.toMatchObject({code:'SENSITIVE_QUESTION'});
      expect(renderManualAnswerDraft({...sensitive,aiDraftStatus:'READY',aiDraft:draft,
        onDraftWithAi:vi.fn(),onUseAiDraft:vi.fn()})).toBeNull();
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('rejects malformed AI draft fields and never treats them as approved', async () => {
    const malformed = [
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
      await expect(draftApplicationAnswerWithAi(scope, () => scope))
        .rejects.toMatchObject({ code: 'INVALID_RESPONSE' });
    }
  });

  it('accepts disabled and unavailable responses without inventing an answer', async () => {
    const fetchMock = vi.fn<typeof fetch>();
    vi.stubGlobal('fetch', fetchMock);
    for (const status of ['DISABLED', 'UNAVAILABLE'] as const) {
      fetchMock.mockResolvedValueOnce(Response.json({
        ...response, ai_draft_status: status, ai_draft: null,
      }));
      const result = await draftApplicationAnswerWithAi(scope, () => scope);
      expect(result.ai_draft_status).toBe(status);
      expect(result.ai_draft).toBeNull();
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

  it('requires an explicit action to request and then use the unreviewed draft', () => {
    const onDraftWithAi = vi.fn();
    const onUseAiDraft = vi.fn();
    const props = {
      ...baseProps,
      aiDraftStatus: 'READY' as const,
      aiDraft: draft,
      onDraftWithAi,
      onUseAiDraft,
    };
    const markup = renderToStaticMarkup(<ApplicationAnswerMatching {...props} />);
    expect(markup).toContain('Draft answer with AI');
    expect(markup).toContain('AI answer draft');
    expect(markup).toContain(draft.answer);
    expect(markup).toContain('python, sql');
    expect(markup).toContain('Not saved, approved, or submitted');
    expect(onDraftWithAi).not.toHaveBeenCalled();
    expect(onUseAiDraft).not.toHaveBeenCalled();

    const buttons = findButtons(ApplicationAnswerMatching(props));
    expect(buttons.find(button => button.props['aria-label'] === 'Draft answer with AI')?.props.disabled)
      .toBe(false);
    const use = buttons.find(
      button => button.props['aria-label'] === 'Use AI draft (review required)');
    expect(use).toBeDefined();
    use?.props.onClick?.();
    expect(onUseAiDraft).toHaveBeenCalledExactlyOnceWith(draft.answer);
  });

  it('renders loading, disabled, and unavailable states without an answer button', () => {
    const loading = renderToStaticMarkup(<ApplicationAnswerMatching
      {...baseProps} aiDraftStatus="loading" onDraftWithAi={vi.fn()} />);
    expect(loading).toContain('Drafting an unreviewed answer from approved profile facts');

    const disabled = renderToStaticMarkup(<ApplicationAnswerMatching
      {...baseProps} aiDraftStatus="DISABLED" onDraftWithAi={vi.fn()} />);
    expect(disabled).toContain('AI answer drafting is disabled for this profile.');

    const unavailable = renderToStaticMarkup(<ApplicationAnswerMatching
      {...baseProps} aiDraftStatus="UNAVAILABLE" onDraftWithAi={vi.fn()} />);
    expect(unavailable).toContain('No AI draft was generated.');
    expect(unavailable).not.toContain('Use AI draft (review required)');
    expect(findButtons(ApplicationAnswerMatching({
      ...baseProps, aiDraftStatus: 'loading', onDraftWithAi: vi.fn(),
    })).find(button => button.props['aria-label'] === 'Draft answer with AI')?.props.disabled)
      .toBe(true);
  });
});
