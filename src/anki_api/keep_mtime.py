"""Run one of Anki's card operations and put the named cards' mtimes back afterwards.

Every Anki card operation stamps the cards it touches with the current mtime (rslib `update_card_inner`), and
sync merges a card row by mtime (rslib `add_or_update_card_if_newer`: a row pending sync on the receiving side is
replaced only by a newer one). So a write made here after a learner changed the same card on an unsynced device
(answered it, flagged it, suspended it) replaces that change when the device syncs. Keeping the mtime makes the
device's change, which is newer than the card's last change here, win on both sides, while a device that did not
touch the card still takes the write, since its row is not pending sync. The operation itself is Anki's, unchanged;
its usn (-1) is left as it set it, so the write syncs. Measured with two clients on a test account.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TypeVar

from anki.utils import ids2str

T = TypeVar("T")


def keeping_mtime(col, card_ids: Sequence[int], op: Callable[[], T]) -> T:
    """`op()`, then each of `card_ids`' mtime (`cards.mod`) as it was before, in one more transaction (which,
    like every `col.db.transact`, bumps `col.mod`). The caller holds the collection lock, so nothing else writes
    between the two."""
    mods = col.db.all(f"select mod, id from cards where id in {ids2str(list(card_ids))}")
    out = op()
    col.db.transact(lambda: col.db.executemany("update cards set mod = ? where id = ?", mods))
    return out
