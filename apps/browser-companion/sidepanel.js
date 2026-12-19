'use strict';

const core = window.MJobsCompanionCore;
const byId = id => document.getElementById(id);
const originInput = byId('backend-origin');
const connectButton = byId('connect-button');
const profileSelect = byId('profile-select');
const captureFields = byId('capture-fields');
const matchButton = byId('match-button');
const saveButton = byId('save-button');
const resolution = byId('resolution-result');
const status = byId('status');
const loadContactButton = byId('load-contact-button');
const autofillFields = byId('autofill-fields');
const fillContactButton = byId('fill-contact-button');
const autofillStatus = byId('autofill-status');
const offlineOptIn = byId('offline-opt-in');
const offlineSaveButton = byId('offline-save-button');
const offlineLoadButton = byId('offline-load-button');
const offlineClearButton = byId('offline-clear-button');
const offlineStatus = byId('offline-status');
const draftReviewButton = byId('draft-review-button');
const draftReviewStatus = byId('draft-review-status');
const draftReviewResult = byId('draft-review-result');
const MAX_RESCANS = 2;
const RESCAN_DELAY_MS = 250;

const CONTACT_FIELD_CONTROLS = [
  { token: 'name', input: 'profile-name', check: 'use-name', limit: 200 },
  { token: 'given-name', input: 'profile-given-name', check: 'use-given-name', limit: 200 },
  { token: 'additional-name', input: 'profile-additional-name', check: 'use-additional-name', limit: 200 },
  { token: 'family-name', input: 'profile-family-name', check: 'use-family-name', limit: 200 },
  { token: 'email', input: 'profile-email', check: 'use-email', limit: 320 },
  { token: 'tel', input: 'profile-tel', check: 'use-tel', limit: 64 },
  { token: 'address-line1', input: 'profile-address-line1', check: 'use-address-line1', limit: 250 },
  { token: 'address-line2', input: 'profile-address-line2', check: 'use-address-line2', limit: 250 },
  { token: 'address-level2', input: 'profile-address-level2', check: 'use-address-level2', limit: 100 },
  { token: 'address-level1', input: 'profile-address-level1', check: 'use-address-level1', limit: 100 },
  { token: 'postal-code', input: 'profile-postal-code', check: 'use-postal-code', limit: 32 },
  { token: 'country-name', input: 'profile-country-name', check: 'use-country-name', limit: 100 },
];

let backendOrigin = '';
let profiles = [];
let capture = null;
let captureRequestId = '';
let matchState = 'NOT_CHECKED';
let matchedJob = null;
let connectionRevision = 0;
let contactRevision = 0;
let contactScope = null;
let captureRevision = 0;
let loadedContactValues = null;
// Offline state is bound to one profile identity. offlineRevision changes on
// opt-in/opt-out, removal and profile change so in-flight offline work stops.
let offlineRevision = 0;
let profileListLoaded = false;
let rememberedProfileId = '';

function sharedTaxonomy() {
  return window.MJobsSemanticTaxonomy;
}

function setStatus(message) {
  status.textContent = message;
}

function selectedProfileId() {
  return profileSelect.value || '';
}

// The profile identity offline values may belong to: the selected profile once
// the MJobs profile list is loaded, otherwise the last profile the user chose.
function offlineProfileId() {
  const id = profileListLoaded ? selectedProfileId() : rememberedProfileId;
  return core.isProfileIdentity(id) ? id : '';
}

function resetContactReview() {
  contactRevision += 1;
  contactScope = null;
  loadedContactValues = null;
  autofillFields.hidden = true;
  fillContactButton.disabled = false;
  for (const field of CONTACT_FIELD_CONTROLS) {
    byId(field.input).value = '';
    byId(field.input).readOnly = false;
    byId(field.check).checked = false;
  }
  autofillStatus.textContent = 'Review each value and choose which fields to fill.';
}

function contactScopeIsCurrent(scope) {
  if (!scope || scope.revision !== contactRevision || scope.connection !== connectionRevision
      || scope.origin !== backendOrigin) return false;
  if (scope.offlineValues) {
    return scope.offlineRevision === offlineRevision && core.isProfileIdentity(scope.profileId)
      && scope.profileId === offlineProfileId();
  }
  return scope.profileId === selectedProfileId();
}

// ---- Offline consent authority -------------------------------------------
// One extension-origin IndexedDB store holds the offline consent record and
// the optional cached names. Nothing is imported from, or falls back to, older
// chrome.storage.local keys. Transactions are short, read only these records
// and never touch a web page.
const OFFLINE_DB_NAME = 'mjobs-offline-name-fill';
const OFFLINE_STORE = 'state';
let offlineDbPromise = null;
// The consent this panel last read; intents capture it when the user acts.
let offlineObserved = null;
// Local fences. They hold even when durable storage fails. offlineFenceEpoch
// changes synchronously on every opt-out and Remove, so a delayed opt-in
// completion can never clear a newer fence.
let localOfflineRevoked = false;
let localRemovedBinding = null;
let offlineFenceEpoch = 0;
// Generations this panel created; its own opt-out revokes them even if the
// opt-in completion has not been observed yet.
const ownOfflineGenerations = new Set();
// Only the newest consent read may update what the panel shows.
let offlineRefreshSeq = 0;

function openOfflineDb() {
  if (!offlineDbPromise) {
    offlineDbPromise = new Promise((resolve, reject) => {
      if (typeof indexedDB === 'undefined' || !indexedDB) {
        reject(new Error('Offline storage is unavailable.'));
        return;
      }
      const request = indexedDB.open(OFFLINE_DB_NAME, 1);
      request.onupgradeneeded = () => {
        const db = request.result;
        if (!db.objectStoreNames.contains(OFFLINE_STORE)) db.createObjectStore(OFFLINE_STORE);
      };
      request.onsuccess = () => {
        const db = request.result;
        db.onversionchange = () => { db.close(); offlineDbPromise = null; };
        resolve(db);
      };
      request.onerror = () => reject(request.error || new Error('Offline storage could not be opened.'));
      request.onblocked = () => reject(new Error('Offline storage is blocked.'));
    });
    offlineDbPromise.catch(() => { offlineDbPromise = null; });
  }
  return offlineDbPromise;
}

// Run one transaction: read consent and names, let decide() return a plan
// synchronously, apply its writes, and resolve only after the transaction
// commits. An abort or error rejects, so callers never report an uncommitted
// outcome as done.
async function runOfflineTransaction(mode, decide, durability) {
  const db = await openOfflineDb();
  return new Promise((resolve, reject) => {
    let tx;
    try {
      tx = durability ? db.transaction(OFFLINE_STORE, mode, { durability }) : db.transaction(OFFLINE_STORE, mode);
    } catch (error) {
      reject(error);
      return;
    }
    let plan = null;
    tx.oncomplete = () => (plan ? resolve(plan) : reject(new Error('The offline transaction had no outcome.')));
    tx.onabort = () => reject(tx.error || new Error('The offline transaction was aborted.'));
    const store = tx.objectStore(OFFLINE_STORE);
    const consentRequest = store.get('consent');
    const namesRequest = store.get('names');
    namesRequest.onsuccess = () => {
      try {
        const decided = decide({ consent: consentRequest.result, names: namesRequest.result });
        if (mode === 'readwrite') {
          if (decided.consent !== undefined) store.put(decided.consent, 'consent');
          if (decided.names === null) store.delete('names');
          else if (decided.names !== undefined) store.put(decided.names, 'names');
        }
        plan = decided;
      } catch {
        try { tx.abort(); } catch { /* already finished */ }
      }
    };
  });
}

