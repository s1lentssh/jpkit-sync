# jpkit-sync

Self-hosted Anki sync server and a bridge that reads synced decks for jpkit.dev. Public, AGPL-3.0-or-later because it imports the `anki` library; jpkit (private) talks to it only over HTTP. README.md has the API and settings.

## Layout

```
src/jpkit_sync/
  users.py      User / Users pydantic types (the validation), load and save of the cached list (`name:hash` lines, atomic write)
  launcher.py   the `sync` service: FastAPI + its own uvicorn loop owning the sync server child (SIGINT to stop; exits non-zero when the child dies by itself)
  worker.py     runs inside a user's worker process and holds their open collection: begin/end, decks, stats, progress, fields, known, study, answer, undo, today, replay (Anki errors turned into picklable ones by `run`)
  bridge.py     the `bridge` service: one ProcessPoolExecutor(max_workers=1) per user started with their TZ, idle close after `IDLE` s, endpoints, media files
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
- Answers sync one step later: each answer first syncs (sending the previous one), then records itself unsent, because Anki clears undo on every sync. So at most one answer is unsent and Undo reaches exactly that one. A full download forced meanwhile makes the answer 409. After that sync the studied deck is set again (an app may have changed the current deck). The sync empties Anki's queue, and a rebuild orders cards differently from the queue a card was handed out from when new and review cards mix (default deck options), so the answer is checked against the card itself (`schedule`: reps, lapses, type, queue, due, ivl, left unchanged, else 409, e.g. reviewed in an app meanwhile) and taken from the empty queue; Anki refuses a non-top card only when a queue is built. An undo after such an answer leaves Anki's rebuilt queue counts stale, so `undo` runs a zero custom study (an operation on today's limits rebuilds the queue; unbury does not) and hands out the restored card itself. A top-of-queue check used before refused every answer to a new card mixed between reviews, which looked like new counts never dropping
- Every handed-out card brings `next`, the card queued after it (rendered, without its own `next`; `Session.following`). The answer hands out that card, not the rebuilt queue's top, since the page shows it on the press; a learning card coming due meanwhile shows one card later. Not checked against other apps' reviews: the user does not care about parallel study
- The bridge remembers each user's studied deck (`bridge.studied`, in the main process) and has a fresh worker study it first, so an answer given after more than `IDLE` seconds on one card (its worker closed meanwhile) still lands instead of 409
- `today` renders the next three days: Anki's queue (`get_queued_cards`, its order and limits) plus learning cards due later today, reviews due the next two days and the next `2 * new per day` new cards by due. Settings go per deck (`preset`): a deck's own `desiredRetention` (percent, Anki 25.02+), `newLimit` and `reviewLimit` win over its preset's. `today` is incremental: `stamp_of` fingerprints the deck tree by update sequence numbers (they rise with every sync and stay -1 until synced, so another device's older change synced late counts, unlike modification times) and counts; an equal stamp returns None, else only cards changed after the page's `usn` are rendered. Selecting the deck (`set_current`) changes the collection's own `mod`, so that cannot serve as the stamp. `replay` syncs, answers each card through `get_scheduling_states` + `build_answer` with `answered_at_millis` and `milliseconds_taken`, skips cards whose reps differ from the sent ones, and syncs again. The states are Anki's own at replay time, so an answer replayed on a later day gets that day's schedule
- Losing unsent answers when an app forces a full sync is Anki's own rule for every device; the user accepted it with the window kept to one answer
- `front`/`back`: field names from the card template's `{{...}}` references, for jpkit's own card design
- With both sides empty Anki lists one `Default` deck with zero counts, as the apps do
- The launcher stops the server with SIGTERM: SIGINT is as fast but the server's Python wrapper prints a KeyboardInterrupt traceback
- Starting the server (at launch and on `PUT /users`) waits until it accepts connections on `SYNC_PORT`, so a sync right after the PUT works (it failed with connection refused before)
- Launcher exits: uvicorn itself exits 3 on a failed start (port taken), a stop signal is re-raised after shutdown (SIGTERM gives -15), so `run()` returns only when the child died (exit 1 with its code in the message)
- `stats` follows Anki's today stats: from `col.sched.day_cutoff - 86400` (revlog ids in ms), manual (4) and rescheduled (5) rows left out of `cards`, `seconds` and `again`, mature means `lastIvl >= 21`
- `progress` follows Anki's Card Counts graph: per deck of the due tree, its cards and its subdecks' (cards in filtered decks by `odid`, their home deck), suspended first, buried by their type, young below a 21 day interval, mature from 21
- `fields` lists the field names of the note types a deck tree's cards use; `known` gives a field's raw value on each of its review cards (`type = 2`, suspended left out, home deck by `odid`) with `mature` from a 21 day interval, notes whose type lacks the field skipped. jpkit uses them to mark the kanji a user knows
- Wrong sync key: `SyncError` with `kind == AUTH` (bridge answers 401); server down: `NetworkError` (500)

## Open items

- `tests/test_launcher.py::test_real_server` failed once with "Nothing listens on port" and passed on reruns: a timing flake to watch
- `test_stats` expects 0 seconds of study time, so a very slow machine could fail it

## Conventions

- Flat modules, no hexagonal layout (user's choice)
- Never commit or push unless asked, then without attribution; each commit includes its CLAUDE.md update, so a push leaves the tree clean and current
- Typed signatures, named arguments, early returns, one-word names, failures propagate, comments only for the why (capital first letter, no trailing period), no long dashes
- Never change lint or type config unasked; ignores are rule-specific with a reason
