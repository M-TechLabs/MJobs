// @vitest-environment jsdom
import React, { act, type ReactElement, type ReactNode } from 'react';
import type { Root } from 'react-dom/client';
import { fireEvent, getByLabelText, getByRole, queryByRole } from '@testing-library/dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { type ReviewQueueApplication } from './application-review-queue';

// Capture the entrypoint only; workspace cases mount the real App and children.
const entrypoint = vi.hoisted(() => ({
  element: undefined as ReactElement<{ children: ReactNode }> | undefined,
}));
vi.mock('react-dom/client', async (original) => ({
  ...(await original<typeof import('react-dom/client')>()),
  createRoot: () => ({
    render(element: ReactElement<{ children: ReactNode }>) {
      entrypoint.element = element;
    },
  }),
}));

type SavedApplication = ReviewQueueApplication & {
  state: string;
  trace: string[];
  job_id: string;
  target: string;
  fact_ids: string[];
  document_version: number;
  profile_version: string;
};
const pass = { result: 'PASS' as const, reason: null, is_current: true, missing: [] };
const application = (overrides: Partial<SavedApplication> = {}): SavedApplication => ({
  id: 'app-a',
  profile_id: 'profile-a',
  title: 'Synthetic role',
  company: 'Example company',
  state: 'PREPARED',
  trace: [],
  job_id: '',
  target: 'UNKNOWN',
  fact_ids: [],
  document_version: 1,
  profile_version: 'v1',
  question_preflight: pass,
  ...overrides,
});
let container: HTMLDivElement;
let root: Root;
let activeFetch: typeof fetch = async () => {
  throw new Error('Test transport not configured.');
};
const dispatchFetch: typeof fetch = (input, init) => activeFetch(input, init);
beforeAll(async () => {
  vi.stubGlobal('fetch', dispatchFetch);
  vi.stubGlobal(
    'matchMedia',
    vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })),
  );
  await import('./main');
}, 30_000);
beforeEach(async () => {
  vi.useFakeTimers();
  activeFetch = vi.fn(async () => {
    throw new Error('Unexpected transport from a component-only case.');
  });
  vi.stubGlobal('fetch', dispatchFetch);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal(
    'matchMedia',
    vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })),
  );
  localStorage.clear();
  container = document.createElement('div');
  document.body.append(container);
  const actual = await vi.importActual<typeof import('react-dom/client')>('react-dom/client');
  root = actual.createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.clearAllTimers();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});
async function render(node: ReactNode) {
  await act(async () => root.render(node));
}
async function click(element: HTMLElement) {
  await act(async () => fireEvent.click(element));
}
const profiles = ['profile-a', 'profile-b'].map((id) => ({
  id,
  name: `Synthetic ${id}`,
  email: `${id}@example.invalid`,
  version: 'v1',
  facts: [],
  answers: [],
  contact: {},
  preferences: {},
}));
function fixtureResponse(
  input: RequestInfo | URL,
  summaries: SavedApplication[],
  details: Record<string, SavedApplication>,
  operationMode: 'FIXTURE' | 'PERSONAL' | null = 'PERSONAL',
): Response {
  const url = new URL(String(input), 'http://localhost');
  const bodies: Record<string, unknown> = {
    '/profiles': { profiles },
    '/applications': { applications: summaries },
    '/sources': { sources: [] },
    '/operations': { operations: [] },
    '/company-sources/view': { company_sources: [] },
    '/company-discovery/requests': { requests: [] },
    '/search-skills': { skills: [] },
    '/settings': { operation_mode: operationMode },
    '/jobs': { jobs: [] },
    '/search-profiles': { search_profiles: [] },
    '/source-candidates': { candidates: [] },
    '/readiness': { status: 'ready', checks: { api: true } },
  };
  for (const profile of profiles) {
    const path = `/profiles/${profile.id}`;
    bodies[path] = profile;
    bodies[`${path}/resumes`] = { resumes: [] };
    bodies[`${path}/ai-task-settings`] = { tasks: {}, fallback_capabilities: {} };
    bodies[`${path}/ai-cost-plan/evaluations`] = { runs: [] };
  }
  for (const [path, detail] of Object.entries(details)) {
    bodies[path] = detail;
    bodies[`${path}/documents`] = { documents: [] };
    bodies[`${path}/answers`] = { answers: [] };
    bodies[`${path}/tracking`] = { status: null, history: [], notes: [], external_reports: [] };
    bodies[`${path}/attempt-history`] = {
      profile_id: detail.profile_id,
      application_id: detail.id,
      attempts: [],
      has_more: false,
    };
    bodies[`${path}/email-status`] = { items: [] };
  }
  return Object.hasOwn(bodies, url.pathname)
    ? Response.json(bodies[url.pathname])
    : Response.json({ detail: 'Synthetic optional data unavailable.' }, { status: 404 });
}
const detailPath = (saved: SavedApplication) =>
  `/profiles/${saved.profile_id}/applications/${saved.id}`;

