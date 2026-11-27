"""Card endpoints [core]: get a card, and bulk actions (suspend/bury/set-deck/set-flag)
on a card-id selection. Card info is `GET /stats/card/{id}` (structured)."""

from __future__ import annotations

import json

from anki.utils import ids2str
from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from ..collection_handle import CollectionHandle
from ..deps import get_handle
from ..ids import parse_id, parse_ids
from ..keep_mtime import STEP_BACK, keeping_mtime
from ..schemas.common import Mutation, RequestModel, mutation

router = APIRouter(prefix="/cards", tags=["cards"])


class CardIds(RequestModel):
    card_ids: list[str]


KEEP_MTIME_DOC = ("keep the cards' mtime (see anki_api.keep_mtime): a change made to the card on an unsynced "
                  "device stays newer and wins the sync; usn is still -1, so the write syncs")


class SuspendCards(CardIds):
    keep_mtime: bool = Field(default=False, description=KEEP_MTIME_DOC)


class SetDeck(CardIds):
    deck_id: str


class SetFlag(CardIds):
    flag: int = Field(ge=0, le=7, description="0 clears the flag; 1-7 are the colored flags")


class Forget(CardIds):
    restore_position: bool = False
    reset_counts: bool = False


class RepositionNew(CardIds):
    starting_from: int = 0
    step_size: int = 1
    randomize: bool = False
    shift_existing: bool = False


class NewPosition(RequestModel):
    card_id: str
    position: int = Field(ge=0, le=2_147_483_647, description="the new card's due (its new-queue position)")


class SetNewPositions(RequestModel):
    positions: list[NewPosition]


class PatchCard(RequestModel):
    interval: int | None = Field(default=None, ge=0, description="interval in days (ivl)")
    factor: int | None = Field(default=None, ge=0, description="ease per-mille, e.g. 2500")
    reps: int | None = Field(default=None, ge=0)
    lapses: int | None = Field(default=None, ge=0)


class CustomData(RequestModel):
    custom_data: str = Field(description="a JSON object as a string; keys <= 8 bytes, whole string <= 100 bytes")
    keep_mtime: bool = Field(default=False, description=KEEP_MTIME_DOC)


CUSTOM_DATA_MAX_BYTES = 100
CUSTOM_DATA_MAX_KEY_BYTES = 8
"""Anki's limits on a card's customData (rslib/src/storage/card/data.rs)."""


REVLOG_BOUNDS_CHUNK = 5000
"""Card ids per `revlog` query in `_review_bounds`. The ids are inlined into the SQL
(`ids2str`, as Anki's own code does), so SQLite's bound-variable limit is not in play; the
chunk only keeps one statement's text bounded for a very large selection."""


def _review_bounds(col, cids: list[int]) -> dict[int, tuple[int, int]]:
    """card id → (first, latest) RATED revlog entry time in epoch SECONDS, for every card in
    `cids` that has a rated revlog row — one grouped query per chunk of ids, never a query
    per card.

    The numbers are the ones `GET /v1/stats/card/{id}` (`Collection.card_stats_data`)
    reports as `first_review` / `latest_review`, so a caller can check one against the
    other: revlog ids are milliseconds, floored to seconds, over the rows that carry a
    rating (`ease` > 0). That is Anki 26's rule (verified on anki 26.09.3 with raw rows of
    every type: a row counts exactly when its ease is non-zero, whatever its `type`), so the
    MANUAL rows set-due-date and forget write (type 4, ease 0) do not count: a card that was
    only ever rescheduled has null bounds, and a manual row before or after an answer moves
    neither bound. Anki 25 counted every row, manual ones included. A caller that needs
    the unrated rows reads `GET /v1/revlog` (they come back with type 4)."""
    out: dict[int, tuple[int, int]] = {}
    for start in range(0, len(cids), REVLOG_BOUNDS_CHUNK):
        chunk = cids[start:start + REVLOG_BOUNDS_CHUNK]
        rows = col.db.all(f"select cid, min(id) / 1000, max(id) / 1000 from revlog where cid in {ids2str(chunk)} and ease > 0 group by cid")
        for cid, first, latest in rows:
            out[cid] = (first, latest)
    return out


def _card_view(card, review_bounds: tuple[int, int] | None) -> dict:
    """One card's view. `review_bounds` is `_review_bounds(...)` for this card, or None when
    it has no rated revlog row, in which case `first_review` and `latest_review` are null."""
    first_review, latest_review = review_bounds if review_bounds is not None else (None, None)
    return {
        "id": str(card.id),
        "note_id": str(card.nid),
        "deck_id": str(card.did),
        "ord": card.ord,
        "queue": card.queue,
        "type": card.type,
        "due": card.due,
        "mtime": card.mod,
        "usn": card.usn,
        "interval": card.ivl,
        "factor": card.factor,
        "reps": card.reps,
        "lapses": card.lapses,
        "flag": card.user_flag(),
        "first_review": first_review,
        "latest_review": latest_review,
        "custom_data": card.custom_data,
        "memory_state": (
            {"stability": card.memory_state.stability, "difficulty": card.memory_state.difficulty}
            if card.memory_state is not None else None
        ),
        "desired_retention": card.desired_retention,
        "question": card.question(),
        "answer": card.answer(),
    }


