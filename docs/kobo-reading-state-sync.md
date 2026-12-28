# Kobo ↔ Colophon reading-state sync — architecture & gotchas

Written after a long live-debugging session (June 2026). The point of this doc
is simple: **if we come back to reading-state sync, don't re-derive all this.**
Three real bugs and two non-bugs were found the hard way; they're recorded here
with a symptom→cause table for fast triage.

## The canonical model

Reading state lives on `LibraryItem` (`read_status`, `read_progress`,
`read_location`, `read_location_json`, `read_last_modified`, `read_started_at`,
`read_finished_at`, `times_started`) — **not** per device. Both writers go
through one helper so the rules can't drift:

- Kobo PUT handler — `app/routes/kobo.py:update_reading_state`
- In-browser reader — `app/routes/reader.py:update_progress`
- Shared rules — `app/services/reading_state.py:apply_reading_state`

## Conflict resolution (`apply_reading_state`)

- **Status is monotonic:** `ReadyToRead < Reading < Finished`. A lower-ranked
  incoming status is dropped regardless of timestamp. (A Finished book can't go
  back to Reading via sync — deliberate re-reads use the reset endpoint, which
  writes fields directly and **bypasses** this helper.)
- **Equal status → furthest-read-wins (v1.28.1).** Higher-or-equal progress
  applies even with an *older* timestamp; a lower progress is dropped even if
  *newer*. `read_last_modified` only ever advances. Timestamp is the tiebreaker
  only when progress is missing on one side.
  - *Why:* under the old last-write-wins-on-timestamp rule, progress could move
    **backwards** — a stray `progress=0.0` PUT (a cover-reset / sync echo from
    the device) with a newer timestamp wiped a real position (e.g. 24% → 0%).

## The two devices resolve conflicts differently (v1.41.1)

**We resolve by furthest-read; the Kobo resolves by timestamp.** That asymmetry
is a deadlock generator, and fixing the *content* of the DTO is not enough:

- We refuse the device's lower progress (furthest-read-wins) — correct.
- The device refuses our state because its own `LastModified` is newer — also
  correct, by its rules. And its own gets newer every time it reports.
- Neither side ever moves. `docker logs` shows `dropped (monotonic/older)`
  forever while the device sits on the old position, and the correction we
  worked so hard to compute is discarded unread.

So when a device PUT is dropped **and the device's timestamp would beat ours**,
`routes/kobo.py:update_reading_state` re-stamps `read_last_modified = utcnow()`
— progress, status and location untouched, only "as of when do we claim this".
The next DTO then out-ranks the device's local copy and the correction lands.
It is self-terminating: once the device accepts, it reports a matching (or
higher) progress, which applies normally and stops the drops.

*Field report that produced this:* server on 60 %, device stuck on 31 %. The DTO
was already correct (v1.41.0 fixed the location) and the delta shipped it
(`reading=1`), but the device's state was ~2 days newer than
`read_last_modified`, so it threw ours away every single sync.

## Location round-trip (v1.28.2)

The Kobo's `CurrentBookmark.Location` has **three** fields that must be kept
together:

| Field    | Example                    | Meaning                                  |
|----------|----------------------------|------------------------------------------|
| `Value`  | `kobo.47.1`                | the span id                              |
| `Type`   | `KoboSpan`                 | coordinate system                        |
| `Source` | `OEBPS/chapter018.xhtml`   | the **content document** the span is in  |

- Store **all three verbatim** in `read_location_json` and echo them back
  unchanged. `Source` is the chapter file — **not** the book UUID.
- *The original bug:* the PUT handler stored only `Value` (in `read_location`)
  and the outgoing DTO **fabricated** `Source = book_uuid`. The Kobo couldn't
  resolve the span against the wrong Source, so **every sync reset the device to
  the start (~1%)**, while offline the local bookmark held fine. (Both DTO sites
  fabricated it: `_entitlement_dtos` and `_build_state_response`.)
- **Fallback:** when there's no faithful full Location (`read_location_json` is
  NULL), send `Location: null` — **never** fabricate a Source. The device then
  keeps its own local bookmark. (`null`, not an omitted key — matches the
  existing Komga-style contract.)
- `read_location` (Value-only) is kept for display/back-compat; the round-trip
  is driven by `read_location_json`. The **reset path clears
  `read_location_json` too**, else a "re-read from start" resurrects the old
  span on the next sync.
