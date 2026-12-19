#!/bin/bash
# Entrypoint for the ephemeral JIT runner container.
# JIT config arrives on stdin, never argv/env files; never enable xtrace.
set -euo pipefail
umask 077

if [ -t 0 ]; then
    echo "JIT config must be supplied on stdin" >&2
    exit 64
fi

# normalize_jit.py reads stdin, forces disableUpdate/ephemeral in the JIT
# config's .runner JSON, and emits only the transformed single-use config.
JIT_CONFIG="$(/usr/bin/python3.12 /opt/mjobs/normalize_jit.py)"
if [ -z "${JIT_CONFIG}" ]; then
    echo "JIT config normalization failed" >&2
    exit 65
fi
export ACTIONS_RUNNER_INPUT_JITCONFIG="${JIT_CONFIG}"
unset JIT_CONFIG

cd /var/lib/mjobs-runner/runner
exec ./run.sh
