import os
import signal
import time
from collections.abc import Callable
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from pathlib import Path

import httpx2 as httpx
import pytest
from anki.collection import Collection
from anki.consts import CARD_TYPE_REV, QUEUE_TYPE_REV

# Anki ships py.typed, yet its scheduler package reads as untyped to basedpyright
from anki.scheduler.v3 import Scheduler  # pyright: ignore[reportMissingTypeStubs]
from anki.scheduler_pb2 import CardAnswer
from anki.sync import SyncAuth
from conftest import Server, add, headers, key, overwrite, sync, user
from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from jpkit_sync import bridge
from jpkit_sync.users import User
from jpkit_sync.worker import (
    Card,
    Counts,
    Deck,
    Field,
    Known,
    Progress,
    Replayed,
    Stats,
    Stored,
    Today,
)


@dataclass
class App:
    """The user's other Anki client, syncing to the same server"""

    user: User
    path: Path
    auth: SyncAuth


@pytest.fixture
def ann(tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch) -> App:
    """Ann with cards a and b in deck A and c in its subdeck, studied in that order"""
    person = user("ann")
    url = server([person])
    monkeypatch.setenv("SYNC_URL", url)
    path = tmp_path / "client.anki2"
    auth = SyncAuth(hkey=key(person), endpoint=url)
    col = Collection(str(path))
    for deck, front in [("A", "a"), ("A", "b"), ("A::B", "c")]:
        add(col=col, deck=deck, front=front)
    sync(col=col, auth=auth)
    col.close()
    return App(user=person, path=path, auth=auth)


def until(check: Callable[[], bool]) -> None:
    for _ in range(200):
        if check():
            return
        time.sleep(0.05)
    raise TimeoutError("The condition never held")


def parsed(response: httpx.Response) -> Card | None:
    assert response.status_code == 200
    return TypeAdapter(Card | None).validate_json(response.text)


def current(response: httpx.Response) -> Card:
    card = parsed(response)
    assert card is not None
    return card


def deck(*, client: TestClient, app: App) -> int:
    response = client.get("/users/ann/decks", headers=headers(app.user))
    assert response.status_code == 200
    found = TypeAdapter(list[Deck]).validate_json(response.text)
    return next(deck.id for deck in found if deck.name == "A")


def study(*, client: TestClient, app: App) -> httpx.Response:
    number = deck(client=client, app=app)
    return client.get(f"/users/ann/decks/{number}/card", headers=headers(app.user))


def answer(
    *, client: TestClient, app: App, card: int, rating: int = 4
) -> httpx.Response:
    return client.post(
        f"/users/ann/cards/{card}/answer",
        json={"rating": rating},
        headers=headers(app.user),
    )


def undo(*, client: TestClient, app: App) -> Card:
    return current(client.post("/users/ann/undo", headers=headers(app.user)))


def front(card: Card) -> str:
    return next(field.value for field in card.fields if field.name == "Front")


def queue(*, app: App, front: str) -> int:
    """The card's queue in the app after it syncs: 0 new, 2 review"""
    col = Collection(str(app.path))
    sync(col=col, auth=app.auth)
    found = col.get_card(col.find_cards(f"front:{front}")[0]).queue
    col.close()
    return found


def review(
    *, app: App, front: str, rating: CardAnswer.Rating.ValueType = CardAnswer.EASY
) -> None:
    """Answers in the app, studying the card's own deck: Anki answers only the
    top of the queue"""
    col = Collection(str(app.path))
    sync(col=col, auth=app.auth)
    sched = col.sched
    assert isinstance(sched, Scheduler)
    card = col.get_card(col.find_cards(f"front:{front}")[0])
    _ = col.decks.set_current(card.did)
    queued = sched.get_queued_cards(fetch_limit=10).cards
    states = next(top.states for top in queued if top.card.id == card.id)
    card.start_timer()
    _ = sched.answer_card(sched.build_answer(card=card, states=states, rating=rating))
    sync(col=col, auth=app.auth)
    col.close()


