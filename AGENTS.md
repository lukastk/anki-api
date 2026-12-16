# anki-api — agent guide

Guidance for working in this repo. See `README.md` for user-facing docs and
`docs/ENDPOINTS.md` for the full endpoint list.

## What this is

A headless REST API (FastAPI) wrapping the `anki` PyPI package's `Collection` —
the Anki Rust backend via pylib/rsbridge, **no Qt/GUI**. It exposes Anki's full
feature set over HTTP so a custom UI can use it as a backend. ~140 endpoints
across 22 router modules; full feature parity with Anki.

## Commands

```sh
uv sync                       # install (anki>=26.9,<27; Python >=3.10,<3.13; uv picks 3.12)
uv run anki-api               # run server (needs ANKI_API_COLLECTION env)
uv run pytest                 # full suite (unit + e2e, in-process via TestClient)
uv run pytest tests/unit      # fast unit tests
uv run pytest tests/e2e/test_<domain>.py   # one domain
# real over-the-wire smoke:
ANKI_API_COLLECTION=$(mktemp -d)/c.anki2 ANKI_API_PORT=8799 uv run anki-api &
BASE=http://127.0.0.1:8799 uv run python tests/smoke.py
```

`ANKI_API_COLLECTION` is required (path to a `.anki2`, created if absent).
Others: `ANKI_API_HOST`, `ANKI_API_PORT`, `ANKI_API_V3_SCHEDULER`, `ANKI_API_LANG`,
`ANKI_API_CORS_ORIGINS` (JSON array of exact trusted origins; unset = no CORS; an
invalid value fails at startup).
Sync (all optional, see `config.py`): `ANKI_API_SYNC_AUTH_PATH` (persisted auth
token; defaults next to the collection), `ANKI_API_SYNC_USERNAME`,
`ANKI_API_SYNC_PASSWORD`, `ANKI_API_SYNC_ENDPOINT` (self-hosted sync server; unset
→ AnkiWeb), `ANKI_API_AUTOSYNC_INTERVAL` (seconds between background syncs; `0`
disables), `ANKI_API_AUTOSYNC_FULL` (`off` default / `download` — the loop's policy
for a *required* full sync; `download` auto-adopts the server only when this
collection has no un-synced schema change, and never auto-uploads; for
downstream-replica deployments), `ANKI_API_AUTOSYNC_NOTIFY_CMD` (best-effort
`<cmd> <title> <body>` notifier on auto-resolve / blocked).

## Deployment

`~/mysetup/anki-api` on mymain is the **production** checkout: myrig's `anki_api`
target runs it under supervisor on `127.0.0.1:8765` (`tailscale serve`d to the
tailnet) against the real collection at
`~/.local/share/anki-api/collection.anki2`, which syncs to AnkiWeb. Develop in the
dev box `~/dev/20260609_o0n4q2__anki-api`. Never point tests at the production
collection. Restarts and dependency bumps of the deployed service need Lukas's
approval.

## Architecture & invariants (do not break these)

- **Single owner / single writer.** The backend takes an exclusive file lock, so
  one process owns one collection. `CollectionHandle` (`collection_handle.py`)
  holds the one open `Collection` + a `threading.RLock`. Access it ONLY via
  `with handle.locked() as col:` — this serializes everything. Get the handle in
  a router with `handle: CollectionHandle = Depends(get_handle)`.
- **Endpoints are sync `def`, not `async`.** FastAPI runs them in a threadpool;
  the lock is the whole concurrency story. Don't make routes `async`.
- **IDs are strings in JSON** (Anki's 64-bit ids exceed JS safe int). Parse with
  `ids.parse_id` / `parse_ids`; serialize with `str(...)`. Never return raw ints.
- **Every request model inherits `schemas.common.RequestModel`** (`extra="forbid"`),
  nested ones included, so an undeclared key is a 422 rather than silently a different
  request. `tests/unit/test_request_models.py` walks the OpenAPI schema and fails for a
  model that does not; a body typed `dict[str, Any]` must be checked by its handler
  against the stored shape (see `_deep_merge` in deck_presets) and listed there.
- **Mutating endpoints return the OpChanges envelope** via
  `schemas.common.mutation(op_changes_result, id=?, count=?)`. The `changes`
  flags tell a reactive UI what to refresh. For `OpChangesWithCount` pass
  `count=out.count` and use `out.changes`; for `OpChangesWithId` use `out.id`.
- **Don't force full syncs.** Operations that would mark the schema modified (a
  one-way full sync) are designed to keep it unchanged (e.g. `POST /v1/notetypes`
  builds the notetype in one schema-neutral operation), are refused on a synced
  collection (`DELETE /v1/deck-presets/{id}`), or, where the change is inherent
  (`notetypes/actions/change-mapped`), report `schema_modified` and
  `full_sync_required` read from the collection. The one exception is
  `POST /v1/deck-presets/{id}/delete-unused-for-full-sync`, a separate route that
  deletes an unused preset only when the collection already has an unsynced schema
  change; it never bypasses the ordinary DELETE guard.
- **Card writes keep mtime so offline answers win sync.** Sync merges card rows by
  mtime, and every Anki card operation stamps the current time, so a write here would
  replace a change (e.g. an answer) made on a device that has not synced yet.
  `keep_mtime.keeping_mtime` runs the operation and then sets each card's mtime one
  second before its old value (`STEP_BACK`). Suspend/unsuspend, custom-data and
  set-due-date take an opt-in `keep_mtime`; `/cards/actions/set-new-positions` always
  keeps it. Don't drop this from those routes.
