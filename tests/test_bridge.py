from pathlib import Path

import pytest
from anki.collection import Collection
from anki.errors import NetworkError, SyncError
from anki.sync import SyncAuth
from conftest import Server, add, hashed, key, port, sync
from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from jpkit_sync.bridge import app
from jpkit_sync.decks import Deck
from jpkit_sync.users import User

client = TestClient(app)


@pytest.fixture
def ann(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> User:
    monkeypatch.setenv("DATA_PATH", str(tmp_path / "bridge"))
    return User(name="ann", hash=hashed("password"))


def test_decks(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, ann: User
) -> None:
    url = server([ann])
    monkeypatch.setenv("SYNC_URL", url)
    col = Collection(str(tmp_path / "client.anki2"))
    add(col=col, deck="A::B", front="a")
    sync(col=col, auth=SyncAuth(hkey=key(ann), endpoint=url))
    col.close()
    response = client.get("/users/ann/decks", headers={"X-Sync-Key": key(ann)})
    assert response.status_code == 200
    found = TypeAdapter(list[Deck]).validate_json(response.text)
    assert [(d.name, d.level, d.new) for d in found] == [("A", 1, 1), ("B", 2, 1)]


def test_missing_key() -> None:
    assert client.get("/users/ann/decks").status_code == 422


def test_wrong_key(server: Server, monkeypatch: pytest.MonkeyPatch, ann: User) -> None:
    monkeypatch.setenv("SYNC_URL", server([ann]))
    response = client.get("/users/ann/decks", headers={"X-Sync-Key": "wrong"})
    assert response.status_code == 401


@pytest.mark.parametrize("name", ["A!", "an", "a" * 33])
def test_bad_name(name: str) -> None:
    response = client.get(f"/users/{name}/decks", headers={"X-Sync-Key": "k"})
    assert response.status_code == 422


def test_server_error(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, ann: User
) -> None:
    # A corrupt collection on the server answers 500, a sync error other than auth
    folder = tmp_path / "server" / "ann"
    folder.mkdir(parents=True)
    _ = (folder / "collection.anki2").write_text("garbage")
    monkeypatch.setenv("SYNC_URL", server([ann]))
    with pytest.raises(SyncError):
        _ = client.get("/users/ann/decks", headers={"X-Sync-Key": key(ann)})


def test_server_down(monkeypatch: pytest.MonkeyPatch, ann: User) -> None:
    monkeypatch.setenv("SYNC_URL", f"http://127.0.0.1:{port()}/")
    with pytest.raises(NetworkError):
        _ = client.get("/users/ann/decks", headers={"X-Sync-Key": key(ann)})


def test_health() -> None:
    assert client.get("/health").status_code == 200
