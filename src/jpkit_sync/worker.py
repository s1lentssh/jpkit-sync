"""Runs inside one user's worker process, which holds that user's collection

Anki reads the timezone once per process, so each user gets a process started with
theirs. Only plain exceptions leave it: Anki's own do not survive pickling"""

import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from anki.collection import Collection
from anki.decks import DeckId
from anki.decks_pb2 import DeckTreeNode
from anki.errors import BackendError, SyncError, SyncErrorKind

# Anki ships py.typed, yet its scheduler package reads as untyped to basedpyright
from anki.scheduler.v3 import Scheduler  # pyright: ignore[reportMissingTypeStubs]
from anki.scheduler_pb2 import (
    CardAnswer,
    CustomStudyRequest,
    QueuedCards,
    SchedulingStates,
)
from anki.sound import SoundOrVideoTag
from anki.sync import SyncAuth
from anki.utils import ids2str
from pydantic import BaseModel

if TYPE_CHECKING:
    # Imported before anki.collection at run time, anki.cards fails on a circular import
    from anki.cards import Card as AnkiCard
    from anki.cards import CardId


class Deck(BaseModel):
    id: int
    name: str
    level: int
    new: int
    learning: int
    review: int


class Counts(BaseModel):
    new: int
    learning: int
    review: int


class Button(BaseModel):
    rating: int
    label: str


class Audio(BaseModel):
    question: list[str]
    answer: list[str]


class Field(BaseModel):
    name: str
    value: str


class Card(BaseModel):
    id: int
    # Sound tags are left as Anki's `[anki:play:q:0]` placeholders, indexing `audio`
    question: str
    answer: str
    css: str
    body_class: str
    buttons: list[Button]
    counts: Counts
    audio: Audio
    fields: list[Field]
    # Field names the card's front shows, and the other ones its back shows
    front: list[str]
    back: list[str]
    # The card queued after this one, preloaded by the page and handed out after the
    # answer, whatever Anki's queue puts first by then
    next: Card | None = None


class Stats(BaseModel):
    """Today's reviews, as Anki's "Studied N cards in N minutes today" line"""

    cards: int
    seconds: int
    again: int
    learn: int
    review: int
    relearn: int
    # Answers on cards whose interval was already 21 days, and the correct ones
    mature: int
    mature_correct: int


class Progress(BaseModel):
    """A deck's cards by state, its subdecks included, as Anki's Card Counts graph"""

    id: int
    name: str
    level: int
    new: int
    learning: int
    relearning: int
    # Reviews below a 21 day interval, and the others
    young: int
    mature: int
    suspended: int


class Known(BaseModel):
    """A field's value on a card that is past learning"""

    value: str
    # A 21 day interval or more
    mature: bool


class Refused(Exception):
    """The sync server refused the key"""


class Stale(Exception):
    """The answered card is not the one handed out last"""


RATINGS = [CardAnswer.AGAIN, CardAnswer.HARD, CardAnswer.GOOD, CardAnswer.EASY]


@dataclass
class Session:
    col: Collection
    auth: SyncAuth
    # The card handed out last, with its deck and states, so an answer can be checked
    # against it
    current: tuple[DeckId, AnkiCard, SchedulingStates] | None = None
    # The card that came along with it, handed out after its answer
    following: CardId | None = None
    # Whether the latest answer is still unsent, and so can be undone
    undoable: int | None = None


session: Session | None = None


def start(zone: str) -> None:
    """Pool initializer: sets the timezone before Anki first reads it"""
    os.environ["TZ"] = zone
    time.tzset()


def run[T](call: Callable[..., T], **kwargs: object) -> T:
    try:
        return call(**kwargs)
    except SyncError as error:
        if error.kind == SyncErrorKind.AUTH:
            raise Refused() from None
        raise RuntimeError(f"SyncError: {error}") from None
    except BackendError as error:
        raise RuntimeError(f"{type(error).__name__}: {error}") from None


def opened() -> Session:
    assert session is not None, "the bridge calls begin first"
    return session


def scheduler() -> Scheduler:
    sched = opened().col.sched
    assert isinstance(sched, Scheduler), "collections use the v3 scheduler"
    return sched


def sync() -> bool:
    """Syncs, returning whether the collection was replaced by a full download"""
    state = opened()
    out = state.col.sync_collection(auth=state.auth, sync_media=False)
    # Anki clears its undo history on every sync
    state.undoable = None
    # The server wins: any full sync is a download, even an upload to a wiped server
    if out.required in (out.NO_CHANGES, out.NORMAL_SYNC):
        return False
    state.col.close_for_full_sync()
    state.col.full_upload_or_download(auth=state.auth, server_usn=None, upload=False)
    state.col.reopen(after_full_sync=True)
    return True


def begin(path: str, key: str, endpoint: str) -> int | None:
    """Opens and syncs; returns the UTC offset the apps stored, read before the
    scheduler replaces it with this process's own"""
    global session
    col = Collection(path)
    session = Session(col=col, auth=SyncAuth(hkey=key, endpoint=endpoint))
    try:
        _ = sync()
    except BaseException:
        end(upload=False)
        raise
    # Media downloads in the background while cards are studied
    col.sync_media(opened().auth)
    return cast(int | None, col.get_config("localOffset", None))


