'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {evaluate, run, commentBody, markerFor, GATE_CHECKS} = require('../../tools/ci/verified_review.cjs');
const SHA = '1'.repeat(40);
function fixture() {
  return {expectedSha: SHA,
    pr: {number: 1705, state: 'open', draft: false, user: {login: 'MulattoTech'}, changed_files: 1,
      head: {sha: SHA, repo: {full_name: 'M-TechLabs/MJobs'}},
      base: {ref: 'main', repo: {full_name: 'M-TechLabs/MJobs'}}},
    files: [{filename: 'README.md', status: 'modified'}], reviews: [],
    checks: GATE_CHECKS.map((name, id) => ({name, id, head_sha: SHA, app: {id: 15368}, status: 'completed', conclusion: 'success'}))};
}
const ok = f => evaluate(f).eligible;

test('allows an owner documentation PR only after every listed exact-head check', () => assert.equal(ok(fixture()), true));
test('rejects a fork even with green checks', () => {const f=fixture();f.pr.head.repo.full_name='attacker/MJobs';assert.equal(ok(f),false);});
test('rejects the former repository slug even with green checks', async () => {
  const f = fixture();
  f.pr.head.repo.full_name = 'MulattoTech/MJobs';
  f.pr.base.repo.full_name = 'MulattoTech/MJobs';
  assert.equal(ok(f), false);
  await assert.rejects(run({github: {}, context: {...context(), repo: {owner: 'MulattoTech', repo: 'MJobs'}}, core: core()}), /Trusted main context required/);
});
test('rejects unknown author', () => {const f=fixture();f.pr.user.login='other';assert.equal(ok(f),false);});
test('rejects draft and closed PRs', () => {for(const key of ['draft','state']){const f=fixture();f.pr[key]=key==='draft'?true:'closed';assert.equal(ok(f),false);}});
test('rejects missing checks', () => {const f=fixture();f.checks.pop();assert.equal(ok(f),false);});
test('rejects stale successful checks', () => {const f=fixture();f.checks[0].head_sha='2'.repeat(40);assert.equal(ok(f),false);});
test('does not mistake another app for GitHub Actions', () => {const f=fixture();f.checks[0].app.id=99;assert.equal(ok(f),false);});
test('new failing or pending rerun outranks an old green result', () => {for(const conclusion of ['failure','cancelled','skipped',null]){const f=fixture();f.checks.push({...f.checks[0],id:999,conclusion});assert.equal(ok(f),false);}});
test('rejects changed head', () => {const f=fixture();f.expectedSha='3'.repeat(40);assert.equal(ok(f),false);});
test('never auto-verifies workflow, credential, source or requirement edits', () => {for(const filename of ['.github/workflows/ci.yml','services/credentials/vault.py','apps/web/src/main.tsx','planning/CAPABILITY_MATRIX.json','docs/spec/areas/governance_safety.md','LICENSE','tools/ci/verified_review.cjs']){const f=fixture();f.files[0].filename=filename;assert.equal(ok(f),false);}});
test('rejects moving sensitive code into an allowed documentation path', () => {const f=fixture();f.files[0].previous_filename='.github/workflows/ci.yml';assert.equal(ok(f),false);});
test('rejects deleted files and incomplete pagination', () => {let f=fixture();f.files[0].status='removed';assert.equal(ok(f),false);f=fixture();f.pr.changed_files=2;assert.equal(ok(f),false);});
test('does not proceed past an unresolved requested-changes review', () => {const f=fixture();f.reviews=[{id:1,state:'CHANGES_REQUESTED',user:{login:'maintainer'}}];assert.equal(ok(f),false);});
test('dismissed requested changes no longer blocks the policy', () => {const f=fixture();f.reviews=[{id:1,state:'CHANGES_REQUESTED',user:{login:'maintainer'}},{id:2,state:'DISMISSED',user:{login:'maintainer'}}];assert.equal(ok(f),true);});