async function readOfflineSnapshot() {
  const plan = await runOfflineTransaction('readonly', state => ({ outcome: 'SNAPSHOT', state }));
  return plan.state;
}

// Mutations: plan comes from core; revocation and deletions request strict
// durability. Resolves with the committed plan outcome.
async function commitOfflineChange(planFor, durability) {
  const plan = await runOfflineTransaction('readwrite', planFor, durability);
  return plan.outcome;
}

// Browser-owned private-mode signals; no new permission is needed.
// extension.inIncognitoContext is true only in split incognito mode, so the
// active tab's own incognito flag is also checked (see below).
function inPrivateContext() {
  return !!(typeof chrome !== 'undefined' && chrome.extension && chrome.extension.inIncognitoContext === true);
}

// Offline reads, display and changes run only when this panel's window has a
// regular active tab. A private tab or an unknown answer fails closed. This
// runs outside any transaction and reads no page.
async function offlineTargetIsRegular() {
  if (inPrivateContext()) return false;
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    return !!tab && tab.incognito === false && !inPrivateContext();
  } catch {
    return false;
  }
}

// Re-read the consent and names before each offline page write, outside any
// write: profile, consent, bound revision, record, expiry and values must
// all still match what this panel loaded.
async function offlineScopeStillValid(scope) {
  if (!scope.offlineValues) return true;
  if (inPrivateContext() || localOfflineRevoked) return false;
  let state;
  try {
    state = await readOfflineSnapshot();
  } catch {
    return false;
  }
  if (!contactScopeIsCurrent(scope) || localOfflineRevoked) return false;
  const resolved = core.resolveOfflineNames(state, scope.profileId, Date.now(), sharedTaxonomy());
  if (resolved.status !== 'AVAILABLE' || !resolved.binding) return false;
  const bound = scope.offlineBinding;
  if (!bound || resolved.binding.generation !== bound.generation || resolved.binding.revision !== bound.revision
      || resolved.binding.write_id !== bound.write_id || resolved.binding.profile_id !== bound.profile_id) return false;
  return Object.entries(scope.offlineValues).every(([token, value]) => resolved.values[token] === value)
    && Object.keys(resolved.values).length === Object.keys(scope.offlineValues).length;
}

function invalidateOfflineState() {
  offlineRevision += 1;
  if (contactScope && contactScope.offlineValues) resetContactReview();
}

// Remove exact legacy chrome.storage.local keys from earlier candidates and
// read them back. This is independent of offline consent and never imports
// them; settings and unrelated keys stay.
async function sweepLegacyOfflineStorage() {
  try {
    const items = await chrome.storage.local.get(null);
    const keys = core.legacyOfflineStorageKeys(items);
    if (!keys.length) return;
    await chrome.storage.local.remove(keys);
    const left = core.legacyOfflineStorageKeys(await chrome.storage.local.get(keys));
    if (left.length) setStatus('Older offline data from a previous companion version is still pending deletion. It will be removed again next time.');
  } catch {
    setStatus('Older offline data from a previous companion version is pending deletion; removal could not be confirmed.');
  }
}

function hostPattern(origin) {
  return `${new URL(origin).protocol}//${new URL(origin).hostname}/*`;
}

async function apiRequest(path, options = {}) {
  if (!backendOrigin) throw new Error('Connect to your local MJobs workspace first.');
  const response = await fetch(`${backendOrigin}${path}`, {
    ...options,
    credentials: 'omit',
    cache: 'no-store',
    redirect: 'error',
    headers: { ...(options.headers || {}) },
    signal: AbortSignal.timeout(8000),
  });
  if (!response.ok) throw new Error(`MJobs returned HTTP ${response.status}.`);
  return response.json();
}

async function loadProfiles(preferredProfileId = '', revision = connectionRevision) {
  const result = await apiRequest('/profiles');
  if (revision !== connectionRevision) return;
  profiles = Array.isArray(result.profiles) ? result.profiles : [];
  profileSelect.replaceChildren();
  const prompt = document.createElement('option');
  prompt.value = '';
  prompt.textContent = profiles.length ? 'Choose a career profile' : 'No profiles found';
  profileSelect.append(prompt);
  for (const profile of profiles) {
    if (!profile || typeof profile.id !== 'string') continue;
    const option = document.createElement('option');
    option.value = profile.id;
    option.textContent = typeof profile.name === 'string' ? profile.name : 'Career profile';
    profileSelect.append(option);
  }
  profileSelect.disabled = profiles.length === 0;
  loadContactButton.disabled = !profileSelect.value;
  if (profiles.some(profile => profile && profile.id === preferredProfileId)) {
    profileSelect.value = preferredProfileId;
  }
  profileListLoaded = true;
  void refreshOfflineOptInControl();
  loadContactButton.disabled = !profileSelect.value;
  if (profileSelect.value) await loadMaterials();
}

async function loadMaterials() {
  const profileId = selectedProfileId();
  const revision = connectionRevision;
  const summary = byId('materials-summary');
  summary.textContent = 'Loading the profile material summary…';
  if (!profileId) {
    summary.textContent = 'Choose a profile to check whether it has current materials.';
    return;
  }
  try {
    const result = await apiRequest(`/profiles/${encodeURIComponent(profileId)}/document-library`);
    if (revision !== connectionRevision || profileId !== selectedProfileId()) return;
    const uploaded = Array.isArray(result.uploaded) ? result.uploaded.length : 0;
    const generated = Array.isArray(result.generated) ? result.generated.length : 0;
    summary.textContent = `${uploaded} uploaded profile material${uploaded === 1 ? '' : 's'} and ${generated} generated application material${generated === 1 ? '' : 's'} available in MJobs. File contents stay in MJobs.`;
  } catch {
    if (revision !== connectionRevision || profileId !== selectedProfileId()) return;
    summary.textContent = 'Could not read the profile material summary. Open MJobs to review materials.';
  }
}

