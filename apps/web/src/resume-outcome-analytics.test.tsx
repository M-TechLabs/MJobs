// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ResumeOutcomeAnalytics } from './resume-outcome-analytics';

const emptyMetrics = {
  counts: { response: 0, screen: 0, interview: 0, offer: 0, rejected: 0, withdrawn: 0 },
  unknown: { response: 0, screen: 0, interview: 0, offer: 0, rejected: 0, withdrawn: 0 },
  rates: { response: null, screen: null, interview: null, offer: null, rejected: null, withdrawn: null },
};

const report = {
  profile_id: 'profile / one', since: null, until: null, sample_size: 1,
  interpretation: 'OBSERVATIONAL' as const, minimum_rate_sample_size: 5, warnings: ['SELECTION_BIAS', 'SPARSE_SAMPLE'],
  totals: {
    counts: { response: 1, screen: 0, interview: 0, offer: 1, rejected: 0, withdrawn: 0 },
    unknown: { response: 0, screen: 1, interview: 1, offer: 0, rejected: 1, withdrawn: 1 },
    rates: { response: null, screen: null, interview: null, offer: null, rejected: null, withdrawn: null },
  },
  versions: [{
    variant_id: 'private-variant-id', label: 'Resume variant 1234abcd',
    variant_identity: 'TEXT_SHA256' as const,
    document_versions: [2], sample_size: 1, warnings: ['SPARSE_SAMPLE'],
    counts: { response: 1, screen: 0, interview: 0, offer: 1, rejected: 0, withdrawn: 0 },
    unknown: { response: 0, screen: 1, interview: 1, offer: 0, rejected: 1, withdrawn: 1 },
    rates: { response: null, screen: null, interview: null, offer: null, rejected: null, withdrawn: null },
  }],
};

type SyntheticReport = typeof report;
type PendingOutcomeRead = {
  path: string;
  signal: AbortSignal;
  resolve: (value: SyntheticReport) => void;
  reject: (reason?: unknown) => void;
};

function reportFor(profile_id: string, sample_size: number): SyntheticReport {
  const counts = { response: sample_size, screen: 0, interview: 0, offer: 0, rejected: 0, withdrawn: 0 };
  const unknown = { response: 0, screen: sample_size, interview: sample_size,
    offer: sample_size, rejected: sample_size, withdrawn: sample_size };
  const rates = { response: null, screen: null, interview: null,
    offer: null, rejected: null, withdrawn: null };
  return {
    ...report,
    profile_id,
    sample_size,
    totals: { counts, unknown, rates },
    versions: [{ ...report.versions[0], sample_size, counts, unknown, rates }],
  };
}

function controlledOutcomeRequest() {
  const calls: PendingOutcomeRead[] = [];
  const request = vi.fn((path: string, { signal }: { signal: AbortSignal }) =>
    new Promise<SyntheticReport>((resolve, reject) => calls.push({ path, signal, resolve, reject })));
  return { request, calls };
}

