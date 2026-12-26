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
const resumeEditLoadButton = byId('resume-edit-load-button');
const resumeEditStatus = byId('resume-edit-status');
const resumeEditFields = byId('resume-edit-fields');
const resumeTemplateSelect = byId('resume-template-select');
const resumeSectionsContainer = byId('resume-sections');
const resumePreviewButton = byId('resume-preview-button');
const resumePreviewStatus = byId('resume-preview-status');
const resumePreviewResult = byId('resume-preview-result');
const resumeEditReviewed = byId('resume-edit-reviewed');
const resumeSaveButton = byId('resume-save-button');
const resumeSaveStatus = byId('resume-save-status');
const coverPreviewButton = byId('cover-preview-button');
const coverStatus = byId('cover-status');
const coverResult = byId('cover-result');
const coverEditor = byId('cover-editor');
const coverEditPreviewButton = byId('cover-edit-preview-button');
const coverEditStatus = byId('cover-edit-status');
const MAX_RESCANS = 2;
const RESCAN_DELAY_MS = 250;

const RESUME_SECTION_GROUPS = [
  { id: 'summary', label: 'Summary', kinds: ['summary'] },
  { id: 'experience', label: 'Experience', kinds: ['experience', 'responsibility', 'accomplishment', 'technology_experience'] },
  { id: 'skill', label: 'Skills', kinds: ['skill'] },
  { id: 'education', label: 'Education', kinds: ['education'] },
  { id: 'certification', label: 'Certifications', kinds: ['certification'] },
  { id: 'project', label: 'Projects', kinds: ['project'] },
];
const RESUME_SECTION_LABELS = Object.fromEntries(RESUME_SECTION_GROUPS.map(group => [group.id, group.label]));
const COVER_STYLES = ['professional', 'warm', 'technical', 'direct', 'conversational', 'formal'];
const COVER_LENGTHS = ['very short', 'concise', 'normal', 'detailed'];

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
let coverPreviewState = null;
let coverSaveUi = null;
let resumeEditState = null;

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

function updateDraftButtons() {
  const ready = matchState === 'MATCH' && matchedJob && typeof matchedJob.id === 'string'
    && selectedProfileId() && backendOrigin;
  draftReviewButton.disabled = !ready;
  coverPreviewButton.disabled = !ready;
  resumeEditLoadButton.disabled = !ready;
}

function resetDraftReview(message = 'Match this page to a saved job to enable review.') {
  draftReviewResult.hidden = true;
  for (const id of ['draft-review-before', 'draft-review-after', 'draft-review-diff', 'draft-review-facts']) byId(id).textContent = '';
  draftReviewStatus.textContent = message;
  updateDraftButtons();
}

function ensureCoverSaveUi() {
  if (coverSaveUi) return coverSaveUi;
  const container = document.createElement('div');
  container.id = 'cover-save-controls';
  const heading = document.createElement('h3');
  heading.textContent = 'Approve and save for an application';
  const note = document.createElement('p');
  note.className = 'hint';
  note.textContent = 'Optional. Load an eligible existing MJobs application for this job, confirm you reviewed this exact preview, and save it as the next immutable document revision. Nothing is submitted.';
  const loadAppsButton = document.createElement('button');
  loadAppsButton.type = 'button';
  loadAppsButton.id = 'cover-load-apps-button';
  loadAppsButton.textContent = 'Load existing application to save';
  const fields = document.createElement('div');
  fields.id = 'cover-approval-fields';
  fields.hidden = true;
  const appLabel = document.createElement('label');
  appLabel.setAttribute('for', 'cover-application-select');
  appLabel.textContent = 'Target application';
  const appSelect = document.createElement('select');
  appSelect.id = 'cover-application-select';
  const reviewLabel = document.createElement('label');
  reviewLabel.className = 'field-use';
  reviewLabel.setAttribute('for', 'cover-reviewed');
  const reviewedCheck = document.createElement('input');
  reviewedCheck.type = 'checkbox';
  reviewedCheck.id = 'cover-reviewed';
  reviewedCheck.disabled = true;
  const reviewText = document.createElement('span');
  reviewText.textContent = 'I reviewed this exact cover letter preview and want to approve and save it for this application';
  reviewLabel.append(reviewedCheck);
  reviewLabel.append(reviewText);
  const saveCoverButton = document.createElement('button');
  saveCoverButton.type = 'button';
  saveCoverButton.id = 'cover-save-button';
  saveCoverButton.className = 'primary';
  saveCoverButton.textContent = 'Approve and save reviewed cover letter';
  saveCoverButton.disabled = true;
  fields.append(appLabel);
  fields.append(appSelect);
  fields.append(reviewLabel);
  fields.append(saveCoverButton);
  const saveStatus = document.createElement('p');
  saveStatus.id = 'cover-save-status';
  saveStatus.className = 'hint';
  saveStatus.setAttribute('role', 'status');
  saveStatus.setAttribute('aria-live', 'polite');
  container.append(heading);
  container.append(note);
  container.append(loadAppsButton);
  container.append(fields);
  container.append(saveStatus);
  coverResult.append(container);

  loadAppsButton.addEventListener('click', () => { void loadCoverLetterApplications(); });
  appSelect.addEventListener('change', () => {
    const state = coverPreviewState;
    if (!state || state.busy) return;
    state.selectedApplicationId = appSelect.value || '';
    reviewedCheck.checked = false;
    reviewedCheck.disabled = !state.selectedApplicationId || state.saved === true;
    saveCoverButton.disabled = true;
  });
  reviewedCheck.addEventListener('change', () => {
    const state = coverPreviewState;
    saveCoverButton.disabled = !(state && !state.busy && !state.saved
      && state.selectedApplicationId && reviewedCheck.checked);
  });
  saveCoverButton.addEventListener('click', () => { void saveReviewedCoverLetter(); });

  coverSaveUi = { container, loadAppsButton, fields, appSelect, reviewedCheck, saveCoverButton, saveStatus };
  return coverSaveUi;
}

function resetCoverSaveControls() {
  if (!coverSaveUi) return;
  coverSaveUi.fields.hidden = true;
  coverSaveUi.appSelect.replaceChildren();
  coverSaveUi.appSelect.value = '';
  coverSaveUi.appSelect.disabled = false;
  coverSaveUi.loadAppsButton.disabled = false;
  coverSaveUi.reviewedCheck.checked = false;
  coverSaveUi.reviewedCheck.disabled = true;
  coverSaveUi.saveCoverButton.disabled = true;
  coverSaveUi.saveStatus.textContent = '';
}