function pageCaptureFunction() {
  const maxText = 50000;
  const scripts = [...document.querySelectorAll('script[type="application/ld+json"]')].slice(0, 20);
  const queue = [];
  for (const script of scripts) {
    if (script.textContent && script.textContent.length <= 300000) {
      try { queue.push(JSON.parse(script.textContent)); } catch { /* Ignore invalid page metadata. */ }
    }
  }
  let posting = null;
  let visited = 0;
  while (queue.length && visited < 500 && !posting) {
    const item = queue.shift();
    visited += 1;
    if (Array.isArray(item)) {
      queue.push(...item.slice(0, 50));
      continue;
    }
    if (!item || typeof item !== 'object') continue;
    const types = Array.isArray(item['@type']) ? item['@type'] : [item['@type']];
    if (types.some(type => typeof type === 'string' && type.toLowerCase() === 'jobposting')) {
      posting = item;
      break;
    }
    if (item['@graph'] && typeof item['@graph'] === 'object') queue.push(item['@graph']);
  }
  const htmlEntityCharacters = { nbsp: ' ', amp: '&', lt: '<', gt: '>', quot: '"', '#39': "'" };
  const text = value => {
    if (typeof value !== 'string') return '';
    return value
      .replace(/<(script|style|noscript|template)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, ' ')
      .replace(/<[^>]{0,1000}>/g, ' ')
      .replace(/&(nbsp|amp|lt|gt|quot|#39);/gi, (_, entity) => htmlEntityCharacters[entity.toLowerCase()])
      .replace(/\s+/g, ' ')
      .trim()
      .slice(0, maxText);
  };
  const organization = posting && posting.hiringOrganization;
  const address = posting && posting.jobLocation && (Array.isArray(posting.jobLocation)
    ? posting.jobLocation[0] : posting.jobLocation);
  const postal = address && address.address;
  const locationText = postal && typeof postal === 'object'
    ? [postal.addressLocality, postal.addressRegion, postal.addressCountry]
      .filter(value => typeof value === 'string' && value.trim()).join(', ')
    : (typeof postal === 'string' ? postal : '');
  const selection = window.getSelection ? String(window.getSelection()).trim().slice(0, maxText) : '';
  const description = text(posting && posting.description) || selection;
  return {
    title: text(posting && posting.title) || text(document.querySelector('meta[property="og:title"]')?.content) || text(document.title),
    company: text(organization && organization.name),
    location: text(locationText),
    description,
    pageUrl: window.location.href,
    applicationUrl: '',
    extractionSource: posting ? 'JOBPOSTING_SCHEMA' : selection ? 'USER_SELECTED_TEXT' : 'PAGE_TITLE',
  };
}

function readCaptureForm() {
  return {
    ...capture,
    title: byId('job-title').value,
    company: byId('job-company').value,
    location: byId('job-location').value,
    description: byId('job-description').value,
    applicationUrl: byId('application-url').value,
  };
}

function resetDraftReview(message = 'Match this page to a saved job to enable review.') {
  draftReviewResult.hidden = true;
  for (const id of ['draft-review-before', 'draft-review-after', 'draft-review-facts']) byId(id).textContent = '';
  draftReviewButton.disabled = !(matchState === 'MATCH' && matchedJob && selectedProfileId());
  draftReviewStatus.textContent = message;
}

function invalidateMatch() {
  captureRevision += 1;
  matchState = 'NOT_CHECKED';
  matchedJob = null;
  resetDraftReview();
  matchButton.disabled = false;
  saveButton.disabled = true;
  saveButton.textContent = 'Save reviewed capture to MJobs';
  resolution.textContent = 'Review the captured fields, then check MJobs for an existing canonical job.';
}

function currentCaptureScope() {
  return { revision: captureRevision, connection: connectionRevision, origin: backendOrigin, profileId: selectedProfileId() };
}

function captureScopeIsCurrent(scope) {
  return scope.revision === captureRevision && scope.connection === connectionRevision
    && scope.origin === backendOrigin && scope.profileId === selectedProfileId();
}

function installCapture(captured) {
  capture = { ...captured, pageUrl: core.cleanPageUrl(captured.pageUrl) };
  captureRequestId = crypto.randomUUID();
  byId('job-title').value = capture.title;
  byId('job-company').value = capture.company;
  byId('job-location').value = capture.location;
  byId('job-description').value = capture.description;
  byId('application-url').value = capture.applicationUrl;
  byId('source-note').textContent = capture.extractionSource === 'JOBPOSTING_SCHEMA'
    ? 'Source: page JobPosting structured data. Review these untrusted values before saving.'
    : capture.extractionSource === 'USER_SELECTED_TEXT'
      ? 'Source: text you selected on the page. Review these untrusted values before saving.'
      : 'Only the page title was available. Enter the missing details yourself before saving.';
  captureFields.hidden = false;
  matchButton.disabled = false;
  invalidateMatch();
}

async function loadContactProfile() {
  const profileId = selectedProfileId();
  if (!profileId || !backendOrigin) {
    setStatus('Connect to MJobs and select a profile first.');
    return;
  }
  resetContactReview();
  const scope = { revision: contactRevision, connection: connectionRevision, origin: backendOrigin, profileId };
  loadContactButton.disabled = true;
  autofillStatus.textContent = 'Loading profile contact values for review…';
  try {
    const profile = await apiRequest(`/profiles/${encodeURIComponent(profileId)}`);
    if (!contactScopeIsCurrent(scope)) return;
    if (!profile || profile.id !== profileId) throw new Error('The profile response did not match the selection.');
    const values = core.createSafeAutofillValues(profile);
    for (const field of CONTACT_FIELD_CONTROLS) {
      byId(field.input).value = values[field.token] || '';
    }
    loadedContactValues = values;
    contactScope = scope;
    autofillFields.hidden = false;
    autofillStatus.textContent = 'Profile contact values loaded for review. Saved answers, career facts, and documents are ignored and are never filled.';
  } catch {
    if (contactScopeIsCurrent(scope)) {
      autofillStatus.textContent = 'Could not load this profile contact summary. No page fields were changed.';
    }
  } finally {
    if (contactScopeIsCurrent(scope)) loadContactButton.disabled = !selectedProfileId();
  }
}

function pageFillFunction(values, expectedUrl) {
  if (typeof expectedUrl !== 'string' || window.location.href !== expectedUrl
      || document.visibilityState === 'hidden') {
    return { filled: [], skipped: [], stalePage: true };
  }
  const allowedTokens = new Set([
    'name', 'given-name', 'additional-name', 'family-name', 'email', 'tel',
    'address-line1', 'address-line2', 'address-level2', 'address-level1',
    'postal-code', 'country-name',
  ]);
  const expectedTypes = { email: ['email', 'text'], tel: ['tel', 'text'] };
  const sensitivePrompt = /\b(?:race|racial|ethnic(?:ity| origin| background)?|religion|religious affiliation|faith tradition|sex|gender(?: identity)?|sexual orientation|disabilit\w*|disabled|veteran|military service|citizenship|citizen|national origin|age|date of birth|birth date|marital status|voluntary demographics?|demographic information|visa|sponsorship|sponsor|criminal|conviction|attestation|attest|certification|certify|salary|compensation|non.?comp(?:ete|etition)|conflicts? of interest|drug test|background check|minimum age|age requirement|self-identification|captcha|one.?time code|security code|mfa|consent)\b|work authorization|authorized to work|legally eligible to work|legally able to work|served in the armed forces/i;
  const filled = [];
  const skipped = [];
  for (const input of document.querySelectorAll('input[autocomplete]')) {
    const autocomplete = input.getAttribute('autocomplete');
    const tokens = typeof autocomplete === 'string' ? autocomplete.trim().toLowerCase().split(/\s+/) : [];
    const token = tokens[tokens.length - 1];
    if (!allowedTokens.has(token) || !Object.hasOwn(values, token) || typeof values[token] !== 'string') continue;
    const value = values[token].trim();
    if (!value) continue;
    if (input.tagName !== 'INPUT' || input.disabled || input.readOnly || String(input.type).toLowerCase() === 'hidden'
        || String(input.value || '').trim() || (typeof input.matches === 'function' && input.matches(':disabled'))
        || (input.closest && input.closest('[aria-hidden="true"], [inert]'))
        || (typeof input.getClientRects === 'function' && input.getClientRects().length === 0)) {
      skipped.push(token);
      continue;
    }
    const style = typeof window.getComputedStyle === 'function' ? window.getComputedStyle(input) : null;
    if (style && (style.visibility !== 'visible' || style.display === 'none' || style.opacity === '0')) {
      skipped.push(token);
      continue;
    }
    const inputType = String(input.type || 'text').toLowerCase();
    const supportedTypes = expectedTypes[token] || ['text'];
    if (!supportedTypes.includes(inputType)) {
      skipped.push(token);
      continue;
    }
    const labelParts = [input.getAttribute('aria-label')];
    for (const label of Array.from(input.labels || [])) labelParts.push(label.textContent);
    const labelledBy = input.getAttribute('aria-labelledby');
    if (labelledBy) {
      for (const id of labelledBy.split(/\s+/)) labelParts.push(document.getElementById(id)?.textContent);
    }
    const label = labelParts.filter(part => typeof part === 'string').join(' ').trim();
    const promptParts = [label, input.id, input.getAttribute('name')];
    const describedBy = input.getAttribute('aria-describedby');
    if (describedBy) {
      for (const id of describedBy.split(/\s+/)) promptParts.push(document.getElementById(id)?.textContent);
    }
    const fieldset = input.closest && input.closest('fieldset');
    promptParts.push(fieldset && fieldset.querySelector('legend')?.textContent);
    const prompt = promptParts.filter(part => typeof part === 'string').join(' ');
    if (!label || prompt.length > 4000 || sensitivePrompt.test(prompt)
        || /\b(?:emergency contact|references?|referee|supervisor|manager|spouse|parent|guardian|beneficiary|dependent)\b/i.test(prompt)
        || /\?|\b(?:are you|do you|have you|will you|would you|please indicate whether)\b/i.test(prompt)) {
      skipped.push(token);
      continue;
    }
    const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), 'value')?.set;
    if (setter) setter.call(input, value);
    else input.value = value;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
    filled.push(token);
  }
  return { filled, skipped };
}