test('policy module exposes no approval path and the gate list is not called required checks', () => {
  const source = fs.readFileSync(path.join(__dirname, '../../tools/ci/verified_review.cjs'), 'utf8');
  assert.equal(/createReview|event:\s*'APPROVE'|\bpulls\.merge|enablePullRequestAutoMerge/.test(source), false);
  assert.equal(/REQUIRED\b/.test(source), false);
});
test('workflow grants no broader permissions and never uses pull_request_target', () => {
  const yml = fs.readFileSync(path.join(__dirname, '../../.github/workflows/verified-review.yml'), 'utf8');
  assert.equal(yml.includes('pull_request_target'), false);
  assert.equal(/APPROVE/i.test(yml), false);
  assert.equal(/\bwrite-all\b/.test(yml), false);
  const triggers = yml.match(/^on:\r?\n([\s\S]*?)^permissions:/m)[1];
  assert.deepEqual([...triggers.matchAll(/^  ([a-z_]+):/gm)].map(match => match[1]), ['workflow_dispatch']);
  assert.doesNotMatch(yml, /workflow_run/);
  assert.match(triggers, /pr_number:[\s\S]*required: true/);
});

// Offline mock of the GitHub client used by run(). Any approval call would be a TypeError,
// because the mock deliberately has no createReview method.
function mockGithub({pr, files, checks, reviews = [], comments = [], freshSha, recordedRefs = {}}) {
  const calls = {createComment: [], getCount: 0};
  const github = {
    paginate: async (fn, params) => fn(params),
    rest: {
      pulls: {
        list: async () => [pr],
        get: async () => { calls.getCount++; return {data: calls.getCount > 1 && freshSha ? {...pr, head: {...pr.head, sha: freshSha}} : pr}; },
        listFiles: async () => files,
        listReviews: async () => reviews,
      },
      checks: {listForRef: async () => checks},
      issues: {
        listComments: async () => comments,
        createComment: async args => { calls.createComment.push(args); return {data: {}}; },
      },
    },
  };
  return {github, calls, recordedRefs};
}
function context({eventName = 'workflow_run', actor = 'MulattoTech', head_sha = SHA, workflowName = 'CI - fast'} = {}) {
  return {eventName, actor, ref: 'refs/heads/main', repo: {owner: 'M-TechLabs', repo: 'MJobs'},
    payload: eventName === 'workflow_run'
      ? {workflow_run: {name: workflowName, conclusion: 'success', head_sha, pull_requests: [{number: 1705, head: {sha: head_sha, ref: 'owner/docs-update'}, base: {ref: 'main'}}], repository: {full_name: 'M-TechLabs/MJobs'}}}
      : {}};
}
function core() {
  const info = [];
  return {info: m => info.push(m), infos: info};
}
function eligibleFixtureMock(extra = {}) {
  const f = fixture();
  return mockGithub({pr: f.pr, files: f.files, checks: f.checks, ...extra});
}

