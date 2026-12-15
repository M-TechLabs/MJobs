const test = require('node:test');
const assert = require('node:assert/strict');
const { webcrypto } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const core = require('../core.js');

const script = fs.readFileSync(path.join(__dirname, '..', 'sidepanel.js'), 'utf8');

function createHarness({ fetchResponse, description = '<p>Build durable services</p><script>hidden token</script>', pageInputs = [], queryTabs, beforeInjection, localStore, taxonomy, now, beforeLocalSet } = {}) {
  const elements = new Map();
  for (const id of [
    'backend-origin', 'connect-button', 'profile-select', 'capture-fields', 'match-button',
    'save-button', 'resolution-result', 'status', 'materials-summary', 'capture-button',
    'source-note', 'job-title', 'job-company', 'job-location', 'job-description', 'application-url',
    'load-contact-button', 'autofill-fields', 'fill-contact-button', 'autofill-status',
    'profile-name', 'profile-given-name', 'profile-additional-name', 'profile-family-name',
    'profile-email', 'profile-tel', 'profile-address-line1', 'profile-address-line2',
    'profile-address-level2', 'profile-address-level1', 'profile-postal-code', 'profile-country-name',
    'use-name', 'use-given-name', 'use-additional-name', 'use-family-name', 'use-email', 'use-tel',
    'use-address-line1', 'use-address-line2', 'use-address-level2', 'use-address-level1',
    'use-postal-code', 'use-country-name',
    'offline-opt-in', 'offline-save-button', 'offline-load-button', 'offline-clear-button', 'offline-status',
  ]) {
    elements.set(id, {
      id,
      value: id === 'backend-origin' ? 'http://127.0.0.1:8000' : '',
      checked: false,
      textContent: '',
      disabled: false,
      hidden: ['capture-fields', 'autofill-fields'].includes(id),
      children: [],
      listeners: {},
      addEventListener(type, callback) { this.listeners[type] = callback; },
      append(child) { this.children.push(child); },
      replaceChildren() { this.children = []; this.value = ''; },
    });
  }
  const calls = { fetch: [], permission: [], injection: [] };
  const sessionData = {};
  const pageJson = JSON.stringify({
    '@type': 'JobPosting',
    title: 'Systems Engineer',
    description,
    hiringOrganization: { name: 'Example Employer' },
    jobLocation: { address: { addressLocality: 'Remote' } },
  });
  const pageContext = {
    document: {
      title: 'Example job',
      // A real NodeList from querySelectorAll is static: inputs revealed
      // during a pass are only visible to a later scan.
      querySelectorAll: selector => selector === 'input[autocomplete]'
        ? [...pageInputs]
        : [{ textContent: pageJson }],
      querySelector: () => null,
      getElementById: () => null,
    },
    window: { location: { href: 'https://jobs.example.test/role?job=42' }, getSelection: () => '' },
    Event: class { constructor(type, options) { this.type = type; this.bubbles = options.bubbles; } },
  };
  const context = {
    window: { MJobsCompanionCore: core, MJobsSemanticTaxonomy: taxonomy },
    Date: now === undefined ? Date : { now: typeof now === 'function' ? now : () => now },
    setTimeout: (callback) => setImmediate(callback),
    document: { getElementById: id => elements.get(id) },
    chrome: {
      permissions: { request: async value => { calls.permission.push(value); return true; } },
      tabs: { query: queryTabs || (async () => [{ id: 7, url: 'https://jobs.example.test/role?job=42' }]) },
      scripting: { executeScript: async value => {
        calls.injection.push(value);
        if (beforeInjection) await beforeInjection(value, pageContext, calls.injection.length);
        const args = JSON.stringify(value.args || []);
        return [{ frameId: 0, documentId: 'fixture-document-1', result: vm.runInNewContext(`(${value.func.toString()})(...${args})`, pageContext) }];
      } },
      storage: {
        local: localStore ? {
          // Like chrome.storage.local.get: null returns every stored item.
          get: async key => (key === null ? { ...localStore }
            : (Object.hasOwn(localStore, key) ? { [key]: localStore[key] } : {})),
          set: async values => {
            // Lets a test interleave another panel before this write lands.
            if (beforeLocalSet) await beforeLocalSet(values);
            Object.assign(localStore, values);
          },
          remove: async keys => { for (const key of [].concat(keys)) delete localStore[key]; },
        } : { get: async () => ({}), set: async () => {}, remove: async () => {} },
        session: {
          get: async key => ({ [key]: sessionData[key] }),
          set: async values => Object.assign(sessionData, values),
          remove: async key => { delete sessionData[key]; },
        },
      },
    },
    fetch: async (...args) => {
      calls.fetch.push(args);
      if (fetchResponse) return fetchResponse(...args);
      return { ok: true, status: 200, json: async () => ({ profiles: [] }) };
    },
    crypto: webcrypto,
    URL,
    URLSearchParams,
    AbortSignal,
    TextEncoder,
    Uint8Array,
    Promise,
    JSON,
    Error,
    Object,
    Array,
    String,
    Set,
  };
  vm.runInNewContext(script, context);
  return { elements, calls, context, pageContext };
}

async function activate(harness, id) {
  harness.elements.get(id).listeners.click();
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
}

async function waitUntil(condition) {
  for (let attempt = 0; attempt < 50; attempt += 1) {
    if (condition()) return;
    await new Promise(resolve => setImmediate(resolve));
  }
  throw new Error('Timed out waiting for the observable side-panel state.');
}

test('side panel does not scan a tab or contact MJobs until the user acts', async () => {
  const harness = createHarness();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(harness.calls.injection.length, 0);
  assert.equal(harness.calls.fetch.length, 0);
  assert.equal(harness.calls.permission.length, 0);

  await activate(harness, 'capture-button');
  assert.equal(harness.calls.injection.length, 1);
  assert.equal(harness.calls.fetch.length, 0);
});

