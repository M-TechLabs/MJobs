import React from 'react';

export type CampaignDocumentPolicy = {
  mode: 'APPROVED_PROFILE_ONLY' | 'USER_REQUESTED_REVIEWED_DRAFTS';
  require_user_review: true;
};

export type CampaignAutomationPolicy = {
  allow_scheduled_discovery: boolean;
  require_user_review: true;
  external_submission_enabled: false;
};

export type CampaignLimits = {
  hourly: number | null;
  daily: number | null;
  company: number | null;
};

export type CampaignConfigurationDraft = {
  document_policy: CampaignDocumentPolicy;
  automation_policy: CampaignAutomationPolicy;
  limits: CampaignLimits;
};

export const DEFAULT_CAMPAIGN_CONFIGURATION: CampaignConfigurationDraft = {
  document_policy: { mode: 'APPROVED_PROFILE_ONLY', require_user_review: true },
  automation_policy: {
    allow_scheduled_discovery: false,
    require_user_review: true,
    external_submission_enabled: false,
  },
  limits: { hourly: null, daily: null, company: null },
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function onlyKeys(value: Record<string, unknown>, allowed: string[]): boolean {
  return Object.keys(value).every(key => allowed.includes(key));
}

/** Converts legacy settings or a read-back versioned configuration to safe edit fields. */
export function campaignConfigurationDraft(value: unknown): CampaignConfigurationDraft | null {
  if (value === undefined || value === null) {
    return {
      ...DEFAULT_CAMPAIGN_CONFIGURATION,
      document_policy: { ...DEFAULT_CAMPAIGN_CONFIGURATION.document_policy },
      automation_policy: { ...DEFAULT_CAMPAIGN_CONFIGURATION.automation_policy },
      limits: { ...DEFAULT_CAMPAIGN_CONFIGURATION.limits },
    };
  }
  if (!isRecord(value)) return null;
  const versioned = 'schema_version' in value || 'configuration_version' in value;
  if (versioned) {
    if (!onlyKeys(value, [
      'schema_version', 'configuration_version', 'document_policy', 'automation_policy', 'limits',
    ]) || value.schema_version !== 1
        || typeof value.configuration_version !== 'string'
        || !/^sha256:[0-9a-f]{64}$/.test(value.configuration_version)) return null;
  } else if (!onlyKeys(value, ['document_policy', 'automation_policy', 'limits'])) return null;

  const document = value.document_policy;
  if (!isRecord(document) || !onlyKeys(document, ['mode', 'require_user_review'])
      || !['APPROVED_PROFILE_ONLY', 'USER_REQUESTED_REVIEWED_DRAFTS'].includes(String(document.mode))
      || (document.require_user_review !== undefined && document.require_user_review !== true)) return null;
  const automation = value.automation_policy;
  if (!isRecord(automation) || !onlyKeys(automation, [
    'allow_scheduled_discovery', 'require_user_review', 'external_submission_enabled',
  ]) || (automation.allow_scheduled_discovery !== undefined
      && typeof automation.allow_scheduled_discovery !== 'boolean')
      || (automation.require_user_review !== undefined && automation.require_user_review !== true)
      || (automation.external_submission_enabled !== undefined
          && automation.external_submission_enabled !== false)) return null;
  const limits = value.limits;
  if (!isRecord(limits) || !onlyKeys(limits, ['hourly', 'daily', 'company'])) return null;
  const checkedLimits: CampaignLimits = { hourly: null, daily: null, company: null };
  for (const key of Object.keys(checkedLimits) as Array<keyof CampaignLimits>) {
    const limit = limits[key];
    if (limit !== undefined && limit !== null
        && (typeof limit !== 'number' || !Number.isSafeInteger(limit) || limit < 1 || limit > 100)) return null;
    checkedLimits[key] = limit === undefined || limit === null ? null : limit as number;
  }
  return {
    document_policy: {
      mode: document.mode as CampaignDocumentPolicy['mode'],
      require_user_review: true,
    },
    automation_policy: {
      allow_scheduled_discovery: automation.allow_scheduled_discovery === true,
      require_user_review: true,
      external_submission_enabled: false,
    },
    limits: checkedLimits,
  };
}

const LIMIT_FIELDS: Array<{ key: keyof CampaignLimits; label: string }> = [
  { key: 'hourly', label: 'Campaign hourly limit' },
  { key: 'daily', label: 'Campaign daily limit' },
  { key: 'company', label: 'Campaign per-company limit' },
];

function campaignLimit(value: string): number | null | undefined {
  if (value === '') return null;
  if (!/^\d+$/.test(value)) return undefined;
  const parsed = Number(value);
  return Number.isSafeInteger(parsed) && parsed >= 1 && parsed <= 100 ? parsed : undefined;
}

export type CampaignConfigurationEditorProps = {
  value: CampaignConfigurationDraft;
  disabled?: boolean;
  onChange: (value: CampaignConfigurationDraft) => void;
};

/** Edits restrictive saved-search policies; runtime gates still decide what can run. */
export function CampaignConfigurationEditor({
  value,
  disabled = false,
  onChange,
}: CampaignConfigurationEditorProps) {
  const changeLimit = (key: keyof CampaignLimits, raw: string) => {
    const next = campaignLimit(raw);
    if (next === undefined) return;
    onChange({ ...value, limits: { ...value.limits, [key]: next } });
  };

  return <section className="panel campaign-configuration" aria-label="Campaign configuration">
    <h3>Campaign configuration</h3>
    <p>These settings can narrow this saved search. Current global safety limits and user review still apply.</p>
    <label>
      Document policy
      <select
        aria-label="Campaign document policy"
        value={value.document_policy.mode}
        disabled={disabled}
        onChange={event => onChange({
          ...value,
          document_policy: {
            ...value.document_policy,
            mode: event.currentTarget.value as CampaignDocumentPolicy['mode'],
            require_user_review: true,
          },
        })}
      >
        <option value="APPROVED_PROFILE_ONLY">Use approved profile documents only</option>
        <option value="USER_REQUESTED_REVIEWED_DRAFTS">Create drafts only on request, with review</option>
      </select>
    </label>
    <fieldset disabled={disabled}>
      <legend>Automation policy</legend>
      <label>
        <input
          type="checkbox"
          aria-label="Allow scheduled discovery for this campaign"
          checked={value.automation_policy.allow_scheduled_discovery}
          onChange={event => onChange({
            ...value,
            automation_policy: {
              ...value.automation_policy,
              allow_scheduled_discovery: event.currentTarget.checked,
              require_user_review: true,
              external_submission_enabled: false,
            },
          })}
        />
        Allow scheduled discovery when the saved-search schedule and global policy permit it
      </label>
      <p>Only discovery can be scheduled. Document creation remains user-requested and reviewed.</p>
    </fieldset>
    <fieldset disabled={disabled}>
      <legend>Campaign limits</legend>
      <p>Blank values inherit current global limits; a campaign limit can only be more restrictive.</p>
      {LIMIT_FIELDS.map(({ key, label }) => <label key={key}>
        {label}
        <input
          type="number"
          min={1}
          max={100}
          step={1}
          inputMode="numeric"
          aria-label={label}
          value={value.limits[key] ?? ''}
          onChange={event => changeLimit(key, event.currentTarget.value)}
        />
      </label>)}
    </fieldset>
    <p className="safety">External submission is always off. User review is always required.</p>
  </section>;
}