function resetCoverPreview(message = 'Match this page to a saved job to enable a cover letter preview.') {
  coverPreviewState = null;
  coverResult.hidden = true;
  coverEditor.value = '';
  coverEditor.disabled = true;
  coverEditPreviewButton.disabled = true;
  coverEditStatus.textContent = 'Load and verify a draft before editing.';
  resetCoverSaveControls();
  for (const id of ['cover-before', 'cover-after', 'cover-diff', 'cover-facts', 'cover-claims', 'cover-baseline-note']) {
    byId(id).textContent = '';
  }
  coverStatus.textContent = message;
  updateDraftButtons();
}

function resetResumeEdit(message = 'Match this page to a saved job to enable editing.') {
  resumeEditState = null;
  resumeEditFields.hidden = true;
  resumeSectionsContainer.replaceChildren();
  resumeTemplateSelect.replaceChildren();
  resumeTemplateSelect.value = '';
  resumePreviewResult.hidden = true;
  resumeEditReviewed.checked = false;
  resumeEditReviewed.disabled = true;
  resumeSaveButton.disabled = true;
  resumePreviewButton.disabled = true;
  for (const id of ['resume-preview-before', 'resume-preview-after', 'resume-preview-diff',
    'resume-preview-facts', 'resume-save-status']) byId(id).textContent = '';
  resumeEditStatus.textContent = message;
  resumePreviewStatus.textContent = 'Adjust the layout, then preview before saving.';
  updateDraftButtons();
}

function resetTailoringState() {
  resetDraftReview();
  resetCoverPreview();
  resetResumeEdit();
}

function invalidateMatch() {
  captureRevision += 1;
  matchState = 'NOT_CHECKED';
  matchedJob = null;
  resetTailoringState();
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
    resetTailoringState();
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
    resetTailoringState();
    matchButton.disabled = false;
    saveButton.disabled = true;
    resolution.textContent = 'Could not check for an existing job. The capture was not saved.';
    setStatus('MJobs job lookup failed.');
  }
}

// Review contract (MJ-REF-057): the latest saved resume workspace revision N is the
// reviewed text and revision N-1 (or N itself for a first revision) is the previously
// saved baseline. Both come from the saved-revision preview route, never from page
// content. Approved-fact authority is recomputed here from GET /profiles/{id} with the
// API's canonical-JSON SHA-256 (see draft-review.js), so the adapter checks facts independently.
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
    const approvedFacts = await adapter.buildApprovedFacts(
      profile, adapter.issuedFingerprints(response, beforePreview));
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
    byId('draft-review-diff').textContent = adapter.textDiff(reviewed.beforeText, reviewed.afterText);
    byId('draft-review-facts').textContent = `${reviewed.factEvidence.length} approved fact${reviewed.factEvidence.length === 1 ? '' : 's'} verified for revision ${reviewed.identity.artifactRevision}. Read-only: nothing was edited, saved or submitted.`;
    draftReviewResult.hidden = false;
    draftReviewButton.disabled = false;
    draftReviewStatus.textContent = 'Draft ready for your review.';
  } catch {
    stop('Could not read the saved resume draft. Nothing was changed.');
  }
}

function approvedFactRows(profile) {
  if (!profile || !Array.isArray(profile.facts)) return [];
  const seen = new Set();
  const rows = [];
  for (const row of profile.facts) {
    if (!row || row.verified !== true || row.user_approved !== true
        || typeof row.confidence !== 'number' || !Number.isFinite(row.confidence) || row.confidence < 80
        || typeof row.source !== 'string' || !row.source.trim()
        || typeof row.text !== 'string' || !row.text.trim()) continue;
    const factId = row.fact_id || row.id;
    if (typeof factId !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(factId)
        || seen.has(factId)) continue;
    seen.add(factId);
    rows.push({
      factId,
      kind: typeof row.kind === 'string' ? row.kind : '',
      text: row.text.slice(0, 200),
      source: row.source.slice(0, 200),
    });
  }
  return rows;
}

function renderResumeEditor() {
  const state = resumeEditState;
  if (!state) return;
  const busy = state.busy === true;
  resumeTemplateSelect.replaceChildren();
  for (const template of state.templates) {
    const option = document.createElement('option');
    option.value = template.template_id;
    option.textContent = `${template.display_name} (${template.template_id})`;
    resumeTemplateSelect.append(option);
  }
  resumeTemplateSelect.value = state.templateId;
  resumeTemplateSelect.disabled = busy;
  resumeSectionsContainer.replaceChildren();
  const visibleCount = state.sections.filter(section => section.visible).length;
  state.sections.forEach((section, index) => {
    const row = document.createElement('div');
    row.className = 'resume-section';
    const label = document.createElement('label');
    label.className = 'field-use';
    const visibleInput = document.createElement('input');
    visibleInput.type = 'checkbox';
    visibleInput.id = `resume-section-visible-${section.section_id}`;
    visibleInput.checked = section.visible;
    visibleInput.disabled = busy || (section.visible && visibleCount <= 1);
    visibleInput.addEventListener('change', () => {
      if (resumeEditState !== state || state.busy) return;
      if (!visibleInput.checked && state.sections.filter(item => item.visible).length <= 1) {
        visibleInput.checked = true;
        resumePreviewStatus.textContent = 'At least one resume section must stay visible.';
        return;
      }
      section.visible = visibleInput.checked;
      invalidateResumePreview();
      renderResumeEditor();
    });
    label.append(visibleInput);
    const title = document.createElement('span');
    title.textContent = RESUME_SECTION_LABELS[section.section_id] || section.section_id;
    label.append(title);
    row.append(label);
    const up = document.createElement('button');
    up.type = 'button';
    up.id = `resume-section-up-${section.section_id}`;
    up.textContent = 'Move up';
    up.disabled = busy || index === 0;
    up.setAttribute('aria-label', `Move ${RESUME_SECTION_LABELS[section.section_id] || section.section_id} up`);
    up.addEventListener('click', () => {
      if (resumeEditState !== state || state.busy) return;
      moveResumeSection(index, -1);
    });
    row.append(up);
    const down = document.createElement('button');
    down.type = 'button';
    down.id = `resume-section-down-${section.section_id}`;
    down.textContent = 'Move down';
    down.disabled = busy || index === state.sections.length - 1;
    down.setAttribute('aria-label', `Move ${RESUME_SECTION_LABELS[section.section_id] || section.section_id} down`);
    down.addEventListener('click', () => {
      if (resumeEditState !== state || state.busy) return;
      moveResumeSection(index, 1);
    });
    row.append(down);
    const factsBox = document.createElement('div');
    factsBox.className = 'resume-facts';
    const group = RESUME_SECTION_GROUPS.find(item => item.id === section.section_id);
    const eligible = state.approvedUi.filter(fact =>
      (group && group.kinds.includes(fact.kind)) || section.fact_ids.includes(fact.factId));
    for (const fact of eligible) {
      const factLabel = document.createElement('label');
      factLabel.className = 'field-use';
      const box = document.createElement('input');
      box.type = 'checkbox';
      box.id = `resume-fact-${section.section_id}-${fact.factId}`;
      box.checked = section.fact_ids.includes(fact.factId);
      box.disabled = busy;
      box.addEventListener('change', () => {
        if (resumeEditState !== state || state.busy) return;
        if (box.checked) {
          if (!section.fact_ids.includes(fact.factId)) section.fact_ids.push(fact.factId);
        } else {
          if (section.fact_ids.length <= 1) {
            box.checked = true;
            resumePreviewStatus.textContent = 'Each resume section needs at least one approved fact.';
            return;
          }
          section.fact_ids = section.fact_ids.filter(id => id !== fact.factId);
        }
        invalidateResumePreview();
      });
      factLabel.append(box);
      const text = document.createElement('span');
      text.textContent = `${fact.factId}: ${fact.text}`;
      factLabel.append(text);
      factsBox.append(factLabel);
    }
    row.append(factsBox);
    resumeSectionsContainer.append(row);
  });
  resumePreviewButton.disabled = busy;
}

