#!/bin/bash
set -euo pipefail

args=(--domain "${MINI_AGENTS_DOMAIN:-miniinstalments}" --port "${MINI_AGENTS_PORT:-9101}")
if [ "${MINI_AGENTS_UNSAFE:-0}" = "1" ]; then
    args+=(--unsafe)
fi

exec python -m mini_agents "${args[@]}"