def end(upload: bool) -> None:
    global session
    if upload:
        _ = sync()
    opened().col.close()
    session = None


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


def decks() -> list[Deck]:
    _ = sync()
    return flatten(opened().col.sched.deck_due_tree())


# Columns in the order of Stats' fields
# As in Anki, manual (4) and rescheduled (5) rows count in neither cards, time nor again
TODAY = """
select coalesce(sum(type not in (4, 5)), 0),
coalesce(sum(case when type not in (4, 5) then time end), 0) / 1000,
coalesce(sum(ease = 1 and type not in (4, 5)), 0),
coalesce(sum(type = 0), 0), coalesce(sum(type = 1), 0), coalesce(sum(type = 2), 0),
coalesce(sum(lastIvl >= 21), 0), coalesce(sum(lastIvl >= 21 and ease > 1), 0)
from revlog where id > ?
"""


def stats() -> Stats:
    _ = sync()
    col = opened().col
    assert col.db is not None, "an open session's collection is open"
    # The day starts at the previous cutoff; revlog ids are milliseconds
    start = (col.sched.day_cutoff - 86400) * 1000
    # An aggregate always gives one row
    row = cast(list[int], col.db.first(TODAY, start))
    return Stats.model_validate(dict(zip(Stats.model_fields, row, strict=True)))


# Columns in the order of Progress' counts. Buried cards count by their type, and
# cards in a filtered deck count in their home deck
STATES = """
select coalesce(sum(queue != -1 and type = 0), 0),
coalesce(sum(queue != -1 and type = 1), 0), coalesce(sum(queue != -1 and type = 3), 0),
coalesce(sum(queue != -1 and type = 2 and ivl < 21), 0),
coalesce(sum(queue != -1 and type = 2 and ivl >= 21), 0), coalesce(sum(queue = -1), 0)
from cards where (case when odid then odid else did end) in {}
"""


def progress() -> list[Progress]:
    _ = sync()
    col = opened().col
    assert col.db is not None, "an open session's collection is open"
    found: list[Progress] = []
    for deck in flatten(col.sched.deck_due_tree()):
        ids = col.decks.deck_and_child_ids(DeckId(deck.id))
        # An aggregate always gives one row
        row = cast(list[int], col.db.first(STATES.format(ids2str(ids))))
        counts = dict(zip(list(Progress.model_fields)[3:], row, strict=True))
        found.append(
            Progress.model_validate(
                deck.model_dump(include={"id", "name", "level"}) | counts
            )
        )
    return found


def home(deck: int) -> str:
    """Cards of the deck and its subdecks, those in a filtered deck by their home"""
    ids = opened().col.decks.deck_and_child_ids(DeckId(deck))
    return f"(case when odid then odid else did end) in {ids2str(ids)}"


def fields(deck: int) -> list[str]:
    """Field names of the note types the deck's cards use, subdecks included"""
    _ = sync()
    col = opened().col
    assert col.db is not None, "an open session's collection is open"
    types = cast(
        list[int],
        col.db.list(
            "select distinct mid from notes where id in"
            + f" (select nid from cards where {home(deck)})"
        ),
    )
    names = [
        field["name"]
        for mid in types
        for field in cast(list[dict[str, str]], col.models.get(mid)["flds"])  # pyright: ignore[reportArgumentType, reportOptionalSubscript]
    ]
    return list(dict.fromkeys(names))


def known(deck: int, field: str) -> list[Known]:
    """The field's value on every review card of the deck, subdecks included;
    suspended cards are left out, as in progress"""
    _ = sync()
    col = opened().col
    assert col.db is not None, "an open session's collection is open"
    rows = cast(
        list[tuple[int, str, int]],
        col.db.all(
            "select n.mid, n.flds, c.ivl from cards c join notes n on n.id = c.nid"
            + f" where c.type = 2 and c.queue != -1 and {home(deck)}"
        ),
    )
    found: list[Known] = []
    for mid, values, ivl in rows:
        names = col.models.field_names(col.models.get(mid))  # pyright: ignore[reportArgumentType]
        if field in names:
            value = values.split("\x1f")[names.index(field)]
            found.append(Known(value=value, mature=ivl >= 21))
    return found


# Template words that are not fields
SPECIAL = {"FrontSide", "Tags", "Type", "Deck", "Subdeck", "Card", "CardFlag", "CardID"}


def references(template: str) -> list[str]:
    """Fields a template shows: `{{furigana:Reading}}` shows Reading, while the
    conditionals `{{#X}}`, `{{^X}}` and `{{/X}}` show nothing themselves"""
    found = cast(list[str], re.findall(r"\{\{([^}]+)\}\}", template))
    names = [inner.split(":")[-1].strip() for inner in found if inner[0] not in "#^/"]
    return [name for name in dict.fromkeys(names) if name not in SPECIAL]