async function fillSelectedContactFields() {
  const scope = contactScope;
  if (autofillFields.hidden || fillContactButton.disabled || !contactScopeIsCurrent(scope)) return;
  const values = {};
  for (const field of CONTACT_FIELD_CONTROLS) {
    if (!byId(field.check).checked) continue;
    // Offline values come only from the validated cache, never from edits.
    const source = scope.offlineValues ? scope.offlineValues[field.token] : byId(field.input).value;
    const value = typeof source === 'string' ? source.trim().slice(0, field.limit) : '';
    if (value) values[field.token] = value;
  }
  if (!Object.keys(values).length) {
    autofillStatus.textContent = 'Choose at least one non-empty contact value to fill.';
    return;
  }
  fillContactButton.disabled = true;
  autofillStatus.textContent = 'Filling selected values into blank standard contact fields…';
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!contactScopeIsCurrent(scope)) return;
    if (!tab || !Number.isInteger(tab.id) || !tab.url || !/^https?:\/\//i.test(tab.url)) {
      throw new Error('This browser page does not allow assisted fill.');
    }
    // Offline values are never used in a private window or on a private tab.
    if (scope.offlineValues && (tab.incognito !== false || inPrivateContext())) {
      offlineStatus.textContent = OFFLINE_MESSAGES.PRIVATE;
      autofillStatus.textContent = 'Nothing was filled.';
      return;
    }
    // Probe without contact data, then pin the write to that exact top-level
    // document. documentId/documentIds are available before our Chrome 114 floor.
    const probe = await chrome.scripting.executeScript({
      target: { tabId: tab.id, frameIds: [0] },
      world: 'ISOLATED',
      func: () => window.location.href,
    });
    if (!contactScopeIsCurrent(scope)) return;
    const page = probe && probe[0];
    if (!page || page.frameId !== 0 || typeof page.documentId !== 'string' || !page.documentId
        || page.result !== tab.url) throw new Error('The active page changed.');
    const [currentTab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!contactScopeIsCurrent(scope)) return;
    if (!currentTab || currentTab.id !== tab.id || currentTab.url !== tab.url) throw new Error('The active tab changed.');
    if (scope.offlineValues && !await offlineScopeStillValid(scope)) {
      if (contactScopeIsCurrent(scope)) invalidateOfflineState();
      offlineStatus.textContent = 'Offline values are no longer available for this profile. Nothing was filled.';
      return;
    }
    const result = await chrome.scripting.executeScript({
      target: { tabId: tab.id, documentIds: [page.documentId] },
      world: 'ISOLATED',
      func: pageFillFunction,
      args: [values, tab.url],
    });
    if (!contactScopeIsCurrent(scope)) return;
    const outcome = result && result[0] && result[0].result;
    if (!outcome || !Array.isArray(outcome.filled) || outcome.stalePage) throw new Error('The page did not return fill results.');
    const filled = new Set(outcome.filled);
    const handled = new Set([...outcome.filled, ...(Array.isArray(outcome.skipped) ? outcome.skipped : [])]);
    let rescans = 0;
    let revealed = 0;
    // A fill can reveal dependent fields. Rescan the same pinned document a
    // bounded number of times, only for selected values that had no input yet,
    // with the same blank-field and sensitive-prompt rules.
    while (filled.size && rescans < MAX_RESCANS) {
      const pending = {};
      for (const [token, value] of Object.entries(values)) if (!handled.has(token)) pending[token] = value;
      if (!Object.keys(pending).length) break;
      await new Promise(resolve => setTimeout(resolve, RESCAN_DELAY_MS));
      if (!contactScopeIsCurrent(scope)) return;
      const [rescanTab] = await chrome.tabs.query({ active: true, currentWindow: true });
      if (!contactScopeIsCurrent(scope)) return;
      if (!rescanTab || rescanTab.id !== tab.id || rescanTab.url !== tab.url
          || (scope.offlineValues && rescanTab.incognito !== false)) break;
      if (scope.offlineValues && !await offlineScopeStillValid(scope)) {
        if (contactScopeIsCurrent(scope)) invalidateOfflineState();
        offlineStatus.textContent = 'Offline values are no longer available for this profile. Rescanning stopped.';
        return;
      }
      const rescan = await chrome.scripting.executeScript({
        target: { tabId: tab.id, documentIds: [page.documentId] },
        world: 'ISOLATED',
        func: pageFillFunction,
        args: [pending, tab.url],
      });
      if (!contactScopeIsCurrent(scope)) return;
      rescans += 1;
      const next = rescan && rescan[0] && rescan[0].result;
      if (!next || !Array.isArray(next.filled) || next.stalePage) break;
      for (const token of next.filled) { filled.add(token); handled.add(token); revealed += 1; }
      for (const token of Array.isArray(next.skipped) ? next.skipped : []) handled.add(token);
      if (!next.filled.length) break;
    }
    const count = filled.size;
    const rescanNote = rescans
      ? ` Rescanned the page ${rescans} time${rescans === 1 ? '' : 's'} after filling; ${revealed} newly shown field${revealed === 1 ? ' was' : 's were'} filled.`
      : '';
    autofillStatus.textContent = count
      ? `Filled ${count} blank contact field${count === 1 ? '' : 's'}.${rescanNote} Review them on the page. The companion did not click any controls.`
      : 'No eligible blank fields were filled. Existing, unsupported, hidden, unlabeled, and sensitive fields stay unchanged.';
  } catch {
    if (contactScopeIsCurrent(scope)) autofillStatus.textContent = 'Assisted fill was unavailable or the page changed. Review the page before trying again.';
  } finally {
    if (contactScopeIsCurrent(scope)) fillContactButton.disabled = false;
  }
}

