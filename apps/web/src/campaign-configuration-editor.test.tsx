// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, getByText, queryByRole } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  CampaignConfigurationEditor,
  DEFAULT_CAMPAIGN_CONFIGURATION,
  campaignConfigurationDraft,
  type CampaignConfigurationDraft,
} from './campaign-configuration-editor';

const draft = (): CampaignConfigurationDraft => ({
  document_policy: { ...DEFAULT_CAMPAIGN_CONFIGURATION.document_policy },
  automation_policy: { ...DEFAULT_CAMPAIGN_CONFIGURATION.automation_policy },
  limits: { ...DEFAULT_CAMPAIGN_CONFIGURATION.limits },
});

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

async function renderEditor(
  value: CampaignConfigurationDraft,
  onChange: (value: CampaignConfigurationDraft) => void,
  disabled = false,
) {
  await act(async () => {
    root.render(<CampaignConfigurationEditor value={value} disabled={disabled} onChange={onChange} />);
  });
}

describe('campaign configuration editor', () => {
  it('loads versioned and legacy policy values but fails closed on expanded authority', () => {
    expect(campaignConfigurationDraft(undefined)).toEqual(DEFAULT_CAMPAIGN_CONFIGURATION);
    const stored = {
      schema_version: 1,
      configuration_version: `sha256:${'a'.repeat(64)}`,
      document_policy: { mode: 'USER_REQUESTED_REVIEWED_DRAFTS', require_user_review: true },
      automation_policy: {
        allow_scheduled_discovery: true,
        require_user_review: true,
        external_submission_enabled: false,
      },
      limits: { hourly: 4, daily: 12, company: 1 },
    };
    expect(campaignConfigurationDraft(stored)).toEqual({
      document_policy: { mode: 'USER_REQUESTED_REVIEWED_DRAFTS', require_user_review: true },
      automation_policy: {
        allow_scheduled_discovery: true,
        require_user_review: true,
        external_submission_enabled: false,
      },
      limits: { hourly: 4, daily: 12, company: 1 },
    });
    expect(campaignConfigurationDraft({
      ...stored,
      automation_policy: { ...stored.automation_policy, external_submission_enabled: true },
    })).toBeNull();
    expect(campaignConfigurationDraft({
      ...stored,
      document_policy: { ...stored.document_policy, require_user_review: false },
    })).toBeNull();
  });

  it('shows restrictive document and automation policy controls with fixed safety rules', async () => {
    await renderEditor(draft(), () => {});
    expect(getByRole(container, 'region', { name: 'Campaign configuration' })).toBeTruthy();
    expect(getByRole(container, 'combobox', { name: 'Campaign document policy' }).querySelectorAll('option'))
      .toHaveLength(2);
    expect(getByRole(container, 'checkbox', { name: /Allow scheduled discovery/ })).toBeTruthy();
    expect(getByText(container, /External submission is always off/)).toBeTruthy();
    expect(queryByRole(container, 'checkbox', { name: /submission/i })).toBeNull();
    expect(getByText(container, /Leave a limit blank to save no campaign-specific limit/)).toBeTruthy();
  });

  it('emits user-requested reviewed drafts and scheduled-discovery intent without relaxing safety fields', async () => {
    const onChange = vi.fn();
    const value = draft();
    await renderEditor(value, onChange);

    await act(async () => {
      fireEvent.change(getByRole(container, 'combobox', { name: 'Campaign document policy' }), {
        target: { value: 'USER_REQUESTED_REVIEWED_DRAFTS' },
      });
    });
    expect(onChange).toHaveBeenLastCalledWith({
      ...value,
      document_policy: { mode: 'USER_REQUESTED_REVIEWED_DRAFTS', require_user_review: true },
    });

    await act(async () => {
      fireEvent.click(getByRole(container, 'checkbox', { name: /Allow scheduled discovery/ }));
    });
    expect(onChange).toHaveBeenLastCalledWith({
      ...value,
      automation_policy: {
        allow_scheduled_discovery: true,
        require_user_review: true,
        external_submission_enabled: false,
      },
    });
  });

  it('accepts bounded whole-number limits and ignores invalid values', async () => {
    const onChange = vi.fn();
    const value = draft();
    await renderEditor(value, onChange);
    const input = getByRole(container, 'spinbutton', { name: 'Campaign daily limit' });

    await act(async () => fireEvent.change(input, { target: { value: '5' } }));
    expect(onChange).toHaveBeenLastCalledWith({
      ...value, limits: { ...value.limits, daily: 5 },
    });
    onChange.mockClear();
    await act(async () => fireEvent.change(input, { target: { value: '101' } }));
    expect(onChange).not.toHaveBeenCalled();
  });

  it('disables every editable control when the parent is saving', async () => {
    await renderEditor(draft(), () => {}, true);

    expect(getByRole(container, 'combobox', { name: 'Campaign document policy' }).matches(':disabled')).toBe(true);
    expect(getByRole(container, 'checkbox', { name: /Allow scheduled discovery/ }).matches(':disabled')).toBe(true);
    expect(getByRole(container, 'spinbutton', { name: 'Campaign hourly limit' }).matches(':disabled')).toBe(true);
  });
});
