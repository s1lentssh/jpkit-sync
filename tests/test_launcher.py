import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

import httpx2
import pytest
from anki.collection import Collection
from anki.sync import SyncAuth
from conftest import add, hashed, key, port, sync, wait
from pydantic import BaseModel

from jpkit_sync.users import User, load, save

# Stands in for `python -m anki.syncserver`: records its env, listens on SYNC_PORT
# like the real server, exits 0 on SIGTERM, or at once with STUB_EXIT
STUB = """
import json, os, signal, socket, sys
from pathlib import Path

if "STUB_EXIT" in os.environ:
    sys.exit(int(os.environ["STUB_EXIT"]))

folder = Path(__file__).parents[1]
pid = os.getpid()


def interrupt(*_):
    (folder / f"{pid}.int").touch()
    sys.exit(0)


signal.signal(signal.SIGTERM, interrupt)
env = {k: v for k, v in os.environ.items() if k.startswith(("SYNC_", "PASSWORDS"))}
temp = folder / f"{pid}.tmp"
temp.write_text(json.dumps({"pid": pid, "env": env}))
temp.replace(folder / f"{pid}.json")
server = socket.create_server(("127.0.0.1", int(os.environ["SYNC_PORT"])))
while True:
    signal.pause()
"""

ann = User(name="ann", hash=hashed("ann"))
bob = User(name="bob", hash=hashed("bob"))


class Child(BaseModel):
    pid: int
    env: dict[str, str]


@dataclass
class Launcher:
    process: subprocess.Popen[bytes]
    url: str
    data: Path
    stub: Path
    log: Path

    def children(self) -> list[Child]:
        paths = sorted(
            self.stub.glob("*.json"), key=lambda path: path.stat().st_mtime_ns
        )
        return [Child.model_validate_json(path.read_text()) for path in paths]

    def interrupted(self, child: Child) -> bool:
        return (self.stub / f"{child.pid}.int").exists()

    def put(self, body: object) -> int:
        return httpx2.put(f"{self.url}/users", json=body).status_code


class Launch(Protocol):
    def __call__(self, *, users: list[User], env: dict[str, str]) -> Launcher: ...


