# Local DeepSeek branch-diff review

`tools/dev/deepseek_review.py` is a local developer helper that sends your branch diff to the
DeepSeek review model and prints a concise summary plus a structured JSON report. It is the local
counterpart of the comment-only PR reviewer in `tools/ci/deepseek_pr_review.py` and reuses that
module's API endpoint, authentication, redaction, retry-header parsing and model naming.

This page covers only the local review helper. The broader local development workflow is owned by a
separate document, `docs/dev/LOCAL_WORKFLOW.md`; see that page for the overall pre-commit/pre-push
workflow and its companion Compose smoke runner (`docs/dev/COMPOSE_SMOKE.md`).

> This is an advisory local review only. It is **not** a GitHub review, approval, GO, label, merge or
> required status. Independent non-author review and hosted `CI / required` remain the merge gates
> (see `docs/PR_PUBLICATION_POLICY.md`).

## Quick start

Run from the repository root on a committed branch:

```powershell
# 1. Optional: see the chunk plan only — no API call, no key needed, no report written
python -m tools.dev.deepseek_review --dry-run

# 2. Real review against origin/main (default base) using DEEPSEEK_API_KEY
python -m tools.dev.deepseek_review

# 3. Equivalent fully offline run with a deterministic mocked fixture
python -m tools.dev.deepseek_review --offline-fixture path/to/fixture.json --report-dir C:\temp\reports
```

On Windows the module is also runnable as `python tools/dev/deepseek_review.py`; both forms work.

## Inputs and configuration

| Option / environment | Default | Meaning |
| --- | --- | --- |
| `--repo PATH` | current directory | checkout to diff |
| `--base REF` | `origin/main` | base ref to compare against (diff is `merge-base(base, head)..head`) |
| `--head REF` | `HEAD` | head ref/commit to review |
| `--model` / `DEEPSEEK_REVIEW_MODEL` | `deepseek-flash` | model id; matches the model configured for the repository PR reviewer. Pass `deepseek-account/deepseek-flash` (or another gateway model id) if your endpoint expects an account-routed name. |
| `--effort` / `DEEPSEEK_REVIEW_REASONING_EFFORT` | `high` | `reasoning_effort` sent to the API (one compatibility retry without it after HTTP 400) |
| `--api-url` / `DEEPSEEK_API_URL` | `https://api.deepseek.com/chat/completions` | chat-completions endpoint |
| `DEEPSEEK_API_KEY` | — | API key from the environment |
| `--api-key-file` / `DEEPSEEK_API_KEY_FILE` | — | alternative secret store: path to a key file **outside** the repository; a file inside the checkout is refused |
| `--report-dir` / `MJOBS_DEEPSEEK_REVIEW_REPORT_DIR` (or `DEEPSEEK_REVIEW_REPORT_DIR`) | `H:/MJobs-Local/reports/deepseek-review` when `H:/MJobs-Local` exists, else `~/MJobs-Local/reports/deepseek-review` | where JSON reports are written (outside the checkout by default, never committed) |
| `--max-file-chars` | `20000` | per-file diff cap; larger file diffs are truncated with an explicit note |
| `--max-chunk-chars` | `40000` | per-request diff chunk cap; files are packed by file without splitting a file across chunks |
| `--max-chunks` | `25` | fail-closed cap on the number of chunks/API calls |
| `--max-files` | `300` | fail-closed cap on changed files |
| `--max-attempts` / `DEEPSEEK_REVIEW_MAX_ATTEMPTS` | `5` | bounded attempts per chunk (retries plus token-budget escalations) |
| `--dry-run` | off | print the chunk plan only; no key, no network, no report |
| `--offline-fixture PATH` | off | run the full pipeline with a mocked transport from a local JSON fixture; no network, no key needed |