function moveResumeSection(index, offset) {
  const state = resumeEditState;
  if (!state) return;
  const target = index + offset;
  if (target < 0 || target >= state.sections.length) return;
  const rows = [...state.sections];
  [rows[index], rows[target]] = [rows[target], rows[index]];
  state.sections = rows.map((section, position) => ({ ...section, position }));
  invalidateResumePreview();
  renderResumeEditor();
}

function invalidateResumePreview() {
  const state = resumeEditState;
  if (!state) return;
  state.preview = null;
  resumePreviewResult.hidden = true;
  for (const id of ['resume-preview-before', 'resume-preview-after', 'resume-preview-diff',
    'resume-preview-facts', 'resume-save-status']) byId(id).textContent = '';
  resumeEditReviewed.checked = false;
  resumeEditReviewed.disabled = true;
  resumeSaveButton.disabled = true;
  resumePreviewStatus.textContent = 'Layout changed. Preview again before saving.';
}

async function loadResumeDraftEditor() {
  const adapter = window.MJobsCompanionDraftReview;
  if (!adapter || !capture || !backendOrigin || matchState !== 'MATCH' || !matchedJob
      || typeof matchedJob.id !== 'string' || !selectedProfileId()) {
    resetResumeEdit('Match this page to a saved job before editing a resume draft.');
    return;
  }
  const scope = currentCaptureScope();
  const job = matchedJob;
  const base = `/profiles/${encodeURIComponent(scope.profileId)}/jobs/${encodeURIComponent(job.id)}`;
  resumeEditLoadButton.disabled = true;
  resumeEditStatus.textContent = 'Loading the saved resume workspace and approved facts…';
  resumeEditFields.hidden = true;
  resumePreviewResult.hidden = true;
  resumeSaveStatus.textContent = '';
  const stop = message => {
    if (!captureScopeIsCurrent(scope)) return;
    resumeEditState = null;
    resumeEditFields.hidden = true;
    resumeSectionsContainer.replaceChildren();
    resumeTemplateSelect.replaceChildren();
    resumePreviewButton.disabled = true;
    resumePreviewResult.hidden = true;
    resumeEditReviewed.checked = false;
    resumeEditReviewed.disabled = true;
    resumeSaveButton.disabled = true;
    resumeEditLoadButton.disabled = false;
    resumeEditStatus.textContent = message;
  };
  try {
    const [profile, jobData, templatesResponse, workspace] = await Promise.all([
      apiRequest(`/profiles/${encodeURIComponent(scope.profileId)}`),
      apiRequest(`/jobs/${encodeURIComponent(job.id)}?profile_id=${encodeURIComponent(scope.profileId)}`),
      apiRequest('/resume-workspace/templates'),
      apiRequest(`${base}/resume-workspace`),
    ]);
    if (!captureScopeIsCurrent(scope)) return;
    if (!profile || profile.id !== scope.profileId || typeof profile.version !== 'string'
        || !Array.isArray(profile.facts)) throw new Error('profile');
    if (!jobData || jobData.id !== job.id || typeof jobData.alignment_fingerprint !== 'string'
        || !/^[0-9a-f]{64}$/.test(jobData.alignment_fingerprint)) throw new Error('job');
    const templates = (Array.isArray(templatesResponse && templatesResponse.templates)
      ? templatesResponse.templates : [])
      .filter(row => row && typeof row.template_id === 'string' && typeof row.version === 'string'
        && row.layout && Array.isArray(row.layout.section_order)
        && row.layout.section_order.every(id => typeof id === 'string' && RESUME_SECTION_LABELS[id]))
      .map(row => ({
        template_id: row.template_id,
        version: row.version,
        display_name: typeof row.display_name === 'string' ? row.display_name : row.template_id,
        section_order: [...row.layout.section_order],
      }));
    if (!templates.length) throw new Error('templates');
    if (!workspace || workspace.profile_id !== scope.profileId || workspace.job_id !== job.id) {
      throw new Error('workspace');
    }
    const approvedUi = approvedFactRows(profile);
    const approvedIds = new Set(approvedUi.map(row => row.factId));
    if (!approvedUi.length) {
      stop('Approve at least one profile fact in MJobs before preparing a resume draft.');
      return;
    }
    let templateId;
    let sections;
    let currentVersion = null;
    let beforePreview = null;
    if (workspace.current) {
      const current = workspace.current;
      if (!current || !Number.isSafeInteger(current.version) || current.version < 1
          || (current.profile_id !== undefined && current.profile_id !== scope.profileId)
          || (current.job_id !== undefined && current.job_id !== job.id)
          || current.profile_version !== profile.version
          || current.job_fingerprint !== jobData.alignment_fingerprint
          || typeof current.template_id !== 'string') {
        stop('The saved resume workspace is stale for the current profile or job. Review it in MJobs first.');
        return;
      }
      const template = templates.find(row => row.template_id === current.template_id);
      if (!template) {
        stop('The saved resume template is not available. Review it in MJobs first.');
        return;
      }
      templateId = template.template_id;
      if (!Array.isArray(current.sections) || !current.sections.length) {
        stop('The saved resume workspace layout is invalid. Review it in MJobs first.');
        return;
      }
      sections = [];
      for (let position = 0; position < current.sections.length; position += 1) {
        const item = current.sections[position];
        if (!item || typeof item.section_id !== 'string' || !RESUME_SECTION_LABELS[item.section_id]
            || !template.section_order.includes(item.section_id)
            || typeof item.visible !== 'boolean' || item.position !== position
            || !Array.isArray(item.fact_ids) || !item.fact_ids.length
            || item.fact_ids.some(id => !approvedIds.has(id))) {
          stop('The saved resume draft references facts or layout that are not currently editable. Review it in MJobs first.');
          return;
        }
        sections.push({
          section_id: item.section_id, visible: item.visible,
          position, fact_ids: [...new Set(item.fact_ids)],
        });
      }
      if (!sections.some(section => section.visible)) {
        stop('The saved resume workspace has no visible section. Review it in MJobs first.');
        return;
      }
      currentVersion = current.version;
      const revisionPreview = await apiRequest(`${base}/resume-workspace/revision-preview`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          workspace_version: current.version,
          expected_profile_version: profile.version,
          expected_job_fingerprint: current.job_fingerprint,
          expected_template_version: template.version,
        }),
      });
      if (!captureScopeIsCurrent(scope)) return;
      beforePreview = revisionPreview;
    } else {
      const template = templates.find(row => row.template_id === 'verified-headings-v1') || templates[0];
      templateId = template.template_id;
      const groups = [];
      for (const group of RESUME_SECTION_GROUPS) {
        if (!template.section_order.includes(group.id)) continue;
        const factIds = approvedUi
          .filter(row => group.kinds.includes(row.kind))
          .map(row => row.factId);
        if (factIds.length) {
          groups.push({ section_id: group.id, visible: true, position: groups.length, fact_ids: [...new Set(factIds)] });
        }
      }
      if (!groups.length) {
        stop('Approve at least one profile fact that belongs to a supported resume section.');
        return;
      }
      sections = groups;
    }
    resumeEditState = {
      scopeProfileId: scope.profileId, jobId: job.id, profileVersion: profile.version,
      jobFingerprint: jobData.alignment_fingerprint,
      captureRequestId, captureRevision: scope.revision,
      connectionRevision: scope.connection, backendOrigin: scope.origin,
      templates, templateId, sections, currentVersion, beforePreview, approvedUi,
      preview: null, pendingSave: null, busy: false,
    };
    resumeEditFields.hidden = false;
    renderResumeEditor();
    resumeEditLoadButton.disabled = false;
    resumeEditStatus.textContent = currentVersion === null
      ? 'Building a first resume revision from approved facts. Adjust it, preview, then review before saving.'
      : `Loaded saved resume revision ${currentVersion}. Adjust it, preview, then review before saving.`;
    resumePreviewStatus.textContent = 'Adjust the layout, then preview before saving.';
  } catch {
    if (!captureScopeIsCurrent(scope)) return;
    stop('Could not load the resume draft for editing. Nothing was changed.');
  }
}

