import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  JobActionsQuickNav,
  JobApplicationActions,
  jumpToJobActionSection,
  type JobApplicationActionsProps,
} from './job-application-actions';

const baseProps: JobApplicationActionsProps = {
  disabled: false,
  directRouteAvailable: true,
  distinctRouteCount: 2,
  routePreference: 'PREFER_VERIFIED',
  selectedRouteId: 'route-selected',
  routeReviewRequired: false,
  preservedRouteId: null,
  onPrepare: vi.fn(),
};

type TestElementProps = { children?: React.ReactNode; disabled?: boolean; onClick?: () => void };

type TestSelectProps = {
  children?: React.ReactNode;
  disabled?: boolean;
  value?: string;
  onChange?: (event: { currentTarget: { value: string } }) => void;
};

function findButton(node: unknown, label: string): React.ReactElement<TestElementProps> | null {
  if (!React.isValidElement<TestElementProps>(node)) return null;
  const labelText = React.Children.toArray(node.props.children)
    .map(child => typeof child === 'string' || typeof child === 'number' ? child : '')
    .join('').trim();
  if (node.type === 'button' && labelText === label) return node;
  const children = React.Children.toArray(node.props.children);
  for (const child of children) {
    const match = findButton(child, label);
    if (match) return match;
  }
  return null;
}

function findSelect(node: unknown): React.ReactElement<TestSelectProps> | null {
  if (!React.isValidElement(node)) return null;
  if (node.type === 'select') return node as React.ReactElement<TestSelectProps>;
  for (const child of React.Children.toArray((node.props as { children?: React.ReactNode }).children)) {
    const match = findSelect(child);
    if (match) return match;
  }
  return null;
}

function render(props: Partial<JobApplicationActionsProps> = {}) {
  return JobApplicationActions({ ...baseProps, ...props });
}

describe('JobApplicationActions', () => {
  it('queues default, direct, selected, and genuinely distinct route preparations', () => {
    const onPrepare = vi.fn();
    const tree = render({ onPrepare });
    const cases = [
      ['Prepare Application', 'DEFAULT', undefined],
      ['Apply Direct', 'EMPLOYER_SITE', undefined],
      ['Apply via Selected Route', 'THIS_ROUTE', 'route-selected'],
      ['Apply via Distinct Routes (2)', 'ALL_DISTINCT', undefined],
    ] as const;

    for (const [label] of cases) {
      const button = findButton(tree, label);
      expect(button, `${label} should be available`).not.toBeNull();
      expect(button?.props.onClick).toBeDefined();
      button?.props.onClick?.();
    }

    expect(onPrepare.mock.calls).toEqual([
      ['DEFAULT'],
      ['EMPLOYER_SITE'],
      ['THIS_ROUTE', 'route-selected'],
      ['ALL_DISTINCT'],
    ]);
    expect(renderToStaticMarkup(tree)).toContain('These actions never submit to an employer.');
  });

  it('disables route actions that conflict with user route choice or missing route evidence', () => {
    const tree = render({
      routePreference: 'USER_CHOICE',
      selectedRouteId: '',
      directRouteAvailable: false,
      distinctRouteCount: 0,
    });
    for (const label of [
      'Prepare Application', 'Apply Direct', 'Apply via Selected Route',
      'Apply via Distinct Routes (0)',
    ]) {
      expect(findButton(tree, label)?.props.disabled).toBe(true);
    }
  });

  it('prepares exactly the selected route after a user-choice selection', () => {
    const onPrepare = vi.fn();
    const tree = render({ routePreference: 'USER_CHOICE', onPrepare });
    const primary = findButton(tree, 'Prepare Application');

    expect(primary?.props.disabled).toBe(false);
    primary?.props.onClick?.();
    expect(onPrepare.mock.calls).toEqual([['THIS_ROUTE', 'route-selected']]);
    expect(findButton(tree, 'Apply Direct')?.props.disabled).toBe(true);
    expect(findButton(tree, 'Apply via Distinct Routes (2)')?.props.disabled).toBe(true);

    for (const context of [
      { selectedRouteId: '' },
      { disabled: true },
      { routeReviewRequired: true, preservedRouteId: 'route-selected' },
    ]) {
      const blocked = render({ routePreference: 'USER_CHOICE', ...context });
      expect(findButton(blocked, 'Prepare Application')?.props.disabled).toBe(true);
    }
  });

  it('keeps only the preserved route available while source route review is required', () => {
    const tree = render({ routeReviewRequired: true, preservedRouteId: 'route-selected' });
    expect(findButton(tree, 'Prepare Application')?.props.disabled).toBe(true);
    expect(findButton(tree, 'Apply Direct')?.props.disabled).toBe(true);
    expect(findButton(tree, 'Apply via Distinct Routes (2)')?.props.disabled).toBe(true);
    expect(findButton(tree, 'Apply via Selected Route')?.props.disabled).toBe(false);

    const otherRoute = render({ routeReviewRequired: true, preservedRouteId: 'another-route' });
    expect(findButton(otherRoute, 'Apply via Selected Route')?.props.disabled).toBe(true);
  });

  it('renders optional review-first document generation shortcuts when handlers are supplied', () => {
    const onGenerateResume = vi.fn();
    const onGenerateCoverLetter = vi.fn();
    const tree = render({ onGenerateResume, onGenerateCoverLetter });
    const resumeBtn = findButton(tree, 'Generate Resume');
    const coverBtn = findButton(tree, 'Generate Cover Letter');

    expect(resumeBtn?.props.disabled).toBe(false);
    expect(coverBtn?.props.disabled).toBe(false);
    resumeBtn?.props.onClick?.();
    coverBtn?.props.onClick?.();
    expect(onGenerateResume).toHaveBeenCalledTimes(1);
    expect(onGenerateCoverLetter).toHaveBeenCalledTimes(1);
    expect(renderToStaticMarkup(tree)).toContain(
      'Opens the review-first resume PDF page-fit or read-only cover letter preview section above.',
    );

    const disabledTree = render({
      onGenerateResume,
      onGenerateCoverLetter,
      documentShortcutsDisabled: true,
    });
    expect(findButton(disabledTree, 'Generate Resume')?.props.disabled).toBe(true);
    expect(findButton(disabledTree, 'Generate Cover Letter')?.props.disabled).toBe(true);
  });

  it('omits document generation shortcuts when no handlers are supplied', () => {
    const tree = render();
    expect(findButton(tree, 'Generate Resume')).toBeNull();
    expect(findButton(tree, 'Generate Cover Letter')).toBeNull();
  });

  it('selects an optional campaign policy for preparation without changing route actions', () => {
    const onPrepare = vi.fn();
    const onSelectCampaign = vi.fn();
    const campaigns = [
      { id: 'campaign-a', name: 'Reviewed systems', documentPolicyLabel: 'Create drafts only on request, with review' },
      { id: 'campaign-b', name: 'Approved only', documentPolicyLabel: 'Use approved profile documents only' },
    ];
    const tree = render({ onPrepare, campaigns, selectedCampaignId: 'campaign-a', onSelectCampaign });
    const markup = renderToStaticMarkup(tree);
    expect(markup).toContain('aria-label="Campaign policy for document preparation"');
    expect(markup).toContain('No campaign (global policy)');
    expect(markup).toContain('Reviewed systems: Create drafts only on request, with review');
    expect(markup).toContain('A linked campaign pins its saved configuration version for this request.');

    const select = findSelect(tree);
    expect(select?.props.value).toBe('campaign-a');
    select?.props.onChange?.({ currentTarget: { value: 'campaign-b' } });
    expect(onSelectCampaign).toHaveBeenCalledWith('campaign-b');
    expect(onPrepare).not.toHaveBeenCalled();
    expect(findButton(render({ campaigns, selectedCampaignId: 'campaign-a', onSelectCampaign, disabled: true }), 'Prepare Application')?.props.disabled).toBe(true);
    expect(renderToStaticMarkup(render({ campaigns, selectedCampaignId: 'campaign-a', onSelectCampaign, disabled: true }))).toContain('disabled=""');
    expect(findSelect(render())).toBeNull();
  });
});

