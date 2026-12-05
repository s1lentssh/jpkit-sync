import os
from pathlib import Path
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field

# A name becomes a folder on the sync server and must not contain `:`
NAME = r"^[a-z0-9_-]{3,32}$"


class User(BaseModel):
    name: Annotated[str, Field(pattern=NAME)]
    hash: Annotated[
        str,
        Field(
            pattern=r"^\$pbkdf2-sha256\$i=\d+,l=\d+\$[A-Za-z0-9+/]+\$[A-Za-z0-9+/]+$"
        ),
    ]


def unique(users: list[User]) -> list[User]:
    if len({user.name for user in users}) < len(users):
        raise ValueError("duplicate names")
    return users


Users = Annotated[list[User], Field(min_length=1), AfterValidator(unique)]


def load(path: Path) -> list[User]:
    if not path.exists():
        return []
    lines = path.read_text().splitlines()
    return [
        User(name=name, hash=hash)
        for name, hash in (line.split(":", 1) for line in lines)
    ]


def save(path: Path, users: list[User]) -> None:
    # Write then rename, so a crash never leaves a half-written list
    temp = path.with_suffix(".tmp")
    _ = temp.write_text("".join(f"{user.name}:{user.hash}\n" for user in users))
    os.replace(temp, path)