const OFFLINE_MESSAGES = {
  CONTRACT_UNAVAILABLE: 'Offline fill is unavailable: the shared field contract is not loaded. Use the built extension.',
  NO_PROFILE: 'Offline fill needs a selected MJobs profile. Connect once and choose your profile.',
  NOT_OPTED_IN: 'Offline fill is not turned on for this profile. Opt in first; nothing is cached until you do.',
  ABSENT: 'No offline values are saved. Connect to MJobs, load and review your profile, then save name fields for offline use.',
  EXPIRED: 'The offline values expired. Nothing was filled.',
  PROFILE_MISMATCH: 'Review required: the offline values belong to a different profile. Nothing was filled.',
  UNSAFE_CACHE: 'Review required: the offline values failed validation. Nothing was filled.',
  PRIVATE: 'Offline name fill is not available in a private browser window. Online contact fill is unchanged.',
  LOCALLY_OFF: 'Offline name fill is off in this panel. Opt in again here to use it.',
  UNREADABLE: 'Offline storage could not be read. Nothing was filled.',
};
const CLEANUP_SUFFIX = {
  CLEANED: ' They were removed.',
  NOTHING_TO_REMOVE: ' They were removed.',
  STALE: ' Newer offline values were saved meanwhile and were kept; load them again to review.',
  FAILED: ' Their removal could not be confirmed.',
};

// Read the durable consent, remember it for the next user intent, and show
// the opt-in only for the exact current profile, only in a regular window,
// and only if this panel has not been turned off locally. A read that a newer
// read or a local change overtook is discarded.
async function refreshOfflineOptInControl() {
  const ticket = ++offlineRefreshSeq;
  const revision = offlineRevision;
  if (!await offlineTargetIsRegular()) {
    if (ticket === offlineRefreshSeq) offlineOptIn.checked = false;
    return;
  }
  let state;
  try {
    state = await readOfflineSnapshot();
  } catch {
    return;
  }
  if (ticket !== offlineRefreshSeq || revision !== offlineRevision) return;
  offlineObserved = core.offlineConsentView(state);
  const profileId = offlineProfileId();
  offlineOptIn.checked = !localOfflineRevoked && !!profileId && offlineObserved.opted_in
    && offlineObserved.profile_id === profileId;
}

async function setOfflineOptIn() {
  if (!offlineOptIn.checked) {
    await turnOfflineOff();
    return;
  }
  invalidateOfflineState();
  const revision = offlineRevision;
  const fenceEpoch = offlineFenceEpoch;
  // After this panel's own opt-out or Remove, re-enabling needs a new
  // generation; the old consent and its names are never reused.
  const forceNewGeneration = localOfflineRevoked || localRemovedBinding !== null;
  const profileId = offlineProfileId();
  const observed = offlineObserved;
  if (!await offlineTargetIsRegular()) {
    if (revision === offlineRevision) {
      offlineOptIn.checked = false;
      offlineStatus.textContent = OFFLINE_MESSAGES.PRIVATE;
    }
    return;
  }
  if (revision !== offlineRevision) return;
  if (!core.isProfileIdentity(profileId)) {
    offlineOptIn.checked = false;
    offlineStatus.textContent = OFFLINE_MESSAGES.NO_PROFILE;
    return;
  }
  if (!observed) {
    offlineOptIn.checked = false;
    offlineStatus.textContent = 'Offline settings are still loading. Nothing was changed; try again.';
    void refreshOfflineOptInControl();
    return;
  }
  offlineStatus.textContent = 'Turning on offline name fill…';
  const generation = crypto.randomUUID();
  ownOfflineGenerations.add(generation);
  let outcome;
  try {
    // Bound to the consent revision this panel displayed; a new generation
    // always starts with no names.
    outcome = await commitOfflineChange(state => core.planOfflineOptIn(state,
      { profileId, observedRevision: observed.revision, forceNewGeneration }, { generation, nowMs: Date.now() }));
  } catch {
    if (revision === offlineRevision) {
      offlineOptIn.checked = false;
      offlineStatus.textContent = 'Offline name fill could not be turned on. Nothing was changed.';
    }
    return;
  }
  // Only a committed new generation, with no opt-out or Remove since this
  // click, clears this panel's local fences.
  if (outcome === 'OPTED_IN' && fenceEpoch === offlineFenceEpoch && revision === offlineRevision) {
    localOfflineRevoked = false;
    localRemovedBinding = null;
  }
  await refreshOfflineOptInControl();
  if (revision !== offlineRevision) return;
  offlineStatus.textContent = {
    OPTED_IN: 'Offline name fill is on for this profile. Only reviewed, unedited name fields you select are kept, for up to 24 hours.',
    ALREADY_ON: 'Offline name fill is already on for this profile.',
    STALE: 'Offline settings changed in another panel. Nothing was changed; check the setting and try again.',
  }[outcome] || 'Offline name fill was not turned on.';
}

async function turnOfflineOff() {
  // Fence this panel before any await: loaded values and any pending fill or
  // rescan end now, whatever happens to the durable change.
  localOfflineRevoked = true;
  offlineFenceEpoch += 1;
  invalidateOfflineState();
  const revision = offlineRevision;
  // Bound to what the user turned off: the displayed generation and any this
  // panel created, even if that opt-in has not completed yet.
  const generations = [...ownOfflineGenerations];
  if (offlineObserved && offlineObserved.opted_in) generations.push(offlineObserved.generation);
  if (!await offlineTargetIsRegular()) {
    if (revision === offlineRevision) {
      offlineStatus.textContent = 'Offline fill is off in this panel. Turn it off from a regular window to delete saved offline names.';
    }
    return;
  }
  offlineStatus.textContent = 'Turning off offline name fill…';
  let outcome;
  try {
    // Revocation and deletion of the current names commit together.
    outcome = await commitOfflineChange(state => core.planOfflineOptOut(state, { generations }, { nowMs: Date.now() }), 'strict');
  } catch {
    if (revision === offlineRevision) {
      offlineStatus.textContent = 'Offline fill is off in this panel, but a durable opt-out and deletion of offline names across panels could not be confirmed. Try again.';
    }
    await sweepLegacyOfflineStorage();
    return;
  }
  await refreshOfflineOptInControl();
  if (revision === offlineRevision) {
    offlineStatus.textContent = outcome === 'STALE_NEWER_CONSENT'
      ? 'A newer offline opt-in was made in another panel and was not changed. Offline fill stays off in this panel until you opt in here.'
      : 'Offline name fill is off. Offline names were deleted.';
  }
  await sweepLegacyOfflineStorage();
}

