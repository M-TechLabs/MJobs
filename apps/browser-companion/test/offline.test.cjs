const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {
  LEGACY_OFFLINE_KEYS,
  OFFLINE_OPT_IN_KEY,
  bindOfflineFieldCache,
  createOfflineFieldCache,
  createOfflineOptIn,
  inertOfflineStorageKeys,
  isProfileIdentity,
  offlineCacheKey,
  offlineEligibleTokens,
  offlineOptInRecord,
  resolveBoundOfflineFieldCache,
  resolveOfflineFieldCache,
} = require('../core.js');

// The shared contract is read, never copied or edited.
const taxonomy = JSON.parse(fs.readFileSync(
  path.join(__dirname, '..', '..', '..', 'contracts', 'semantic_field_taxonomy.v1.json'), 'utf8'));
const NOW = 1_800_000_000_000;
const DAY_MS = taxonomy.offline_policy.max_age_seconds * 1000;

function entry(field_id, value, overrides = {}) {
  return { field_id, value, verified: true, captured_at_ms: NOW - 1000, ...overrides };
}

function cacheOf(entries) {
  return { contract: taxonomy.schema, contract_version: taxonomy.version, entries };
}

test('only shared-taxonomy offline-allowed standard fields are eligible tokens', () => {
  assert.deepEqual([...offlineEligibleTokens(taxonomy)].sort(),
    ['additional-name', 'family-name', 'given-name', 'name']);
  // email, phone and address fields are standard but not offline-allowed.
  for (const token of ['email', 'tel', 'address-line1', 'address-level2', 'postal-code', 'country-name']) {
    assert.equal(offlineEligibleTokens(taxonomy).has(token), false, token);
  }
  assert.equal(offlineEligibleTokens({ ...taxonomy, version: 2 }).size, 0);
  assert.equal(offlineEligibleTokens({ ...taxonomy, offline_policy: { ...taxonomy.offline_policy, opt_in_required: false } }).size, 0);
  assert.equal(offlineEligibleTokens(undefined).size, 0);
});

test('a cache keeps only verified, approved, offline-eligible reviewed values in the shared shape', () => {
  const cache = createOfflineFieldCache({
    name: ' Example Applicant ', 'given-name': 'Example', email: 'applicant@example.test',
    tel: '555-0100', 'address-line2': 'Suite 2',
  }, taxonomy, NOW);
  assert.deepEqual(cache, cacheOf([
    { field_id: 'full_name', value: 'Example Applicant', verified: true, captured_at_ms: NOW },
    { field_id: 'first_name', value: 'Example', verified: true, captured_at_ms: NOW },
  ]));
  assert.equal(JSON.stringify(cache).includes('applicant@example.test'), false);
  assert.equal(JSON.stringify(cache).includes('555-0100'), false);
  assert.equal(createOfflineFieldCache({ email: 'applicant@example.test' }, taxonomy, NOW), null);
  assert.equal(createOfflineFieldCache({ name: 'x'.repeat(taxonomy.offline_policy.max_value_characters + 1) }, taxonomy, NOW), null);
});

test('resolution requires explicit opt-in and a present cache', () => {
  const cache = cacheOf([entry('first_name', 'Example')]);
  assert.deepEqual(resolveOfflineFieldCache(cache, false, NOW, taxonomy), { status: 'UNAVAILABLE', reason: 'NOT_OPTED_IN', values: {} });
  assert.deepEqual(resolveOfflineFieldCache(undefined, true, NOW, taxonomy), { status: 'UNAVAILABLE', reason: 'ABSENT', values: {} });
  assert.deepEqual(resolveOfflineFieldCache(cache, true, NOW, undefined), { status: 'UNAVAILABLE', reason: 'CONTRACT_UNAVAILABLE', values: {} });
  assert.deepEqual(resolveOfflineFieldCache(cache, true, NOW, taxonomy), {
    status: 'AVAILABLE', reason: 'CACHE_CURRENT', values: { 'given-name': 'Example' },
  });
});

test('an expired cache is unavailable, never partially used', () => {
  const cache = cacheOf([entry('first_name', 'Example'), entry('last_name', 'Applicant', { captured_at_ms: NOW - DAY_MS - 1 })]);
  assert.deepEqual(resolveOfflineFieldCache(cache, true, NOW, taxonomy), { status: 'UNAVAILABLE', reason: 'EXPIRED', values: {} });
});

