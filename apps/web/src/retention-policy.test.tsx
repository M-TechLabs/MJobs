import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  RetentionPolicyControls,
  RetentionPolicyEditor,
  loadRetentionDataFlow,
  loadRetentionPolicy,
  saveRetentionPolicy,
  type RetentionPolicy,
} from './retention-policy';

const policy: RetentionPolicy = {
  revision: 4,
  config_fingerprint: 'a'.repeat(64),
  enabled: false,
  pruning_allowed: true,
  rules: [
    { id: 'debug-images', category: 'DEBUG_SCREENSHOT', max_age_days: 21 },
    { id: 'temporary-html', category: 'TEMP_HTML', max_age_days: 14 },
  ],
  requires_review: true,
};

function response(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as Response;
}

function findElements<T extends React.ReactElement>(node: React.ReactNode, predicate: (element: React.ReactElement) => boolean): T[] {
  const found: T[] = [];
  const visit = (value: React.ReactNode) => {
    if (Array.isArray(value)) {
      value.forEach(visit);
      return;
    }
    if (!React.isValidElement(value)) return;
    if (predicate(value)) found.push(value as T);
    visit((value.props as { children?: React.ReactNode }).children);
  };
  visit(node);
  return found;
}

describe('retention policy controls', () => {
  it('loads the saved path-free policy from the settings API', async () => {
    const fetcher = vi.fn(async () => response(policy));

    await expect(loadRetentionPolicy(fetcher)).resolves.toEqual(policy);
    expect(fetcher).toHaveBeenCalledExactlyOnceWith('/retention/policy', {
      method: 'GET', signal: expect.any(AbortSignal),
      headers: { Accept: 'application/json' },
    });
  });

  it('loads only the closed v1 data-flow contract and rejects unexpected fields without echoing them', async () => {
    const dataFlow = {
      schema_version: 1,
      hosting_scope: 'CONFIGURED_WORKSPACE_AND_DATABASE',
      session_scope: 'APPLICATION_ISOLATED',
      secret_scope: 'SERVER_SIDE_ONLY',
      cleanup_scope: 'MANAGED_TRANSIENT_CATEGORIES_ONLY',
      provider_retention: 'UNKNOWN',
      transfers: [
        { action: 'SOURCE_VERIFY', trigger: 'EXPLICIT_USER_ACTION', destination: 'SELECTED_VERIFIED_EMPLOYER_ORIGIN', payload_codes: ['PUBLIC_SOURCE_REQUEST'] },
        { action: 'SOURCE_COLLECTION', trigger: 'MANUAL_OR_CONFIGURED_SCHEDULE', destination: 'CONFIGURED_JOB_SOURCE', payload_codes: ['PUBLIC_SOURCE_REQUEST', 'CONFIGURED_SOURCE_REQUEST_PARAMETERS'] },
        { action: 'AI_EVALUATION', trigger: 'OPTIONAL_CONFIGURED_USER_ACTION', destination: 'SELECTED_CONFIGURED_PROVIDER', payload_codes: ['job_title', 'company', 'job_description', 'deterministic_match_score'], credential_route: 'SAVED_KEY_TO_OPENAI_PUBLIC_HOST_OR_PROVIDER_RUNTIME_UNKNOWN' },
        { action: 'GMAIL_OAUTH', trigger: 'AUTHORIZED_GMAIL_CONNECT_OR_SCAN', destination: 'GOOGLE_OAUTH', payload_codes: ['OAUTH_CLIENT_AUTHENTICATION', 'OAUTH_TOKEN_EXCHANGE'] },
        { action: 'GMAIL_SCAN', trigger: 'EXPLICIT_USER_ACTION', destination: 'GOOGLE_GMAIL', payload_codes: ['GMAIL_METADATA', 'POSSIBLY_MATCHING_MESSAGE_BODIES'] },
        { action: 'GMAIL_DISCONNECT', trigger: 'EXPLICIT_USER_ACTION', destination: 'GOOGLE_OAUTH', payload_codes: ['OAUTH_TOKEN_REVOCATION'] },
      ],
    } as const;
    const fetcher = vi.fn(async () => response(dataFlow));

    await expect(loadRetentionDataFlow(fetcher)).resolves.toEqual(dataFlow);
    expect(fetcher).toHaveBeenCalledExactlyOnceWith('/retention/data-flow', {
      method: 'GET', signal: expect.any(AbortSignal),
      headers: { Accept: 'application/json' },
    });

    const invalidFetcher = vi.fn(async () => response({ ...dataFlow, diagnostic: 'synthetic secret sentinel' }));
    await expect(loadRetentionDataFlow(invalidFetcher)).rejects.toThrow('RETENTION_DATA_FLOW_UNAVAILABLE');
    await expect(loadRetentionDataFlow(vi.fn(async () => response(dataFlow, 503))))
      .rejects.toThrow('RETENTION_DATA_FLOW_UNAVAILABLE');
  });

  it('saves only explicit bounded ages and scheduled-cleanup consent', async () => {
    const fetcher = vi.fn(async () => response({ ...policy, revision: 5, enabled: true, requires_review: false }));
    const values = {
      expected_revision: 4,
      expected_config_fingerprint: policy.config_fingerprint,
      enabled: true,
      max_age_days_by_rule: { 'debug-images': 21, 'temporary-html': 14 },
      confirmed: true as const,
    };

    const saved = await saveRetentionPolicy(fetcher, values);

    expect(fetcher).toHaveBeenCalledExactlyOnceWith('/retention/policy', {
      method: 'PUT', signal: expect.any(AbortSignal),
      headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
      body: JSON.stringify(values),
    });
    expect(saved.enabled).toBe(true);
    expect(saved.revision).toBe(5);
  });

  it('maps stale revision errors to a safe reload message without exposing server detail', async () => {
    const fetcher = vi.fn(async () => response({ detail: { code: 'RETENTION_POLICY_CONFIG_CHANGED', path: 'C:\\private\\data' } }, 409));
    const onReload = vi.fn();
    const onSave = vi.fn();

    await expect(saveRetentionPolicy(fetcher, {
      expected_revision: 4,
      expected_config_fingerprint: policy.config_fingerprint,
      enabled: true,
      max_age_days_by_rule: { 'debug-images': 21, 'temporary-html': 14 },
      confirmed: true,
    })).rejects.toMatchObject({ code: 'RETENTION_POLICY_CONFIG_CHANGED' });
    const html = renderToStaticMarkup(<RetentionPolicyEditor
      policy={policy}
      ages={{ 'debug-images': 21, 'temporary-html': 10 }}
      enabled={false}
      confirmed={false}
      errorCode="RETENTION_POLICY_CONFIG_CHANGED"
      saving={false}
      onAgeChange={vi.fn()}
      onEnabledChange={vi.fn()}
      onConfirmedChange={vi.fn()}
      onSave={onSave}
      onReload={onReload}
    />);

    expect(html).toContain('Server retention configuration changed. Reload and review the new settings before saving again.');
    expect(html).toContain('Reload settings');
    expect(html).not.toContain('C:\\private');
    const reload = findElements<React.ReactElement<{ onClick?: () => void }>>(RetentionPolicyEditor({
      policy,
      ages: { 'debug-images': 21, 'temporary-html': 10 },
      enabled: false,
      confirmed: false,
      errorCode: 'RETENTION_POLICY_CONFIG_CHANGED',
      saving: false,
      onAgeChange: vi.fn(),
      onEnabledChange: vi.fn(),
      onConfirmedChange: vi.fn(),
      onSave,
      onReload,
    }), element => element.type === 'button' && (element.props as { children?: React.ReactNode }).children === 'Reload settings')[0];
    reload?.props.onClick?.();
    expect(onReload).toHaveBeenCalledTimes(1);
    expect(onSave).not.toHaveBeenCalled();
  });

  it('renders configured categories with bounded age controls and requires acknowledgement to enable cleanup', () => {
    const onEnabledChange = vi.fn();
    const onAgeChange = vi.fn();
    const onConfirmedChange = vi.fn();
    const onSave = vi.fn();
    const view = RetentionPolicyEditor({
      policy,
      ages: { 'debug-images': 21, 'temporary-html': 14 },
      enabled: true,
      confirmed: false,
      errorCode: null,
      saving: false,
      onAgeChange,
      onEnabledChange,
      onConfirmedChange,
      onSave,
      onReload: vi.fn(),
    });
    const inputs = findElements<React.ReactElement<React.InputHTMLAttributes<HTMLInputElement>>>(view, element => element.type === 'input');
    const age = inputs.find(element => element.props['aria-label'] === 'Maximum age for Debug screenshots');
    const enabled = inputs.find(element => element.props['aria-label'] === 'Enable scheduled cleanup');
    const confirmation = inputs.find(element => element.props['aria-label'] === 'I understand cleanup applies only to operator-configured transient rules. File eligibility depends on the server-configured root and path guards.');
    const save = findElements<React.ReactElement<{ onClick?: () => void }>>(view, element => element.type === 'button' && (element.props as { children?: React.ReactNode }).children === 'Save retention settings')[0];

    expect(age?.props.min).toBe(1);
    expect(age?.props.max).toBe(365);
    age?.props.onChange?.({ currentTarget: { value: '9' } } as React.ChangeEvent<HTMLInputElement>);
    enabled?.props.onChange?.({ currentTarget: { checked: true } } as React.ChangeEvent<HTMLInputElement>);
    confirmation?.props.onChange?.({ currentTarget: { checked: true } } as React.ChangeEvent<HTMLInputElement>);
    save?.props.onClick?.();

    expect(onAgeChange).toHaveBeenCalledWith('debug-images', 9);
    expect(onEnabledChange).toHaveBeenCalledWith(true);
    expect(onConfirmedChange).toHaveBeenCalledWith(true);
    expect(onSave).toHaveBeenCalledTimes(1);

    const html = renderToStaticMarkup(view);
    expect(html).toContain('role="status"');
    expect(html).toContain('Choose how long files covered by operator-configured transient retention rules are kept.');
    expect(html).toContain('I understand cleanup applies only to operator-configured transient rules. File eligibility depends on the server-configured root and path guards.');
    expect(html).not.toContain('Core application history is never eligible for cleanup.');
    expect(html).not.toMatch(/run now|delete now|cleanup now/i);
    expect(html).not.toContain('debug-images');
  });

  it('keeps cleanup disabled when the server admin gate is off and renders initial loading state', () => {
    const locked = { ...policy, pruning_allowed: false };
    const view = RetentionPolicyEditor({
      policy: locked,
      ages: { 'debug-images': 21, 'temporary-html': 14 },
      enabled: false,
      confirmed: false,
      errorCode: null,
      saving: false,
      onAgeChange: vi.fn(),
      onEnabledChange: vi.fn(),
      onConfirmedChange: vi.fn(),
      onSave: vi.fn(),
      onReload: vi.fn(),
    });
    const checkbox = findElements<React.ReactElement<React.InputHTMLAttributes<HTMLInputElement>>>(view, element => element.type === 'input')
      .find(element => element.props['aria-label'] === 'Enable scheduled cleanup');
    const confirmation = findElements<React.ReactElement<React.InputHTMLAttributes<HTMLInputElement>>>(view, element => element.type === 'input')
      .find(element => element.props['aria-label'] === 'I understand cleanup applies only to operator-configured transient rules. File eligibility depends on the server-configured root and path guards.');
    const html = renderToStaticMarkup(<RetentionPolicyControls />);

    expect(checkbox?.props.disabled).toBe(true);
    expect(confirmation?.props.disabled).toBe(false);
    expect(renderToStaticMarkup(view)).toContain('Scheduled cleanup is unavailable because server configuration does not permit pruning (pruning disabled or dry-run mode active).');
    expect(html).toContain('role="status"');
    expect(html).toContain('Loading retention settings');
  });

  it('rejects unsafe or malformed policy responses without echoing server data', async () => {
    const malformed = { ...policy, rules: [{ ...policy.rules[0], path: 'C:\\private\\data' }] };
    const fetcher = vi.fn(async () => response(malformed));

    await expect(loadRetentionPolicy(fetcher)).rejects.toMatchObject({ code: 'RETENTION_POLICY_INVALID_RESULT' });
    await expect(loadRetentionPolicy(fetcher)).rejects.toMatchObject({ message: 'The server returned settings that could not be safely displayed.' });
  });

  it('does not offer scheduled cleanup when the server has no configured managed categories', () => {
    const noRules = { ...policy, rules: [] };
    const view = RetentionPolicyEditor({
      policy: noRules,
      ages: {},
      enabled: false,
      confirmed: true,
      errorCode: null,
      saving: false,
      onAgeChange: vi.fn(),
      onEnabledChange: vi.fn(),
      onConfirmedChange: vi.fn(),
      onSave: vi.fn(),
      onReload: vi.fn(),
    });
    const enabled = findElements<React.ReactElement<React.InputHTMLAttributes<HTMLInputElement>>>(view, element => element.type === 'input')
      .find(element => element.props['aria-label'] === 'Enable scheduled cleanup');

    expect(enabled?.props.disabled).toBe(true);
    expect(renderToStaticMarkup(view)).toContain('No managed transient categories are configured for cleanup.');
  });

  it('discloses local artifact storage, opt-in external transfers, and session/secret handling truthfully', () => {
    const html = renderToStaticMarkup(<RetentionPolicyEditor
      policy={policy}
      ages={{ 'debug-images': 21, 'temporary-html': 14 }}
      enabled={false}
      confirmed={false}
      errorCode={null}
      saving={false}
      onAgeChange={vi.fn()}
      onEnabledChange={vi.fn()}
      onConfirmedChange={vi.fn()}
      onSave={vi.fn()}
      onReload={vi.fn()}
    />);

    expect(html).toContain('Data storage, external transfers, and secret handling');
    expect(html).toContain('Show data-flow policy');
    expect(html).toContain('Workspace files and application records.');
    expect(html).toContain('Workspace files such as generated documents and transient artifacts use the configured workspace root.');
    expect(html).toContain('Application records use the configured database, which your deployment can host locally or remotely.');
    expect(html).toContain('This view lists operator-configured transient rules for Debug screenshots, Temporary HTML files. These rules apply only within the server-configured root and file patterns.');
    expect(html).toContain('Scheduled cleanup remains off until these settings are reviewed and saved.');
    expect(html).toContain('Actual retention eligibility depends on the server-configured root, path guards, and rules. This view shows the configured rules. The server determines which files match when it evaluates those rules.');
    expect(html).toContain('External transfers.');
    expect(html).toContain('Viewing or saving these settings calls the MJobs settings API.');
    expect(html).toContain('Employer-source Verify cards show the saved HTTPS origin before you choose Verify; collection can contact configured source endpoints when you run it or scheduled monitoring runs.');
    expect(html).toContain('A saved OpenAI credential sends requests to https://api.openai.com only when an OpenAI evaluation is explicitly requested.');
    expect(html).toContain('The AI plan shows its selected provider.');
    expect(html).toContain('A disabled AI provider makes no model calls during preview.');
    expect(html).toContain('Runtime-configured AI plans identify the provider but do not record its destination, so review the configured service before evaluation.');
    expect(html).toContain('Gmail verification uses Google’s Gmail service only after a read-only connection is configured and you choose Scan.');
    expect(html).toContain('A scan checks up to 10 recent message headers and may fetch matching message bodies.');
    expect(html).toContain('Local retention rules cover only the configured transient files. For AI scoring, provider retention and deletion are unknown. MJobs cleanup does not establish deletion of data sent to a provider.');
    expect(html).toContain('A local fictional-job fixture does not contact an employer.');
    expect(html).toContain('Secrets and sessions.');
    expect(html).toContain('Saved credentials and tokens use server-side encrypted storage, and credential values are not returned to this page.');
    expect(html).toContain('Chromium session data is kept in an MJobs-managed browser profile isolated by application.');
    expect(html).toContain('Transient cleanup rules reject protected path components such as &quot;tokens&quot; and &quot;sessions&quot;, so this cleanup setting does not manage browser sessions or credentials.');
    expect(html).toContain('This panel does not describe operator or system backup settings.');
    expect(html).toContain('Transient-rule validation rejects paths containing protected names such as &quot;tokens&quot; and &quot;sessions&quot;.');
    expect(html).not.toContain('Unconfigured local files and core application records are never eligible for cleanup here.');
    expect(html).not.toContain('browser session paths are excluded from transient retention cleanup');
    expect(html).not.toContain('debug-images');
    expect(html).not.toMatch(/run now|delete now|cleanup now/i);
  });

  const policyStateCases: [string, RetentionPolicy, string][] = [
    [
      'enabled policy without review',
      { ...policy, enabled: true, pruning_allowed: true, requires_review: false },
      'Scheduled cleanup is enabled in saved settings for these rules only. Saving settings does not confirm that a background sweep has run.',
    ],
    [
      'disabled policy without review',
      { ...policy, enabled: false, pruning_allowed: true, requires_review: false },
      'Scheduled cleanup is off. Retention preview remains a dry run.',
    ],
    [
      'server pruning disabled',
      { ...policy, enabled: false, pruning_allowed: false, requires_review: false },
      'Scheduled cleanup is unavailable because server configuration does not permit pruning.',
    ],
    [
      'no configured categories',
      { ...policy, rules: [], enabled: false, pruning_allowed: true, requires_review: false },
      'No managed transient categories are currently configured for retention cleanup.',
    ],
  ];

  it.each(policyStateCases)('reflects supported settings truthfully for %s', (_label, variant, expectedText) => {
    const html = renderToStaticMarkup(<RetentionPolicyEditor
      policy={variant}
      ages={{ 'debug-images': 21, 'temporary-html': 14 }}
      enabled={variant.enabled}
      confirmed={false}
      errorCode={null}
      saving={false}
      onAgeChange={vi.fn()}
      onEnabledChange={vi.fn()}
      onConfirmedChange={vi.fn()}
      onSave={vi.fn()}
      onReload={vi.fn()}
    />);

    expect(html).toContain(expectedText);
  });
});
