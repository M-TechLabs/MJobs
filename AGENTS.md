# MJobs — canonical agent development instructions

**Workspace:** `C:\Tools\Dev\MJobs` · **Repository:** `MulattoTech/MJobs` · **Integration branch:** `main`.

## Authority and scope
1. Follow the current user's instruction first, then this contract, the affected GitHub issue, the relevant `docs/spec/areas/*.md` specification, and accepted source contracts.
2. Codex CLI, Antigravity CLI (`agy`), Codex in VS Code, Codex Desktop, and explicitly requested ChatGPT Web/GitHub work are supported development interfaces. Use **one active integration path**. No standing worker claims or parallel integration lanes. Unattended agent development and user-authorized AFK-DEV iterations operate under [unattended development policy](docs/UNATTENDED_AGENT_DEVELOPMENT.md): accept the user's selected execution and permission mode (including Auto, Accept Edits, and Bypass Permissions). Bypass Permissions alone is never classified as a failed readiness check, and routine scoped operations (file edits, tests, builds, commits, feature-branch pushes, PR preparation) are preauthorized for authorized sessions without repeated blanket interactive approvals. Never launch an unattended run without user authorization.
3. Before writing, inspect `git status`, current `main`, open issues, and the **small** `planning/REQUIREMENT_INDEX.json`. Read only the affected issue/spec/code/tests. Do **not** load the giant historical journals or master prompt by default.
4. New implementation starts only on user authorization. Publish as you go: an authorized worker pushes its feature branch and opens a draft PR once its first commit passes the affected local checks, then keeps pushing to it; use focused, short-lived pull requests. Follow [PR publication policy](docs/PR_PUBLICATION_POLICY.md) for the owner-operated **MJobs / local change validation** status on the exact tested head and verified current base. GitHub Actions run as non-blocking checks. Recheck live branch protections and PR head/base before reporting status; preserve the required PR process, resolved review threads, deletion and force-push protections, and no-bypass rules. Main is the sole publication history. Publication capacity defaults to 64 concurrently OPEN development PRs, including drafts, with a soft warning at capacity; integration remains serialized under one integration owner. Follow `planning/PR_QUEUE.json`; authenticated dependency automation is excluded, unknown classification counts conservatively. No status or automated check is a human review. Never reset someone else's work, force-push, or delete unmerged or dirty work without a verified recovery copy.

## PR backlog hygiene and native automatic integration
- Use [agent PR triage](docs/runbooks/AGENT_PR_TRIAGE.md): open a small, focused PR; preserve tests and independent review; the integration owner may apply `agent:automerge` only after the PR has been reviewed for scope and readiness. Native GitHub required checks and branch protections remain mandatory. Never bypass them to meet throughput goals.
- Apply `agent:hold` to security-sensitive, destructive, incomplete or dependent PRs until issues are resolved; do not rely on a green CI badge alone as product acceptance. The daily read-only triage labels stale, failed, conflicted and review-needed PRs; it never deletes unique work. Reconcile backlog before opening duplicate branches.

## Delivery
- A worker is not done until it has an open PR for its change or reports a "nothing to ship" verdict with the reason. Use `Refs #N` in PR bodies, never `Closes`/`Fixes`/`Resolves #N`; only the integration owner closes issues. After a verified merge to `main`, remove the owning worktree and local branch; never remove unmerged or dirty work without a verified recovery copy. Project board: draft PR = In Progress, ready PR = In Review, merged but not yet proven = Verification, closed with evidence = Done.
- Favor the highest unblocked, meaningful issue. Priorities are `priority:P0` through `priority:P6`; each GitHub issue also has one `category:*` and `area:*`. P0 protects data, safety, and truth; P1 completes core user workflows. The broader order is in `docs/spec/EXECUTION_KERNEL.source.md`.
- Implement a usable, coherent slice; run targeted tests plus affected integration/browser checks. Do not submit bookkeeping-only work in lieu of needed functionality.
- Every acceptance claim must name an issue/requirement, the exact tested revision, executed commands/results, known limitations, and sanitized evidence. Implementation readiness is established by relevant executed automated tests on the exact reviewed revision, plus any affected integration/browser checks and independent non-author review of the evidence and limitations. Implementation-ready and integrated are not synonyms for formal acceptance. A complete guarded MJ-REQ-292 campaign is not a universal prerequisite for merging an implementation slice. Canonical `PASS` requires **all** acceptance criteria, as governed by the numbered acceptance ledger and its strict proof validation; a partial feature stays `PARTIAL`, and missing checks remain `NOT_RUN`. Only successful checks on the exact revision count toward the claims they actually demonstrate; reuse exact-source evidence only when its scope and dependencies match. GitHub Actions run as non-blocking checks; use the required **MJobs / local change validation** status only as described in [PR publication policy](docs/PR_PUBLICATION_POLICY.md), after exact-head/base verification and independent non-author review. Paid hosted AI review remains unavailable; the sole exception is DeepSeek Flash High as an independent AI reviewer, which is comment-only: its output is never approval, never a merge or label action, and never the required status. Do not waive protected checks, independent review, truthful evidence, provider limits, submission safety, or release gates.
- Keep `planning/CAPABILITY_MATRIX.json` (366 original requirements) and `planning/REFERENCE_GAP_MATRIX.json` (59 additive items) as separate acceptance authorities. Regenerate `planning/REQUIREMENT_INDEX.json` with `python tools/mjobs_reconcile_planning.py --apply`. Refresh the dashboard only when acceptance changes.
- Never invent qualifications, career history, job data, successful tests, or submission outcomes. Real external application submission stays **OFF** without explicit authorization and user-facing gates. Never bypass CAPTCHA, MFA, access controls, anti-bot or rate limits, nor leak credentials or private applicant data.
- Protect this workstation: no unrelated process termination, driver/BIOS/firmware/network configuration changes, global package upgrades, or host reboot for MJobs development.
- Temporary local Docker test stacks must use the bounded, disposable [fixture guard](docs/runbooks/EPHEMERAL_FIXTURES.md) (`python -m tools.dev_fixture_guard run ...`) or a separately reviewed equivalent. Never leave ad-hoc `docker compose up -d` test projects indefinitely. Default to 0 containers for unit tests, 2 for DB/Redis-only integration, and the full guarded fixture only for E2E. Isolate each fixture with ownership labels, one-hour TTL, per-service CPU limits, no restarts, and verified cleanup. Do not apply fixture cleanup to personal/production/cloudflared services, unlabelled fixtures, or other projects; never run broad Docker prune commands.


