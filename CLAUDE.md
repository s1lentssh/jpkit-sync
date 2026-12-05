# jpkit-sync

Self-hosted Anki sync server and a bridge that reads synced decks for jpkit.dev. Public, AGPL-3.0-or-later because it imports the `anki` library; jpkit (private) talks to it only over HTTP. README.md has the API and settings.

## Layout

```
src/jpkit_sync/
  users.py      User / Users pydantic types (the validation), load and save of the cached list (`name:hash` lines, atomic write)
  launcher.py   the `sync` service: FastAPI + its own uvicorn loop owning the sync server child (SIGINT to stop; exits non-zero when the child dies by itself)
  decks.py      per-user lock, opens the bridge copy with `server=True`, syncs (any full sync is a download: the server wins), reads the deck tree
  bridge.py     the `bridge` service: FastAPI, settings read from env per request
tests/          conftest.py helpers: `hashed` (jpkit's hash rule), `key`, `sync` (a client sync like the apps), `add`, fixture `server` (real sync server)
```

## Commands

- `make test`: pytest, `--cov-fail-under=100` with branch coverage (the user's gate)
- `make lint`: ruff format check, ruff, basedpyright on `src tests` (exits non-zero on warnings too)
- `make build`: image `ghcr.io/s1lentssh/jpkit-sync:latest`, used by jpkit-core's compose
- CI (`.github/workflows/ci.yml`): lint, test, then `make build push` on `main`. The GHCR package is private; jpkit-core's deploy pulls it because the package grants the jpkit-core repository read access ("Manage Actions access")

## Facts worth keeping

- The launcher is tested as a process; coverage follows it through `[tool.coverage.run] patch = ["subprocess"]`. Its tests stub the server by putting a fake `anki` package on the child's `PYTHONPATH` (no test-only settings)
- `server=True` makes Anki take the day from the collection's stored `localOffset`, so due counts follow the user's apps, not the container's timezone. It also hides local changes from sync, so it is right only while the bridge does not write (milestone 1)
- With both sides empty Anki lists one `Default` deck with zero counts, as the apps do
- Launcher exits: uvicorn itself exits 3 on a failed start (port taken), a stop signal is re-raised after shutdown (SIGTERM gives -15), so `run()` returns only when the child died (exit 1 with its code in the message)
- Wrong sync key: `SyncError` with `kind == AUTH` (bridge answers 401); server down: `NetworkError` (500)

## Conventions

- Flat modules, no hexagonal layout (user's choice)
- Never commit or push unless asked, then without attribution
- Typed signatures, named arguments, early returns, one-word names, failures propagate, comments only for the why (capital first letter, no trailing period), no long dashes
- Never change lint or type config unasked; ignores are rule-specific with a reason
