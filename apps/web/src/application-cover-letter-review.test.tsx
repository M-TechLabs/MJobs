// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {createHash, webcrypto} from 'node:crypto';
import {TextEncoder} from 'node:util';
import {setImmediate as yieldToNativeWork} from 'node:timers/promises';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {getByRole, getByLabelText, queryByRole, queryByText, waitFor} from '@testing-library/dom';
import {createApplicationCoverLetterClient, readReviewedCoverLetter} from './application-cover-letter-client';
import {ApplicationCoverLetterReview, type ApplicationCoverLetterReviewProps} from './application-cover-letter-review';

const target = {profileId: 'profile-a', applicationId: 'a'.repeat(64), jobId: 'job-a'};
const profileVersion = 'b'.repeat(64), fingerprint = 'c'.repeat(64), documentId = 'd'.repeat(64);
const sha = (text: string) => createHash('sha256').update(text, 'utf8').digest('hex');
const copy = <T,>(value: T): T => JSON.parse(JSON.stringify(value));
const originalText = 'Alex Example\n\nApplication for Systems Administrator at Synthetic Employer\n\nMaintained Linux infrastructure.';
const savedText = originalText.replaceAll('\n\n', '\n');
const profile = {id: target.profileId, version: profileVersion, facts: [
  {id: 'linux', text: 'Maintained Linux infrastructure.', source: 'Synthetic verified record',
    confidence: 95, verified: true, user_approved: true},
]};
const job = {id: target.jobId, title: 'Systems Administrator', company: 'Synthetic Employer',
  cover_letter_preview_fingerprint: fingerprint};
