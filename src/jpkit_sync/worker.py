"""Runs inside one user's worker process, which holds that user's collection

Anki reads the timezone once per process, so each user gets a process started with
theirs. Only plain exceptions leave it: Anki's own do not survive pickling"""

import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from anki.collection import Collection
from anki.decks import DeckId
from anki.decks_pb2 import DeckTreeNode
from anki.errors import BackendError, NotFoundError, SyncError, SyncErrorKind

# Anki ships py.typed, yet its scheduler package reads as untyped to basedpyright
from anki.scheduler.v3 import Scheduler  # pyright: ignore[reportMissingTypeStubs]
from anki.scheduler_pb2 import (
    CardAnswer,
    CustomStudyRequest,
)
from anki.sound import SoundOrVideoTag
from anki.sync import SyncAuth
from anki.utils import ids2str
from pydantic import BaseModel
from pydantic import Field as Bounds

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


class Audio(BaseModel):
    question: list[str]
    answer: list[str]


class Field(BaseModel):
    name: str
    value: str


class Face(BaseModel):
    """What a card shows"""

    id: int
    # Sound tags are left as Anki's `[anki:play:q:0]` placeholders, indexing `audio`
    question: str
    answer: str
    css: str
    body_class: str
    audio: Audio
    fields: list[Field]
    # Field names the card's front shows, and the other ones its back shows
    front: list[str]
    back: list[str]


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


RATINGS = [CardAnswer.AGAIN, CardAnswer.HARD, CardAnswer.GOOD, CardAnswer.EASY]


@dataclass
class Session:
    col: Collection
    auth: SyncAuth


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
    # The server wins: any full sync is a download, even an upload to a wiped server
    if out.required in (out.NO_CHANGES, out.NORMAL_SYNC):
        return False
    state.col.close_for_full_sync()
    state.col.full_upload_or_download(auth=state.auth, server_usn=None, upload=False)
    state.col.reopen(after_full_sync=True)
    return True


def changed() -> None:
    """Moves the collection's modification time past the last sync's: a change in
    that sync's own millisecond leaves them equal, and Anki's next sync would see
    nothing to send"""
    col = opened().col
    assert col.db is not None, "an open session's collection is open"
    _ = col.db.execute("update col set mod = max(mod, ls + 1)")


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


def face(card: AnkiCard) -> Face:
    out = card.render_output(reload=True)
    template = card.template()
    front = references(str(template["qfmt"]))
    return Face(
        id=card.id,
        question=out.question_text,
        answer=out.answer_text,
        css=out.css,
        body_class=f"card card{card.ord + 1}",
        audio=Audio(
            question=files(tags=list(out.question_av_tags)),
            answer=files(tags=list(out.answer_av_tags)),
        ),
        fields=[Field(name=name, value=value) for name, value in card.note().items()],
        front=front,
        back=[name for name in references(str(template["afmt"])) if name not in front],
    )


def extend(deck: int, new: int) -> None:
    """Raises a deck's new card limit for today, Anki's custom study"""
    request = CustomStudyRequest(deck_id=deck, new_limit_delta=new)
    _ = scheduler().custom_study(request)
    changed()


class Memory(BaseModel):
    stability: float
    difficulty: float


class Schedule(BaseModel):
    """A card's scheduling state, as the page's scheduler reads it: `left` holds the
    remaining steps, `due` a day or, for intraday learning, a time; `last` the last
    answer's time in seconds"""

    id: int
    nid: int
    type: int
    queue: int
    due: int
    ivl: int
    reps: int
    lapses: int
    left: int
    last: int | None
    memory: Memory | None


class Preset(BaseModel):
    """Scheduling settings per deck, as a deck may override its preset's"""

    # The deck's id
    id: int
    # Steps in minutes
    learn: list[float]
    relearn: list[float]
    # Anki's "FSRS short-term scheduler with learning steps", a collection option
    short: bool
    retention: float
    max: int
    params: list[float]
    leech: int
    # Daily limits
    new: int
    review: int


class Stored(Face):
    schedule: Schedule
    preset: int
    # The card's modification time, which the page compares against `Today.mods`
    mod: int


class Branch(BaseModel):
    """A deck in the studied tree with its subdecks, itself included"""

    id: int
    decks: list[int]