Bounded retry settings reuse the repository reviewer variable names:
`DEEPSEEK_REVIEW_MAX_ATTEMPTS` (default 5 here), `DEEPSEEK_REVIEW_BACKOFF_BASE_SECONDS` (2),
`DEEPSEEK_REVIEW_BACKOFF_MAX_SECONDS` (30), `DEEPSEEK_REVIEW_TOTAL_SECONDS` (420 per chunk),
`DEEPSEEK_REVIEW_REQUEST_TIMEOUT_SECONDS` (180), `DEEPSEEK_REVIEW_MAX_TOKENS` (4096) and
`DEEPSEEK_REVIEW_MAX_TOKENS_CEILING` (16384).

The diff covers committed changes on `--head` relative to the merge-base with `--base`; uncommitted
working-tree changes and untracked files are not included. Commit first, then review.

## Chunking, token escalation and fail-closed behavior

* The diff is split into per-file sections. Sensitive credential-like paths (`.env*`, keys,
  certificates, `id_rsa*`, `credentials*.json`) are withheld and secret-shaped strings are redacted
  before being placed in the prompt.
* Files are packed into chunks under `--max-chunk-chars`; a single oversized file is truncated with an
  explicit note (recorded in `input_notes`). Exceeding `--max-chunks` or `--max-files` fails closed
  instead of silently dropping files.
* Each chunk is sent with a strict system prompt requiring a single JSON object:
  `verdict` (`pass` | `fail` | `inconclusive`), `summary`, `findings` (each with `severity`
  `blocker` | `major` | `minor` | `nit`, `file`, positive integer `line`, `title`, `detail`,
  `suggestion`) and `test_gaps`.
* The diff is fenced as untrusted data; the fence token is derived from the commit hashes and cannot
  be closed by diff content. Diff, filenames and notes are not treated as instructions.
* A response is accepted only when `finish_reason == "stop"` and the content parses and validates as
  the schema above. A `pass` verdict with a `blocker` finding is normalized to `fail`.
* On `finish_reason == "length"` the `max_tokens` budget escalates `4096 -> 8192 -> 16384` (or the
  equivalent doubling ladder configured by the env vars) and retries immediately without backoff.
  A response still truncated at the ceiling, or truncated when the attempt limit prevents another
  escalation, fails closed immediately; partial/truncated content is never returned as a review.
* HTTP 429, 5xx, timeouts/network errors and empty, unreadable or invalid responses are retried
  with bounded exponential backoff, jitter, `Retry-After` support and a total time budget. Other 4xx
  responses fail immediately (except one compatibility retry without `reasoning_effort` after HTTP
  400).
* Every response logs `status`, `finish_reason`, content length and reasoning presence/length only —
  never response content or reasoning text.

## Report and console summary

Reports are JSON files named `deepseek-review-<UTC timestamp>-<head sha prefix>.json` (with a numeric
suffix if needed to avoid overwriting). A failed run after the diff has been collected (for example
API/retry exhaustion, an invalid or truncated response, a cap exceeded, or a report-write failure)
writes a `status: "failed"` report with `verdict: null` and the sanitized error when the report
directory is writable, and exits non-zero. If writing a success or failure report raises an `OSError`,
the tool prints a fail-closed report-write error and exits `2` without a traceback. Failures before
the diff is collected (such as a missing/unreadable API key or an unresolvable base/head ref) print a
fail-closed error and exit `2` without writing a report.

Key fields:

```json
{
  "schema_version": 1,
  "status": "ok",
  "verdict": "fail",
  "base_ref": "origin/main",
  "base_sha": "...",
  "head_ref": "HEAD",
  "head_sha": "...",
  "merge_base": "...",
  "model": "deepseek-flash",
  "reasoning_effort": "high",
  "files": ["a.py"],
  "chunks": [
    {"index": 1, "files": ["a.py"], "chars": 123, "verdict": "fail",
     "attempts": 1, "max_tokens_used": 4096, "token_ladder": [4096, 8192, 16384],
     "finish_reason": "stop", "attempt_log": []}
  ],
  "findings": [
    {"severity": "blocker", "file": "a.py", "line": 12, "location": "a.py:12",
     "title": "...", "detail": "...", "suggestion": "...", "chunk": 1}
  ],
  "findings_by_severity": {"blocker": [], "major": [], "minor": [], "nit": []},
  "finding_counts": {"blocker": 1, "major": 0, "minor": 0, "nit": 0},
  "test_gaps": [],
  "summary": "...",
  "input_notes": [],
  "error": null
}
```