function preview() {
  return {profile_id: target.profileId, profile_version: profileVersion, job_id: target.jobId,
    job_fingerprint: fingerprint, preview_text: originalText, fact_ids: ['linux'],
    matched_terms: {linux: ['linux', 'infrastructure']}, responsibilities: ['Maintain Linux infrastructure'],
    skills: ['Linux'], skill_strengths: {Linux: 'REQUIRED'}, company_identity: 'SOURCE_LISTED',
    company_context: null, read_only: true, document_created: false};
}
type DocumentRow = {
  id: string; application_id: string; profile_id: string; job_id: string; profile_version: string;
  kind: string; version: number; files: Record<string, string>; sha256: Record<string, string>;
  preview_text: string|null; preview_error: string|null; avoid_list_error: string|null;
  missing_fact_ids: string[]; generation_context: Record<string, unknown>;
};
function harness(selectedTarget: typeof target = target, factId = 'linux') {
  const state = {
    application: {id: selectedTarget.applicationId, profile_id: selectedTarget.profileId, job_id: selectedTarget.jobId,
      document_version: 1, profile_version: profileVersion, state: 'PREPARED'},
    profile: {...copy(profile), id: selectedTarget.profileId, facts: profile.facts.map(fact => ({...fact, id: factId}))},
    job: {...copy(job), id: selectedTarget.jobId}, documents: [] as DocumentRow[],
    omittedDocuments: [] as Array<{kind: string; code: string; reason: string}>,
    loseApproval: false, losePrepare: false, badApprovalResponse: false, badDocumentReadback: false,
    rejectCompanyNameConfirmation: false, rejectPreviewUnverified: false,
  };
  const api = vi.fn(async (path: string, init: RequestInit): Promise<unknown> => {
    const method = init.method || 'GET';
    if (method === 'GET') {
      if (path.endsWith('/documents')) {
        const documents = copy(state.documents);
        if (state.badDocumentReadback && documents.length) documents[0].application_id = 'f'.repeat(64);
        return {documents, omitted_documents: copy(state.omittedDocuments)};
      }
      if (path === `/profiles/${encodeURIComponent(selectedTarget.profileId)}`) return copy(state.profile);
      if (path.startsWith('/jobs/')) return copy(state.job);
      if (path.endsWith(`/applications/${selectedTarget.applicationId}`)) return copy(state.application);
    }
    if (method === 'POST' && path.endsWith('/cover-letter-preview')) {
      if (state.rejectPreviewUnverified) {
        throw Object.assign(new Error('blocked'), {status: 422, code: 'COVER_LETTER_COMPANY_UNVERIFIED'});
      }
      return {...preview(),
        profile_id: selectedTarget.profileId, job_id: selectedTarget.jobId, fact_ids: [factId],
        matched_terms: {[factId]: ['linux', 'infrastructure']}};
    }
    if (method === 'POST' && path.endsWith('/company-name-confirmation')) {
      const body = JSON.parse(init.body as string);
      if (state.rejectCompanyNameConfirmation) {
        throw Object.assign(new Error('Company name confirmation required'),
          {status: 409, code: 'COMPANY_NAME_CONFIRMATION_REQUIRED'});
      }
      return {profile_id: selectedTarget.profileId, job_id: selectedTarget.jobId,
        company_id: 'company-a', company_name: state.job.company,
        confirmed_company_name: body.confirmed_company_name, verified: true};
    }
    if (method === 'POST' && path.endsWith('/cover-letter-reviews')) {
      const body = JSON.parse(init.body as string);
      const row: DocumentRow = {id: documentId, application_id: selectedTarget.applicationId, profile_id: selectedTarget.profileId,
        job_id: selectedTarget.jobId, profile_version: profileVersion, kind: 'cover-letter', version: 2,
        files: {docx: 'reviewed/letter.docx', pdf: 'reviewed/letter.pdf', txt: 'reviewed/letter.txt'},
        sha256: {docx: 'e'.repeat(64), pdf: 'f'.repeat(64), txt: sha(savedText + '\n')},
        preview_text: savedText, preview_error: null, avoid_list_error: null, missing_fact_ids: [],
        generation_context: {review_status: 'APPROVED', base_document_version: 1,
          profile_id: selectedTarget.profileId, profile_version: profileVersion, job_id: selectedTarget.jobId,
          job_fingerprint: fingerprint, reviewed_preview_sha256: body.preview_sha256,
          approval_request_id: body.request_id, style: body.style, length: body.length}};
      state.documents = [row];
      if (state.loseApproval) {state.loseApproval = false; throw new Error('Synthetic disconnected response');}
      return {application_id: selectedTarget.applicationId, document_id: state.badApprovalResponse ? '0'.repeat(64) : documentId,
        base_document_version: 1, version: 2, preview_sha256: body.preview_sha256, sha256: row.sha256, replayed: false};
    }
    if (method === 'POST' && path.endsWith('/reprepare')) {
      state.application = {...state.application, document_version: 2};
      if (state.losePrepare) {state.losePrepare = false; throw new Error('Synthetic disconnected response');}
      return copy(state.application);
    }
    throw new Error(`Unexpected test request: ${method} ${path}`);
  });
  const client = createApplicationCoverLetterClient(api, selectedTarget);
  const writes = (suffix: string) => api.mock.calls.filter(([path, init]) => init.method === 'POST' && path.endsWith(suffix));
  async function draft() {
    const context = await client.load();
    return {context, draft: await client.preview(context, 'professional', 'NORMAL')};
  }
  async function approved() {
    const selection = await draft();
    return {...selection, saved: await client.approve(selection.context, selection.draft, true)};
  }
  return {state, api, client, writes, draft, approved};
}

beforeEach(() => {
  vi.stubGlobal('crypto', webcrypto);
  vi.stubGlobal('TextEncoder', TextEncoder);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
});
afterEach(() => vi.unstubAllGlobals());

