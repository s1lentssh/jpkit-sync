import asyncio
import shutil
import socket
from pathlib import Path
from typing import cast

import pytest
from anki.collection import Collection
from anki.decks_pb2 import DeckTreeNode
from anki.errors import NetworkError, SyncError, SyncErrorKind
from anki.sync import SyncAuth
from conftest import Server, add, hashed, key, port, sync

from jpkit_sync.decks import Deck, decks, flatten
from jpkit_sync.users import User

# Anki shows an empty Default deck when no other deck exists
EMPTY = [Deck(id=1, name="Default", level=1, new=0, learning=0, review=0)]


def user(name: str) -> User:
    return User(name=name, hash=hashed("password"))


def listed(*, user: User, data: Path, endpoint: str) -> list[Deck]:
    return asyncio.run(
        decks(name=user.name, key=key(user), data=data, endpoint=endpoint)
    )


def upload(*, path: Path, user: User, url: str, deck: str, fronts: list[str]) -> None:
    col = Collection(str(path))
    for front in fronts:
        add(col=col, deck=deck, front=front)
    sync(col=col, auth=SyncAuth(hkey=key(user), endpoint=url))
    col.close()


def move(*, col: Collection, front: str, queue: int, due: int) -> None:
    """Makes a card a learning (queue 1) or review (queue 2) card due at `due`"""
    # The db is None only on a closed collection
    assert col.db
    for card in col.find_cards(f"front:{front}"):
        _ = col.db.execute(
            "update cards set type=?, queue=?, due=?, ivl=1 where id=?",
            queue,
            queue,
            due,
            card,
        )


def counts(found: list[Deck]) -> dict[str, tuple[int, int, int]]:
    return {deck.name: (deck.new, deck.learning, deck.review) for deck in found}


def test_flatten() -> None:
    tree = DeckTreeNode(
        children=[
            DeckTreeNode(
                deck_id=1,
                name="A",
                level=1,
                new_count=2,
                children=[
                    DeckTreeNode(deck_id=2, name="B", level=2, learn_count=3),
                ],
            ),
            DeckTreeNode(deck_id=3, name="C", level=1, review_count=4),
        ]
    )
    assert flatten(tree) == [
        Deck(id=1, name="A", level=1, new=2, learning=0, review=0),
        Deck(id=2, name="B", level=2, new=0, learning=3, review=0),
        Deck(id=3, name="C", level=1, new=0, learning=0, review=4),
    ]


def test_flatten_empty() -> None:
    assert flatten(DeckTreeNode()) == []


def test_key(tmp_path: Path, server: Server) -> None:
    ann = user("ann")
    url = server([ann])
    col = Collection(str(tmp_path / "client.anki2"))
    auth = col.sync_login(username="ann", password="password", endpoint=url)
    col.close()
    assert auth.hkey == key(ann)
    assert listed(user=ann, data=tmp_path / "bridge", endpoint=url) == EMPTY


def test_counts(tmp_path: Path, server: Server) -> None:
    ann = user("ann")
    url = server([ann])
    col = Collection(str(tmp_path / "client.anki2"))
    for front in ["new", "learning", "review"]:
        add(col=col, deck="A::B", front=front)
    # Due 0 is long past for both learning (seconds) and review (days) cards
    move(col=col, front="learning", queue=1, due=0)
    move(col=col, front="review", queue=2, due=0)
    sync(col=col, auth=SyncAuth(hkey=key(ann), endpoint=url))
    col.close()
    found = listed(user=ann, data=tmp_path / "bridge", endpoint=url)
    assert [(deck.name, deck.level) for deck in found] == [("A", 1), ("B", 2)]
    assert counts(found) == {"A": (1, 1, 1), "B": (1, 1, 1)}


def test_normal_sync(tmp_path: Path, server: Server) -> None:
    ann = user("ann")
    url = server([ann])
    path, data = tmp_path / "client.anki2", tmp_path / "bridge"
    upload(path=path, user=ann, url=url, deck="A", fronts=["a"])
    assert counts(listed(user=ann, data=data, endpoint=url)) == {"A": (1, 0, 0)}
    upload(path=path, user=ann, url=url, deck="A", fronts=["b"])
    assert counts(listed(user=ann, data=data, endpoint=url)) == {"A": (2, 0, 0)}


def test_lost_copy(tmp_path: Path, server: Server) -> None:
    ann = user("ann")
    url = server([ann])
    data = tmp_path / "bridge"
    upload(path=tmp_path / "client.anki2", user=ann, url=url, deck="A", fronts=["a"])
    first = listed(user=ann, data=data, endpoint=url)
    shutil.rmtree(data / "ann")
    assert listed(user=ann, data=data, endpoint=url) == first


