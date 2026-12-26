# jpkit-sync

Self-hosted Anki sync server and a bridge that reads synced decks for jpkit.dev. Public, AGPL-3.0-or-later because it imports the `anki` library; jpkit (private) talks to it only over HTTP. README.md has the API and settings.

## Layout

```
src/jpkit_sync/
  users.py      User / Users pydantic types (the validation), load and save of the cached list (`name:hash` lines, atomic write)
  launcher.py   the `sync` service: FastAPI + its own uvicorn loop owning the sync server child (SIGINT to stop; exits non-zero when the child dies by itself)
  worker.py     runs inside a user's worker process and holds their open collection: begin/end, decks, stats, progress, fields, known, extend, today, cards, replay (Anki errors turned into picklable ones by `run`)
  bridge.py     the `bridge` service: one ProcessPoolExecutor(max_workers=1) per user started with their TZ, idle close after `IDLE` s (360: longer than the apps' 5 minute sync, so the worker stays warm, ~100 MB each), endpoints, media files
tests/          conftest.py helpers: `hashed` (jpkit's hash rule), `key`, `sync` (a client sync like the apps), `add`, fixture `server` (real sync server)
```

## Commands

- `make test`: pytest, `--cov-fail-under=100` with branch coverage (the user's gate)
- `make lint`: ruff format check, ruff, basedpyright on `src tests` (exits non-zero on warnings too)
- `make build`: image `ghcr.io/s1lentssh/jpkit-sync:latest`
- CI (`.github/workflows/ci.yml`): lint, test, then `make build push` on `main`. The GHCR package is private

## Facts worth keeping

- The launcher is tested as a process; coverage follows it through `[tool.coverage.run] patch = ["subprocess"]`. Its tests stub the server by putting a fake `anki` package on the child's `PYTHONPATH` (no test-only settings)
- Timezone: Anki reads TZ once per process and in client mode replaces the stored `localOffset` with the machine's when the scheduler runs. So each user's worker is started with a POSIX TZ built from the offset read straight from the SQLite file (`bridge.stored`); a fresh copy starts in UTC, and once its first sync shows the stored offset a new worker takes over
- Anki errors break a process pool when pickled, so `worker.run` turns them into `Refused` (401) and `RuntimeError`
- `today` renders the next three days: Anki's queue (`get_queued_cards`, its order and limits) plus learning cards due later today, reviews due the next two days and the next `2 * new per day` new cards by due. Settings go per deck (`preset`): a deck's own `desiredRetention` (percent, Anki 25.02+), `newLimit` and `reviewLimit` win over its preset's. `today` is incremental: `stamp_of` fingerprints the deck tree by update sequence numbers (they rise with every sync and stay -1 until synced, so another device's older change synced late counts, unlike modification times) and counts; an equal stamp returns None, else only cards changed after the page's `usn` are rendered, and `mods` lists every id's card `mod` so the page also fetches kept cards whose `mod` differs (a page once kept 12 cards stale for good though their changes had higher usns than its copy; cause not found, may be latent here or in the page). Selecting the deck (`set_current`) changes the collection's own `mod`, so that cannot serve as the stamp. `replay` syncs, answers each card through `get_scheduling_states` + `build_answer` with `answered_at_millis` and `milliseconds_taken`, skips cards whose reps differ from the sent ones, and syncs again. The states are Anki's own at replay time, so an answer replayed on a later day gets that day's schedule
- `front`/`back`: field names from the card template's `{{...}}` references, for jpkit's own card design
- With both sides empty Anki lists one `Default` deck with zero counts, as the apps do
- The launcher stops the server with SIGTERM: SIGINT is as fast but the server's Python wrapper prints a KeyboardInterrupt traceback
- Starting the server (at launch and on `PUT /users`) waits until it accepts connections on `SYNC_PORT`, so a sync right after the PUT works (it failed with connection refused before)
- Launcher exits: uvicorn itself exits 3 on a failed start (port taken), a stop signal is re-raised after shutdown (SIGTERM gives -15), so `run()` returns only when the child died (exit 1 with its code in the message)
- `stats` follows Anki's today stats: from `col.sched.day_cutoff - 86400` (revlog ids in ms), manual (4) and rescheduled (5) rows left out of `cards`, `seconds` and `again`, mature means `lastIvl >= 21`
- `progress` follows Anki's Card Counts graph: per deck of the due tree, its cards and its subdecks' (cards in filtered decks by `odid`, their home deck), suspended first, buried by their type, young below a 21 day interval, mature from 21
- `fields` lists the field names of the note types a deck tree's cards use; `known` gives a field's raw value on each of its review cards (`type = 2`, suspended left out, home deck by `odid`) with `mature` from a 21 day interval, notes whose type lacks the field skipped. jpkit uses them to mark the kanji a user knows
- Anki's sync sends nothing when the collection's `mod` equals the last sync's (`ls`), both in milliseconds; a change made in the same millisecond as the sync before it kept `mod` there, so replayed answers (and `extend`) stayed unsent until some other change (half of `test_replay` runs failed on it). `changed()` moves `mod` past `ls` after both
- A full sync is always a download (`sync`), so changes still unsent in the bridge's copy are lost then; with `changed()` that window is one request
- `today` prints each refresh to stderr (deck, the page's usn, the returned top usn, window size, changed ids on incremental refreshes), for the stale cards jpkit once kept
- Wrong sync key: `SyncError` with `kind == AUTH` (bridge answers 401); server down: `NetworkError` (500)

## Open items

- `test_port_taken` binds the wildcard address like the launcher: on macOS a wildcard bind succeeds beside 127.0.0.1, so the test failed there (Linux CI passed)
- `tests/test_launcher.py::test_real_server` failed once with "Nothing listens on port" and passed on reruns: a timing flake to watch
- `test_stats` expects 0 seconds of study time, so a very slow machine could fail it

## Conventions

- Flat modules, no hexagonal layout (user's choice)
- Never commit or push unless asked, then without attribution; each commit includes its CLAUDE.md update, so a push leaves the tree clean and current
- Typed signatures, named arguments, early returns, one-word names, failures propagate, comments only for the why (capital first letter, no trailing period), no long dashes
- Never change lint or type config unasked; ignores are rule-specific with a reason
