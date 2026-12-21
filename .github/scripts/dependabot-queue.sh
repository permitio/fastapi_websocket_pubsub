#!/usr/bin/env bash
# Counts the open Dependabot pull requests and how many days the oldest has been
# open, for the weekly Slack notice (the notify job of security.yml): step outputs
# `open` and `oldest_days` (empty when none is open). Needs GH_TOKEN with
# pull-requests: read, and GITHUB_REPOSITORY.
#
# Exit codes: 0 counted; 1 the GitHub API call failed.
set -euo pipefail

if ! prs=$(gh pr list --repo "${GITHUB_REPOSITORY:?}" --app dependabot --state open \
  --limit 200 --json createdAt); then
  echo "::warning title=Dependabot queue not counted::gh pr list failed."
  exit 1
fi
now=$(date -u +%s)
open=$(jq -e 'select(type == "array") | length' <<<"${prs}")
oldest_days=$(jq --argjson now "${now}" \
  'map(.createdAt | fromdateiso8601) | min
  | if . == null then "" else (($now - .) / 86400 | floor) end' \
  <<<"${prs}")
oldest_days=${oldest_days//\"/}
echo "${open} open Dependabot pull request(s); the oldest is ${oldest_days:-no} day(s) old."
delimiter="output-$(openssl rand -hex 16)"
{
  printf 'open<<%s\n%s\n%s\n' "${delimiter}" "${open}" "${delimiter}"
  printf 'oldest_days<<%s\n%s\n%s\n' "${delimiter}" "${oldest_days}" "${delimiter}"
} >>"${GITHUB_OUTPUT:-/dev/null}"
