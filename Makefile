# MJobs local developer entrypoints.
PYTHON ?= python

.PHONY: prepush prepush-fast

# Full pre-push gate: CI-fast local checks plus disposable PostgreSQL/Redis
# integration tests in Docker. Never installs packages or bypasses checks.
prepush:
	$(PYTHON) tools/dev/prepush.py --integration

# Fast subset for quick iteration (no Docker fixture).
prepush-fast:
	$(PYTHON) tools/dev/prepush.py