- **Errors are loud.** `errors.py` maps `anki.errors.*` to specific HTTP codes;
  unrecognised backend errors become a 500. NEVER add silent fallbacks that mask
  bugs (e.g. returning a default for a missing id) — raise `HTTPException(404)`.
  Watch for anki methods that silently return a default (e.g. `decks.get_config`
  returns the Default preset for an unknown id — detect by id mismatch and 404).

## Layout

`src/anki_api/`: `app.py` (factory + lifespan, router registration),
`__main__.py` (CLI entry point — `uvicorn.run` on `ANKI_API_HOST`/`ANKI_API_PORT`),
`collection_handle.py`, `config.py`, `deps.py` (`get_handle` dependency),
`errors.py`, `ids.py`, `keep_mtime.py` (`keeping_mtime`, see invariants), `schemas/common.py` (OpChanges + Mutation), and one file
per domain in `routers/`. Tests mirror under `tests/unit` and `tests/e2e` — mostly
one `test_<domain>.py` per domain, plus cross-cutting suites (`test_failure_paths.py`,
`test_card_actions_extra.py`); `tests/conftest.py` has the `api`/`handle`/`settings`
fixtures and a `V1Client` wrapper.

## Adding a domain/endpoint (tests-first)

1. **Introspect the real `anki` API first** — read the installed package under
   `.venv/lib/python*/site-packages/anki/` (esp. `_backend_generated.py` for the
   full backend surface) or run `uv run python -c "..."`. Never invent method
   names; ground every call in what's actually there.
2. Write the test in `tests/e2e/test_<domain>.py` (success + failure paths). **Assert on
   the RESULT, not on the status code or the shape**: read the export back and count what
   is in it, re-GET the thing a mutation changed, and make the fixture hold something the
   request must NOT return (a second deck, an unsorted order) — `status_code == 200` and
   "starts with `PK`" stayed true while every scoped export returned the whole collection.
3. Implement `routers/<domain>.py` (the `with handle.locked()` + `mutation()`
   patterns above), register it in `app.py`'s import + `include_router` loop.
   Put literal routes (e.g. `/stock`, `/change-info`) BEFORE `/{id}` routes.
4. Run `uv run pytest tests/e2e/test_<domain>.py`, then the full suite.
5. After changing routes, update `docs/ENDPOINTS.md` by hand. There is no generator
   checked into this repo — an earlier version of this step pointed at an inline
   script that only ever existed inside one commit's diff, so it could not be run.
6. Commit messages are written as a **prompt** to recreate the work.

## Gotchas learned during the build

- Review answers need `card.start_timer()` before `build_answer`; `/review/next`
  hands out an opaque base64 `review_token` (serialized `SchedulingStates`) that
  `/review/answer` decodes (avoids a queue-shift race).
- Some "flag" proto fields are `Empty` presence markers, not bools — e.g.
  `ExportLimit.whole_collection` needs `.SetInParent()`.
- `find_dupes`/`strip_html_media` need the process-global i18n initialised;
  `CollectionHandle.__init__` calls `anki.lang.set_lang(...)`.
- Field/template/notetype edits are in-memory mutators (`add_field`, etc.) — then
  persist with `col.models.update_dict(notetype)`.
- Image Occlusion `occlusions` is a cloze string:
  `{{c1::image-occlusion:rect:left=..:top=..:width=..:height=..}}`.
- **Some pylib methods dispatch on the argument's TYPE and have a permissive `else`**, so
  the wrong shape is not an error — it is silently a different request. The export limit
  goes through `anki.collection.pb_export_limit`, which takes Anki's wrapper dataclasses
  (`DeckIdLimit` / `NoteIdsLimit` / `CardIdsLimit`, or `None`) and turns ANYTHING else,
  including a correct `ExportLimit` protobuf, into "whole collection" (every scoped export
  returned the entire collection until 2026-10-01). `find_cards`/`find_notes` go through
  `_build_sort_mode`, which prints "is not a valid sort order" and searches unsorted for a
  non-sortable column. Before handing a value to a `Collection` method, read the method:
  if it re-wraps its argument, pass what the wrapper dispatches on.
- **Anki accepts ids and names that do not exist** more often than it rejects them:
  `decks.id(name)` CREATES the deck, `decks.remove`/`models.remove` no-op, the exporters
  skip unknown note/card ids, the CSV importer creates a deck NAMED after an unknown deck
  id, `set_config_id_for_deck_dict` stores a dangling preset id. Check existence first and
  404 (see `_build_limit`, `preset_or_404`, `_select_deck`).
- **`grade_now` unsuspends and unburies** (anki 25.09.4 and 26.09.3: queue -1/-3 becomes learning);
  `/review/grade-now` re-suspends what was suspended. **A raw `col.db` write only bumps
  `col.mod` inside `col.db.transact(...)`** — a bare `executemany` autocommits without it,
  so incremental sync could miss the change (see `routers/revlog.py`). The backend rounds a
  stored FSRS memory state (stability 4 dp, difficulty 3 dp): report the re-read card.

## Limitations

TTS synthesis is OS-dependent (works on macOS/Windows; returns 400 on Linux —
no native engine). Sync is a client of AnkiWeb/self-hosted servers; full sync
closes+reopens the collection under the lock. One collection per process.