- The in-browser reader **used to** write no location, because EPUB CFIs and
  Kobo KEPUB spans are different coordinate systems. Since v1.42.0 it writes a
  real one, via the character bridge below; when that can't resolve, the old
  behaviour stands and the Kobo gets a chapter derived from the percentage.

## Exact position across readers — the character bridge (v1.42.0)

Percent gets you a chapter. To get the *sentence*, the two readers need a shared
coordinate, and they appear not to have one: the Kobo positions by `kobo.N.M`
spans that **kepubify injects**, and those don't exist in the source EPUB the
browser renders.

They do share one thing, though: **the text**. kepubify wraps it and renames
nothing. Measured across a real 144-document book — 16,825 spans — the
whitespace-free text of the KEPUB is *identical* to the source EPUB's body text
in every single document. So "how many non-whitespace characters into this
chapter am I" is a coordinate both sides can compute, and it bridges them
without reimplementing kepubify's segmentation or parsing a CFI.

- **Why whitespace is excluded, not collapsed.** The source has newlines between
  block elements that belong to no span at all; a collapsing rule drifts by one
  character per paragraph. Ignoring whitespace sidesteps every such difference.
  Both halves of the rule must agree: `services/kobo_location.py:dense_text` and
  the `dense()` in `static/js/reader.js`.
- **Browser → Kobo:** `reader.js` walks the section's text nodes to the visible
  range and posts `{href, offset}` alongside the percent;
  `kobo_location.py:location_for_offset` walks the **cached KEPUB's** spans to
  the same offset and stores the span it lands in.
- **Kobo → browser:** `reader.py:_resume_anchor` runs `offset_for_span` and the
  page hands the reader `resumeHref`/`resumeOffset`; the reader finds that
  offset in its own DOM, builds a CFI and `goTo`s it.
- **The KEPUB must be the one the device has.** `kobo_kepub.py` caches on
  `(item_id, source mtime)`, so an untouched source file means identical bytes
  and identical span ids. Editing the file invalidates both — the device
  re-downloads and the span ids are regenerated together, so they stay in step.
- **Only `koboSpan` elements are counted**, never every text node: kepubify
  injects a `<style class="kobostylehacks">` block whose CSS would otherwise be
  counted as body text and shift every offset in the document.
- Falls back to the chapter-level percent path whenever any of this is
  unavailable. `tests/test_kobo_location.py` re-checks the premise against the
  real book when it happens to be mounted — if kepubify ever changes its text
  handling, that test fails before anyone's position silently drifts.

## Percent and Location must describe the same place (v1.41.0)

`ProgressPercent` and `Location` travel in the same `CurrentBookmark`, and
**the device obeys the Location.** If they disagree, the Kobo jumps to the
Location, recomputes its own percentage from there, and PUTs that *lower*
number back — where `apply_reading_state` rejects it as a regression. Server
and device then disagree forever, and each re-sync re-sends the same stale
position. It looks like "sync does nothing"; it is actually working exactly as
told.

- *The original bug:* the browser reader advances `read_progress` but has no
  span to offer, and `apply_reading_state` only wrote a location `if location:`
  — so a location from an earlier Kobo session survived while the percentage
  moved on. Live example: `ProgressPercent: 60.0` shipped alongside
  `Source: OEBPS/chapter020.xhtml`, a document that starts at **26 %**.
- **Fix, two halves:**
  1. `reader.py:update_progress` passes `clear_location=True` — a caller that
     moves the percentage in a foreign coordinate system must drop the stored
     position. It is an **explicit flag**, not "clear when location is falsy":
     a Kobo PUT legitimately arrives without a Location and must not wipe the
     exact span it sent earlier (that would undo v1.28.2).
  2. `_faithful_location()` cross-checks a stored location against
     `read_progress` via `services/kobo_location.py:percent_for_source()`. More
     than `LOCATION_CONSISTENCY_TOLERANCE` (5 pp) apart → derive a fresh one
     from the percentage with `location_for_percent()`. This **self-heals rows
     already written**, so no migration was needed.