describe('existing-application reviewed cover-letter contract', () => {
  it('requires an existing canonical application target and exact owned readback', async () => {
    const h = harness();
    expect(h.api).not.toHaveBeenCalled();
    expect(() => createApplicationCoverLetterClient(h.api, {...target, applicationId: ''})).toThrow('existing application');
    expect(h.api).not.toHaveBeenCalled();
    h.state.application.profile_id = 'other-profile';
    await expect(h.client.load()).rejects.toMatchObject({code: 'INVALID_CONTEXT'});
    expect(h.writes('cover-letter-reviews')).toHaveLength(0);
  });

  it.each([
    ['profile.with.dots', 'job.with.dots', 'fact.with.dots'],
    ['profile:owned', 'job:owned', 'fact:skill'],
    ['profilé-数据', 'emploi-工作', 'fait-技能'],
  ])('preserves supported profile/job/fact identifiers: %s', async (profileId, jobId, factId) => {
    const selectedTarget = {...target, profileId, jobId}, h = harness(selectedTarget, factId);
    const {context, draft, saved} = await h.approved();
    expect(context.selection).toMatchObject({profileId, jobId});
    expect(context.facts.map(fact => fact.id)).toEqual([factId]);
    expect(draft.preview.fact_ids).toEqual([factId]);
    expect(saved.documentId).toBe(documentId);
    expect(h.api.mock.calls.some(([path]) => path === `/profiles/${encodeURIComponent(profileId)}`)).toBe(true);
    expect(h.api.mock.calls.some(([path]) => path === `/jobs/${encodeURIComponent(jobId)}?profile_id=${encodeURIComponent(profileId)}`)).toBe(true);
    expect(h.writes('cover-letter-reviews')[0][0]).toBe(`/profiles/${encodeURIComponent(profileId)}/applications/${target.applicationId}/cover-letter-reviews`);
  });

  it.each(['with/slash', 'with\\backslash', 'with?query', 'with#fragment', 'with\u0000control', ' leading', 'trailing '])(
    'rejects the existing preview contract unsafe identifier %j', async unsafe => {
      const api = vi.fn();
      expect(() => createApplicationCoverLetterClient(api, {...target, profileId: unsafe})).toThrow('existing application');
      expect(() => createApplicationCoverLetterClient(api, {...target, jobId: unsafe})).toThrow('existing application');
      expect(api).not.toHaveBeenCalled();
      const h = harness(target, unsafe);
      await expect(h.draft()).rejects.toBeInstanceOf(Error);
      expect(h.writes('cover-letter-reviews')).toHaveLength(0);
    },
  );

  it('binds explicit review to the exact preview and verifies future revision without promoting', async () => {
    const h = harness(), {context, draft} = await h.draft();
    await expect(h.client.approve(context, draft, false)).rejects.toMatchObject({code: 'INVALID_CONTEXT'});
    expect(h.writes('cover-letter-reviews')).toHaveLength(0);
    const saved = await h.client.approve(context, draft, true);
    expect(JSON.parse(h.writes('cover-letter-reviews')[0][1].body as string)).toEqual({
      expected_profile_version: profileVersion, expected_job_fingerprint: fingerprint,
      expected_base_document_version: 1, style: 'professional', length: 'normal',
      preview_sha256: sha(originalText), request_id: draft.requestId,
    });
    expect(saved).toMatchObject({documentId, baseVersion: 1, version: 2, previewSha256: sha(originalText), text: savedText});
    expect(h.state.application.document_version).toBe(1);
    expect(h.writes('reprepare')).toHaveLength(0);
    expect(h.api.mock.calls.some(([path]) => path === '/applications')).toBe(false);
  });

  it('keeps the same scoped request identity and reconciles an existing exact approval before retry', async () => {
    const h = harness(), first = await h.draft(), second = await h.draft();
    expect(first.draft.requestId).toBe(second.draft.requestId);
    await h.client.approve(first.context, first.draft, true);
    const repeated = await h.client.approve(first.context, first.draft, true);
    expect(repeated.documentId).toBe(documentId);
    expect(h.writes('cover-letter-reviews')).toHaveLength(1);
  });

  it.each(['profile', 'job', 'version', 'state'] as const)('refuses %s drift before approval dispatch', async changed => {
    const h = harness(), {context, draft} = await h.draft();
    if (changed === 'profile') h.state.profile.version = '1'.repeat(64);
    if (changed === 'job') h.state.job.cover_letter_preview_fingerprint = '2'.repeat(64);
    if (changed === 'version') h.state.application.document_version = 2;
    if (changed === 'state') h.state.application.state = 'REVIEW_REQUIRED';
    await expect(h.client.approve(context, draft, true)).rejects.toMatchObject({code: 'STALE_CONTEXT'});
    expect(h.writes('cover-letter-reviews')).toHaveLength(0);
  });

  it.each([
    ['application', (row: DocumentRow) => {row.application_id = '0'.repeat(64);}],
    ['profile', (row: DocumentRow) => {row.profile_id = 'other';}],
    ['job', (row: DocumentRow) => {row.job_id = 'other';}],
    ['profile version', (row: DocumentRow) => {row.profile_version = '0'.repeat(64);}],
    ['base version', (row: DocumentRow) => {row.generation_context.base_document_version = 9;}],
    ['job fingerprint', (row: DocumentRow) => {row.generation_context.job_fingerprint = '0'.repeat(64);}],
    ['review', (row: DocumentRow) => {row.generation_context.review_status = 'PENDING';}],
    ['missing artifact', (row: DocumentRow) => {delete row.sha256.pdf;}],
    ['invalid preview', (row: DocumentRow) => {row.preview_error = 'Synthetic validation failure';}],
    ['avoid list', (row: DocumentRow) => {row.avoid_list_error = 'Synthetic avoided content';}],
    ['missing facts', (row: DocumentRow) => {row.missing_fact_ids = ['linux'];}],
    ['changed bytes', (row: DocumentRow) => {row.preview_text += ' Changed after approval.';}],
  ] as const)('withholds %s mismatch in independently loaded document history', async (_label, change) => {
    const h = harness(), {context} = await h.approved();
    change(h.state.documents[0]);
    const fresh = await h.client.load();
    await expect(readReviewedCoverLetter(context, fresh.documents)).rejects.toBeInstanceOf(Error);
    expect(h.writes('reprepare')).toHaveLength(0);
  });

  it('withholds ambiguous duplicate future revisions and a conflicting approval response', async () => {
    const h = harness(), {context} = await h.approved();
    h.state.documents.push(copy(h.state.documents[0]));
    await expect(readReviewedCoverLetter(context, h.state.documents)).rejects.toThrow('ambiguous');
    const other = harness(), draft = await other.draft();
    other.state.badApprovalResponse = true;
    await expect(other.client.approve(draft.context, draft.draft, true)).rejects.toMatchObject({code: 'UNCERTAIN'});
    expect(other.writes('reprepare')).toHaveLength(0);
  });

  it('promotes only after a separate action with exact document and preview checksum, then reads back both', async () => {
    const h = harness(), {context, saved} = await h.approved();
    await expect(h.client.prepare(context, saved, false)).rejects.toMatchObject({code: 'INVALID_CONTEXT'});
    expect(h.writes('reprepare')).toHaveLength(0);
    const result = await h.client.prepare(context, saved, true);
    expect(JSON.parse(h.writes('reprepare')[0][1].body as string)).toEqual({
      expected_document_version: 1, expected_application_profile_version: profileVersion,
      expected_profile_version: profileVersion, expected_state: 'PREPARED',
      reviewed_cover_letter_document_id: documentId, reviewed_cover_letter_sha256: sha(originalText),
    });
    expect(result.status).toBe('PREPARED');
    expect(result.saved).toEqual(saved);
    expect(await h.client.prepare(context, saved, true)).toEqual(result);
    expect(h.writes('reprepare')).toHaveLength(1);
  });

  it('checks actual outcomes after disconnected approval and promotion without automatically repeating writes', async () => {
    const h = harness(), {context, draft} = await h.draft();
    h.state.loseApproval = true;
    await expect(h.client.approve(context, draft, true)).rejects.toMatchObject({code: 'UNCERTAIN'});
    const fresh = await h.client.load(), saved = await readReviewedCoverLetter(fresh);
    expect(saved?.documentId).toBe(documentId);
    expect(h.writes('cover-letter-reviews')).toHaveLength(1);
    h.state.losePrepare = true;
    await expect(h.client.prepare(context, saved!, true)).rejects.toMatchObject({code: 'UNCERTAIN'});
    expect((await h.client.check(context, saved!)).status).toBe('PREPARED');
    expect(h.writes('reprepare')).toHaveLength(1);
  });

  it('holds a previously approved future revision when its current source becomes stale', async () => {
    const h = harness(), {context, saved} = await h.approved();
    h.state.profile.version = '1'.repeat(64);
    await expect(h.client.prepare(context, saved, true)).rejects.toMatchObject({code: 'STALE_CONTEXT'});
    await expect(readReviewedCoverLetter(await h.client.load())).rejects.toThrow('history is held');
    expect(h.writes('reprepare')).toHaveLength(0);
    expect(h.state.documents).toHaveLength(1);
  });

  it('stops approval dispatch if the selected application changes during readback', async () => {
    const h = harness(), {context, draft} = await h.draft();
    let current = true;
    const api = vi.fn(async (path: string, init: RequestInit) => {
      const value = await h.api(path, init);
      if (path.endsWith('/documents')) current = false;
      return value;
    });
    const client = createApplicationCoverLetterClient(api, target, () => current);
    await expect(client.approve(context, draft, true)).rejects.toMatchObject({code: 'CANCELLED'});
    expect(h.writes('cover-letter-reviews')).toHaveLength(0);
  });
});

