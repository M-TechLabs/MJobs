// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { ProfessionalContacts } from './professional-contacts';
import { ContactProposals } from './contact-proposals';
import type {
  ProfessionalContact,
  ProfessionalContactsClient,
} from './professional-contacts-client';

const readCss = () => readFileSync(resolve(__dirname, 'professional-contacts.css'), 'utf8');

const sampleContact = (overrides: Partial<ProfessionalContact> = {}): ProfessionalContact => ({
  id: 'contact-1',
  profile_id: 'profile-A',
  name: 'Riley Sample',
  role: 'Data team lead',
  organization: 'Northstar Metrics',
  email: 'riley.sample@example.invalid',
  source_type: 'CITED_SOURCE',
  source_url: 'https://careers.example.invalid/people/riley-sample',
  follow_up_at: '2026-12-22T15:00:00.000Z',
  follow_up_state: 'PLANNED',
  revision: 2,
  duplicate_review: 'POSSIBLE_DUPLICATE',
  duplicate_candidates: [{id: 'contact-2', name: 'Casey Demo'}],
  links: [
    {id: 'link-1', type: 'company', entity_id: 'company-northstar', label: 'Northstar Metrics'},
    {id: 'link-2', type: 'job', entity_id: 'job-platform', label: 'Staff Platform Engineer'},
  ],
  interactions: [
    {id: 'interaction-1', kind: 'MEETING', occurred_at: '2026-12-18T14:30:00.000Z',
      text: 'Introductory chat about synthetic platform architecture goals.'},
    {id: 'interaction-2', kind: 'NOTE', occurred_at: '2026-12-19T09:15:00.000Z',
      text: 'Shared synthetic role context locally. No outreach was sent.'},
  ],
  ...overrides,
});

const sampleProposal = {
  id: 'prop-1',
  profile_id: 'profile-A',
  request_id: 'req-1',
  expires_at: '2026-12-30T00:00:00Z',
  reviewed_at: null,
  dismissed_at: null,
  crm_contact_id: null,
  disposition: 'AWAITING_USER_REVIEW',
  review_reasons: ['MISSING_PROVENANCE'],
  attributed_name: 'Jordan Example',
  role_excerpt: 'Hiring manager listed on the fictional job description.',
  source_reference: 'https://careers.example.invalid/jobs/req-101',
  observed_at: '2026-12-19T18:00:00Z',
  scope: {
    profile_id: 'profile-A',
    company_id: 'company-northstar',
    company_purpose: 'Hiring team review',
    job_id: 'job-platform',
    job_role: 'Staff Platform Engineer',
  },
  origin: {
    kind: 'PUBLIC_SOURCE',
    source_id: 'careers-team',
    source_type: 'EMPLOYER_TEAM_PAGE',
    requested_url: 'https://careers.example.invalid/team',
    source_url: 'https://careers.example.invalid/team',
  },
  uncertainty: {level: 'LOW', reasons: ['ROLE_EVIDENCE_INDIRECT']},
  crm_handoff: {status: 'NOT_REVIEWED'},
};

let container: HTMLDivElement | undefined;
let root: Root | undefined;

beforeAll(() => {
  (globalThis as typeof globalThis & {IS_REACT_ACT_ENVIRONMENT?: boolean}).IS_REACT_ACT_ENVIRONMENT = true;
});

