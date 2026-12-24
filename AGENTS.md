# FastAPI WebSocket Pub/Sub

`fastapi_websocket_pubsub/` contains the Python library. Keep protocol and connection changes
compatible with existing clients. Use [the contributor guide](CONTRIBUTING.md) for setup.

## Check a change

```sh
uv sync --locked --all-extras
pnpm audit --audit-level=low
pnpm install --frozen-lockfile --ignore-scripts
uv run --locked --all-extras prek install
uv run --locked --all-extras ruff check .
uv run --locked --all-extras ruff format --check .
uv run --locked --all-extras ty check
uv run --locked --all-extras pytest -q
uv build --no-sources
pnpm run check
pnpm run test
uv run --locked --all-extras prek run --all-files
```

## Rules

- Use absolute package imports, typed public APIs and Google-style docstrings. Keep Python
  compatible with the minimum version declared in `pyproject.toml`.
- Test changes in `tests/`. Exercise cancellation and failure paths for async work, and close
  clients, broker connections and tasks on every exit. Prefer loopback or in-memory transports.
- Keep `examples/` and README code runnable. Use the [migration guide](MIGRATION.md) and the
  skills for the move [to 1.0](skills/fastapi-websocket-pubsub-1-migration/SKILL.md) and
  [to 2.0](skills/fastapi-websocket-pubsub-2-migration/SKILL.md) for consumers. Update the guide
  with each breaking change.
- Regenerate lockfiles with uv or pnpm. Keep Node scripts in `.github/scripts/`
  and their private package manifest and lockfile at the repository root.
- Pin third-party actions to reviewed commit hashes. Test notifications offline. Never commit
  generated previews, credentials or live data. Report security issues privately.
- Leave versions, releases and registry configuration alone unless explicitly asked to change them.