test('explicit capture returns bounded structured fields without markup or script text', async () => {
  const harness = createHarness();
  await activate(harness, 'capture-button');
  assert.equal(harness.elements.get('job-title').value, 'Systems Engineer');
  assert.equal(harness.elements.get('job-company').value, 'Example Employer');
  assert.equal(harness.elements.get('job-location').value, 'Remote');
  assert.equal(harness.elements.get('job-description').value, 'Build durable services');
  assert.equal(harness.elements.get('capture-fields').hidden, false);
});

test('capture decodes nested HTML entities only once', async () => {
  const harness = createHarness({
    description: '<p>Literal &amp;lt;script&amp;gt; text</p>',
  });
  await activate(harness, 'capture-button');
  assert.equal(harness.elements.get('job-description').value, 'Literal &lt;script&gt; text');
});

test('profile contact fills only selected blank standard fields and never sensitive prompts', async () => {
  const makeInput = ({ type = 'text', autocomplete, value = '', label = '', name = '' }) => ({
    tagName: 'INPUT', type, value, disabled: false, readOnly: false,
    labels: label ? [{ textContent: label }] : [],
    getAttribute(attribute) { return attribute === 'autocomplete' ? autocomplete : attribute === 'name' ? name : null; },
    getClientRects() { return [{}]; },
    events: [],
    dispatchEvent(event) { this.events.push(event.type); },
  });
  const email = makeInput({ type: 'email', autocomplete: 'email', label: 'Email address' });
  const sensitiveEmail = makeInput({ type: 'email', autocomplete: 'email', label: 'Work authorization email' });
  const existingName = makeInput({ autocomplete: 'name', value: 'Already entered' });
  const sensitiveName = makeInput({ autocomplete: 'given-name', label: 'Citizenship first name' });
  const sensitiveFamilyName = makeInput({ autocomplete: 'family-name', label: 'Sexual orientation and veteran status' });
  const questionLabel = makeInput({ autocomplete: 'given-name', label: 'Are you legally eligible to work?' });
  const unsupported = makeInput({ autocomplete: 'cc-name' });
  const hidden = makeInput({ type: 'hidden', autocomplete: 'email' });
  const savedProfile = {
    id: 'profile-1',
    name: 'Example Applicant',
    email: 'applicant@example.test',
    contact: { first_name: 'Example', last_name: 'Applicant', phones: ['555-0100'] },
    answers: [{ question: 'Work authorization?', text: 'Yes' }],
    facts: [{ text: 'Private career fact' }],
  };
  const harness = createHarness({
    pageInputs: [email, sensitiveEmail, existingName, sensitiveName, sensitiveFamilyName, questionLabel, unsupported, hidden],
    fetchResponse: async url => {
      const requestUrl = String(url);
      if (requestUrl.endsWith('/profiles')) return { ok: true, status: 200, json: async () => ({ profiles: [{ id: 'profile-1', name: 'Example Applicant' }] }) };
      if (requestUrl.endsWith('/document-library')) return { ok: true, status: 200, json: async () => ({ uploaded: [], generated: [] }) };
      if (requestUrl.endsWith('/profiles/profile-1')) return { ok: true, status: 200, json: async () => savedProfile };
      throw new Error(`Unexpected request: ${requestUrl}`);
    },
  });

  await activate(harness, 'connect-button');
  harness.elements.get('profile-select').value = 'profile-1';
  harness.elements.get('profile-select').listeners.change();
  await activate(harness, 'load-contact-button');
  assert.equal(harness.elements.get('profile-email').value, 'applicant@example.test');
  assert.equal(harness.elements.get('profile-given-name').value, 'Example');
  assert.equal(harness.elements.get('use-email').checked, false);
  assert.equal(harness.calls.injection.length, 0);
  assert.equal(JSON.stringify(harness.calls.fetch).includes('Private career fact'), false);

  await activate(harness, 'fill-contact-button');
  assert.equal(harness.calls.injection.length, 0);
  harness.elements.get('use-email').checked = true;
  harness.elements.get('use-name').checked = true;
  harness.elements.get('use-given-name').checked = true;
  await activate(harness, 'fill-contact-button');

  assert.equal(harness.calls.injection.length, 2);
  assert.equal(JSON.stringify(harness.calls.injection[1].args), JSON.stringify([{
    name: 'Example Applicant', 'given-name': 'Example', email: 'applicant@example.test',
  }, 'https://jobs.example.test/role?job=42']));
  assert.equal(email.value, 'applicant@example.test');
  assert.deepEqual(email.events, ['input', 'change']);
  assert.equal(sensitiveEmail.value, '');
  assert.equal(existingName.value, 'Already entered');
  assert.equal(sensitiveName.value, '');
  assert.equal(sensitiveFamilyName.value, '');
  assert.equal(questionLabel.value, '');
  assert.equal(unsupported.value, '');
  assert.equal(hidden.value, '');
  assert.equal(String(harness.calls.injection[1].func).toLowerCase().includes('submit'), false);
  assert.equal(harness.calls.fetch.some(([url, options]) => /application|submit/i.test(String(url))
    || (options && options.method && options.method !== 'GET')), false);
});

