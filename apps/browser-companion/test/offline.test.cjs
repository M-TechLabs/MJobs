const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {
  LEGACY_OFFLINE_KEYS,
  createOfflineFieldCache,
  isProfileIdentity,
  legacyOfflineStorageKeys,
  offlineConsentView,
  offlineEligibleTokens,
  planOfflineCleanup,
  planOfflineOptIn,
  planOfflineOptOut,
  planOfflineRemove,
  planOfflineSave,
  resolveOfflineFieldCache,
  resolveOfflineNames,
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

// MJ-REF-019 / #389: the IndexedDB consent authority is driven by pure plans.
// apply() stands in for one committed readwrite transaction.
const PROFILE = 'profile-1';
const G1 = 'aaaaaaaa-1111-4111-8111-000000000001';
const G2 = 'aaaaaaaa-2222-4222-8222-000000000002';
const W1 = 'bbbbbbbb-1111-4111-8111-000000000001';
const W2 = 'bbbbbbbb-2222-4222-8222-000000000002';
const nameCache = (captured = NOW - 1000) => cacheOf([entry('first_name', 'Example', { captured_at_ms: captured })]);

function apply(state, plan) {
  const next = { ...state };
  if (plan.consent !== undefined) next.consent = plan.consent;
  if (plan.names === null) delete next.names;
  else if (plan.names !== undefined) next.names = plan.names;
  return next;
}

function optedIn(profileId = PROFILE, generation = G1) {
  return apply({}, planOfflineOptIn({}, { profileId, observedRevision: 0 }, { generation, nowMs: NOW }));
}

function saved(state, writeId = W1, cache = nameCache()) {
  const view = offlineConsentView(state);
  return apply(state, planOfflineSave(state,
    { profileId: view.profile_id, generation: view.generation, revision: view.revision, cache }, { writeId, nowMs: NOW }));
}

test('profile identities must be exact and nonempty', () => {
  assert.equal(isProfileIdentity(PROFILE), true);
  for (const value of ['', ' ', ' profile-1', 'profile-1 ', 'a\u0000b', 'x'.repeat(201), null, undefined, 1, {}]) {
    assert.equal(isProfileIdentity(value), false, JSON.stringify(value));
    assert.equal(planOfflineOptIn({}, { profileId: value, observedRevision: 0 }, { generation: G1 }).outcome, 'NO_PROFILE');
  }
});

test('a fresh opt-in starts with no names and a new generation; repeated opt-in is bound to its revision', () => {
  const state = optedIn();
  assert.deepEqual(offlineConsentView(state), { valid: true, revision: 1, opted_in: true, profile_id: PROFILE, generation: G1 });
  assert.equal(state.names, undefined);
  assert.equal(planOfflineOptIn(state, { profileId: PROFILE, observedRevision: 1 }, { generation: G2 }).outcome, 'ALREADY_ON');
  // A stale opt-in captured before the current revision changes nothing.
  assert.deepEqual(planOfflineOptIn(state, { profileId: 'profile-2', observedRevision: 0 }, { generation: G2 }), { outcome: 'STALE' });
  // Opting in for another profile at the displayed revision replaces consent and drops names.
  const withNames = saved(state);
  const switched = planOfflineOptIn(withNames, { profileId: 'profile-2', observedRevision: 2 }, { generation: G2, nowMs: NOW });
  assert.equal(switched.outcome, 'OPTED_IN');
  assert.equal(switched.names, null);
  assert.equal(switched.consent.generation, G2);
  assert.equal(switched.consent.revision, 3);
});

test('opt-out revokes only the displayed generation and deletes its names in the same change', () => {
  const state = saved(optedIn());
  const out = planOfflineOptOut(state, { generations: [G1] }, { nowMs: NOW });
  assert.equal(out.outcome, 'OPTED_OUT');
  assert.equal(out.names, null);
  assert.deepEqual(offlineConsentView(apply(state, out)), { valid: true, revision: 3, opted_in: false, profile_id: null, generation: null });
  // A stale opt-out retry for G1 cannot revoke a newer explicit opt-in G2.
  const newer = apply(apply(state, out), planOfflineOptIn(apply(state, out), { profileId: PROFILE, observedRevision: 3 }, { generation: G2, nowMs: NOW }));
  assert.deepEqual(planOfflineOptOut(newer, { generations: [G1] }, { nowMs: NOW }), { outcome: 'STALE_NEWER_CONSENT' });
  // Repeated opt-out when already off is harmless and deletes leftover names.
  assert.deepEqual(planOfflineOptOut({ names: state.names }, { generations: [G1] }, { nowMs: NOW }), { outcome: 'ALREADY_OFF', names: null });
  assert.deepEqual(planOfflineOptOut({}, { generations: [] }, { nowMs: NOW }), { outcome: 'ALREADY_OFF' });
});

test('a save is stored only for the exact consent generation, revision and profile it captured', () => {
  const state = optedIn();
  const intent = { profileId: PROFILE, generation: G1, revision: 1, cache: nameCache() };
  const plan = planOfflineSave(state, intent, { writeId: W1, nowMs: NOW });
  assert.equal(plan.outcome, 'SAVED');
  assert.equal(plan.consent.revision, 2);
  assert.deepEqual(Object.keys(plan.names).sort(), ['cache', 'generation', 'profile_id', 'revision', 'schema', 'version', 'write_id']);
  const afterOut = apply(state, planOfflineOptOut(state, { generations: [G1] }, { nowMs: NOW }));
  const afterNewOptIn = apply(afterOut, planOfflineOptIn(afterOut, { profileId: PROFILE, observedRevision: 2 }, { generation: G2, nowMs: NOW }));
  for (const changed of [afterOut, afterNewOptIn, saved(state, W2), apply(state, planOfflineRemove(state, { generation: G1, revision: 1 }, {}))]) {
    assert.deepEqual(planOfflineSave(changed, intent, { writeId: W1, nowMs: NOW }), { outcome: 'STALE' });
  }
  assert.deepEqual(planOfflineSave(state, { ...intent, profileId: 'profile-2' }, { writeId: W1 }), { outcome: 'STALE' });
});

test('Remove keeps the opt-in, advances the revision and never removes a newer save', () => {
  const state = saved(optedIn());
  const removed = planOfflineRemove(state, { generation: G1, revision: 2 }, { nowMs: NOW });
  assert.equal(removed.outcome, 'REMOVED');
  assert.equal(removed.names, null);
  assert.deepEqual(offlineConsentView(apply(state, removed)), { valid: true, revision: 3, opted_in: true, profile_id: PROFILE, generation: G1 });
  const newer = saved(state, W2);
  assert.deepEqual(planOfflineRemove(newer, { generation: G1, revision: 2 }, {}), { outcome: 'STALE' });
  assert.deepEqual(planOfflineRemove(optedIn(), { generation: G1, revision: 1 }, { nowMs: NOW }).outcome, 'REMOVED');
  assert.deepEqual(planOfflineRemove({}, { generation: null, revision: 0 }, {}), { outcome: 'NOTHING_TO_REMOVE' });
});

test('cleanup removes only the exact judged record or names no consent can use', () => {
  const state = saved(optedIn());
  const judged = { generation: G1, revision: 2, writeId: W1 };
  const cleaned = planOfflineCleanup(state, judged, { nowMs: NOW });
  assert.equal(cleaned.outcome, 'CLEANED');
  assert.equal(cleaned.consent.revision, 3);
  // A fresh save landed first: the judged record is gone and the newer one stays.
  assert.deepEqual(planOfflineCleanup(saved(state, W2), judged, {}), { outcome: 'STALE' });
  // Names left behind by a revoked or replaced generation are inert and removed.
  assert.deepEqual(planOfflineCleanup({ names: state.names }, null, {}), { outcome: 'CLEANED', names: null });
  assert.deepEqual(planOfflineCleanup({ consent: state.consent, names: { junk: true } }, null, {}), { outcome: 'CLEANED', names: null });
  assert.deepEqual(planOfflineCleanup(optedIn(), judged, {}), { outcome: 'NOTHING_TO_REMOVE' });
});

test('resolution uses names only while they are bound to the current consent and profile', () => {
  const state = saved(optedIn());
  const available = resolveOfflineNames(state, PROFILE, NOW, taxonomy);
  assert.equal(available.status, 'AVAILABLE');
  assert.deepEqual(available.values, { 'given-name': 'Example' });
  assert.deepEqual(available.binding, { profile_id: PROFILE, generation: G1, revision: 2, write_id: W1 });
  const reason = (value, profile = PROFILE, now = NOW, contract = taxonomy) => resolveOfflineNames(value, profile, now, contract).reason;
  assert.equal(resolveOfflineNames(state, PROFILE, NOW, undefined).reason, 'CONTRACT_UNAVAILABLE');
  assert.equal(reason(state, ''), 'NO_PROFILE');
  assert.equal(reason(state, 'profile-2'), 'NOT_OPTED_IN');
  assert.equal(reason({ names: state.names }), 'NOT_OPTED_IN');
  assert.equal(reason({ consent: { ...state.consent, opted_in: 'yes' }, names: state.names }), 'NOT_OPTED_IN');
  assert.equal(reason(optedIn()), 'ABSENT');
  assert.equal(reason({ ...state, names: { ...state.names, revision: 1 } }), 'UNSAFE_CACHE');
  assert.equal(reason({ ...state, names: { ...state.names, generation: G2 } }), 'UNSAFE_CACHE');
  assert.equal(reason({ ...state, names: { ...state.names, extra: 1 } }), 'UNSAFE_CACHE');
  assert.equal(reason({ ...state, names: { ...state.names, profile_id: 'profile-2' } }), 'PROFILE_MISMATCH');
  assert.equal(reason(state, PROFILE, NOW + DAY_MS), 'EXPIRED');
  assert.equal(reason(saved(optedIn(), W1, cacheOf([entry('email', 'applicant@example.test')]))), 'UNSAFE_CACHE');
});

test('only exact legacy chrome.storage keys are listed for removal', () => {
  const items = {
    backendOrigin: 'http://127.0.0.1:8000', profileId: PROFILE, unrelated: 1,
    offlineOptIn: true, offlineFieldCache: {}, offlineNameFillOptIn: {},
    [`offlineNameFillCache:${G1}`]: {}, 'offlineNameFillCache:short': {}, offlineNameFillCacheX: {},
  };
  assert.deepEqual(legacyOfflineStorageKeys(items).sort(),
    [...LEGACY_OFFLINE_KEYS, `offlineNameFillCache:${G1}`].sort());
  assert.deepEqual(legacyOfflineStorageKeys(null), []);
});

test('re-enabling after an unconfirmed local opt-out or Remove requires a new generation and drops old names', () => {
  const state = saved(optedIn());
  assert.deepEqual(planOfflineOptIn(state, { profileId: PROFILE, observedRevision: 2 }, { generation: G2 }), { outcome: 'ALREADY_ON' });
  const forced = planOfflineOptIn(state, { profileId: PROFILE, observedRevision: 2, forceNewGeneration: true }, { generation: G2, nowMs: NOW });
  assert.equal(forced.outcome, 'OPTED_IN');
  assert.equal(forced.consent.generation, G2);
  assert.equal(forced.names, null);
  assert.equal(resolveOfflineNames(apply(state, forced), PROFILE, NOW, taxonomy).reason, 'ABSENT');
});

test('an opt-out revokes a generation its own panel created before observing it, but not others', () => {
  const pending = optedIn(PROFILE, G2);
  assert.equal(planOfflineOptOut(pending, { generations: [G1, G2] }, { nowMs: NOW }).outcome, 'OPTED_OUT');
  assert.equal(planOfflineOptOut(pending, { generations: [G1] }, { nowMs: NOW }).outcome, 'STALE_NEWER_CONSENT');
  assert.equal(planOfflineOptOut(pending, { generations: ['short', null] }, { nowMs: NOW }).outcome, 'STALE_NEWER_CONSENT');
});