def files(tags: list[object]) -> list[str]:
    return [tag.filename for tag in tags if isinstance(tag, SoundOrVideoTag)]


def upcoming() -> Card | None:
    state = opened()
    queued = scheduler().get_queued_cards(fetch_limit=2)
    if not queued.cards:
        state.current = None
        return None
    top = queued.cards[0]
    card = state.col.get_card(cast("CardId", top.card.id))
    return show(card=card, states=top.states, queued=queued)


def show(card: AnkiCard, states: SchedulingStates, queued: QueuedCards) -> Card:
    """Hands a card out: it becomes the one an answer must be for, and the card
    queued after it comes along"""
    state = opened()
    card.start_timer()
    state.current = (state.col.decks.get_current_id(), card, states)
    after = next((top for top in queued.cards if top.card.id != card.id), None)
    shown = render(card=card, states=states, queued=queued)
    if after is None:
        state.following = None
        return shown
    state.following = cast("CardId", after.card.id)
    following = state.col.get_card(state.following)
    shown.next = render(card=following, states=after.states, queued=queued)
    return shown


def render(card: AnkiCard, states: SchedulingStates, queued: QueuedCards) -> Card:
    out = card.render_output(reload=True)
    template = card.template()
    front = references(str(template["qfmt"]))
    labels = scheduler().describe_next_states(states)
    return Card(
        id=card.id,
        question=out.question_text,
        answer=out.answer_text,
        css=out.css,
        body_class=f"card card{card.ord + 1}",
        buttons=[
            Button(rating=rating, label=label)
            for rating, label in enumerate(labels, start=1)
        ],
        counts=Counts(
            new=queued.new_count,
            learning=queued.learning_count,
            review=queued.review_count,
        ),
        audio=Audio(
            question=files(tags=list(out.question_av_tags)),
            answer=files(tags=list(out.answer_av_tags)),
        ),
        fields=[Field(name=name, value=value) for name, value in card.note().items()],
        front=front,
        back=[name for name in references(str(template["afmt"])) if name not in front],
    )


def study(deck: int) -> Card | None:
    _ = opened().col.decks.set_current(DeckId(deck))
    return upcoming()


def extend(deck: int, new: int) -> Card | None:
    """Raises a deck's new card limit for today, Anki's custom study, and goes on"""
    request = CustomStudyRequest(deck_id=deck, new_limit_delta=new)
    _ = scheduler().custom_study(request)
    return study(deck=deck)


def answer(card: int, rating: int) -> Card | None:
    state = opened()
    if state.current is None or state.current[1].id != card:
        raise Stale()
    deck, handed, states = state.current
    # Sends the previous answer first, so only this one stays unsent: few answers
    # are lost if an app forces a full sync, and this one can still be undone
    if sync():
        state.current = None
        raise Stale()
    # The sync may bring another app's current deck
    _ = state.col.decks.set_current(deck)
    # An app may have reviewed this very card meanwhile. The card itself is checked,
    # not its place in Anki's queue: the sync empties the queue, and a rebuild orders
    # cards differently when new and review cards mix
    if schedule(state.col.get_card(handed.id)) != schedule(handed):
        state.current = None
        raise Stale()
    _ = scheduler().answer_card(
        scheduler().build_answer(card=handed, states=states, rating=RATINGS[rating - 1])
    )
    state.undoable = handed.id
    if state.following is None:
        return upcoming()
    # The card that came along is on the page already
    following = state.col.get_card(state.following)
    states = state.col._backend.get_scheduling_states(following.id)  # pyright: ignore[reportPrivateUsage]: pylib has no public call for one card's states
    return show(
        card=following,
        states=states,
        queued=scheduler().get_queued_cards(fetch_limit=2),
    )


def schedule(card: AnkiCard) -> tuple[int, ...]:
    """What a review changes, to the second or not"""
    return (
        card.reps,
        card.lapses,
        card.type,
        card.queue,
        card.due,
        card.ivl,
        card.left,
    )


def undo() -> Card | None:
    state = opened()
    # Only the latest answer, never other steps Anki can undo, like choosing the deck
    if state.undoable is None:
        # Nothing to take back: the card on screen stays
        if state.current is None:
            return upcoming()
        _, card, states = state.current
        return show(
            card=card, states=states, queued=scheduler().get_queued_cards(fetch_limit=2)
        )
    _ = state.col.undo()
    restored = cast("CardId", state.undoable)
    state.undoable = None
    # The answer was taken from an empty queue, so Anki's queue misses the undo and its
    # counts go stale; an operation on today's limits, here adding none, rebuilds it
    deck = state.col.decks.get_current_id()
    _ = scheduler().custom_study(CustomStudyRequest(deck_id=deck, new_limit_delta=0))
    # A rebuilt queue need not put the restored card first, so it is handed out itself
    card = state.col.get_card(restored)
    states = state.col._backend.get_scheduling_states(card.id)  # pyright: ignore[reportPrivateUsage]: pylib has no public call for one card's states
    return show(
        card=card, states=states, queued=scheduler().get_queued_cards(fetch_limit=2)
    )
