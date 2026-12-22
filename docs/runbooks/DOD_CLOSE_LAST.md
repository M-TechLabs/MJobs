# Definition of Done: close #294 last

MJ-REQ-293's recorded local PASS is not permission to close the Finish Line
umbrella. Its prerequisite scope is frozen in
`planning/acceptance/MJ-REQ-293-scope.json`: every issue row in the coordinator's
campaign plan, including the UI screen table. This manifest records scope and
requirement identities, never new acceptance. Only Dylan may change scope.

Run from the repository root, supplying the current campaign plan explicitly:

```text
python -m tools.verification.dod_close_last --plan <campaign-plan-path> --github
```

The command only reads files and GitHub issue metadata; JSON goes to stdout.
It does not close issues, change planning, trigger CI, merge, or submit anything.
Each scoped issue is fetched explicitly, including closed issues. Missing data,
duplicates, errors, scope drift, and requirement mapping drift fail closed.
Use `--issues-json <path>` instead of `--github` for an offline list containing
every scoped issue's `number`, `state`, and `stateReason`; this is labelled
`OFFLINE_REPLAY` and never proves current GitHub state. Live multi-request reads
are observations over the reported interval, not an atomic provider snapshot.

Exit 1 means known blockers; exit 2 means invalid or incomplete inputs. Exit 0
means only `PREREQUISITES_CLEAR_REVIEW_REQUIRED`, never acceptance or permission
to close. Re-run immediately before any proposed closure and review source drift.

Before preparing a truthful closing PR, the coordinator must verify:

- The manifest still matches the authoritative campaign plan, with no silently
  dropped issues or post-1.0 additions. #525 and #904/#905 remain included;
  ambiguous disposition notes do not remove them. Non-completed closures need
  explicit Dylan disposition and review; this validator deliberately has no
  automatic exemption switch.
- Every other tracked issue is closed and each mapped canonical requirement's
  acceptance is supported. The validator checks recorded index status only;
  run catalogue, progress and dashboard validation and review both canonical
  matrices, exact-source evidence and each applicable acceptance criterion.
- The 19 workflow criteria in `docs/spec/areas/delivery_control.md` section 293
  have coherent evidence under the approved campaign DoD. PR #1860's scoped
  local PASS is not a full-suite or release claim. Preserve its documented
  failures, skips and NOT_RUN checks; live-only observations stay separately
  tracked in the coordinator's verification checklist.
- Fresh exact-head independent DeepSeek review, required CI, resolved threads,
  publication capacity, execution cutoff and owner integration authority all
  hold. This preflight does not evaluate or waive any of those gates.

When blocked, report the exact open issue list and acceptance discrepancies.
Do not open a `Closes #294` PR, promote statuses, or manufacture evidence merely
to make this check pass. A tested validator slice may reference #294 while the
umbrella remains open, subject to coordinator publication authorization.
