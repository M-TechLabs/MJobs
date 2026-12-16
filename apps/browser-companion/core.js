(function attachCompanionCore(root) {
  'use strict';

  const MAX_CAPTURE_TEXT = 50_000;
  const SECRET_QUERY_KEY = /(?:token|session|auth|password|secret|credential|access[_-]?key|api[_-]?key|authorization|cookie|jwt|csrf|xsrf|signature|(?:^|[_-])sig(?:$|[_-]))/i;

  function validateBackendOrigin(value) {
    if (typeof value !== 'string' || !value.trim()) {
      throw new Error('Enter a loopback MJobs API origin.');
    }
    let parsed;
    try {
      parsed = new URL(value.trim());
    } catch {
      throw new Error('Enter a valid loopback MJobs API origin.');
    }
    if (parsed.protocol !== 'http:' || !['localhost', '127.0.0.1'].includes(parsed.hostname)
        || parsed.username || parsed.password || parsed.pathname !== '/' || parsed.search || parsed.hash) {
      throw new Error('Only an HTTP localhost or 127.0.0.1 origin is allowed.');
    }
    return parsed.origin;
  }

  function cleanPageUrl(value) {
    let parsed;
    try {
      parsed = new URL(value);
    } catch {
      throw new Error('The captured page URL is invalid.');
    }
    if (!['http:', 'https:'].includes(parsed.protocol) || !parsed.hostname || parsed.username || parsed.password) {
      throw new Error('Only public HTTP or HTTPS job pages can be captured.');
    }
    for (const key of [...parsed.searchParams.keys()]) {
      if (SECRET_QUERY_KEY.test(key)) parsed.searchParams.delete(key);
    }
    const segments = parsed.pathname.split('/');
    for (let index = 0; index < segments.length - 1; index += 1) {
      let segment;
      try { segment = decodeURIComponent(segments[index]).toLowerCase(); } catch { segment = ''; }
      if (SECRET_QUERY_KEY.test(segment)) segments[index + 1] = '[REDACTED]';
    }
    parsed.pathname = segments.join('/');
    parsed.hash = '';
    return parsed.toString();
  }

  function normalized(value) {
    return typeof value === 'string'
      ? value.normalize('NFKC').trim().replace(/\s+/g, ' ').toLocaleLowerCase()
      : '';
  }

  function resolveCanonicalJob(capture, jobs) {
    const title = normalized(capture && capture.title);
    const company = normalized(capture && capture.company);
    if (!title || !company || !Array.isArray(jobs)) return { status: 'INCOMPLETE' };
    if (jobs.length >= 500) return { status: 'INCOMPLETE' };
    if (jobs.some(job => !job || typeof job.id !== 'string' || typeof job.title !== 'string'
        || typeof (job.company || job.company_name) !== 'string')) {
      return { status: 'INCOMPLETE' };
    }
    const matches = jobs.filter(job => normalized(job && job.title) === title
      && normalized(job && (job.company || job.company_name)) === company);
    if (matches.length === 1) return { status: 'MATCH', job: matches[0] };
    if (matches.length > 1) return { status: 'AMBIGUOUS' };
    return { status: 'NONE' };
  }

  function createManualCapturePayload(capture, profileId, requestId) {
    const title = typeof capture.title === 'string' ? capture.title.trim() : '';
    const company = typeof capture.company === 'string' ? capture.company.trim() : '';
    const description = typeof capture.description === 'string' ? capture.description.trim() : '';
    const location = typeof capture.location === 'string' && capture.location.trim()
      ? capture.location.trim()
      : 'Unknown';
    if (!requestId || requestId.trim() !== requestId || requestId.length > 64) {
      throw new Error('The capture request key is invalid.');
    }
    if (!title || title.length > 500 || !company || company.length > 200
        || !description || description.length > MAX_CAPTURE_TEXT || location.length > 1000) {
      throw new Error('Review a title, company, and description within the MJobs field limits.');
    }
    const pageUrl = cleanPageUrl(capture.pageUrl);
    const applicationUrl = typeof capture.applicationUrl === 'string' && capture.applicationUrl.trim()
      ? cleanPageUrl(capture.applicationUrl.trim())
      : null;
    const pageHostname = new URL(pageUrl).hostname;
    const extractionSource = ['JOBPOSTING_SCHEMA', 'USER_SELECTED_TEXT', 'PAGE_TITLE'].includes(capture.extractionSource)
      ? capture.extractionSource
      : 'UNKNOWN';
    return {
      request_id: requestId,
      title,
      company,
      description,
      location,
      remote_type: 'UNKNOWN',
      reference_url: pageUrl,
      application_url: applicationUrl,
      profile_id: profileId || null,
      discovery_origin: pageHostname,
      source_details: {
        capture_method: 'BROWSER_COMPANION',
        extraction_source: extractionSource,
      },
    };
  }

  function createSafeAutofillValues(profile) {
    const contact = profile && typeof profile.contact === 'object' && profile.contact
      ? profile.contact
      : {};
    const firstPhone = Array.isArray(contact.phones) ? contact.phones[0] : '';
    const candidates = {
      name: [profile && profile.name, 200],
      'given-name': [contact.first_name, 200],
      'additional-name': [contact.middle_name, 200],
      'family-name': [contact.last_name, 200],
      email: [profile && profile.email, 320],
      tel: [firstPhone, 64],
      'address-line1': [contact.address_line1, 250],
      'address-line2': [contact.address_line2, 250],
      'address-level2': [contact.city, 100],
      'address-level1': [contact.state, 100],
      'postal-code': [contact.postal_code, 32],
      'country-name': [contact.country, 100],
    };
    const values = {};
    for (const [key, [candidate, limit]] of Object.entries(candidates)) {
      if (typeof candidate !== 'string') continue;
      const value = candidate.trim().slice(0, limit);
      if (value) values[key] = value;
    }
    return values;
  }

  // Companion contact tokens and the shared taxonomy field they represent.
  // The shared contract alone decides which of these may be kept offline.
  const TOKEN_FIELD_IDS = Object.freeze({
    name: 'full_name',
    'given-name': 'first_name',
    'additional-name': 'middle_name',
    'family-name': 'last_name',
    email: 'email',
    tel: 'phone',
    'address-line1': 'address',
    'address-level2': 'city',
    'address-level1': 'state',
    'postal-code': 'postal_code',
    'country-name': 'country',
  });
  const TAXONOMY_SCHEMA = 'mjobs.semantic-field-taxonomy';
  const CACHE_KEYS = ['contract', 'contract_version', 'entries'];
  const ENTRY_KEYS = ['field_id', 'value', 'verified', 'captured_at_ms'];

  function plainRecordWithKeys(value, keys) {
    if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
    const prototype = Object.getPrototypeOf(value);
    if (prototype !== Object.prototype && prototype !== null) return false;
    const own = Object.keys(value);
    return own.length === keys.length && keys.every(key => {
      const descriptor = Object.getOwnPropertyDescriptor(value, key);
      return !!descriptor && Object.hasOwn(descriptor, 'value');
    });
  }

  function offlinePolicy(taxonomy) {
    const policy = taxonomy && taxonomy.offline_policy;
    if (!taxonomy || taxonomy.schema !== TAXONOMY_SCHEMA || taxonomy.version !== 1
        || !Array.isArray(taxonomy.fields) || !policy
        || policy.opt_in_required !== true || policy.verified_entries_only !== true) return null;
    for (const key of ['max_cache_entries', 'max_cache_bytes', 'max_value_characters', 'max_age_seconds']) {
      if (!Number.isInteger(policy[key]) || policy[key] < 1) return null;
    }
    return policy;
  }

  function offlineFieldIds(taxonomy) {
    if (!offlinePolicy(taxonomy)) return new Set();
    return new Set(taxonomy.fields
      .filter(field => field && typeof field.id === 'string' && field.offline_allowed === true
        && field.classification === 'standard')
      .map(field => field.id));
  }

  function offlineEligibleTokens(taxonomy) {
    const allowed = offlineFieldIds(taxonomy);
    return new Set(Object.keys(TOKEN_FIELD_IDS).filter(token => allowed.has(TOKEN_FIELD_IDS[token])));
  }

  // Build the shared mapper's cache shape from values the user reviewed and
  // approved. Fields the contract does not allow offline are never stored.
  function createOfflineFieldCache(reviewedValues, taxonomy, nowMs) {
    const policy = offlinePolicy(taxonomy);
    if (!policy || !reviewedValues || typeof reviewedValues !== 'object'
        || !Number.isFinite(nowMs) || nowMs < 0) return null;
    const tokens = offlineEligibleTokens(taxonomy);
    const entries = [];
    for (const [token, raw] of Object.entries(reviewedValues)) {
      if (!tokens.has(token) || typeof raw !== 'string' || !raw.trim()) continue;
      const value = raw.trim();
      if (value.length > policy.max_value_characters) return null;
      entries.push({ field_id: TOKEN_FIELD_IDS[token], value, verified: true, captured_at_ms: nowMs });
    }
    if (!entries.length || entries.length > policy.max_cache_entries) return null;
    const cache = { contract: TAXONOMY_SCHEMA, contract_version: 1, entries };
    if (new TextEncoder().encode(JSON.stringify(cache)).byteLength > policy.max_cache_bytes) return null;
    return cache;
  }

  function offlineResult(status, reason, values = {}) {
    return { status, reason, values };
  }

  // Fail closed: anything not provably current, verified and offline-allowed
  // is unavailable or needs review, and then no cached value is used at all.
  function resolveOfflineFieldCache(cache, optedIn, nowMs, taxonomy) {
    const policy = offlinePolicy(taxonomy);
    if (!policy) return offlineResult('UNAVAILABLE', 'CONTRACT_UNAVAILABLE');
    if (optedIn !== true) return offlineResult('UNAVAILABLE', 'NOT_OPTED_IN');
    if (cache === undefined || cache === null) return offlineResult('UNAVAILABLE', 'ABSENT');
    const unsafe = offlineResult('REVIEW_REQUIRED', 'UNSAFE_CACHE');
    if (!Number.isFinite(nowMs) || nowMs < 0) return unsafe;
    try {
      if (!plainRecordWithKeys(cache, CACHE_KEYS) || cache.contract !== TAXONOMY_SCHEMA
          || cache.contract_version !== 1 || !Array.isArray(cache.entries)
          || !cache.entries.length || cache.entries.length > policy.max_cache_entries) return unsafe;
      const allowed = offlineFieldIds(taxonomy);
      const tokenFor = new Map(Object.entries(TOKEN_FIELD_IDS).map(([token, id]) => [id, token]));
      const values = {};
      const seen = new Set();
      let expired = false;
      let bytes = 0;
      for (let index = 0; index < cache.entries.length; index += 1) {
        const descriptor = Object.getOwnPropertyDescriptor(cache.entries, String(index));
        const item = descriptor && Object.hasOwn(descriptor, 'value') ? descriptor.value : null;
        if (!plainRecordWithKeys(item, ENTRY_KEYS) || typeof item.field_id !== 'string'
            || typeof item.value !== 'string' || item.verified !== true
            || typeof item.captured_at_ms !== 'number' || !Number.isFinite(item.captured_at_ms)
            || item.value.length > policy.max_value_characters || !item.value.trim()
            || seen.has(item.field_id) || !allowed.has(item.field_id) || !tokenFor.has(item.field_id)
            || item.captured_at_ms < 0 || item.captured_at_ms > nowMs) return unsafe;
        seen.add(item.field_id);
        bytes += new TextEncoder().encode(JSON.stringify({
          field_id: item.field_id, value: item.value, verified: true, captured_at_ms: item.captured_at_ms,
        })).byteLength;
        if (bytes > policy.max_cache_bytes) return unsafe;
        if (nowMs - item.captured_at_ms > policy.max_age_seconds * 1000) expired = true;
        values[tokenFor.get(item.field_id)] = item.value.trim();
      }
      if (expired) return offlineResult('UNAVAILABLE', 'EXPIRED');
      return offlineResult('AVAILABLE', 'CACHE_CURRENT', values);
    } catch {
      return unsafe;
    }
  }

  // Offline consent and the optional cached names live in one extension-origin
  // IndexedDB store: a 'consent' record and at most one 'names' record. Every
  // change is a short readwrite transaction that reads both records and applies
  // one of the pure plans below, so each queued intent is compared with the
  // consent generation, revision and profile it captured, inside that same
  // transaction. Every committed change advances the consent revision; a names
  // record is usable only while it is bound to the current generation and
  // revision. Nothing here touches chrome.storage or a web page.
  const CONSENT_SCHEMA = 'mjobs.offline-name-fill-consent';
  const NAMES_SCHEMA = 'mjobs.offline-name-fill-names';
  const CONSENT_KEYS = ['schema', 'version', 'revision', 'opted_in', 'profile_id', 'generation', 'updated_at_ms'];
  const NAMES_KEYS = ['schema', 'version', 'profile_id', 'generation', 'revision', 'write_id', 'cache'];
  // chrome.storage.local keys written by earlier unreleased candidates. They are
  // never read as consent or values, only removed.
  const LEGACY_OFFLINE_KEYS = Object.freeze(['offlineOptIn', 'offlineFieldCache', 'offlineNameFillOptIn']);
  const LEGACY_OFFLINE_CACHE_KEY = /^offlineNameFillCache:[A-Za-z0-9-]{16,64}$/;

  function isProfileIdentity(value) {
    return typeof value === 'string' && value.length > 0 && value.length <= 200
      && value === value.trim() && !/[\u0000-\u001f\u007f]/.test(value);
  }

  function isRecordId(value) {
    return typeof value === 'string' && /^[A-Za-z0-9-]{16,64}$/.test(value);
  }

  function isRevision(value) {
    return Number.isSafeInteger(value) && value >= 0;
  }

  function consentRecordIsValid(raw) {
    try {
      if (!plainRecordWithKeys(raw, CONSENT_KEYS) || raw.schema !== CONSENT_SCHEMA || raw.version !== 1
          || !isRevision(raw.revision) || typeof raw.opted_in !== 'boolean'
          || !Number.isFinite(raw.updated_at_ms)) return false;
      return raw.opted_in
        ? isProfileIdentity(raw.profile_id) && isRecordId(raw.generation)
        : raw.profile_id === null && raw.generation === null;
    } catch {
      return false;
    }
  }

  // Absent consent is off at revision 0. Malformed consent is never trusted:
  // it is treated as off at revision 0 and replaced by the next committed change.
  function offlineConsentView(state) {
    const raw = state && state.consent;
    if (raw !== undefined && raw !== null && consentRecordIsValid(raw)) {
      return { valid: true, revision: raw.revision, opted_in: raw.opted_in, profile_id: raw.profile_id, generation: raw.generation };
    }
    return { valid: raw === undefined || raw === null, revision: 0, opted_in: false, profile_id: null, generation: null };
  }

  function namesRecordIsShaped(raw) {
    try {
      return plainRecordWithKeys(raw, NAMES_KEYS) && raw.schema === NAMES_SCHEMA && raw.version === 1
        && isProfileIdentity(raw.profile_id) && isRecordId(raw.generation) && isRevision(raw.revision)
        && isRecordId(raw.write_id);
    } catch {
      return false;
    }
  }

  function namesBoundToConsent(state) {
    const names = state && state.names;
    if (!namesRecordIsShaped(names)) return false;
    const consent = offlineConsentView(state);
    return consent.opted_in && names.profile_id === consent.profile_id
      && names.generation === consent.generation && names.revision === consent.revision;
  }

  function consentRecord(revision, profileId, generation, nowMs) {
    const optedIn = profileId !== null;
    return {
      schema: CONSENT_SCHEMA, version: 1, revision, opted_in: optedIn,
      profile_id: optedIn ? profileId : null, generation: optedIn ? generation : null,
      updated_at_ms: Number.isFinite(nowMs) ? nowMs : 0,
    };
  }

  function hasNames(state) {
    return !!state && state.names !== undefined && state.names !== null;
  }

  // Explicit opt-in. Bound to the consent revision the panel displayed; a new
  // opt-in always gets a fresh generation and starts with no names.
  function planOfflineOptIn(state, intent, fresh) {
    if (!intent || !isProfileIdentity(intent.profileId)) return { outcome: 'NO_PROFILE' };
    if (!fresh || !isRecordId(fresh.generation)) return { outcome: 'INVALID' };
    const consent = offlineConsentView(state);
    if (!isRevision(intent.observedRevision) || consent.revision !== intent.observedRevision) return { outcome: 'STALE' };
    // A panel re-enabling after its own opt-out or Remove could not be
    // confirmed asks for a genuinely new generation, so old names are dropped.
    if (consent.opted_in && consent.profile_id === intent.profileId && intent.forceNewGeneration !== true) {
      return { outcome: 'ALREADY_ON' };
    }
    return {
      outcome: 'OPTED_IN',
      consent: consentRecord(consent.revision + 1, intent.profileId, fresh.generation, fresh.nowMs),
      names: null,
    };
  }

  // Opt-out revokes only generations the panel displayed or itself created,
  // captured when the user acted, together with their names. A retry can
  // therefore never revoke a newer explicit opt-in made elsewhere.
  function planOfflineOptOut(state, intent, fresh) {
    const consent = offlineConsentView(state);
    const nowMs = fresh && fresh.nowMs;
    if (!consent.opted_in) {
      const plan = { outcome: 'ALREADY_OFF' };
      if (hasNames(state)) plan.names = null;
      if (!consent.valid) plan.consent = consentRecord(consent.revision + 1, null, null, nowMs);
      return plan;
    }
    const generations = intent && Array.isArray(intent.generations) ? intent.generations.filter(isRecordId) : [];
    if (!generations.includes(consent.generation)) {
      return { outcome: 'STALE_NEWER_CONSENT' };
    }
    return { outcome: 'OPTED_OUT', consent: consentRecord(consent.revision + 1, null, null, nowMs), names: null };
  }

  // Save reviewed names for the exact consent generation and revision the
  // panel captured. Any opt-out, opt-in, Remove, cleanup or other save since
  // then changed the revision, so this save stores nothing.
  function planOfflineSave(state, intent, fresh) {
    const consent = offlineConsentView(state);
    if (!intent || !fresh || !isRecordId(fresh.writeId) || !intent.cache) return { outcome: 'INVALID' };
    if (!consent.opted_in || consent.profile_id !== intent.profileId || consent.generation !== intent.generation
        || consent.revision !== intent.revision) return { outcome: 'STALE' };
    const revision = consent.revision + 1;
    return {
      outcome: 'SAVED',
      consent: consentRecord(revision, consent.profile_id, consent.generation, fresh.nowMs),
      names: {
        schema: NAMES_SCHEMA, version: 1, profile_id: consent.profile_id, generation: consent.generation,
        revision, write_id: fresh.writeId, cache: intent.cache,
      },
    };
  }

  // Explicit Remove keeps the opt-in, deletes its names and advances the
  // revision. It never removes names saved after the revision it captured.
  function planOfflineRemove(state, intent, fresh) {
    const consent = offlineConsentView(state);
    if (!consent.opted_in) return hasNames(state) ? { outcome: 'REMOVED', names: null } : { outcome: 'NOTHING_TO_REMOVE' };
    if (!intent || intent.generation !== consent.generation || intent.revision !== consent.revision) return { outcome: 'STALE' };
    return {
      outcome: 'REMOVED',
      consent: consentRecord(consent.revision + 1, consent.profile_id, consent.generation, fresh && fresh.nowMs),
      names: null,
    };
  }

  // Remove an expired or invalid names record. Names not bound to the current
  // consent can never be used and are removed outright. Bound names are removed
  // only if they are still exactly the record that was judged; a newer save has
  // a newer revision and write id and is kept.
  function planOfflineCleanup(state, intent, fresh) {
    if (!hasNames(state)) return { outcome: 'NOTHING_TO_REMOVE' };
    if (!namesBoundToConsent(state)) return { outcome: 'CLEANED', names: null };
    const consent = offlineConsentView(state);
    if (!intent || intent.generation !== consent.generation || intent.revision !== consent.revision
        || intent.writeId !== state.names.write_id) return { outcome: 'STALE' };
    return {
      outcome: 'CLEANED',
      consent: consentRecord(consent.revision + 1, consent.profile_id, consent.generation, fresh && fresh.nowMs),
      names: null,
    };
  }

  // Resolve usable offline values for the active profile from one snapshot.
  // binding identifies the exact names record so later rechecks and cleanup
  // are bound to it.
  function resolveOfflineNames(state, activeProfileId, nowMs, taxonomy) {
    const names = state && state.names;
    const binding = namesRecordIsShaped(names)
      ? { profile_id: names.profile_id, generation: names.generation, revision: names.revision, write_id: names.write_id }
      : null;
    const result = (status, reason, values = {}) => ({ status, reason, values, binding });
    if (!offlinePolicy(taxonomy)) return result('UNAVAILABLE', 'CONTRACT_UNAVAILABLE');
    if (!isProfileIdentity(activeProfileId)) return result('UNAVAILABLE', 'NO_PROFILE');
    const consent = offlineConsentView(state);
    if (!consent.opted_in || consent.profile_id !== activeProfileId) return result('UNAVAILABLE', 'NOT_OPTED_IN');
    if (!hasNames(state)) return result('UNAVAILABLE', 'ABSENT');
    if (!binding) return result('REVIEW_REQUIRED', 'UNSAFE_CACHE');
    if (names.profile_id !== activeProfileId) return result('REVIEW_REQUIRED', 'PROFILE_MISMATCH');
    if (!namesBoundToConsent(state)) return result('REVIEW_REQUIRED', 'UNSAFE_CACHE');
    const resolved = resolveOfflineFieldCache(names.cache, true, nowMs, taxonomy);
    return { ...resolved, binding };
  }

  // Exact legacy chrome.storage.local keys to remove. Settings such as the
  // backend origin and selected profile, and unrelated keys, are never listed.
  function legacyOfflineStorageKeys(items) {
    if (!items || typeof items !== 'object') return [];
    return Object.keys(items).filter(key => LEGACY_OFFLINE_KEYS.includes(key) || LEGACY_OFFLINE_CACHE_KEY.test(key));
  }

  const api = {
    LEGACY_OFFLINE_KEYS,
    cleanPageUrl,
    createManualCapturePayload,
    createOfflineFieldCache,
    createSafeAutofillValues,
    isProfileIdentity,
    legacyOfflineStorageKeys,
    offlineConsentView,
    offlineEligibleTokens,
    planOfflineCleanup,
    planOfflineOptIn,
    planOfflineOptOut,
    planOfflineRemove,
    planOfflineSave,
    resolveCanonicalJob,
    resolveOfflineFieldCache,
    resolveOfflineNames,
    validateBackendOrigin,
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  root.MJobsCompanionCore = api;
})(globalThis);