@router.post("/views")
def card_views(body: CardIds, handle: CollectionHandle = Depends(get_handle)) -> list[dict]:
    """Bulk card views for a card-id selection, with each card's first_review/latest_review (epoch seconds, null when never reviewed).

    Avoids N round-trips — e.g. when snapshotting scheduling state for a whole search, or
    when replaying the order a learner met a deck's cards: `first_review` and
    `latest_review` are the same numbers `GET /v1/stats/card/{id}` reports (rated revlog
    rows only, MANUAL rows excluded as Anki 26 excludes them; see `_review_bounds`), computed for the whole selection with one grouped
    query against the revlog rather than one stats call per card."""
    with handle.locked() as col:
        cids = parse_ids(body.card_ids)
        bounds = _review_bounds(col, cids)
        return [_card_view(col.get_card(cid), bounds.get(cid)) for cid in cids]


@router.get("/{card_id}")
def get_card(card_id: str, handle: CollectionHandle = Depends(get_handle)) -> dict:
    """One card's view — the same shape as an element of POST /cards/views, first_review/latest_review included."""
    cid = parse_id(card_id)
    with handle.locked() as col:
        return _card_view(col.get_card(cid), _review_bounds(col, [cid]).get(cid))


@router.patch("/{card_id}")
def patch_card(card_id: str, body: PatchCard, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    """Write scheduling columns directly (mutate-then-update_card). Meant for
    restoring scheduling onto recreated cards; an incremental (non-schema) change.
    `due`/`queue`/`type` are deliberately NOT writable here — use
    /review/set-due-date, which converts state safely."""
    cid = parse_id(card_id)
    with handle.locked() as col:
        card = col.get_card(cid)
        if body.interval is not None:
            card.ivl = body.interval
        if body.factor is not None:
            card.factor = body.factor
        if body.reps is not None:
            card.reps = body.reps
        if body.lapses is not None:
            card.lapses = body.lapses
        return mutation(col.update_card(card))


def _validate_custom_data(value: str) -> None:
    """422 unless `value` is what Anki accepts as customData: a JSON object, each top-level
    key at most 8 bytes, the whole string at most 100 bytes (UTF-8)."""
    if len(value.encode()) > CUSTOM_DATA_MAX_BYTES:
        raise HTTPException(status_code=422, detail=f"custom_data is over {CUSTOM_DATA_MAX_BYTES} bytes")
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=422, detail=f"custom_data is not JSON: {e}")
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=422, detail="custom_data must be a JSON object")
    long_keys = [k for k in parsed if len(k.encode()) > CUSTOM_DATA_MAX_KEY_BYTES]
    if long_keys:
        raise HTTPException(status_code=422, detail=f"custom_data keys over {CUSTOM_DATA_MAX_KEY_BYTES} bytes: {long_keys}")


def _write_custom_data(handle: CollectionHandle, card_id: str, value: str, *, keep_mtime: bool = False) -> Mutation:
    cid = parse_id(card_id)
    with handle.locked() as col:
        card = col.get_card(cid)
        card.custom_data = value
        if keep_mtime:
            return mutation(keeping_mtime(col, [cid], lambda: col.update_card(card)))
        return mutation(col.update_card(card))