test('saving a capture retries with the same request key after an uncertain response', async () => {
  const saveBodies = [];
  let failedFirstSave = false;
  const harness = createHarness({
    fetchResponse: async (url, options = {}) => {
      const path = String(url);
      if (path.endsWith('/profiles')) {
        return { ok: true, status: 200, json: async () => ({ profiles: [{ id: 'profile-1', name: 'Profile' }] }) };
      }
      if (path.endsWith('/document-library')) {
        return { ok: true, status: 200, json: async () => ({ uploaded: [], generated: [] }) };
      }
      if (path.includes('/jobs?')) {
        return { ok: true, status: 200, json: async () => ({ jobs: [] }) };
      }
      if (path.endsWith('/jobs/manual')) {
        saveBodies.push(JSON.parse(options.body));
        if (!failedFirstSave) {
          failedFirstSave = true;
          return { ok: false, status: 503, json: async () => ({}) };
        }
        return { ok: true, status: 201, json: async () => ({
          created: true,
          job: { id: 'canonical-1', title: 'Systems Engineer', company: 'Example Employer' },
        }) };
      }
      throw new Error(`Unexpected request: ${path}`);
    },
  });

  await activate(harness, 'connect-button');
  assert.equal(harness.calls.permission.length, 1);
  assert.equal(harness.calls.permission[0].origins[0], 'http://127.0.0.1/*');
  assert.equal(harness.calls.fetch[0][1].credentials, 'omit');
  harness.elements.get('profile-select').value = 'profile-1';
  harness.elements.get('profile-select').listeners.change();
  await activate(harness, 'capture-button');
  await activate(harness, 'match-button');
  await activate(harness, 'save-button');
  await waitUntil(() => saveBodies.length === 1 && !harness.elements.get('save-button').disabled);
  await activate(harness, 'save-button');
  await waitUntil(() => saveBodies.length === 2 && harness.elements.get('save-button').textContent === 'Capture saved');

  assert.equal(saveBodies.length, 2);
  assert.equal(saveBodies[0].request_id, saveBodies[1].request_id);
  assert.equal(saveBodies[1].reference_url, 'https://jobs.example.test/role?job=42');
  assert.equal(saveBodies[1].source_details.capture_method, 'BROWSER_COMPANION');
  assert.equal(harness.elements.get('save-button').textContent, 'Capture saved');
});

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

function contactResponse(profile = { id: 'profile-1', email: 'applicant@example.test' }) {
  return async url => ({ ok: true, status: 200, json: async () => {
    if (String(url).endsWith('/profiles')) return { profiles: [profile] };
    if (String(url).endsWith('/document-library')) return { uploaded: [], generated: [] };
    return profile;
  } });
}

async function connectAndSelect(harness, profileId = 'profile-1') {
  await harness.context.connect();
  harness.elements.get('profile-select').value = profileId;
  harness.elements.get('profile-select').listeners.change();
}

function blankEmail({ label = 'Email address', id = '', name = '' } = {}) {
  return {
    tagName: 'INPUT', type: 'email', value: '', id, disabled: false, readOnly: false,
    labels: label ? [{ textContent: label }] : [],
    getAttribute(attribute) { return attribute === 'autocomplete' ? 'email' : attribute === 'name' ? name : null; },
    getClientRects() { return [{}]; },
    events: [],
    dispatchEvent(event) { this.events.push(event.type); },
  };
}

test('a delayed contact response cannot cross a backend reconnect with the same profile ID', async () => {
  const oldResponse = deferred();
  const ordinary = contactResponse();
  const harness = createHarness({ fetchResponse: url => String(url) === 'http://127.0.0.1:8000/profiles/profile-1'
    ? oldResponse.promise : ordinary(url) });
  await connectAndSelect(harness);
  const pending = harness.context.loadContactProfile();
  harness.elements.get('backend-origin').value = 'http://127.0.0.1:8001';
  await connectAndSelect(harness);
  oldResponse.resolve({ ok: true, status: 200, json: async () => ({ id: 'profile-1', email: 'old-workspace@example.test' }) });
  await pending;
  assert.equal(harness.elements.get('autofill-fields').hidden, true);
  assert.equal(harness.elements.get('profile-email').value, '');
  assert.equal(harness.calls.injection.length, 0);
});

test('contact review rejects a mismatched profile payload', async () => {
  const harness = createHarness({ fetchResponse: contactResponse({ id: 'other-profile', email: 'other@example.test' }) });
  await connectAndSelect(harness);
  await harness.context.loadContactProfile();
  assert.equal(harness.elements.get('autofill-fields').hidden, true);
  assert.equal(harness.elements.get('profile-email').value, '');
});

test('changing profile while tab lookup is pending cancels contact injection', async () => {
  const tab = deferred();
  const email = blankEmail();
  const harness = createHarness({ fetchResponse: contactResponse(), pageInputs: [email], queryTabs: () => tab.promise });
  await connectAndSelect(harness);
  await harness.context.loadContactProfile();
  harness.elements.get('use-email').checked = true;
  const pending = harness.context.fillSelectedContactFields();
  harness.elements.get('profile-select').value = 'profile-2';
  harness.elements.get('profile-select').listeners.change();
  tab.resolve([{ id: 7, url: 'https://jobs.example.test/role?job=42' }]);
  await pending;
  assert.equal(harness.calls.injection.length, 0);
  assert.equal(email.value, '');
  assert.equal(harness.elements.get('autofill-status').textContent.includes('Filled'), false);
});

test('navigation between tab lookup and injection cannot receive contact data', async () => {
  const email = blankEmail();
  const harness = createHarness({ fetchResponse: contactResponse(), pageInputs: [email],
    beforeInjection: (_value, page) => { page.window.location.href = 'https://different.example.test/'; } });
  await connectAndSelect(harness);
  await harness.context.loadContactProfile();
  harness.elements.get('use-email').checked = true;
  await harness.context.fillSelectedContactFields();
  assert.equal(email.value, '');
  assert.equal(harness.calls.injection.some(call => JSON.stringify(call.args || []).includes('applicant@example.test')), false);
});

test('contact fill pins the probed top-level document and rejects same-document URL changes', async () => {
  const email = blankEmail();
  const harness = createHarness({ fetchResponse: contactResponse(), pageInputs: [email],
    beforeInjection: (_value, page, count) => { if (count === 2) page.window.location.href += '&new-route=1'; } });
  await connectAndSelect(harness);
  await harness.context.loadContactProfile();
  harness.elements.get('use-email').checked = true;
  await harness.context.fillSelectedContactFields();
  assert.equal(harness.calls.injection.length, 2);
  assert.deepEqual(Array.from(harness.calls.injection[1].target.documentIds), ['fixture-document-1']);
  assert.equal(email.value, '');
});