test('sensitive, unapproved, unverified, malformed or oversized caches require review and fill nothing', () => {
  const unsafe = [
    cacheOf([entry('first_name', 'Example'), entry('email', 'applicant@example.test')]),
    cacheOf([entry('work_authorization', 'Yes')]),
    cacheOf([entry('unknown_field', 'x')]),
    cacheOf([entry('first_name', 'Example', { verified: false })]),
    cacheOf([entry('first_name', 'Example'), entry('first_name', 'Other')]),
    cacheOf([entry('first_name', 'Example', { captured_at_ms: NOW + 60_000 })]),
    cacheOf([entry('first_name', '   ')]),
    cacheOf([{ ...entry('first_name', 'Example'), extra: 'x' }]),
    cacheOf(Array.from({ length: taxonomy.offline_policy.max_cache_entries + 1 }, () => entry('first_name', 'E'))),
    cacheOf([entry('first_name', 'x'.repeat(taxonomy.offline_policy.max_value_characters + 1))]),
    { ...cacheOf([entry('first_name', 'Example')]), contract_version: 2 },
    { ...cacheOf([entry('first_name', 'Example')]), extra: true },
    'not a cache',
  ];
  for (const cache of unsafe) {
    assert.deepEqual(resolveOfflineFieldCache(cache, true, NOW, taxonomy),
      { status: 'REVIEW_REQUIRED', reason: 'UNSAFE_CACHE', values: {} }, JSON.stringify(cache).slice(0, 120));
  }
});

test('the frozen embedded contract prelude used by the built core is accepted', () => {
  const vm = require('node:vm');
  const source = `globalThis.MJobsSemanticTaxonomy = Object.freeze(${JSON.stringify(taxonomy)});\n`
    + fs.readFileSync(path.join(__dirname, '..', 'core.js'), 'utf8');
  const context = { TextEncoder, URL };
  context.globalThis = context;
  vm.runInNewContext(source, context);
  const embedded = context.MJobsSemanticTaxonomy;
  const companion = context.MJobsCompanionCore;
  assert.equal(Object.isFrozen(embedded), true);
  const cache = companion.createOfflineFieldCache({ 'family-name': 'Applicant' }, embedded, NOW);
  assert.equal(companion.resolveOfflineFieldCache(cache, true, NOW, embedded).status, 'AVAILABLE');
  assert.match(fs.readFileSync(path.join(__dirname, '..', 'build.cjs'), 'utf8'),
    /globalThis\.MJobsSemanticTaxonomy = Object\.freeze\(\$\{JSON\.stringify\(taxonomy\)\}\);/);
});

// Offline opt-in and cache are bound to one exact, nonempty profile identity
// and to one never-reused opt-in generation, which also names the cache key.
const PROFILE = 'profile-1';
const ID1 = 'aaaaaaaa-1111-4111-8111-000000000001';
const ID2 = 'aaaaaaaa-2222-4222-8222-000000000002';
const optIn = (profileId = PROFILE, id = ID1) => createOfflineOptIn(profileId, id);
const bound = (record = optIn(), cache = cacheOf([entry('first_name', 'Example')])) => bindOfflineFieldCache(cache, record);

test('profile identities, opt-in records and cache bindings must be exact and nonempty', () => {
  assert.equal(isProfileIdentity(PROFILE), true);
  for (const value of ['', ' ', ' profile-1', 'profile-1 ', 'a\u0000b', 'x'.repeat(201), null, undefined, 1, {}]) {
    assert.equal(isProfileIdentity(value), false, JSON.stringify(value));
    assert.equal(createOfflineOptIn(value, ID1), null);
  }
  for (const id of ['', 'short', 'has space in it here', 'x'.repeat(65), null, 7]) {
    assert.equal(createOfflineOptIn(PROFILE, id), null, JSON.stringify(id));
    assert.equal(offlineCacheKey(id), '');
  }
  assert.deepEqual(optIn(), { profile_id: PROFILE, opt_in_id: ID1 });
  assert.deepEqual(offlineOptInRecord(optIn()), optIn());
  assert.equal(offlineCacheKey(ID1), `offlineNameFillCache:${ID1}`);
  assert.equal(OFFLINE_OPT_IN_KEY, 'offlineNameFillOptIn');
  for (const legacy of [true, 'profile-1', { profile_id: PROFILE }, { profile_id: '', opt_in_id: ID1 },
    { ...optIn(), extra: 1 }, null, undefined]) {
    assert.equal(offlineOptInRecord(legacy), null, JSON.stringify(legacy));
  }
  assert.equal(bindOfflineFieldCache(null, optIn()), null);
  assert.equal(bindOfflineFieldCache(cacheOf([entry('first_name', 'Example')]), { profile_id: PROFILE }), null);
  assert.deepEqual(Object.keys(bound()).sort(), ['cache', 'opt_in_id', 'profile_id']);
});