class Today(BaseModel):
    """A deck's cards for today and the next two days, studied in the page without
    the server: today's in Anki's own order, the rest as the page orders them. Only
    cards changed since the page's last copy come rendered; `ids` lists them all"""

    # What the copy was taken from, and the highest update sequence number in it
    stamp: str
    usn: int
    day: int
    # The next day's start, epoch seconds
    cutoff: int
    # Seconds a learning card may be shown before it is due
    ahead: int
    order: list[int]
    presets: list[Preset]
    # The window's cards in their order, and the changed ones rendered
    ids: list[int]
    # Each id's card modification time: the page fetches a kept card whose own
    # differs, so a change it missed is caught whatever its usn
    mods: list[int]
    cards: list[Stored]
    # Every deck of the tree, so a subdeck is studied from these cards
    branches: list[Branch]


# Days ahead the page studies without the server, today included
DAYS = 3


def scheduling(card: AnkiCard) -> Schedule:
    memory = card.memory_state
    return Schedule(
        id=card.id,
        nid=card.nid,
        type=card.type,
        queue=card.queue,
        due=card.due,
        ivl=card.ivl,
        reps=card.reps,
        lapses=card.lapses,
        left=card.left,
        last=card.last_review_time,
        memory=None
        if memory is None
        else Memory(stability=memory.stability, difficulty=memory.difficulty),
    )


def preset(col: Collection, deck: int) -> Preset:
    """A deck's scheduling settings: its preset's, with the deck's own desired
    retention (stored in percent) and daily limits where it sets them"""
    conf = col.decks.config_dict_for_deck_id(DeckId(deck))
    own = col.decks.get(DeckId(deck))
    assert own is not None, "cards name existing decks"
    retention = cast(int | None, own.get("desiredRetention"))
    new = cast(int | None, own.get("newLimit"))
    review = cast(int | None, own.get("reviewLimit"))
    return Preset.model_validate(
        {
            "id": deck,
            "learn": conf["new"]["delays"],
            "relearn": conf["lapse"]["delays"],
            "short": cast(bool, col.fsrs_short_term_with_steps_enabled),
            "retention": conf["desiredRetention"]
            if retention is None
            else retention / 100,
            "max": conf["rev"]["maxIvl"],
            "params": conf["fsrsParams6"] or conf["fsrsParams5"],
            "leech": conf["lapse"]["leechFails"],
            "new": conf["new"]["perDay"] if new is None else new,
            "review": conf["rev"]["perDay"] if review is None else review,
        }
    )


# Update sequence numbers rise with every sync and stay -1 on changes not synced yet,
# so unlike modification times they also catch another device's older change synced
# late; a count catches deletions. Decks and presets hold the daily counts and limits
STAMP = """
select max(c.usn), sum(c.usn = -1), count(), max(n.usn), sum(n.usn = -1),
(select max(usn) from notetypes), (select max(usn) from decks),
(select max(usn) from deck_config)
from cards c join notes n on n.id = c.nid where {}
"""

# Cards whose own row, note or note type changed after `usn`
# shortcut: a renamed deck does not render its cards again ({{Deck}} keeps the old name)
CHANGED = """
select c.id from cards c join notes n on n.id = c.nid where c.id in {} and
(c.usn > ? or c.usn = -1 or n.usn > ? or n.usn = -1
or n.mid in (select id from notetypes where usn > ? or usn = -1))
"""


def stamp_of(deck: int) -> tuple[str, int]:
    """What changes whenever the deck's kept days would: a fingerprint, and the
    highest update sequence number of its cards, notes and note types"""
    col = opened().col
    assert col.db is not None, "an open session's collection is open"
    row = cast(list[int | None], col.db.first(STAMP.format(home(deck))))
    usn = max(value or 0 for value in [row[0], row[3], row[5]])
    return ":".join(str(value) for value in [scheduler().today, *row]), usn


def stored(card: AnkiCard) -> Stored:
    return Stored.model_validate(
        face(card).model_dump()
        | {
            "schedule": scheduling(card),
            "preset": card.current_deck_id(),
            "mod": card.mod,
        }
    )