def test_wiped_server(tmp_path: Path, server: Server) -> None:
    ann = user("ann")
    url = server([ann])
    data = tmp_path / "bridge"
    upload(path=tmp_path / "client.anki2", user=ann, url=url, deck="A", fronts=["a"])
    assert counts(listed(user=ann, data=data, endpoint=url)) == {"A": (1, 0, 0)}
    shutil.rmtree(tmp_path / "server")
    # A new server on the same folder, the old one keeps serving the deleted one
    fresh = server([ann])
    assert listed(user=ann, data=data, endpoint=fresh) == EMPTY


def test_concurrent(tmp_path: Path, server: Server) -> None:
    ann, bob = user("ann"), user("bob")
    url = server([ann, bob])
    data = tmp_path / "bridge"
    upload(path=tmp_path / "ann.anki2", user=ann, url=url, deck="A", fronts=["a"])
    upload(path=tmp_path / "bob.anki2", user=bob, url=url, deck="B", fronts=["b"])

    async def calls() -> list[list[Deck]]:
        return [
            *await asyncio.gather(
                decks(name="ann", key=key(ann), data=data, endpoint=url),
                decks(name="ann", key=key(ann), data=data, endpoint=url),
                decks(name="bob", key=key(bob), data=data, endpoint=url),
            )
        ]

    assert [counts(found) for found in asyncio.run(calls())] == [
        {"A": (1, 0, 0)},
        {"A": (1, 0, 0)},
        {"B": (1, 0, 0)},
    ]


def test_users_in_parallel(tmp_path: Path, server: Server) -> None:
    ann, bob = user("ann"), user("bob")
    url = server([bob])
    data = tmp_path / "bridge"
    upload(path=tmp_path / "bob.anki2", user=bob, url=url, deck="B", fronts=["b"])

    async def calls(silent: socket.socket) -> None:
        address = cast(tuple[str, int], silent.getsockname())
        stuck = asyncio.create_task(
            decks(
                name="ann",
                key=key(ann),
                data=data,
                endpoint=f"http://127.0.0.1:{address[1]}/",
            )
        )
        # Ann's sync is now mid-request on a server that never answers
        connection = (await asyncio.get_running_loop().sock_accept(silent))[0]
        found = await decks(name="bob", key=key(bob), data=data, endpoint=url)
        assert counts(found) == {"B": (1, 0, 0)}
        assert not stuck.done()
        connection.close()
        with pytest.raises(NetworkError):
            _: list[Deck] = await stuck

    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        silent.setblocking(False)
        asyncio.run(calls(silent=silent))


def test_wrong_key(tmp_path: Path, server: Server) -> None:
    ann = user("ann")
    url = server([ann])
    data = tmp_path / "bridge"
    with pytest.raises(SyncError) as error:
        _ = asyncio.run(decks(name="ann", key="wrong", data=data, endpoint=url))
    assert error.value.kind == SyncErrorKind.AUTH
    assert listed(user=ann, data=data, endpoint=url) == EMPTY


def test_server_down(tmp_path: Path, server: Server) -> None:
    ann = user("ann")
    data = tmp_path / "bridge"
    with pytest.raises(NetworkError):
        _ = listed(user=ann, data=data, endpoint=f"http://127.0.0.1:{port()}/")
    url = server([ann])
    upload(path=tmp_path / "client.anki2", user=ann, url=url, deck="A", fronts=["a"])
    assert counts(listed(user=ann, data=data, endpoint=url)) == {"A": (1, 0, 0)}


def test_timezone(tmp_path: Path, server: Server) -> None:
    east, west = user("east"), user("west")
    url = server([east, west])
    # Minutes west of UTC: UTC+12 and UTC-12 are a whole day apart
    for person, offset in [(east, -720), (west, 720)]:
        col = Collection(str(tmp_path / f"{person.name}.anki2"))
        _ = col.set_config("localOffset", offset)
        # Created days ago, so the day count of neither user clamps at 0
        col.crt -= 10 * 86400
        add(col=col, deck="A", front="a")
        col.close()
    copy = tmp_path / "copy.anki2"
    _ = shutil.copy(tmp_path / "east.anki2", copy)
    col = Collection(str(copy), server=True)
    today = col.sched.today
    col.close()
    for person in [east, west]:
        col = Collection(str(tmp_path / f"{person.name}.anki2"))
        move(col=col, front="a", queue=2, due=today)
        sync(col=col, auth=SyncAuth(hkey=key(person), endpoint=url))
        col.close()
    data = tmp_path / "bridge"
    assert counts(listed(user=east, data=data, endpoint=url)) == {"A": (0, 0, 1)}
    assert counts(listed(user=west, data=data, endpoint=url)) == {"A": (0, 0, 0)}