- `services/kobo_location.py` weights each spine document by its
  **uncompressed** size (hence `zipfile`, not ebooklib — `ZipInfo` carries the
  byte counts) and returns `{Source: <spine doc>, Type: KoboSpan, Value: kobo.1.1}`.
  `Source` is the OPF's directory joined with the manifest href
  (`OEBPS/chapter061.xhtml`) — verified against what a real device stores.
  Resolution is chapter-level; that is all a percentage can carry.
- The consistency test is **containment, not distance**: does the percentage
  fall inside the document the location names (`range_for_source`, ±2 pp slack)?
  A bookmark sits *within* its document, so reading through a long chapter moves
  the percentage far past that chapter's start while the location stays valid.
  Comparing against the start alone would rewind the reader to the chapter
  boundary on every sync — worse the fewer chapters a book has.
- This is **not** the fabricated-Source mistake of v1.28.2. That one invented
  `Source = book_uuid`, which resolves to no document at all. A derived Source
  is a real entry from the book's own spine. When the spine can't be read we
  still fall back to `Location: null`.

## Re-download vs progress-only (don't reset the device)

`app/services/kobo_sync.py:compute_delta` ships an already-seen item as:

- **`ChangedEntitlement`** (carries `DownloadUrls` → the device archives and
  **re-downloads** the file, resetting position) when content changed, i.e.
  `content_updated_at > the device's sync token`; or
- **`ChangedReadingState`** (progress only, no re-download) otherwise.

`content_updated_at` is bumped **only** when a device-visible *content* column
changes (title/author/file_path/cover/… — see
`app/models.py:_DEVICE_CONTENT_COLUMNS`). Reading-progress writes must **never**
bump it (they touch `updated_at` only). Invariant:
`content_updated_at <= updated_at`. Breaking this re-downloads books on every
page turn.

## USB: reading state off a mounted device (v1.44.0)

`services/kobo_usb.py`. Three rules, two of them ported from Bookstation's
production experience and one that only shows up on a real device:

- **Never read `KoboReader.sqlite` in place.** `immutable=1` tells SQLite to
  ignore the journal, so a device unplugged mid-write leaves a hot WAL and the
  main file reads as *malformed* — a healthy database reported as corrupt. Copy
  the database **and its `-wal`/`-shm`/`-journal` sidecars** to a private
  writable temp dir and read the copy.
- **Genuinely corrupt databases exist.** Re-read in rowid ranges, then row by
  row within a failing range; rows on healthy pages survive. Pure Python —
  sqlite3's `.recover` is missing from some builds, and unlike `.dump` this
  salvages rows *after* the first bad page. The receipt carries
  `recovered_from_corruption` so the UI can say the result may be incomplete.
- **Reject a `Source` that isn't a document.** Devices still carry bookmarks
  Colophon gave them before v1.28.2, where `Source` was the *book UUID*. Seen
  live: `12f45e84-…-5b593b9f47a5#kobo.1.1`. Importing one would reintroduce the
  bug, so the final path segment must have a file extension.

**Position, not just percent.** The reference implementation imports only
status and percent. Colophon imports the position too, because
`ChapterIDBookmarked` is `OEBPS/chapter026.xhtml#kobo.8.1` — already our
`Source`/`Value` pair. It's a split on `#`, not a translation.

Writes go through `apply_reading_state`, never raw SQL: same monotonic and
furthest-read rules as the wireless path, and no chance of stamping
`content_updated_at` and making every imported book re-download.

Matching a device row to a library book: cloud books carry the UUID we minted
(exact); sideloads carry a path, so fall back to filename (`.kepub.epub` →
`.epub`) and then to a unique `group_key`. **Measured on a real device: 21 of
21 matched, all by UUID.**

## The USB ledger (v1.44.0)

`device_transfers` records every book Colophon puts on a device by USB, and
`compute_delta` withholds those books from that device's wireless sync. The
Kobo cannot dedupe a sideloaded file (ContentID = a path) against a cloud
entitlement (ContentID = a UUID), so a book sent both ways simply appears
twice — this is what stops that. **The ledger ships before any transfer
feature does; building the transfer without it *is* the duplicate bug.**

- Only books **not already sent wirelessly** are withheld. One the device
  already holds as a cloud book must keep receiving updates — dropping it from
  the delta wouldn't remove it, it would just freeze its reading state.
- `current_ids` is deliberately left unfiltered, so withholding never reads as
  a deletion. The filter is applied **in the query**, not after it, or
  `OFFSET`-based pagination would drift.
