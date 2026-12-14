const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {
  createOfflineFieldCache,
  offlineEligibleTokens,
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
