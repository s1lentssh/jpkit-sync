import asyncio
from collections import defaultdict
from pathlib import Path

from anki.collection import Collection
from anki.decks_pb2 import DeckTreeNode
from anki.sync import SyncAuth
from pydantic import BaseModel


class Deck(BaseModel):
    id: int
    name: str
    level: int
    new: int
    learning: int
    review: int


locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def flatten(node: DeckTreeNode) -> list[Deck]:
    return [
        deck
        for child in node.children
        for deck in [
            Deck(
                id=child.deck_id,
                name=child.name,
                level=child.level,
                new=child.new_count,
                learning=child.learn_count,
                review=child.review_count,
            ),
            *flatten(child),
        ]
    ]


def read(*, path: Path, auth: SyncAuth) -> list[Deck]:
    # Server mode takes the day from the timezone the apps stored, not the container's
    col = Collection(str(path), server=True)
    try:
        out = col.sync_collection(auth=auth, sync_media=False)
        # The server wins: any full sync is a download, even an upload to a wiped server
        if out.required not in (out.NO_CHANGES, out.NORMAL_SYNC):
            col.close_for_full_sync()
            col.full_upload_or_download(auth=auth, server_usn=None, upload=False)
            col.reopen(after_full_sync=True)
        return flatten(col.sched.deck_due_tree())
    finally:
        col.close()


async def decks(*, name: str, key: str, data: Path, endpoint: str) -> list[Deck]:
    """Syncs the bridge's copy of a collection and lists its decks with due counts"""
    async with locks[name]:
        folder = data / name
        folder.mkdir(parents=True, exist_ok=True)
        auth = SyncAuth(hkey=key, endpoint=endpoint)
        return await asyncio.to_thread(
            read, path=folder / "collection.anki2", auth=auth
        )