- Fails open: a broken ledger degrades to a possible duplicate, not an empty
  library.
- Device identity, in order: the token in the device's own
  `Kobo eReader.conf` (hashed and matched against `api_key_hash` — Colophon
  stores no plaintext tokens), then the serial from `.kobo/version` for a
  device never paired wirelessly. Read the conf through `kobo_conf:decode_conf`
  — they turn up UTF-16-with-BOM, and a UTF-8 read makes the regex miss so the
  device looks unconfigured.

## Identity survives the row (v1.43.0)

`_book_uuid()` used to hash `f"book-{item.id}"` — the autoincrement PK. Anything
that deleted and re-created a row therefore minted a **new book** as far as the
device was concerned: reading state gone, old entitlement stranded on the Kobo
holding progress Colophon can no longer resolve.

- `LibraryItem.book_uid` is now the identity, and `_book_uuid()` hashes that.
  Existing rows are backfilled to `"book-<id>"` (`database.py:backfill_book_uids`)
  so **every already-synced book keeps its exact UUID** across the upgrade; new
  rows get a random uid, so identity no longer rides on the PK at all.
- **Withdrawals quote the recorded UUID.** `compute_delta` returns
  `deleted_revisions` from `KoboBookState.revision_id` — by the time a book is
  withdrawn its row is usually gone, so the identity cannot be recomputed. This
  is also what finally makes that write-only column earn its keep.
- **`scanner.py:_reunite_moved_files` recognises a moved file before the delete
  phase runs**, so the row is never destroyed in the first place. A plain move
  preserves size and mtime exactly; that signature is acted on only when it is
  unambiguous (exactly one vanished row and one new file share it), so copies
  and edited files fall through to the ordinary path. The re-point suppresses
  `content_updated_at` — a move is not a content change, and stamping it would
  make every renamed book re-download.
- **`revoke_device` now clears that device's `kobo_book_states`.** SQLite reuses
  rowids, so a newly paired Kobo would otherwise inherit the revoked device's
  seen-set and be told the whole library was "changed" rather than new — leaving
  it with nothing to download.

Still open: two *different* files of the same book (a re-download, a better
scan) are two rows and reach the device as two books. The duplicate-cleanup UI
flags them; Colophon deliberately doesn't merge them on its own.

## Book identity

- `book_uuid = uuid5(NAMESPACE, item.book_uid)` — deterministic, **version 5**.
  (Before v1.43.0 the input was `"book-{item.id}"`; backfilled rows still hash
  exactly that, so historical UUIDs are unchanged.)
  Reversed by `app/routes/kobo.py:_find_item_by_uuid` (scans EPUB items).
- **Sideloaded / Kobo-store books carry a foreign version-4 (random) UUID** that
  Colophon never minted → `_find_item_by_uuid` returns `None` → the state PUT is
  silently acknowledged (`200 {}`) and **dropped**. Reading state for such books
  can **never** sync — *by design, not a bug*. To sync, the book must be
  delivered to the device **by Colophon** (so the device holds the v5 UUID).
- The unknown-UUID branch now logs a `WARNING` (v1.41.0). It used to be silent,
  and the failure is **invisible on the device too**: a withdrawn entitlement
  gets `___UserID = 'removed'` in `KoboReader.sqlite` and disappears from the
  library, while still holding the reading history it accumulated. Seen in the
  wild: ~4 h of Kobo reading recorded on a hidden row whose v4 UUID Colophon had
  never minted, so not one page of it ever synced — with no second book visible
  to hint at what was happening. Grep for `unknown book UUID` when a book
  "won't sync", and check `SELECT ___UserID … WHERE Title LIKE …` on the device.

## Symptom → cause (fast triage)

