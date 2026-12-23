# MJ-REF-053 (Refs #464): summary and decision support slice

Status: **PARTIAL**. #464 stays open. No acceptance record is changed.
Base of the backend commit: `76d927eb3d792ecc97b15ebdc501daddd99067ba`; the
consolidated branch `MulattoTech/mj-ref-053-brief-consolidation` was rebased onto
`origin/main` 433f74926 by cherry-pick. Synthetic fixtures only; no
live provider call, container, browser run or external submission.

## What changed

The existing read-only route
`GET /profiles/{profile_id}/jobs/{job_id}/decision-brief` now returns schema
version 3:

- `summary`: whole statements copied from the hash-checked description, at most
  three per section, with omitted and unclassified counts.
- `decision_support`: fit and gaps for the posting's structured skill lists,
  each citing the job field and approved profile facts; unassessed free-text
  requirements; risks; advisory next actions. It reports
  `INSUFFICIENT_EVIDENCE` without structured requirements or approved facts.
- `unknowns` now names sections that lost rows to the 12-row cap.

`summarize_job_description` also accepts an injected `AITaskRouter`. The
provider returns statement numbers and sections only. No route injects one, so
the route performs no provider call.

## Acceptance checklist

| Criterion | State | Evidence and gap |
| --- | --- | --- |
| Concise brief: responsibilities, requirements, compensation, risks, unknowns, match rationale | PARTIAL | All fields are returned and tested. `match_rationale` stays UNKNOWN for current match rows, which lack source lineage and scoring contributions. |
| Separate source facts from inferences; cite snapshot evidence for pursue/skip reasons | PARTIAL | `decision_effect` on each fit/gap cites job and profile evidence. Only structured skills are assessed, not education, experience years, location or pay preference. |
| Retain brief versions; no unsupported salary or qualification claims | PARTIAL | Content hashes change with source and profile. No brief table or historical readback exists. Unsupported-claim cases are tested. |

## Test strategy coverage

- Run: missing and conflicting compensation, prompt injection, denied,
  conflicting and unapproved profile facts, invalid provider output, mocked
  Ollama transport, persisted API readback on disposable SQLite.
- Web: vitest for the brief panel (profile evidence, conflict and inference
  labels, summary and fit/gap sections) and `tsc --noEmit` pass on the branch.
- NOT_RUN: browser readback of the panel, full unit suite, PostgreSQL/Redis,
  Compose, hosted CI, live provider inference.

## Limitations

- Statements are split on sentence punctuation and line breaks. A quote does
  not carry its list heading, and an abbreviation can split a sentence.
- Sections are chosen by English cue words or by the provider and are labelled
  as inferences.
- The panel renders summary highlights (with an inference label on section
  headings), fit with profile evidence refs, unevidenced gaps, conflicting gaps
  under their own heading, and next actions. It has not been browser-checked.
  The panel renders every schema-3 field: summary method, omitted and
  unclassified counts, requirement strength (labelled as inferred when derived
  from wording), decision effect per row, limitations, unassessed free-text
  requirements, flagged conditions and next-action evidence refs. Effect labels
  such as "supports skipping" are a wording choice still open for product review.