async function previewEditedResume() {
  const adapter = window.MJobsCompanionDraftReview;
  const state = resumeEditState;
  if (!adapter || !state || state.busy || !capture || !backendOrigin || matchState !== 'MATCH'
      || !matchedJob || matchedJob.id !== state.jobId || !selectedProfileId()) {
    resetResumeEdit('Match this page to a saved job before editing a resume draft.');
    return;
  }
  const scope = currentCaptureScope();
  const job = matchedJob;
  const template = state.templates.find(row => row.template_id === state.templateId);
  if (!template) {
    resumePreviewStatus.textContent = 'The selected template is unavailable. Reload the resume draft.';
    return;
  }
  const sections = state.sections.map((section, position) => ({
    section_id: section.section_id, visible: section.visible,
    position, fact_ids: [...section.fact_ids],
  }));
  const stop = message => {
    if (!captureScopeIsCurrent(scope) || resumeEditState !== state) return;
    state.busy = false;
    resumePreviewButton.disabled = false;
    renderResumeEditor();
    resumePreviewStatus.textContent = message;
  };
  state.busy = true;
  state.preview = null;
  resumeEditReviewed.checked = false;
  resumeEditReviewed.disabled = true;
  resumeSaveButton.disabled = true;
  resumePreviewResult.hidden = true;
  resumeSaveStatus.textContent = '';
  resumePreviewStatus.textContent = 'Rendering and verifying the edited resume preview…';
  renderResumeEditor();
  try {
    const body = {
      template_id: state.templateId, sections,
      expected_profile_version: state.profileVersion,
      expected_job_fingerprint: state.jobFingerprint,
      expected_template_version: template.version,
    };
    if (state.currentVersion !== null) body.expected_workspace_version = state.currentVersion;
    const response = await apiRequest(
      `/profiles/${encodeURIComponent(scope.profileId)}/jobs/${encodeURIComponent(job.id)}/resume-workspace/preview`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    if (!captureScopeIsCurrent(scope) || resumeEditState !== state) return;
    const profile = await apiRequest(`/profiles/${encodeURIComponent(scope.profileId)}`);
    if (!captureScopeIsCurrent(scope) || resumeEditState !== state) return;
    if (!profile || profile.id !== scope.profileId || profile.version !== state.profileVersion) {
      stop('Profile facts changed; reload the resume draft before previewing again.');
      return;
    }
    const approvedFacts = await adapter.buildApprovedFacts(
      profile, adapter.issuedFingerprints(response, state.beforePreview || {}));
    if (!captureScopeIsCurrent(scope) || resumeEditState !== state) return;
    const identity = {
      canonicalJobId: job.id, profileId: scope.profileId, profileVersion: state.profileVersion,
      jobFingerprint: state.jobFingerprint, templateId: state.templateId,
      templateVersion: template.version, workspaceVersion: state.currentVersion,
      captureRequestId, captureRevision: scope.revision,
      connectionRevision: scope.connection, backendOrigin: scope.origin,
    };
    const reviewed = await adapter.adaptResumeDraftEdit({
      action: 'PREVIEW_RESUME_EDIT',
      response,
      context: {
        capture: { status: 'MATCH', canonicalJobId: job.id, requestId: captureRequestId, revision: scope.revision },
        profileId: scope.profileId, profileVersion: state.profileVersion,
        jobFingerprint: state.jobFingerprint, templateId: state.templateId,
        templateVersion: template.version, workspaceVersion: state.currentVersion,
        sections, connectionRevision: scope.connection, backendOrigin: scope.origin,
      },
      authority: { status: 'CHECKED_LOCAL_API', identity, beforePreview: state.beforePreview, approvedFacts },
    });
    if (!captureScopeIsCurrent(scope) || resumeEditState !== state) return;
    if (reviewed.status !== 'READY_FOR_REVIEW') {
      stop('The edited resume preview could not be verified against your approved facts. Nothing was saved.');
      return;
    }
    state.preview = reviewed;
    state.busy = false;
    byId('resume-preview-before').textContent = reviewed.beforeText === null
      ? 'No previously saved resume revision.' : reviewed.beforeText;
    byId('resume-preview-after').textContent = reviewed.afterText;
    byId('resume-preview-diff').textContent = adapter.textDiff(
      reviewed.beforeText === null ? '' : reviewed.beforeText, reviewed.afterText);
    byId('resume-preview-facts').textContent = `${reviewed.factEvidence.length} approved fact${reviewed.factEvidence.length === 1 ? '' : 's'} verified for ${reviewed.beforeText === null ? 'new revision 1' : `saved revision ${state.currentVersion}`}. Saving creates ${reviewed.beforeText === null ? 'revision 1' : `revision ${state.currentVersion + 1}`} only after you review and confirm.`;
    resumePreviewResult.hidden = false;
    resumeEditReviewed.disabled = false;
    resumeEditReviewed.checked = false;
    resumeSaveButton.disabled = true;
    resumePreviewButton.disabled = false;
    renderResumeEditor();
    resumePreviewStatus.textContent = 'Preview verified against your approved facts. Review the text and changes before saving.';
    resumeEditStatus.textContent = 'Adjusted resume preview ready for your review. Nothing was saved yet.';
  } catch {
    stop('Could not render a verified resume preview. Nothing was saved.');
  }
}

async function saveEditedResume() {
  const adapter = window.MJobsCompanionDraftReview;
  const state = resumeEditState;
  if (!adapter || !state || !state.preview || !resumeEditReviewed.checked
      || state.busy || !capture || !backendOrigin || matchState !== 'MATCH'
      || !matchedJob || matchedJob.id !== state.jobId || !selectedProfileId()) return;
  const scope = currentCaptureScope();
  const job = matchedJob;
  const reviewed = state.preview;
  const expectedSections = reviewed.sections;
  const previewFingerprint = reviewed.previewFingerprint;
  const payloadKey = JSON.stringify({
    profileId: scope.profileId, jobId: job.id, expectedVersion: state.currentVersion,
    profileVersion: state.profileVersion, jobFingerprint: state.jobFingerprint,
    templateId: state.templateId, sections: expectedSections, previewFingerprint,
  });
  if (!state.pendingSave || state.pendingSave.key !== payloadKey) {
    state.pendingSave = { key: payloadKey, requestId: crypto.randomUUID() };
  }
  const requestId = state.pendingSave.requestId;
  state.busy = true;
  resumeSaveButton.disabled = true;
  resumeEditReviewed.disabled = true;
  renderResumeEditor();
  resumeSaveStatus.textContent = 'Saving and reading back the reviewed resume revision…';
  try {
    const path = `/profiles/${encodeURIComponent(scope.profileId)}/jobs/${encodeURIComponent(job.id)}/resume-workspace`;
    const receipt = await apiRequest(path, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        expected_version: state.currentVersion,
        profile_version: state.profileVersion,
        job_fingerprint: state.jobFingerprint,
        template_id: state.templateId,
        sections: expectedSections,
        preview_fingerprint: previewFingerprint,
        reviewed: true,
        request_id: requestId,
      }),
    });
    if (!captureScopeIsCurrent(scope) || resumeEditState !== state) return;
    const saved = adapter.validateResumeSaveReceipt({
      receipt,
      expected: {
        profileId: scope.profileId, jobId: job.id, expectedVersion: state.currentVersion,
        profileVersion: state.profileVersion, jobFingerprint: state.jobFingerprint,
        templateId: state.templateId, sections: expectedSections,
        previewFingerprint, requestId,
      },
    });
    if (!saved) throw new Error('receipt');
    const history = await apiRequest(path);
    if (!captureScopeIsCurrent(scope) || resumeEditState !== state) return;
    const durable = history && Array.isArray(history.versions)
      ? history.versions.find(row => row && row.id === saved.id) : null;
    if (!history || history.profile_id !== scope.profileId || history.job_id !== job.id
        || !durable || durable.version !== saved.version
        || durable.preview_fingerprint !== previewFingerprint
        || durable.template_id !== state.templateId
        || durable.profile_version !== state.profileVersion
        || durable.job_fingerprint !== state.jobFingerprint
        || !adapter.sameResumeSections(durable.sections, expectedSections)) throw new Error('readback');
    state.currentVersion = saved.version;
    state.pendingSave = null;
    const template = state.templates.find(row => row.template_id === state.templateId);
    try {
      const baseline = await apiRequest(`${path}/revision-preview`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          workspace_version: saved.version,
          expected_profile_version: state.profileVersion,
          expected_job_fingerprint: state.jobFingerprint,
          expected_template_version: template.version,
        }),
      });
      if (!captureScopeIsCurrent(scope) || resumeEditState !== state) return;
      state.beforePreview = baseline;
    } catch {
      if (!captureScopeIsCurrent(scope) || resumeEditState !== state) return;
      state.beforePreview = null;
    }
    state.preview = null;
    state.busy = false;
    resumeEditReviewed.checked = false;
    resumeEditReviewed.disabled = true;
    resumeSaveButton.disabled = true;
    resumePreviewButton.disabled = false;
    renderResumeEditor();
    resumeSaveStatus.textContent = `Saved reviewed resume revision ${saved.version}${saved.replayed ? ' (already saved)' : ''} for job ${job.id}. The revision was read back from MJobs. Nothing was submitted or sent to the employer.`;
    resumePreviewStatus.textContent = 'Saved. Preview again after further edits to create another revision.';
    resumeEditStatus.textContent = `Saved reviewed resume revision ${saved.version}.`;
  } catch {
    if (!captureScopeIsCurrent(scope) || resumeEditState !== state) return;
    state.busy = false;
    renderResumeEditor();
    resumeEditReviewed.disabled = false;
    resumeSaveButton.disabled = !resumeEditReviewed.checked;
    resumeSaveStatus.textContent = 'Save could not be confirmed by durable readback. Nothing was confirmed as saved; reload and review before retrying.';
  }
}