test('a bound cache is usable only for its exact opted-in profile and opt-in generation', () => {
  assert.deepEqual(resolveBoundOfflineFieldCache(bound(), optIn(), PROFILE, NOW, taxonomy), {
    status: 'AVAILABLE', reason: 'CACHE_CURRENT', values: { 'given-name': 'Example' },
  });
  const cases = [
    [bound(), optIn(), PROFILE, undefined, 'UNAVAILABLE', 'CONTRACT_UNAVAILABLE'],
    [bound(), optIn(), '', taxonomy, 'UNAVAILABLE', 'NO_PROFILE'],
    [bound(), optIn(), ' profile-1', taxonomy, 'UNAVAILABLE', 'NO_PROFILE'],
    [bound(), true, PROFILE, taxonomy, 'UNAVAILABLE', 'NOT_OPTED_IN'],
    [bound(), { profile_id: PROFILE }, PROFILE, taxonomy, 'UNAVAILABLE', 'NOT_OPTED_IN'],
    [bound(), undefined, PROFILE, taxonomy, 'UNAVAILABLE', 'NOT_OPTED_IN'],
    [bound(), optIn('profile-2'), PROFILE, taxonomy, 'UNAVAILABLE', 'NOT_OPTED_IN'],
    [undefined, optIn(), PROFILE, taxonomy, 'UNAVAILABLE', 'ABSENT'],
    [bound(optIn('profile-2')), optIn(), PROFILE, taxonomy, 'REVIEW_REQUIRED', 'PROFILE_MISMATCH'],
    // A cache from a replaced opt-in generation is never trusted.
    [bound(optIn(PROFILE, ID2)), optIn(), PROFILE, taxonomy, 'REVIEW_REQUIRED', 'UNSAFE_CACHE'],
    // Legacy unbound and profile-only caches are never trusted.
    [cacheOf([entry('first_name', 'Example')]), optIn(), PROFILE, taxonomy, 'REVIEW_REQUIRED', 'UNSAFE_CACHE'],
    [{ profile_id: PROFILE, cache: cacheOf([entry('first_name', 'Example')]) }, optIn(), PROFILE, taxonomy, 'REVIEW_REQUIRED', 'UNSAFE_CACHE'],
    [{ ...bound(), extra: true }, optIn(), PROFILE, taxonomy, 'REVIEW_REQUIRED', 'UNSAFE_CACHE'],
    [bound(optIn(), cacheOf([entry('email', 'applicant@example.test')])), optIn(), PROFILE, taxonomy, 'REVIEW_REQUIRED', 'UNSAFE_CACHE'],
  ];
  for (const [stored, record, active, contract, status, reason] of cases) {
    assert.deepEqual(resolveBoundOfflineFieldCache(stored, record, active, NOW, contract), { status, reason, values: {} },
      `${reason} ${JSON.stringify(record)} ${active}`);
  }
  const old = bound(optIn(), cacheOf([entry('first_name', 'Example', { captured_at_ms: NOW - DAY_MS - 1 })]));
  assert.deepEqual(resolveBoundOfflineFieldCache(old, optIn(), PROFILE, NOW, taxonomy),
    { status: 'UNAVAILABLE', reason: 'EXPIRED', values: {} });
});

test('only legacy keys and caches not owned by the current opt-in are inert', () => {
  const items = {
    profileId: PROFILE, backendOrigin: 'http://127.0.0.1:8000',
    offlineOptIn: true, offlineFieldCache: {}, offlineNameFillOptIn: optIn(),
    [offlineCacheKey(ID1)]: bound(), [offlineCacheKey(ID2)]: bound(optIn(PROFILE, ID2)),
  };
  assert.deepEqual(inertOfflineStorageKeys(items, optIn()).sort(),
    [offlineCacheKey(ID2), ...LEGACY_OFFLINE_KEYS].sort());
  // Without a valid opt-in every cache is inert; other settings are never touched.
  for (const record of [undefined, true, { profile_id: PROFILE }]) {
    assert.deepEqual(inertOfflineStorageKeys(items, record).sort(),
      [offlineCacheKey(ID1), offlineCacheKey(ID2), ...LEGACY_OFFLINE_KEYS].sort());
  }
  assert.deepEqual(inertOfflineStorageKeys(null, optIn()), []);
});
