#!/usr/bin/env bash
set -euo pipefail

if [[ $(git rev-parse --is-shallow-repository) != false ]]; then
  echo 'Secret scans require checkout with fetch-depth 0.' >&2
  exit 2
fi
for commit in "$SCAN_BASE" "$SCAN_HEAD"; do
  if ! [[ $commit =~ ^[0-9a-f]{40}$ ]] || ! git cat-file -e "$commit^{commit}"; then
    echo 'Secret scan requires both full commit IDs in the checkout.' >&2
    exit 2
  fi
done
range="$SCAN_BASE..$SCAN_HEAD"
if [[ $(git rev-list --count "$range") == 0 ]]; then
  echo 'The secret scan commit range is empty.' >&2
  exit 2
fi

# Keep the scanner's raw log out of CI, even if a tool prints a finding before redaction.
log="$RUNNER_TEMP/gitleaks.log"
status=0
gitleaks git --config .gitleaks.toml --redact --no-banner --exit-code 12 \
  --log-opts="--pretty=medium $range" . >"$log" 2>&1 || status=$?
if grep -q 'stderr is not empty' "$log" || ! grep -Eq '[1-9][0-9]* commits? scanned' "$log" ||
  [[ $status -ne 0 && $status -ne 12 ]]; then
  echo 'Gitleaks could not scan every commit. Check the checkout and config.' >&2
  exit 2
fi
if [[ $status -eq 12 ]]; then
  echo "Possible secret. Run gitleaks git --redact --verbose --log-opts='$range' locally." >&2
  exit 1
fi
echo 'Gitleaks checked the new commits.'
