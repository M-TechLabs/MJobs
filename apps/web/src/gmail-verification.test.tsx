import React, { act } from 'react';
import { JSDOM } from 'jsdom';
import { fireEvent, getByLabelText, getByRole, queryByRole } from '@testing-library/dom';
import { describe, expect, it, vi } from 'vitest';
import {
  GmailVerificationPanel,
  type GmailConnection,
  type GmailScan,
  type GmailVerificationClient,
} from './gmail-verification';

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}
const candidate = {
  sender: 'Hiring <jobs@greenhouse.io>',
  subject: 'Verify your application',
  received_at: '2026-12-01T12:30:00+00:00',
  code: '738214',
  link: 'https://boards.greenhouse.io/verify?token=synthetic',
};
const result = (profile = 'profile', application = 'application'): GmailScan => ({
  profile_id: profile, application_id: application, headers_scanned: 1, candidates: [candidate],
});
function client(configured = true): GmailVerificationClient {
  return {
    load: vi.fn(async profileId => ({
      profile_id: profileId, configured, client_configured: true,
    })),
    save: vi.fn(async profileId => ({ profile_id: profileId, configured: true })),
    disconnect: vi.fn(async profileId => ({
      profile_id: profileId, configured: false, revocation_status: 'NOT_CONFIRMED',
    })),
    scan: vi.fn(async (profileId, applicationId) => result(profileId, applicationId)),
  };
}

