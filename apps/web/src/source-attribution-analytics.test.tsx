// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SourceAttributionAnalytics } from './source-attribution-analytics';

const result = {
  profile_id: 'profile / one',
  total_jobs: 1,
  sampled_jobs: 1,
  truncated: false,
  coverage: { total_jobs: 1, sampled_jobs: 1, first_discovered: 1,
    authoritative_posting: 1, application_source: 1 },
  fastest_discovery: {
    compared_jobs: 1,
    tied_jobs: 1,
    leader: null,
    sources: [{ source: 'Alpha Board', observed_jobs: 1, first_discoveries: 0,
      tied_first_discoveries: 1, compared_jobs: 1, median_lag_seconds: 0 }],
  },
  jobs: [
    {
      job_id: 'job-one', title: 'Systems Engineer', company: 'Example Employer',
      first_discovered: { source: null, sources: ['Alpha Board', 'Beta Board'],
        observed_at: '2026-05-01T08:00:00+00:00', tied: true },
      authoritative_posting: { source: 'Beta Board', authority: 'VERIFIED_EMPLOYER' },
      application_source: { source: 'Beta Board', application_state: 'PREPARED' },
    },
    {
      job_id: 'job-ambiguous', title: 'Platform Engineer', company: 'Example Employer',
      first_discovered: null, authoritative_posting: null,
      application_source: { source: null, application_state: 'PREPARED' },
    },
  ],
};

describe('source attribution analytics view', () => {
  let root: ReturnType<typeof createRoot> | undefined;
  let container: HTMLDivElement | undefined;

  afterEach(async () => {
    if (root) await act(async () => root!.unmount());
    container?.remove();
    root = undefined;
    container = undefined;
    vi.unstubAllGlobals();
  });

  it('loads the selected profile and explains tied, saved source evidence', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json(result));
    vi.stubGlobal('fetch', fetcher);
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(<SourceAttributionAnalytics profileId="profile / one" />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });

    expect(fetcher).toHaveBeenCalledWith(
      '/analytics/source-attribution?profile_id=profile%20%2F%20one',
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(container.textContent).toContain('No single source leads across 1 comparable jobs.');
    expect(container.textContent).toContain('Tied: Alpha Board, Beta Board');
    expect(container.textContent).toContain('Beta Board · VERIFIED_EMPLOYER');
    expect(container.textContent).toContain('Beta Board · saved state PREPARED');
    expect(container.textContent).toContain('Unknown source · saved state PREPARED');
    expect(container.textContent).toContain('A saved state does not confirm external submission.');
    expect(container.textContent).not.toContain('secret-endpoint');
    expect(container.querySelectorAll('.table-scroll').length).toBe(2);
    expect(container.querySelector('.table-wrap')).toBeNull();
    expect(container.querySelector(
      '[role="region"][aria-label="Scrollable job attribution table"][tabindex="0"]',
    )).not.toBeNull();
  });

  it('renders an empty state without a profile and a retryable error state on failure', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);

    await act(async () => { root!.render(<SourceAttributionAnalytics profileId="" />); });
    expect(container.textContent).toContain('Select a profile to view its application route attribution.');

    const fetcher = vi.fn<typeof fetch>()
      .mockRejectedValueOnce(new Error('Network down'))
      .mockResolvedValueOnce(Response.json(result));
    vi.stubGlobal('fetch', fetcher);

    await act(async () => {
      root!.render(<SourceAttributionAnalytics profileId="profile / one" />);
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('Network down');
    const retryBtn = Array.from(container.querySelectorAll('button')).find(btn => btn.textContent === 'Retry source attribution');
    expect(retryBtn).toBeTruthy();

    await act(async () => {
      retryBtn!.click();
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain('Beta Board · VERIFIED_EMPLOYER');
  });

  it('keeps the current profile route when an aborted earlier read finishes late', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    const pending: Array<(response: Response) => void> = [];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(
      () => new Promise<Response>(resolve => pending.push(resolve)),
    );
    vi.stubGlobal('fetch', fetcher);
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);

    await act(async () => { root!.render(<SourceAttributionAnalytics profileId="profile / one" />); });
    await act(async () => { root!.render(<SourceAttributionAnalytics profileId="other-profile" />); });
    expect(pending).toHaveLength(2);
    expect((fetcher.mock.calls[0][1]!.signal as AbortSignal).aborted).toBe(true);

    const current = {
      ...result, profile_id: 'other-profile',
      jobs: [{ ...result.jobs[0], application_source: { source: 'Alpha Board', application_state: 'PREPARED' } }],
    };
    await act(async () => { pending[1](Response.json(current)); });
    expect(container.textContent).toContain('Alpha Board · saved state PREPARED');

    // Cancellation is best effort once a response has already resolved.
    await act(async () => { pending[0](Response.json(result)); });
    expect(container.textContent).toContain('Alpha Board · saved state PREPARED');
    expect(container.textContent).not.toContain('Beta Board · saved state PREPARED');
  });
});
