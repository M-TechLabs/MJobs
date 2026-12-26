# #110 AI task consumer screenshots

Before and after captures for the explicit free-form answer draft action in the
Applications screen. All data is the fictional local fixture (`Alex Fixture`,
`Example Systems Inc.`) with a local in-process stand-in provider; no real
model or external network call is involved.

## Sources

- **Before:** clean `origin/main` `apps/web` built into a temporary directory and
  served by an isolated loopback FastAPI app (bound to an ephemeral
  `http://127.0.0.1:<port>/` origin) against a temporary SQLite fixture.
- **After:** this branch's `apps/web/dist`, served by the same isolated loopback
  app with the synthetic `free_form_answers` task configured and an in-process
  stand-in provider returning a review-required draft.

## Captures

All captures are headless Chromium (`deviceScaleFactor: 1`) on the
`Applications` route, with the `Data Engineer` application selected and the
first `Application answers` question filled with `Have you used Python and SQL?`.

- `before-desktop.png`, `after-desktop.png`: viewport `1280x900`.
- `before-mobile.png`, `after-mobile.png`: viewport `390x844`.

The after captures show the explicit `Draft answer with AI` action, the
`AI answer draft` region with the synthetic draft, its cited approved facts, and
the `Use AI draft (review required)` action. The before captures show the same
question state without that action or draft region.