def until(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not check():
        if time.monotonic() > deadline:
            raise TimeoutError("Condition not met in 10 s")
        time.sleep(0.02)


def listening(*, port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0


def dump(users: list[User]) -> list[dict[str, str]]:
    return [user.model_dump() for user in users]


def numbered(child: Child) -> dict[str, str]:
    return {k: v for k, v in child.env.items() if k.startswith("SYNC_USER")}


@pytest.fixture
def launch(tmp_path: Path) -> Iterator[Launch]:
    processes: list[subprocess.Popen[bytes]] = []
    stub = tmp_path / "stub"
    (stub / "anki").mkdir(parents=True)
    _ = (stub / "anki" / "__init__.py").write_text("")
    _ = (stub / "anki" / "syncserver.py").write_text(STUB)

    def start(*, users: list[User], env: dict[str, str]) -> Launcher:
        data = tmp_path / "data"
        data.mkdir()
        if users:
            save(path=data / "users", users=users)
        number = int(env.get("PORT") or port())
        # Two free ports in a row can be the same one, which the stub would then take
        sync = port()
        while sync == number:
            sync = port()
        log = tmp_path / "log"
        with log.open("wb") as file:
            process = subprocess.Popen(
                [sys.executable, "-m", "jpkit_sync.launcher"],
                env=os.environ
                | {
                    "DATA_PATH": str(data),
                    "PORT": str(number),
                    "PYTHONPATH": str(stub),
                    "SYNC_PORT": str(sync),
                }
                | env,
                stdout=file,
                stderr=file,
            )
        processes.append(process)
        # A launcher whose child fails exits without ever serving
        until(check=lambda: process.poll() is not None or listening(port=number))
        return Launcher(
            process=process,
            url=f"http://127.0.0.1:{number}",
            data=data,
            stub=stub,
            log=log,
        )

    yield start
    for process in processes:
        # SIGINT, not SIGTERM: Python then exits through atexit and coverage saves
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
        _ = process.wait(timeout=10)


def test_waits_for_users(launch: Launch) -> None:
    launcher = launch(users=[], env={})
    assert httpx2.get(f"{launcher.url}/health").status_code == 200
    assert launcher.put(body=dump(users=[ann])) == 204
    until(check=lambda: len(launcher.children()) == 1)
    [child] = launcher.children()
    assert not launcher.interrupted(child=child)
    assert numbered(child=child) == {"SYNC_USER1": f"ann:{ann.hash}"}
    assert child.env["PASSWORDS_HASHED"] == "1"
    assert child.env["SYNC_BASE"] == str(launcher.data / "sync")


def test_starts_cached(launch: Launch) -> None:
    launcher = launch(users=[ann, bob], env={})
    until(check=lambda: len(launcher.children()) == 1)
    # The hashes carry `$` and `,`, which must reach the child as they are
    assert numbered(child=launcher.children()[0]) == {
        "SYNC_USER1": f"ann:{ann.hash}",
        "SYNC_USER2": f"bob:{bob.hash}",
    }


def test_restarts_on_change(launch: Launch) -> None:
    launcher = launch(users=[ann], env={})
    until(check=lambda: len(launcher.children()) == 1)
    assert launcher.put(body=dump(users=[ann, bob])) == 204
    until(check=lambda: len(launcher.children()) == 2)
    old, new = launcher.children()
    assert launcher.interrupted(child=old)
    assert numbered(child=new) == {
        "SYNC_USER1": f"ann:{ann.hash}",
        "SYNC_USER2": f"bob:{bob.hash}",
    }
    assert load(path=launcher.data / "users") == [ann, bob]
    # A restart would have interrupted `new` before the response
    assert launcher.put(body=dump(users=[ann, bob])) == 204
    assert not launcher.interrupted(child=new)


@pytest.mark.parametrize(
    "body",
    [
        [],
        [{"name": "a:b", "hash": ann.hash}],
        [{"name": "ann", "hash": "secret"}],
    ],
)
def test_rejects(launch: Launch, body: list[dict[str, str]]) -> None:
    launcher = launch(users=[ann], env={})
    until(check=lambda: len(launcher.children()) == 1)
    assert launcher.put(body=body) == 422
    [child] = launcher.children()
    assert not launcher.interrupted(child=child)
    assert load(path=launcher.data / "users") == [ann]


def test_exits_when_child_dies(launch: Launch) -> None:
    launcher = launch(users=[ann], env={})
    until(check=lambda: len(launcher.children()) == 1)
    os.kill(launcher.children()[0].pid, signal.SIGKILL)
    assert launcher.process.wait(timeout=10) == 1
    assert "Sync server exited with code -9" in launcher.log.read_text()


def test_exits_when_child_fails_to_start(launch: Launch) -> None:
    launcher = launch(users=[ann], env={"STUB_EXIT": "3"})
    assert launcher.process.wait(timeout=10) == 1
    assert "Sync server exited with code 3" in launcher.log.read_text()


def test_put_returns_once_serving(launch: Launch) -> None:
    launcher = launch(users=[], env={})
    assert launcher.put(body=dump(users=[ann])) == 204
    [child] = launcher.children()
    assert listening(port=int(child.env["SYNC_PORT"]))


def test_port_taken(launch: Launch) -> None:
    with socket.socket() as taken:
        # The launcher's own address: macOS lets a wildcard bind beside 127.0.0.1
        taken.bind(("0.0.0.0", 0))
        taken.listen()
        number = cast(tuple[str, int], taken.getsockname())[1]
        launcher = launch(users=[ann], env={"PORT": str(number)})
        # Uvicorn's own startup failure code
        assert launcher.process.wait(timeout=10) == 3
    assert "address already in use" in launcher.log.read_text()


def test_stops_child(launch: Launch) -> None:
    launcher = launch(users=[ann], env={})
    until(check=lambda: len(launcher.children()) == 1)
    # Uvicorn shuts down, then re-raises the signal to die by it
    launcher.process.send_signal(signal.SIGTERM)
    assert launcher.process.wait(timeout=10) == -signal.SIGTERM
    assert launcher.interrupted(child=launcher.children()[0])


def test_real_server(launch: Launch, tmp_path: Path) -> None:
    number = port()
    launcher = launch(
        users=[ann],
        env={"PYTHONPATH": "", "SYNC_HOST": "127.0.0.1", "SYNC_PORT": str(number)},
    )
    wait(port=number)
    assert launcher.put(body=dump(users=[ann, bob])) == 204
    wait(port=number)
    for user in (ann, bob):
        col = Collection(str(tmp_path / f"{user.name}.anki2"))
        add(col=col, deck="Deck", front=user.name)
        sync(
            col=col,
            auth=SyncAuth(hkey=key(user), endpoint=f"http://127.0.0.1:{number}/"),
        )
        col.close()