async function previewCoverLetter() {
  const adapter = window.MJobsCompanionDraftReview;
  if (!adapter || !capture || !backendOrigin || matchState !== 'MATCH' || !matchedJob
      || typeof matchedJob.id !== 'string' || !selectedProfileId()) {
    resetCoverPreview('Match this page to a saved job before previewing a cover letter.');
    return;
  }
  const scope = currentCaptureScope();
  const job = matchedJob;
  const style = byId('cover-style').value;
  const length = byId('cover-length').value;
  if (!COVER_STYLES.includes(style) || !COVER_LENGTHS.includes(length)) {
    coverStatus.textContent = 'Choose a supported cover letter style and length.';
    return;
  }
  coverPreviewButton.disabled = true;
  coverResult.hidden = true;
  coverStatus.textContent = 'Preparing and verifying a read-only cover letter preview…';
  const stop = message => {
    if (!captureScopeIsCurrent(scope)) return;
    coverPreviewButton.disabled = false;
    coverStatus.textContent = message;
  };
  try {
    const profile = await apiRequest(`/profiles/${encodeURIComponent(scope.profileId)}`);
    if (!captureScopeIsCurrent(scope)) return;
    if (!profile || profile.id !== scope.profileId || typeof profile.version !== 'string'
        || !Array.isArray(profile.facts)) throw new Error('profile');
    const jobData = await apiRequest(
      `/jobs/${encodeURIComponent(job.id)}?profile_id=${encodeURIComponent(scope.profileId)}`);
    if (!captureScopeIsCurrent(scope)) return;
    if (!jobData || jobData.id !== job.id
        || typeof jobData.cover_letter_preview_fingerprint !== 'string'
        || !/^[0-9a-f]{64}$/.test(jobData.cover_letter_preview_fingerprint)) throw new Error('job');
    const jobFingerprint = jobData.cover_letter_preview_fingerprint;
    const response = await apiRequest(
      `/profiles/${encodeURIComponent(scope.profileId)}/jobs/${encodeURIComponent(job.id)}/cover-letter-preview`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          expected_profile_version: profile.version,
          expected_job_fingerprint: jobFingerprint,
          style, length,
        }),
      });
    if (!captureScopeIsCurrent(scope)) return;
    const identity = {
      canonicalJobId: job.id, profileId: scope.profileId, profileVersion: profile.version,
      jobFingerprint, style, length,
      captureRequestId, captureRevision: scope.revision,
      connectionRevision: scope.connection, backendOrigin: scope.origin,
    };
    const approvedFacts = await adapter.buildApprovedFacts(
      profile, adapter.coverIssuedFingerprints(response));
    if (!captureScopeIsCurrent(scope)) return;
    let previousPreview = null;
    if (coverPreviewState && coverPreviewState.identity) {
      const previous = coverPreviewState.identity;
      if (previous.canonicalJobId === identity.canonicalJobId
          && previous.profileId === identity.profileId
          && previous.profileVersion === identity.profileVersion
          && previous.jobFingerprint === identity.jobFingerprint
          && previous.captureRequestId === identity.captureRequestId
          && previous.captureRevision === identity.captureRevision
          && previous.connectionRevision === identity.connectionRevision
          && previous.backendOrigin === identity.backendOrigin) {
        previousPreview = { identity: previous, previewText: coverPreviewState.previewText };
      }
    }
    const reviewed = adapter.adaptCoverLetterPreview({
      action: 'REVIEW_COVER_LETTER',
      response,
      context: {
        capture: { status: 'MATCH', canonicalJobId: job.id, requestId: captureRequestId, revision: scope.revision },
        profileId: scope.profileId, profileVersion: profile.version,
        jobFingerprint, style, length,
        connectionRevision: scope.connection, backendOrigin: scope.origin,
      },
      authority: { status: 'CHECKED_LOCAL_API', identity, approvedFacts, previousPreview },
    });
    if (!captureScopeIsCurrent(scope)) return;
    if (reviewed.status !== 'READY_FOR_USER_REVIEW') {
      stop('The cover letter preview could not be verified against your approved facts, so it is not shown. Nothing was saved or submitted.');
      return;
    }
    coverPreviewState = {
      identity: reviewed.identity,
      previewText: reviewed.previewText,
      reviewedPreview: reviewed,
      editedReview: null,
      applications: [],
      selectedApplicationId: '',
      saved: false,
      busy: false,
    };
    coverEditor.value = reviewed.previewText;
    coverEditor.disabled = !reviewed.companyClaimsHaveSources;
    coverEditPreviewButton.disabled = !reviewed.companyClaimsHaveSources;
    coverEditStatus.textContent = reviewed.companyClaimsHaveSources
      ? 'Edit the draft, then preview your exact changes before saving.'
      : 'Editing is blocked because the company claim has no source sentence to preserve.';
    byId('cover-before').textContent = reviewed.beforeText === null ? '' : reviewed.beforeText;
    byId('cover-after').textContent = reviewed.previewText;
    byId('cover-claims').textContent = reviewed.companyClaimsText
      || 'This letter includes no company information.';
    byId('cover-diff').textContent = reviewed.beforeText === null
      ? 'No earlier preview to compare.' : adapter.textDiff(reviewed.beforeText, reviewed.previewText);
    byId('cover-baseline-note').textContent = reviewed.beforeText === null
      ? 'First verified preview for this job. Edit the text and preview before saving.'
      : `Compared with your previous verified preview (${reviewed.beforeStyle}, ${reviewed.beforeLength}). Edit and preview your changes before saving.`;
    byId('cover-facts').textContent = reviewed.factEvidence.map(fact =>
      `${fact.factId} — ${fact.source} (${fact.kind})${fact.matchedTerms.length ? ` · matched: ${fact.matchedTerms.join(', ')}` : ''}`).join('\n')
      + `\n${reviewed.factEvidence.length} approved fact${reviewed.factEvidence.length === 1 ? '' : 's'} verified for the current profile revision. Preview only: no document was saved and nothing was submitted.`;
    ensureCoverSaveUi();
    resetCoverSaveControls();
    coverResult.hidden = false;
    coverPreviewButton.disabled = false;
    coverStatus.textContent = 'Cover letter preview ready for your review.';
  } catch {
    stop('Could not prepare a verified cover letter preview. Nothing was saved or submitted.');
  }
}

