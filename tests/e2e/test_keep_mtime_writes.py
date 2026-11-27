"""`keep_mtime` on the card-row writes a scheduler makes on cards a learner studies: Set Due Date, customData
(set and clear), suspend and unsuspend.

Each of Anki's own operations stamps the card's mtime, and sync merges a card row by mtime (rslib
`add_or_update_card_if_newer`), so the write, made after the learner answered (or otherwise changed) the card on an
unsynced device, replaces that change when the device syncs. With `keep_mtime` the operation is Anki's own, unchanged,
and the cards' mtimes are put back afterwards in the same lock: the device's change is newer and wins; a device that
did not touch the card takes the write. usn stays -1, so the write syncs.
"""
from __future__ import annotations

import time

import pytest


def _card(api, deck: str, *, review: bool = False) -> str:
    cid = api.make_note(deck=deck, front=f"{deck}-{time.time_ns()}")["card_ids"][0]
    if review:
        api.post("/review/grade-now", json={"card_ids": [cid], "rating": "easy"})
    return cid


def _view(api, cid: str) -> dict:
    return api.get(f"/cards/{cid}").json()


WRITES = {
    "set-due-date": (True, lambda api, cid, keep: api.post(
        "/review/set-due-date", json={"card_ids": [cid], "days": "40", **keep})),
    "set-custom-data": (False, lambda api, cid, keep: api.put(
        f"/cards/{cid}/custom-data", json={"custom_data": '{"t":"0"}', **keep})),
    "clear-custom-data": (False, lambda api, cid, keep: api.delete(
        f"/cards/{cid}/custom-data", params={"keep_mtime": "true"} if keep else None)),
    "suspend": (False, lambda api, cid, keep: api.post("/cards/actions/suspend", json={"card_ids": [cid], **keep})),
    "unsuspend": (False, lambda api, cid, keep: api.post("/cards/actions/unsuspend", json={"card_ids": [cid], **keep})),
}
EFFECT = {  # (view before, view after) -> the write took effect
    "set-due-date": lambda b, a: a["due"] != b["due"] and a["queue"] == 2,
    "set-custom-data": lambda b, a: a["custom_data"] == '{"t":"0"}',
    "clear-custom-data": lambda b, a: a["custom_data"] == "",
    "suspend": lambda b, a: a["queue"] == -1,
    "unsuspend": lambda b, a: a["queue"] == 0,
}


@pytest.mark.parametrize("name", list(WRITES))
def test_keep_mtime_applies_ankis_write_and_keeps_the_mtime_while_the_default_stamps_it(api, name):
    review, write = WRITES[name]
    kept, stamped = _card(api, "K", review=review), _card(api, "S", review=review)
    for cid in (kept, stamped):
        if name == "clear-custom-data":
            api.put(f"/cards/{cid}/custom-data", json={"custom_data": '{"t":"1"}'})
        if name == "unsuspend":
            api.post("/cards/actions/suspend", json={"card_ids": [cid]})
    before = {cid: _view(api, cid) for cid in (kept, stamped)}
    time.sleep(1.1)  # card mtime is in seconds: a stamped mtime differs
    assert write(api, kept, {"keep_mtime": True}).status_code == 200
    assert write(api, stamped, {}).status_code == 200
    after = {cid: _view(api, cid) for cid in (kept, stamped)}
    assert EFFECT[name](before[kept], after[kept]) and EFFECT[name](before[stamped], after[stamped])
    if name == "set-due-date":
        assert after[kept]["due"] == after[stamped]["due"]  # the same reschedule either way
    # one second before the card's own mtime: a device change that does not move the mtime (Anki's set-flag)
    # must still be newer, or the two sides tie and each keeps its own row
    assert after[kept]["mtime"] == before[kept]["mtime"] - 1 and after[kept]["usn"] == -1
    assert after[stamped]["mtime"] > before[stamped]["mtime"]  # the control: Anki's own op stamps it


def test_ankis_set_flag_leaves_the_mtime(api):
    """Why a kept mtime steps back one second: Anki's set-flag changes the card row and its usn but not its
    mtime, so an mtime kept equal would tie with a flag set on an unsynced device, and on a tie each side keeps
    its own row (measured with two clients on the test account: the clients disagreed afterwards)."""
    cid = _card(api, "F")
    before = _view(api, cid)
    time.sleep(1.1)
    api.post("/cards/actions/set-flag", json={"card_ids": [cid], "flag": 3})
    after = _view(api, cid)
    assert (after["flag"], after["usn"], after["mtime"]) == (3, -1, before["mtime"])


def test_keep_mtime_restores_only_the_named_cards(api):
    named, other = _card(api, "N", review=True), _card(api, "O", review=True)
    named_before, other_before = _view(api, named), _view(api, other)
    time.sleep(1.1)
    r = api.post("/review/set-due-date", json={"card_ids": [named], "days": "40", "keep_mtime": True})
    assert r.status_code == 200, r.text
    named_after = _view(api, named)
    assert named_after["due"] != named_before["due"] and named_after["mtime"] == named_before["mtime"] - 1
    assert _view(api, other) == other_before
