// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {getByLabelText, getByRole, queryByRole, waitFor} from '@testing-library/dom';
import {CoverLetterReviewPreview} from './cover-letter-review-preview';

const selection = {
  profileId: 'profile-exact', profileVersion: 'a'.repeat(64),
  jobId: 'job-exact', jobFingerprint: 'c'.repeat(64),
  jobTitle: 'Platform Administrator', company: 'Northwind Systems',
};
const facts = [{
  id: 'approved-linux', text: 'Maintained Linux infrastructure.', source: 'Verified record',
  verified: true, user_approved: true,
}];

describe('job cover-letter review company-name confirmation', () => {
  let container: HTMLDivElement, root: Root;
  beforeEach(() => {
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  it('prompts for the exact company name, survives a failed confirmation, and retries', async () => {
    let confirmationAttempts = 0;
    const api = vi.fn(async (path: string, init: RequestInit) => {
      if (init.method === 'POST' && path.endsWith('/cover-letter-preview')) {
        throw Object.assign(new Error('blocked'), {status: 422, code: 'COVER_LETTER_COMPANY_UNVERIFIED'});
      }
      if (init.method === 'POST' && path.endsWith('/company-name-confirmation')) {
        confirmationAttempts += 1;
        if (confirmationAttempts === 1) {
          throw Object.assign(new Error('rejected'), {
            status: 409, code: 'COMPANY_NAME_CONFIRMATION_REQUIRED',
          });
        }
        const body = JSON.parse(init.body as string);
        return {
          profile_id: selection.profileId, job_id: selection.jobId, company_id: 'company-exact',
          company_name: selection.company, confirmed_company_name: body.confirmed_company_name,
          verified: true,
        };
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await act(async () => {
      root.render(<CoverLetterReviewPreview {...selection} approvedFacts={facts} api={api}/>);
    });
    await act(async () => {
      (getByRole(container, 'button', {name: 'Preview cover letter'}) as HTMLButtonElement).click();
    });
    await waitFor(() => expect(getByRole(container, 'alert').textContent)
      .toContain('Cover letters are blocked'));
    expect(container.textContent).toContain('Confirm the current company name');
    const confirm = getByRole(container, 'button', {name: 'Confirm company name'}) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    await act(async () => {
      (getByLabelText(container, 'I confirm the current company name is Northwind Systems',
        {exact: true}) as HTMLInputElement).click();
    });
    expect(confirm.disabled).toBe(false);
    await act(async () => {confirm.click();});
    await waitFor(() => expect(
      container.querySelector('.company-name-confirmation [role="alert"]')?.textContent,
    ).toContain('Confirm the exact current company name shown'));
    expect(container.textContent).toContain('Confirm the current company name');
    const retry = getByRole(container, 'button', {name: 'Confirm company name'}) as HTMLButtonElement;
    expect(retry.disabled).toBe(false);
    expect((getByLabelText(container, 'I confirm the current company name is Northwind Systems',
      {exact: true}) as HTMLInputElement).checked).toBe(true);
    await act(async () => {retry.click();});
    await waitFor(() => expect(api).toHaveBeenLastCalledWith(
      '/profiles/profile-exact/jobs/job-exact/company-name-confirmation',
      {
        method: 'POST',
        headers: {accept: 'application/json', 'Content-Type': 'application/json'},
        body: JSON.stringify({confirmed_company_name: 'Northwind Systems'}),
      },
    ));
    await waitFor(() => expect(queryByRole(container, 'group', {name: 'Confirm current company name'})).toBeNull());
    expect(container.textContent).toContain('Company name confirmed. Preview the cover letter again.');
  });
});