function previewEditedCoverLetter() {
  const adapter = window.MJobsCompanionDraftReview;
  const state = coverPreviewState;
  if (!adapter || !state || state.busy || !capture || !backendOrigin || matchState !== 'MATCH'
      || !matchedJob || matchedJob.id !== state.identity.canonicalJobId
      || selectedProfileId() !== state.identity.profileId) {
    resetCoverPreview('Match this page to a saved job before editing a cover letter.');
    return;
  }
  const editedText = coverEditor.value.replace(/\n+$/, '');
  const reviewed = adapter.adaptCoverLetterEdit({ reviewed: state.reviewedPreview, text: editedText });
  state.editedReview = null;
  resetCoverSaveControls();
  if (reviewed.status !== 'READY_FOR_REVIEW') {
    coverEditStatus.textContent = 'The edited draft could not be verified. Keep every source-grounded company claim unchanged and review a nonempty draft within the size limit.';
    return;
  }
  state.editedReview = reviewed;
  coverEditor.value = reviewed.afterText;
  state.previewText = reviewed.afterText;
  byId('cover-before').textContent = reviewed.beforeText;
  byId('cover-after').textContent = reviewed.afterText;
  byId('cover-diff').textContent = adapter.textDiff(reviewed.beforeText, reviewed.afterText);
  byId('cover-facts').textContent = reviewed.factEvidence.map(fact =>
    `${fact.factId} — ${fact.source} (${fact.kind})`).join('\n')
    + `\n${reviewed.factEvidence.length} approved fact${reviewed.factEvidence.length === 1 ? '' : 's'} verified for the current profile revision. Company claim source sentences remain visible above.`;
  coverEditStatus.textContent = 'Edited draft preview ready. MJobs will check every added or changed sentence against approved facts and company source sentences before saving.';
}