| Symptom | Cause |
|---|---|
| Book resets to ~1% on **every sync**, but **holds offline** | Location round-trip / fabricated `Source`. Check `read_location_json` has the real chapter `Source`. *(Fixed v1.28.2.)* |
| Progress jumps **backwards** / a quick peek wipes a real position | Equal-status resolution. Should be furthest-read-wins. *(Fixed v1.28.1.)* |
| A book read on the Kobo **never shows as Reading** in Colophon | Either (a) sideloaded → foreign v4 UUID, silently dropped (grep the log for a `state PUT` whose UUID doesn't resolve), or (b) the Kobo hasn't synced since you read it (state is device-local until sync). |
| A **finished** book the Kobo keeps re-reporting as Reading, logged `dropped (monotonic/older)` | Correct if you finished it — harmless. If you're genuinely re-reading, use the reset action to un-finish it. |
| The Kobo sits at a **lower percentage than Colophon** and re-syncing never fixes it; log shows repeated `dropped (monotonic/older)` | Two separate causes, both needed fixing. (1) Stale `read_location_json` paired with a newer `read_progress` — the device obeys the location and reports its percentage back, which furthest-read-wins rejects *(v1.41.0)*. (2) Even with a correct DTO, the device discards it while its own `LastModified` is newer than ours *(v1.41.1)*. Compare `GET …/state`'s `LastModified` against `DateLastRead` on the device. |
| A reader that was **only woken** takes over the position / the other reader's place is lost | The report must be a move (v1.65.0). Check the device's `device_positions` row, and the log for `has not moved since its last report`. For a KOSync reader that had adopted our position, see the known limitation. |
| The **same book appears twice** on the device | Two different files of it are in the library (a re-download, a better scan). Check the duplicate-cleanup UI — a rename or move can no longer cause this (v1.43.0). |
| A book **read on the Kobo** never reaches Colophon, and the device shows only one (correct-looking) copy | A second, **withdrawn** entitlement (`___UserID = 'removed'`, hidden from the library) is the one that recorded the reading, under a UUID Colophon never minted. Grep the log for `unknown book UUID`; confirm in `KoboReader.sqlite`; delete the hidden row. |
| A book "**re-downloads**" when you open it | Check `IsDownloaded` on the device first — a cloud entitlement that was never fetched downloads on first open. That is not a re-download and not a bug. A real re-download means `content_updated_at` moved (see above). |
| Colophon browser-reader progress doesn't set the **exact page** on the Kobo | Position syncs exactly since v1.42.0; the *page number* still differs by design, because a Kobo paginates for its own screen and font settings. |
| Position lands in the right chapter but the wrong sentence | The character bridge fell back. Check that a KEPUB exists for the item (`kobo_kepub.py` cache) and that `reader.js` posted `href`/`offset` — without them only percent travels. |

## Offline reading progress and cross-device reset (v1.62.5)

Progress read **offline** in the in-browser reader is mirrored to `localStorage`
(`colophon-reader-progress-<id>`, `synced:false`) and flushed to the server on
reconnect — the open book by `reader.js:flushUnsynced`, and **every**
offline-read book by `static/js/offline-progress-sync.js` (loaded on the app and
in the reader; runs on load and the `online` event, skipping the book the reader
itself owns). Each post carries the original `savedAt` (client ms-epoch), so
`reader.py:update_progress` can drop a stale flush that would otherwise undo a
reset: if the item is in the exact post-reset shape (`ReadyToRead` + NULL
`read_progress`) and `read_last_modified` is **newer** than `savedAt`, it returns
`applied:false` without writing. Both flush paths keep the *original* savedAt
(never `Date.now()`), or the guard would be defeated — pinned by
`test_reset_guard_*` in `tests/test_reader_position.py`.

**Known limitation (accepted, not a bug to chase):** the reader's resume-guard in
`reader.js:start` lets an *unsynced* local copy win regardless of savedAt, so
after a cross-device reset the book still **opens** at the old local position on
the device holding the unsynced copy; the next relocate re-posts with a fresh
savedAt and applies normally. So a reset on device A, while device B holds
unsynced offline progress for that same book, only "sticks" on B if you don't
keep reading it there. Acceptable for a single-user hobby project.

## Known-and-unfixed (documented so the next investigation skips them)

Found during Bookstation's comparison against Colophon (2026-08-10). All three
are real and present in **both** codebases. None of them prevents a sync from
completing, which is why they could be ruled out as the cause of "cover phase
never finishes" — but they cost round-trips forever.

1. ~~**`_iso()` truncates to `.000Z`**~~ — **fixed in v1.49.0.** It now emits
   real milliseconds. Before that we echoed back a systematically *older*
   timestamp than the device sent, so the device saw the server as behind,
   pushed again, furthest-read-wins dropped it, and the same books were PUT
   forever. Guarded by `test_iso_keeps_milliseconds` and
   `test_state_roundtrip_preserves_the_devices_timestamp` (both verified red
   against the old code).
2. **`PUT /v1/library/<id>/state` answers `{}`** with no `RequestResult` /
   `UpdateResults`. Komga returns a per-part acknowledgement structure.
3. **`Statistics.SpentReadingMinutes` is hard-coded `0`**. The device reports
   its reading time, gets zero back, and pushes it again.

## `DeletedEntitlement` does not work (found 2026-08-10)

Withdrawing a book from a device has never worked, in Colophon **or**
Bookstation — the path had simply never been exercised against real hardware.

Measured: 381 withdrawals were emitted in one sync response (166 880 bytes,
`200 OK`, `deleted=381`). The device's `content` table was afterwards
**completely unchanged** — `___SyncTime` still on the old date, no
`___UserID='removed'`, nothing.

The likely cause: our `_deleted_entitlement_wrapper` is a guess (its docstring
says *"The Kobo expects a minimal BookEntitlement for deletions"*), and the
firmware ignores it. **calibre-web builds no `DeletedEntitlement` at all** —
it marks the book archived through an ordinary `ChangedEntitlement` carrying
`IsRemoved: true`. That is the shape to copy if this is ever picked up.

Note for whoever does: an orphaned entitlement has no `LibraryItem`, so the
DTO has to be synthesised from the ledger row (`revision_id`) rather than
built from an item. Until then, a factory reset + re-pair is the only reliable
way to clear stale entitlements off a device — Colophon owns the reading state,
so nothing is lost by doing that.

## Position vs progress (v1.63.0)

Two different questions used to share one answer. **Progress**
(`read_progress`, status, stats) is "how far have I been" and stays
furthest-read-wins — a peek ahead must never lose the high-water mark.
**Position** (`read_position_json`) is "where am I now" and is plain
last-write-wins by its own `at` (epoch ms). Without the split, the reader
resumed at the furthest point ever reached, and a browser save below the Kobo's
number (the two compute percent differently for the same sentence) was dropped
entirely.

Shape: `{source, offset, percent, page, at, origin: "reader"|"kobo"}`, where
`source`/`offset` are the same dense-character coordinates as the bridge above.
The column is **not** in `_DEVICE_CONTENT_COLUMNS` and never stamps
`content_updated_at`; moving around in a book must not re-download it.

Write paths (`services/reading_state.py:record_position`):
- Reader `POST /reader/<id>/progress` — always, even when
  `apply_reading_state` dropped the progress. `at` is the client's `savedAt`
  (distrusted if more than 5 min in the future), else server time.
- Kobo state PUT — when the device has moved since its own last report
  (v1.65.0, see "A report must be a move") and the span resolves to an offset
  (needs the KEPUB), **including when the progress was dropped** (v1.64.2).
  Until then a dropped
  PUT recorded nothing, and because the Kobo and a KOSync device put different
  percentages on the same sentence, reading on past another reader's spot on
  the Kobo arrived as "lower" and the position was lost with it. `at` is the
  device's `LastModified`, so an old state replayed later still loses.
- `reset-read` clears it.

Read path: the reader prefers the position for `resumeHref`/`resumeOffset`;
without one it falls back to translating `read_location_json` as before. The
Kobo DTO does the same since v1.64.2 (`_faithful_location`): the position,
translated to a span with `location_for_offset`, wins over the stored
Location, which is only the furthest-read mark's span. There is no
containment check against `ProgressPercent` on that path — progress may be
ahead of where the reader now is, and the device reporting a lower percent back
is harmless now that the position survives a dropped PUT.
`page` comes from the virtual page map (`services/page_map.py`, 1500 dense
characters per page, cached under `DATA_DIR/page-maps/`) and is only filled
from a *cached* map — a map is never built inside a write path.

## KOSync: CrossPoint and KOReader (v1.64.0)

`routes/kosync.py` + `routes/opds.py`, devices in `reader_devices`
(`services/reader_devices.py`, same hashed path-token scheme as the Kobo).
A third writer of the canonical state, through the same two helpers.

**How the device resolves conflicts decides everything.** CrossPoint's smart
sync (`KOReaderSyncActivity::performSync`) compares the two positions by
chapter and character offset — not timestamps — and **jumps to whichever is
further along**; if ours is behind, it uploads its own. Whatever GET answers
is obeyed whenever it is ahead. Hence the rules:

- **GET serves `read_position_json`, never `read_progress`.** Progress is the
  high-water mark; serving it would throw the device forward after a single
  peek (the 85 %-vs-10 % bug of v1.63.0, now on a device that cannot be argued
  with). No position → **404**, and the device keeps its own. Pinned by
  `test_progress_alone_is_never_served_as_a_position`. Positions written before
  v1.63.0 exist only as a Kobo span and are deliberately not translated: a 404
  costs one upload, a wrong answer moves the reader.
- **PUT: status is always `Reading`.** Status is monotonic; a device paging to
  the end once must not make a book Finished for good.
- **PUT: the pointer must agree with the device's percentage.** If the
  XPointer resolves to a chapter whose range (`range_for_source`, ±5 pp
  `CHAPTER_SLACK`) does not contain the reported percentage, the position is
  reduced to chapter level (`location_for_percent`, offset `None`). A
  mistranslated pointer can therefore never move the reader to another
  chapter.
- **PUT: an upload identical to the device's previous one is ignored**
  (v1.65.0) — neither progress nor position is written.
- Otherwise progress goes through `apply_reading_state` (furthest-read-wins),
  position through `record_position` (origin `kosync`, server time — the
  device sends no timestamp). The Kobo location is derived from the exact
  offset (`location_for_offset`, needs the KEPUB) or cleared, as the browser
  reader does.

**The coordinate.** `services/koreader_xpath.py` translates a KOReader
XPointer (`/body/DocFragment[N]/body/…/p[42]/text()[k].c`) to `(source,
dense offset)` and back. It is a port of CrossPoint's
`ChapterXPathResolver` walk: expat, prefix-stripped names, sibling index per
name, a text node = character data between markup boundaries counted per
element outside head/style/script/title/rp, offset in codepoints. Entities
expat skips (`&nbsp;` with no DTD) count toward the dense offset but not
toward the codepoint offset, because CrossPoint never sees them. Verified
against CrossPoint's own resolver compiled on the host (27 library books,
1,479 documents, ~56k positions): every pointer it produced resolves, dense
totals equal `page_map._scan_document` in every document, and our own
pointers round-trip exactly. A pointer CrossPoint places on whitespace comes
back on the next visible character — the same dense offset.