describe('mounted existing-application cover-letter controls', () => {
  let container: HTMLDivElement, root: Root;
  beforeEach(() => {container = document.createElement('div'); document.body.append(container); root = createRoot(container);});
  afterEach(async () => {await act(async () => root.unmount()); container.remove();});
  async function render(props: ApplicationCoverLetterReviewProps) {
    await act(async () => {root.render(<ApplicationCoverLetterReview {...props}/>);});
  }
  async function click(name: string) {
    await act(async () => {(getByRole(container, 'button', {name}) as HTMLButtonElement).click();});
    // The event starts a void async handler; native WebCrypto can finish after
    // act returns. Wait for the visible operation to settle before the next action.
    await waitFor(async () => {
      await act(async () => {await yieldToNativeWork();});
      expect(queryByText(container, 'Checking the selected application and its cover letter…', {exact: true})).toBeNull();
    }, {timeout: 1000});
  }
  async function tickReview() {
    await act(async () => {(getByLabelText(container, 'I reviewed this exact cover letter and its sources', {exact: true}) as HTMLInputElement).click();});
  }
  async function openPreview(h: ReturnType<typeof harness>) {
    await render({...target, api: h.api});
    await click('Load cover letter review');
    await click('Preview letter for this application');
  }

  it('makes no request on mount and requires independent explicit review and prepare actions', async () => {
    const h = harness(), changed = vi.fn();
    await render({...target, api: h.api, onDocumentChange: changed});
    expect(h.api).not.toHaveBeenCalled();
    await click('Load cover letter review');
    await click('Preview letter for this application');
    const approve = getByRole(container, 'button', {name: 'Approve this letter for a future revision'}) as HTMLButtonElement;
    expect(approve.disabled).toBe(true);
    await tickReview();
    expect(approve.disabled).toBe(false);
    await click('Approve this letter for a future revision');
    expect(changed).toHaveBeenCalledWith('APPROVED', target.applicationId, 2, 0);
    expect(h.writes('reprepare')).toHaveLength(0);
    await click('Prepare application with this approved letter');
    expect(changed).toHaveBeenCalledWith('PREPARED', target.applicationId, 2, 0);
    expect(container.textContent).toContain('This exact approved letter is now in the current prepared revision.');
  });

  it('clears consent and the draft when options or the selected application change', async () => {
    const h = harness();
    await openPreview(h); await tickReview();
    await act(async () => {
      const select = getByLabelText(container, 'Application cover letter style') as HTMLSelectElement;
      select.value = 'technical'; select.dispatchEvent(new Event('change', {bubbles: true}));
    });
    expect(queryByRole(container, 'button', {name: 'Approve this letter for a future revision'})).toBeNull();
    await click('Preview letter for this application');
    expect((getByLabelText(container, 'I reviewed this exact cover letter and its sources') as HTMLInputElement).checked).toBe(false);
    await render({...target, applicationId: 'f'.repeat(64), api: h.api});
    expect(queryByRole(container, 'region', {name: 'Cover letter preview and evidence review'})).toBeNull();
    expect(h.writes('cover-letter-reviews')).toHaveLength(0);
  });

  it('recovers a disconnected approval through saved status and never auto-prepares it', async () => {
    const h = harness();
    await openPreview(h); await tickReview(); h.state.loseApproval = true;
    await click('Approve this letter for a future revision');
    expect(getByRole(container, 'alert').textContent).toContain('uncertain');
    expect(queryByRole(container, 'button', {name: 'Prepare application with this approved letter'})).toBeNull();
    await click('Check saved cover letter status');
    expect(getByRole(container, 'region', {name: 'Approved cover letter revision'})).toBeTruthy();
    expect(h.writes('cover-letter-reviews')).toHaveLength(1);
    expect(h.writes('reprepare')).toHaveLength(0);
  });

  it('observes the live root readback identity before the disabled prop catches up', async () => {
    const h = harness();
    await render({...target, api: h.api, isCurrentSelection: () => false});
    expect((getByRole(container, 'button', {name: 'Load cover letter review'}) as HTMLButtonElement).disabled).toBe(true);
    await click('Load cover letter review');
    expect(h.api).not.toHaveBeenCalled();
  });

  it('does not refresh an old application after a newer root selection starts during approval', async () => {
    const h = harness(), changed = vi.fn();
    let rootSequence = 1;
    const api = vi.fn(async (path: string, init: RequestInit): Promise<unknown> => {
      const response = await h.api(path, init);
      if (path.endsWith('/cover-letter-reviews')) rootSequence = 2;
      return response;
    });
    await render({...target, api, isCurrentSelection: () => true, selectionVersion: () => rootSequence, onDocumentChange: changed});
    await click('Load cover letter review');
    await click('Preview letter for this application');
    await tickReview();
    await click('Approve this letter for a future revision');
    expect(h.writes('cover-letter-reviews')).toHaveLength(1);
    expect(changed).not.toHaveBeenCalled();
    expect(queryByRole(container, 'region', {name: 'Approved cover letter revision'})).toBeNull();
    expect(h.writes('reprepare')).toHaveLength(0);
  });

  it('captures the live selection version after normal navigation advances beyond saved readback', async () => {
    const h = harness(), changed = vi.fn();
    // Root showApp(navigate=true) completes by advancing appSequence in setTab.
    // A successful readback token can remain 40 while the live navigation token is 41.
    await render({...target, api: h.api, isCurrentSelection: () => true,
      selectionVersion: () => 41, onDocumentChange: changed});
    await click('Load cover letter review');
    await click('Preview letter for this application');
    await tickReview();
    await click('Approve this letter for a future revision');
    expect(changed).toHaveBeenCalledWith('APPROVED', target.applicationId, 2, 41);
    expect(h.writes('reprepare')).toHaveLength(0);
  });

  it('blocks all actions while the root application readback is disabled', async () => {
    const h = harness();
    await render({...target, api: h.api, disabled: true});
    expect((getByRole(container, 'button', {name: 'Load cover letter review'}) as HTMLButtonElement).disabled).toBe(true);
    await click('Load cover letter review');
    expect(h.api).not.toHaveBeenCalled();
  });
});