test('contact fill skips unlabeled, third-party contact and oversized prompt contexts', async () => {
  const email = blankEmail();
  const unlabeled = blankEmail({ label: '', id: 'email-input', name: 'email' });
  const emergency = blankEmail({ label: 'Emergency contact email' });
  const oversized = blankEmail({ label: 'Email ' + 'x'.repeat(4100) + ' work authorization' });
  const harness = createHarness({ fetchResponse: contactResponse(), pageInputs: [email, unlabeled, emergency, oversized] });
  await connectAndSelect(harness);
  await harness.context.loadContactProfile();
  harness.elements.get('use-email').checked = true;
  await harness.context.fillSelectedContactFields();
  assert.equal(email.value, 'applicant@example.test');
  for (const unsafe of [unlabeled, emergency, oversized]) {
    assert.equal(unsafe.value, '');
    assert.deepEqual(unsafe.events, []);
  }
});

test('switching tabs while the document probe is pending cancels the contact write', async () => {
  const email = blankEmail();
  let queries = 0;
  const harness = createHarness({ fetchResponse: contactResponse(), pageInputs: [email],
    queryTabs: async () => [{ id: ++queries === 1 ? 7 : 8, url: 'https://jobs.example.test/role?job=42' }] });
  await connectAndSelect(harness);
  await harness.context.loadContactProfile();
  harness.elements.get('use-email').checked = true;
  await harness.context.fillSelectedContactFields();
  assert.equal(harness.calls.injection.length, 1);
  assert.equal(harness.calls.injection[0].args, undefined);
  assert.equal(email.value, '');
});

test('a hidden tab cannot receive a contact write after the final active-tab check', async () => {
  const email = blankEmail();
  const harness = createHarness({ fetchResponse: contactResponse(), pageInputs: [email],
    beforeInjection: (_value, page, count) => { if (count === 2) page.document.visibilityState = 'hidden'; } });
  await connectAndSelect(harness);
  await harness.context.loadContactProfile();
  harness.elements.get('use-email').checked = true;
  await harness.context.fillSelectedContactFields();
  assert.equal(email.value, '');
  assert.deepEqual(email.events, []);
});

for (const outcome of ['NONE', 'MATCH']) {
  test(`editing a capture invalidates a pending ${outcome} canonical lookup`, async () => {
    const lookup = deferred();
    const ordinary = contactResponse();
    const harness = createHarness({ fetchResponse: (url, options) => String(url).includes('/jobs?')
      ? lookup.promise : ordinary(url, options) });
    await connectAndSelect(harness);
    await harness.context.captureCurrentPage();
    const pending = harness.context.findExistingJob();
    harness.elements.get('job-title').value = 'Another reviewed role';
    harness.elements.get('job-title').listeners.input();
    const afterEdit = harness.elements.get('resolution-result').textContent;
    lookup.resolve({ ok: true, status: 200, json: async () => ({ jobs: outcome === 'NONE' ? [] : [
      { id: 'old-match', title: 'Systems Engineer', company: 'Example Employer' },
    ] }) });
    await pending;
    assert.equal(harness.elements.get('resolution-result').textContent, afterEdit);
    assert.equal(harness.elements.get('save-button').disabled, true);
    await harness.context.saveCapture();
    assert.equal(harness.calls.fetch.some(([url]) => String(url).endsWith('/jobs/manual')), false);
  });
}

test('a reconnect cannot reuse the old backend canonical lookup', async () => {
  const lookup = deferred();
  const ordinary = contactResponse();
  const harness = createHarness({ fetchResponse: (url, options) => String(url).includes('/jobs?')
    ? lookup.promise : ordinary(url, options) });
  await connectAndSelect(harness);
  await harness.context.captureCurrentPage();
  const pending = harness.context.findExistingJob();
  harness.elements.get('backend-origin').value = 'http://127.0.0.1:8001';
  await connectAndSelect(harness);
  const afterReconnect = harness.elements.get('resolution-result').textContent;
  lookup.resolve({ ok: true, status: 200, json: async () => ({ jobs: [] }) });
  await pending;
  assert.equal(harness.elements.get('resolution-result').textContent, afterReconnect);
  assert.equal(harness.elements.get('save-button').disabled, true);
  await harness.context.saveCapture();
  assert.equal(harness.calls.fetch.some(([url]) => String(url).endsWith('/jobs/manual')), false);
});

for (const transition of ['profile', 'replacement capture']) {
  test(`a pending canonical lookup cannot cross a ${transition} change`, async () => {
    const lookup = deferred();
    const ordinary = contactResponse();
    const harness = createHarness({ fetchResponse: (url, options) => String(url).includes('/jobs?')
      ? lookup.promise : ordinary(url, options) });
    await connectAndSelect(harness);
    await harness.context.captureCurrentPage();
    const pending = harness.context.findExistingJob();
    if (transition === 'profile') {
      harness.elements.get('profile-select').value = 'profile-2';
      harness.elements.get('profile-select').listeners.change();
    } else {
      harness.context.installCapture({ title: 'Replacement role', company: 'Another employer',
        description: 'Reviewed replacement', location: '', applicationUrl: '',
        pageUrl: 'https://another.example.test/role', extractionSource: 'USER_SELECTED_TEXT' });
    }
    const expected = harness.elements.get('resolution-result').textContent;
    lookup.resolve({ ok: true, status: 200, json: async () => ({ jobs: [] }) });
    await pending;
    assert.equal(harness.elements.get('resolution-result').textContent, expected);
    assert.equal(harness.elements.get('save-button').disabled, true);
  });
}

test('a profile change while preparing a capture save cannot change its POST destination', async () => {
  const ordinary = contactResponse();
  const harness = createHarness({ fetchResponse: (url, options) => String(url).includes('/jobs?')
    ? Promise.resolve({ ok: true, status: 200, json: async () => ({ jobs: [] }) }) : ordinary(url, options) });
  await connectAndSelect(harness);
  await harness.context.captureCurrentPage();
  await harness.context.findExistingJob();
  const digest = deferred();
  harness.context.crypto = { randomUUID: () => webcrypto.randomUUID(), subtle: { digest: () => digest.promise } };
  const pending = harness.context.saveCapture();
  harness.elements.get('profile-select').value = 'profile-2';
  harness.elements.get('profile-select').listeners.change();
  digest.resolve(new Uint8Array(32).buffer);
  await pending;
  assert.equal(harness.calls.fetch.some(([url]) => String(url).endsWith('/jobs/manual')), false);
  assert.equal(harness.elements.get('save-button').disabled, true);
});