**Book identity.** The device sends a document id it computed from *its*
copy: KOReader's partial MD5 (binary), or the MD5 of the filename — the
default. `services/kosync_documents.py` records, per file version, the binary
hash, the library filename and the three filenames CrossPoint may give an
OPDS download (`OpdsFilename.cpp` + `sanitizeFilename`), keyed with
`book_uid` so a reused item id can't match. Rows outlive the file version: a
device keeps reporting the old hash after Colophon rewrites the file. A miss
re-indexes every changed EPUB (one `stat` each) and retries; a hash claimed by
two books resolves to nothing. Unknown documents are acknowledged and dropped
with a `WARNING`, like a foreign Kobo UUID.

## A report must be a move (v1.65.0)

**The field case (2026-12-28).** Position is last-write-wins by `at`. A Kobo
parked on the same spot since October synced; its progress was dropped
(23 % < 44.07 %), but the PUT carried a fresh `LastModified`, so since v1.64.2
its position overwrote the one a KOSync reader had written seconds earlier.
Measured that day: two consecutive Kobo PUTs carried the identical `Location`
(same `Source` and `Value`). The first said 23 %, the second 44 % (it had
adopted our percentage) from the same spot, both with a `LastModified` at or
after our stamp. So neither the percentage nor the timestamp says whether a
device has been read on. Only "the Location differs from what this same device
reported last time" does.

