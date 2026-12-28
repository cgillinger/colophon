# Colophon – e-book metadata manager
import uuid
from datetime import datetime
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()


class LibraryItem(db.Model):
    __tablename__ = "library_items"

    id = db.Column(db.Integer, primary_key=True)

    title = db.Column(db.String(500), nullable=False)
    author = db.Column(db.String(500), nullable=True)
    # FK into authors (authority control). Relational convenience only —
    # the canonical name itself lives in `author`, mirroring the file.
    # NULL = not yet resolved against the registry. Deliberately NOT in
    # _DEVICE_CONTENT_COLUMNS: linking alone must not re-ship Kobo
    # entitlements. See docs/author-authority-design.md.
    author_id = db.Column(db.Integer, db.ForeignKey("authors.id"), nullable=True, index=True)
    # Outcome of the last registry resolution (author_resolver.py):
    # 'linked' (✅ known), 'new' (➕ tentative canonical created),
    # 'review' (⚠️ linked + open merge proposal in suggested_author_id),
    # 'missing' (❓ no author), 'stale' (transient: `author` changed, the
    # pending pass will re-resolve — author_id kept as memory). NULL = not
    # yet resolved. Set to 'stale' by _reset_author_resolution below
    # whenever `author` changes without an explicit author_id.
    # Invariant (DESIGN-robust-author-links.md): a book with a non-empty
    # author string is always linked — 'review' is a proposal ON TOP of an
    # intact link, never an unlinked state.
    author_status = db.Column(db.String(16), nullable=True)
    # Open merge proposal: the registry entry this book's linked entry
    # probably duplicates (set from re-resolution memory or cold fuzzy).
    # Cleared when the proposal is settled (merge / confirm / new pick).
    suggested_author_id = db.Column(
        db.Integer, db.ForeignKey("authors.id"), nullable=True
    )
    description = db.Column(db.Text, nullable=True)

    series = db.Column(db.String(500), nullable=True)
    series_index = db.Column(db.String(100), nullable=True)
    isbn = db.Column(db.String(100), nullable=True)
    publisher = db.Column(db.String(500), nullable=True)
    language = db.Column(db.String(100), nullable=True)
    genres = db.Column(db.Text, nullable=True)
    published_date = db.Column(db.String(20), nullable=True)

    file_path = db.Column(db.String(2000), nullable=False, unique=True)
    file_name = db.Column(db.String(500), nullable=False)
    extension = db.Column(db.String(50), nullable=False)

    cover_path = db.Column(db.String(2000), nullable=True)
    size_bytes = db.Column(db.Integer, nullable=True)
    file_mtime = db.Column(db.Float, nullable=True)

    # Deprecated 2026-05-24 — formerly gated scan-overwrite of text fields.
    # No code reads or writes this anymore; kept in the schema to avoid an
    # SQLite ALTER TABLE DROP migration. See docs/future-idea-per-field-locks.md
    # for the replacement design (currently unimplemented).
    manual_metadata = db.Column(db.Boolean, default=False)
    cover_locked = db.Column(db.Boolean, default=False)

    group_key = db.Column(db.String(64), nullable=True, index=True)

    # The book's identity as far as a synced device is concerned. Deliberately
    # NOT the primary key: `id` is an autoincrement, so any delete-and-re-add
    # (a file renamed outside Colophon, "remove from library, keep the file"
    # followed by a scan, a restore) would mint a new Kobo UUID. The device
    # then treats it as a different book — the reading position is stranded on
    # an entitlement Colophon can no longer resolve, and the old copy lingers
    # as a ghost. Existing rows are backfilled to "book-<id>" so their UUID is
    # unchanged by the upgrade; see database.py:backfill_book_uids.
    book_uid = db.Column(db.String(64), nullable=True, unique=True, index=True,
                         default=lambda: uuid.uuid4().hex)

    # The UUID we hand the device, cached so a Kobo thumbnail request is an
    # indexed lookup instead of a full scan computing uuid5 per book. Filled
    # lazily when the entitlement is built; derived from book_uid, never
    # authoritative.
    kobo_book_id = db.Column(db.Text, nullable=True, index=True)

    pipeline_status = db.Column(db.String(50), default="scanned", nullable=False)
    scanned_at = db.Column(db.DateTime, nullable=True)
    enriched_at = db.Column(db.DateTime, nullable=True)
    polished_at = db.Column(db.DateTime, nullable=True)
    metadata_read_at = db.Column(db.DateTime, nullable=True)

    file_modified_by_colophon = db.Column(db.DateTime, nullable=True)
    upstream_synced_at = db.Column(db.DateTime, nullable=True)
    # Author-folder move bookkeeping (DESIGN-author-folders.md): the
    # relative path last pushed upstream, and the old upstream path
    # awaiting surgical cleanup after a local move (cleared by the push
    # flow once the orphan is removed; survives restarts and a disabled
    # cleanup setting).
    upstream_rel_path = db.Column(db.String(2000), nullable=True)
    pending_upstream_cleanup = db.Column(db.String(2000), nullable=True)

    completeness_score = db.Column(db.Integer, nullable=True)

    # Reading state — shared across devices, last-write-wins with monotonic
    # status (ReadyToRead < Reading < Finished). Updated by Kobo PUTs to
    # /v1/library/<uuid>/state, and by the manual buttons in the book modal.
    read_status = db.Column(db.String(20), default="ReadyToRead", nullable=False)
    read_progress = db.Column(db.Float, nullable=True)
    read_location = db.Column(db.Text, nullable=True)
    # The full Kobo CurrentBookmark.Location object (Value + Type + Source) as
    # JSON, stored verbatim and echoed back unchanged so the device resumes at
    # the exact span. read_location keeps just the Value for display/compat.
    # Never synthesize this — a fabricated Source makes the Kobo jump to start.
    read_location_json = db.Column(db.Text, nullable=True)
    # Where the user *is* (last-write-wins), as opposed to read_progress which is
    # how far they have *been* (furthest-read-wins). JSON: source, offset,
    # percent, page, at (epoch ms), origin. Deliberately not a device-content
    # column: moving around in a book must never make a Kobo re-download it.
    read_position_json = db.Column(db.Text, nullable=True)
    read_last_modified = db.Column(db.DateTime, nullable=True)
    read_started_at = db.Column(db.DateTime, nullable=True)
    read_finished_at = db.Column(db.DateTime, nullable=True)
    times_started = db.Column(db.Integer, default=0, nullable=False)
    # Set when the user dismisses an "Återuppta?" card for a stale Reading
    # book. Re-shown only if read_last_modified moves past this timestamp
    # (i.e. user picks the book up again).
    forgot_dismissed_at = db.Column(db.DateTime, nullable=True)
    # User's own 1-5 rating. 0/NULL = unrated. No external/aggregate
    # rating stored — Goodreads is closed and other sources are sparse.
    user_rating = db.Column(db.Integer, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Ordered author links (multi-author, v1.36.0). delete-orphan makes
    # every session.delete(item) path drop the link rows too, so the GC's
    # in_use check doesn't see ghosts. Position 0 mirrors author_id.
    author_links = db.relationship(
        "BookAuthor",
        cascade="all, delete-orphan",
        order_by="BookAuthor.position",
        lazy="select",
    )

    # Advances only when device-visible content/metadata or the file
    # changes — NOT on reading-progress writes. The Kobo sync delta keys
    # on this (not updated_at) to decide ChangedEntitlement vs
    # ChangedReadingState: re-shipping a full entitlement on every page
    # turn makes the Kobo archive the local file and re-download on next
    # open. Stamped by the before_flush listener below; kept <= updated_at.
    content_updated_at = db.Column(db.DateTime, default=datetime.utcnow)

    def size_text(self):
        if not self.size_bytes:
            return "0 MB"

        size_mb = self.size_bytes / 1024 / 1024

        if size_mb >= 1024:
            return f"{size_mb / 1024:.2f} GB"

        return f"{size_mb:.1f} MB"

    def short_description(self):
        if not self.description:
            return "Ingen synopsis hittades ännu. Klicka på Metadata för att lägga till en egen synopsis."

        text = " ".join(self.description.split())

        if len(text) > 450:
            return text[:450] + "..."

        return text


class Author(db.Model):
    """Canonical author entity (authority control).

    canonical_name is the display form that eventually gets written into
    files — but only once the entry has earned it: source != 'tentative'.
    See docs/author-authority-design.md ("earning the right to be written").
    """
    __tablename__ = "authors"

    id = db.Column(db.Integer, primary_key=True)
    canonical_name = db.Column(db.String(500), nullable=False)
    # The opf:file-as sort form, e.g. "Tolkien, J. R. R.".
    sort_name = db.Column(db.String(500), nullable=True)

    # Authority ids — populated by the escalation layer (step 5).
    wikidata_qid = db.Column(db.String(32), nullable=True)
    libris_id = db.Column(db.String(64), nullable=True)
    viaf_id = db.Column(db.String(64), nullable=True)

    # What Wikidata says the matched entity *is* (v1.57.0). A QID answers
    # nothing a person can read; the question after Verify is always "did
    # it find the right one?", and a label plus a one-line description is
    # what answers it. Stored at verify time — the lookup already returns
    # both and used to throw them away, so entries verified before this
    # column existed stay blank until they are verified again.
    authority_label = db.Column(db.String(500), nullable=True)
    authority_description = db.Column(db.String(500), nullable=True)

    # 'tentative' (free-text first occurrence — never written to files),
    # 'user_confirmed', 'authority_linked'. Gates file writes.
    source = db.Column(db.String(20), nullable=False, default="tentative")

    # User dismissed the looks-multi badge ("no, this is one person" —
    # e.g. the sort form "Ashton, Edward" trips the comma heuristic).
    # Reset on rename, since a new name needs a fresh judgement.
    split_dismissed = db.Column(db.Boolean, nullable=False, default=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class BookAuthor(db.Model):
    """Ordered book ↔ author links — multi-author support.

    One row per (book, author) pair; position 0 is the primary author and
    is mirrored in LibraryItem.author_id (kept in sync by the resolver and
    curation paths) so single-author call sites keep working. The item's
    `author` string remains the file-mirroring display form — links are
    derived from it by the resolver ('&' is the canonical separator, per
    Calibre convention) and rebuilt whenever it changes.
    """
    __tablename__ = "book_authors"

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(
        db.Integer, db.ForeignKey("library_items.id"), nullable=False, index=True
    )
    author_id = db.Column(
        db.Integer, db.ForeignKey("authors.id"), nullable=False, index=True
    )
    position = db.Column(db.Integer, nullable=False, default=0)

    __table_args__ = (
        db.UniqueConstraint("item_id", "position", name="uq_book_authors_item_position"),
        db.UniqueConstraint("item_id", "author_id", name="uq_book_authors_item_author"),
    )


class AuthorSplitRule(db.Model):
    """Durable memory of a user's split decision.

    When the user splits a fused registry entry ("Sören Karlsson och
    Deanne Rauscher") into person entities, the fused entry is deleted —
    but the string still lives in the ebook files, so the next re-scan
    would recreate it. Rules map the layer-1 normalized fused string (and
    each of its recorded alias spellings) to the ordered author ids it
    expands to; the resolver consults them before treating a name as one
    unit. Rules survive merges (ids rewritten) and are dropped when they
    lose meaning (fewer than two surviving authors).
    """
    __tablename__ = "author_split_rules"

    id = db.Column(db.Integer, primary_key=True)
    # normalize_author_name() of the fused string
    source_key = db.Column(db.String(500), nullable=False, unique=True, index=True)
    # JSON array of author ids, in display order
    author_ids = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class AuthorAlias(db.Model):
    """Variant spelling → canonical author.

    variant_key holds the layer-1 normalised form of an observed spelling
    (author_authority.normalize_author_name), so repeat occurrences of a
    known variant resolve with one indexed lookup.
    """
    __tablename__ = "author_aliases"

    id = db.Column(db.Integer, primary_key=True)
    variant_key = db.Column(db.String(500), nullable=False, unique=True, index=True)
    author_id = db.Column(db.Integer, db.ForeignKey("authors.id"), nullable=False, index=True)


class KoboDevice(db.Model):
    __tablename__ = "kobo_devices"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    api_key_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    api_key_prefix = db.Column(db.String(16), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    last_sync_at = db.Column(db.DateTime, nullable=True)
    sync_count = db.Column(db.Integer, default=0)
    revoked = db.Column(db.Boolean, default=False)
    # Learned from .kobo/version when the device is mounted over USB, and from
    # the SerialNumber in the wireless handshake. It is the only handle on a
    # device that was never paired wirelessly, so USB bookkeeping written
    # before pairing can still be matched to it afterwards.
    device_serial = db.Column(db.String(64), nullable=True, index=True)


class DeviceTransfer(db.Model):
    """One book Colophon put on one device over USB.

    The Kobo cannot dedupe a sideloaded file against a cloud entitlement, so a
    book sent both ways appears twice. This ledger is what lets the wireless
    sync skip books that already went by USB — see services/device_transfers.py.

    ``device_id`` is the confident identity; ``device_serial`` covers a device
    that was never paired wirelessly. A row keeps whichever it was created with
    and gains the other as we learn it.
    """
    __tablename__ = "device_transfers"

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(
        db.Integer,
        db.ForeignKey("library_items.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    device_id = db.Column(
        db.Integer,
        db.ForeignKey("kobo_devices.id", ondelete="CASCADE"),
        nullable=True, index=True,
    )
    device_serial = db.Column(db.String(64), nullable=True, index=True)
    device_label = db.Column(db.String(200), nullable=True)
    method = db.Column(db.String(16), nullable=False, default="usb")
    transferred_at = db.Column(db.DateTime, default=datetime.utcnow)

    # SQLite doesn't enforce the FKs above unless PRAGMA foreign_keys is on,
    # which Colophon never sets. The ORM-level cascade is what actually keeps
    # the ledger from outliving its book — a stale row would silently exclude
    # a book from the wireless sync forever.
    item = db.relationship(
        "LibraryItem",
        backref=db.backref("device_transfers", cascade="all, delete-orphan"),
    )


class KoboBookState(db.Model):
    """Per-device tracking of which LibraryItems a Kobo has been told about.

    Phase 2 uses last_synced_at + revision_id for delta computation and
    deletion detection. Phase 3 fills in the reading-state fields when
    we start accepting PUT /v1/library/<id>/state from the device.
    """
    __tablename__ = "kobo_book_states"

    id = db.Column(db.Integer, primary_key=True)
    device_id = db.Column(db.Integer, db.ForeignKey("kobo_devices.id"), nullable=False, index=True)
    library_item_id = db.Column(db.Integer, db.ForeignKey("library_items.id"), nullable=False, index=True)
    last_synced_at = db.Column(db.DateTime, default=datetime.utcnow)
    revision_id = db.Column(db.String(64), nullable=True)

    # What the item looked like when we last shipped it. These are what the
    # delta classifier compares against — NOT the sync token's `since`. A
    # device that lost its token then gets only what it is actually missing,
    # instead of the whole library re-sent as ChangedEntitlement.
    sent_updated_at = db.Column(db.DateTime, nullable=True)
    sent_content_at = db.Column(db.DateTime, nullable=True)

    # Phase 3 fields (populated by reading-state writes from the device):
    status = db.Column(db.String(50), nullable=True)
    current_bookmark = db.Column(db.Text, nullable=True)  # JSON blob
    statistics = db.Column(db.Text, nullable=True)        # JSON blob
    state_modified_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        db.UniqueConstraint("device_id", "library_item_id", name="uq_kobo_book_state_device_item"),
    )


class ReaderDevice(db.Model):
    """An e-reader that browses over OPDS and syncs position over KOSync.

    CrossPoint on an Xteink is the one this was built for; KOReader speaks the
    same two protocols. Like a Kobo, the device reaches us through a path token
    (``/opds/<token>/…``, ``/kosync/<token>/…``) of which only the SHA-256
    hash is stored — see services/reader_devices.py.
    """
    __tablename__ = "reader_devices"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    api_key_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    api_key_prefix = db.Column(db.String(16), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    last_sync_at = db.Column(db.DateTime, nullable=True)
    revoked = db.Column(db.Boolean, default=False)
    # The interface language when the device was added. The device sends no
    # cookie or Accept-Language, so this is what its catalogue is shown in.
    language = db.Column(db.String(8), nullable=True)


class KosyncDocument(db.Model):
    """A KOSync document id we know belongs to a book.

    KOSync names a book by a hash the device computes from its own copy —
    of the file's bytes or of its filename (services/kosync_documents.py).
    Rows are kept after the file changes, because the device still holds the
    old copy and keeps reporting the old hash. ``book_uid`` guards against a
    deleted item's id being reused by a different book.
    """
    __tablename__ = "kosync_documents"

    id = db.Column(db.Integer, primary_key=True)
    doc_hash = db.Column(db.String(32), nullable=False, index=True)
    item_id = db.Column(db.Integer, nullable=False, index=True)
    book_uid = db.Column(db.String(64), nullable=True)
    kind = db.Column(db.String(16), nullable=False)
    fingerprint = db.Column(db.String(64), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("doc_hash", "item_id", name="uq_kosync_document_hash_item"),
    )


class DevicePosition(db.Model):
    """What one reader last reported for one book (services/device_positions.py).

    A report counts as a new position only if the device has moved since its
    own previous one. ``device_kind`` is 'kobo' or 'reader', because the two
    device tables number their rows independently. ``place`` NULL means the
    device had the book before this table existed. ``book_uid`` guards against
    a reused item id, as in KosyncDocument.
    """
    __tablename__ = "device_positions"

    id = db.Column(db.Integer, primary_key=True)
    device_kind = db.Column(db.Text, nullable=False)
    device_id = db.Column(db.Integer, nullable=False)
    library_item_id = db.Column(db.Integer, nullable=False)
    book_uid = db.Column(db.String(64), nullable=True)
    place = db.Column(db.Text, nullable=True)
    reported_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        db.UniqueConstraint(
            "device_kind", "device_id", "library_item_id", name="uq_device_position"
        ),
    )


# ---------------------------------------------------------------------------
# content_updated_at stamping
# ---------------------------------------------------------------------------
#
# A synced Kobo treats a ChangedEntitlement (which carries DownloadUrls) as
# "the book's content changed on the server" and archives + re-downloads its
# local copy. We must therefore only emit ChangedEntitlement when the file or
# device-visible metadata actually changed — reading-progress writes (which
# happen on every page turn) must NOT. content_updated_at is the timestamp the
# sync delta keys on; the listener below advances it only when a content
# column changes, and keeps it == updated_at for those writes so the invariant
# content_updated_at <= updated_at always holds (the delta logic relies on it).

from sqlalchemy import event as _sa_event, inspect as _sa_inspect  # noqa: E402
from sqlalchemy.orm import Session as _SASession  # noqa: E402

# Columns a synced Kobo actually sees in the entitlement DTO, plus the file's
# identity. Change one of them and the book is a different book to the device.
#
# `file_path` is deliberately NOT here: a file move (author folder,
# reorganisation) changes nothing the device can see, because the download URL
# keys on item.id. It used to be listed, which is why author_folders.py and
# scanner.py both had to suppress the stamp around their moves — those escape
# hatches stay, since they also guard `file_name`.
#
# `cover_path` IS here, and that is a deliberate divergence from Bookstation,
# which dropped it. The protocol has no "just refresh the cover" signal, so a
# repaired cover can only reach a device by re-shipping the entitlement. Paired
# with the versioned CoverImageId (routes/kobo.py:_cover_image_id) that makes
# cover fixes propagate on their own. The cost is that a bulk cover fetch
# re-ships those books; covers are rarely bulk-replaced, and the alternative is
# that a fixed cover never arrives at all.
_DEVICE_CONTENT_COLUMNS = frozenset({
    "title", "author", "description", "series", "series_index", "isbn",
    "publisher", "language", "genres", "published_date",
    "file_name", "extension", "cover_path", "size_bytes",
})


@_sa_event.listens_for(_SASession, "before_flush")
def _stamp_content_updated_at(session, flush_context, instances):
    # Author-folder moves change file_path without changing anything a
    # device can see (Kobo URLs key on item id) — they suppress the
    # stamp so synced Kobos don't archive + re-download the book. See
    # services/author_folders.py.
    if session.info.get("suppress_content_stamp"):
        return
    # New rows: seed content_updated_at so it never exceeds updated_at.
    for obj in session.new:
        if isinstance(obj, LibraryItem) and obj.content_updated_at is None:
            obj.content_updated_at = obj.updated_at or datetime.utcnow()

    # Updates: only stamp when a device-visible content column changed.
    for obj in session.dirty:
        if not isinstance(obj, LibraryItem):
            continue
        state = _sa_inspect(obj)
        if any(
            state.attrs[col].history.has_changes()
            for col in _DEVICE_CONTENT_COLUMNS
        ):
            now = datetime.utcnow()
            obj.content_updated_at = now
            obj.updated_at = now


@_sa_event.listens_for(_SASession, "before_flush")
def _reset_author_resolution(session, flush_context, instances):
    """Mark the registry link stale — never sever it — when `author`
    changes hands (DESIGN-robust-author-links.md).

    Any code path that rewrites item.author (scan re-read, enrichment,
    modal free-text, group sync) invalidates the previous resolution, but
    the link itself is the safest context we have: author_id is KEPT as
    memory and author_status becomes 'stale', so the pending pass can
    judge the new string against the book's own previous entry instead of
    re-resolving cold. Open proposals refer to the old string and are
    dropped.

    Exception: when author_id or author_status changed in the same flush,
    the writer is the resolver itself or a deliberate user confirmation
    (step-4 combobox sets both) — leave it alone. Registry cascades
    (rename/merge relabel items to the same author_id, so no FK change
    registers) suppress via session.info — see keep_author_links() in
    app/services/author_resolver.py.
    """
    if session.info.get("suppress_author_reset"):
        return
    for obj in session.dirty:
        if not isinstance(obj, LibraryItem):
            continue
        state = _sa_inspect(obj)
        if not state.attrs["author"].history.has_changes():
            continue
        if (state.attrs["author_id"].history.has_changes()
                or state.attrs["author_status"].history.has_changes()):
            continue
        obj.author_status = "stale" if obj.author_id is not None else None
        obj.suggested_author_id = None