async function mount(element: React.ReactNode) {
  const dom = new JSDOM('<div id="root"></div>', { url: 'http://localhost/' });
  const oldWindow = globalThis.window;
  const oldDocument = globalThis.document;
  const oldAct = (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT;
  globalThis.window = dom.window as unknown as Window & typeof globalThis;
  globalThis.document = dom.window.document;
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  const { createRoot } = await import('react-dom/client');
  const root = createRoot(dom.window.document.querySelector('#root')!);
  await act(async () => { root.render(element); });
  return {
    body: dom.window.document.body,
    render: async (next: React.ReactNode) => { await act(async () => { root.render(next); }); },
    cleanup: async () => {
      await act(async () => { root.unmount(); });
      globalThis.window = oldWindow;
      globalThis.document = oldDocument;
      (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = oldAct;
      dom.window.close();
    },
  };
}
async function click(body: HTMLElement, name: string) {
  await act(async () => { fireEvent.click(getByRole(body, 'button', { name })); });
}

describe('read-only Gmail verification panel', () => {
  it('loads only connection status and waits for an explicit scan and copy', async () => {
    const service = client();
    const copy = vi.fn(async () => {});
    const view = await mount(<GmailVerificationPanel profileId="profile"
      applicationId="application" client={service} copyText={copy} />);
    try {
      expect(service.load).toHaveBeenCalledExactlyOnceWith('profile');
      expect(service.scan).not.toHaveBeenCalled();
      expect(copy).not.toHaveBeenCalled();
      expect(view.body.textContent).toContain('When you start a scan, MJobs requests headers from up to 10 recent messages through Google’s Gmail service.');
      expect(view.body.textContent).toContain('MJobs may fetch those message bodies');
      expect(view.body.textContent).toContain('Results appear here for your review.');
      expect(view.body.textContent).toContain('The scan leaves your mailbox messages unchanged');
      await click(view.body, 'Scan recent verification messages');
      expect(service.scan).toHaveBeenCalledExactlyOnceWith('profile', 'application');
      expect(getByRole(view.body, 'list', { name: 'Verification candidates' }).textContent)
        .toContain('738214');
      expect(queryByRole(view.body, 'link')).toBeNull();
      expect(copy).not.toHaveBeenCalled();
      await click(view.body, 'Copy code 1');
      expect(copy).toHaveBeenCalledExactlyOnceWith('738214');
      expect(view.body.textContent).toContain('Continue verification yourself');
    } finally { await view.cleanup(); }
  });

  it('requires explicit consent and clears the refresh token after saving', async () => {
    const service = client(false);
    const view = await mount(<GmailVerificationPanel profileId="profile"
      applicationId="application" client={service} />);
    try {
      const input = getByLabelText(view.body, 'Read-only Gmail refresh token') as HTMLInputElement;
      const save = getByRole(view.body, 'button', { name: 'Save Gmail connection' }) as HTMLButtonElement;
      await act(async () => {
        fireEvent.input(input, { target: { value: 'synthetic-private-refresh' } });
      });
      expect(save.disabled).toBe(true);
      await act(async () => {
        fireEvent.click(getByLabelText(view.body, 'I authorize read-only access to this mailbox'));
      });
      expect(save.disabled).toBe(false);
      await click(view.body, 'Save Gmail connection');
      expect(service.save).toHaveBeenCalledExactlyOnceWith('profile', 'synthetic-private-refresh');
      expect(input.value).toBe('');
      expect(view.body.textContent).not.toContain('synthetic-private-refresh');
      expect(service.scan).not.toHaveBeenCalled();
    } finally { await view.cleanup(); }
  });

  it('discards an old scan after profile/application selection changes, including colon IDs', async () => {
    const pending = deferred<GmailScan>();
    const service = client();
    service.scan = vi.fn(() => pending.promise);
    const view = await mount(<GmailVerificationPanel profileId="a:b"
      applicationId="c" client={service} />);
    try {
      await click(view.body, 'Scan recent verification messages');
      await view.render(<GmailVerificationPanel profileId="a"
        applicationId="b:c" client={service} />);
      await act(async () => { pending.resolve(result('a:b', 'c')); });
      expect(service.load).toHaveBeenLastCalledWith('a');
      expect(queryByRole(view.body, 'list', { name: 'Verification candidates' })).toBeNull();
      expect(view.body.textContent).not.toContain('738214');
      expect((getByRole(view.body, 'button', { name: 'Scan recent verification messages' }) as HTMLButtonElement).disabled).toBe(false);
    } finally { await view.cleanup(); }
  });

  it('refuses mismatched scan results without exposing candidates', async () => {
    const service = client();
    service.scan = vi.fn(async () => result('other-profile', 'application'));
    const copy = vi.fn(async () => {});
    const view = await mount(<GmailVerificationPanel profileId="profile"
      applicationId="application" client={service} copyText={copy} />);
    try {
      await click(view.body, 'Scan recent verification messages');
      expect(getByRole(view.body, 'alert').textContent).toContain('could not complete');
      expect(queryByRole(view.body, 'list', { name: 'Verification candidates' })).toBeNull();
      expect(view.body.textContent).not.toContain('738214');
      expect(copy).not.toHaveBeenCalled();
    } finally { await view.cleanup(); }
  });

  it('does not publish old clipboard feedback into a new application', async () => {
    const pending = deferred<void>();
    const service = client();
    const view = await mount(<GmailVerificationPanel profileId="profile"
      applicationId="application" client={service} copyText={() => pending.promise} />);
    try {
      await click(view.body, 'Scan recent verification messages');
      await click(view.body, 'Copy link 1');
      await view.render(<GmailVerificationPanel profileId="profile"
        applicationId="next-application" client={service} />);
      await act(async () => { pending.resolve(); });
      expect(view.body.textContent).not.toContain('Link copied');
      expect(queryByRole(view.body, 'list', { name: 'Verification candidates' })).toBeNull();
    } finally { await view.cleanup(); }
  });

  it('copies the exact synthetic link only after an explicit click without changing the application', async () => {
    const service = client();
    const copy = vi.fn(async () => {});
    const view = await mount(<GmailVerificationPanel profileId="profile"
      applicationId="application" client={service} copyText={copy} />);
    try {
      expect(copy).not.toHaveBeenCalled();
      await click(view.body, 'Scan recent verification messages');
      expect(copy).not.toHaveBeenCalled();
      await click(view.body, 'Copy link 1');
      expect(copy).toHaveBeenCalledExactlyOnceWith(candidate.link);
      expect(service.scan).toHaveBeenCalledExactlyOnceWith('profile', 'application');
    } finally { await view.cleanup(); }
  });

  it('clears candidates after disconnect and reports unconfirmed provider revocation', async () => {
    const service = client();
    const view = await mount(<GmailVerificationPanel profileId="profile"
      applicationId="application" client={service} />);
    try {
      await click(view.body, 'Scan recent verification messages');
      await click(view.body, 'Disconnect Gmail');
      expect(service.disconnect).toHaveBeenCalledExactlyOnceWith('profile');
      expect(view.body.textContent).toContain('Local connection removed. Provider revocation was not confirmed.');
      expect(queryByRole(view.body, 'list', { name: 'Verification candidates' })).toBeNull();
      expect((getByRole(view.body, 'button', { name: 'Scan recent verification messages' }) as HTMLButtonElement).disabled).toBe(true);
    } finally { await view.cleanup(); }
  });

  it('offers a retry after a connection read error and keeps scans disabled until qualified', async () => {
    const service = client();
    service.load = vi.fn<(_: string) => Promise<GmailConnection>>()
      .mockRejectedValueOnce(new Error('synthetic private provider detail'))
      .mockResolvedValue({ profile_id: 'profile', configured: true, client_configured: true });
    const view = await mount(<GmailVerificationPanel profileId="profile"
      applicationId="application" client={service} />);
    try {
      expect((getByRole(view.body, 'button', { name: 'Scan recent verification messages' }) as HTMLButtonElement).disabled).toBe(true);
      expect(view.body.textContent).not.toContain('synthetic private provider detail');
      await click(view.body, 'Refresh Gmail connection status');
      expect((getByRole(view.body, 'button', { name: 'Scan recent verification messages' }) as HTMLButtonElement).disabled).toBe(false);
      expect(service.scan).not.toHaveBeenCalled();
    } finally { await view.cleanup(); }
  });
});