// MJ-REF-019 / #389: opt-in bounded offline name fill and post-fill rescanning.
const sharedTaxonomy = JSON.parse(fs.readFileSync(
  path.join(__dirname, '..', '..', '..', 'contracts', 'semantic_field_taxonomy.v1.json'), 'utf8'));
const OFFLINE_NOW = 1_800_000_000_000;

function pageInput({ autocomplete, type = 'text', label = 'Field', value = '' }) {
  return {
    tagName: 'INPUT', type, value, id: '', disabled: false, readOnly: false,
    labels: label ? [{ textContent: label }] : [],
    getAttribute(attribute) { return attribute === 'autocomplete' ? autocomplete : null; },
    getClientRects() { return [{}]; },
    events: [],
    dispatchEvent(event) { this.events.push(event.type); },
  };
}

function nameProfileResponse() {
  return contactResponse({
    id: 'profile-1', name: 'Example Applicant', email: 'applicant@example.test',
    contact: { first_name: 'Example', last_name: 'Applicant', phones: ['555-0100'], city: 'Example City' },
  });
}

test('opted-in reviewed name fields fill a page later while disconnected; contact data is never cached', async () => {
  const localStore = {};
  const online = createHarness({ fetchResponse: nameProfileResponse(), localStore, taxonomy: sharedTaxonomy, now: OFFLINE_NOW });
  await connectAndSelect(online);
  await online.context.loadContactProfile();
  for (const id of ['use-name', 'use-given-name', 'use-family-name', 'use-email', 'use-tel', 'use-address-level2']) {
    online.elements.get(id).checked = true;
  }
  await online.context.saveOfflineFieldCache();
  assert.deepEqual(offlineCacheKeys(localStore), [], 'saving without opt-in stores nothing');
  assert.match(online.elements.get('offline-status').textContent, /opt in/i);

  online.elements.get('offline-opt-in').checked = true;
  await online.context.setOfflineOptIn();
  online.elements.get('profile-family-name').value = 'Edited Surname';
  await online.context.saveOfflineFieldCache();
  const optInRecord = localStore[OPT_KEY];
  assert.deepEqual(Object.keys(optInRecord).sort(), ['opt_in_id', 'profile_id']);
  assert.equal(optInRecord.profile_id, 'profile-1');
  assert.deepEqual(offlineCacheKeys(localStore), [cacheKeyOf(optInRecord.opt_in_id)]);
  const saved = localStore[cacheKeyOf(optInRecord.opt_in_id)];
  assert.deepEqual(Object.keys(saved).sort(), ['cache', 'opt_in_id', 'profile_id']);
  assert.equal(saved.profile_id, 'profile-1');
  assert.equal(saved.opt_in_id, optInRecord.opt_in_id);
  assert.deepEqual(saved.cache.entries.map(entry => entry.field_id).sort(), ['first_name', 'full_name']);
  const stored = JSON.stringify(localStore);
  for (const secret of ['applicant@example.test', '555-0100', 'Example City', 'Edited Surname']) {
    assert.equal(stored.includes(secret), false, secret);
  }

  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const email = pageInput({ autocomplete: 'email', type: 'email', label: 'Email address' });
  const offline = createHarness({ pageInputs: [given, email], localStore, taxonomy: sharedTaxonomy, now: OFFLINE_NOW + 60_000,
    fetchResponse: async () => { throw new Error('disconnected'); } });
  await settle();
  assert.equal(offline.elements.get('offline-opt-in').checked, true);
  await offline.context.loadOfflineFieldCache();
  assert.equal(offline.calls.fetch.length, 0);
  assert.equal(offline.elements.get('autofill-fields').hidden, false);
  assert.equal(offline.elements.get('profile-given-name').value, 'Example');
  assert.equal(offline.elements.get('profile-email').value, '');
  offline.elements.get('use-given-name').checked = true;
  offline.elements.get('use-email').checked = true;
  offline.elements.get('profile-email').value = 'typed@example.test';
  offline.elements.get('profile-given-name').value = 'Tampered';
  await offline.context.fillSelectedContactFields();
  assert.equal(given.value, 'Example');
  assert.equal(email.value, '');
  assert.equal(offline.calls.injection.some(call => JSON.stringify(call.args || []).includes('typed@example.test')), false);
  assert.equal(offline.calls.fetch.length, 0);
});

async function settle(rounds = 8) {
  for (let round = 0; round < rounds; round += 1) await new Promise(resolve => setImmediate(resolve));
}

// Storage shape: one opt-in record and caches keyed by their opt-in id.
const OPT_KEY = 'offlineNameFillOptIn';
const CACHE_PREFIX = 'offlineNameFillCache:';
const ID1 = 'aaaaaaaa-1111-4111-8111-000000000001';
const ID2 = 'aaaaaaaa-2222-4222-8222-000000000002';
const cacheKeyOf = id => `${CACHE_PREFIX}${id}`;
const offlineCacheKeys = store => Object.keys(store).filter(key => key.startsWith(CACHE_PREFIX)).sort();

function sharedCache(entries = [{ field_id: 'first_name', value: 'Example', verified: true, captured_at_ms: OFFLINE_NOW }]) {
  return { contract: 'mjobs.semantic-field-taxonomy', contract_version: 1, entries };
}

function optInOf(profileId = 'profile-1', optInId = ID1) {
  return { profile_id: profileId, opt_in_id: optInId };
}

function boundCache(profileId = 'profile-1', optInId = ID1, cache = sharedCache()) {
  return { profile_id: profileId, opt_in_id: optInId, cache };
}

function legacyKeysAbsent(store) {
  assert.equal(Object.hasOwn(store, 'offlineOptIn'), false);
  assert.equal(Object.hasOwn(store, 'offlineFieldCache'), false);
}