async function applyWindow(container: HTMLDivElement, startDay: string, endDay: string) {
  const start = container.querySelector<HTMLInputElement>('[aria-label="Outcome window start"]')!;
  const end = container.querySelector<HTMLInputElement>('[aria-label="Outcome window end"]')!;
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    setter.call(start, startDay);
    start.dispatchEvent(new Event('change', { bubbles: true }));
    setter.call(end, endDay);
    end.dispatchEvent(new Event('change', { bubbles: true }));
  });
  await act(async () => {
    container.querySelector('form')!.dispatchEvent(
      new Event('submit', { bubbles: true, cancelable: true }),
    );
    await new Promise(resolve => setTimeout(resolve, 0));
  });
}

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
    expect(container.textContent).toContain('Resume variant 1234abcd');
    expect(container.textContent).toContain('2');
    expect(container.textContent).toContain('1 observed · 0 unknown · rate withheld');
    expect(container.textContent).not.toContain('%');
    expect(container.textContent).toContain('selection bias and sparse samples');
    expect(container.textContent).toContain('does not verify employer receipt or submission');
    expect(container.textContent).toContain('Offers, rejections, and withdrawals appear in separate columns');
    expect(container.textContent).not.toContain('combines offer, rejection, and withdrawal reports');
    const headers = [...container.querySelectorAll('thead th')].map(item => item.textContent);
    expect(headers).toEqual([
      'Resume text', 'Document versions', 'Applications',
      'Responses', 'Screens', 'Interviews', 'Offers', 'Rejections', 'Withdrawals',
    ]);
    expect(container.textContent).not.toContain('private-variant-id');
    expect(container.querySelectorAll('.table-scroll').length).toBe(1);
    expect(container.querySelector('.table-wrap')).toBeNull();
    expect(container.querySelector(
      '[role="region"][aria-label="Scrollable resume version table"][tabindex="0"]',
    )).not.toBeNull();
  });

  it('gives distinct rendered labels to distinct resume text variants', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    const twoVariants = {
      ...report,
      sample_size: 2,
      versions: [
        { ...report.versions[0], label: 'Resume variant 1111aaaa', variant_id: 'a'.repeat(64), warnings: [] },
        { ...report.versions[0], label: 'Resume variant 2222bbbb', variant_id: 'b'.repeat(64), warnings: [] },
      ],
    };
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(<ResumeOutcomeAnalytics profileId="profile / one"
        request={async () => twoVariants} />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });

    const labels = [...container.querySelectorAll('tbody th[scope="row"]')]
      .map(item => item.textContent);
    expect(labels).toEqual([
      'All versions', 'Resume variant 1111aaaa', 'Resume variant 2222bbbb',
    ]);
  });

  it('shows a share only as a minimum and gives no percentage to an unreported milestone', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    const metrics = {
      counts: { response: 1, screen: 0, interview: 0, offer: 2, rejected: 0, withdrawn: 0 },
      unknown: { response: 4, screen: 5, interview: 5, offer: 3, rejected: 5, withdrawn: 5 },
      rates: { response: 0.2, screen: null, interview: null, offer: 0.4, rejected: null, withdrawn: null },
    };
    const eligible = { ...report, sample_size: 5, warnings: ['SELECTION_BIAS'], totals: metrics,
      versions: [{ ...report.versions[0], ...metrics, sample_size: 5, warnings: [] }] };
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(<ResumeOutcomeAnalytics profileId="profile / one" request={async () => eligible} />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });

    expect(container.textContent).toContain('1 observed · 4 unknown · at least 20.0%');
    expect(container.textContent).toContain('2 observed · 3 unknown · at least 40.0%');
    expect(container.textContent).toContain('0 observed · 5 unknown · no rate');
    expect(container.textContent).not.toMatch(/\b0\.0%/);
    expect(container.textContent).toContain('unknown rather than negative');
  });

  it('applies inclusive UTC day bounds and reports empty samples without dividing by zero', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    const empty = { ...report, since: '2026-11-01T00:00:00+00:00',
      until: '2026-11-02T23:59:59.999999+00:00', sample_size: 0,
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
      '/profiles/profile%20%2F%20one/resume-outcomes?since=2026-11-01T00%3A00%3A00Z&until=2026-11-02T23%3A59%3A59.999999Z',
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(fetcher.mock.calls[fetcher.mock.calls.length - 1]?.[0]).not.toContain('2026-11-03T00');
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

  it('ignores late successful profile reads across A-B-A when requests ignore abort', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    const { request, calls } = controlledOutcomeRequest();
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(<ResumeOutcomeAnalytics profileId="profile / one" request={request} />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    await act(async () => {
      root!.render(<ResumeOutcomeAnalytics profileId="profile-b" request={request} />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(calls[0].signal.aborted).toBe(true);
    await act(async () => {
      root!.render(<ResumeOutcomeAnalytics profileId="profile / one" request={request} />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(calls[1].signal.aborted).toBe(true);

    await act(async () => {
      calls[2].resolve(reportFor('profile / one', 3));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(container.textContent).toContain('3 applications in this sample');
    await act(async () => {
      calls[0].resolve(reportFor('profile / one', 4));
      calls[1].resolve(reportFor('profile-b', 9));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(container.textContent).toContain('3 applications in this sample');
    expect(container.textContent).not.toContain('4 applications');
    expect(container.textContent).not.toContain('9 applications');
  });

  it('masks old window data and ignores a late window rejection after abort', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    const { request, calls } = controlledOutcomeRequest();
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(<ResumeOutcomeAnalytics profileId="profile / one" request={request} />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    await act(async () => {
      calls[0].resolve(reportFor('profile / one', 1));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(container.textContent).toContain('1 application in this sample');

    await applyWindow(container, '2026-11-01', '2026-11-02');
    expect(calls[1].path).toBe(
      '/profiles/profile%20%2F%20one/resume-outcomes?since=2026-11-01T00%3A00%3A00Z&until=2026-11-02T23%3A59%3A59.999999Z',
    );
    expect(calls[1].path).not.toContain('2026-11-03T00');
    expect(calls[1].signal.aborted).toBe(false);
    expect(container.textContent).not.toContain('1 application in this sample');
    expect(container.querySelector('[role="status"]')).not.toBeNull();

    await applyWindow(container, '2026-11-01', '2026-11-03');
    expect(calls[1].signal.aborted).toBe(true);
    await act(async () => {
      calls[2].resolve(reportFor('profile / one', 3));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    await act(async () => {
      calls[1].reject(new Error('stale window read failed'));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(container.textContent).toContain('3 applications in this sample');
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(container.textContent).not.toContain('stale window read failed');
  });

  it('invalidates pending success and rejection when the component is cleaned up', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    const { request, calls } = controlledOutcomeRequest();
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(<ResumeOutcomeAnalytics profileId="profile / one" request={request} />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    await act(async () => {
      root!.render(<ResumeOutcomeAnalytics profileId="profile-b" request={request} />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    await act(async () => {
      root!.unmount();
    });
    root = undefined;
    expect(calls[0].signal.aborted).toBe(true);
    expect(calls[1].signal.aborted).toBe(true);
    await act(async () => {
      calls[0].resolve(reportFor('profile / one', 4));
      calls[1].reject(new Error('late cleanup rejection'));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(container.textContent).toBe('');
  });
});
