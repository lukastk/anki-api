"""POST /cards/actions/set-new-positions: place new cards at exact positions WITHOUT touching their mtime.

Anki's own reposition (`sort_cards_inner` -> `update_card_inner`) stamps every named card's mtime with
now. Sync merges a card row by mtime (rslib `add_or_update_card_if_newer`: an incoming row replaces a
local row that is pending sync only when the incoming mtime is newer), so a reposition written on one
client after a learner answered the same card offline on another replaces that answer when the other
client syncs. Keeping the mtime makes the answer, which is newer than the card's last real change,
win; a card nobody else touched still takes the new position, because a row that is not pending sync
is always replaced.
"""
from __future__ import annotations

import time


def _new_cards(api, n: int, deck: str = "P") -> list[str]:
    return [api.make_note(deck=deck, front=f"q{i}")["card_ids"][0] for i in range(n)]


def _view(api, cid: str) -> dict:
    return api.get(f"/cards/{cid}").json()


def test_positions_are_written_exactly_and_mtime_is_kept_while_usn_marks_it_for_sync(api):
    cids = _new_cards(api, 3)
    before = {cid: _view(api, cid) for cid in cids}
    col_mod = int(api.get("/collection").json()["modified"])
    time.sleep(1.1)  # card mtime is in seconds: a stamped mtime would differ
    out = api.post("/cards/actions/set-new-positions", json={
        "positions": [{"card_id": cids[0], "position": 30}, {"card_id": cids[1], "position": 10}],
    })
    assert out.status_code == 200, out.text
    assert out.json() == {"written": 2, "unchanged": 0}
    after = {cid: _view(api, cid) for cid in cids}
    assert (after[cids[0]]["due"], after[cids[1]]["due"]) == (30, 10)
    assert after[cids[2]] == before[cids[2]]  # a card not named is untouched
    for cid in cids[:2]:
        # the point of the route: never newer than before, and one second older, so that a change on a device
        # that does not move the mtime (Anki's set-flag) still wins rather than tying
        assert after[cid]["mtime"] == before[cid]["mtime"] - 1
        assert after[cid]["usn"] == -1  # and it still syncs
    assert int(api.get("/collection").json()["modified"]) > col_mod  # the collection is marked modified


def test_a_card_already_at_its_position_is_not_written(api):
    (cid,) = _new_cards(api, 1)
    due = _view(api, cid)["due"]
    out = api.post("/cards/actions/set-new-positions", json={"positions": [{"card_id": cid, "position": due}]})
    assert out.json() == {"written": 0, "unchanged": 1}


def test_a_suspended_new_card_can_be_placed_and_stays_suspended(api):
    (cid,) = _new_cards(api, 1)
    api.post("/cards/actions/suspend", json={"card_ids": [cid]})
    api.post("/cards/actions/set-new-positions", json={"positions": [{"card_id": cid, "position": 7}]})
    view = _view(api, cid)
    assert (view["due"], view["queue"]) == (7, -1)


def test_refusals_write_nothing(api):
    (studied,) = _new_cards(api, 1)
    nxt = api.get("/review/next", params={"deck": "P"}).json()
    assert nxt["card_id"] == studied
    api.post("/review/answer", json={"card_id": studied, "rating": "good", "review_token": nxt["review_token"]})
    (new,) = _new_cards(api, 1)
    due = _view(api, new)["due"]

    def refused(positions, code):
        r = api.post("/cards/actions/set-new-positions", json={"positions": positions})
        assert r.status_code == code, r.text
        assert _view(api, new)["due"] == due

    refused([{"card_id": new, "position": 5}, {"card_id": studied, "position": 6}], 409)  # not a new card
    refused([{"card_id": new, "position": 5}, {"card_id": "999999999", "position": 6}], 404)
    refused([{"card_id": new, "position": 5}, {"card_id": new, "position": 6}], 422)  # named twice
    refused([{"card_id": new, "position": -1}], 422)


def test_an_empty_request_is_a_no_op(api):
    assert api.post("/cards/actions/set-new-positions", json={"positions": []}).json() == {"written": 0, "unchanged": 0}


def test_the_control_anki_s_own_reposition_stamps_the_mtime(api):
    """Why the route exists: the same placement through Anki's reposition moves the mtime."""
    (cid,) = _new_cards(api, 1)
    mtime = _view(api, cid)["mtime"]
    time.sleep(1.1)  # card mtime is in seconds
    api.post("/cards/actions/reposition", json={"card_ids": [cid], "starting_from": 40})
    view = _view(api, cid)
    assert view["due"] == 40 and view["mtime"] > mtime