async function loadCoverLetterApplications() {
  const adapter = window.MJobsCompanionDraftReview;
  const state = coverPreviewState;
  const ui = ensureCoverSaveUi();
  if (!adapter || !state || !state.editedReview || state.busy || !capture || !backendOrigin || matchState !== 'MATCH'
      || !matchedJob || matchedJob.id !== state.identity.canonicalJobId
      || selectedProfileId() !== state.identity.profileId) {
    resetCoverPreview('Match this page to a saved job before approving a cover letter.');
    return;
  }
  const scope = currentCaptureScope();
  const job = matchedJob;
  state.busy = true;
  state.applications = [];
  state.selectedApplicationId = '';
  ui.loadAppsButton.disabled = true;
  ui.fields.hidden = true;
  ui.appSelect.replaceChildren();
  ui.reviewedCheck.checked = false;
  ui.reviewedCheck.disabled = true;
  ui.saveCoverButton.disabled = true;
  ui.saveStatus.textContent = 'Loading eligible applications for this job…';
  try {
    const result = await apiRequest(`/applications?profile_id=${encodeURIComponent(scope.profileId)}`);
    if (!captureScopeIsCurrent(scope) || coverPreviewState !== state) return;
    const rows = result && Array.isArray(result.applications) ? result.applications : [];
    const eligible = [];
    for (const row of rows) {
      const valid = adapter.validateCoverLetterApplication(row, { profileId: scope.profileId, jobId: job.id });
      if (valid) eligible.push(valid);
    }
    state.busy = false;
    ui.loadAppsButton.disabled = false;
    if (!eligible.length) {
      ui.saveStatus.textContent = 'No eligible existing application for this job was found in MJobs. Create or prepare one in MJobs first.';
      return;
    }
    state.applications = eligible;
    for (const app of eligible) {
      const option = document.createElement('option');
      option.value = app.applicationId;
      option.textContent = `${app.state} · document v${app.baseDocumentVersion} · ${app.applicationId.slice(0, 12)}`;
      ui.appSelect.append(option);
    }
    state.selectedApplicationId = eligible[0].applicationId;
    ui.appSelect.value = state.selectedApplicationId;
    ui.fields.hidden = false;
    ui.reviewedCheck.checked = false;
    ui.reviewedCheck.disabled = false;
    ui.saveCoverButton.disabled = true;
    ui.saveStatus.textContent = `Found ${eligible.length} eligible application${eligible.length === 1 ? '' : 's'}. Review this exact preview before approving and saving.`;
  } catch {
    if (!captureScopeIsCurrent(scope) || coverPreviewState !== state) return;
    state.busy = false;
    ui.loadAppsButton.disabled = false;
    ui.saveStatus.textContent = 'Could not load applications from MJobs. Nothing was saved.';
  }
}