for (const [label, store, now, expected, keptCacheKeys] of [
  ['not approved', { profileId: 'profile-1', [cacheKeyOf(ID1)]: boundCache() }, OFFLINE_NOW, /not turned on/i, []],
  ['approved only by a legacy boolean opt-in with a legacy cache', { profileId: 'profile-1', offlineOptIn: true,
    offlineFieldCache: sharedCache() }, OFFLINE_NOW, /not turned on/i, []],
  ['approved only by a legacy profile-only opt-in', { profileId: 'profile-1', offlineOptIn: { profile_id: 'profile-1' },
    offlineFieldCache: { profile_id: 'profile-1', cache: sharedCache() } }, OFFLINE_NOW, /not turned on/i, []],
  ['approved only for a different profile', { profileId: 'profile-1', [OPT_KEY]: optInOf('profile-2', ID2),
    [cacheKeyOf(ID2)]: boundCache('profile-2', ID2) }, OFFLINE_NOW, /not turned on/i, [cacheKeyOf(ID2)]],
  ['without a remembered profile identity', { [OPT_KEY]: optInOf(), [cacheKeyOf(ID1)]: boundCache() },
    OFFLINE_NOW, /needs a selected MJobs profile/i, [cacheKeyOf(ID1)]],
  ['bound to an inexact profile identity', { profileId: ' profile-1 ', [OPT_KEY]: optInOf(' profile-1 '),
    [cacheKeyOf(ID1)]: boundCache(' profile-1 ') }, OFFLINE_NOW, /needs a selected MJobs profile/i, []],
  ['absent', { profileId: 'profile-1', [OPT_KEY]: optInOf() }, OFFLINE_NOW, /no offline values/i, []],
  ['left by a replaced opt-in', { profileId: 'profile-1', [OPT_KEY]: optInOf(), [cacheKeyOf(ID2)]: boundCache('profile-1', ID2) },
    OFFLINE_NOW, /no offline values/i, []],
  ['expired', { profileId: 'profile-1', [OPT_KEY]: optInOf(), [cacheKeyOf(ID1)]: boundCache() },
    OFFLINE_NOW + 86_400_001, /expired/i, []],
  ['unsafe', { profileId: 'profile-1', [OPT_KEY]: optInOf(), [cacheKeyOf(ID1)]: boundCache('profile-1', ID1, sharedCache([
    { field_id: 'first_name', value: 'Example', verified: true, captured_at_ms: OFFLINE_NOW },
    { field_id: 'email', value: 'applicant@example.test', verified: true, captured_at_ms: OFFLINE_NOW }])) },
  OFFLINE_NOW, /review required/i, []],
  ['an unbound shared-shape value under the current key', { profileId: 'profile-1', [OPT_KEY]: optInOf(),
    [cacheKeyOf(ID1)]: sharedCache() }, OFFLINE_NOW, /review required/i, []],
  ['bound to another opt-in under the current key', { profileId: 'profile-1', [OPT_KEY]: optInOf(),
    [cacheKeyOf(ID1)]: boundCache('profile-1', ID2) }, OFFLINE_NOW, /review required/i, []],
  ['bound to a foreign profile', { profileId: 'profile-1', [OPT_KEY]: optInOf(), [cacheKeyOf(ID1)]: boundCache('profile-2') },
    OFFLINE_NOW, /different profile/i, []],
]) {
  test(`an offline cache that is ${label} is reported, fills nothing and leaves no inert value`, async () => {
    const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
    const harness = createHarness({ pageInputs: [given], localStore: store, taxonomy: sharedTaxonomy, now });
    await settle();
    await harness.context.loadOfflineFieldCache();
    assert.match(harness.elements.get('offline-status').textContent, expected);
    assert.equal(harness.elements.get('autofill-fields').hidden, true);
    harness.elements.get('use-given-name').checked = true;
    await harness.context.fillSelectedContactFields();
    assert.equal(harness.calls.injection.length, 0);
    assert.equal(given.value, '');
    legacyKeysAbsent(store);
    assert.deepEqual(offlineCacheKeys(store), keptCacheKeys);
  });
}

test('opening the panel removes legacy offline keys and caches of a replaced opt-in, keeping the current one', async () => {
  const store = {
    profileId: 'profile-1', offlineOptIn: true, offlineFieldCache: sharedCache(),
    [OPT_KEY]: optInOf(), [cacheKeyOf(ID1)]: boundCache(), [cacheKeyOf(ID2)]: boundCache('profile-1', ID2),
  };
  const harness = createHarness({ localStore: store, taxonomy: sharedTaxonomy, now: OFFLINE_NOW });
  await settle();
  legacyKeysAbsent(store);
  assert.deepEqual(offlineCacheKeys(store), [cacheKeyOf(ID1)]);
  assert.deepEqual(store[OPT_KEY], optInOf());
  assert.equal(harness.calls.injection.length + harness.calls.fetch.length, 0);
});

test('without the shared contract the offline cache is unavailable', async () => {
  const harness = createHarness({ localStore: { profileId: 'profile-1', [OPT_KEY]: optInOf() }, now: OFFLINE_NOW });
  await settle();
  await harness.context.loadOfflineFieldCache();
  assert.match(harness.elements.get('offline-status').textContent, /unavailable/i);
  assert.equal(harness.elements.get('autofill-fields').hidden, true);
});

test('turning offline use off removes the opt-in, every offline cache and legacy keys', async () => {
  const localStore = { offlineOptIn: true, offlineFieldCache: { contract: 'x' }, [OPT_KEY]: optInOf(),
    [cacheKeyOf(ID1)]: boundCache(), [cacheKeyOf(ID2)]: boundCache('profile-1', ID2) };
  const harness = createHarness({ localStore, taxonomy: sharedTaxonomy, now: OFFLINE_NOW });
  harness.elements.get('offline-opt-in').checked = false;
  await harness.context.setOfflineOptIn();
  assert.deepEqual(localStore, {});
});

