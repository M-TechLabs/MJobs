const test = require('node:test');
const assert = require('node:assert/strict');
const { webcrypto } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const core = require('../core.js');
const draftReview = require('../draft-review.js');
const { createHash } = require('node:crypto');

const script = fs.readFileSync(path.join(__dirname, '..', 'sidepanel.js'), 'utf8');

function createHarness({ fetchResponse, description = '<p>Build durable services</p><script>hidden token</script>', pageInputs = [], queryTabs, beforeInjection, localStore, taxonomy, now, beforeLocalSet,
  indexedDB, incognitoContext = false, stickyLocalKeys = [] } = {}) {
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
    'draft-review-button', 'draft-review-status', 'draft-review-result', 'draft-review-before', 'draft-review-after', 'draft-review-diff', 'draft-review-facts',
    'resume-edit-load-button', 'resume-edit-status', 'resume-edit-fields', 'resume-template-select',
    'resume-sections', 'resume-preview-button', 'resume-preview-status', 'resume-preview-result',
    'resume-preview-before', 'resume-preview-after', 'resume-preview-diff', 'resume-preview-facts',
    'resume-edit-reviewed', 'resume-save-button', 'resume-save-status',
    'cover-preview-button', 'cover-status', 'cover-result', 'cover-before', 'cover-after',
    'cover-diff', 'cover-facts', 'cover-claims', 'cover-baseline-note', 'cover-style', 'cover-length',
    'cover-editor', 'cover-edit-preview-button', 'cover-edit-status',
    'offline-opt-in', 'offline-save-button', 'offline-load-button', 'offline-clear-button', 'offline-status',
  ]) {
    elements.set(id, {
      id,
      value: id === 'backend-origin' ? 'http://127.0.0.1:8000'
        : id === 'cover-style' ? 'professional' : id === 'cover-length' ? 'normal' : '',
      checked: false,
      textContent: '',
      disabled: false,
      hidden: ['capture-fields', 'autofill-fields', 'draft-review-result', 'resume-edit-fields',
        'resume-preview-result', 'cover-result'].includes(id),
      children: [],
      listeners: {},
      addEventListener(type, callback) { this.listeners[type] = callback; },
      append(child) { this.children.push(child); },
      replaceChildren() { this.children = []; this.value = ''; },
    });
  }
  const createElement = tagName => {
    let idValue = '';
    const element = {
      tagName: String(tagName).toUpperCase(),
      value: '', checked: false, disabled: false, hidden: false, textContent: '',
      className: '', children: [], listeners: {}, attributes: {},
      addEventListener(type, callback) { this.listeners[type] = callback; },
      setAttribute(name, value) { this.attributes[name] = String(value); },
      append(...children) { this.children.push(...children); },
      appendChild(child) { this.children.push(child); return child; },
      replaceChildren(...children) { this.children = [...children]; },
    };
    Object.defineProperty(element, 'id', {
      get() { return idValue; },
      set(value) {
        idValue = String(value);
        if (idValue) elements.set(idValue, element);
      },
    });
    return element;
  };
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
    window: { MJobsCompanionCore: core, MJobsCompanionDraftReview: draftReview, MJobsSemanticTaxonomy: taxonomy },
    Date: now === undefined ? Date : { now: typeof now === 'function' ? now : () => now },
    setTimeout: (callback) => setImmediate(callback),
    document: { getElementById: id => elements.get(id), createElement },
    chrome: {
      permissions: { request: async value => { calls.permission.push(value); return true; } },
      // Regular, non-private window unless a test says otherwise.
      extension: { inIncognitoContext: incognitoContext },
      tabs: { query: queryTabs || (async () => [{ id: 7, url: 'https://jobs.example.test/role?job=42', incognito: false }]) },
      scripting: { executeScript: async value => {
        calls.injection.push(value);
        if (beforeInjection) await beforeInjection(value, pageContext, calls.injection.length);
        const args = JSON.stringify(value.args || []);
        return [{ frameId: 0, documentId: 'fixture-document-1', result: vm.runInNewContext(`(${value.func.toString()})(...${args})`, pageContext) }];
      } },
      storage: {
        local: localStore ? {
          // Like chrome.storage.local.get: null returns every stored item, and a
          // key or array of keys returns only those present.
          get: async key => (key === null ? { ...localStore }
            : Object.fromEntries([].concat(key).filter(name => Object.hasOwn(localStore, name))
              .map(name => [name, localStore[name]]))),
          set: async values => {
            // Lets a test interleave another panel before this write lands.
            if (beforeLocalSet) await beforeLocalSet(values);
            Object.assign(localStore, values);
          },
          // stickyLocalKeys simulates a removal that has not taken effect yet.
          remove: async keys => { for (const key of [].concat(keys)) if (!stickyLocalKeys.includes(key)) delete localStore[key]; },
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
    indexedDB,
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
  queries = 0; // count only the fill's own tab lookups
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

// Synthetic IndexedDB for the extension-origin consent store. One database is
// shared by every panel built with it. Transactions run one at a time in
// creation order, and writes apply only when a transaction commits. The
// test-only hooks pause a transaction before commit or make its commit fail;
// production code has no such switches.
function createFakeIndexedDB({ beforeCommit, failCommit } = {}) {
  const data = new Map();
  const log = [];
  const counters = { created: 0 };
  const DELETE = Symbol('delete');
  const clone = value => (value === undefined ? undefined : structuredClone(value));
  const tick = () => new Promise(resolve => setImmediate(resolve));
  let tail = Promise.resolve();
  const db = {
    objectStoreNames: { contains: () => true },
    createObjectStore() {},
    close() {},
    transaction(_name, mode, options) {
      counters.created += 1;
      const tx = { mode, durability: (options && options.durability) || 'default', error: null, oncomplete: null, onabort: null };
      const queue = [];
      const writes = new Map();
      let aborted = false;
      let finished = false;
      const view = key => (writes.has(key) ? (writes.get(key) === DELETE ? undefined : writes.get(key)) : data.get(key));
      const enqueue = run => {
        if (finished) throw new Error('TransactionInactiveError');
        const request = { result: undefined, onsuccess: null };
        queue.push(() => { run(request); if (request.onsuccess) request.onsuccess(); });
        return request;
      };
      const writable = () => { if (mode !== 'readwrite') throw new Error('ReadOnlyError'); };
      tx.abort = () => { if (finished) throw new Error('InvalidStateError'); aborted = true; };
      tx.objectStore = () => ({
        get: key => enqueue(request => { request.result = clone(view(key)); }),
        put: (value, key) => { writable(); return enqueue(() => writes.set(key, clone(value))); },
        delete: key => { writable(); return enqueue(() => writes.set(key, DELETE)); },
      });
      tail = tail.then(async () => {
        await tick();
        while (queue.length && !aborted) { queue.shift()(); await tick(); }
        if (!aborted && beforeCommit) await beforeCommit(tx, writes);
        const failed = !aborted && !!failCommit && failCommit(tx, writes);
        finished = true;
        const entry = { mode, durability: tx.durability, keys: [...writes.keys()] };
        if (aborted || failed) {
          tx.error = new Error('AbortError');
          log.push({ ...entry, committed: false });
          if (tx.onabort) tx.onabort();
          return;
        }
        for (const [key, value] of writes) { if (value === DELETE) data.delete(key); else data.set(key, value); }
        log.push({ ...entry, committed: true });
        if (tx.oncomplete) tx.oncomplete();
      });
      return tx;
    },
  };
  return {
    data, log, counters,
    open() {
      const request = { result: undefined };
      setImmediate(() => {
        request.result = db;
        if (request.onupgradeneeded) request.onupgradeneeded();
        if (request.onsuccess) request.onsuccess();
      });
      return request;
    },
  };
}

async function settle(rounds = 40) {
  for (let round = 0; round < rounds; round += 1) await new Promise(resolve => setImmediate(resolve));
}

const DAY_MS = sharedTaxonomy.offline_policy.max_age_seconds * 1000;
const REGULAR_TAB = { id: 7, url: 'https://jobs.example.test/role?job=42', incognito: false };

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

const offlineStatusOf = harness => harness.elements.get('offline-status').textContent;
const valueWrites = harness => harness.calls.injection.filter(call => call.args);

// A connected panel with profile-1's contact values loaded and names selected.
async function connectedPanel(fake, localStore, options = {}) {
  const harness = createHarness({ fetchResponse: twoProfileResponse(), localStore, taxonomy: sharedTaxonomy,
    now: OFFLINE_NOW, indexedDB: fake, ...options });
  await settle();
  await harness.context.connect();
  await selectProfile(harness, 'profile-1');
  await harness.context.loadContactProfile();
  checkOfflineFields(harness);
  await settle();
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

async function optedInAndSaved(fake, localStore, options = {}) {
  const harness = await connectedPanel(fake, localStore, options);
  await optIn(harness);
  await harness.context.saveOfflineFieldCache();
  assert.match(offlineStatusOf(harness), /^Saved 2 reviewed name fields/);
  return harness;
}

// A disconnected panel that uses the remembered profile from shared settings.
async function readerPanel(fake, localStore, options = {}) {
  const harness = createHarness({ localStore, taxonomy: sharedTaxonomy, now: OFFLINE_NOW + 60_000, indexedDB: fake,
    fetchResponse: async () => { throw new Error('disconnected'); }, ...options });
  await settle();
  return harness;
}

test('opted-in reviewed name fields fill a page later from another, disconnected panel; nothing goes to chrome.storage', async () => {
  const fake = createFakeIndexedDB();
  const localStore = {};
  const online = await connectedPanel(fake, localStore, { fetchResponse: nameProfileResponse() });
  for (const id of ['use-name', 'use-email', 'use-tel', 'use-address-level2']) online.elements.get(id).checked = true;
  await online.context.saveOfflineFieldCache();
  assert.equal(fake.data.has('names'), false, 'saving without opt-in stores nothing');
  assert.match(offlineStatusOf(online), /opt in/i);

  await optIn(online);
  assert.equal(fake.data.get('consent').opted_in, true);
  assert.equal(fake.data.has('names'), false, 'a fresh opt-in starts empty');
  online.elements.get('profile-family-name').value = 'Edited Surname';
  await online.context.saveOfflineFieldCache();
  const names = fake.data.get('names');
  assert.deepEqual(names.cache.entries.map(entry => entry.field_id).sort(), ['first_name', 'full_name']);
  assert.equal(names.revision, fake.data.get('consent').revision);
  const stored = JSON.stringify([...fake.data.values()]) + JSON.stringify(localStore);
  for (const secret of ['applicant@example.test', '555-0100', 'Example City', 'Edited Surname']) {
    assert.equal(stored.includes(secret), false, secret);
  }
  assert.deepEqual(Object.keys(localStore).sort(), ['backendOrigin', 'profileId']);

  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const email = pageInput({ autocomplete: 'email', type: 'email', label: 'Email address' });
  const offline = await readerPanel(fake, localStore, { pageInputs: [given, email] });
  assert.equal(offline.elements.get('offline-opt-in').checked, true);
  await offline.context.loadOfflineFieldCache();
  assert.equal(offline.elements.get('profile-given-name').value, 'Example');
  offline.elements.get('use-given-name').checked = true;
  offline.elements.get('use-email').checked = true;
  offline.elements.get('profile-email').value = 'typed@example.test';
  offline.elements.get('profile-given-name').value = 'Tampered';
  await offline.context.fillSelectedContactFields();
  assert.equal(given.value, 'Example');
  assert.equal(email.value, '');
  assert.equal(JSON.stringify(offline.calls.injection).includes('typed@example.test'), false);
  assert.equal(offline.calls.fetch.length, 0);
});

test('a stale opt-in from a second panel cannot overwrite consent committed elsewhere', async () => {
  const fake = createFakeIndexedDB();
  const localStore = {};
  const second = await connectedPanel(fake, localStore);
  const first = await connectedPanel(fake, localStore);
  await optIn(first);
  const consent = fake.data.get('consent');
  await optIn(second);
  assert.match(offlineStatusOf(second), /changed in another panel/i);
  assert.deepEqual(fake.data.get('consent'), consent);
});

test('a save whose intent was captured before a durable opt-out stores nothing after it', async () => {
  const fake = createFakeIndexedDB();
  const localStore = {};
  const tab = deferred();
  let hold = false;
  const saver = await connectedPanel(fake, localStore, {
    queryTabs: () => (hold ? (hold = false, tab.promise) : Promise.resolve([REGULAR_TAB])) });
  await optIn(saver);
  const revoker = await connectedPanel(fake, localStore);
  hold = true;
  const pending = saver.context.saveOfflineFieldCache();
  await optOut(revoker);
  assert.equal(fake.data.get('consent').opted_in, false);
  tab.resolve([REGULAR_TAB]);
  await pending;
  assert.equal(fake.data.has('names'), false);
  assert.equal(fake.data.get('consent').opted_in, false);
  assert.match(offlineStatusOf(saver), /Nothing was stored/);
});

test('a save queued before an opt-out commits first and is deleted by the strict revocation', async () => {
  const fake = createFakeIndexedDB();
  const localStore = {};
  const saver = await connectedPanel(fake, localStore);
  await optIn(saver);
  const revoker = await connectedPanel(fake, localStore);
  const before = fake.counters.created;
  const pending = saver.context.saveOfflineFieldCache();
  await waitUntil(() => fake.counters.created > before);
  await optOut(revoker);
  await pending;
  assert.equal(fake.data.has('names'), false);
  assert.equal(fake.data.get('consent').opted_in, false);
  const revocation = fake.log.find(entry => entry.committed && entry.durability === 'strict' && entry.keys.includes('consent'));
  assert.ok(revocation, 'the opt-out requested strict durability');
  assert.deepEqual(revocation.keys.sort(), ['consent', 'names']);
  assert.match(offlineStatusOf(revoker), /off\. Offline names were deleted/);
});

test('a stale opt-out retry cannot revoke a newer explicit opt-in, and its own panel stays off', async () => {
  const fake = createFakeIndexedDB();
  const localStore = {};
  const stale = await connectedPanel(fake, localStore);
  const active = await connectedPanel(fake, localStore);
  await optIn(active);
  await stale.context.loadOfflineFieldCache(); // refreshes the stale panel's view to the first generation
  await optOut(active);
  await optIn(active);
  await active.context.saveOfflineFieldCache();
  const newer = fake.data.get('consent');
  await optOut(stale);
  assert.match(offlineStatusOf(stale), /newer offline opt-in was made in another panel/i);
  assert.deepEqual(fake.data.get('consent'), newer);
  assert.equal(fake.data.get('names').generation, newer.generation);
  await stale.context.loadOfflineFieldCache();
  assert.match(offlineStatusOf(stale), /off in this panel/i);
  assert.equal(stale.elements.get('autofill-fields').hidden, true);
});

test('expired names are removed when nothing newer was saved', async () => {
  const fake = createFakeIndexedDB();
  const localStore = {};
  let clock = OFFLINE_NOW;
  await optedInAndSaved(fake, localStore, { now: () => clock });
  const revision = fake.data.get('consent').revision;
  clock = OFFLINE_NOW + DAY_MS + 1;
  const reader = await readerPanel(fake, localStore, { now: () => clock });
  await reader.context.loadOfflineFieldCache();
  assert.match(offlineStatusOf(reader), /expired\. Nothing was filled\. They were removed/);
  assert.equal(fake.data.has('names'), false);
  assert.equal(fake.data.get('consent').revision, revision + 1);
  assert.equal(fake.data.get('consent').opted_in, true);
});

test('expiry cleanup never removes a fresh save committed meanwhile by another panel', async () => {
  let clock = OFFLINE_NOW;
  let armed = false;
  let saver;
  let fresh;
  const fake = createFakeIndexedDB({
    beforeCommit: async tx => {
      if (!armed || tx.mode !== 'readonly') return;
      armed = false;
      const before = fake.counters.created;
      fresh = saver.context.saveOfflineFieldCache();
      await waitUntil(() => fake.counters.created > before);
    },
  });
  const localStore = {};
  saver = await optedInAndSaved(fake, localStore, { now: () => clock });
  const oldWrite = fake.data.get('names').write_id;
  clock = OFFLINE_NOW + DAY_MS + 1;
  const reader = await readerPanel(fake, localStore, { now: () => clock });
  armed = true;
  await reader.context.loadOfflineFieldCache();
  await fresh;
  assert.match(offlineStatusOf(reader), /expired.*Newer offline values were saved meanwhile and were kept/);
  const kept = fake.data.get('names');
  assert.notEqual(kept.write_id, oldWrite);
  assert.equal(kept.revision, fake.data.get('consent').revision);
  await reader.context.loadOfflineFieldCache();
  assert.equal(reader.elements.get('autofill-fields').hidden, false);
  assert.equal(reader.elements.get('profile-given-name').value, 'Example');
});

test('Remove keeps the opt-in and never removes a newer save from another panel', async () => {
  const fake = createFakeIndexedDB();
  const localStore = {};
  const saver = await optedInAndSaved(fake, localStore);
  const remover = await readerPanel(fake, localStore);
  await remover.context.loadOfflineFieldCache();
  assert.equal(remover.elements.get('autofill-fields').hidden, false);
  await saver.context.saveOfflineFieldCache();
  const newer = fake.data.get('names');
  await remover.context.clearOfflineFieldCache();
  assert.equal(remover.elements.get('autofill-fields').hidden, true);
  assert.match(offlineStatusOf(remover), /changed in another panel.*Nothing was removed/);
  assert.deepEqual(fake.data.get('names'), newer);

  await remover.context.loadOfflineFieldCache();
  const revision = fake.data.get('consent').revision;
  await remover.context.clearOfflineFieldCache();
  assert.match(offlineStatusOf(remover), /removed from this device\. Your offline opt-in is unchanged/);
  assert.equal(fake.data.has('names'), false);
  assert.equal(fake.data.get('consent').opted_in, true);
  assert.equal(fake.data.get('consent').revision, revision + 1);
});

test('a save captured before a committed Remove stores nothing', async () => {
  const fake = createFakeIndexedDB();
  const localStore = {};
  const saver = await optedInAndSaved(fake, localStore);
  const remover = await readerPanel(fake, localStore);
  await remover.context.clearOfflineFieldCache();
  assert.equal(fake.data.has('names'), false);
  await saver.context.saveOfflineFieldCache();
  assert.match(offlineStatusOf(saver), /Nothing was stored/);
  assert.equal(fake.data.has('names'), false);
});

test('a delayed opt-in completion cannot clear a newer local opt-out', async () => {
  const gate = deferred();
  let hold = false;
  const fake = createFakeIndexedDB({
    beforeCommit: async (tx, writes) => {
      const consent = writes.get('consent');
      if (hold && tx.mode === 'readwrite' && consent && consent.opted_in === true) { hold = false; await gate.promise; }
    },
  });
  const harness = await connectedPanel(fake, {});
  hold = true;
  harness.elements.get('offline-opt-in').checked = true;
  const enabling = harness.context.setOfflineOptIn();
  await waitUntil(() => !hold);
  harness.elements.get('offline-opt-in').checked = false;
  const disabling = harness.context.setOfflineOptIn();
  gate.resolve();
  await Promise.all([enabling, disabling]);
  await settle();
  assert.equal(fake.data.get('consent').opted_in, false, 'the opt-out revoked the panel’s own pending generation');
  assert.equal(harness.elements.get('offline-opt-in').checked, false);
  await harness.context.loadOfflineFieldCache();
  assert.match(offlineStatusOf(harness), /off in this panel/i);
});

test('after an unconfirmed opt-out the panel stays fenced, and re-enabling starts a new empty generation', async () => {
  let failOptOut = false;
  const fake = createFakeIndexedDB({
    failCommit: (tx, writes) => failOptOut && tx.durability === 'strict'
      && !!writes.get('consent') && writes.get('consent').opted_in === false,
  });
  const localStore = {};
  const harness = await optedInAndSaved(fake, localStore);
  const oldGeneration = fake.data.get('consent').generation;
  await harness.context.loadOfflineFieldCache();
  failOptOut = true;
  await optOut(harness);
  failOptOut = false;
  assert.match(offlineStatusOf(harness), /off in this panel, but a durable opt-out and deletion .* could not be confirmed/);
  assert.equal(harness.elements.get('autofill-fields').hidden, true);
  assert.equal(fake.data.get('consent').opted_in, true, 'the durable store did not change');
  await harness.context.loadOfflineFieldCache();
  assert.match(offlineStatusOf(harness), /off in this panel/i);
  assert.equal(harness.elements.get('profile-given-name').value, '');

  await optIn(harness);
  assert.notEqual(fake.data.get('consent').generation, oldGeneration, 'ALREADY_ON was not accepted');
  assert.equal(fake.data.has('names'), false, 'old names are never reused');
  await harness.context.loadOfflineFieldCache();
  assert.match(offlineStatusOf(harness), /No offline values are saved/);
});

test('a failed save commit stores nothing, and a reloaded panel sees only committed state', async () => {
  let failSave = false;
  const fake = createFakeIndexedDB({ failCommit: (tx, writes) => failSave && writes.has('names') });
  const localStore = {};
  const harness = await connectedPanel(fake, localStore);
  await optIn(harness);
  failSave = true;
  await harness.context.saveOfflineFieldCache();
  assert.match(offlineStatusOf(harness), /could not be stored\. Nothing was saved/);
  assert.equal(fake.data.has('names'), false);
  const reloaded = await readerPanel(fake, localStore);
  await reloaded.context.loadOfflineFieldCache();
  assert.match(offlineStatusOf(reloaded), /No offline values are saved/);
});

test('legacy chrome.storage offline keys are never imported, are removed and read back, and settings stay', async () => {
  const legacy = {
    offlineOptIn: true, offlineFieldCache: { contract: 'x' }, offlineNameFillOptIn: { profile_id: 'profile-1' },
    'offlineNameFillCache:aaaaaaaa-1111-4111-8111-000000000001': { cache: {} },
  };
  const localStore = { backendOrigin: 'http://127.0.0.1:8000', profileId: 'profile-1', unrelated: 'keep', ...legacy };
  const fake = createFakeIndexedDB();
  const harness = await readerPanel(fake, localStore);
  assert.deepEqual(Object.keys(localStore).sort(), ['backendOrigin', 'profileId', 'unrelated']);
  assert.equal(harness.elements.get('offline-opt-in').checked, false);
  await harness.context.loadOfflineFieldCache();
  assert.match(offlineStatusOf(harness), /not turned on/i);

  const stickyStore = { profileId: 'profile-1', ...legacy };
  const pending = await readerPanel(createFakeIndexedDB(), stickyStore, { stickyLocalKeys: ['offlineFieldCache'] });
  assert.match(pending.elements.get('status').textContent, /pending deletion/);
  assert.deepEqual(Object.keys(stickyStore).sort(), ['offlineFieldCache', 'profileId']);
  await pending.context.loadOfflineFieldCache();
  assert.match(offlineStatusOf(pending), /not turned on/i, 'the pending legacy value is never used');
});

for (const [label, options] of [
  ['an active private tab', { queryTabs: async () => [{ ...REGULAR_TAB, incognito: true }] }],
  ['a split-mode private panel', { incognitoContext: true }],
  ['an active tab whose private state is unknown', { queryTabs: async () => [{ id: 7, url: REGULAR_TAB.url }] }],
]) {
  test(`offline use is refused for ${label} without reading the offline store`, async () => {
    const fake = createFakeIndexedDB();
    const email = blankEmail();
    const harness = await connectedPanel(fake, {}, { fetchResponse: contactResponse(), pageInputs: [email], ...options });
    await optIn(harness);
    assert.match(offlineStatusOf(harness), /not available in a private browser window/);
    assert.equal(harness.elements.get('offline-opt-in').checked, false);
    await harness.context.loadOfflineFieldCache();
    assert.match(offlineStatusOf(harness), /not available in a private browser window/);
    assert.equal(fake.counters.created, 0, 'no offline transaction was opened');
    // The ordinary online contact path is unchanged.
    await harness.context.loadContactProfile();
    harness.elements.get('use-email').checked = true;
    await harness.context.fillSelectedContactFields();
    assert.equal(email.value, 'applicant@example.test');
  });
}

test('offline values loaded in a regular tab are never written into a private tab', async () => {
  const fake = createFakeIndexedDB();
  let privateTab = false;
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const harness = await optedInAndSaved(fake, {}, { pageInputs: [given],
    queryTabs: async () => [{ ...REGULAR_TAB, incognito: privateTab }] });
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  privateTab = true;
  const before = harness.calls.injection.length;
  await harness.context.fillSelectedContactFields();
  assert.equal(harness.calls.injection.length, before, 'no page access at all');
  assert.equal(given.value, '');
  assert.match(offlineStatusOf(harness), /private browser window/);
});

test('a profile switch ends active offline fill; switching back still fills the bound profile', async () => {
  const fake = createFakeIndexedDB();
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const harness = await optedInAndSaved(fake, {}, { pageInputs: [given] });
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  await selectProfile(harness, 'profile-2');
  assert.equal(harness.elements.get('autofill-fields').hidden, true);
  assert.equal(harness.elements.get('offline-opt-in').checked, false, 'the opt-in belongs to profile-1 only');
  await harness.context.fillSelectedContactFields();
  assert.equal(valueWrites(harness).length, 0);
  await harness.context.loadOfflineFieldCache();
  assert.match(offlineStatusOf(harness), /not turned on/i);
  assert.equal(fake.data.get('names').profile_id, 'profile-1', 'another profile cannot consume or clear it');

  await selectProfile(harness, 'profile-1');
  assert.equal(harness.elements.get('offline-opt-in').checked, true);
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  await harness.context.fillSelectedContactFields();
  assert.equal(given.value, 'Example');
  const filledValues = Object.fromEntries(Object.entries(valueWrites(harness)[0].args[0]));
  assert.deepEqual(Object.keys(filledValues).sort(), ['family-name', 'given-name']);
  assert.deepEqual(filledValues, { 'given-name': 'Example', 'family-name': 'Applicant' });
});

test('a profile switch while offline tab lookup is pending cancels the offline write', async () => {
  const fake = createFakeIndexedDB();
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const tab = deferred();
  let hold = false;
  const harness = await optedInAndSaved(fake, {}, { pageInputs: [given],
    queryTabs: () => (hold ? (hold = false, tab.promise) : Promise.resolve([REGULAR_TAB])) });
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  hold = true;
  const pending = harness.context.fillSelectedContactFields();
  await selectProfile(harness, 'profile-2');
  tab.resolve([REGULAR_TAB]);
  await pending;
  assert.equal(harness.calls.injection.length, 0);
  assert.equal(given.value, '');
});

test('opting out in this panel ends loaded values and a pending fill before any await', async () => {
  const fake = createFakeIndexedDB();
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const tab = deferred();
  let hold = false;
  const harness = await optedInAndSaved(fake, {}, { pageInputs: [given],
    queryTabs: () => (hold ? (hold = false, tab.promise) : Promise.resolve([REGULAR_TAB])) });
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  hold = true;
  const filling = harness.context.fillSelectedContactFields();
  harness.elements.get('offline-opt-in').checked = false;
  const disabling = harness.context.setOfflineOptIn();
  assert.equal(harness.elements.get('autofill-fields').hidden, true, 'fenced synchronously');
  tab.resolve([REGULAR_TAB]);
  await Promise.all([filling, disabling]);
  assert.equal(harness.calls.injection.length, 0);
  assert.equal(given.value, '');
  assert.equal(fake.data.get('consent').opted_in, false);
  assert.equal(fake.data.has('names'), false);
});

test('an opt-out in another panel after loading stops the offline write before page access with values', async () => {
  const fake = createFakeIndexedDB();
  const localStore = {};
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const owner = await optedInAndSaved(fake, localStore);
  const filler = await readerPanel(fake, localStore, { pageInputs: [given] });
  await filler.context.loadOfflineFieldCache();
  checkOfflineFields(filler);
  await optOut(owner);
  await filler.context.fillSelectedContactFields();
  assert.equal(valueWrites(filler).length, 0);
  assert.equal(given.value, '');
  assert.match(offlineStatusOf(filler), /no longer available/i);
  assert.equal(filler.elements.get('autofill-fields').hidden, true);
});

test('offline values that expire after loading fill nothing', async () => {
  const fake = createFakeIndexedDB();
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  let clock = OFFLINE_NOW;
  const harness = await optedInAndSaved(fake, {}, { pageInputs: [given], now: () => clock });
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  clock = OFFLINE_NOW + DAY_MS + 1;
  await harness.context.fillSelectedContactFields();
  assert.equal(valueWrites(harness).length, 0);
  assert.equal(given.value, '');
});

test('a durable opt-out committed during a post-fill rescan stops before revealed fields receive offline values', async () => {
  const fake = createFakeIndexedDB();
  const given = pageInput({ autocomplete: 'given-name', label: 'First name' });
  const family = pageInput({ autocomplete: 'family-name', label: 'Last name' });
  const inputs = [given];
  given.dispatchEvent = function dispatch(event) {
    this.events.push(event.type);
    if (event.type === 'change' && !inputs.includes(family)) {
      inputs.push(family);
      // Stands in for another panel's committed opt-out.
      fake.data.delete('consent');
      fake.data.delete('names');
    }
  };
  const harness = await optedInAndSaved(fake, {}, { pageInputs: inputs });
  await harness.context.loadOfflineFieldCache();
  checkOfflineFields(harness);
  await harness.context.fillSelectedContactFields();
  assert.equal(given.value, 'Example');
  assert.equal(family.value, '');
  assert.equal(valueWrites(harness).length, 1);
  assert.match(offlineStatusOf(harness), /Rescanning stopped/);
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
  queries = 0; // count only the fill's own tab lookups
  await harness.context.fillSelectedContactFields();
  assert.equal(given.value, 'Example');
  assert.equal(family.value, '');
  assert.equal(harness.calls.injection.filter(call => call.args).length, 1);
});

// --- Draft review (MJ-REF-057) -------------------------------------------------
const JOB_FP = 'a'.repeat(64);
function reviewFixture({ jobs = [{ id: 'job-7', title: 'Systems Engineer', company: 'Example Employer' }], version = 2,
  factOverrides = {}, workspace } = {}) {
  const fact = { fact_id: 'fact-1', id: 'fact-1', kind: 'experience', source: 'resume_upload', text: 'Ran platforms',
    confidence: 92, verified: true, user_approved: true, ...factOverrides };
  const fingerprint = createHash('sha256').update(JSON.stringify({
    confidence: fact.confidence, fact_id: fact.fact_id, kind: fact.kind, source: fact.source,
    text: fact.text, user_approved: fact.user_approved, verified: fact.verified })).digest('hex');
  const seen = [];
  const preview = body => ({
    profile_id: 'profile-1', job_id: 'job-7', workspace_version: body.workspace_version,
    profile_version: 'pv-1', job_fingerprint: JOB_FP, template: { version: 'tv-1' },
    preview_text: `Saved text v${body.workspace_version}`, rendered_sections: [],
    source_refs: { facts: [{ fact_id: 'fact-1', source: fact.source, kind: fact.kind, profile_version: 'pv-1', fact_fingerprint: fingerprint }] },
    read_only: true, text_only: true, document_generated: false,
  });
  const fetchResponse = async (url, options = {}) => {
    const path = String(url);
    seen.push(`${options.method || 'GET'} ${path}`);
    const ok = body => ({ ok: true, status: 200, json: async () => body });
    if (path.endsWith('/profiles')) return ok({ profiles: [{ id: 'profile-1', name: 'Profile' }] });
    if (path.endsWith('/document-library')) return ok({ uploaded: [], generated: [] });
    if (path.includes('/jobs?')) return ok({ jobs });
    if (path.endsWith('/resume-workspace/templates')) return ok({ templates: [{ template_id: 'tpl', version: 'tv-1' }] });
    if (path.endsWith('/resume-workspace/revision-preview')) return ok(preview(JSON.parse(options.body)));
    if (path.endsWith('/resume-workspace')) return ok(workspace !== undefined ? workspace : { current: {
      version, profile_version: 'pv-1', job_fingerprint: JOB_FP, template_id: 'tpl' } });
    if (path === 'http://127.0.0.1:8000/profiles/profile-1') return ok({ id: 'profile-1', version: 'pv-1', facts: [fact] });
    throw new Error(`Unexpected request: ${options.method || 'GET'} ${path}`);
  };
  return { fetchResponse, seen };
}

// Real WebCrypto digests complete off the microtask queue, so poll on timers.
async function waitForPanel(condition) {
  for (let attempt = 0; attempt < 200; attempt += 1) {
    if (condition()) return;
    await new Promise(resolve => setTimeout(resolve, 5));
  }
  throw new Error('Timed out waiting for the draft review state.');
}

async function matchedHarness(fixture, options = {}) {
  const harness = createHarness({ fetchResponse: fixture.fetchResponse, ...options });
  await activate(harness, 'connect-button');
  harness.elements.get('profile-select').value = 'profile-1';
  await activate(harness, 'capture-button');
  await activate(harness, 'match-button');
  return harness;
}

test('draft review is disabled and silent until an exact canonical match, and never auto-runs', async () => {
  for (const jobs of [[], [
    { id: 'a', title: 'Systems Engineer', company: 'Example Employer' },
    { id: 'b', title: 'Systems Engineer', company: 'Example Employer' }]]) {
    const fixture = reviewFixture({ jobs });
    const harness = await matchedHarness(fixture);
    assert.equal(harness.elements.get('draft-review-button').disabled, true);
    harness.elements.get('draft-review-button').listeners.click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(fixture.seen.some(entry => entry.includes('resume-workspace')), false);
    assert.equal(harness.elements.get('draft-review-result').hidden, true);
  }
  const fixture = reviewFixture();
  const harness = await matchedHarness(fixture);
  assert.equal(harness.elements.get('draft-review-button').disabled, false);
  assert.equal(fixture.seen.some(entry => entry.includes('resume-workspace')), false, 'no review traffic before the click');
});

test('draft review shows saved revision N-1 versus N through the revision-preview route, read-only', async () => {
  const fixture = reviewFixture();
  const harness = await matchedHarness(fixture);
  await activate(harness, 'draft-review-button');
  await waitForPanel(() => harness.elements.get('draft-review-result').hidden === false);
  assert.equal(harness.elements.get('draft-review-before').textContent, 'Saved text v1');
  assert.equal(harness.elements.get('draft-review-after').textContent, 'Saved text v2');
  assert.equal(harness.elements.get('draft-review-diff').textContent, '− Saved text v1\n+ Saved text v2');
  assert.match(harness.elements.get('draft-review-facts').textContent, /1 approved fact/);
  const reviewCalls = fixture.seen.filter(entry => entry.includes('/jobs/job-7/'));
  assert.deepEqual(reviewCalls.filter(entry => entry.startsWith('POST')).length, 2);
  assert.equal(fixture.seen.some(entry => /^(PUT|DELETE|PATCH)/.test(entry)), false);
  assert.equal(fixture.seen.some(entry => entry.includes('/resume-workspace/preview')), false);
  assert.equal(harness.calls.injection.length, 1, 'review reads no page beyond the explicit capture');
});

test('draft review fails closed when a cited fact is no longer approved or has no workspace', async () => {
  const unapproved = reviewFixture({ factOverrides: { user_approved: false } });
  const blockedHarness = await matchedHarness(unapproved);
  await activate(blockedHarness, 'draft-review-button');
  await waitForPanel(() => /could not be verified/.test(blockedHarness.elements.get('draft-review-status').textContent));
  assert.equal(blockedHarness.elements.get('draft-review-result').hidden, true);
  assert.equal(blockedHarness.elements.get('draft-review-after').textContent, '');

  const empty = reviewFixture({ workspace: { current: null } });
  const emptyHarness = await matchedHarness(empty);
  await activate(emptyHarness, 'draft-review-button');
  await waitForPanel(() => /No saved resume workspace/.test(emptyHarness.elements.get('draft-review-status').textContent));
  assert.equal(empty.seen.some(entry => entry.startsWith('POST') && entry.includes('revision-preview')), false);
});

test('changing profile after review invalidates the displayed draft and disables the control', async () => {
  const fixture = reviewFixture();
  const harness = await matchedHarness(fixture);
  await activate(harness, 'draft-review-button');
  await waitForPanel(() => harness.elements.get('draft-review-result').hidden === false);
  harness.elements.get('profile-select').value = '';
  harness.elements.get('profile-select').listeners.change();
  assert.equal(harness.elements.get('draft-review-result').hidden, true);
  assert.equal(harness.elements.get('draft-review-after').textContent, '');
  assert.equal(harness.elements.get('draft-review-diff').textContent, '');
  assert.equal(harness.elements.get('draft-review-button').disabled, true);
});

test('a profile switch while the review is in flight discards the result', async () => {
  const fixture = reviewFixture();
  const harness = await matchedHarness(fixture);
  const original = fixture.fetchResponse;
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const slow = createHarness({ fetchResponse: async (url, options) => {
    if (String(url).endsWith('/resume-workspace/templates')) await gate;
    return original(url, options);
  } });
  await activate(slow, 'connect-button');
  slow.elements.get('profile-select').value = 'profile-1';
  await activate(slow, 'capture-button');
  await activate(slow, 'match-button');
  slow.elements.get('draft-review-button').listeners.click();
  await new Promise(resolve => setImmediate(resolve));
  slow.elements.get('profile-select').value = '';
  slow.elements.get('profile-select').listeners.change();
  release();
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.equal(slow.elements.get('draft-review-result').hidden, true);
  assert.equal(slow.elements.get('draft-review-after').textContent, '');
  assert.equal(harness.elements.get('draft-review-result').hidden, true);
});

// --- Cover letter review and resume draft editing (MJ-REF-057) ------------------
function tailoringFixture({ jobs = [{ id: 'job-7', title: 'Systems Engineer', company: 'Example Employer' }],
  currentVersion = 2, tamperCover = false, tamperResumePreview = false, tamperReadback = false } = {}) {
  const profileVersion = 'c'.repeat(64);
  const jobFingerprint = 'e'.repeat(64);
  const coverFingerprint = 'd'.repeat(64);
  const facts = [
    { fact_id: 'fact-sum', id: 'fact-sum', kind: 'summary', source: 'resume_upload',
      text: 'Ships reliable services', confidence: 92, verified: true, user_approved: true },
    { fact_id: 'fact-skill', id: 'fact-skill', kind: 'skill', source: 'resume_upload',
      text: 'TypeScript and Python', confidence: 90, verified: true, user_approved: true },
  ];
  const digest = text => createHash('sha256').update(text, 'utf8').digest('hex');
  const factFingerprint = row => digest(draftReview.canonicalJson({
    confidence: row.confidence, fact_id: row.fact_id, kind: row.kind,
    source: row.source, text: row.text, user_approved: row.user_approved, verified: row.verified,
  }));
  const factsById = new Map(facts.map(fact => [fact.fact_id, fact]));
  const initialSections = [
    { section_id: 'summary', visible: true, position: 0, fact_ids: ['fact-sum'] },
    { section_id: 'skill', visible: true, position: 1, fact_ids: ['fact-skill'] },
  ];
  const state = {
    current: currentVersion === null ? null : {
      id: 'rev-2', profile_id: 'profile-1', job_id: 'job-7', version: currentVersion,
      profile_version: profileVersion, job_fingerprint: jobFingerprint,
      template_id: 'verified-headings-v1', sections: initialSections,
      preview_fingerprint: '2'.repeat(64), created_at: '2026-12-24T00:00:00Z',
    },
    versions: [],
  };
  if (state.current) state.versions.push(state.current);
  const seen = [];
  const coverBodies = [];
  const previewBodies = [];
  const previewResponses = [];
  const putBodies = [];
  const coverReviewBodies = [];
  let savedCoverDocument = null;
  const applicationId = 'a'.repeat(64);
  const application = {
    id: applicationId, profile_id: 'profile-1', job_id: 'job-7',
    profile_version: profileVersion, document_version: 1, state: 'PREPARED',
  };
  const previewByFingerprint = new Map();
  const ok = body => ({ ok: true, status: 200, json: async () => body });
  const coverResponse = body => {
    const text = `Dear hiring manager (${body.style}, ${body.length}),\nI build reliable services with TypeScript and Python.`;
    const sourceFacts = facts.map(fact => ({
      fact_id: fact.fact_id, kind: fact.kind, source: fact.source, verified: !tamperCover || fact.fact_id !== 'fact-sum',
      user_approved: true, confidence: fact.confidence, sha256: factFingerprint(fact), matched_terms: ['TypeScript'],
    }));
    return {
      schema_version: 1, status: 'READY', preview_text: text,
      profile_id: 'profile-1', profile_version: body.expected_profile_version,
      job_id: 'job-7', job_fingerprint: body.expected_job_fingerprint,
      fact_ids: facts.map(fact => fact.fact_id), source_fact_ids: facts.map(fact => fact.fact_id),
      source_fact_fingerprints: Object.fromEntries(facts.map(fact => [fact.fact_id, factFingerprint(fact)])),
      source_facts: sourceFacts,
      matched_terms: Object.fromEntries(facts.map(fact => [fact.fact_id, ['TypeScript']])),
      responsibilities: ['Build reliable services'], skills: ['TypeScript', 'Python'],
      skill_strengths: { TypeScript: 'REQUIRED', Python: 'PREFERRED' },
      company_identity: 'SOURCE_LISTED', company_context: null,
      company_claims: [],
      company_context_evidence: { included: false }, company_context_caveat: '',
      job_evidence: {}, style: body.style, length: body.length,
      read_only: true, document_created: false,
    };
  };
  const revisionPreview = version => ({
    profile_id: 'profile-1', job_id: 'job-7', workspace_version: version,
    profile_version: profileVersion, job_fingerprint: jobFingerprint,
    template: { version: '1' }, preview_text: `Saved summary v${version}\nSaved skill v${version}`,
    rendered_sections: [],
    source_refs: { facts: facts.map(fact => ({
      fact_id: fact.fact_id, source: fact.source, kind: fact.kind,
      profile_version: profileVersion, fact_fingerprint: factFingerprint(fact),
    })) },
    read_only: true, text_only: true, document_generated: false,
  });
  const draftPreview = body => {
    const sections = body.sections.map((section, position) => ({
      section_id: section.section_id, visible: section.visible, position,
      fact_ids: [...section.fact_ids],
    }));
    const visibleIds = [];
    for (const section of sections) {
      if (!section.visible) continue;
      for (const factId of section.fact_ids) if (!visibleIds.includes(factId)) visibleIds.push(factId);
    }
    const refs = [];
    for (const section of sections) {
      if (!section.visible) continue;
      for (const factId of section.fact_ids) {
        const fact = factsById.get(factId);
        refs.push({
          fact_id: fact.fact_id, source: fact.source, kind: fact.kind,
          profile_version: profileVersion, fact_fingerprint: factFingerprint(fact),
        });
      }
    }
    const renderedText = sections.filter(section => section.visible)
      .map(section => `${section.section_id === 'skill' ? 'Skills' : 'Summary'}: ${section.fact_ids.map(id => factsById.get(id).text).join(' | ')}`)
      .join('\n');
    const material = {
      profile_id: 'profile-1', profile_version: profileVersion, job_id: 'job-7',
      job_fingerprint: jobFingerprint, template_id: body.template_id,
      template_version: body.expected_template_version, sections, rendered_text: renderedText,
      source_refs: { facts: refs },
    };
    const previewFingerprint = tamperResumePreview ? '0'.repeat(64) : digest(draftReview.canonicalJson(material));
    const response = {
      ...material, preview_fingerprint: previewFingerprint,
      rendered_sections: sections.filter(section => section.visible).map(section => ({
        section_id: section.section_id, heading: section.section_id,
        fact_ids: [...section.fact_ids],
        text: section.fact_ids.map(id => factsById.get(id).text).join('\n'),
      })),
      keyword_alignment: { matches: {}, unmatched: { skills: [], responsibilities: [] }, selected_fact_ids: visibleIds, analysis_only: true },
      read_only: true, text_only: true, ats_safe: true, document_generated: false,
      ...(body.expected_workspace_version !== undefined ? { base_workspace_version: body.expected_workspace_version } : {}),
    };
    previewResponses.push(response);
    previewByFingerprint.set(response.preview_fingerprint, response);
    return response;
  };
  const workspaceResponse = () => {
    if (tamperReadback && putBodies.length > 0) {
      const changed = state.versions.map((row, index) => index === state.versions.length - 1
        ? { ...row, preview_fingerprint: '0'.repeat(64) } : row);
      return ok({ profile_id: 'profile-1', job_id: 'job-7', current: changed.at(-1), versions: changed });
    }
    return ok({
      profile_id: 'profile-1', job_id: 'job-7',
      current: state.current, versions: state.versions,
    });
  };
  const fetchResponse = async (url, options = {}) => {
    const path = String(url);
    const method = options.method || 'GET';
    seen.push(`${method} ${path}`);
    if (path === 'http://127.0.0.1:8000/profiles') {
      return ok({ profiles: [{ id: 'profile-1', name: 'Profile' }] });
    }
    if (path.endsWith('/document-library')) return ok({ uploaded: [], generated: [] });
    if (path.includes('/jobs?')) return ok({ jobs });
    if (path === 'http://127.0.0.1:8000/jobs/job-7?profile_id=profile-1') {
      return ok({
        id: 'job-7', title: 'Systems Engineer', company: 'Example Employer',
        alignment_fingerprint: jobFingerprint,
        cover_letter_preview_fingerprint: coverFingerprint,
      });
    }
    if (path === 'http://127.0.0.1:8000/profiles/profile-1') {
      return ok({ id: 'profile-1', version: profileVersion, facts });
    }
    if (path.endsWith('/resume-workspace/templates')) {
      return ok({ templates: [{
        template_id: 'verified-headings-v1', version: '1', display_name: 'Classic',
        layout: { section_order: ['summary', 'experience', 'skill', 'education', 'certification', 'project'] },
      }] });
    }
    if (path.endsWith('/cover-letter-preview')) {
      const body = JSON.parse(options.body);
      coverBodies.push(body);
      return ok(coverResponse(body));
    }
    if (path.endsWith('/applications?profile_id=profile-1')) return ok({ applications: [application] });
    if (path.endsWith(`/applications/${applicationId}/documents`)) {
      return ok({ documents: savedCoverDocument ? [savedCoverDocument] : [] });
    }
    if (path.endsWith(`/applications/${applicationId}`)) return ok(application);
    if (path.endsWith('/cover-letter-reviews') && method === 'POST') {
      const body = JSON.parse(options.body);
      coverReviewBodies.push(body);
      const documentId = 'd'.repeat(64);
      const hashes = { docx: '1'.repeat(64), pdf: '2'.repeat(64), txt: digest(`${body.reviewed_text}\n`) };
      savedCoverDocument = {
        id: documentId, application_id: applicationId, profile_id: 'profile-1', job_id: 'job-7',
        profile_version: profileVersion, kind: 'cover-letter', version: 2,
        files: { docx: 'cover.docx', pdf: 'cover.pdf', txt: 'cover.txt' },
        sha256: hashes, preview_text: body.reviewed_text, missing_fact_ids: [],
        preview_error: null, avoid_list_error: null,
        generation_context: {
          review_status: 'APPROVED', base_document_version: 1,
          user_edited: true, edited_text_sha256: body.preview_sha256,
          profile_id: 'profile-1', profile_version: profileVersion, job_id: 'job-7',
          job_fingerprint: coverFingerprint, reviewed_preview_sha256: body.preview_sha256,
          approval_request_id: body.request_id, style: body.style, length: body.length,
        },
      };
      return ok({ application_id: applicationId, document_id: documentId,
        base_document_version: 1, version: 2, preview_sha256: body.preview_sha256,
        sha256: hashes, replayed: false });
    }
    if (path.endsWith('/resume-workspace/revision-preview')) {
      return ok(revisionPreview(JSON.parse(options.body).workspace_version));
    }
    if (path.endsWith('/resume-workspace/preview')) {
      const body = JSON.parse(options.body);
      previewBodies.push(body);
      return ok(draftPreview(body));
    }
    if (path.endsWith('/resume-workspace') && method === 'PUT') {
      const body = JSON.parse(options.body);
      putBodies.push(body);
      const version = (body.expected_version || 0) + 1;
      const preview = previewByFingerprint.get(body.preview_fingerprint);
      const row = {
        id: `rev-${version}`, profile_id: 'profile-1', job_id: 'job-7', version,
        profile_version: body.profile_version, job_fingerprint: body.job_fingerprint,
        template_id: body.template_id, sections: body.sections,
        preview_fingerprint: body.preview_fingerprint, request_id: body.request_id,
        rendered_text: preview ? preview.rendered_text : 'Saved preview',
        source_refs: preview ? preview.source_refs : { facts: [] },
        created_at: '2026-12-24T00:00:00Z',
      };
      state.current = row;
      state.versions.push(row);
      return ok({ workspace_revision: row, replayed: false });
    }
    if (path.endsWith('/resume-workspace')) return workspaceResponse();
    throw new Error(`Unexpected request: ${method} ${path}`);
  };
  return {
    fetchResponse, seen, coverBodies, previewBodies, previewResponses,
    putBodies, coverReviewBodies, state, profileVersion, jobFingerprint, coverFingerprint, facts,
  };
}

test('cover letter preview waits for an exact match, verifies facts, and shows before/after changes', async () => {
  const unmatched = tailoringFixture({ jobs: [] });
  const unmatchedHarness = await matchedHarness(unmatched);
  assert.equal(unmatchedHarness.elements.get('cover-preview-button').disabled, true);
  assert.equal(unmatchedHarness.elements.get('resume-edit-load-button').disabled, true);
  unmatchedHarness.elements.get('cover-preview-button').listeners.click();
  unmatchedHarness.elements.get('resume-edit-load-button').listeners.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(unmatched.seen.some(entry => entry.includes('cover-letter-preview') || entry.includes('resume-workspace')), false);

  const fixture = tailoringFixture();
  const localStore = {};
  const harness = await matchedHarness(fixture, { localStore });
  assert.equal(harness.elements.get('cover-preview-button').disabled, false);
  assert.equal(fixture.seen.some(entry => entry.includes('cover-letter-preview') || entry.includes('resume-workspace')), false);
  await activate(harness, 'cover-preview-button');
  await waitForPanel(() => harness.elements.get('cover-result').hidden === false);
  assert.match(harness.elements.get('cover-after').textContent, /professional/);
  assert.match(harness.elements.get('cover-facts').textContent, /fact-sum/);
  assert.match(harness.elements.get('cover-facts').textContent, /fact-skill/);
  assert.match(harness.elements.get('cover-facts').textContent, /2 approved facts verified/);
  assert.equal(harness.elements.get('cover-diff').textContent, 'No earlier preview to compare.');
  assert.match(harness.elements.get('cover-baseline-note').textContent, /First verified preview/);
  const firstText = harness.elements.get('cover-after').textContent;
  harness.elements.get('cover-editor').value = '';
  harness.elements.get('cover-edit-preview-button').listeners.click();
  assert.match(harness.elements.get('cover-edit-status').textContent, /could not be verified/);
  const editedText = `${firstText}\n\nI would welcome a conversation.`;
  harness.elements.get('cover-editor').value = editedText;
  harness.elements.get('cover-editor').listeners.input();
  await activate(harness, 'cover-edit-preview-button');
  assert.equal(harness.elements.get('cover-before').textContent, firstText);
  assert.match(harness.elements.get('cover-after').textContent, /welcome a conversation/);
  assert.match(harness.elements.get('cover-diff').textContent, /\+ I would welcome a conversation/);
  assert.match(harness.elements.get('cover-edit-status').textContent, /verified/);
  harness.elements.get('cover-style').value = 'warm';
  harness.elements.get('cover-length').value = 'concise';
  await activate(harness, 'cover-preview-button');
  await waitForPanel(() => harness.elements.get('cover-after').textContent.includes('(warm, concise)'));
  assert.equal(harness.elements.get('cover-before').textContent, editedText);
  assert.match(harness.elements.get('cover-after').textContent, /warm/);
  assert.match(harness.elements.get('cover-diff').textContent, /− /);
  assert.match(harness.elements.get('cover-diff').textContent, /\+ /);
  assert.match(harness.elements.get('cover-baseline-note').textContent, /professional, normal/);
  assert.deepEqual(fixture.coverBodies.map(body => [
    body.expected_profile_version, body.expected_job_fingerprint, body.style, body.length,
  ]), [
    [fixture.profileVersion, fixture.coverFingerprint, 'professional', 'normal'],
    [fixture.profileVersion, fixture.coverFingerprint, 'warm', 'concise'],
  ]);
  assert.equal(fixture.seen.some(entry => /^(PUT|DELETE|PATCH)/.test(entry)), false);
  assert.equal(fixture.seen.some(entry => entry.includes('cover-letter-reviews') || entry.includes('/applications')), false);
  assert.equal(harness.calls.injection.length, 1);
  assert.deepEqual(Object.keys(localStore).sort(), ['backendOrigin']);

  const tampered = tailoringFixture({ tamperCover: true });
  const tamperedHarness = await matchedHarness(tampered);
  await activate(tamperedHarness, 'cover-preview-button');
  await waitForPanel(() => /could not be verified/.test(tamperedHarness.elements.get('cover-status').textContent));
  assert.equal(tamperedHarness.elements.get('cover-result').hidden, true);
  assert.equal(tamperedHarness.elements.get('cover-after').textContent, '');
});

test('edited cover letter requires preview and explicit review, then saves exact text with durable readback', async () => {
  const fixture = tailoringFixture();
  const harness = await matchedHarness(fixture);
  await activate(harness, 'cover-preview-button');
  await waitForPanel(() => harness.elements.get('cover-result').hidden === false);
  const generated = harness.elements.get('cover-editor').value;
  const edited = `${generated}\n\nI would welcome the opportunity to contribute.`;
  harness.elements.get('cover-editor').value = edited;
  harness.elements.get('cover-editor').listeners.input();
  assert.equal(harness.elements.get('cover-edit-preview-button').disabled, false);
  await activate(harness, 'cover-edit-preview-button');
  assert.match(harness.elements.get('cover-diff').textContent, /\+ I would welcome the opportunity/);
  await activate(harness, 'cover-load-apps-button');
  await waitForPanel(() => harness.elements.get('cover-approval-fields').hidden === false);
  assert.equal(fixture.coverReviewBodies.length, 0);
  harness.elements.get('cover-reviewed').checked = true;
  harness.elements.get('cover-reviewed').listeners.change();
  await activate(harness, 'cover-save-button');
  await waitForPanel(() => /revision 2/.test(harness.elements.get('cover-save-status').textContent));
  assert.equal(fixture.coverReviewBodies.length, 1);
  assert.equal(fixture.coverReviewBodies[0].reviewed_text, edited);
  assert.equal(fixture.coverReviewBodies[0].preview_sha256,
    createHash('sha256').update(edited).digest('hex'));
  assert.match(harness.elements.get('cover-save-status').textContent, /Nothing was submitted/);
  assert.equal(harness.calls.injection.length, 1);
});

test('resume draft editor previews, reviews and saves a versioned revision with durable readback', async () => {
  const fixture = tailoringFixture();
  const localStore = {};
  const harness = await matchedHarness(fixture, { localStore });
  assert.equal(harness.elements.get('resume-edit-load-button').disabled, false);
  await activate(harness, 'resume-edit-load-button');
  await waitForPanel(() => harness.elements.get('resume-edit-fields').hidden === false);
  assert.equal(harness.elements.get('resume-template-select').value, 'verified-headings-v1');
  assert.equal(harness.elements.get('resume-section-visible-summary').checked, true);
  assert.equal(harness.elements.get('resume-fact-summary-fact-sum').checked, true);
  assert.equal(harness.elements.get('resume-fact-skill-fact-skill').checked, true);
  harness.elements.get('resume-section-up-skill').listeners.click();
  assert.equal(harness.elements.get('resume-section-up-skill').disabled, true);
  await activate(harness, 'resume-preview-button');
  await waitForPanel(() => harness.elements.get('resume-preview-result').hidden === false);
  assert.equal(harness.elements.get('resume-preview-before').textContent, 'Saved summary v2\nSaved skill v2');
  assert.equal(harness.elements.get('resume-preview-after').textContent,
    'Skills: TypeScript and Python\nSummary: Ships reliable services');
  assert.match(harness.elements.get('resume-preview-diff').textContent, /− Saved summary v2/);
  assert.match(harness.elements.get('resume-preview-diff').textContent, /\+ Skills: TypeScript and Python/);
  assert.match(harness.elements.get('resume-preview-facts').textContent, /2 approved facts verified/);
  assert.equal(harness.elements.get('resume-save-button').disabled, true);
  assert.equal(fixture.seen.some(entry => entry.startsWith('PUT')), false);
  assert.equal(fixture.previewBodies.length, 1);
  assert.equal(fixture.previewBodies[0].expected_workspace_version, 2);
  assert.equal(fixture.previewBodies[0].expected_profile_version, fixture.profileVersion);
  assert.equal(fixture.previewBodies[0].expected_job_fingerprint, fixture.jobFingerprint);
  assert.equal(fixture.previewBodies[0].expected_template_version, '1');
  assert.deepEqual(fixture.previewBodies[0].sections.map(section =>
    [section.section_id, section.visible, section.position]),
  [['skill', true, 0], ['summary', true, 1]]);
  harness.elements.get('resume-edit-reviewed').checked = true;
  harness.elements.get('resume-edit-reviewed').listeners.change();
  assert.equal(harness.elements.get('resume-save-button').disabled, false);
  await activate(harness, 'resume-save-button');
  await waitForPanel(() => /Saved reviewed resume revision 3/.test(harness.elements.get('resume-save-status').textContent));
  assert.equal(fixture.putBodies.length, 1);
  const put = fixture.putBodies[0];
  assert.equal(put.expected_version, 2);
  assert.equal(put.reviewed, true);
  assert.equal(put.template_id, 'verified-headings-v1');
  assert.equal(put.profile_version, fixture.profileVersion);
  assert.equal(put.job_fingerprint, fixture.jobFingerprint);
  assert.equal(put.preview_fingerprint, fixture.previewResponses.at(-1).preview_fingerprint);
  assert.match(put.request_id, /^[0-9a-f-]{36}$/i);
  assert.equal(fixture.state.current.version, 3);
  assert.equal(fixture.state.current.preview_fingerprint, put.preview_fingerprint);
  assert.equal(harness.calls.injection.length, 1);
  assert.deepEqual(Object.keys(localStore).sort(), ['backendOrigin']);
});

test('resume draft editor starts a first revision and rejects unconfirmed readback', async () => {
  const first = tailoringFixture({ currentVersion: null });
  const harness = await matchedHarness(first);
  await activate(harness, 'resume-edit-load-button');
  await waitForPanel(() => harness.elements.get('resume-edit-fields').hidden === false);
  assert.match(harness.elements.get('resume-edit-status').textContent, /first resume revision/);
  await activate(harness, 'resume-preview-button');
  await waitForPanel(() => harness.elements.get('resume-preview-result').hidden === false);
  assert.equal(first.previewBodies[0].expected_workspace_version, undefined);
  assert.equal(harness.elements.get('resume-preview-before').textContent, 'No previously saved resume revision.');
  assert.match(harness.elements.get('resume-preview-diff').textContent, /^\+ Summary: Ships reliable services/);
  harness.elements.get('resume-edit-reviewed').checked = true;
  harness.elements.get('resume-edit-reviewed').listeners.change();
  await activate(harness, 'resume-save-button');
  await waitForPanel(() => /Saved reviewed resume revision 1/.test(harness.elements.get('resume-save-status').textContent));
  assert.equal(first.putBodies[0].expected_version, null);
  assert.equal(first.state.current.version, 1);

  const tampered = tailoringFixture({ currentVersion: null, tamperReadback: true });
  const badHarness = await matchedHarness(tampered);
  await activate(badHarness, 'resume-edit-load-button');
  await waitForPanel(() => badHarness.elements.get('resume-edit-fields').hidden === false);
  await activate(badHarness, 'resume-preview-button');
  await waitForPanel(() => badHarness.elements.get('resume-preview-result').hidden === false);
  badHarness.elements.get('resume-edit-reviewed').checked = true;
  badHarness.elements.get('resume-edit-reviewed').listeners.change();
  await activate(badHarness, 'resume-save-button');
  await waitForPanel(() => /could not be confirmed/.test(badHarness.elements.get('resume-save-status').textContent));
  assert.equal(/Saved reviewed resume revision/.test(badHarness.elements.get('resume-save-status').textContent), false);
});

test('resume draft editor shows nothing when the edited preview or facts are tampered', async () => {
  const fixture = tailoringFixture({ tamperResumePreview: true });
  const harness = await matchedHarness(fixture);
  await activate(harness, 'resume-edit-load-button');
  await waitForPanel(() => harness.elements.get('resume-edit-fields').hidden === false);
  await activate(harness, 'resume-preview-button');
  await waitForPanel(() => /could not be verified/.test(harness.elements.get('resume-preview-status').textContent));
  assert.equal(harness.elements.get('resume-preview-result').hidden, true);
  assert.equal(harness.elements.get('resume-save-button').disabled, true);
  assert.equal(harness.elements.get('resume-preview-after').textContent, '');
  assert.equal(fixture.seen.some(entry => entry.startsWith('PUT')), false);
});
