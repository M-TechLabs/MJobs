// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, queryByRole } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from './api';
import { DiceSearchPreview } from './dice-search-preview';

vi.mock('./api', () => ({ api: vi.fn() }));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

let container: HTMLDivElement;
let root: Root;

async function render(profileId = 'profile-1') {
  await act(async () => root.render(<DiceSearchPreview profileId={profileId}/>));
}

async function submit(keyword = 'software engineer', location = 'Remote') {
  await act(async () => {
    fireEvent.change(getByRole(container, 'textbox', { name: 'Keyword' }), { target: { value: keyword } });
    fireEvent.change(getByRole(container, 'textbox', { name: 'Location (optional)' }), { target: { value: location } });
    fireEvent.submit(getByRole(container, 'form', { name: 'Dice job preview search' }));
  });
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
  vi.mocked(api).mockReset();
});

afterEach(async () => {
  await act(async () => root.render(null));
  container.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('Dice job preview', () => {
  it('submits only once with the entered search text', async () => {
    const pending = deferred<unknown>();
    vi.mocked(api).mockReturnValue(pending.promise);
    await render();
    await act(async () => {
      fireEvent.change(getByRole(container, 'textbox', { name: 'Keyword' }), { target: { value: '  backend  ' } });
      fireEvent.submit(getByRole(container, 'form', { name: 'Dice job preview search' }));
      fireEvent.submit(getByRole(container, 'form', { name: 'Dice job preview search' }));
    });

    expect(api).toHaveBeenCalledTimes(1);
    expect(api).toHaveBeenCalledWith('/profiles/profile-1/source-previews/dice', {
      method: 'POST',
      body: JSON.stringify({ keyword: 'backend' }),
      cache: 'no-store',
      signal: expect.any(AbortSignal),
    });
    await act(async () => pending.resolve({ provider: 'dice', jobs: [] }));
  });

  it('binds returned jobs to safe external links and displays their fields', async () => {
    vi.mocked(api).mockResolvedValue({
      provider: 'dice', jobs: [{ title: 'Platform Engineer', company: 'Example Co', url: 'https://www.dice.com/job-detail/123' }],
    });
    await render();
    await submit('platform', 'New York');

    expect(api).toHaveBeenCalledWith('/profiles/profile-1/source-previews/dice', expect.objectContaining({
      body: JSON.stringify({ keyword: 'platform', location: 'New York' }),
    }));
    expect(getByRole(container, 'link', { name: 'Platform Engineer' })).toMatchObject({
      href: 'https://www.dice.com/job-detail/123',
      target: '_blank',
      rel: 'noreferrer',
    });
    expect(container.textContent).toContain('Example Co');
  });

  it.each([
    ['dot', 'https://www.dice.com/job-detail/role.v2', 'https://www.dice.com/job-detail/role.v2'],
    ['tilde', 'https://dice.com/job-detail/role~v2?ref=preview#listing', 'https://www.dice.com/job-detail/role~v2'],
    ['explicit default port', 'https://www.dice.com:443/job-detail/role_2/', 'https://www.dice.com/job-detail/role_2/'],
    ['apex host', 'https://dice.com/job-detail/123', 'https://www.dice.com/job-detail/123'],
    ['query string', 'https://www.dice.com/job-detail/123?tracking=1', 'https://www.dice.com/job-detail/123'],
    ['fragment', 'https://www.dice.com/job-detail/123#private', 'https://www.dice.com/job-detail/123'],
  ])('accepts and canonicalizes a valid %s slug', async (_label, url, expectedUrl) => {
    vi.mocked(api).mockResolvedValue({
      provider: 'dice', jobs: [{ title: 'Engineer', company: 'Example Co', url }],
    });
    await render();
    await submit('engineer', '');

    expect(getByRole(container, 'link', { name: 'Engineer' }).getAttribute('href')).toBe(expectedUrl);
  });

  it('aborts and ignores a stale failure after switching profiles', async () => {
    const pending = deferred<unknown>();
    vi.mocked(api).mockReturnValue(pending.promise);
    await render();
    await submit();
    const options = vi.mocked(api).mock.calls[0][1] as RequestInit;

    await render('profile-2');
    expect(options.signal?.aborted).toBe(true);
    await act(async () => pending.reject(new Error('stale failure')));
    expect(queryByRole(container, 'alert')).toBeNull();
    expect(container.textContent).not.toContain('stale failure');
  });

  it('aborts an in-flight preview when unmounted', async () => {
    const pending = deferred<unknown>();
    vi.mocked(api).mockReturnValue(pending.promise);
    await render();
    await submit();
    const options = vi.mocked(api).mock.calls[0][1] as RequestInit;

    await act(async () => root.render(null));
    expect(options.signal?.aborted).toBe(true);
    await act(async () => pending.resolve({ provider: 'dice', jobs: [] }));
  });

  it('announces an empty result set accessibly', async () => {
    vi.mocked(api).mockResolvedValue({ provider: 'dice', jobs: [] });
    await render();
    await submit('no matches', '');

    expect(getByRole(container, 'status').textContent).toContain('No Dice jobs matched');
  });

  it('announces fixed unavailable errors without exposing diagnostics', async () => {
    vi.mocked(api).mockRejectedValue(new Error('private service diagnostic'));
    await render();
    await submit('designer', '');

    expect(getByRole(container, 'alert').textContent).toBe('Dice preview is unavailable. Try again later.');
    expect(container.textContent).not.toContain('private service diagnostic');
  });

  it.each([
    ['foreign host', 'https://jobs.example.test/job-detail/123'],
    ['unapproved Dice subdomain', 'https://jobs.dice.com/job-detail/123'],
    ['noncanonical route', 'https://www.dice.com/jobs/123'],
    ['nested job-detail path', 'https://www.dice.com/job-detail/team/123'],
    ['dot-segment path', 'https://www.dice.com/job-detail/../123'],
    ['dot-only slug', 'https://www.dice.com/job-detail/.'],
    ['double-dot slug', 'https://www.dice.com/job-detail/..'],
    ['non-HTTPS scheme', 'http://www.dice.com/job-detail/123'],
    ['nondefault port', 'https://www.dice.com:8443/job-detail/123'],
    ['URL credentials', 'https://user:secret@www.dice.com/job-detail/123'],
    ['unsafe scheme', 'javascript:alert(1)'],
  ])('rejects a result URL with %s instead of rendering a link', async (_reason, url) => {
    vi.mocked(api).mockResolvedValue({
      provider: 'dice', jobs: [{ title: 'Unsafe', company: 'Example Co', url }],
    });
    await render();
    await submit('unsafe', '');

    expect(queryByRole(container, 'link')).toBeNull();
    expect(getByRole(container, 'alert').textContent).toBe('Dice preview is unavailable. Try again later.');
  });

  it('rejects unsafe result URLs instead of rendering a link', async () => {
    vi.mocked(api).mockResolvedValue({
      provider: 'dice', jobs: [{ title: 'Unsafe', company: 'Example Co', url: 'javascript:alert(1)' }],
    });
    await render();
    await submit('unsafe', '');

    expect(queryByRole(container, 'link')).toBeNull();
    expect(getByRole(container, 'alert').textContent).toBe('Dice preview is unavailable. Try again later.');
  });
});