const unverifiedReason = "Cover letters are blocked until this company's identity is verified from a verified company domain and career source; the posting's company name alone is not enough";
describe('mounted cover-letter omission reason after a prepared package', () => {
  let container: HTMLDivElement, root: Root;
  beforeEach(() => {container = document.createElement('div'); document.body.append(container); root = createRoot(container);});
  afterEach(async () => {await act(async () => root.unmount()); container.remove();});
  async function render(props: ApplicationCoverLetterReviewProps) {
    await act(async () => {root.render(<ApplicationCoverLetterReview {...props}/>);});
  }
  async function click(name: string) {
    await act(async () => {(getByRole(container, 'button', {name}) as HTMLButtonElement).click();});
    await waitFor(async () => {
      await act(async () => {await yieldToNativeWork();});
      expect(queryByText(container, 'Checking the selected application and its cover letter…', {exact: true})).toBeNull();
    }, {timeout: 1000});
  }

  it('shows the company-verification reason for an unverified company and offers no letter preview, including after reload', async () => {
    const h = harness();
    h.state.omittedDocuments = [{kind: 'cover-letter', code: 'COVER_LETTER_COMPANY_UNVERIFIED', reason: unverifiedReason}];
    await render({...target, api: h.api});
    await click('Load cover letter review');
    const alert = container.querySelector('[data-testid="cover-letter-omitted"]');
    expect(alert?.textContent).toContain(unverifiedReason);
    expect(queryByRole(container, 'button', {name: 'Preview letter for this application'})).toBeNull();

    // Reload from saved status: the reason comes from the persisted documents read again.
    await click('Check saved cover letter status');
    expect(container.querySelector('[data-testid="cover-letter-omitted"]')?.textContent).toContain(unverifiedReason);
    expect(queryByRole(container, 'button', {name: 'Preview letter for this application'})).toBeNull();

    // A fresh mount of the same saved application shows the same reason.
    await act(async () => root.unmount());
    root = createRoot(container);
    await render({...target, api: h.api});
    await click('Load cover letter review');
    expect(container.querySelector('[data-testid="cover-letter-omitted"]')?.textContent).toContain(unverifiedReason);
  });

  it('offers the letter preview and shows no omission for a verified company', async () => {
    const h = harness();
    h.state.omittedDocuments = [];
    await render({...target, api: h.api});
    await click('Load cover letter review');
    expect(container.querySelector('[data-testid="cover-letter-omitted"]')).toBeNull();
    expect(queryByText(container, unverifiedReason)).toBeNull();
    expect(getByRole(container, 'button', {name: 'Preview letter for this application'})).toBeTruthy();
  });

  it('asks for the exact current company name and unlocks letter review after confirmation', async () => {
    const h = harness();
    h.state.omittedDocuments = [{kind: 'cover-letter', code: 'COVER_LETTER_COMPANY_UNVERIFIED', reason: unverifiedReason}];
    await render({...target, api: h.api});
    await click('Load cover letter review');
    expect(container.textContent).toContain('Confirm the current company name');
    const confirmButton = getByRole(container, 'button', {name: 'Confirm company name'}) as HTMLButtonElement;
    expect(confirmButton.disabled).toBe(true);
    await act(async () => {
      (getByLabelText(container, `I confirm the current company name is ${job.company}`, {exact: true}) as HTMLInputElement).click();
    });
    expect(confirmButton.disabled).toBe(false);
    await click('Confirm company name');
    const confirmation = h.writes('/company-name-confirmation');
    expect(confirmation).toHaveLength(1);
    expect(confirmation[0][0]).toBe(`/profiles/${encodeURIComponent(target.profileId)}/jobs/${encodeURIComponent(target.jobId)}/company-name-confirmation`);
    expect(JSON.parse(confirmation[0][1].body as string)).toEqual({confirmed_company_name: job.company});
    expect(container.textContent).toContain('Company name confirmed.');
    expect(getByRole(container, 'button', {name: 'Preview letter for this application'})).toBeTruthy();
  });

  it('keeps the prompt retryable after a failed confirmation and reopens it after a blocked preview', async () => {
    const h = harness();
    h.state.omittedDocuments = [{kind: 'cover-letter', code: 'COVER_LETTER_COMPANY_UNVERIFIED', reason: unverifiedReason}];
    h.state.rejectCompanyNameConfirmation = true;
    await render({...target, api: h.api});
    await click('Load cover letter review');
    await act(async () => {
      (getByLabelText(container, `I confirm the current company name is ${job.company}`, {exact: true}) as HTMLInputElement).click();
    });
    await click('Confirm company name');
    await waitFor(() => expect(
      container.querySelector('.company-name-confirmation [role="alert"]')?.textContent,
    ).toContain('Confirm the exact current company name shown'));
    expect(container.textContent).toContain('Confirm the current company name');
    const retry = getByRole(container, 'button', {name: 'Confirm company name'}) as HTMLButtonElement;
    expect(retry.disabled).toBe(false);
    expect((getByLabelText(container, `I confirm the current company name is ${job.company}`,
      {exact: true}) as HTMLInputElement).checked).toBe(true);

    h.state.rejectCompanyNameConfirmation = false;
    await click('Confirm company name');
    await waitFor(() => expect(getByRole(container, 'button', {name: 'Preview letter for this application'})).toBeTruthy());
    h.state.rejectPreviewUnverified = true;
    await click('Preview letter for this application');
    await waitFor(() => expect(container.textContent).toContain('Cover letters are blocked'));
    expect(container.textContent).toContain('Confirm the current company name');
    expect(getByRole(container, 'button', {name: 'Confirm company name'})).toBeTruthy();
  });
});
