# jpkit-sync

A self-hosted Anki sync server for a few friends, plus a bridge that reads their synced decks for [jpkit.dev](https://jpkit.dev). Built on [Anki](https://github.com/ankitects/anki) (AGPL-3.0-or-later), and licensed the same.

One image, two services:

- `sync`: runs the stock Anki sync server (`python -m anki.syncserver`, port 8080) as a child process and owns its user list (port 8001)
  - `PUT /users` with `[{"name": ..., "hash": ...}]`: saves the list to `$DATA_PATH/users` and restarts the server; an unchanged list does nothing
  - `GET /health`
  - if the server dies by itself the service exits non-zero and Docker restarts it
- `bridge`: one more sync client per user, keeping a rebuildable copy of each collection (port 8000)
  - `GET /users/{name}/decks` with the user's sync key in `X-Sync-Key`: `[{id, name, level, new, learning, review}]`, 401 for a wrong key
  - `GET /users/{name}/stats`: today's reviews from the revlog since the day cutoff, `{cards, seconds, again, learn, review, relearn, mature, mature_correct}` (mature: answers with a previous interval of 21 days or more)
  - `GET /users/{name}/progress`: every deck's cards by state, subdecks included, `[{id, name, level, new, learning, relearning, young, mature, suspended}]` (young: review interval under 21 days)
  - `GET /users/{name}/decks/{deck}/fields`: field names of the note types the deck's cards use, subdecks included
  - `GET /users/{name}/decks/{deck}/known?field=`: that field's value on every review card of the deck tree, `[{value, mature}]` (suspended left out, mature from a 21 day interval)
  - `GET /users/{name}/decks/{deck}/card`, `POST /users/{name}/cards/{card}/answer {rating}` (1 to 4, 409 when not the current card), `POST /users/{name}/undo`: the next card or null when done, `{id, question, answer, css, body_class, buttons, counts, audio, fields, front, back}`
  - `POST /users/{name}/decks/{deck}/extend {new}`: raise the deck's new card limit for today (Anki's custom study), then the next card
  - `POST /users/{name}/decks/{deck}/today {stamp, usn}`: the deck's cards for today and the next two days, for studying without the server, or null when nothing changed since the copy with that stamp: `{stamp, usn, day, cutoff, ahead, order, presets, ids, cards, branches}`, `ids` all cards of the window in order, `cards` only those changed after `usn` (all with a null stamp), each rendered with its scheduling state (`schedule`) and deck (`preset`); `order` today's card ids in Anki's queue order; `presets`, one per deck by deck id, hold steps, desired retention, maximum interval, FSRS parameters, leech threshold and daily limits (the deck's own retention and limits over its preset's), the studied deck's first; `branches` every deck of the tree with its subdecks
  - `POST /users/{name}/cards [ids]`: those cards rendered as in `today`, deleted ones left out
  - `POST /users/{name}/answers [{card, rating, reps, at, taken}]`: answers given elsewhere, replayed in order through Anki's scheduler at their times (`at`, `taken` in milliseconds), then synced; a card whose reps moved on (reviewed elsewhere) or that is gone is skipped: `{done, stale}`
  - `POST /users/{name}/finish`: sync and close; otherwise a user's collection closes after a minute idle
  - `GET /users/{name}/media/{file}`: a file from the user's media folder
  - `GET /health`

Neither service has a login: both must be reachable only from jpkit's backend. The Anki apps reach the sync server's `/sync/` and `/msync/` paths through a reverse proxy.

Users never reach this side as plain passwords:

- `hash` is `$pbkdf2-sha256$i=<rounds>,l=32$<salt>$<digest>` (standard base64 without `=`); the server runs with `PASSWORDS_HASHED=1`
- the sync key is `sha1("<name>:<hash>")` in hex, the same key the server hands an app at login
- names match `[a-z0-9_-]{3,32}`

## Settings

| Env | Default | Used by |
|---|---|---|
| `DATA_PATH` | `/data` | both: `users` and `sync/` for the server, a folder per user for the bridge |
| `PORT` | `8001` | sync |
| `SYNC_URL` | `http://sync:8080/` | bridge |
| `SYNC_HOST`, `SYNC_PORT`, `MAX_SYNC_PAYLOAD_MEGS` | Anki's | passed through to the sync server |

## Run

```yaml
services:
  sync:
    image: ghcr.io/s1lentssh/jpkit-sync:latest
    command: python -m jpkit_sync.launcher
    restart: unless-stopped
    volumes: [sync:/data]
  bridge:
    image: ghcr.io/s1lentssh/jpkit-sync:latest
    restart: unless-stopped
    volumes: [bridge:/data]
volumes:
  sync:
  bridge:
```

## Develop

- `make test`: pytest with 100% branch coverage required; most tests run the real sync server
- `make lint`: ruff and basedpyright
- `make build`: builds the image as `ghcr.io/s1lentssh/jpkit-sync:latest`; CI lints, tests and pushes it on `main`
