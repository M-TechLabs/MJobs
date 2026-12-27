// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';

vi.mock('./api', () => ({api: vi.fn()}));
import {api} from './api';
import {CompanySourceVerify} from './company-source-verify';

const apiMock = vi.mocked(api);
const version = 'a'.repeat(64);
const source = {id:'source-1', profile_id:'profile-1', company_name:'Example',
  career_url:'https://jobs.example.test/careers?access_token=synthetic-private-value', source_version:version,
  profile_company_associated:true, enabled:true, monitoring_supported:true, monitoring:{enabled:true, revision:4}};
let container: HTMLDivElement;
let root: Root;

function render(selectedProfileId: string | null = 'profile-1', busy = false, row = source) {
  act(() => root.render(<CompanySourceVerify source={row} selectedProfileId={selectedProfileId} busy={busy}/>));
}
function button(label: string) {
  const value = Array.from(container.querySelectorAll('button')).find(item => item.textContent === label);
  if (!value) throw new Error(`Missing button ${label}`);
  return value;
}
function queue(requestId: string, profileId = 'profile-1') {
  return {profile_id:profileId, source_id:source.id, request_id:requestId, operation_id:'operation-1', status:'QUEUED'};
}
function status(requestId: string, profileId = 'profile-1', operationStatus = 'QUEUED',
  verificationStatus: string | null = null, errorCategory: string | null = null) {
  return {profile_id:profileId, source_id:source.id, request_id:requestId, operation_id:'operation-1',
    operation_status:operationStatus, verification_status:verificationStatus, error_category:errorCategory};
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
  localStorage.clear(); apiMock.mockReset();
  vi.spyOn(crypto, 'randomUUID').mockReturnValue('a8098c1a-f86e-41da-bd1a-00112444be1e');
});
afterEach(() => {act(() => root.unmount()); container.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals();});

