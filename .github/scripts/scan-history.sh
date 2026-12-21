#!/usr/bin/env bash
set -euo pipefail

if [[ $(git rev-parse --is-shallow-repository) != false ]]; then
  echo "::error::The history scan requires a full checkout." >&2
  exit 2
fi

report="${RUNNER_TEMP}/gitleaks.sarif"
log="${RUNNER_TEMP}/gitleaks.log"
if ! gitleaks git --config .gitleaks.toml --redact --no-banner \
  --exit-code 0 --log-opts="--pretty=medium --all" --report-format sarif \
  --report-path "${report}" >"${log}" 2>&1; then
  echo "::error::Gitleaks failed. Check the pinned binary and repository configuration." >&2
  exit 2
fi

# A git subprocess failure can leave an empty report and a zero exit code.
if grep -q 'stderr is not empty' "$log" || ! grep -Eq '[1-9][0-9]* commits? scanned' "$log"; then
  echo "::error::Gitleaks did not scan the history. Check the checkout and scanner." >&2
  exit 2
fi
if ! count=$(jq -e '
  select(.runs | type == "array" and length > 0)
  | select(all(.runs[]; .results | type == "array"))
  | [.runs[].results[]] | length
' "$report"); then
  echo "::error::The Gitleaks report is missing or incomplete." >&2
  exit 2
fi
echo "findings=${count}" >>"${GITHUB_OUTPUT}"
