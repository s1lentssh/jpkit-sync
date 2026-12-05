import asyncio
import os
import signal
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import final

import uvicorn
from fastapi import FastAPI

from jpkit_sync.users import User, Users, load, save

COMMAND = (sys.executable, "-m", "anki.syncserver")


@final
class Sync:
    """The stock Anki sync server as a child process, restarted when its users change"""

    def __init__(self, *, data: Path) -> None:
        self.path = data / "users"
        self.base = data / "sync"
        self.users = load(self.path)
        self.process: asyncio.subprocess.Process | None = None
        self.watcher: asyncio.Task[None] | None = None
        self.lock = asyncio.Lock()
        self.died: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def start(self) -> None:
        if not self.users:
            return
        numbered = {
            f"SYNC_USER{number}": f"{user.name}:{user.hash}"
            for number, user in enumerate(self.users, start=1)
        }
        env = (
            os.environ
            | numbered
            | {"PASSWORDS_HASHED": "1", "SYNC_BASE": str(self.base)}
        )
        process = await asyncio.create_subprocess_exec(*COMMAND, env=env)
        self.process = process
        self.watcher = asyncio.create_task(self.watch(process=process))
        # Callers count on the new users syncing once this returns
        port = int(os.environ.get("SYNC_PORT", "8080"))
        while process.returncode is None:
            try:
                _, writer = await asyncio.open_connection(host="127.0.0.1", port=port)
            except OSError:
                await asyncio.sleep(0.05)
                continue
            writer.close()
            await writer.wait_closed()
            return

    async def watch(self, *, process: asyncio.subprocess.Process) -> None:
        code = await process.wait()
        # A child stopped on purpose is no longer `self.process`
        if process is self.process:
            self.process = None
            self.died.set_result(code)

    async def stop(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        # SIGINT would stop it as fast, but its Python wrapper prints a traceback
        process.send_signal(signal.SIGTERM)
        _ = await process.wait()

    async def replace(self, *, users: list[User]) -> None:
        async with self.lock:
            if users == self.users:
                return
            save(path=self.path, users=users)
            self.users = users
            await self.stop()
            await self.start()


def api(*, sync: Sync) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        await sync.start()
        yield
        await sync.stop()

    app = FastAPI(lifespan=lifespan)

    @app.put("/users", status_code=204)
    async def put(body: Users) -> None:
        await sync.replace(users=body)

    @app.get("/health")
    async def health() -> None:
        pass

    return app


async def run(*, data: Path, port: int) -> int:
    """Serves until the sync server dies, returning its exit code"""
    sync = Sync(data=data)
    server = uvicorn.Server(uvicorn.Config(api(sync=sync), host="0.0.0.0", port=port))

    async def watch() -> None:
        _ = await sync.died
        server.should_exit = True

    watcher = asyncio.create_task(watch())
    await server.serve()
    _ = watcher.cancel()
    return sync.died.result()


def main() -> None:
    data = Path(os.environ.get("DATA_PATH", "/data"))
    port = int(os.environ.get("PORT", "8001"))
    code = asyncio.run(run(data=data, port=port))
    # Uvicorn exits by itself when it fails to start and re-raises a stop signal
    # after shutdown, so serving ends here only when the child died
    sys.exit(f"Sync server exited with code {code}")


# Always run as `python -m`, never imported
if __name__ == "__main__":  # pragma: no branch
    main()