describe('Company source verification', () => {
  it('queues only after an explicit click and reads the exact scoped request', async () => {
    apiMock.mockImplementation(async (path, init) => {
      if (init?.method === 'POST') return queue(JSON.parse(String(init.body)).request_id) as never;
      return status(decodeURIComponent(String(path).split('/').pop()!)) as never;
    });
    render();
    expect(apiMock).not.toHaveBeenCalled();
    expect(container.textContent).toContain('https://jobs.example.test');
    expect(container.textContent).toContain('do not include your profile, résumé, or application answers.');
    expect(container.textContent).not.toContain('/careers');
    expect(container.textContent).not.toContain('access_token');
    expect(container.textContent).not.toContain('synthetic-private-value');
    expect(button('Verify').disabled).toBe(false);
    await act(async () => button('Verify').click());
    expect(apiMock).toHaveBeenCalledTimes(2);
    const [postPath, postInit] = apiMock.mock.calls[0];
    expect(postPath).toBe('/company-sources/source-1/verify');
    const body = JSON.parse(String(postInit?.body));
    expect(body).toMatchObject({profile_id:'profile-1', source_version:version, monitoring_revision:4});
    expect(typeof body.request_id).toBe('string');
    expect(apiMock.mock.calls[1][0]).toBe(`/profiles/profile-1/company-sources/source-1/verifications/${body.request_id}`);
    expect(container.textContent).toContain('Verification queued.');
  });

  it('reuses a stable request id after ambiguous dispatch and reads it after reload without reposting', async () => {
    apiMock.mockRejectedValueOnce(new Error('SYNTHETIC_PRIVATE_DETAIL'));
    apiMock.mockImplementationOnce(async (_path, init) => queue(JSON.parse(String(init?.body)).request_id) as never);
    apiMock.mockImplementationOnce(async path => status(decodeURIComponent(String(path).split('/').pop()!)) as never);
    render();
    await act(async () => button('Verify').click());
    const savedId = localStorage.getItem(`mjobs:company-source-verify:v1:profile-1:source-1:${version}:4`);
    expect(savedId).toBeTruthy();
    expect(container.textContent).not.toContain('SYNTHETIC_PRIVATE_DETAIL');
    await act(async () => button('Verify').click());
    expect(JSON.parse(String(apiMock.mock.calls[1][1]?.body)).request_id).toBe(savedId);
    act(() => root.unmount());
    root = createRoot(container);
    apiMock.mockReset(); apiMock.mockImplementation(async () => status(savedId!) as never);
    render();
    expect(apiMock).toHaveBeenCalledTimes(1);
    expect(apiMock.mock.calls[0][0]).toContain(`/verifications/${savedId}`);
    expect(apiMock.mock.calls[0][0]).not.toContain('/verify"');
  });

  it('rejects foreign readbacks and drops late results after profile scope changes', async () => {
    apiMock.mockImplementationOnce(async (_path, init) => queue(JSON.parse(String(init?.body)).request_id) as never);
    apiMock.mockImplementationOnce(async path => status(decodeURIComponent(String(path).split('/').pop()!), 'foreign-profile') as never);
    render();
    await act(async () => button('Verify').click());
    expect(container.textContent).toContain('Verification status could not be confirmed.');
    expect(container.textContent).not.toContain('foreign-profile');

    let resolveReadback!: (value: unknown) => void;
    apiMock.mockReset();
    apiMock.mockImplementationOnce(async (_path, init) => queue(JSON.parse(String(init?.body)).request_id) as never);
    apiMock.mockImplementationOnce(() => new Promise(resolve => {resolveReadback = resolve;}));
    render();
    let click!: () => void;
    await act(async () => {click = button('Verify').click.bind(button('Verify')); click(); await Promise.resolve();});
    render('profile-2');
    await act(async () => resolveReadback(status('late-id', 'profile-1', 'COMPLETED', 'ENDPOINT_AVAILABLE')));
    expect(container.textContent).not.toContain('endpoint is available');
  });

  it('gates mismatched or incomplete rows and uses fixed result copy', async () => {
    render('profile-2');
    expect(button('Verify — unavailable').disabled).toBe(true);
    expect(apiMock).not.toHaveBeenCalled();
    const requestId = crypto.randomUUID();
    apiMock.mockImplementationOnce(async () => status(requestId, 'profile-1', 'COMPLETED', 'ENDPOINT_AVAILABLE') as never);
    const key = `mjobs:company-source-verify:v1:profile-1:source-1:${version}:4`;
    localStorage.setItem(key, requestId);
    render();
    await act(async () => Promise.resolve());
    expect(container.textContent).toContain('The saved endpoint is available.');
    expect(container.textContent).not.toContain('employer identity');
    expect(container.textContent).not.toContain('source is verified');
  });

  it('accepts changed endpoints with current or legacy error categories and keeps generic copy', async () => {
    const key = `mjobs:company-source-verify:v1:profile-1:source-1:${version}:4`;
    const requestId = crypto.randomUUID();
    async function load(verificationStatus: string, errorCategory: string) {
      act(() => root.unmount());
      root = createRoot(container);
      apiMock.mockReset();
      apiMock.mockImplementationOnce(async () =>
        status(requestId, 'profile-1', 'COMPLETED', verificationStatus, errorCategory) as never);
      localStorage.setItem(key, requestId);
      render();
      await act(async () => Promise.resolve());
    }
    for (const errorCategory of ['MONITOR_FEED_CHANGED', 'SOURCE_CHANGED']) {
      await load('ENDPOINT_CHANGED', errorCategory);
      expect(container.textContent).toContain(
        'The saved endpoint has changed. Review the source before relying on it.');
      expect(container.textContent).toContain(
        'The result needs review before relying on this source.');
      expect(container.textContent).not.toContain('Verification status could not be confirmed.');
      expect(container.textContent).not.toContain(errorCategory);
    }
    await load('ENDPOINT_UNAVAILABLE', 'MONITOR_FEED_CHANGED');
    expect(container.textContent).toContain('Verification status could not be confirmed.');
    expect(container.textContent).not.toContain('The saved endpoint is currently unavailable.');
    expect(container.textContent).not.toContain('MONITOR_FEED_CHANGED');
  });

  it('does not display an invalid or non-HTTPS employer origin', () => {
    render('profile-1', false, {...source, career_url:'http://jobs.example.test/private'});
    expect(container.textContent).toContain('the saved destination, which is unavailable for display');
    expect(container.textContent).not.toContain('jobs.example.test');
    expect(button('Verify').disabled).toBe(false);
    expect(apiMock).not.toHaveBeenCalled();

    render('profile-1', false, {...source,
      career_url:'https://user:synthetic-credential@jobs.example.test/careers?token=synthetic-token'});
    expect(container.textContent).toContain('the saved destination, which is unavailable for display');
    expect(container.textContent).not.toContain('jobs.example.test');
    expect(container.textContent).not.toContain('synthetic-credential');
    expect(container.textContent).not.toContain('synthetic-token');
    expect(apiMock).not.toHaveBeenCalled();
  });

  it('shows foreign unassociated rows as unavailable without making an API request', () => {
    render('profile-1', false, {...source, profile_company_associated:false});
    expect(button('Verify — unavailable').disabled).toBe(true);
    expect(apiMock).not.toHaveBeenCalled();
  });

  it('preserves significant profile boundary spaces in the readback route', async () => {
    const spaced = {...source, profile_id:'  profile-1  '};
    apiMock.mockImplementation(async (path, init) => init?.method === 'POST'
      ? queue(JSON.parse(String(init.body)).request_id, spaced.profile_id) as never
      : status(decodeURIComponent(String(path).split('/').pop()!), spaced.profile_id) as never);
    render(spaced.profile_id, false, spaced);
    await act(async () => button('Verify').click());
    expect(apiMock.mock.calls[1][0]).toContain('/profiles/%20%20profile-1%20%20/');
    expect(JSON.parse(String(apiMock.mock.calls[0][1]?.body)).profile_id).toBe('  profile-1  ');
  });

  it('refuses unrouteable profile segments before any write', () => {
    const unrouteable = {...source, profile_id:'../profile-1'};
    render(unrouteable.profile_id, false, unrouteable);
    expect(button('Verify — unavailable').disabled).toBe(true);
    expect(apiMock).not.toHaveBeenCalled();
  });

  it('rejects coerced enum values and changed operation identity without showing success', async () => {
    apiMock.mockImplementationOnce(async (_path, init) => queue(JSON.parse(String(init?.body)).request_id) as never);
    apiMock.mockImplementationOnce(async path => ({...status(decodeURIComponent(String(path).split('/').pop()!), 'profile-1', 'COMPLETED', 'ENDPOINT_AVAILABLE'),
      operation_status:{toString:()=>'COMPLETED'}, verification_status:{toString:()=>'ENDPOINT_AVAILABLE'}} as never));
    render();
    await act(async () => button('Verify').click());
    expect(container.textContent).toContain('Verification status could not be confirmed.');
    expect(container.textContent).not.toContain('The saved endpoint is available.');

    apiMock.mockReset();
    apiMock.mockImplementationOnce(async (_path, init) => queue(JSON.parse(String(init?.body)).request_id) as never);
    apiMock.mockImplementationOnce(async path => ({...status(decodeURIComponent(String(path).split('/').pop()!), 'profile-1', 'COMPLETED', 'ENDPOINT_AVAILABLE'),
      operation_id:'different-operation'} as never));
    render();
    await act(async () => button('Verify').click());
    expect(container.textContent).toContain('Verification status could not be confirmed.');
    expect(container.textContent).not.toContain('The saved endpoint is available.');
  });

  it('rejects malformed queue receipts and keeps only bland status copy', async () => {
    apiMock.mockResolvedValueOnce({profile_id:'profile-1', source_id:source.id, request_id:'different-id',
      operation_id:'operation-1', status:'QUEUED'} as never);
    render();
    await act(async () => button('Verify').click());
    expect(apiMock).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain('Verification could not be confirmed.');
    expect(container.textContent).not.toContain('different-id');
  });

  it('does not restore a non-generated request identifier from storage', () => {
    const key = `mjobs:company-source-verify:v1:profile-1:source-1:${version}:4`;
    localStorage.setItem(key, 'not-a-generated-uuid');
    render();
    expect(localStorage.getItem(key)).toBeNull();
    expect(apiMock).not.toHaveBeenCalled();
  });
});