const first = application({ id: 'app-a', title: 'First application' });
const second = application({ id: 'app-b', title: 'Second application' });
const summaries = [first, second];
const details = Object.fromEntries(summaries.map((saved) => [detailPath(saved), saved]));
const followUp = {
  quiet_days: 7,
  candidates: [
    {
      application_id: first.id,
      job_id: 'job-a',
      job_title: first.title,
      company: first.company,
      days_quiet: 20,
      reported_at: '2026-10-01T12:00:00Z',
      attribution: 'USER_REPORTED',
      verified: false,
      email_subject: 'Synthetic follow-up',
      email_body: 'Synthetic application draft.',
      dm_body: null,
      character_limits: { subject: 120, email_body: 500, dm_body: 280 },
    },
  ],
};
function readResponse(input: RequestInfo | URL) {
  const path = new URL(String(input), 'http://localhost').pathname;
  return path.endsWith('/application-follow-up-drafts')
    ? Response.json(followUp)
    : fixtureResponse(input, summaries, details);
}
function pending<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((finish) => {
    resolve = finish;
  });
  return { promise, resolve };
}
const draftPanel = () => queryByRole(container, 'region', { name: 'Follow-up drafts' });
const select = (saved: SavedApplication) =>
  click(getByRole(container, 'button', { name: `${saved.company} ${saved.title}` }));
async function mountApplications() {
  localStorage.setItem('mjobs-profile', 'profile-a');
  await render(entrypoint.element!.props.children);
  await click(
    getByRole(getByRole(container, 'navigation', { name: 'Main navigation' }), 'button', {
      name: 'Applications 2',
    }),
  );
}

describe('workspace stale readback ownership', () => {
  it('withholds stale follow-up controls during another selection and after its read fails', async () => {
    let blocked = false;
    const late = pending<Response>();
    activeFetch = vi.fn<typeof fetch>(async (input) =>
      blocked && String(input) === detailPath(second) ? late.promise : readResponse(input),
    );
    await mountApplications();
    await select(first);
    expect(draftPanel()?.textContent).toContain('Synthetic application draft.');
    blocked = true;
    await select(second);
    expect(draftPanel()).toBeNull();
    await act(async () =>
      late.resolve(Response.json({ detail: 'Synthetic unavailable application' }, { status: 503 })),
    );
    expect(draftPanel()).toBeNull();
    blocked = false;
    await select(first);
    expect(draftPanel()?.textContent).toContain('Synthetic application draft.');
  });

  it.each([
    { label: 'another application', reply: { ...first, id: 'not-requested' } },
    { label: 'another profile', reply: { ...first, profile_id: 'profile-b' } },
  ])(
    'requires a fresh matching success on retry and rejects $label readback',
    async ({ reply }) => {
      let blocked = false;
      const late = pending<Response>();
      activeFetch = vi.fn<typeof fetch>(async (input) =>
        blocked && String(input) === detailPath(first) ? late.promise : readResponse(input),
      );
      await mountApplications();
      await select(first);
      expect(draftPanel()?.textContent).toContain('Synthetic application draft.');
      blocked = true;
      await select(first);
      expect(draftPanel()).toBeNull();
      await act(async () => late.resolve(Response.json(reply)));
      expect(draftPanel()).toBeNull();
      blocked = false;
      await select(first);
      expect(draftPanel()?.textContent).toContain('Synthetic application draft.');
    },
  );

  it('invalidates the actual Activity preview while a policy save is pending and refreshes its saved revision', async () => {
    const saved = pending<Response>();
    let revision = 1;
    const preview = (value: number) => ({
      policy: [{ id: 'screens', category: 'DEBUG_SCREENSHOT', pattern: '*.png', max_age_days: 30 }],
      preview: {
        status: 'OK',
        dry_run: true,
        by_category: { DEBUG_SCREENSHOT: { candidate_count: 2, candidate_bytes: 72 } },
      },
      last_sweep: null,
      cleanup_control: {
        source: 'PERSISTED_POLICY',
        state: value === 1 ? 'ALLOWED' : 'DISABLED',
        policy_revision: value,
      },
    });
    const policy = (value: number) => ({
      revision: value,
      enabled: value === 1,
      pruning_allowed: true,
      requires_review: false,
      config_fingerprint: 'a'.repeat(64),
      rules: [{ id: 'screens', category: 'DEBUG_SCREENSHOT', max_age_days: 30 }],
    });
    activeFetch = vi.fn<typeof fetch>(async (input, init) => {
      const path = new URL(String(input), 'http://localhost').pathname;
      if (path === '/retention/preview') return Response.json(preview(revision));
      if (path === '/retention/policy')
        return init?.method === 'PUT' ? saved.promise : Response.json(policy(revision));
      return readResponse(input);
    });
    localStorage.setItem('mjobs-profile', 'profile-a');
    await render(entrypoint.element!.props.children);
    await click(getByRole(container, 'button', { name: 'Activity' }));
    const panel = () => getByRole(container, 'region', { name: 'Transient data retention' });
    expect(panel().textContent).toContain('Saved policy revision: 1');
    const settings = getByRole(container, 'region', { name: 'Retention settings' });
    await click(getByRole(settings, 'checkbox', { name: 'Enable scheduled cleanup' }));
    await click(getByRole(settings, 'checkbox', { name: /I understand cleanup/ }));
    await click(getByRole(settings, 'button', { name: 'Save retention settings' }));
    expect(panel().textContent).not.toContain('Saved policy revision: 1');
    revision = 2;
    await act(async () => saved.resolve(Response.json(policy(2))));
    expect(panel().textContent).toContain('Saved policy revision: 2');
    expect(panel().textContent).toContain('Disabled by saved settings');
    expect(
      vi
        .mocked(activeFetch)
        .mock.calls.filter(([, init]) => init?.method && init.method !== 'GET')
        .map(([input, init]) => [String(input), init?.method]),
    ).toEqual([['/retention/policy', 'PUT']]);
  });
});