def mature(*, app: App, front: str) -> None:
    """Makes the card a review due today with a 30 day interval, as if long studied"""
    col = Collection(str(app.path))
    card = col.get_card(col.find_cards(f"front:{front}")[0])
    card.type, card.queue, card.ivl, card.due = (
        CARD_TYPE_REV,
        QUEUE_TYPE_REV,
        30,
        col.sched.today,
    )
    _ = col.update_card(card)
    sync(col=col, auth=app.auth)
    col.close()


def stats(*, client: TestClient, user: User) -> Stats:
    response = client.get("/users/ann/stats", headers=headers(user))
    assert response.status_code == 200
    return Stats.model_validate_json(response.text)


def test_card(client: TestClient, ann: App) -> None:
    card = current(study(client=client, app=ann))
    assert front(card) == "a"
    assert card.fields == [Field(name="Front", value="a"), Field(name="Back", value="")]
    assert card.body_class == "card card1"
    assert (card.front, card.back) == (["Front"], ["Back"])
    assert card.counts == Counts(new=3, learning=0, review=0)
    assert [button.rating for button in card.buttons] == [1, 2, 3, 4]
    # Anki isolates the numbers for right-to-left languages; Easy's days vary with
    # its load balancing
    assert [button.label for button in card.buttons][:3] == [
        "<\u20681\u2069m",
        "<\u20686\u2069m",
        "<\u206810\u2069m",
    ]
    assert "a" in card.question
    assert card.audio.question == []