async function saveOfflineFieldCache() {
  const scope = contactScope;
  const revision = offlineRevision;
  if (inPrivateContext()) {
    offlineStatus.textContent = OFFLINE_MESSAGES.PRIVATE;
    return;
  }
  if (!contactScopeIsCurrent(scope) || scope.offlineValues || !loadedContactValues) {
    offlineStatus.textContent = 'Load and review profile contact details from MJobs before saving offline values.';
    return;
  }
  const profileId = scope.profileId;
  const observed = offlineObserved;
  if (localOfflineRevoked || !observed || !observed.opted_in || observed.profile_id !== profileId
      || profileId !== offlineProfileId() || !offlineOptIn.checked) {
    offlineStatus.textContent = 'Opt in to offline name fill for this profile before saving. Nothing was stored.';
    return;
  }
  const approved = {};
  for (const field of CONTACT_FIELD_CONTROLS) {
    // Only selected values still equal to the MJobs profile value count as verified.
    const value = byId(field.input).value.trim();
    if (byId(field.check).checked && value && value === loadedContactValues[field.token]) approved[field.token] = value;
  }
  const cache = core.createOfflineFieldCache(approved, sharedTaxonomy(), Date.now());
  if (!cache) {
    offlineStatus.textContent = 'No selected, unedited name field can be kept offline. Email, phone, address and sensitive fields are never cached.';
    return;
  }
  // The intent is bound to the consent generation and revision displayed.
  const intent = { profileId, generation: observed.generation, revision: observed.revision, cache };
  if (!await offlineTargetIsRegular()) {
    if (revision === offlineRevision) offlineStatus.textContent = OFFLINE_MESSAGES.PRIVATE;
    return;
  }
  if (!contactScopeIsCurrent(scope) || revision !== offlineRevision || localOfflineRevoked) return;
  offlineStatus.textContent = 'Saving reviewed name fields for offline use…';
  let outcome;
  try {
    outcome = await commitOfflineChange(state => core.planOfflineSave(state, intent,
      { writeId: crypto.randomUUID(), nowMs: Date.now() }));
  } catch {
    if (revision === offlineRevision) offlineStatus.textContent = 'Offline names could not be stored. Nothing was saved.';
    return;
  }
  await refreshOfflineOptInControl();
  if (revision !== offlineRevision) return;
  const count = cache.entries.length;
  offlineStatus.textContent = outcome === 'SAVED'
    ? `Saved ${count} reviewed name field${count === 1 ? '' : 's'} for offline use with this profile for up to 24 hours.`
    : 'Offline settings changed (opt-out, removal, expiry or another save) before this save. Nothing was stored; review and save again.';
}

function sameRecord(binding, fence) {
  return !!binding && !!fence && binding.generation === fence.generation && binding.revision === fence.revision;
}

async function loadOfflineFieldCache() {
  resetContactReview();
  const scope = {
    revision: contactRevision, connection: connectionRevision, origin: backendOrigin,
    profileId: offlineProfileId(), offlineRevision, offlineValues: {},
  };
  if (localOfflineRevoked) {
    offlineStatus.textContent = OFFLINE_MESSAGES.LOCALLY_OFF;
    return;
  }
  if (!await offlineTargetIsRegular()) {
    if (contactScopeIsCurrent(scope)) offlineStatus.textContent = OFFLINE_MESSAGES.PRIVATE;
    return;
  }
  if (!contactScopeIsCurrent(scope) || localOfflineRevoked) return;
  let state;
  try {
    state = await readOfflineSnapshot();
  } catch {
    if (contactScopeIsCurrent(scope)) offlineStatus.textContent = OFFLINE_MESSAGES.UNREADABLE;
    return;
  }
  if (!contactScopeIsCurrent(scope) || localOfflineRevoked) return;
  offlineRefreshSeq += 1;
  offlineObserved = core.offlineConsentView(state);
  const resolved = core.resolveOfflineNames(state, scope.profileId, Date.now(), sharedTaxonomy());
  if (resolved.status !== 'AVAILABLE') {
    if (['EXPIRED', 'UNSAFE_CACHE', 'PROFILE_MISMATCH'].includes(resolved.reason)) {
      // Remove only this exact record, bound to the revision it was read at.
      const bound = resolved.binding;
      const intent = bound ? { generation: bound.generation, revision: bound.revision, writeId: bound.write_id } : null;
      let outcome;
      try {
        outcome = await commitOfflineChange(current => core.planOfflineCleanup(current, intent, { nowMs: Date.now() }), 'strict');
      } catch {
        outcome = 'FAILED';
      }
      void refreshOfflineOptInControl();
      if (!contactScopeIsCurrent(scope)) return;
      offlineStatus.textContent = OFFLINE_MESSAGES[resolved.reason] + (CLEANUP_SUFFIX[outcome] || CLEANUP_SUFFIX.FAILED);
      return;
    }
    offlineStatus.textContent = OFFLINE_MESSAGES[resolved.reason] || OFFLINE_MESSAGES.UNSAFE_CACHE;
    return;
  }
  if (sameRecord(resolved.binding, localRemovedBinding)) {
    offlineStatus.textContent = 'These offline values were removed in this panel. Nothing was filled.';
    return;
  }
  for (const field of CONTACT_FIELD_CONTROLS) {
    byId(field.input).value = resolved.values[field.token] || '';
    byId(field.input).readOnly = true;
  }
  contactScope = { ...scope, offlineValues: { ...resolved.values }, offlineBinding: { ...resolved.binding } };
  autofillFields.hidden = false;
  offlineStatus.textContent = 'Offline name values loaded from this device for this profile. Choose fields, then fill blank fields on the page.';
  autofillStatus.textContent = 'Offline values are read-only. Email, phone, address and sensitive fields are not available offline.';
}

async function clearOfflineFieldCache() {
  const loaded = contactScope && contactScope.offlineBinding ? { ...contactScope.offlineBinding } : null;
  // Fence this panel before any await.
  offlineFenceEpoch += 1;
  invalidateOfflineState();
  const revision = offlineRevision;
  const observed = offlineObserved;
  const intent = loaded
    ? { generation: loaded.generation, revision: loaded.revision }
    : { generation: observed ? observed.generation : null, revision: observed ? observed.revision : null };
  localRemovedBinding = intent;
  if (!await offlineTargetIsRegular()) {
    if (revision === offlineRevision) {
      offlineStatus.textContent = 'Offline values are cleared in this panel. Remove them from a regular window to delete them across panels.';
    }
    return;
  }
  let outcome;
  try {
    outcome = await commitOfflineChange(state => core.planOfflineRemove(state, intent, { nowMs: Date.now() }), 'strict');
  } catch {
    if (revision === offlineRevision) {
      offlineStatus.textContent = 'Offline values are cleared in this panel, but their deletion across panels could not be confirmed. Try again.';
    }
    await sweepLegacyOfflineStorage();
    return;
  }
  await refreshOfflineOptInControl();
  if (revision === offlineRevision) {
    offlineStatus.textContent = {
      REMOVED: 'Offline values were removed from this device. Your offline opt-in is unchanged.',
      NOTHING_TO_REMOVE: 'No offline values were saved.',
      STALE: 'Offline values changed in another panel since this panel read them. Nothing was removed; load them again to review, then remove.',
    }[outcome] || 'Nothing was removed.';
  }
  await sweepLegacyOfflineStorage();
}

