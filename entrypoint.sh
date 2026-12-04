#!/bin/bash
set -euo pipefail

args=(--domain "${MINI_AGENTS_DOMAIN:-miniinstalments}" --port "${MINI_AGENTS_PORT:-9101}")
if [ "${MINI_AGENTS_UNSAFE:-0}" = "1" ]; then
    args+=(--unsafe)
fi
# A rule-based variant keeps one ledger for the whole execution and can log
# its events; --execution and --event-log also make the state summary
# unreachable and write the final ledger on stop.
if [ -n "${MINI_AGENTS_VARIANT:-}" ]; then
    args+=(--variant "$MINI_AGENTS_VARIANT")
fi
if [ -n "${MINI_AGENTS_EXECUTION:-}" ]; then
    args+=(--execution "$MINI_AGENTS_EXECUTION")
fi
if [ -n "${MINI_AGENTS_EVENT_LOG:-}" ]; then
    args+=(--event-log "$MINI_AGENTS_EVENT_LOG")
fi

exec python -m mini_agents "${args[@]}"
