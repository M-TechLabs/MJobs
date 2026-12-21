# MJobs local developer entrypoints.
PYTHON ?= python
PREPUSH_ARGS ?=

.PHONY: prepush prepush-fast

# Full pre-push gate: CI-fast local checks plus disposable PostgreSQL/Redis
# integration tests in Docker. Never installs packages or bypasses checks.
prepush:
	$(PYTHON) tools/dev/prepush.py --integration $(PREPUSH_ARGS)

# Fast subset for quick iteration (no Docker fixture).
prepush-fast:
	$(PYTHON) tools/dev/prepush.py $(PREPUSH_ARGS)
