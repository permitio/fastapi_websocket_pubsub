#!/usr/bin/env bash
set -euo pipefail

# Exit 2 for an incomplete scan, 1 for fixable high or critical findings.
trap 'echo "Trivy could not finish the dependency scan." >&2; exit 2' ERR
report="${1:?Pass the path for the Trivy JSON report}"
scan=$(mktemp -d "$RUNNER_TEMP/locks.XXXXXXXX")
mkdir -p "$scan/.github/scripts"
cp uv.lock pyproject.toml "$scan/"
cp .github/scripts/{pnpm-lock.yaml,package.json} "$scan/.github/scripts/"
# Consumers don't install uv.lock or inherit this repository's package age limit.
for resolution in lowest-direct highest; do
  if [[ $resolution == lowest-direct ]]; then
    python=3.11
  else
    python=3.15
  fi
  mkdir "$scan/$resolution"
  uv pip compile --quiet --all-extras --no-annotate --no-sources --exclude-newer false \
    --resolution "$resolution" --python-version "$python" pyproject.toml \
    -o "$scan/$resolution/requirements.txt"
done
trivy fs --scanners vuln --pkg-types library --list-all-pkgs --include-dev-deps \
  --format json --output "$report" --ignorefile /dev/null --ignore-unfixed=false "$scan"

if ! jq -e '
  .SchemaVersion == 2 and (.Results | length == 4) and
  ([.Results[] | select(.Type == "pip" and any(.Packages[]; .Name == "fastapi")) | .Target]
    | sort == ["highest/requirements.txt", "lowest-direct/requirements.txt"]) and
  any(.Results[]; .Type == "uv" and .Target == "uv.lock" and
    any(.Packages[]; .Name == "fastapi") and any(.Packages[]; .Name == "pytest")) and
  any(.Results[]; .Type == "pnpm" and .Target == ".github/scripts/pnpm-lock.yaml" and
    any(.Packages[]; .Name == "typescript")) and
  all(.Results[]; .Vulnerabilities == null or (.Vulnerabilities | type == "array"))
' "$report" >/dev/null; then
  echo 'Trivy did not scan both lockfiles and their development dependencies.' >&2
  exit 2
fi
jq '.Results[] | {Target, packages: (.Packages | length), findings: (.Vulnerabilities | length)}' \
  "$report"
if jq -e 'any(.Results[].Vulnerabilities[]?;
  (.Severity == "HIGH" or .Severity == "CRITICAL") and (.FixedVersion | length > 0))' \
  "$report" >/dev/null; then
  echo '::error::Fixable high or critical vulnerabilities found.' >&2
  marker=$(uuidgen)
  echo "::stop-commands::$marker"
  jq '.Results[].Vulnerabilities[]? | {PkgName,VulnerabilityID,Severity,FixedVersion}' "$report"
  echo "::$marker::"
  exit 1
fi