afterEach(async () => {
  if (root) await act(async () => root?.unmount());
  container?.remove();
  root = undefined;
  container = undefined;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function mount(element: React.ReactElement) {
  if (root) await act(async () => root?.unmount());
  container?.remove();
  container = document.createElement('div');
  document.body.append(container);
  const nextRoot = createRoot(container);
  root = nextRoot;
  await act(async () => { nextRoot.render(element); });
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
  return within(container);
}

function clientFor(contact: ProfessionalContact): ProfessionalContactsClient {
  return {
    list: vi.fn(async profileId => ({profile_id: profileId, contacts: [contact]})),
    pendingAction: vi.fn(() => null),
  } as unknown as ProfessionalContactsClient;
}

describe('Contacts presentation (item 67)', () => {
  it('keeps contact identity, provenance, review warnings and main actions visible while secondary views are closed disclosures', async () => {
    const contact = sampleContact();
    const client = clientFor(contact);
    const ui = await mount(
      <ProfessionalContacts profileId="profile-A" client={client} onExport={vi.fn()}/>,
    );

    expect(ui.getByRole('heading', {name: 'Professional contacts'})).toBeTruthy();
    expect(ui.getByRole('button', {name: 'Export contacts and history'})).toBeTruthy();
    expect(ui.getAllByRole('button', {name: 'Add contact'}).length).toBeGreaterThan(0);
    expect(ui.getByRole('button', {name: 'Edit contact'})).toBeTruthy();
    expect(ui.getByRole('button', {name: 'Delete contact and history'})).toBeTruthy();

    const article = ui.getByRole('article', {name: 'Contact Riley Sample'});
    expect(within(article).getByText('Riley Sample')).toBeTruthy();
    expect(within(article).getByText('Data team lead at Northstar Metrics')).toBeTruthy();
    expect(within(article).getByText('riley.sample@example.invalid')).toBeTruthy();
    expect(within(article).getByRole('link', {name: 'https://careers.example.invalid/people/riley-sample'})).toBeTruthy();
    expect(within(article).getByText('Follow-up scheduled')).toBeTruthy();
    expect(within(article).getByText('Possible duplicate — review before deciding')).toBeTruthy();
    expect(within(article).getByRole('button', {name: 'Mark as same person'})).toBeTruthy();
    expect(within(article).getByRole('button', {name: 'Keep as distinct contacts'})).toBeTruthy();

    const links = container!.querySelector('details.contact-links-disclosure') as HTMLDetailsElement;
    const history = container!.querySelector('details.contact-history-disclosure') as HTMLDetailsElement;
    expect(links.tagName).toBe('DETAILS');
    expect(history.tagName).toBe('DETAILS');
    expect(links.open).toBe(false);
    expect(history.open).toBe(false);
    expect(links.querySelector('summary')?.textContent).toContain('Linked companies, jobs, and applications');
    expect(links.querySelector('summary')?.textContent).toContain('2');
    expect(history.querySelector('summary')?.textContent).toContain('Interaction history');
    expect(history.querySelector('summary')?.textContent).toContain('2');
    expect(links.querySelector('.contact-disclosure-body')?.textContent).toContain('Linked record ID');
    expect(links.querySelector('.contact-disclosure-body')?.textContent).toContain('Save link');
    expect(history.querySelector('.contact-disclosure-body')?.textContent).toContain('Note or interaction summary');
    expect(history.querySelector('.contact-disclosure-body')?.textContent).toContain('Add to history');

    act(() => { fireEvent.click(links.querySelector('summary')!); });
    expect(links.open).toBe(true);
    act(() => { fireEvent.click(links.querySelector('summary')!); });
    expect(links.open).toBe(false);
    act(() => { fireEvent.click(history.querySelector('summary')!); });
    expect(history.open).toBe(true);
    expect(container!.textContent).toContain('Introductory chat about synthetic platform architecture goals.');
    act(() => { fireEvent.click(history.querySelector('summary')!); });
    expect(history.open).toBe(false);

    expect(container!.textContent).toContain('Contacts and their linked notes/history are stored locally');
    expect(container!.textContent).toContain('does not draft or send outreach');
  });

  it('keeps evidence proposal provenance, uncertainty, scope and manual review actions visible', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(
      JSON.stringify({profile_id: 'profile-A', proposals: [sampleProposal]}),
      {status: 200, headers: {'content-type': 'application/json'}},
    )));
    const ui = await mount(<ContactProposals profileId="profile-A"/>);

    expect(ui.getByRole('heading', {name: 'Evidence-bound contact proposals'})).toBeTruthy();
    expect(ui.getByRole('button', {name: 'Propose from public sources'})).toBeTruthy();
    expect(ui.getAllByRole('button', {name: 'Add evidence proposal'}).length).toBeGreaterThan(0);
    expect(ui.getByRole('table', {name: 'Evidence-bound contact proposals'})).toBeTruthy();
    expect(ui.getByText('Jordan Example')).toBeTruthy();
    expect(ui.getByRole('link', {name: 'https://careers.example.invalid/jobs/req-101'})).toBeTruthy();
    expect(ui.getByText(/Public source: careers-team/)).toBeTruthy();
    expect(ui.getByText('Hiring manager listed on the fictional job description.')).toBeTruthy();
    expect(ui.getByText('Uncertainty: LOW')).toBeTruthy();
    expect(ui.getByText(/role evidence is indirect/)).toBeTruthy();
    expect(ui.getByText(/Scope: company company-northstar · job job-platform/)).toBeTruthy();
    expect(ui.getByText('Awaiting review')).toBeTruthy();
    expect(ui.getByRole('button', {name: 'Review and save CRM candidate'})).toBeTruthy();
    expect(ui.getByRole('button', {name: 'Dismiss proposal'})).toBeTruthy();
    expect(container!.textContent).toContain('Missing provenance: a source URL and observation time are required before CRM handoff.');
    expect(container!.querySelector('details.proposal-source-results-disclosure')).toBeNull();
  });

  it('keeps disclosure CSS token-based with visible focus, touch targets, mobile stacking and reduced motion', () => {
    const css = readCss().replace(/\/\*[\s\S]*?\*\//g, '');
    expect(css).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(css).not.toMatch(/rgba?\(/);
    expect(css).not.toContain('!important');
    expect(css).not.toMatch(/border-left\s*:/);
    expect(css).toContain('.contact-disclosure > summary.contact-disclosure-summary');
    expect(css).toContain('outline: 3px solid var(--color-focus)');
    expect(css).toContain('min-height: var(--height-control-touch)');
    expect(css).toContain('prefers-reduced-motion: reduce');
    expect(css).toMatch(/prefers-reduced-motion: reduce[\s\S]*transition: none/);
    expect(css).toMatch(/\.contacts-table \.record-row > \.record-cell[\s\S]*?flex: 1 1 100%/);
    expect(css).toMatch(/\.proposal-table \.record-row > \.record-cell[\s\S]*?flex: 1 1 100%/);
    expect(css).toMatch(/\.proposal-source-results li\s*\{[\s\S]*?grid-template-columns: minmax\(0, 1fr\)/);
  });
});
