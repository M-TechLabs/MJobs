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

  // Offline opt-in and cache are bound to one exact, nonempty MJobs profile
  // identity and to one opt-in generation. Each opt-in gets a fresh random
  // opt_in_id that is never reused, and its cache lives only under the storage
  // key derived from that id. A cache whose opt-in is gone or replaced can
  // therefore never become usable again, so removing it cannot erase a newer
  // valid cache. Unbound, legacy and foreign records never match.
  const OFFLINE_OPT_IN_KEY = 'offlineNameFillOptIn';
  const OFFLINE_CACHE_KEY_PREFIX = 'offlineNameFillCache:';
  // Storage keys written by earlier unreleased candidates; nothing writes them now.
  const LEGACY_OFFLINE_KEYS = Object.freeze(['offlineOptIn', 'offlineFieldCache']);
  const BOUND_OPT_IN_KEYS = ['profile_id', 'opt_in_id'];
  const BOUND_CACHE_KEYS = ['profile_id', 'opt_in_id', 'cache'];

  function isProfileIdentity(value) {
    return typeof value === 'string' && value.length > 0 && value.length <= 200
      && value === value.trim() && !/[\u0000-\u001f\u007f]/.test(value);
  }

  function isOptInId(value) {
    return typeof value === 'string' && /^[A-Za-z0-9-]{16,64}$/.test(value);
  }

  function createOfflineOptIn(profileId, optInId) {
    return isProfileIdentity(profileId) && isOptInId(optInId) ? { profile_id: profileId, opt_in_id: optInId } : null;
  }

  // A validated copy of a stored opt-in record, or null for legacy/unbound data.
  function offlineOptInRecord(record) {
    try {
      if (!plainRecordWithKeys(record, BOUND_OPT_IN_KEYS) || !isProfileIdentity(record.profile_id)
          || !isOptInId(record.opt_in_id)) return null;
      return { profile_id: record.profile_id, opt_in_id: record.opt_in_id };
    } catch {
      return null;
    }
  }

  function offlineCacheKey(optInId) {
    return isOptInId(optInId) ? `${OFFLINE_CACHE_KEY_PREFIX}${optInId}` : '';
  }

  function bindOfflineFieldCache(cache, optIn) {
    const record = offlineOptInRecord(optIn);
    if (!cache || !record) return null;
    return { profile_id: record.profile_id, opt_in_id: record.opt_in_id, cache };
  }

  // Storage keys that can never be used again: legacy keys, and every offline
  // cache key not owned by the current opt-in. Pass a snapshot of all items
  // read BEFORE the opt-in record: a cache is written only after its opt-in,
  // so a cache in the snapshot whose opt-in is current is always kept.
  function inertOfflineStorageKeys(items, optIn) {
    if (!items || typeof items !== 'object') return [];
    const record = offlineOptInRecord(optIn);
    const keep = record ? offlineCacheKey(record.opt_in_id) : '';
    return Object.keys(items).filter(key => LEGACY_OFFLINE_KEYS.includes(key)
      || (key.startsWith(OFFLINE_CACHE_KEY_PREFIX) && key !== keep));
  }

  // Resolve the stored cache for the active profile identity. Only an opt-in
  // bound to exactly that identity, and a cache bound to that same profile and
  // opt-in generation, can be used.
  function resolveBoundOfflineFieldCache(stored, optIn, activeProfileId, nowMs, taxonomy) {
    if (!offlinePolicy(taxonomy)) return offlineResult('UNAVAILABLE', 'CONTRACT_UNAVAILABLE');
    if (!isProfileIdentity(activeProfileId)) return offlineResult('UNAVAILABLE', 'NO_PROFILE');
    const record = offlineOptInRecord(optIn);
    if (!record || record.profile_id !== activeProfileId) return offlineResult('UNAVAILABLE', 'NOT_OPTED_IN');
    if (stored === undefined || stored === null) return offlineResult('UNAVAILABLE', 'ABSENT');
    try {
      if (!plainRecordWithKeys(stored, BOUND_CACHE_KEYS) || !isProfileIdentity(stored.profile_id)
          || !isOptInId(stored.opt_in_id)) {
        return offlineResult('REVIEW_REQUIRED', 'UNSAFE_CACHE');
      }
      if (stored.profile_id !== activeProfileId) return offlineResult('REVIEW_REQUIRED', 'PROFILE_MISMATCH');
      if (stored.opt_in_id !== record.opt_in_id) return offlineResult('REVIEW_REQUIRED', 'UNSAFE_CACHE');
      return resolveOfflineFieldCache(stored.cache, true, nowMs, taxonomy);
    } catch {
      return offlineResult('REVIEW_REQUIRED', 'UNSAFE_CACHE');
    }
  }

  const api = {
    LEGACY_OFFLINE_KEYS,
    OFFLINE_OPT_IN_KEY,
    bindOfflineFieldCache,
    cleanPageUrl,
    createManualCapturePayload,
    createOfflineFieldCache,
    createOfflineOptIn,
    inertOfflineStorageKeys,
    isProfileIdentity,
    offlineCacheKey,
    offlineOptInRecord,
    resolveBoundOfflineFieldCache,
    createSafeAutofillValues,
    offlineEligibleTokens,
    resolveCanonicalJob,
    resolveOfflineFieldCache,
    validateBackendOrigin,
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  root.MJobsCompanionCore = api;
})(globalThis);