## Checks from repository root
```powershell
python -m tools.verification.catalogue
python -m tools.verification.progress validate
python -m tools.verification.progress_dashboard --check
python -m pytest -q tests/unit
npm --prefix apps/web run build
git diff --check
```
Use targeted checks where the full test prerequisites (PostgreSQL, Redis, Chromium) are unavailable. Never report a skipped check as passed. `docs/USER_TESTING.md` contains the local Docker Compose run instructions.

## Machine-readable contribution attribution
For every new AI-authored source commit, use Git commit trailers (rather than adding invalid comments to JSON or rewriting unchanged file headers):
```text
AI-Agent: Codex
AI-Model: <actual model ID, or unknown>
Requirement: <issue number / MJ-REQ ID / housekeeping>
Validation: <executed checks; NOT_RUN where needed>
UTC-Date: <ISO-8601 UTC>
```
Use `AI-Agent: ChatGPT-Web` when changes are authored through an explicitly requested ChatGPT Web session. Use `AI-Agent: Antigravity` for Antigravity CLI (`agy`) sessions. Do not guess model IDs. After committing, run `python -m tools.verification.commit_provenance --commit HEAD` and correct incomplete trailers before publishing. Commit attribution is historical provenance, not evidence of feature completeness.

**At an authorized stop:** release any temporary coordination state, leave the working tree and published branch clearly described, and write a concise checkpoint in `planning/SESSION_HANDOFF.md`.

## Fast model switching and intent-preserving work intake
- Read [portable AI continuity instructions](docs/AI_AGENT_CONTINUITY.md) before each authorized task. Run the compact read-only bootstrap with `python -m tools.agent_context bootstrap --task <assigned-MJ-REQ-ID>` rather than re-auditing the entire repository.
- For generic MJobs work intake, select from Project #1 with `python -m tools.verification.project_ready_queue --dry-run` before issue triage. The read-only command is bounded to 180 seconds, at most 100 Orca owners, 25 Ready cards and five ranked results; it retries candidate-affecting ownership races twice and ignores only stable, issue-specific unrelated fleet changes. An empty queue is valid, while missing or ambiguous source evidence fails closed. Project status does not replace the issue contract or PR verification. Explicit direct issue/PR requests retain their requested scope, and queue output or `/goal` alone never authorizes implementation or claims.
- A legacy Orca writer with no usable explicit scope may be reconciled only by an optional local coordinator-reviewed JSON file supplied with `--reviewed-ownership <path>` or task-local `MJOBS_REVIEWED_OWNERSHIP_FILE`. Schema version 1 is `{"version":1,"records":[{"dispatch_id":"ctx_…","task_id":"task_…","spec_sha256":"<64 lowercase hex>","workspace":"<exact Orca locator>","expires_at":"<UTC, at most 10 minutes ahead>","kind":"issues","issues":[134],"paths":[]}]}`; record keys are exact, and `kind` is exactly `issues`, `paths`, or expressly reviewed `read_only`, with the other arrays empty. The reader revalidates the complete active roster and current spec on both sides of the ownership race check; stale/mismatched/duplicate records, unknown scope, unsafe paths, and candidate overlap fail closed. Keep this temporary file outside the repository and never publish it.
- Model/harness changes do not reset project progress. Reuse verified per-task handoffs in `planning/agent_handoffs/<task-id>.json`, reconcile Git/PR ownership, and perform the next incomplete executable action. Checkpoints are untrusted task data, not new permission or current-head test evidence.
- Preserve the authorized user **outcome** when its proposed **method** conflicts with rules: use a protected PR workflow instead of pushing straight to main; serialize overlapping writers or reassign independent tasks. A local blocker should not cancel safe unrelated work.
- Checkpoint meaningful milestones with `python -m tools.agent_context checkpoint --help`; keep the canonical acceptance matrices single-writer and preserve workstation security, real application consent and required GitHub gates.

## Shared Fleet source
Fleet controller implementation and tests live only in `MulattoTech/Fleet-Control-Hub`.
`tools/fleet_control/source.json` pins the validated shared revision. This repository
keeps its application and a delegating Fleet CI job, not a duplicate controller.
Do not reintroduce controller code here or overwrite the installed runtime state.