async function connect() {
  let candidate;
  try {
    candidate = core.validateBackendOrigin(originInput.value);
  } catch (error) {
    setStatus(error.message);
    return;
  }
  const revision = ++connectionRevision;
  backendOrigin = '';
  profiles = [];
  profileListLoaded = false;
  profileSelect.replaceChildren();
  profileSelect.disabled = true;
  loadContactButton.disabled = true;
  resetContactReview();
  byId('materials-summary').textContent = 'Connect and choose a profile to check current materials.';
  if (capture) invalidateMatch();
  setStatus('Requesting local backend access…');
  const granted = await chrome.permissions.request({ origins: [hostPattern(candidate)] });
  if (revision !== connectionRevision) return;
  if (!granted) {
    setStatus('Local backend access was not granted. No request was sent.');
    return;
  }
  backendOrigin = candidate;
  await chrome.storage.local.set({ backendOrigin });
  if (revision !== connectionRevision) return;
  try {
    const saved = await chrome.storage.local.get('profileId');
    if (revision !== connectionRevision) return;
    await loadProfiles(saved.profileId || '', revision);
    if (revision !== connectionRevision) return;
    setStatus('Connected to the local MJobs API.');
  } catch {
    if (revision !== connectionRevision) return;
    setStatus('The local MJobs API could not be reached. Check the origin and server status.');
  }
}

async function captureCurrentPage() {
  setStatus('Reading the active page after your request…');
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab || !Number.isInteger(tab.id) || !tab.url || !/^https?:\/\//i.test(tab.url)) {
      throw new Error('This browser page does not allow capture.');
    }
    const result = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: pageCaptureFunction,
    });
    if (!result || !result[0] || !result[0].result) throw new Error('The page did not return capture fields.');
    installCapture(result[0].result);
    setStatus('Captured locally. Nothing has been sent to MJobs yet.');
  } catch (error) {
    setStatus(error && error.message === 'This browser page does not allow capture.'
      ? error.message
      : 'Page capture was unavailable. Click the companion toolbar action for this page, then try capture again.');
  }
}

async function findExistingJob() {
  if (!capture || !backendOrigin) {
    setStatus('Connect to MJobs and capture a page first.');
    return;
  }
  const scope = currentCaptureScope();
  matchButton.disabled = true;
  saveButton.disabled = true;
  matchState = 'CHECKING';
  resolution.textContent = 'Checking saved MJobs jobs for one exact title and company match…';
  try {
    const current = readCaptureForm();
    const query = new URLSearchParams({ title: current.title.trim(), company: current.company.trim(), limit: '500' });
    const result = await apiRequest(`/jobs?${query.toString()}`);
    if (!captureScopeIsCurrent(scope)) return;
    const resolved = core.resolveCanonicalJob(current, result.jobs);
    matchState = resolved.status;
    matchedJob = resolved.status === 'MATCH' ? resolved.job : null;
    resetDraftReview();
    if (resolved.status === 'MATCH') {
      resolution.textContent = `Exact canonical match: ${resolved.job.title} · ${resolved.job.company || resolved.job.company_name} · ID ${resolved.job.id}. Use this existing MJobs job; no duplicate was saved.`;
    } else if (resolved.status === 'AMBIGUOUS') {
      resolution.textContent = 'More than one exact canonical match exists. Review the jobs in MJobs; this companion will not choose or save a duplicate.';
    } else if (resolved.status === 'INCOMPLETE') {
      resolution.textContent = 'MJobs returned the maximum lookup results. Review the jobs in MJobs; this companion will not assume a unique match or save a duplicate.';
    } else {
      resolution.textContent = 'No exact saved title and company match was found. You can save this reviewed page as a manual capture.';
    }
    saveButton.disabled = resolved.status !== 'NONE';
    matchButton.disabled = false;
    setStatus('Canonical job check complete.');
  } catch {
    if (!captureScopeIsCurrent(scope)) return;
    matchState = 'ERROR';
    matchedJob = null;
    resetDraftReview();
    matchButton.disabled = false;
    saveButton.disabled = true;
    resolution.textContent = 'Could not check for an existing job. The capture was not saved.';
    setStatus('MJobs job lookup failed.');
  }
}

// Review contract (MJ-REF-057): the latest saved resume workspace revision N is the
// reviewed text and revision N-1 (or N itself for a first revision) is the previously
// saved baseline. Both come from the saved-revision preview route, never from page
// content. Approved-fact authority is recomputed here from GET /profiles/{id} and the
// same canonical-JSON SHA-256 the API uses, so the adapter checks facts independently.
async function sha256Hex(text) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, '0')).join('');
}

async function factFingerprint(row) {
  // Keys in sorted order with compact separators match services.documents.tailor.source_fact_fingerprint.
  return sha256Hex(JSON.stringify({
    confidence: row.confidence, fact_id: row.fact_id, kind: row.kind, source: row.source,
    text: row.text, user_approved: row.user_approved, verified: row.verified,
  }));
}

