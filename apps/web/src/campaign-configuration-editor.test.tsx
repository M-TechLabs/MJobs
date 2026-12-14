import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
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

  it('shows restrictive document and automation policy controls with fixed safety rules', () => {
    render(<CampaignConfigurationEditor value={draft()} onChange={() => {}} />);

    expect(screen.getByRole('region', { name: 'Campaign configuration' })).toBeTruthy();
    expect(screen.getByRole('combobox', { name: 'Campaign document policy' }).querySelectorAll('option'))
      .toHaveLength(2);
    expect(screen.getByRole('checkbox', { name: /Allow scheduled discovery/ })).toBeTruthy();
    expect(screen.getByText(/External submission is always off/)).toBeTruthy();
    expect(screen.queryByRole('checkbox', { name: /submission/i })).toBeNull();
    expect(screen.getByText(/Blank values inherit current global limits/)).toBeTruthy();
  });

  it('emits user-requested reviewed drafts and scheduled-discovery intent without relaxing safety fields', () => {
    const onChange = vi.fn();
    const value = draft();
    render(<CampaignConfigurationEditor value={value} onChange={onChange} />);

    fireEvent.change(screen.getByRole('combobox', { name: 'Campaign document policy' }), {
      target: { value: 'USER_REQUESTED_REVIEWED_DRAFTS' },
    });
    expect(onChange).toHaveBeenLastCalledWith({
      ...value,
      document_policy: { mode: 'USER_REQUESTED_REVIEWED_DRAFTS', require_user_review: true },
    });

    fireEvent.click(screen.getByRole('checkbox', { name: /Allow scheduled discovery/ }));
    expect(onChange).toHaveBeenLastCalledWith({
      ...value,
      automation_policy: {
        allow_scheduled_discovery: true,
        require_user_review: true,
        external_submission_enabled: false,
      },
    });
  });

  it('accepts bounded whole-number limits and ignores invalid values', () => {
    const onChange = vi.fn();
    const value = draft();
    render(<CampaignConfigurationEditor value={value} onChange={onChange} />);
    const input = screen.getByRole('spinbutton', { name: 'Campaign daily limit' });

    fireEvent.change(input, { target: { value: '5' } });
    expect(onChange).toHaveBeenLastCalledWith({
      ...value, limits: { ...value.limits, daily: 5 },
    });
    onChange.mockClear();
    fireEvent.change(input, { target: { value: '101' } });
    expect(onChange).not.toHaveBeenCalled();
  });

  it('disables every editable control when the parent is saving', () => {
    render(<CampaignConfigurationEditor value={draft()} disabled onChange={() => {}} />);

    expect(screen.getByRole('combobox', { name: 'Campaign document policy' }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('checkbox', { name: /Allow scheduled discovery/ }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('spinbutton', { name: 'Campaign hourly limit' }).hasAttribute('disabled')).toBe(true);
  });
});