async function saveReviewedCoverLetter() {
  const adapter = window.MJobsCompanionDraftReview;
  const state = coverPreviewState;
  const ui = coverSaveUi;
  if (!adapter || !state || !ui || state.busy || state.saved || !ui.reviewedCheck.checked
      || !state.selectedApplicationId || !capture || !backendOrigin || matchState !== 'MATCH'
      || !matchedJob || matchedJob.id !== state.identity.canonicalJobId
      || selectedProfileId() !== state.identity.profileId) return;
  const app = state.applications.find(item => item.applicationId === state.selectedApplicationId);
  if (!app) return;
  const scope = currentCaptureScope();
  const identity = state.identity;
  const appPath = `/profiles/${encodeURIComponent(scope.profileId)}/applications/${encodeURIComponent(app.applicationId)}`;
  state.busy = true;
  ui.loadAppsButton.disabled = true;
  ui.appSelect.disabled = true;
  ui.reviewedCheck.disabled = true;
  ui.saveCoverButton.disabled = true;
  ui.saveStatus.textContent = 'Approving, saving, and reading back the reviewed cover letter…';
  try {
    const reviewedText = state.editedReview.afterText;
    const previewSha256 = await adapter.sha256Hex(reviewedText);
    if (!captureScopeIsCurrent(scope) || coverPreviewState !== state) return;
    const requestDigest = await adapter.sha256Hex(JSON.stringify([
      scope.profileId, app.applicationId, identity.canonicalJobId, app.baseDocumentVersion,
      identity.profileVersion, identity.jobFingerprint,
      identity.style, identity.length, previewSha256,
    ]));
    if (!captureScopeIsCurrent(scope) || coverPreviewState !== state) return;
    const requestId = `cover-letter-review:${requestDigest}`;
    const [freshAppRaw, freshDocsRaw] = await Promise.all([
      apiRequest(appPath),
      apiRequest(`${appPath}/documents`),
    ]);
    if (!captureScopeIsCurrent(scope) || coverPreviewState !== state) return;
    const freshApp = adapter.validateCoverLetterApplication(freshAppRaw, {
      profileId: scope.profileId, jobId: identity.canonicalJobId,
    });
    if (!freshApp || freshApp.applicationId !== app.applicationId
        || freshApp.baseDocumentVersion !== app.baseDocumentVersion
        || freshApp.profileVersion !== app.profileVersion
        || freshApp.state !== app.state) {
      state.busy = false;
      ui.loadAppsButton.disabled = false;
      ui.appSelect.disabled = false;
      ui.reviewedCheck.checked = false;
      ui.reviewedCheck.disabled = false;
      ui.saveCoverButton.disabled = true;
      ui.saveStatus.textContent = 'The application changed in MJobs. Reload the application and preview again before saving.';
      return;
    }
    const existingDocs = freshDocsRaw && Array.isArray(freshDocsRaw.documents) ? freshDocsRaw.documents : null;
    if (!existingDocs) throw new Error('documents');
    const targetVersion = app.baseDocumentVersion + 1;
    const occupied = existingDocs.some(row => row && row.kind === 'cover-letter' && row.version === targetVersion);
    let saved = null;
    let replayed = false;
    if (occupied) {
      saved = await adapter.validateReviewedCoverLetterReadback({
        documents: existingDocs,
        expected: {
          applicationId: app.applicationId, profileId: scope.profileId,
          jobId: identity.canonicalJobId, profileVersion: identity.profileVersion,
          jobFingerprint: identity.jobFingerprint, baseDocumentVersion: app.baseDocumentVersion,
          previewSha256, requestId, style: identity.style, length: identity.length,
        },
      });
      if (!captureScopeIsCurrent(scope) || coverPreviewState !== state) return;
      if (!saved) {
        state.busy = false;
        ui.loadAppsButton.disabled = false;
        ui.appSelect.disabled = false;
        ui.reviewedCheck.checked = false;
        ui.reviewedCheck.disabled = false;
        ui.saveCoverButton.disabled = true;
        ui.saveStatus.textContent = 'A different approved cover letter already exists for the next revision. Review document history in MJobs.';
        return;
      }
      replayed = true;
    } else {
      const receipt = await apiRequest(`${appPath}/cover-letter-reviews`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          expected_profile_version: identity.profileVersion,
          expected_job_fingerprint: identity.jobFingerprint,
          expected_base_document_version: app.baseDocumentVersion,
          style: identity.style,
          length: identity.length,
          preview_sha256: previewSha256,
          reviewed_text: reviewedText,
          request_id: requestId,
        }),
      });
      if (!captureScopeIsCurrent(scope) || coverPreviewState !== state) return;
      const validated = adapter.validateCoverLetterSaveReceipt({
        receipt,
        expected: {
          applicationId: app.applicationId,
          baseDocumentVersion: app.baseDocumentVersion,
          previewSha256,
        },
      });
      if (!validated) throw new Error('receipt');
      const afterDocsRaw = await apiRequest(`${appPath}/documents`);
      if (!captureScopeIsCurrent(scope) || coverPreviewState !== state) return;
      saved = await adapter.validateReviewedCoverLetterReadback({
        documents: afterDocsRaw && Array.isArray(afterDocsRaw.documents) ? afterDocsRaw.documents : null,
        expected: {
          documentId: validated.documentId,
          applicationId: app.applicationId,
          profileId: scope.profileId,
          jobId: identity.canonicalJobId,
          profileVersion: identity.profileVersion,
          jobFingerprint: identity.jobFingerprint,
          baseDocumentVersion: app.baseDocumentVersion,
          previewSha256,
          requestId,
          style: identity.style,
          length: identity.length,
          sha256: validated.sha256,
        },
      });
      if (!captureScopeIsCurrent(scope) || coverPreviewState !== state) return;
      if (!saved) throw new Error('readback');
      replayed = validated.replayed;
    }
    state.busy = false;
    state.saved = true;
    ui.loadAppsButton.disabled = false;
    ui.appSelect.disabled = true;
    ui.reviewedCheck.disabled = true;
    ui.saveCoverButton.disabled = true;
    ui.saveStatus.textContent = `Approved and saved reviewed cover letter revision ${saved.version}${replayed ? ' (already saved)' : ''} for application ${app.applicationId}. The revision was read back from MJobs. Nothing was submitted or sent to the employer.`;
  } catch {
    if (!captureScopeIsCurrent(scope) || coverPreviewState !== state) return;
    state.busy = false;
    ui.loadAppsButton.disabled = false;
    ui.appSelect.disabled = false;
    ui.reviewedCheck.disabled = false;
    ui.saveCoverButton.disabled = !ui.reviewedCheck.checked;
    ui.saveStatus.textContent = 'Save could not be confirmed by durable readback. Nothing was confirmed as saved; reload and review before retrying.';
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
resumeEditLoadButton.addEventListener('click', () => { void loadResumeDraftEditor(); });
resumePreviewButton.addEventListener('click', () => { void previewEditedResume(); });
resumeSaveButton.addEventListener('click', () => { void saveEditedResume(); });
resumeEditReviewed.addEventListener('change', () => {
  const state = resumeEditState;
  resumeSaveButton.disabled = !(state && state.preview && resumeEditReviewed.checked && !state.busy);
});
resumeTemplateSelect.addEventListener('change', () => {
  const state = resumeEditState;
  if (!state || state.busy) return;
  const template = state.templates.find(row => row.template_id === resumeTemplateSelect.value);
  if (!template) return;
  state.templateId = template.template_id;
  state.sections = [...state.sections]
    .sort((left, right) => template.section_order.indexOf(left.section_id)
      - template.section_order.indexOf(right.section_id))
    .map((section, position) => ({ ...section, position }));
  invalidateResumePreview();
  renderResumeEditor();
});
coverPreviewButton.addEventListener('click', () => { void previewCoverLetter(); });
coverEditPreviewButton.addEventListener('click', previewEditedCoverLetter);
coverEditor.addEventListener('input', () => {
  if (!coverPreviewState) return;
  coverPreviewState.editedReview = null;
  resetCoverSaveControls();
  coverEditStatus.textContent = 'Draft changed. Preview your exact edits before saving.';
});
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