@router.put("/{card_id}/custom-data")
def set_custom_data(card_id: str, body: CustomData, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    """Replace the card's customData (the per-card JSON that custom schedulers read as `customData`). 422 outside Anki's limits."""
    _validate_custom_data(body.custom_data)
    return _write_custom_data(handle, card_id, body.custom_data, keep_mtime=body.keep_mtime)


@router.delete("/{card_id}/custom-data")
def clear_custom_data(card_id: str, keep_mtime: bool = False,
                      handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    """Clear the card's customData. `?keep_mtime=true` keeps the card's mtime (see anki_api.keep_mtime)."""
    return _write_custom_data(handle, card_id, "", keep_mtime=keep_mtime)


@router.post("/actions/suspend")
def suspend(body: SuspendCards, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    """Suspend cards; `keep_mtime` keeps their mtime (see anki_api.keep_mtime)."""
    cids = parse_ids(body.card_ids)
    with handle.locked() as col:
        op = lambda: col.sched.suspend_cards(cids)  # noqa: E731
        out = keeping_mtime(col, cids, op) if body.keep_mtime else op()
        return mutation(out.changes, count=out.count)


@router.post("/actions/unsuspend")
def unsuspend(body: SuspendCards, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    """Unsuspend cards; `keep_mtime` keeps their mtime (see anki_api.keep_mtime)."""
    cids = parse_ids(body.card_ids)
    with handle.locked() as col:
        op = lambda: col.sched.unsuspend_cards(cids)  # noqa: E731
        return mutation(keeping_mtime(col, cids, op) if body.keep_mtime else op())


@router.post("/actions/bury")
def bury(body: CardIds, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    with handle.locked() as col:
        out = col.sched.bury_cards(parse_ids(body.card_ids))
        return mutation(out.changes, count=out.count)


@router.post("/actions/unbury")
def unbury(body: CardIds, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    with handle.locked() as col:
        return mutation(col.sched.unbury_cards(parse_ids(body.card_ids)))


@router.post("/actions/restore-buried-and-suspended")
def restore_buried_and_suspended(body: CardIds, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    """Clear both buried and suspended states for a selection in one undoable op."""
    with handle.locked() as col:
        return mutation(col._backend.restore_buried_and_suspended_cards(parse_ids(body.card_ids)))


@router.post("/actions/forget")
def forget(body: Forget, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    """Reset cards to the 'new' state (clears scheduling history)."""
    with handle.locked() as col:
        return mutation(col.sched.schedule_cards_as_new(
            parse_ids(body.card_ids),
            restore_position=body.restore_position,
            reset_counts=body.reset_counts,
        ))


@router.post("/actions/reposition")
def reposition(body: RepositionNew, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    """Reposition new cards' due order (only affects cards in the new queue)."""
    with handle.locked() as col:
        out = col.sched.reposition_new_cards(
            parse_ids(body.card_ids), body.starting_from, body.step_size,
            body.randomize, body.shift_existing,
        )
        return mutation(out.changes, count=out.count)


@router.post("/actions/set-new-positions")
def set_new_positions(body: SetNewPositions, handle: CollectionHandle = Depends(get_handle)) -> dict:
    """Place new cards at exact new-queue positions, keeping each card's mtime.

    `/cards/actions/reposition` is Anki's own operation, and it stamps every card it names
    with the current mtime (rslib `sort_cards_inner` -> `update_card_inner`). A sync merges
    a card row by mtime: a row pending sync on the receiving side is replaced only by a
    newer one (rslib `add_or_update_card_if_newer`). So if a learner answers a new card
    offline on a device and a reposition is then written for it here, the reposition's
    newer row replaces the answer when the device syncs, and the card comes back new.

    This route writes `due` and `usn = col.usn()` (so the change syncs) and sets `mod` one
    second before what it was (`anki_api.keep_mtime.STEP_BACK`: Anki's set-flag keeps a card's
    mtime, so a flag set on an unsynced device would otherwise tie with this write, and on a
    tie each side keeps its own row). Against a device that answered the card, the answer's mtime is newer and it
    wins on both sides; against a device that did not touch the card, the row is not
    pending there and the new position is taken as with any change.

    Every named card must exist (404) and be a new card, `type` 0 (409); a suspended or
    buried new card is placed and keeps its queue. A card named twice is 422. All or
    nothing: everything is checked before anything is written. A card already at its
    position is not written. The write runs in `col.db.transact`, which bumps `col.mod`
    (see `POST /revlog`); like that route it is not undoable."""
    wanted: dict[int, int] = {}
    for entry in body.positions:
        cid = parse_id(entry.card_id)
        if cid in wanted:
            raise HTTPException(status_code=422, detail=f"card {cid} is named more than once")
        wanted[cid] = entry.position
    if not wanted:
        return {"written": 0, "unchanged": 0}
    with handle.locked() as col:
        rows = {cid: (ctype, due) for cid, ctype, due in col.db.all(
            f"select id, type, due from cards where id in {ids2str(list(wanted))}",
        )}
        missing = next((cid for cid in wanted if cid not in rows), None)
        if missing is not None:
            raise HTTPException(status_code=404, detail=f"card {missing} not found")
        studied = [cid for cid in wanted if rows[cid][0] != 0]
        if studied:
            raise HTTPException(
                status_code=409, detail=f"not new card(s): {', '.join(map(str, studied))}",
            )
        usn = col.usn()
        writes = [(pos, usn, cid) for cid, pos in wanted.items() if rows[cid][1] != pos]
        if writes:
            col.db.transact(lambda: col.db.executemany(
                f"update cards set due = ?, usn = ?, mod = mod - {STEP_BACK} where id = ?", writes,
            ))
    return {"written": len(writes), "unchanged": len(wanted) - len(writes)}


@router.post("/actions/set-deck")
def set_deck(body: SetDeck, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    with handle.locked() as col:
        out = col.set_deck(parse_ids(body.card_ids), parse_id(body.deck_id))
        return mutation(out.changes, count=out.count)


@router.post("/actions/set-flag")
def set_flag(body: SetFlag, handle: CollectionHandle = Depends(get_handle)) -> Mutation:
    with handle.locked() as col:
        out = col.set_user_flag_for_cards(body.flag, parse_ids(body.card_ids))
        return mutation(out.changes, count=out.count)
