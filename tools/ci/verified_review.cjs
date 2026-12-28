'use strict';
// Comment-only machine verification. This is not an approval, human review, semantic code review,
// security certification, or product acceptance, and it never merges or changes branch protection.
// Called only from trusted default-branch code; never execute PR files/artifacts.
const REPO = 'M-TechLabs/MJobs';
const BOT_LOGIN = 'github-actions[bot]';
const GITHUB_ACTIONS_APP_ID = 15368;
// Workflow-policy list of exact-head light PR check names. It is NOT the repository's
// branch-protection required-check set; native branch rules remain the only merge authority.
// Pull requests run the fast/light gates only; heavy integration and Compose run in the queue.
const GATE_CHECKS = [
  'CI / required',
  'Dependency review worker / Dependencies / introduced vulnerabilities',
  'Secret scan worker / Security / secret scan',
];
const UPSTREAM_WORKFLOWS = [
  'CI - fast', 'Integration - PostgreSQL and Redis', 'Connected acceptance — synthetic',
  'Dependency review', 'Secret scan - reviewed history',
];
const SAFE_DOCS = /^(?:README\.md|docs\/(?:INSTALLATION\.md|DEVELOPMENT\.md|ARCHITECTURE\.md|assets\/[A-Za-z0-9_.-]+\.(?:png|svg|webp)|maintainers\/[A-Za-z0-9_.-]+\.md))$/;

function markerFor(sha) {
  return `<!-- mjobs-verified-review head=${sha} -->`;
}

function evaluate({pr, files, checks, reviews = [], expectedSha}) {
  const deny = reason => ({eligible: false, reason});
  if (!pr || pr.state !== 'open' || pr.draft) return deny('PR must be open and ready');
  if (pr.user?.login !== 'MulattoTech') return deny('Only owner-authored documentation is in the comment-only verification allowlist');
  if (pr.base?.repo?.full_name !== REPO || pr.head?.repo?.full_name !== REPO || pr.base?.ref !== 'main') return deny('Not a same-repository main PR');
  if (!/^[a-f0-9]{40}$/.test(pr.head?.sha || '') || pr.head.sha !== expectedSha) return deny('Head changed or invalid');
  if (!Array.isArray(files) || !files.length || files.length > 25 || pr.changed_files !== files.length) return deny('Incomplete or oversized changed-file listing');
  if (files.some(f => !SAFE_DOCS.test(f.filename || '') || (f.previous_filename && !SAFE_DOCS.test(f.previous_filename)) || f.status === 'removed')) return deny('Non-documentation, renamed-sensitive or deleted file requires ordinary review');
  const decisions = new Map();
  for (const r of [...reviews].sort((a, b) => a.id - b.id)) {
    if (['APPROVED', 'CHANGES_REQUESTED', 'DISMISSED'].includes(r.state)) decisions.set(r.user?.login, r.state);
  }
  if ([...decisions.values()].includes('CHANGES_REQUESTED')) return deny('An unresolved requested-changes review exists');
  for (const name of GATE_CHECKS) {
    const latest = (checks || []).filter(c => c.name === name && c.app?.id === GITHUB_ACTIONS_APP_ID && c.head_sha === expectedSha)
      .sort((a, b) => b.id - a.id)[0];
    if (!latest || latest.status !== 'completed' || latest.conclusion !== 'success') return deny(`Listed exact-head workflow check is not successful: ${name}`);
  }
  return {eligible: true, reason: 'Owner-authored documentation; all listed exact-head workflow checks succeeded (comment only)'};
}

function commentBody(sha) {
  return `${markerFor(sha)}
Automated verification-only comment for \`${sha}\`. This owner-authored documentation change has all listed exact-head light workflow checks successful. Heavy validation runs in the merge queue. This comment is not an approval, a human review, a semantic code review, a security certification, or product-release acceptance. Repository branch protection and required reviews remain authoritative.`;
}

async function run({github, context, core}) {
  const {owner, repo} = context.repo;
  if (`${owner}/${repo}` !== REPO || context.ref !== 'refs/heads/main') throw new Error('Trusted main context required');
  const event = context.payload;
  let numbers = [];
  if (context.eventName === 'workflow_dispatch') {
    if (context.actor !== 'MulattoTech') throw new Error('Manual verification dispatch requires repository owner');
    const n = String(process.env.PR_NUMBER || '');
    if (!/^[1-9][0-9]*$/.test(n)) throw new Error('Invalid PR number');
    numbers = [Number(n)];
  } else if (context.eventName === 'workflow_run') {
    if (!UPSTREAM_WORKFLOWS.includes(event.workflow_run?.name) || event.workflow_run?.conclusion !== 'success'
        || event.workflow_run?.repository?.full_name !== REPO
        || !Array.isArray(event.workflow_run?.pull_requests) || event.workflow_run.pull_requests.length === 0) return;
    const open = await github.paginate(github.rest.pulls.list, {owner, repo, state: 'open', base: 'main', per_page: 100});
    numbers = open.filter(pr => pr.head.sha === event.workflow_run.head_sha && pr.head.repo?.full_name === REPO).map(pr => pr.number);
  } else throw new Error('Unsupported event');
  for (const pull_number of numbers) {
    const {data: pr} = await github.rest.pulls.get({owner, repo, pull_number});
    const expectedSha = pr.head.sha;
    const files = await github.paginate(github.rest.pulls.listFiles, {owner, repo, pull_number, per_page: 100});
    const checks = await github.paginate(github.rest.checks.listForRef, {owner, repo, ref: expectedSha, per_page: 100});
    const reviews = await github.paginate(github.rest.pulls.listReviews, {owner, repo, pull_number, per_page: 100});
    const decision = evaluate({pr, files, checks, reviews, expectedSha});
    core.info(`PR #${pull_number}: ${decision.reason}`);
    if (!decision.eligible) continue;
    const comments = await github.paginate(github.rest.issues.listComments, {owner, repo, issue_number: pull_number, per_page: 100});
    if (comments.some(c => c.user?.login === BOT_LOGIN && String(c.body || '').includes(markerFor(expectedSha)))) {
      core.info(`PR #${pull_number}: verification comment already exists for ${expectedSha}`);
      continue;
    }
    const {data: fresh} = await github.rest.pulls.get({owner, repo, pull_number});
    if (fresh.head.sha !== expectedSha || fresh.state !== 'open' || fresh.draft) continue;
    await github.rest.issues.createComment({owner, repo, issue_number: pull_number, body: commentBody(expectedSha)});
  }
}
module.exports = {evaluate, run, commentBody, markerFor, GATE_CHECKS, SAFE_DOCS};