// Profile-bound offline state: switches and opt-out end active offline fill.
function twoProfileResponse() {
  const profiles = {
    'profile-1': { id: 'profile-1', name: 'Example Applicant', contact: { first_name: 'Example', last_name: 'Applicant' } },
    'profile-2': { id: 'profile-2', name: 'Other Person', contact: { first_name: 'Other', last_name: 'Person' } },
  };
  return async url => ({ ok: true, status: 200, json: async () => {
    const text = String(url);
    if (text.endsWith('/profiles')) return { profiles: Object.values(profiles) };
    if (text.endsWith('/document-library')) return { uploaded: [], generated: [] };
    return profiles[text.split('/').pop()];
  } });
}

async function selectProfile(harness, profileId) {
  harness.elements.get('profile-select').value = profileId;
  harness.elements.get('profile-select').listeners.change();
  await settle();
}

function checkOfflineFields(harness) {
  for (const id of ['use-given-name', 'use-family-name']) harness.elements.get(id).checked = true;
}

// A connected panel with profile-1's contact values loaded and names selected.
async function connectedPanel(localStore, options = {}) {
  const harness = createHarness({ fetchResponse: twoProfileResponse(), localStore, taxonomy: sharedTaxonomy,
    now: OFFLINE_NOW, ...options });
  await settle();
  await harness.context.connect();
  await selectProfile(harness, 'profile-1');
  await harness.context.loadContactProfile();
  checkOfflineFields(harness);
  return harness;
}

async function optIn(harness) {
  harness.elements.get('offline-opt-in').checked = true;
  await harness.context.setOfflineOptIn();
}

async function optOut(harness) {
  harness.elements.get('offline-opt-in').checked = false;
  await harness.context.setOfflineOptIn();
}

// Connect, opt in for profile-1, and save its reviewed first/last names.
async function optedInProfileOne(options = {}) {
  const localStore = {};
  const harness = await connectedPanel(localStore, options);
  await optIn(harness);
  await harness.context.saveOfflineFieldCache();
  const record = localStore[OPT_KEY];
  assert.equal(record.profile_id, 'profile-1');
  assert.deepEqual(offlineCacheKeys(localStore), [cacheKeyOf(record.opt_in_id)]);
  return { harness, localStore };
}

test('a fresh opt-in never carries over a cache from an earlier opt-in', async () => {
  const { harness, localStore } = await optedInProfileOne();
  const first = localStore[OPT_KEY].opt_in_id;
  await optOut(harness);
  await optIn(harness);
  assert.notEqual(localStore[OPT_KEY].opt_in_id, first);
  assert.deepEqual(offlineCacheKeys(localStore), []);
  await harness.context.loadOfflineFieldCache();
  assert.match(harness.elements.get('offline-status').textContent, /no offline values/i);
});

test('an opt-out in another panel while a save is being written leaves no cache on disk', async () => {
  const localStore = {};
  let other;
  let raced = false;
  const saving = await connectedPanel(localStore, {
    beforeLocalSet: async values => {
      if (raced || !Object.keys(values).some(key => key.startsWith(CACHE_PREFIX))) return;
      raced = true;
      await optOut(other);
    },
  });
  other = await connectedPanel(localStore);
  await optIn(saving);
  await saving.context.saveOfflineFieldCache();
  assert.equal(raced, true);
  assert.equal(Object.hasOwn(localStore, OPT_KEY), false);
  assert.deepEqual(offlineCacheKeys(localStore), []);
  assert.match(saving.elements.get('offline-status').textContent, /turned off or restarted during the save/i);
  assert.doesNotMatch(saving.elements.get('offline-status').textContent, /^Saved/);
});

test('a newer opt-in and save in another panel during a pending save survive the stale cleanup', async () => {
  const localStore = {};
  let other;
  let raced = false;
  const saving = await connectedPanel(localStore, {
    beforeLocalSet: async values => {
      if (raced || !Object.keys(values).some(key => key.startsWith(CACHE_PREFIX))) return;
      raced = true;
      await optOut(other);
      await optIn(other);
      await other.context.saveOfflineFieldCache();
    },
  });
  other = await connectedPanel(localStore);
  await optIn(saving);
  const staleId = localStore[OPT_KEY].opt_in_id;
  await saving.context.saveOfflineFieldCache();
  const newer = localStore[OPT_KEY];
  assert.notEqual(newer.opt_in_id, staleId);
  assert.deepEqual(offlineCacheKeys(localStore), [cacheKeyOf(newer.opt_in_id)], 'only the newer cache remains');
  assert.equal(localStore[cacheKeyOf(newer.opt_in_id)].opt_in_id, newer.opt_in_id);

  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const reader = createHarness({ pageInputs: [given], localStore, taxonomy: sharedTaxonomy, now: OFFLINE_NOW + 60_000 });
  await settle();
  await reader.context.loadOfflineFieldCache();
  checkOfflineFields(reader);
  await reader.context.fillSelectedContactFields();
  assert.equal(given.value, 'Example');
});

test('Remove offline values deletes the current cache but keeps the opt-in', async () => {
  const { harness, localStore } = await optedInProfileOne();
  await harness.context.clearOfflineFieldCache();
  assert.deepEqual(offlineCacheKeys(localStore), []);
  assert.equal(localStore[OPT_KEY].profile_id, 'profile-1');
  legacyKeysAbsent(localStore);
});

test('a profile switch ends active offline fill; switching back still fills the bound profile', async () => {
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const { harness, localStore } = await optedInProfileOne({ pageInputs: [given] });
  const ownKey = cacheKeyOf(localStore[OPT_KEY].opt_in_id);
  await harness.context.loadOfflineFieldCache();
  assert.equal(harness.elements.get('autofill-fields').hidden, false);
  checkOfflineFields(harness);

  await selectProfile(harness, 'profile-2');
  assert.equal(harness.elements.get('autofill-fields').hidden, true);
  assert.equal(harness.elements.get('offline-opt-in').checked, false, 'the opt-in belongs to profile-1 only');
  await harness.context.fillSelectedContactFields();
  assert.equal(harness.calls.injection.length, 0);
  assert.equal(given.value, '');

  await harness.context.loadOfflineFieldCache();
  assert.match(harness.elements.get('offline-status').textContent, /not turned on/i);
  assert.equal(harness.elements.get('autofill-fields').hidden, true);
  assert.equal(harness.elements.get('profile-given-name').value, '');
  assert.deepEqual(offlineCacheKeys(localStore), [ownKey], 'another profile cannot consume or clear it');

  // Unaffected positive: the bound profile keeps working.
  await selectProfile(harness, 'profile-1');
  assert.equal(harness.elements.get('offline-opt-in').checked, true);
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  await harness.context.fillSelectedContactFields();
  assert.equal(given.value, 'Example');
  const writes = harness.calls.injection.filter(call => call.args).map(call => call.args[0]);
  assert.deepEqual(writes[0], { 'given-name': 'Example', 'family-name': 'Applicant' });
  assert.equal(JSON.stringify(writes).includes('Other'), false);
});

