#!/usr/bin/env bash
set -euo pipefail

# 0 clean, 1 advisories, 2 incomplete. Never reuse output from a failed scan.
if [[ $# -ne 1 || -z $1 ]]; then
  echo 'Usage: bash .github/scripts/audit.sh <report.json>' >&2
  exit 2
fi
report=$1
requirements=$(mktemp) || exit 2
trap 'unlink "$requirements"' EXIT
if ! uv export --locked --all-extras --no-emit-project --no-annotate --no-header \
  --no-emit-package fastapi-websocket-rpc --no-emit-package permit-broadcaster >"$requirements"; then
  echo 'Unable to export dependencies. Check uv.lock and the installed uv version.' >&2
  exit 2
fi

status=0
uv run --no-sync pip-audit --strict --require-hashes --disable-pip --desc off \
  --format json -r "$requirements" >"$report" || status=$?
node .github/scripts/python-audit.ts "$report" "$status"