def test_reversed(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    person = user("ann")
    url = server([person])
    monkeypatch.setenv("SYNC_URL", url)
    auth = SyncAuth(hkey=key(person), endpoint=url)
    col = Collection(str(tmp_path / "client.anki2"))
    # Its reverse template shows Back inside an `{{#Add Reverse}}` conditional
    model = col.models.by_name("Basic (optional reversed card)")
    assert model is not None
    note = col.new_note(model)
    note["Front"], note["Back"], note["Add Reverse"] = "a", "b", "y"
    # decks.id is typed optional, yet creates the deck and returns its id
    _ = col.add_note(note=note, deck_id=col.decks.id("A"))  # pyright: ignore[reportArgumentType]
    sync(col=col, auth=auth)
    col.close()
    app = App(user=person, path=tmp_path / "client.anki2", auth=auth)
    first = current(study(client=client, app=app))
    second = current(answer(client=client, app=app, card=first.id))
    assert second.body_class == "card card2"
    assert (second.front, second.back) == (["Back"], ["Front"])


def test_answer(client: TestClient, ann: App) -> None:
    first = current(study(client=client, app=ann))
    second = current(answer(client=client, app=ann, card=first.id))
    assert front(second) == "b"
    assert second.counts == Counts(new=2, learning=0, review=0)


def test_stale(client: TestClient, ann: App) -> None:
    card = current(study(client=client, app=ann))
    assert answer(client=client, app=ann, card=card.id + 1).status_code == 409


@pytest.mark.parametrize("rating", [0, 5])
def test_rating(client: TestClient, ann: App, rating: int) -> None:
    card = current(study(client=client, app=ann))
    response = answer(client=client, app=ann, card=card.id, rating=rating)
    assert response.status_code == 422


def test_undo(client: TestClient, ann: App) -> None:
    first = current(study(client=client, app=ann))
    second = current(answer(client=client, app=ann, card=first.id))
    _ = current(answer(client=client, app=ann, card=second.id))
    # Only the latest answer is unsent, so only it comes back
    assert undo(client=client, app=ann).id == second.id
    again = undo(client=client, app=ann)
    assert again.id == second.id
    assert again.counts == Counts(new=2, learning=0, review=0)


def test_finish_deck(client: TestClient, ann: App) -> None:
    card = parsed(study(client=client, app=ann))
    for _ in range(3):
        assert card is not None
        card = parsed(answer(client=client, app=ann, card=card.id))
    assert card is None


def test_one_step_later(client: TestClient, ann: App) -> None:
    first = current(study(client=client, app=ann))
    second = current(answer(client=client, app=ann, card=first.id))
    assert queue(app=ann, front="a") == 0
    _ = current(answer(client=client, app=ann, card=second.id))
    assert queue(app=ann, front="a") == 2
    assert queue(app=ann, front="b") == 0
    assert client.post("/users/ann/finish").status_code == 204
    assert queue(app=ann, front="b") == 2


def test_other_review(client: TestClient, ann: App) -> None:
    first = current(study(client=client, app=ann))
    review(app=ann, front="c")
    second = current(answer(client=client, app=ann, card=first.id))
    assert front(second) == "b"
    assert second.counts == Counts(new=1, learning=0, review=0)


def test_same_card_reviewed(client: TestClient, ann: App) -> None:
    card = current(study(client=client, app=ann))
    review(app=ann, front=front(card))
    assert answer(client=client, app=ann, card=card.id).status_code == 409
    assert current(study(client=client, app=ann)).id != card.id


def test_full_download(client: TestClient, ann: App) -> None:
    card = current(study(client=client, app=ann))
    col = Collection(str(ann.path))
    overwrite(col=col, auth=ann.auth)
    col.close()
    assert answer(client=client, app=ann, card=card.id).status_code == 409
    assert current(study(client=client, app=ann)).id == card.id


def test_idle(client: TestClient, ann: App, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge, "IDLE", 1)
    first = current(study(client=client, app=ann))
    _ = current(answer(client=client, app=ann, card=first.id))
    until(lambda: "ann" not in bridge.sessions)
    assert queue(app=ann, front="a") == 2


def test_answer_after_idle(
    client: TestClient, ann: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A long look at a card outlasts the worker; the answer still lands
    monkeypatch.setattr(bridge, "IDLE", 1)
    card = current(study(client=client, app=ann))
    until(lambda: "ann" not in bridge.sessions)
    assert answer(client=client, app=ann, card=card.id).status_code == 200
    # Sent one step later, here on finish
    assert client.post("/users/ann/finish").status_code == 204
    assert queue(app=ann, front=front(card)) == 2


def test_stats(client: TestClient, ann: App) -> None:
    mature(app=ann, front="c")
    # Due reviews come before new cards
    review(app=ann, front="c", rating=CardAnswer.GOOD)
    review(app=ann, front="a", rating=CardAnswer.AGAIN)
    review(app=ann, front="b", rating=CardAnswer.GOOD)
    # Answered at once, so no whole second
    assert stats(client=client, user=ann.user) == Stats(
        cards=3,
        seconds=0,
        again=1,
        learn=2,
        review=1,
        relearn=0,
        mature=1,
        mature_correct=1,
    )


def test_stats_empty(
    server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    person = user("ann")
    monkeypatch.setenv("SYNC_URL", server([person]))
    assert stats(client=client, user=person) == Stats(
        cards=0,
        seconds=0,
        again=0,
        learn=0,
        review=0,
        relearn=0,
        mature=0,
        mature_correct=0,
    )


def test_progress(client: TestClient, ann: App) -> None:
    mature(app=ann, front="c")
    review(app=ann, front="a", rating=CardAnswer.AGAIN)
    col = Collection(str(ann.path))
    _ = col.sched.suspend_cards(col.find_cards("front:b"))
    sync(col=col, auth=ann.auth)
    col.close()
    response = client.get("/users/ann/progress", headers=headers(ann.user))
    assert response.status_code == 200
    found = TypeAdapter(list[Progress]).validate_json(response.text)
    # A counts its subdeck B's mature card too
    assert [deck.model_dump(exclude={"id"}) for deck in found] == [
        {
            "name": "A",
            "level": 1,
            "new": 0,
            "learning": 1,
            "relearning": 0,
            "young": 0,
            "mature": 1,
            "suspended": 1,
        },
        {
            "name": "B",
            "level": 2,
            "new": 0,
            "learning": 0,
            "relearning": 0,
            "young": 0,
            "mature": 1,
            "suspended": 0,
        },
    ]


def test_known(client: TestClient, ann: App) -> None:
    mature(app=ann, front="c")
    review(app=ann, front="a")
    decks = client.get("/users/ann/decks", headers=headers(ann.user))
    deck = next(
        deck.id
        for deck in TypeAdapter(list[Deck]).validate_json(decks.text)
        if deck.name == "A"
    )
    fields = client.get(f"/users/ann/decks/{deck}/fields", headers=headers(ann.user))
    assert fields.json() == ["Front", "Back"]
    response = client.get(
        f"/users/ann/decks/{deck}/known",
        params={"field": "Front"},
        headers=headers(ann.user),
    )
    found = TypeAdapter(list[Known]).validate_json(response.text)
    # The new card b is left out, the subdeck's c counts
    assert sorted(found, key=lambda known: known.value) == [
        Known(value="a", mature=False),
        Known(value="c", mature=True),
    ]
    other = client.get(
        f"/users/ann/decks/{deck}/known",
        params={"field": "Kanji"},
        headers=headers(ann.user),
    )
    assert other.json() == []


def test_extend(client: TestClient, ann: App) -> None:
    col = Collection(str(ann.path))
    number = col.decks.id_for_name("A")
    assert number is not None
    config = col.decks.config_dict_for_deck_id(number)
    config["new"]["perDay"] = 1
    col.decks.update_config(config)
    sync(col=col, auth=ann.auth)
    col.close()
    first = current(study(client=client, app=ann))
    assert parsed(answer(client=client, app=ann, card=first.id)) is None
    url = f"/users/ann/decks/{number}/extend"
    assert (
        client.post(url, json={"new": 0}, headers=headers(ann.user)).status_code == 422
    )
    more = current(client.post(url, json={"new": 1}, headers=headers(ann.user)))
    assert more.id != first.id
    assert more.counts.new == 1


def test_undo_before_studying(client: TestClient, ann: App) -> None:
    # Nothing answered and nothing on screen: undo just hands out a card
    _ = deck(client=client, app=ann)
    assert client.post("/users/ann/undo", headers=headers(ann.user)).status_code == 200


def test_mixed_new_and_reviews(client: TestClient, ann: App) -> None:
    # Anki mixes new cards between reviews, and a queue rebuilt after the sync orders
    # them differently from the one a card was handed out from: every card still answers
    mature(app=ann, front="a")
    mature(app=ann, front="c")
    card = parsed(study(client=client, app=ann))
    seen = 0
    while card is not None:
        response = answer(client=client, app=ann, card=card.id)
        assert response.status_code == 200
        card, seen = parsed(response), seen + 1
    assert seen == 3


def test_next(client: TestClient, ann: App) -> None:
    # The card that comes along is the one handed out after the answer, even where a
    # rebuilt queue would put another first
    mature(app=ann, front="a")
    mature(app=ann, front="c")
    card = current(study(client=client, app=ann))
    fronts = [front(card)]
    while card.next is not None:
        assert card.next.next is None
        following = current(answer(client=client, app=ann, card=card.id))
        assert following.id == card.next.id
        card = following
        fronts.append(front(card))
    assert sorted(fronts) == ["a", "b", "c"]
    assert parsed(answer(client=client, app=ann, card=card.id)) is None


def test_finish(client: TestClient, ann: App) -> None:
    card = current(study(client=client, app=ann))
    _ = current(answer(client=client, app=ann, card=card.id))
    assert client.post("/users/ann/finish").status_code == 204
    assert "ann" not in bridge.sessions
    assert queue(app=ann, front="a") == 2


def test_finish_idle(client: TestClient) -> None:
    assert client.post("/users/ann/finish").status_code == 204


def test_dead_worker(client: TestClient, ann: App) -> None:
    _ = deck(client=client, app=ann)
    pid = bridge.sessions["ann"].pool.submit(os.getpid).result()
    os.kill(pid, signal.SIGKILL)
    with pytest.raises(BrokenProcessPool):
        _ = study(client=client, app=ann)
    assert "ann" not in bridge.sessions
    assert front(current(study(client=client, app=ann))) == "a"


def test_key_mismatch(client: TestClient, ann: App) -> None:
    number = deck(client=client, app=ann)
    response = client.get(
        f"/users/ann/decks/{number}/card", headers={"X-Sync-Key": "wrong"}
    )
    assert response.status_code == 401


def test_media(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    person = user("ann")
    url = server([person])
    monkeypatch.setenv("SYNC_URL", url)
    auth = SyncAuth(hkey=key(person), endpoint=url)
    col = Collection(str(tmp_path / "client.anki2"))
    name = col.media.write_data("x.wav", b"RIFF")
    add(col=col, deck="A", front=f"[sound:{name}]")
    sync(col=col, auth=auth)
    _ = col.sync_collection(auth=auth, sync_media=True)
    until(lambda: not col.media_sync_status().active)
    col.close()
    app = App(user=person, path=tmp_path / "client.anki2", auth=auth)
    card = current(study(client=client, app=app))
    assert card.audio.question == [name]
    assert "[anki:play:q:0]" in card.question
    until(lambda: client.get(f"/users/ann/media/{name}").status_code == 200)
    assert client.get(f"/users/ann/media/{name}").content == b"RIFF"
    _ = (tmp_path / "bridge" / "ann" / "collection.media" / ".hidden").write_text("")
    for path in ["missing.wav", "..%2Fcollection.anki2", ".hidden"]:
        assert client.get(f"/users/ann/media/{path}").status_code == 404


def test_server_error(
    tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    # A corrupt collection on the server answers 500, a sync error other than auth
    folder = tmp_path / "server" / "ann"
    folder.mkdir(parents=True)
    _ = (folder / "collection.anki2").write_text("garbage")
    person = user("ann")
    monkeypatch.setenv("SYNC_URL", server([person]))
    with pytest.raises(RuntimeError, match="SyncError"):
        _ = client.get("/users/ann/decks", headers=headers(person))


def test_missing_key(client: TestClient) -> None:
    assert client.get("/users/ann/decks").status_code == 422


@pytest.mark.parametrize("name", ["A!", "an", "a" * 33])
def test_bad_name(client: TestClient, name: str) -> None:
    response = client.get(f"/users/{name}/decks", headers={"X-Sync-Key": "k"})
    assert response.status_code == 422


def test_health(client: TestClient) -> None:
    assert client.get("/health").status_code == 200


def today(
    *, client: TestClient, app: App, stamp: str | None = None, usn: int = 0
) -> Today | None:
    number = deck(client=client, app=app)
    response = client.post(
        f"/users/ann/decks/{number}/today",
        json={"stamp": stamp, "usn": usn},
        headers=headers(app.user),
    )
    assert response.status_code == 200
    return TypeAdapter(Today | None).validate_json(response.text)


def full(*, client: TestClient, app: App) -> Today:
    found = today(client=client, app=app)
    assert found is not None
    return found


def test_today(client: TestClient, ann: App) -> None:
    found = full(client=client, app=ann)
    fronts = {card.id: card.fields[0].value for card in found.cards}
    assert [fronts[id] for id in found.order] == ["a", "b", "c"]
    assert [card.schedule.queue for card in found.cards] == [0, 0, 0]
    assert found.presets[0].learn == [1.0, 10.0]
    assert found.presets[0].retention == 0.9
    sub = next(card.preset for card in found.cards if card.fields[0].value == "c")
    branches = {branch.id: branch.decks for branch in found.branches}
    assert branches[sub] == [sub]
    assert sorted(branches[found.presets[0].id]) == sorted([found.presets[0].id, sub])
    assert found.cutoff - found.day > 0


def test_today_ahead(client: TestClient, ann: App) -> None:
    """A review due tomorrow comes along, one due later does not"""
    mature(app=ann, front="a")
    col = Collection(str(ann.path))
    card = col.get_card(col.find_cards("front:a")[0])
    card.due = col.sched.today + 1
    _ = col.update_card(card)
    sync(col=col, auth=ann.auth)
    col.close()
    found = full(client=client, app=ann)
    assert [
        card.fields[0].value for card in found.cards if card.schedule.queue == 2
    ] == ["a"]
    assert "a" not in [
        card.fields[0].value for card in found.cards if card.id in found.order
    ]


def replay(*, client: TestClient, app: App, answers: list[dict[str, int]]) -> Replayed:
    response = client.post(
        "/users/ann/answers", json=answers, headers=headers(app.user)
    )
    assert response.status_code == 200
    return Replayed.model_validate_json(response.text)


def test_replay(client: TestClient, ann: App) -> None:
    found = full(client=client, app=ann)
    first, second = found.order[:2]
    given = [
        {"card": first, "rating": 4, "reps": 0, "at": 1, "taken": 5000},
        {"card": second, "rating": 4, "reps": 0, "at": 2, "taken": 5000},
    ]
    assert replay(client=client, app=ann, answers=given) == Replayed(done=2, stale=0)
    # Synced already: the app sees both reviews
    assert queue(app=ann, front="a") == 2
    assert queue(app=ann, front="b") == 2
    # The same answers again are stale, the cards' reps moved on
    assert replay(client=client, app=ann, answers=given) == Replayed(done=0, stale=2)


def test_replay_missing(client: TestClient, ann: App) -> None:
    given = [{"card": 1, "rating": 3, "reps": 0, "at": 1, "taken": 1}]
    assert replay(client=client, app=ann, answers=given) == Replayed(done=0, stale=1)


def test_today_deck_retention(client: TestClient, ann: App) -> None:
    """A deck's own desired retention and limits win over its preset's"""
    col = Collection(str(ann.path))
    own = col.decks.by_name("A::B")
    assert own is not None
    own["desiredRetention"], own["newLimit"] = 80, 5
    col.decks.save(own)
    sync(col=col, auth=ann.auth)
    col.close()
    found = full(client=client, app=ann)
    sub = next(card.preset for card in found.cards if card.fields[0].value == "c")
    presets = {preset.id: preset for preset in found.presets}
    assert (presets[sub].retention, presets[sub].new) == (0.8, 5)
    assert found.presets[0].retention == 0.9


def test_today_unchanged(client: TestClient, ann: App) -> None:
    first = full(client=client, app=ann)
    assert today(client=client, app=ann, stamp=first.stamp, usn=first.usn) is None


def test_today_changes_only(client: TestClient, ann: App) -> None:
    """Another device's review comes back alone; the rest stays with the page"""
    first = full(client=client, app=ann)
    review(app=ann, front="a", rating=CardAnswer.AGAIN)
    found = today(client=client, app=ann, stamp=first.stamp, usn=first.usn)
    assert found is not None
    assert [card.fields[0].value for card in found.cards] == ["a"]
    assert found.cards[0].schedule.queue == 1
    assert set(found.ids) == set(first.ids)


def test_cards(client: TestClient, ann: App) -> None:
    first = full(client=client, app=ann)
    response = client.post(
        "/users/ann/cards", json=[*first.ids, 1], headers=headers(ann.user)
    )
    assert response.status_code == 200
    found = TypeAdapter(list[Stored]).validate_json(response.text)
    assert [card.id for card in found] == sorted(first.ids)
