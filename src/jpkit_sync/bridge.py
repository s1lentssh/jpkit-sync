import os
from pathlib import Path as FilePath
from typing import Annotated

from anki.errors import SyncError, SyncErrorKind
from fastapi import FastAPI, Header, HTTPException, Path

from jpkit_sync.decks import Deck, decks
from jpkit_sync.users import NAME

app = FastAPI()


@app.get("/users/{name}/decks")
async def get(
    name: Annotated[str, Path(pattern=NAME)],
    key: Annotated[str, Header(alias="x-sync-key")],
) -> list[Deck]:
    try:
        return await decks(
            name=name,
            key=key,
            data=FilePath(os.environ.get("DATA_PATH", "/data")),
            endpoint=os.environ.get("SYNC_URL", "http://sync:8080/"),
        )
    except SyncError as error:
        if error.kind != SyncErrorKind.AUTH:
            raise
        raise HTTPException(status_code=401, detail="Wrong sync key") from error


@app.get("/health")
async def health() -> None:
    pass
