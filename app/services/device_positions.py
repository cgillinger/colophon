# Colophon – e-book metadata manager
"""What each reader last reported, so a report counts only when it has moved.

A device's sync says where it is, not whether anyone has read on it. The field
case: a Kobo parked on the same spot since October synced, and its report took
the position back from a reader written seconds earlier. Neither the
percentage nor the timestamp gave it away; the unchanged place did. See
docs/kobo-reading-state-sync.md, "A report must be a move".

``place`` is the device's own coordinate as a string and is only ever compared
with what the same device sent before. NULL means "unknown: the device already
had this book before this table existed". Deliberately not stored in
``kobo_book_states``, whose rows the delta sync deletes and creates.
"""
from datetime import datetime

from app.models import DevicePosition, db


def _row(kind, device_id, item):
    return DevicePosition.query.filter_by(
        device_kind=kind, device_id=device_id, library_item_id=item.id
    ).first()


def classify(kind, device_id, item, place) -> str:
    """'first', 'unknown', 'same' or 'moved', against the device's last report."""
    row = _row(kind, device_id, item)
    # A row for another book_uid is a reused item id: a different book.
    if row is None or row.book_uid != item.book_uid:
        return "first"
    if row.place is None:
        return "unknown"
    return "same" if row.place == place else "moved"


def remember(kind, device_id, item, place) -> None:
    """Store ``place`` as the device's latest report. Does NOT commit."""
    row = _row(kind, device_id, item)
    if row is None:
        row = DevicePosition(
            device_kind=kind, device_id=device_id, library_item_id=item.id
        )
        db.session.add(row)
    row.book_uid = item.book_uid
    row.place = place
    row.reported_at = datetime.utcnow()