**The rule.** A device's report counts as a new position only if that device
has moved since its own previous report. The browser reader, the USB import
and reset are not affected.

**The memory.** `device_positions` (`services/device_positions.py`), one row
per (`device_kind` `kobo`/`reader`, `device_id`, `library_item_id`). `place` is
the Kobo's normalised `Source#Value`, or the KOSync XPointer exactly as sent.
It is only ever compared with the same device's next report. `book_uid` guards
against a reused item id. Revoking a device (`revoke_device`, both kinds)
deletes its rows, for the reason the Kobo ledger is dropped there: SQLite
reuses a rowid, and the next device paired must not inherit the memory.

**Verdicts** (`classify`):

| Verdict | Meaning | Kobo | KOSync |
|---|---|---|---|
| `first` | no row for this book | recorded | applied |
| `moved` | differs from last report | recorded | applied |
| `same` | identical to last report | not recorded | ignored entirely |
| `unknown` | seeded row, `place` NULL | recorded only over no position or a `kobo` one | — (readers are not seeded) |

**Echo (Kobo).** If the stored position translates (`location_for_offset`) to
the very span the Kobo reports, the device is standing where we already are: it
adopted what we sent, or this is its own earlier report. Nothing is recorded,
so the exact offset and its origin are kept, and this rule re-asserts nothing
(the v1.41.1 re-assert on a dropped PUT is unchanged).

