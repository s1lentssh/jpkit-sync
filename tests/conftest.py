import base64
import hashlib
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import pytest
from anki.collection import Collection
from anki.sync import SyncAuth
from fastapi.testclient import TestClient

from jpkit_sync import bridge
from jpkit_sync.users import User


def hashed(password: str) -> str:
    """The PHC string jpkit's backend stores and the sync server checks"""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600000, 32)

    def b64(data: bytes) -> str:
        return base64.b64encode(data).decode().rstrip("=")

    return f"$pbkdf2-sha256$i=600000,l=32${b64(salt)}${b64(digest)}"


def key(user: User) -> str:
    return hashlib.sha1(f"{user.name}:{user.hash}".encode()).hexdigest()


def user(name: str) -> User:
    return User(name=name, hash=hashed("password"))


def headers(user: User) -> dict[str, str]:
    return {"X-Sync-Key": key(user)}


def port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        # getsockname is untyped, an AF_INET socket gives (host, port)
        return cast(tuple[str, int], sock.getsockname())[1]


def wait(*, port: int) -> None:
    for _ in range(100):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    raise TimeoutError(f"Nothing listens on {port}")


def sync(*, col: Collection, auth: SyncAuth) -> None:
    """A client sync as the apps do it: a full sync uploads when the server is empty"""
    out = col.sync_collection(auth=auth, sync_media=False)
    if out.required in (out.NO_CHANGES, out.NORMAL_SYNC):
        return
    col.close_for_full_sync()
    col.full_upload_or_download(
        auth=auth,
        server_usn=out.server_media_usn,
        upload=out.required == out.FULL_UPLOAD,
    )
    col.reopen(after_full_sync=True)


def overwrite(*, col: Collection, auth: SyncAuth) -> None:
    """A full upload, as an app forces after a schema change"""
    col.mod_schema(check=False)
    col.close_for_full_sync()
    col.full_upload_or_download(auth=auth, server_usn=None, upload=True)
    col.reopen(after_full_sync=True)


def add(*, col: Collection, deck: str, front: str) -> None:
    note = col.new_note(col.models.by_name("Basic"))  # pyright: ignore[reportArgumentType]
    note["Front"] = front
    _ = col.add_note(note=note, deck_id=col.decks.id(deck))  # pyright: ignore[reportArgumentType]


def upload(*, path: Path, user: User, url: str, deck: str, fronts: list[str]) -> None:
    col = Collection(str(path))
    for front in fronts:
        add(col=col, deck=deck, front=front)
    sync(col=col, auth=SyncAuth(hkey=key(user), endpoint=url))
    col.close()


def closed(name: str) -> None:
    """Waits until the user's worker synced and closed, as it does when idle; tests
    that call this set `bridge.IDLE` low first"""
    for _ in range(200):
        if name not in bridge.sessions:
            return
        time.sleep(0.05)
    raise TimeoutError(f"{name}'s worker never closed")


Server = Callable[[list[User]], str]


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    """Starts the real sync server with the given users and returns its address"""
    processes: list[subprocess.Popen[bytes]] = []

    def start(users: list[User]) -> str:
        number = port()
        env = (
            os.environ
            | {
                f"SYNC_USER{i}": f"{u.name}:{u.hash}"
                for i, u in enumerate(users, start=1)
            }
            | {
                "PASSWORDS_HASHED": "1",
                "SYNC_BASE": str(tmp_path / "server"),
                "SYNC_HOST": "127.0.0.1",
                "SYNC_PORT": str(number),
            }
        )
        processes.append(
            subprocess.Popen([sys.executable, "-m", "anki.syncserver"], env=env)
        )
        wait(port=number)
        return f"http://127.0.0.1:{number}/"

    yield start
    for process in processes:
        process.kill()
        _ = process.wait()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The bridge on one event loop, so sessions and their expiry outlive requests"""
    monkeypatch.setenv("DATA_PATH", str(tmp_path / "bridge"))
    with TestClient(bridge.app) as client:
        yield client
    # No worker process outlives its test
    for session in bridge.sessions.values():
        if session.expiry is not None:
            _ = session.expiry.cancel()
        session.pool.shutdown()
    bridge.sessions.clear()
    bridge.locks.clear()
