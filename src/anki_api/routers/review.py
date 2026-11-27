"""Review (scheduler) endpoints [core]: counts, the next due card, answering, set-due-date.

The answer flow uses an opaque `review_token` — the base64 of the card's
serialized SchedulingStates handed out by /review/next — passed back to
/review/answer. This threads the exact states through (avoiding a queue-shift
race) and keeps any future custom-scheduling `key` intact.
"""

from __future__ import annotations

import base64
import re

from anki.consts import QUEUE_TYPE_SUSPENDED
from anki.scheduler_pb2 import CardAnswer, SchedulingStates
from anki.utils import ids2str
from fastapi import APIRouter, Depends, HTTPException

from ..collection_handle import CollectionHandle
from ..deps import get_handle
from ..ids import parse_id, parse_ids
from ..keep_mtime import keeping_mtime
from ..schemas.common import Mutation, RequestModel, mutation

router = APIRouter(prefix="/review", tags=["review"])

_ISOLATES = re.compile("[⁨⁩]")  # bidi marks Anki wraps interval labels in
_RATINGS = {
    "again": CardAnswer.AGAIN,
    "hard": CardAnswer.HARD,
    "good": CardAnswer.GOOD,
    "easy": CardAnswer.EASY,
}
_BUTTON_ORDER = ("again", "hard", "good", "easy")


class Answer(RequestModel):
    card_id: str
    rating: str
    review_token: str
    time_taken_ms: int | None = None


class GradeNow(RequestModel):
    card_ids: list[str]
    rating: str


class SetDueDate(RequestModel):
    card_ids: list[str]
    days: str  # Anki's set-due-date DSL, e.g. "0", "1", "3-7", "1!"
    keep_mtime: bool = False  # keep the cards' mtime (anki_api.keep_mtime); the manual revlog row is written as ever


def _encode_states(states: SchedulingStates) -> str:
    return base64.b64encode(states.SerializeToString()).decode("ascii")


def _decode_states(token: str) -> SchedulingStates:
    try:
        return SchedulingStates.FromString(base64.b64decode(token))
    except Exception:
        raise HTTPException(status_code=400, detail="invalid review_token")


def _select_deck(col, name: str) -> None:
    """Make the deck called `name` the current one; 404 if there is none.

    Not `col.decks.id(name)`: that CREATES the deck when it does not exist, so a mistyped
    `deck=` on these GETs used to add a deck to the collection and report its empty queue."""
    did = col.decks.id_for_name(name)
    if did is None:
        raise HTTPException(status_code=404, detail=f"deck {name!r} not found")
    col.decks.select(did)


@router.get("/counts")
def counts(deck: str | None = None, handle: CollectionHandle = Depends(get_handle)) -> dict:
    """Today's new/learn/review counts for the current deck, or for the deck named `deck` (404 if there is no such deck)."""
    with handle.locked() as col:
        if deck:
            _select_deck(col, deck)
        new, learn, review = col.sched.counts()
        return {"new": new, "learn": learn, "review": review}


@router.get("/next")
def next_card(deck: str | None = None, handle: CollectionHandle = Depends(get_handle)) -> dict | None:
    """The next card due for review, or null if the queue is empty (404 if `deck` names no deck)."""
    with handle.locked() as col:
        if deck:
            _select_deck(col, deck)
        queued = col.sched.get_queued_cards(fetch_limit=1)
        if not queued.cards:
            return None
        entry = queued.cards[0]
        card = col.get_card(entry.card.id)
        labels = [_ISOLATES.sub("", s) for s in col.sched.describe_next_states(entry.states)]
        return {
            "card_id": str(card.id),
            "note_id": str(card.nid),
            "question": card.question(),
            "answer": card.answer(),
            "buttons": dict(zip(_BUTTON_ORDER, labels)),
            "review_token": _encode_states(entry.states),
        }


@router.post("/answer")
def answer(body: Answer, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    if body.rating not in _RATINGS:
        raise HTTPException(status_code=422, detail=f"rating must be one of {list(_RATINGS)}")
    states = _decode_states(body.review_token)
    cid = parse_id(body.card_id)
    with handle.locked() as col:
        card = col.get_card(cid)
        card.start_timer()  # required headless before build_answer (see exp 01)
        ans = col.sched.build_answer(card=card, states=states, rating=_RATINGS[body.rating])
        if body.time_taken_ms is not None:
            ans.milliseconds_taken = body.time_taken_ms
        return mutation(col.sched.answer_card(ans))


@router.post("/grade-now")
def grade_now(body: GradeNow, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    """Grade cards without showing them (Anki's Grade Now): one revlog row per card, stamped
    now, and the card rescheduled as an ordinary answer with `rating` would — new cards
    leave the new state, FSRS (when enabled) gives the card a memory state. Works whatever
    the deck's daily limits are (a 0/0 preset included). 404 for an unknown card (nothing
    is graded), 422 for an unknown rating.

    Suspended cards stay suspended. The backend's grade_now UNSUSPENDS a suspended card
    (anki 25.09.4 and 26.09.3: queue -1 becomes learning/review), so the cards that were suspended
    before are re-suspended afterwards; the envelope's flags are the union of both ops.
    A buried card is NOT re-buried: grade_now unburies it (verified, queue -3 becomes 1)
    and only suspension is restored here."""
    if body.rating not in _RATINGS:
        raise HTTPException(status_code=422, detail=f"rating must be one of {list(_RATINGS)}")
    cids = parse_ids(body.card_ids)
    with handle.locked() as col:
        queues = dict(col.db.all(f"select id, queue from cards where id in {ids2str(cids)}"))
        missing = next((cid for cid in cids if cid not in queues), None)
        if missing is not None:
            raise HTTPException(status_code=404, detail=f"card {missing} not found")
        suspended = [cid for cid, queue in queues.items() if queue == QUEUE_TYPE_SUSPENDED]
        changes = col._backend.grade_now(card_ids=cids, rating=_RATINGS[body.rating])
        if suspended:
            resuspended = col.sched.suspend_cards(suspended).changes
            for name in changes.DESCRIPTOR.fields_by_name:
                setattr(changes, name, getattr(changes, name) or getattr(resuspended, name))
        return mutation(changes)


@router.post("/set-due-date")
def set_due_date(body: SetDueDate, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    """Anki's Set Due Date. `keep_mtime` keeps the cards' mtime (see anki_api.keep_mtime), so an answer made on
    an unsynced device wins the sync over the reschedule; the MANUAL revlog row Anki writes for it syncs either way."""
    cids = parse_ids(body.card_ids)
    with handle.locked() as col:
        op = lambda: col.sched.set_due_date(cids, body.days)  # noqa: E731
        return mutation(keeping_mtime(col, cids, op) if body.keep_mtime else op())
