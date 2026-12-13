// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';

vi.mock('./api', () => ({api: vi.fn()}));
import {api} from './api';
import {CompanySourceVerify} from './company-source-verify';

const apiMock = vi.mocked(api);
const version = 'a'.repeat(64);
const source = {id:'source-1', profile_id:'profile-1', company_name:'Example', source_version:version,
  monitoring_supported:true, monitoring:{enabled:true, revision:4}};
let container: HTMLDivElement;
let root: Root;

function render(selectedProfileId: string | null = 'profile-1', busy = false) {
  act(() => root.render(<CompanySourceVerify source={source} selectedProfileId={selectedProfileId} busy={busy}/>));
}
function button(label: string) {
  const value = Array.from(container.querySelectorAll('button')).find(item => item.textContent === label);
  if (!value) throw new Error(`Missing button ${label}`);
  return value;
}
function queue(requestId: string, profileId = 'profile-1') {
  return {profile_id:profileId, source_id:source.id, request_id:requestId, operation_id:'operation-1', status:'QUEUED'};
}
function status(requestId: string, profileId = 'profile-1', operationStatus = 'QUEUED', verificationStatus: string | null = null) {
  return {profile_id:profileId, source_id:source.id, request_id:requestId, operation_id:'operation-1',
    operation_status:operationStatus, verification_status:verificationStatus, error_category:null};
}

beforeEach(() => {
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
  localStorage.clear(); apiMock.mockReset();
});
afterEach(() => {act(() => root.unmount()); container.remove();});

describe('Company source verification', () => {
  it('queues only after an explicit click and reads the exact scoped request', async () => {
    apiMock.mockImplementation(async (path, init) => {
      if (init?.method === 'POST') return queue(JSON.parse(String(init.body)).request_id) as never;
      return status(decodeURIComponent(String(path).split('/').pop()!)) as never;
    });
    render();
    expect(apiMock).not.toHaveBeenCalled();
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
    expect(button('Verify').disabled).toBe(true);
    expect(apiMock).not.toHaveBeenCalled();
    apiMock.mockImplementationOnce(async () => status('stored-id', 'profile-1', 'COMPLETED', 'ENDPOINT_AVAILABLE') as never);
    const key = `mjobs:company-source-verify:v1:profile-1:source-1:${version}:4`;
    localStorage.setItem(key, 'stored-id');
    render();
    await act(async () => Promise.resolve());
    expect(container.textContent).toContain('The saved endpoint is available.');
    expect(container.textContent).not.toContain('employer identity');
    expect(container.textContent).not.toContain('source is verified');
  });
});
