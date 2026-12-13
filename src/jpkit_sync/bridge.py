import asyncio
import os
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from pathlib import Path as FilePath
from time import monotonic
from typing import Annotated, cast

from fastapi import Body, FastAPI, Header, HTTPException, Path, Request
from fastapi.responses import FileResponse, JSONResponse

from jpkit_sync import worker
from jpkit_sync.users import NAME
from jpkit_sync.worker import (
    Answer,
    Card,
    Deck,
    Known,
    Progress,
    Refused,
    Replayed,
    Stale,
    Stats,
    Stored,
    Today,
)

# Seconds without a request before a user's worker syncs, closes and exits
IDLE = 60


@dataclass
class Session:
    pool: ProcessPoolExecutor
    key: str
    used: float
    expiry: asyncio.Task[None] | None = None


sessions: dict[str, Session] = {}
# The deck each user studies, kept across workers: a fresh one hands out its top card
# again, so an answer after a long look at a card (its worker closed) still finds it
studied: dict[str, int] = {}
locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def data() -> FilePath:
    return FilePath(os.environ.get("DATA_PATH", "/data"))


def zone(offset: int | None) -> str:
    """A POSIX TZ for Anki's offset; both count west of UTC: UTC+9 is -540, `UTC-9`"""
    if offset is None:
        return "UTC"
    sign = "-" if offset < 0 else "+"
    return f"UTC{sign}{abs(offset) // 60}:{abs(offset) % 60:02d}"


def stored(path: FilePath) -> int | None:
    """The offset the apps stored, read without Anki, which would replace it"""
    if not path.exists():
        return None
    with closing(sqlite3.connect(path)) as db:
        query = "SELECT val FROM config WHERE key = 'localOffset'"
        row = cast(tuple[bytes] | None, db.execute(query).fetchone())
    return None if row is None else int(row[0])


async def submit[T](
    pool: ProcessPoolExecutor, call: Callable[..., T], **kwargs: object
) -> T:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(pool, partial(worker.run, call, **kwargs))


async def begin(name: str, key: str) -> Session:
    folder = data() / name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "collection.anki2"
    offset = stored(path)
    pool = ProcessPoolExecutor(
        max_workers=1, initializer=worker.start, initargs=(zone(offset),)
    )
    try:
        found = await submit(
            pool,
            worker.begin,
            path=str(path),
            key=key,
            endpoint=os.environ.get("SYNC_URL", "http://sync:8080/"),
        )
    except BaseException:
        pool.shutdown()
        raise
    if found == offset:
        return Session(pool=pool, key=key, used=monotonic())
    # A fresh copy, or one whose apps moved: its timezone is known only now, and
    # nothing has run the scheduler yet, so a worker started with it takes over
    try:
        await submit(pool, worker.end, upload=False)
    finally:
        pool.shutdown()
    return await begin(name=name, key=key)


async def expire(name: str, session: Session) -> None:
    while True:
        await asyncio.sleep(session.used + IDLE - monotonic())
        async with locks[name]:
            if monotonic() - session.used < IDLE:
                continue
            del sessions[name]
            try:
                await submit(session.pool, worker.end, upload=True)
            finally:
                session.pool.shutdown()
            return


async def call[T](name: str, key: str, call: Callable[..., T], **kwargs: object) -> T:
    async with locks[name]:
        session = sessions.get(name)
        if session is None:
            session = sessions[name] = await begin(name=name, key=key)
            session.expiry = asyncio.create_task(expire(name=name, session=session))
            if name in studied:
                _ = await submit(session.pool, worker.study, deck=studied[name])
        if session.key != key:
            raise Refused()
        session.used = monotonic()
        try:
            return await submit(session.pool, call, **kwargs)
        except BrokenProcessPool:
            # The next request starts a fresh worker
            del sessions[name]
            assert session.expiry is not None
            _ = session.expiry.cancel()
            raise


app = FastAPI()

Name = Annotated[str, Path(pattern=NAME)]
Key = Annotated[str, Header(alias="x-sync-key")]


@app.exception_handler(Refused)
async def refused(_request: Request, _error: Exception) -> JSONResponse:
    return JSONResponse(status_code=401, content={"detail": "Wrong sync key"})


@app.exception_handler(Stale)
async def stale(_request: Request, _error: Exception) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": "Not the current card"})


@app.get("/users/{name}/decks")
async def decks(name: Name, key: Key) -> list[Deck]:
    return await call(name=name, key=key, call=worker.decks)


@app.get("/users/{name}/stats")
async def stats(name: Name, key: Key) -> Stats:
    return await call(name=name, key=key, call=worker.stats)


@app.get("/users/{name}/progress")
async def progress(name: Name, key: Key) -> list[Progress]:
    return await call(name=name, key=key, call=worker.progress)


@app.get("/users/{name}/decks/{deck}/fields")
async def fields(name: Name, deck: int, key: Key) -> list[str]:
    return await call(name=name, key=key, call=worker.fields, deck=deck)


@app.get("/users/{name}/decks/{deck}/known")
async def known(name: Name, deck: int, field: str, key: Key) -> list[Known]:
    return await call(name=name, key=key, call=worker.known, deck=deck, field=field)


@app.get("/users/{name}/decks/{deck}/card")
async def study(name: Name, deck: int, key: Key) -> Card | None:
    studied[name] = deck
    return await call(name=name, key=key, call=worker.study, deck=deck)


@app.post("/users/{name}/decks/{deck}/extend")
async def extend(
    name: Name,
    deck: int,
    new: Annotated[int, Body(embed=True, ge=1, le=999)],
    key: Key,
) -> Card | None:
    studied[name] = deck
    return await call(name=name, key=key, call=worker.extend, deck=deck, new=new)


@app.post("/users/{name}/cards/{card}/answer")
async def answer(
    name: Name,
    card: int,
    rating: Annotated[int, Body(embed=True, ge=1, le=4)],
    key: Key,
) -> Card | None:
    return await call(name=name, key=key, call=worker.answer, card=card, rating=rating)


@app.post("/users/{name}/decks/{deck}/today")
async def today(
    name: Name,
    deck: int,
    stamp: Annotated[str | None, Body()],
    usn: Annotated[int, Body()],
    key: Key,
) -> Today | None:
    return await call(
        name=name, key=key, call=worker.today, deck=deck, stamp=stamp, usn=usn
    )


@app.post("/users/{name}/cards")
async def cards(name: Name, ids: list[int], key: Key) -> list[Stored]:
    return await call(name=name, key=key, call=worker.cards, ids=ids)


@app.post("/users/{name}/answers")
async def answers(name: Name, given: list[Answer], key: Key) -> Replayed:
    return await call(name=name, key=key, call=worker.replay, answers=given)


@app.post("/users/{name}/undo")
async def undo(name: Name, key: Key) -> Card | None:
    return await call(name=name, key=key, call=worker.undo)


@app.post("/users/{name}/finish", status_code=204)
async def finish(name: Name) -> None:
    async with locks[name]:
        session = sessions.pop(name, None)
        if session is None:
            return
        assert session.expiry is not None
        _ = session.expiry.cancel()
        try:
            await submit(session.pool, worker.end, upload=True)
        finally:
            session.pool.shutdown()


@app.get("/users/{name}/media/{file}")
async def media(name: Name, file: str) -> FileResponse:
    path = data() / name / "collection.media" / file
    # A bare file name only, nothing that climbs out of the media folder
    if FilePath(file).name != file or file.startswith(".") or not path.is_file():
        raise HTTPException(status_code=404, detail="No such file")
    return FileResponse(path)


@app.get("/health")
async def health() -> None:
    pass
