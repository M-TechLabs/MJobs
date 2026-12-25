// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {renderToStaticMarkup} from 'react-dom/server';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {getByRole, getByText, waitFor} from '@testing-library/dom';
import {CompanyNameConfirmationPrompt} from './company-name-confirmation-prompt';

const company = 'Example Systems Inc.';

describe('company name confirmation prompt', () => {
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

  it('requires an explicit checkbox before confirming the exact displayed company name', () => {
    const html = renderToStaticMarkup(<CompanyNameConfirmationPrompt
      profileId="profile-a" jobId="job-a" company={company} api={vi.fn()} />);
    expect(html).toContain('Confirm the current company name');
    expect(html).toContain('Confirm only if the current company name is');
    expect(html).toContain(company);
    expect(html).toContain(`I confirm the current company name is ${company}`);
    expect(html).toContain('Confirm company name');
    expect(html).toContain('does not verify website ownership');
    expect(html).not.toContain('type="checkbox" checked');
  });

  it('posts the exact current name and reports confirmation after server readback', async () => {
    const api = vi.fn(async (path: string, init: RequestInit) => {
      const body = JSON.parse(init.body as string);
      return {
        profile_id: 'profile-a', job_id: 'job-a', company_id: 'company-a',
        company_name: company, confirmed_company_name: body.confirmed_company_name, verified: true,
      };
    });
    const confirmed = vi.fn();
    await act(async () => {
      root.render(<CompanyNameConfirmationPrompt profileId="profile-a" jobId="job-a"
        company={company} api={api} onConfirmed={confirmed} />);
    });
    const checkbox = getByRole(container, 'checkbox') as HTMLInputElement;
    const button = getByRole(container, 'button', {name: 'Confirm company name'}) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    await act(async () => {checkbox.click();});
    expect(button.disabled).toBe(false);
    await act(async () => {button.click();});
    await waitFor(() => expect(api).toHaveBeenCalledTimes(1));
    expect(api).toHaveBeenCalledWith('/profiles/profile-a/jobs/job-a/company-name-confirmation', {
      method: 'POST',
      headers: {accept: 'application/json', 'Content-Type': 'application/json'},
      body: JSON.stringify({confirmed_company_name: company}),
    });
    expect(confirmed).toHaveBeenCalledTimes(1);
    expect(getByText(container, `Company name confirmed for ${company}.`)).toBeTruthy();
  });

  it('stays visible and retryable after a failed confirmation', async () => {
    let fail = true;
    const api = vi.fn(async (_path: string, init: RequestInit) => {
      if (fail) {
        throw Object.assign(new Error('rejected'), {
          status: 409, code: 'COMPANY_NAME_CONFIRMATION_REQUIRED',
        });
      }
      const body = JSON.parse(init.body as string);
      return {
        profile_id: 'profile-a', job_id: 'job-a', company_id: 'company-a',
        company_name: company, confirmed_company_name: body.confirmed_company_name, verified: true,
      };
    });
    const confirmed = vi.fn();
    await act(async () => {
      root.render(<CompanyNameConfirmationPrompt profileId="profile-a" jobId="job-a"
        company={company} api={api} onConfirmed={confirmed} />);
    });
    const checkbox = getByRole(container, 'checkbox') as HTMLInputElement;
    await act(async () => {checkbox.click();});
    const retry = getByRole(container, 'button', {name: 'Confirm company name'}) as HTMLButtonElement;
    await act(async () => {
      retry.click();
    });
    await waitFor(() => expect(getByRole(container, 'alert').textContent)
      .toContain('Confirm the exact current company name shown'));
    expect(confirmed).not.toHaveBeenCalled();
    expect(container.textContent).not.toContain('Company name confirmed for');
    expect(container.textContent).toContain('Confirm the current company name');
    expect(checkbox.checked).toBe(true);
    expect(retry.disabled).toBe(false);
    fail = false;
    await act(async () => {retry.click();});
    await waitFor(() => expect(confirmed).toHaveBeenCalledTimes(1));
    expect(getByText(container, `Company name confirmed for ${company}.`)).toBeTruthy();
  });

  it('explains punctuation-only names that cannot be confirmed', async () => {
    const api = vi.fn(async () => {
      throw Object.assign(new Error('rejected'), {
        status: 422, code: 'COMPANY_NAME_CONFIRMATION_NAME_INVALID',
      });
    });
    await act(async () => {
      root.render(<CompanyNameConfirmationPrompt profileId="profile-a" jobId="job-a"
        company="---" api={api} />);
    });
    await act(async () => {(getByRole(container, 'checkbox') as HTMLInputElement).click();});
    await act(async () => {
      (getByRole(container, 'button', {name: 'Confirm company name'}) as HTMLButtonElement).click();
    });
    await waitFor(() => expect(getByRole(container, 'alert').textContent)
      .toContain('no letters or digits'));
    expect(container.textContent).toContain('Confirm the current company name');
  });
});
