// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ResumeOutcomeAnalytics } from './resume-outcome-analytics';

const emptyMetrics = {
  counts: { response: 0, screen: 0, interview: 0, outcome: 0 },
  unknown: { response: 0, screen: 0, interview: 0, outcome: 0 },
  rates: { response: null, screen: null, interview: null, outcome: null },
};

const report = {
  profile_id: 'profile / one', since: null, until: null, sample_size: 1,
  interpretation: 'OBSERVATIONAL' as const, warnings: ['SELECTION_BIAS', 'SPARSE_SAMPLE'],
  totals: {
    counts: { response: 1, screen: 0, interview: 0, outcome: 0 },
    unknown: { response: 0, screen: 1, interview: 1, outcome: 1 },
    rates: { response: 1, screen: 0, interview: 0, outcome: 0 },
  },
  versions: [{
    variant_id: 'private-variant-id', variant_identity: 'TEXT_SHA256' as const,
    document_versions: [2], sample_size: 1, warnings: ['SPARSE_SAMPLE'],
    counts: { response: 1, screen: 0, interview: 0, outcome: 0 },
    unknown: { response: 0, screen: 1, interview: 1, outcome: 1 },
    rates: { response: 1, screen: 0, interview: 0, outcome: 0 },
  }],
};

describe('resume version outcome analytics', () => {
  let root: ReturnType<typeof createRoot> | undefined;
  let container: HTMLDivElement | undefined;

  afterEach(async () => {
    if (root) await act(async () => root!.unmount());
    container?.remove();
    root = undefined;
    container = undefined;
    vi.unstubAllGlobals();
  });

  it('loads profile-scoped counts and labels the limits of user-reported attribution', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json(report));
    vi.stubGlobal('fetch', fetcher);
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(<ResumeOutcomeAnalytics profileId="profile / one" />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });

    expect(fetcher).toHaveBeenCalledWith(
      '/profiles/profile%20%2F%20one/resume-outcomes',
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(container.textContent).toContain('Matching resume text');
    expect(container.textContent).toContain('2');
    expect(container.textContent).toContain('1 / 0 unknown · 100.0%');
    expect(container.textContent).toContain('selection bias and sparse samples');
    expect(container.textContent).toContain('does not verify employer receipt or submission');
    expect(container.textContent).toMatch(/Outcome.{0,2} combines offer, rejection, and withdrawal reports\./);
    expect(container.textContent).not.toContain('private-variant-id');
  });

  it('applies inclusive UTC day bounds and reports empty samples without dividing by zero', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    const empty = { ...report, since: '2026-11-01T00:00:00+00:00',
      until: '2026-11-02T23:59:59.999000+00:00', sample_size: 0,
      totals: emptyMetrics, versions: [], warnings: ['SELECTION_BIAS', 'SPARSE_SAMPLE'] };
    const fetcher = vi.fn<typeof fetch>().mockImplementation(
      () => Promise.resolve(Response.json(empty)),
    );
    vi.stubGlobal('fetch', fetcher);
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(<ResumeOutcomeAnalytics profileId="profile / one" />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    const start = container.querySelector<HTMLInputElement>('[aria-label="Outcome window start"]')!;
    const end = container.querySelector<HTMLInputElement>('[aria-label="Outcome window end"]')!;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
      setter.call(start, '2026-11-01');
      start.dispatchEvent(new Event('change', { bubbles: true }));
      setter.call(end, '2026-11-02');
      end.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await act(async () => {
      container!.querySelector('form')!.dispatchEvent(
        new Event('submit', { bubbles: true, cancelable: true }),
      );
      await new Promise(resolve => setTimeout(resolve, 0));
    });

    expect(fetcher).toHaveBeenLastCalledWith(
      '/profiles/profile%20%2F%20one/resume-outcomes?since=2026-11-01T00%3A00%3A00Z&until=2026-11-02T23%3A59%3A59.999Z',
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(container.textContent).toContain('No user-reported resume versions or outcomes are available');
    expect(container.textContent).not.toContain('NaN');
  });

  it('shows the read failure and does not imply unobserved outcomes are negative', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    vi.stubGlobal('fetch', vi.fn<typeof fetch>().mockResolvedValue(
      Response.json({ detail: 'unavailable' }, { status: 503 }),
    ));
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(<ResumeOutcomeAnalytics profileId="profile / one" />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });

    expect(container.querySelector('[role="alert"]')).not.toBeNull();
    expect(container.textContent).not.toContain('0% success');
    expect(container.textContent).not.toContain('No responses');
  });
});
