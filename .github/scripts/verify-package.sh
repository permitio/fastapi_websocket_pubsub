#!/usr/bin/env bash
set -euo pipefail

cd "$RUNNER_TEMP/candidate"
printf '%s  SHA256SUMS\n' "$DIGEST" | sha256sum -c -
sha256sum -c SHA256SUMS

name=${GITHUB_REPOSITORY#*/}
project=${name//_/-}
[[ $VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
curl --proto '=https' --fail --silent --show-error --retry 10 --retry-delay 10 \
  --retry-all-errors --max-time 20 --retry-max-time 180 \
  "https://pypi.org/pypi/$project/$VERSION/json" --output release.json

for file in dist/*.whl dist/*.tar.gz; do
  gh attestation verify "$file" --repo "$GITHUB_REPOSITORY" --source-digest "$GITHUB_SHA"
  gh attestation verify "$file" --repo "$GITHUB_REPOSITORY" --source-digest "$GITHUB_SHA" \
    --predicate-type https://cyclonedx.org/bom
  url=$(jq -er --arg filename "${file##*/}" --arg version "$VERSION" --arg name "$project" '
    select((.info.name | ascii_downcase | gsub("_"; "-")) == $name and .info.version == $version)
    | [.urls[] | select(.filename == $filename and .yanked == false)]
    | select(length == 1) | .[0].url
    | select(startswith("https://files.pythonhosted.org/packages/"))
  ' release.json)
  curl --proto '=https' --fail --silent --show-error --retry 5 --retry-delay 10 \
    --retry-all-errors --max-time 30 --retry-max-time 180 "$url" --output downloaded
  if ! cmp -s "$file" downloaded; then
    echo "::error::PyPI bytes differ for $file. Investigate before publishing again." >&2
    exit 1
  fi
done
