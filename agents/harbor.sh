#!/usr/bin/env bash
# Always load adapters from this checkout, regardless of the caller's working directory.
set -euo pipefail
AGENTS_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONPATH="$AGENTS_ROOT${PYTHONPATH:+:$PYTHONPATH}"
exec uvx --from harbor==0.23.0 harbor "$@"