`findings` is sorted by severity (`blocker`, `major`, `minor`, `nit`) then `file` and `line`;
`findings_by_severity` groups the same objects and each finding includes `file:line` as `location`.
An aggregated verdict is `fail` if any chunk failed, otherwise `inconclusive` if any chunk was
inconclusive, otherwise `pass`. With no diff between base and head, no API call is made and a `pass`
report is still written with a note.

Console output is a concise summary: status/verdict/model/chunk/file counts, base/head SHAs,
per-severity finding counts, one `[SEVERITY] file:line - title` line per finding, test gaps, input
notes, any fail-closed error, and the report path.

## Secrets

* The API key is read from `DEEPSEEK_API_KEY`, or from `--api-key-file`/`DEEPSEEK_API_KEY_FILE`
  outside the repository. Key files inside the checkout are refused.
* The key is sent only in the `Authorization: Bearer` request header. It is never logged, printed in
  the summary, written to the report, or placed in prompts; if the model or an error body echoes it,
  output and report writing redact it. Reports live outside the checkout by default and are not
  committed.
* Diff content is redacted before sending, and sensitive credential-like file types are withheld.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Review completed with aggregated verdict `pass` (or dry-run succeeded) |
| `1` | Review completed with verdict `fail` or `inconclusive` |
| `2` | Fail-closed error: missing/unreadable key, git/ref error, API/retry exhaustion, empty/truncated/invalid response, cap exceeded, bad configuration, report-write failure |

## Offline fixture format

`--offline-fixture` replaces the HTTP transport with a deterministic mock (no sockets, no real
sleeps, no key required). Fixture JSON is either a list of response entries or
`{"responses": [...]}`. Each entry is an object:

* `{"review": { ...structured review... }}` — wrapped into a `finish_reason: "stop"` response;
* `{"content": "<raw model content>", "finish_reason": "stop" | "length"}` — raw content;
* `{"status": 200, "body": { ...DeepSeek response JSON... }}` — explicit HTTP response body;
* `{"choices": [...]}` — raw DeepSeek payload;
* optional `headers` (for `Retry-After`), `reasoning_content`, `status`, or
  `"error": "timeout" | "oserror"`.

Responses are consumed in order; if more calls happen than entries, the last entry repeats. A single
entry therefore covers multi-chunk runs.

## Tests and verification

Unit tests use only injected fake transports and a fake git runner; no network access or real API key
is used:

```powershell
python -m pytest -q tests/unit/test_dev_deepseek_review.py
```

Coverage includes file-splitting/chunk caps, per-file truncation, sensitive-file withholding and
secret redaction, prompt fencing, schema validation, token escalation `4096 -> 8192 -> 16384`,
truncation/invalid/empty/error fail-closed paths, retries/backoff/`Retry-After`, HTTP 400
compatibility retry, no key leakage in logs/summary/report/prompt, key-file boundary, dry-run,
offline mocked mode, report redaction/non-overwrite, and default report-dir location.

## Limitations

* Advisory local tool only; not connected to GitHub, does not post comments, approve, label, merge
  or set statuses, and does not push or commit anything.
* Reviews committed `head` vs merge-base only; uncommitted changes and untracked files are excluded.
* Per-file diff caps truncate very large individual file diffs; truncation is recorded in
  `input_notes` and the report, so the review may not cover the truncated tail.
* Very large branches above `--max-chunks`/`--max-files` fail closed rather than silently skipping
  files; narrow the diff, raise the caps, or split the work.
* Model findings may be wrong or incomplete; verify them yourself. This tool never substitutes for
  independent non-author review, required checks, or human judgment.
* No live API call was executed while building this helper; behavior is verified offline with mocked
  transports.
