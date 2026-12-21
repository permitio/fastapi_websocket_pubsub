#!/usr/bin/env bash
set -euo pipefail

version=8.30.1
sha256=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
archive="$RUNNER_TEMP/gitleaks.tar.gz"
release="https://github.com/gitleaks/gitleaks/releases/download/v$version"
curl --fail --silent --show-error --location --proto '=https' --retry 3 \
  --output "$archive" "$release/gitleaks_${version}_linux_x64.tar.gz"
echo "$sha256  $archive" | sha256sum --check -
mkdir -p "$RUNNER_TEMP/bin"
tar -xzf "$archive" -C "$RUNNER_TEMP/bin" gitleaks
echo "$RUNNER_TEMP/bin" >>"$GITHUB_PATH"
