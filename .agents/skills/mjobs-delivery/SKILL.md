---
name: mjobs-delivery
description: "Project-scoped delivery guidance for MulattoTech/MJobs: plan, implement, and verify authorized work with accurate evidence and preserved safety boundaries."
---

# MJobs delivery

Apply this skill only to work in the MJobs repository. The current user's requested outcome and scope govern; planning-only requests call for a plan or gap analysis, not implementation, tests, commits, or publication. Read applicable `AGENTS.md` files and use paths relative to the selected checkout; the registered checkout location can vary. If assigned a different worktree, verify its repository identity, branch, base/head, dirty files and ownership, then stay within that worktree and task claim. Do not switch to the canonical checkout or touch another worker's files. Ask the coordinator when ownership or assignment conflicts cannot be resolved from current instructions.

For authorized implementation, reconcile current Git state and relevant issue/spec before editing. Preserve uncommitted, unmerged, and concurrently owned work. The task owner edits only assigned paths; coordinate ownership before overlapping edits. A request to delegate does not itself grant another worker access to this worktree: use distinct worktrees and path/issue claims when delegation is authorized, and keep one integration owner. Never create competing lane claims. Explicitly authorized AFK-DEV work still requires its stated scope and normal runtime/permission limits.

GitHub Actions are disabled and paid hosted AI review is unavailable. Publish only when explicitly in scope and permitted. Before an authorized publication, follow `docs/PR_PUBLICATION_POLICY.md` and its current queue procedure. The owner-operated **MJobs / local change validation** status may be reported only after affected local checks pass on the exact tested revision, the current protected base and PR head are verified, review threads are resolved, and an independent non-author review is complete. Preserve PR protections, including strict current-base, no-bypass, deletion and force-push rules; publication capacity is not authorization to publish or integrate. Native auto-merge is not human review. Only the integration owner integrates. Do not perform GitHub writes, push, merge, or trigger hosted checks unless the task authorizes them and repository policy allows them.

Load only the relevant specialized playbook:
- database schema: `references/db-migration.md`
- job source: `references/source-adapter.md`
- application adapter: `references/application-adapter.md`
- security/private facts: `references/privacy-security.md`
- LLM integration: `references/llm-provider.md`
- release evidence: `references/release-verification.md`

When borrowing inspiration, use `docs/reference/REFERENCE_IMPLEMENTATION_POLICY.md` and `python -m tools.verification.reference_provenance`. Never copy unlicensed work, bypass anti-bot/access limits, invent career facts, or submit real applications without explicit user authorization.

For an authorized code slice: inspect → implement → run applicable guarded local verification → review diff → record exact evidence and remaining gaps. Change acceptance records only when authorized and within ownership; keep the two canonical matrices distinct. Refresh derived index/dashboard only when acceptance changes. Commit only when authorized, with required AI attribution trailers. The local validation status is not release, production, submission, or integration authorization; keep those gates separate and apply them only when their scope is authorized. Report skipped checks as NOT_RUN; partial requirements remain PARTIAL.

Choose checks for the changed scope, and follow `docs/runbooks/EPHEMERAL_FIXTURES.md` for temporary Docker fixtures; do not start unguarded stacks. Skill-only edits should run `python -m tools.verification.agent_skills`, the installed skill-creator `scripts/quick_validate.py` against this skill directory, relevant reference/path checks, and `git diff --check`; they do not call for product tests. For code changes, use relevant local checks such as `python -m tools.verification.catalogue`, `python -m tools.verification.progress validate`, targeted tests or frontend build. See `docs/PROGRESS_TRACKING.md` and `docs/USER_TESTING.md` when relevant. Record what ran and what remains unverified. At an authorized stop, update `planning/SESSION_HANDOFF.md` only if that file is within the task's ownership.