test('mock: eligible PR posts exactly one comment and never calls an approval API', async () => {
  const {github, calls} = eligibleFixtureMock();
  const c = core();
  await run({github, context: context(), core: c});
  assert.equal(calls.createComment.length, 1);
  assert.equal(calls.createComment[0].issue_number, 1705);
  assert.equal(calls.createComment[0].body, commentBody(SHA));
  assert.ok(calls.createComment[0].body.includes(markerFor(SHA)));
  assert.ok(calls.createComment[0].body.includes('not an approval'));
  assert.equal('event' in calls.createComment[0], false);
});
test('mock: realistic workflow_run PR payload without user or repository fields reaches API eligibility checks', async () => {
  const ctx = context();
  assert.equal('user' in ctx.payload.workflow_run.pull_requests[0], false);
  assert.equal('repo' in ctx.payload.workflow_run.pull_requests[0].head, false);
  const {github, calls} = eligibleFixtureMock();
  await run({github, context: ctx, core: core()});
  assert.equal(calls.createComment.length, 1);
});
test('mock: a later sibling workflow completion can post after all listed exact-head light gates pass', async () => {
  const {github, calls} = eligibleFixtureMock();
  await run({github, context: context({workflowName: 'Secret scan - reviewed history'}), core: core()});
  assert.equal(calls.createComment.length, 1);
});
test('mock: refusal writes nothing to the PR and logs the reason', async () => {
  const f = fixture();
  f.files[0].filename = 'services/credentials/vault.py';
  const {github, calls} = mockGithub({pr: f.pr, files: f.files, checks: f.checks});
  const c = core();
  await run({github, context: context(), core: c});
  assert.equal(calls.createComment.length, 0);
  assert.equal(c.infos.length, 1);
  assert.match(c.infos[0], /ordinary review/);
});
test('mock: refusal on a failing exact-head check logs the failing gate and writes nothing', async () => {
  const f = fixture();
  f.checks[1].conclusion = 'failure';
  const {github, calls} = mockGithub({pr: f.pr, files: f.files, checks: f.checks});
  const c = core();
  await run({github, context: context(), core: c});
  assert.equal(calls.createComment.length, 0);
  assert.match(c.infos[0], /Dependency review worker \/ Dependencies \/ introduced vulnerabilities/);
});
test('mock: an existing bot comment for the same head suppresses a duplicate', async () => {
  const f = fixture();
  const comments = [{user: {login: 'github-actions[bot]'}, body: commentBody(SHA)}];
  const {github, calls} = mockGithub({pr: f.pr, files: f.files, checks: f.checks, comments});
  await run({github, context: context(), core: core()});
  assert.equal(calls.createComment.length, 0);
});
test('mock: a marker from a human or another head does not suppress the comment', async () => {
  const f = fixture();
  const comments = [{user: {login: 'MulattoTech'}, body: markerFor(SHA)}, {user: {login: 'github-actions[bot]'}, body: markerFor('2'.repeat(40))}];
  const {github, calls} = mockGithub({pr: f.pr, files: f.files, checks: f.checks, comments});
  await run({github, context: context(), core: core()});
  assert.equal(calls.createComment.length, 1);
});
test('mock: head moving before the fresh recheck posts nothing', async () => {
  const {github, calls} = eligibleFixtureMock({freshSha: '4'.repeat(40)});
  await run({github, context: context(), core: core()});
  assert.equal(calls.createComment.length, 0);
});
test('mock: failed upstream workflow_run returns before any API call', async () => {
  const {github, calls} = eligibleFixtureMock();
  const ctx = context();
  ctx.payload.workflow_run.conclusion = 'failure';
  await run({github, context: ctx, core: core()});
  assert.equal(calls.createComment.length, 0);
  assert.equal(calls.getCount, 0);
});
test('mock: successful non-PR workflow_run returns before any API call', async () => {
  const {github, calls} = eligibleFixtureMock();
  const ctx = context();
  ctx.payload.workflow_run.pull_requests = [];
  await run({github, context: ctx, core: core()});
  assert.equal(calls.createComment.length, 0);
  assert.equal(calls.getCount, 0);
});
test('manual workflow requires trusted main and groups dispatches by requested PR', () => {
  const yml = fs.readFileSync(path.join(__dirname, '../../.github/workflows/verified-review.yml'), 'utf8');
  assert.match(yml, /github\.repository == 'M-TechLabs\/MJobs' &&/);
  assert.match(yml, /github\.ref == 'refs\/heads\/main' &&/);
  assert.match(yml, /github\.event_name == 'workflow_dispatch'/);
  assert.ok(yml.includes('group: verified-documentation-review-pr-${{ inputs.pr_number || github.run_id }}'));
  assert.match(yml, /cancel-in-progress: false/);
  assert.ok(yml.includes("PR_NUMBER: ${{ inputs.pr_number || '' }}"));
});
// Run fn with PR_NUMBER set, then restore the previous value (or remove it) even on failure.
async function withPrNumber(value, fn) {
  const previous = process.env.PR_NUMBER;
  process.env.PR_NUMBER = value;
  try {
    return await fn();
  } finally {
    if (previous === undefined) delete process.env.PR_NUMBER;
    else process.env.PR_NUMBER = previous;
  }
}
test('mock: manual dispatch by a non-owner is rejected', () => withPrNumber('1705', async () => {
  const {github} = eligibleFixtureMock();
  await assert.rejects(run({github, context: context({eventName: 'workflow_dispatch', actor: 'someone'}), core: core()}), /repository owner/);
}));
test('mock: manual dispatch by the owner comments on the requested PR only', () => withPrNumber('1705', async () => {
  const {github, calls} = eligibleFixtureMock();
  await run({github, context: context({eventName: 'workflow_dispatch'}), core: core()});
  assert.equal(calls.createComment.length, 1);
  assert.equal(calls.createComment[0].issue_number, 1705);
}));