async function reviewSavedDraft() {
  const adapter = window.MJobsCompanionDraftReview;
  // Guard: an explicit click on an exact canonical MATCH only; nothing is requested otherwise.
  if (!adapter || !capture || !backendOrigin || matchState !== 'MATCH' || !matchedJob
      || typeof matchedJob.id !== 'string' || !selectedProfileId()) {
    resetDraftReview('Match this page to a saved job before reviewing a draft.');
    return;
  }
  const scope = currentCaptureScope();
  const job = matchedJob;
  const base = `/profiles/${encodeURIComponent(scope.profileId)}/jobs/${encodeURIComponent(job.id)}`;
  draftReviewButton.disabled = true;
  draftReviewResult.hidden = true;
  draftReviewStatus.textContent = 'Reading the saved resume workspace…';
  const stop = message => {
    if (!captureScopeIsCurrent(scope)) return;
    draftReviewButton.disabled = false;
    draftReviewStatus.textContent = message;
  };
  try {
    const workspace = await apiRequest(`${base}/resume-workspace`);
    if (!captureScopeIsCurrent(scope)) return;
    const current = workspace && workspace.current;
    if (!current || !Number.isSafeInteger(current.version) || current.version < 1) {
      stop('No saved resume workspace exists for this job yet. Prepare one in MJobs first.');
      return;
    }
    const templates = await apiRequest('/resume-workspace/templates');
    if (!captureScopeIsCurrent(scope)) return;
    const template = (Array.isArray(templates.templates) ? templates.templates : [])
      .find(row => row && row.template_id === current.template_id);
    if (!template) { stop('The saved template is not available. Review in MJobs.'); return; }
    const previewBody = version => JSON.stringify({
      workspace_version: version,
      expected_profile_version: current.profile_version,
      expected_job_fingerprint: current.job_fingerprint,
      expected_template_version: template.version,
    });
    const preview = version => apiRequest(`${base}/resume-workspace/revision-preview`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: previewBody(version),
    });
    const response = await preview(current.version);
    if (!captureScopeIsCurrent(scope)) return;
    const beforePreview = current.version > 1 ? await preview(current.version - 1) : response;
    if (!captureScopeIsCurrent(scope)) return;
    const profile = await apiRequest(`/profiles/${encodeURIComponent(scope.profileId)}`);
    if (!captureScopeIsCurrent(scope)) return;
    const approvedFacts = [];
    for (const row of Array.isArray(profile.facts) ? profile.facts : []) {
      // Same eligibility as the API: verified, user-approved, confidence >= 80, with a source.
      if (!row || row.verified !== true || row.user_approved !== true
          || !(row.confidence >= 80) || typeof row.source !== 'string' || !row.source.trim()) continue;
      approvedFacts.push({
        fact_id: row.fact_id || row.id, source: row.source, kind: row.kind,
        profile_version: profile.version, fact_fingerprint: await factFingerprint({ ...row, fact_id: row.fact_id || row.id }),
        verified: true, user_approved: true, confidence: row.confidence,
      });
    }
    if (!captureScopeIsCurrent(scope)) return;
    const identity = {
      canonicalJobId: job.id, profileId: scope.profileId, workspaceVersion: current.version,
      profileVersion: profile.version, jobFingerprint: current.job_fingerprint,
      templateVersion: template.version, captureRequestId, captureRevision: scope.revision,
      connectionRevision: scope.connection, backendOrigin: scope.origin,
    };
    const reviewed = adapter.adaptResumeDraftReview({
      action: 'REVIEW_DRAFT',
      response,
      context: {
        capture: { status: 'MATCH', canonicalJobId: job.id, requestId: captureRequestId, revision: scope.revision },
        profileId: scope.profileId, workspaceVersion: current.version, profileVersion: profile.version,
        jobFingerprint: current.job_fingerprint, templateVersion: template.version,
        connectionRevision: scope.connection, backendOrigin: scope.origin,
      },
      authority: { status: 'CHECKED_LOCAL_API', identity, beforePreview, approvedFacts },
    });
    if (reviewed.status !== 'READY_FOR_USER_REVIEW') {
      stop('The saved draft could not be verified against your approved facts, so it is not shown. Review it in MJobs.');
      return;
    }
    byId('draft-review-before').textContent = reviewed.beforeText;
    byId('draft-review-after').textContent = reviewed.afterText;
    byId('draft-review-facts').textContent = `${reviewed.factEvidence.length} approved fact${reviewed.factEvidence.length === 1 ? '' : 's'} verified for revision ${reviewed.identity.artifactRevision}. Read-only: nothing was edited, saved or submitted.`;
    draftReviewResult.hidden = false;
    draftReviewButton.disabled = false;
    draftReviewStatus.textContent = 'Draft ready for your review.';
  } catch {
    stop('Could not read the saved resume draft. Nothing was changed.');
  }
}

async function saveCapture() {
  if (!capture || !backendOrigin || matchState !== 'NONE') return;
  const scope = currentCaptureScope();
  const reviewedCapture = readCaptureForm();
  saveButton.disabled = true;
  try {
    let requestId = captureRequestId;
    let payload = core.createManualCapturePayload(reviewedCapture, scope.profileId, requestId);
    const fingerprintData = { ...payload, backendOrigin: scope.origin };
    delete fingerprintData.request_id;
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(JSON.stringify(fingerprintData)));
    if (!captureScopeIsCurrent(scope)) return;
    const fingerprint = [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, '0')).join('');
    const pending = (await chrome.storage.session.get('pendingCapture')).pendingCapture;
    if (!captureScopeIsCurrent(scope)) return;
    if (pending && pending.fingerprint === fingerprint && typeof pending.requestId === 'string') {
      requestId = pending.requestId;
    } else {
      requestId = crypto.randomUUID();
      await chrome.storage.session.set({ pendingCapture: { fingerprint, requestId } });
      if (!captureScopeIsCurrent(scope)) return;
    }
    captureRequestId = requestId;
    payload = core.createManualCapturePayload(reviewedCapture, scope.profileId, requestId);
    const result = await apiRequest('/jobs/manual', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!captureScopeIsCurrent(scope)) return;
    const job = result.job;
    if (!job || typeof job.id !== 'string') throw new Error('The MJobs capture response was invalid.');
    await chrome.storage.session.remove('pendingCapture');
    if (!captureScopeIsCurrent(scope)) return;
    resolution.textContent = `${result.created ? 'Saved' : 'Already saved'} as canonical MJobs job ${job.id}: ${job.title} · ${job.company || 'Company unverified'}. Page content remains untrusted and no employer page was fetched.`;
    setStatus('Capture saved to MJobs. No application was prepared or submitted.');
    saveButton.textContent = 'Capture saved';
  } catch (error) {
    if (!captureScopeIsCurrent(scope)) return;
    saveButton.disabled = false;
    setStatus(error && error.message.startsWith('Review a title')
      ? error.message
      : 'MJobs could not save this capture. You can retry with the same request key.');
  }
}

connectButton.addEventListener('click', () => { void connect(); });
loadContactButton.addEventListener('click', () => { void loadContactProfile(); });
fillContactButton.addEventListener('click', () => { void fillSelectedContactFields(); });
offlineOptIn.addEventListener('change', () => { void setOfflineOptIn(); });
offlineSaveButton.addEventListener('click', () => { void saveOfflineFieldCache(); });
offlineLoadButton.addEventListener('click', () => { void loadOfflineFieldCache(); });
offlineClearButton.addEventListener('click', () => { void clearOfflineFieldCache(); });
byId('capture-button').addEventListener('click', () => { void captureCurrentPage(); });
matchButton.addEventListener('click', () => { void findExistingJob(); });
saveButton.addEventListener('click', () => { void saveCapture(); });
draftReviewButton.addEventListener('click', () => { void reviewSavedDraft(); });
profileSelect.addEventListener('change', () => {
  void chrome.storage.local.set({ profileId: selectedProfileId() });
  rememberedProfileId = selectedProfileId();
  // A profile change ends any offline fill bound to the previous profile.
  invalidateOfflineState();
  resetContactReview();
  void refreshOfflineOptInControl();
  if (capture) invalidateMatch();
  loadContactButton.disabled = !selectedProfileId();
  void loadMaterials();
});
for (const id of ['job-title', 'job-company', 'job-location', 'job-description', 'application-url']) {
  byId(id).addEventListener('input', invalidateMatch);
}

void chrome.storage.local.get('backendOrigin').then(saved => {
  if (typeof saved.backendOrigin === 'string') originInput.value = saved.backendOrigin;
});
void chrome.storage.local.get('profileId').then(saved => {
  if (!profileListLoaded && core.isProfileIdentity(saved.profileId)) rememberedProfileId = saved.profileId;
  return refreshOfflineOptInControl();
});
// Storage-only cleanup when the panel opens: exact legacy keys from earlier
// candidates are removed and read back. It reads no page and sends nothing.
void sweepLegacyOfflineStorage();
