# #1845 Sources (Career Ledger) screenshots

Before and after views of the Sources screen redesign on top of the shared Career Ledger design system. All captures use the sanitized fictional `Morgan Example` fixture. No real resume, application, account, credential, or personal data is included.

## Captures

- `before/` contains the baseline captures from `H:\DEV\MJobs-campaign\design\screens\1845\before`.
- `after/` contains the redesigned screen, including the initial view, the public-source and candidate content view, the expanded candidate review state, and the expanded source relationship graph.
- Desktop captures are 1440×900; mobile captures are 390×844. Light and dark theme pairs are provided for the initial and content views. PNG dimensions were checked locally.

## Review notes

- The Sources screen uses existing Career Ledger tokens and components; the Sources CSS block adds no raw color literals.
- Existing shared design-token tests verify text, control, status, and focus-indicator contrast thresholds for light and dark themes (WCAG 2.1 AA pairs); the complete frontend test suite passes.
- Disclosure controls use native `details` / `summary` keyboard behavior, buttons and fields remain native controls, and custom disclosure summaries have visible `:focus-visible` outlines. A separate manual assistive-technology audit was not performed.
- Public source enrollment and collection retain existing provider-policy checks. Candidate review remains review-only; no external application submission is enabled.

## Verification

- `npm --prefix apps/web test` — PASS (244 files, 2,581 tests).
- `npm --prefix apps/web run build` — PASS (TypeScript and Vite production build; Vite reports the existing large-chunk advisory).
- `git diff --check` — PASS.
