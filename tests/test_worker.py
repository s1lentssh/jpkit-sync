import shutil
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from anki.collection import Collection
from anki.decks_pb2 import DeckTreeNode
from anki.sync import SyncAuth
from conftest import (
    Server,
    add,
    closed,
    headers,
    key,
    overwrite,
    port,
    sync,
    upload,
    user,
)
from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from jpkit_sync import bridge
from jpkit_sync.users import User
from jpkit_sync.worker import Deck, flatten

# Anki shows an empty Default deck when no other deck exists
EMPTY = [Deck(id=1, name="Default", level=1, new=0, learning=0, review=0)]


def listed(*, client: TestClient, user: User) -> list[Deck]:
    response = client.get(f"/users/{user.name}/decks", headers=headers(user))
    assert response.status_code == 200
    return TypeAdapter(list[Deck]).validate_json(response.text)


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


def offset(name: str) -> int:
    """The UTC offset in seconds of the user's worker process"""
    return bridge.sessions[name].pool.submit(time.localtime).result().tm_gmtoff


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


def test_key(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    ann = user("ann")
    url = server([ann])
    monkeypatch.setenv("SYNC_URL", url)
    col = Collection(str(tmp_path / "client.anki2"))
    auth = col.sync_login(username="ann", password="password", endpoint=url)
    col.close()
    assert auth.hkey == key(ann)
    assert listed(client=client, user=ann) == EMPTY


def test_counts(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    ann = user("ann")
    url = server([ann])
    monkeypatch.setenv("SYNC_URL", url)
    col = Collection(str(tmp_path / "client.anki2"))
    for front in ["new", "learning", "review"]:
        add(col=col, deck="A::B", front=front)
    # Due 0 is long past for both learning (seconds) and review (days) cards
    move(col=col, front="learning", queue=1, due=0)
    move(col=col, front="review", queue=2, due=0)
    sync(col=col, auth=SyncAuth(hkey=key(ann), endpoint=url))
    col.close()
    found = listed(client=client, user=ann)
    assert [(deck.name, deck.level) for deck in found] == [("A", 1), ("B", 2)]
    assert counts(found) == {"A": (1, 1, 1), "B": (1, 1, 1)}


def test_normal_sync(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    ann = user("ann")
    url = server([ann])
    monkeypatch.setenv("SYNC_URL", url)
    path = tmp_path / "client.anki2"
    upload(path=path, user=ann, url=url, deck="A", fronts=["a"])
    assert counts(listed(client=client, user=ann)) == {"A": (1, 0, 0)}
    upload(path=path, user=ann, url=url, deck="A", fronts=["b"])
    assert counts(listed(client=client, user=ann)) == {"A": (2, 0, 0)}


def test_lost_copy(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.setattr(bridge, "IDLE", 1)
    ann = user("ann")
    url = server([ann])
    monkeypatch.setenv("SYNC_URL", url)
    upload(path=tmp_path / "client.anki2", user=ann, url=url, deck="A", fronts=["a"])
    first = listed(client=client, user=ann)
    closed("ann")
    shutil.rmtree(tmp_path / "bridge" / "ann")
    assert listed(client=client, user=ann) == first


def test_wiped_server(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.setattr(bridge, "IDLE", 1)
    ann = user("ann")
    url = server([ann])
    monkeypatch.setenv("SYNC_URL", url)
    upload(path=tmp_path / "client.anki2", user=ann, url=url, deck="A", fronts=["a"])
    assert counts(listed(client=client, user=ann)) == {"A": (1, 0, 0)}
    closed("ann")
    shutil.rmtree(tmp_path / "server")
    # A new server on the same folder, the old one keeps serving the deleted one
    monkeypatch.setenv("SYNC_URL", server([ann]))
    assert listed(client=client, user=ann) == EMPTY


def test_users_in_parallel(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    ann, bob = user("ann"), user("bob")
    url = server([bob])
    upload(path=tmp_path / "bob.anki2", user=bob, url=url, deck="B", fronts=["b"])
    with socket.socket() as silent, ThreadPoolExecutor() as threads:
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        silent.settimeout(10)
        monkeypatch.setenv("SYNC_URL", f"http://127.0.0.1:{silent.getsockname()[1]}/")
        stuck = threads.submit(listed, client=client, user=ann)
        # Ann's sync is now mid-request on a server that never answers
        connection = silent.accept()[0]
        monkeypatch.setenv("SYNC_URL", url)
        assert counts(listed(client=client, user=bob)) == {"B": (1, 0, 0)}
        assert not stuck.done()
        connection.close()
        with pytest.raises(RuntimeError):
            _ = stuck.result(timeout=10)


def test_wrong_key(
    server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    ann = user("ann")
    monkeypatch.setenv("SYNC_URL", server([ann]))
    response = client.get("/users/ann/decks", headers={"X-Sync-Key": "wrong"})
    assert response.status_code == 401
    assert listed(client=client, user=ann) == EMPTY


def test_server_down(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    ann = user("ann")
    monkeypatch.setenv("SYNC_URL", f"http://127.0.0.1:{port()}/")
    with pytest.raises(RuntimeError, match="NetworkError"):
        _ = listed(client=client, user=ann)
    url = server([ann])
    monkeypatch.setenv("SYNC_URL", url)
    upload(path=tmp_path / "client.anki2", user=ann, url=url, deck="A", fronts=["a"])
    assert counts(listed(client=client, user=ann)) == {"A": (1, 0, 0)}


def test_timezone(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    east, west = user("east"), user("west")
    url = server([east, west])
    monkeypatch.setenv("SYNC_URL", url)
    # Minutes west of UTC: UTC+12 and UTC-12 are a whole day apart
    for person, minutes in [(east, -720), (west, 720)]:
        col = Collection(str(tmp_path / f"{person.name}.anki2"))
        _ = col.set_config("localOffset", minutes)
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
    assert counts(listed(client=client, user=east)) == {"A": (0, 0, 1)}
    assert counts(listed(client=client, user=west)) == {"A": (0, 0, 0)}


def test_zone_restart(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.setattr(bridge, "IDLE", 1)
    ann = user("ann")
    url = server([ann])
    monkeypatch.setenv("SYNC_URL", url)
    auth = SyncAuth(hkey=key(ann), endpoint=url)
    path = tmp_path / "client.anki2"
    col = Collection(str(path))
    # Tokyo, as the apps store it: minutes west of UTC
    _ = col.set_config("localOffset", -540)
    add(col=col, deck="A", front="a")
    sync(col=col, auth=auth)
    col.close()
    _ = listed(client=client, user=ann)
    assert offset("ann") == 9 * 3600
    col = Collection(str(path))
    _ = col.set_config("localOffset", 300)
    # A normal sync would store this test machine's offset instead
    overwrite(col=col, auth=auth)
    col.close()
    closed("ann")
    _ = listed(client=client, user=ann)
    assert offset("ann") == -5 * 3600