**Re-assert (Kobo).** A report that is not a move (and not an echo), while the
server holds a position, means the device is parked somewhere else.
`read_last_modified` is set to now, also when the PUT's progress was applied,
so the next sync out-ranks the device's copy and it goes to the latest
position. Status and progress still go through `apply_reading_state` as before:
status transitions from an unmoved device matter.

**Seeding.** When the table is first created, every `kobo_book_states` row gets
a `device_positions` row with `place` NULL: the Kobo already had that book, so
its first report says nothing about movement. A book that reaches a device
later has no row, so its first report counts as a move; if the device merely
stands where we sent it, the echo check catches that.

**Why not `kobo_book_states.current_bookmark`.** Ledger rows are deleted by
`clear_ledger` (Force full resync) and `forget_items`, and their existence
decides `NewEntitlement` vs `Changed*`, so the PUT handler must never create
one.

**Known limitation.** A KOSync device that adopted our position and later
uploads it unread (CrossPoint only uploads when it is ahead) is seen as a move,
because the pointer it sends back is not the string we served.

## Footgun

**Never run `pytest` inside the live `colophon` / `colophon2` container** — the
`kobo_sync` fixture DELETEs the `/data` DB. Run the suite in a venv with `.env`
path overrides instead.

## Fix history

- **v1.28.1** — furthest-read-wins (`reading_state.py`).
- **v1.28.2** — full Location round-trip (`read_location_json` column + both DTO
  sites + the PUT handler; reset clears it).
- **v1.41.0** — percent/Location consistency (`kobo_location.py`,
  `clear_location=True` from the browser reader, unknown-UUID `WARNING`).
- **v1.41.1** — re-assert `read_last_modified` on a dropped PUT (the device
  resolves by timestamp, we resolve by furthest-read); consistency test changed
  from distance-to-chapter-start to containment-in-chapter-range.
- **v1.42.0** — the character bridge: exact position both ways
  (`kobo_location.py:span_for_offset`/`offset_for_span`, `reader.js`).
- **v1.43.0** — identity moved off the PK (`book_uid`), moved-file detection in
  the scanner, withdrawals quote the recorded revision, revoke clears its
  bookkeeping.
- **v1.44.0** — USB: `kobo_usb.py` (detect, harvest reading state incl. exact
  position) and the `device_transfers` channel ledger + its sync exclusion.
- **v1.49.0** — `_iso()` emits real milliseconds (see above); the mass-delete
  guard can be unlocked from Settings → Kobo instead of only from a shell.
- **v1.48.0** — the six findings ported back from Bookstation: markdown in two
  resource values (which Colophon had been writing onto physical devices);
  keyset pagination on `id` + `high_water` ceiling; ledger-based
  classification (`sent_updated_at` / `sent_content_at`); cover downscaling on
  the Kobo endpoint; indexed `kobo_book_id` instead of a per-request table
  scan; versioned `CoverImageId`. Plus "Force full resync" per device.
- **v1.63.0** — position split from progress (`read_position_json`,
  last-write-wins, recorded from both the reader and the Kobo PUT) and the
  virtual page map (`page_map.py`, `GET /reader/<id>/pagemap`).
- **v1.64.0** — KOSync + OPDS for CrossPoint/KOReader (`routes/kosync.py`,
  `routes/opds.py`, `koreader_xpath.py`, `kosync_documents.py`): position,
  never progress, is served; status never escalates past Reading.
- **v1.64.2** — the Kobo PUT records the position even when the progress is
  dropped, and the Kobo DTO sends the position rather than the high-water span.
- **v1.65.0** — a Kobo/KOSync report is a position only if the device moved
  since its own last one (`device_positions`, `services/device_positions.py`).