def today(deck: int, stamp: str | None, usn: int) -> Today | None:
    """The deck's kept days, or None when nothing changed since the page's copy;
    a page without a copy sends no stamp and gets every card"""
    _ = sync()
    state = opened()
    col = state.col
    assert col.db is not None, "an open session's collection is open"
    found, top = stamp_of(deck)
    if found == stamp:
        return None
    _ = col.decks.set_current(DeckId(deck))
    sched = scheduler()
    order = [top.card.id for top in sched.get_queued_cards(fetch_limit=9999).cards]
    limits = preset(col=col, deck=deck)
    # Learning cards due later today, reviews of the next days, and new cards for them
    later = cast(
        list[int],
        col.db.list(
            f"select id from cards where {home(deck)} and (queue = 1 or"
            + " (queue in (2, 3) and due between ? and ?))",
            sched.today + 1,
            sched.today + DAYS - 1,
        ),
    )
    new = cast(
        list[int],
        col.db.list(
            f"select id from cards where {home(deck)} and queue = 0"
            + f" and id not in {ids2str(order)} order by due, ord limit ?",
            limits.new * (DAYS - 1),
        ),
    )
    ids = list(dict.fromkeys(order + later + new))
    changed = (
        ids
        if stamp is None
        else cast(list[int], col.db.list(CHANGED.format(ids2str(ids)), usn, usn, usn))
    )
    # The page once kept cards stale for good (cause not found): this shows what each
    # refresh was asked and gave
    print(
        f"today deck={deck} usn={usn} top={top} ids={len(ids)}",
        f"changed={len(changed) if stamp is None else changed}",
        file=sys.stderr,
        flush=True,
    )
    mods = dict(
        cast(
            list[tuple[int, int]],
            col.db.all(f"select id, mod from cards where id in {ids2str(ids)}"),
        )
    )
    decks = cast(
        list[int],
        col.db.list(
            "select distinct case when odid then odid else did end from cards"
            + f" where id in {ids2str(ids)}"
        ),
    )
    # The studied deck's first, its limits apply
    presets = {deck: limits} | {
        other: preset(col=col, deck=other) for other in set(decks) - {deck}
    }
    return Today(
        stamp=found,
        usn=top,
        day=sched.today,
        cutoff=sched.day_cutoff,
        ahead=cast(int, col.get_config("collapseTime")),
        order=order,
        presets=list(presets.values()),
        branches=[
            Branch(id=other, decks=list(col.decks.deck_and_child_ids(DeckId(other))))
            for other in col.decks.deck_and_child_ids(DeckId(deck))
        ],
        ids=ids,
        mods=[mods[id] for id in ids],
        cards=[stored(col.get_card(cast("CardId", id))) for id in changed],
    )


def cards(ids: list[int]) -> list[Stored]:
    """Cards the page's copy lacks, rendered; deleted ones are left out"""
    col = opened().col
    assert col.db is not None, "an open session's collection is open"
    found = cast(
        list[int], col.db.list(f"select id from cards where id in {ids2str(ids)}")
    )
    return [stored(col.get_card(cast("CardId", id))) for id in found]


class Answer(BaseModel):
    card: int
    rating: int = Bounds(ge=1, le=4)
    # The card's reps when it was answered, so an answer to a card reviewed elsewhere
    # since is left out
    reps: int
    # Milliseconds since the epoch, and spent on the card
    at: int
    taken: int


class Replayed(BaseModel):
    done: int
    # Cards reviewed elsewhere or deleted since
    stale: int


def replay(answers: list[Answer]) -> Replayed:
    """Answers given in the page while offline or ahead, in order, through Anki's own
    scheduler, which stays the authority on the states"""
    _ = sync()
    state = opened()
    col = state.col
    sched = scheduler()
    done = 0
    for given in answers:
        try:
            card = col.get_card(cast("CardId", given.card))
        except NotFoundError:
            continue
        if card.reps != given.reps:
            continue
        states = col._backend.get_scheduling_states(card.id)  # pyright: ignore[reportPrivateUsage]: pylib has no public call for one card's states
        card.start_timer()
        found = sched.build_answer(
            card=card, states=states, rating=RATINGS[given.rating - 1]
        )
        found.answered_at_millis = given.at
        found.milliseconds_taken = given.taken
        _ = sched.answer_card(found)
        done += 1
    changed()
    _ = sync()
    return Replayed(done=done, stale=len(answers) - done)