const aiTasks = (model: string) => ({
  tasks: Object.fromEntries(
    [
      'job_parsing',
      'job_scoring',
      'requirement_extraction',
      'resume_tailoring',
      'cover_letters',
      'free_form_answers',
      'company_summarization',
      'skill_gap_learning_plan',
    ].map((key) => [
      key,
      key === 'job_scoring' ? { provider: 'ollama', model } : { provider: 'disabled', model: null },
    ]),
  ),
  fallback_capabilities: {},
});
async function mountAISettings() {
  localStorage.setItem('mjobs-profile', 'profile-a');
  await render(entrypoint.element!.props.children);
  await click(
    getByRole(getByRole(container, 'navigation', { name: 'Main navigation' }), 'button', {
      name: 'Settings',
    }),
  );
}
const aiSave = () =>
  getByRole(container, 'button', { name: 'Save AI task settings' }) as HTMLButtonElement;
const scoringModel = () => getByLabelText(container, 'Job scoring model') as HTMLInputElement;
async function changeProfileScope(profileId: string) {
  // Exercise scope invalidation directly, including a completion while a write is pending.
  await act(async () =>
    fireEvent.change(getByLabelText(container, 'Active profile'), { target: { value: profileId } }),
  );
}

describe('AI task settings readback ownership', () => {

  it.each(['empty selection', 'another profile'])(
    'keeps the failed settings read visible after later search hydration from %s',
    async (startingScope) => {
      const searches = pending<Response>();
      activeFetch = vi.fn<typeof fetch>(async (input) => {
        const url = new URL(String(input), 'http://localhost');
        if (url.pathname === '/search-profiles' && url.searchParams.get('profile_id') === 'profile-a')
          return searches.promise;
        if (url.pathname === '/profiles/profile-a/ai-task-settings')
          return Response.json(
            { detail: { code: 'SYNTHETIC_SETTINGS_UNAVAILABLE' } },
            { status: 503 },
          );
        if (url.pathname.endsWith('/ai-task-settings')) return Response.json(aiTasks('other-profile-model'));
        return readResponse(input);
      });
      if (startingScope === 'another profile') localStorage.setItem('mjobs-profile', 'profile-b');
      await render(entrypoint.element!.props.children);
      await changeProfileScope('profile-a');
      await click(
        getByRole(getByRole(container, 'navigation', { name: 'Main navigation' }), 'button', {
          name: 'Settings',
        }),
      );
      expect(container.textContent).toContain('Request rejected (503)');
      expect(aiSave().disabled).toBe(true);
      expect(scoringModel().disabled).toBe(true);
      await act(async () => searches.resolve(Response.json({ search_profiles: [] })));
      expect(container.textContent).toContain('Request rejected (503)');
      expect(aiSave().disabled).toBe(true);
      expect(scoringModel().disabled).toBe(true);
      await click(aiSave());
      expect(vi.mocked(activeFetch).mock.calls.some(([, init]) => init?.method === 'PUT')).toBe(false);
    },
  );

  it.each([false, true])(
    'ignores a late failed settings read after profile changes, including return to the same profile=%s',
    async (returnToSame) => {
      const obsolete = pending<Response>();
      let firstReads = 0;
      activeFetch = vi.fn<typeof fetch>(async (input) => {
        const path = new URL(String(input), 'http://localhost').pathname;
        if (path === '/profiles/profile-a/ai-task-settings') {
          firstReads += 1;
          return firstReads === 1 ? obsolete.promise : Response.json(aiTasks('fresh-profile-model'));
        }
        if (path.endsWith('/ai-task-settings')) return Response.json(aiTasks('second-profile-model'));
        return readResponse(input);
      });
      await mountAISettings();
      expect(aiSave().disabled).toBe(true);
      await changeProfileScope('profile-b');
      if (returnToSame) await changeProfileScope('profile-a');
      const model = returnToSame ? 'fresh-profile-model' : 'second-profile-model';
      expect(scoringModel().value).toBe(model);
      expect(aiSave().disabled).toBe(false);
      await act(async () => obsolete.resolve(Response.json(
        { detail: 'Synthetic obsolete settings failure' }, { status: 503 },
      )));
      expect(container.textContent).not.toContain('Synthetic obsolete settings failure');
      expect(scoringModel().value).toBe(model);
      expect(aiSave().disabled).toBe(false);
      expect(vi.mocked(activeFetch).mock.calls.some(([, init]) => init?.method === 'PUT')).toBe(false);
    },
  );
  it('does not enable a save of default values after the active profile settings read fails', async () => {
    activeFetch = vi.fn<typeof fetch>(async (input) =>
      String(input).endsWith('/ai-task-settings')
        ? Response.json({ detail: 'Synthetic settings unavailable' }, { status: 503 })
        : readResponse(input),
    );
    await mountAISettings();
    expect(aiSave().disabled).toBe(true);
    expect(scoringModel().disabled).toBe(true);
    await click(aiSave());
    expect(vi.mocked(activeFetch).mock.calls.some(([, init]) => init?.method === 'PUT')).toBe(
      false,
    );
  });

  it('applies a successful save for the current loaded profile without inference', async () => {
    activeFetch = vi.fn<typeof fetch>(async (input, init) =>
      String(input).endsWith('/ai-task-settings')
        ? Response.json(
            aiTasks(init?.method === 'PUT' ? 'saved-current-model' : 'loaded-current-model'),
          )
        : readResponse(input),
    );
    await mountAISettings();
    expect(aiSave().disabled).toBe(false);
    await click(aiSave());
    expect(scoringModel().value).toBe('saved-current-model');
    expect(container.textContent).toContain('AI task settings saved for this profile.');
    expect(
      vi
        .mocked(activeFetch)
        .mock.calls.filter(([, init]) => init?.method && init.method !== 'GET')
        .map(([input, init]) => [String(input), init?.method]),
    ).toEqual([['/profiles/profile-a/ai-task-settings', 'PUT']]);
  });

  it.each([false, true])(
    'ignores a late save after profile scope changes, including return to the same profile=%s',
    async (returnToSame) => {
      const saved = pending<Response>();
      let firstReads = 0;
      activeFetch = vi.fn<typeof fetch>(async (input, init) => {
        const path = String(input);
        if (path.endsWith('/ai-task-settings')) {
          if (init?.method === 'PUT') return saved.promise;
          return Response.json(
            aiTasks(
              path.includes('/profile-a/')
                ? ++firstReads === 1
                  ? 'first-profile-model'
                  : 'fresh-profile-model'
                : 'second-profile-model',
            ),
          );
        }
        return readResponse(input);
      });
      await mountAISettings();
      expect(scoringModel().value).toBe('first-profile-model');
      await click(aiSave());
      await changeProfileScope('profile-b');
      if (returnToSame) await changeProfileScope('profile-a');
      const currentModel = returnToSame ? 'fresh-profile-model' : 'second-profile-model';
      expect(scoringModel().value).toBe(currentModel);
      await act(async () => saved.resolve(Response.json(aiTasks('obsolete-save-model'))));
      expect(scoringModel().value).toBe(currentModel);
      expect(container.textContent).not.toContain('AI task settings saved for this profile.');
      expect(
        vi
          .mocked(activeFetch)
          .mock.calls.filter(([, init]) => init?.method === 'PUT')
          .map(([input]) => String(input)),
      ).toEqual(['/profiles/profile-a/ai-task-settings']);
    },
  );
});
