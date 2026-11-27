"""Run one of Anki's card operations and put the named cards' mtimes back afterwards.

Every Anki card operation stamps the cards it touches with the current mtime (rslib `update_card_inner`), and
sync merges a card row by mtime (rslib `add_or_update_card_if_newer`: a row pending sync on the receiving side is
replaced only by a newer one). So a write made here after a learner changed the same card on an unsynced device
(answered it, flagged it, suspended it) replaces that change when the device syncs. Keeping the mtime makes the
device's change, which is newer than the card's last change here, win on both sides, while a device that did not
touch the card still takes the write, since its row is not pending sync. The operation itself is Anki's, unchanged;
its usn (-1) is left as it set it, so the write syncs. Measured with two clients on a test account.

The mtime written back is one second BEFORE the card's own (`STEP_BACK`). Anki's set-flag changes a card row
without moving its mtime, so a flag set on an unsynced device leaves that row at the old mtime; an mtime kept equal
ties with it, and on a tie neither side replaces the other's pending row: measured, the device kept its flagged
row, the server and the writer kept the write, and the clients disagreed afterwards. One second back makes every
device change, which is never older than the card's last mtime, strictly newer.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TypeVar

from anki.utils import ids2str

T = TypeVar("T")

STEP_BACK = 1
"""Seconds the written mtime is set before the card's own, so that a device change that kept it wins."""


def keeping_mtime(col, card_ids: Sequence[int], op: Callable[[], T]) -> T:
    """`op()`, then each of `card_ids`' mtime (`cards.mod`) set to `STEP_BACK` seconds before what it was, in one
    more transaction (which, like every `col.db.transact`, bumps `col.mod`). The caller holds the collection lock,
    so nothing else writes between the two."""
    mods = col.db.all(f"select mod - {STEP_BACK}, id from cards where id in {ids2str(list(card_ids))}")
    out = op()
    col.db.transact(lambda: col.db.executemany("update cards set mod = ? where id = ?", mods))
    return out
