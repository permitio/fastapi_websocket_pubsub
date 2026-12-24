# Contributing

Use [GitHub issues][issues] for reproducible bugs and proposals. For security reports use
[the private reporting process](SECURITY.md). Please follow our
[code of conduct](CODE_OF_CONDUCT.md).

## Set up a checkout

Install [uv][uv], Git, Bash, jq, Go for the hooks, and the Node.js and pnpm versions pinned in
[the workflow tools manifest](package.json). Node runs the automation only.
The Python package requires Python 3.11 or later. uv selects the interpreter in
[`.python-version`](.python-version) for development.

```sh
uv sync --locked --all-extras
pnpm audit --audit-level=low
pnpm install --frozen-lockfile --ignore-scripts
uv run --locked --all-extras prek install
```

## Run the checks

Run from the repository root. For a targeted test, add its file or node ID after `pytest -q`.

```sh
uv lock --check
uv run --locked --all-extras ruff check .
uv run --locked --all-extras ruff format --check .
uv run --locked --all-extras ty check
uv run --locked --all-extras pytest -q
uv build --no-sources
uv run --locked --all-extras prek run --all-files
```

After a change to what clients, servers or a broker exchange, also run the tests with released
packages. They install releases from PyPI in environments of their own and run them as the
server and as the client.

```sh
uv run --locked --all-extras pytest -q --no-cov -m wire_compat
```

The tests with the marker `integration` share events between two servers through a real Postgres
and Redis. They need Docker Compose, and CI runs them too.

```sh
docker compose up --wait
uv run --locked --all-extras pytest -q --no-cov -m integration
docker compose down --volumes
```

If a port is taken, set another one and the URL that goes with it before you start the services:
`PUBSUB_REDIS_PORT=16379` with `PUBSUB_REDIS_URL=redis://127.0.0.1:16379`, or
`PUBSUB_POSTGRES_PORT=15432` with
`PUBSUB_POSTGRES_URL=postgres://postgres:postgres@127.0.0.1:15432/pubsub`.

The tests report branch coverage. CI also tests the lowest direct and highest compatible
dependency versions and checks that the built wheel imports in a clean environment.
To try the examples, run the following commands in separate terminals in order. Wait for
the client to print `Listening` before sending the request.

```sh
uv run --locked --all-extras python examples/pubsub_server_example.py
uv run --locked --all-extras python examples/pubsub_client_example.py
curl --fail http://127.0.0.1:8000/trigger
```

For workflow changes, check formatting, lint and types, then run the workflow tests.

```sh
pnpm run check
pnpm run test
```

The [`slack-notify`][slack-notify] action words and posts the Slack messages: the release
outcome, the weekly security scan when it has something to report, and a failed CI run on
`master`. To change a message, edit the `config` of its step. The action's README lists the keys.
With `dry-run: true` on the step it posts nothing, sets the message as its output `payload`, and
fails if the configuration is wrong. The logs of this repository are public, so never print the
message of the security scan.

## Send a pull request

- Branch from `master` and include a test that shows the behavior change. Explain how you tested
  it and flag changes to subscription, reconnection or wire behavior.
- Update examples when changing an API. Add migration steps for breaking changes.
- For Python dependencies, edit `pyproject.toml`, refresh `uv.lock` with `uv lock`, and inspect
  both the library's compatible ranges and the development pins. Run the locked checks again.
- Keep workflow tooling in `.github/scripts`. Update its manifest and pnpm lockfile together.
  The checks use a seven-day cooldown and disable installation scripts.
- Use synthetic test data. Keep private events, broker credentials and webhooks out of every
  change, including screenshots and logs.

## How maintainers publish

Pull requests and merges run checks. Only publishing a stable GitHub release can trigger
[publication](.github/workflows/release.yml).

1. Configure PyPI Trusted Publishing for `permitio/fastapi_websocket_pubsub`, workflow
   `release.yml`, and the protected GitHub environment `pypi`. Require reviewer approval
   on that environment. The publish job uses OpenID Connect. Check the publisher on PyPI before
   the first release, because no other step tests it.
2. In a dedicated release change, check [PyPI history][history], select an unused higher
   version and update the manifest, lockfile and changelog together. The old workflow rewrote
   versions at build time, so older source metadata can differ from published versions.
3. After review and merge, wait until CI passes on `master`. A published release and its tag
   cannot be replaced. Then publish the GitHub release for that commit with a tag matching the
   committed version, either `X.Y.Z` or `vX.Y.Z`. The workflow validates the tag, tests, builds
   and records checksums before requesting approval.
4. Review the candidate before approving. The publisher checks those files, attests the
   distributions and their dependency inventory, and sends the same files to PyPI.
   A separate job verifies attestations and compares downloaded bytes against the originals.
   If publication or verification fails, inspect PyPI and the workflow before any retry.
5. If the commit is good, correct the cause and re-run the failed jobs. If the fix needs a new
   commit, release it as the next version. While PyPI has no file of the version, the other form
   of the tag (`vX.Y.Z` instead of `X.Y.Z`) can publish it from the new commit.

For builds made by this workflow, place the downloaded wheel or source archive in `dist/`.
Use the GitHub CLI on each file to verify its provenance and CycloneDX inventory.

```sh
for file in dist/*.whl dist/*.tar.gz; do
  test -f "$file" || continue
  gh attestation verify "$file" --repo permitio/fastapi_websocket_pubsub
  gh attestation verify "$file" --repo permitio/fastapi_websocket_pubsub \
    --predicate-type https://cyclonedx.org/bom
done
```

[issues]: https://github.com/permitio/fastapi_websocket_pubsub/issues
[uv]: https://docs.astral.sh/uv/
[slack-notify]: https://github.com/permitio/actions/tree/main/slack-notify
[history]: https://pypi.org/project/fastapi-websocket-pubsub/#history
