from pathlib import Path

import pytest
from conftest import hashed
from pydantic import TypeAdapter, ValidationError

from jpkit_sync.users import User, Users, load, save

adapter = TypeAdapter(Users)
digest = hashed("password")


def test_valid() -> None:
    users = adapter.validate_python(
        [{"name": "ann", "hash": digest}, {"name": "bob_2-x", "hash": digest}]
    )
    assert [user.name for user in users] == ["ann", "bob_2-x"]


@pytest.mark.parametrize(
    "body",
    [
        [],
        [{"name": "an", "hash": digest}],
        [{"name": "a" * 33, "hash": digest}],
        [{"name": "Ann", "hash": digest}],
        [{"name": "ann:x", "hash": digest}],
        [{"name": "ann", "hash": digest}, {"name": "ann", "hash": digest}],
        [{"name": "ann", "hash": "secret"}],
        [{"name": "ann", "hash": digest.replace("sha256", "sha1")}],
    ],
)
def test_invalid(body: list[dict[str, str]]) -> None:
    with pytest.raises(ValidationError):
        _ = adapter.validate_python(body)


def test_round_trip(tmp_path: Path) -> None:
    users = [User(name="ann", hash=digest), User(name="bob", hash=hashed("other"))]
    save(path=tmp_path / "users", users=users)
    assert load(path=tmp_path / "users") == users


def test_missing(tmp_path: Path) -> None:
    assert load(path=tmp_path / "users") == []


def test_replaces(tmp_path: Path) -> None:
    path = tmp_path / "users"
    save(path=path, users=[User(name="ann", hash=digest)])
    save(path=path, users=[User(name="bob", hash=digest)])
    assert load(path=path) == [User(name="bob", hash=digest)]
    assert [item.name for item in tmp_path.iterdir()] == ["users"]