test('a profile switch while offline tab lookup is pending cancels the offline write', async () => {
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const tab = deferred();
  let lookups = 0;
  const { harness } = await optedInProfileOne({ pageInputs: [given],
    queryTabs: () => (++lookups === 1 ? tab.promise : Promise.resolve([{ id: 7, url: 'https://jobs.example.test/role?job=42' }])) });
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  const pending = harness.context.fillSelectedContactFields();
  await selectProfile(harness, 'profile-2');
  tab.resolve([{ id: 7, url: 'https://jobs.example.test/role?job=42' }]);
  await pending;
  assert.equal(harness.calls.injection.length, 0);
  assert.equal(given.value, '');
});

test('opting out ends active offline fill and removes every offline value', async () => {
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const { harness, localStore } = await optedInProfileOne({ pageInputs: [given] });
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  await optOut(harness);
  assert.equal(harness.elements.get('autofill-fields').hidden, true);
  assert.equal(Object.hasOwn(localStore, OPT_KEY), false);
  assert.deepEqual(offlineCacheKeys(localStore), []);
  checkOfflineFields(harness);
  await harness.context.fillSelectedContactFields();
  assert.equal(harness.calls.injection.length, 0);
  assert.equal(given.value, '');
});

test('an opt-out made elsewhere after loading stops the offline write before page access with values', async () => {
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const { harness, localStore } = await optedInProfileOne({ pageInputs: [given] });
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  delete localStore[OPT_KEY];
  await harness.context.fillSelectedContactFields();
  assert.equal(harness.calls.injection.some(call => call.args), false);
  assert.equal(given.value, '');
  assert.match(harness.elements.get('offline-status').textContent, /no longer available/i);
  assert.equal(harness.elements.get('autofill-fields').hidden, true);
});

test('an offline cache that expires after loading fills nothing', async () => {
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  let clock = OFFLINE_NOW;
  const { harness } = await optedInProfileOne({ pageInputs: [given], now: () => clock });
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  clock = OFFLINE_NOW + 86_400_001;
  await harness.context.fillSelectedContactFields();
  assert.equal(harness.calls.injection.some(call => call.args), false);
  assert.equal(given.value, '');
});

test('opting out during a post-fill rescan stops before revealed fields receive offline values', async () => {
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const family = pageInput({ autocomplete: 'family-name', label: 'Last name' });
  const inputs = [given];
  let store;
  given.dispatchEvent = function dispatch(event) {
    this.events.push(event.type);
    if (event.type === 'change' && !inputs.includes(family)) {
      inputs.push(family);
      delete store[OPT_KEY];
    }
  };
  const { harness, localStore } = await optedInProfileOne({ pageInputs: inputs });
  store = localStore;
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  await harness.context.fillSelectedContactFields();
  assert.equal(given.value, 'Example');
  assert.equal(family.value, '');
  assert.equal(harness.calls.injection.filter(call => call.args).length, 1);
  assert.match(harness.elements.get('offline-status').textContent, /rescanning stopped/i);
});

test('fields revealed after a fill are rescanned within the same document and safety rules', async () => {
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const family = pageInput({ autocomplete: 'family-name', label: 'Last name' });
  const conditionalSensitive = pageInput({ autocomplete: 'name', label: 'Name as shown on citizenship document' });
  const inputs = [given];
  given.dispatchEvent = function dispatch(event) {
    this.events.push(event.type);
    if (event.type === 'change' && !inputs.includes(family)) inputs.push(family, conditionalSensitive);
  };
  const harness = createHarness({ fetchResponse: nameProfileResponse(), pageInputs: inputs });
  await connectAndSelect(harness);
  await harness.context.loadContactProfile();
  for (const id of ['use-name', 'use-given-name', 'use-family-name']) harness.elements.get(id).checked = true;
  await harness.context.fillSelectedContactFields();
  assert.equal(given.value, 'Example');
  assert.equal(family.value, 'Applicant');
  assert.equal(conditionalSensitive.value, '');
  const writes = harness.calls.injection.filter(call => call.args);
  assert.equal(writes.length, 2);
  assert.deepEqual(Array.from(writes[1].target.documentIds), ['fixture-document-1']);
  assert.deepEqual(Object.keys(writes[1].args[0]).sort(), ['family-name', 'name']);
  assert.match(harness.elements.get('autofill-status').textContent, /Filled 2/);
  assert.match(harness.elements.get('autofill-status').textContent, /rescan/i);
});

test('rescanning stops when the active tab changes after the first fill', async () => {
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const family = pageInput({ autocomplete: 'family-name', label: 'Last name' });
  const inputs = [given];
  given.dispatchEvent = function dispatch(event) {
    this.events.push(event.type);
    if (event.type === 'change' && !inputs.includes(family)) inputs.push(family);
  };
  let queries = 0;
  const harness = createHarness({ fetchResponse: nameProfileResponse(), pageInputs: inputs,
    queryTabs: async () => [{ id: ++queries <= 2 ? 7 : 8, url: 'https://jobs.example.test/role?job=42' }] });
  await connectAndSelect(harness);
  await harness.context.loadContactProfile();
  for (const id of ['use-given-name', 'use-family-name']) harness.elements.get(id).checked = true;
  await harness.context.fillSelectedContactFields();
  assert.equal(given.value, 'Example');
  assert.equal(family.value, '');
  assert.equal(harness.calls.injection.filter(call => call.args).length, 1);
});
