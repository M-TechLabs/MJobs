# Implementation phase readback (MJ-REQ-290 / #291)

`tools.verification.implementation_phase_readback` is a read-only validator and
renderer for the Phase A-W checklist in
[`docs/spec/areas/delivery_control.md`](../spec/areas/delivery_control.md)
section 290. It never edits canonical planning matrices, runs product tests,
calls GitHub or the network, or authorizes issue closure. Its ledger records
readback observations; canonical acceptance remains governed by the capability
matrix and the issue's own evidence process.

## Run

From the repository root:

```text
python -m tools.verification.implementation_phase_readback --check
python -m tools.verification.implementation_phase_readback --format json
python -m tools.verification.implementation_phase_readback --format markdown
python -m tools.verification.implementation_phase_readback --check --require-complete
```

Use `--root <path>` against a fixture checkout in tests; the default root is the
repository containing the module. The command never writes to the root. Exit
codes are `0` for a valid readback (and, with `--require-complete`, every
criterion PASS), `1` for validation or input errors, and `2` when the readback is
valid but `--require-complete` still sees any non-PASS criterion. The
`--check --require-complete` exit-2 path is expected while #291 remains open.

## Data files

- Ledger: `planning/acceptance/MJ-REQ-290-phase-readback.json`
- Generated readback: `docs/evidence/2026-12-27-mj-req-290-implementation-phase-readback.md`
- Supporting read-only baseline and bounded-audit record:
  `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json`
- Tests: `tests/unit/test_implementation_phase_readback.py`

The ledger names the tested source commit/tree, host resource reading, open
dependencies, executed checks and one item per specification checklist criterion.
The validator parses section 290 on every run and requires the ledger to match
its phase letters, titles and criterion text in exact order. Missing, duplicate,
reordered or invented criteria fail closed.

## Semantics

- `PASS` requires `verification: LOCAL_EXECUTED`, at least one existing
  non-empty repository evidence path, no `gap` and no `blocked_by`. Recorded or
  source-only evidence can never be `PASS`, so code presence or a historical
  receipt cannot be relabeled as current-revision execution.
- `PARTIAL` records existing evidence plus a concrete gap. `NOT_RUN` records an
  unexecuted check and a concrete gap. `BLOCKED` also requires `blocked_by` issue
  numbers that appear as `OPEN` entries in `open_dependencies` and a concrete
  gap.
- Every claimed evidence path must be a relative POSIX path inside the root and
  must resolve to an existing non-empty file or non-empty directory. Traversal,
  absolute paths, backslashes, symlink escapes, empty files and empty
  directories are rejected.
- A phase disposition is `BLOCKED` if any criterion is blocked, else `PARTIAL` if
  any criterion is partial, else `NOT_RUN` if any criterion was not run, else
  `PASS`.

## Current readback (2026-12-27, source `bbb246a1eb30d74d08020f909a39486290dcca76`)

The ledger records 23 phases and 144 criteria: 20 PASS (baseline inspection,
architecture documentation and bounded audit items executed in the readback),
94 PARTIAL, 3 NOT_RUN and 27 BLOCKED. Phase dispositions are 2 PASS, 13 PARTIAL,
1 NOT_RUN (live-only Phase U) and 7 BLOCKED (phases C, F, K, L, M, N and T).
Named open dependencies are #172 (persistent browser profiles), #110 (AI and
document/answer consumer wiring and inference), #156 (continuous pipeline and
mock end-to-end flow) and #173 (remote authentication/authorization, edge TLS
and session-cookie evidence). Phase V heavy deployment gates and the Phase W
manual mock-data/dead-code reviews are NOT_RUN/PARTIAL in this slice; historical
passes remain attributed to their recorded revisions, not this readback source.

Issue #291 stays open. Do not promote canonical matrix result, close the issue or
claim `Closes #291` from this readback. Update the ledger and regenerate the
Markdown only when the underlying evidence changes, then re-run the normal-caller
tests and the repository read-only validators.