describe('JobActionsQuickNav', () => {
  it('renders jump targets and invokes the selected target id', () => {
    const onJump = vi.fn();
    const targets = [
      { id: 'job-tracking-section', label: 'Track & note' },
      { id: 'job-resume-section', label: 'Resume' },
      { id: 'job-application-actions-section', label: 'Prepare & apply' },
    ];
    const tree = JobActionsQuickNav({ targets, onJump });
    expect(renderToStaticMarkup(tree!)).toContain('aria-label="Job quick actions"');

    for (const target of targets) {
      const btn = findButton(tree, target.label);
      expect(btn, `${target.label} jump button should exist`).not.toBeNull();
      btn?.props.onClick?.();
    }
    expect(onJump.mock.calls).toEqual(targets.map(target => [target.id]));
  });

  it('returns null when there are no jump targets', () => {
    expect(JobActionsQuickNav({ targets: [] })).toBeNull();
  });

  it('scrolls and focuses matching elements using reduced-motion preference', () => {
    const origDocument = globalThis.document;
    const origWindow = globalThis.window;
    const scrollIntoView = vi.fn();
    const focus = vi.fn();
    Object.defineProperty(globalThis, 'document', {
      configurable: true,
      value: {
        getElementById: (id: string) =>
          id === 'job-resume-section' ? { scrollIntoView, focus } : null,
      },
    });
    Object.defineProperty(globalThis, 'window', {
      configurable: true,
      value: {
        matchMedia: () => ({ matches: true }),
      },
    });
    try {
      expect(jumpToJobActionSection('job-resume-section')).toBe(true);
      expect(scrollIntoView).toHaveBeenCalledWith({ behavior: 'auto', block: 'start' });
      expect(focus).toHaveBeenCalledWith({ preventScroll: true });
      expect(jumpToJobActionSection('missing-section')).toBe(false);
    } finally {
      Object.defineProperty(globalThis, 'document', { configurable: true, value: origDocument });
      Object.defineProperty(globalThis, 'window', { configurable: true, value: origWindow });
    }
  });
});
