# Colophon – e-book metadata manager
"""A reader's report counts as a new position only if that reader has moved.

The field case (2026-12-28): a Kobo parked on the same spot since October
synced, and its report overwrote the position another reader had written
seconds earlier. Neither its percentage nor its timestamp said it had not
been read on; only the unchanged Location did. See
docs/kobo-reading-state-sync.md, "A report must be a move".
"""
import json
import zipfile
from datetime import datetime, timedelta

import pytest

from tests.test_kosync import _doc_id, _make_epub
from tests.test_reader_position import CHAPTER, KEPUB_CHAPTER

# The same text as KEPUB_CHAPTER, as the source EPUB a KOSync device holds.
EPUB_CHAPTER = (
    "<html xmlns=\"http://www.w3.org/1999/xhtml\"><head><title>One</title></head><body>"
    "<p>First sentence here. Second one follows.</p><p>A later paragraph.</p>"
    "</body></html>"
)
# Dense offset 35: "A later paragraph." — the Kobo's span kobo.2.1.
XPOINTER_LATER = "/body/DocFragment[1]/body/p[2]/text()[1].0"
XPOINTER_START = "/body/DocFragment[1]/body/p[1]/text()[1].0"
OLD = "2026-10-01T10:00:00.000Z"


def _make_book_epub(path):
    """``_make_epub`` with the chapter named as the KEPUB names it."""
    _make_epub(path, [EPUB_CHAPTER])
    with zipfile.ZipFile(path) as z:
        files = {name: z.read(name).decode() for name in z.namelist()}
    with zipfile.ZipFile(path, "w") as z:
        for name, body in files.items():
            z.writestr(
                name.replace("c0.xhtml", "chapter001.xhtml"),
                body.replace("c0.xhtml", "chapter001.xhtml"),
            )
    return str(path)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("COLOPHON_SECRET_KEY", "test-secret")
    from app import create_app
    from app.models import db
    from sqlalchemy import text

    flask_app = create_app()
    flask_app.config["TESTING"] = True

    def _wipe():
        with flask_app.app_context():
            for table in (
                "device_positions", "kosync_documents", "reader_devices",
                "kobo_book_states", "library_items",
            ):
                db.session.execute(text(f"DELETE FROM {table}"))
            db.session.commit()

    _wipe()
    kepub = tmp_path / "book.kepub.epub"
    with zipfile.ZipFile(kepub, "w") as z:
        z.writestr(CHAPTER, KEPUB_CHAPTER)
    monkeypatch.setattr(
        "app.services.kobo_location._kepub_path", lambda item: str(kepub)
    )
    yield flask_app
    _wipe()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def epub(tmp_path):
    return _make_book_epub(tmp_path / "Field - Case.epub")


def _make_item(app, epub, **fields):
    from app.models import LibraryItem, db
    from app.routes.kobo import _book_uuid

    with app.app_context():
        item = LibraryItem(
            title="Field Case", file_path=epub, file_name="Field - Case.epub",
            extension=".epub", **fields,
        )
        db.session.add(item)
        db.session.commit()
        return item.id, _book_uuid(item)


def _kobo(app):
    from app.services.kobo_auth import create_device

    with app.app_context():
        device, token = create_device("Kobo")
        return device.id, token


def _reader(app):
    from app.services.reader_devices import create_device

    with app.app_context():
        _device, token = create_device("X4 Pro")
        return token


def _kobo_put(client, token, book_uuid, span, progress, modified=OLD):
    resp = client.put(
        f"/kobo/{token}/v1/library/{book_uuid}/state",
        json={"ReadingStates": [{
            "StatusInfo": {"Status": "Reading", "LastModified": modified},
            "CurrentBookmark": {
                "ProgressPercent": progress,
                "Location": {"Source": CHAPTER, "Value": span, "Type": "KoboSpan"},
            },
            "LastModified": modified,
        }]},
    )
    assert resp.status_code == 200


def _kosync_put(client, token, epub, xpointer, percentage):
    resp = client.put(f"/kosync/{token}/syncs/progress", json={
        "document": _doc_id(epub), "progress": xpointer, "percentage": percentage,
    })
    assert resp.status_code == 200


def _item(app, item_id):
    from app.models import LibraryItem, db

    with app.app_context():
        item = db.session.get(LibraryItem, item_id)
        db.session.expunge(item)
        return item


def _position(app, item_id):
    raw = _item(app, item_id).read_position_json
    return json.loads(raw) if raw else None


def _stored(origin, offset):
    return json.dumps({
        "source": CHAPTER, "offset": offset, "percent": 50.0, "page": None,
        "at": 1793024550268, "origin": origin,
    })


def _now_iso(offset_seconds=0):
    now = datetime.utcnow() + timedelta(seconds=offset_seconds)
    return now.isoformat(timespec="milliseconds") + "Z"


def _rows(app):
    from app.models import db
    from sqlalchemy import text

    with app.app_context():
        return db.session.execute(text(
            "SELECT device_kind, device_id, library_item_id, book_uid, place, reported_at "
            "FROM device_positions ORDER BY id"
        )).fetchall()


def test_an_unmoved_kobo_does_not_take_back_the_position(app, client, epub):
    item_id, book_uuid = _make_item(app, epub, read_status="Reading", read_progress=44.07)
    _, kobo = _kobo(app)
    reader = _reader(app)

    _kobo_put(client, kobo, book_uuid, "kobo.1.1", 23)
    _kosync_put(client, reader, epub, XPOINTER_LATER, 0.7)
    before = _item(app, item_id).read_last_modified
    modified = _now_iso()
    _kobo_put(client, kobo, book_uuid, "kobo.1.1", 23, modified)

    pos = _position(app, item_id)
    assert (pos["origin"], pos["offset"]) == ("kosync", 35)
    assert _item(app, item_id).read_last_modified > before
    state = client.get(f"/kobo/{kobo}/v1/library/{book_uuid}/state").get_json()
    location = state["ReadingStates"][0]["CurrentBookmark"]["Location"]
    assert location == {"Source": CHAPTER, "Type": "KoboSpan", "Value": "kobo.2.1"}


def test_a_kobo_that_moved_records_even_when_progress_is_dropped(app, client, epub):
    item_id, book_uuid = _make_item(app, epub, read_status="Reading", read_progress=80.0)
    _, kobo = _kobo(app)

    _kobo_put(client, kobo, book_uuid, "kobo.1.1", 23)
    _kobo_put(client, kobo, book_uuid, "kobo.1.2", 30, "2026-10-02T10:00:00.000Z")

    pos = _position(app, item_id)
    assert (pos["origin"], pos["offset"]) == ("kobo", 18)
    assert _item(app, item_id).read_progress == 80.0


def _seed_unknown(app, device_id, item_id):
    from app.models import DevicePosition, LibraryItem, db

    with app.app_context():
        db.session.add(DevicePosition(
            device_kind="kobo", device_id=device_id, library_item_id=item_id,
            book_uid=db.session.get(LibraryItem, item_id).book_uid,
        ))
        db.session.commit()


@pytest.mark.parametrize("origin, recorded", [
    ("kosync", False),
    ("reader", False),
    (None, True),
    ("kobo", True),
])
def test_first_report_of_a_book_the_device_already_had(app, client, epub, origin, recorded):
    fields = {"read_status": "Reading", "read_progress": 80.0}
    if origin:
        fields["read_position_json"] = _stored(origin, 35)
    # Newer than the PUT, so the older dropped-branch re-assert stays quiet.
    stamp = datetime.utcnow() - timedelta(seconds=30)
    item_id, book_uuid = _make_item(app, epub, read_last_modified=stamp, **fields)
    device_id, kobo = _kobo(app)
    _seed_unknown(app, device_id, item_id)

    modified = _now_iso(-60)
    _kobo_put(client, kobo, book_uuid, "kobo.1.1", 23, modified)

    pos = _position(app, item_id)
    if recorded:
        assert (pos["origin"], pos["offset"]) == ("kobo", 0)
    else:
        assert (pos["origin"], pos["offset"]) == (origin, 35)
        assert _item(app, item_id).read_last_modified > stamp


def test_a_kobo_standing_on_our_position_changes_nothing(app, client, epub):
    """Offset 40 lies inside kobo.2.1: the device adopted what we sent, and
    its span start must not replace the more exact offset."""
    stamp = datetime(2026, 11, 1, 12, 0, 0)
    item_id, book_uuid = _make_item(
        app, epub, read_status="Reading", read_progress=80.0,
        read_position_json=_stored("kosync", 40), read_last_modified=stamp,
    )
    _, kobo = _kobo(app)

    for _ in range(2):
        _kobo_put(client, kobo, book_uuid, "kobo.2.1", 23)
        pos = _position(app, item_id)
        assert (pos["origin"], pos["offset"]) == ("kosync", 40)
        assert _item(app, item_id).read_last_modified == stamp
    assert [row.place for row in _rows(app) if row.library_item_id == item_id] == [
        f"{CHAPTER}#kobo.2.1"
    ]


def test_an_unmoved_kobo_is_outranked_even_when_its_put_applies(app, client, epub):
    item_id, book_uuid = _make_item(app, epub, read_status="Reading", read_progress=44.0)
    _, kobo = _kobo(app)
    _kobo_put(client, kobo, book_uuid, "kobo.1.1", 44.0)
    from app.models import LibraryItem, db

    with app.app_context():
        db.session.get(LibraryItem, item_id).read_position_json = _stored("reader", 35)
        db.session.commit()

    modified = _now_iso(-1)
    _kobo_put(client, kobo, book_uuid, "kobo.1.1", 44.0, modified)

    assert _position(app, item_id)["origin"] == "reader"
    assert _item(app, item_id).read_last_modified > datetime.fromisoformat(modified[:-1])


def test_a_repeated_kosync_report_is_ignored(app, client, epub):
    item_id, _ = _make_item(app, epub)
    reader = _reader(app)
    from app.models import LibraryItem, db

    _kosync_put(client, reader, epub, XPOINTER_START, 0.1)
    assert _position(app, item_id)["origin"] == "kosync"  # a first report records

    with app.app_context():
        item = db.session.get(LibraryItem, item_id)
        item.read_position_json = _stored("reader", 35)
        item.read_progress = 0.0  # equal: an ignored report must not even apply
        db.session.commit()
    stamp = _item(app, item_id).read_last_modified

    _kosync_put(client, reader, epub, XPOINTER_START, 0.1)
    assert _position(app, item_id)["origin"] == "reader"
    item = _item(app, item_id)
    assert (item.read_progress, item.read_last_modified) == (0.0, stamp)

    _kosync_put(client, reader, epub, XPOINTER_LATER, 0.7)
    pos = _position(app, item_id)
    assert (pos["origin"], pos["offset"]) == ("kosync", 35)


def test_the_table_is_seeded_once_and_survives_a_ledger_clear(app, client, epub):
    from app import create_app
    from app.models import KoboBookState, LibraryItem, db
    from app.services.kobo_sync import clear_ledger
    from sqlalchemy import text

    item_id, _ = _make_item(app, epub)
    device_id, _token = _kobo(app)
    with app.app_context():
        book_uid = db.session.get(LibraryItem, item_id).book_uid
        db.session.add(KoboBookState(device_id=device_id, library_item_id=item_id))
        db.session.commit()
        db.session.execute(text("DROP TABLE device_positions"))
        db.session.commit()

    expected = [("kobo", device_id, item_id, book_uid, None, None)]
    create_app()
    assert [tuple(row) for row in _rows(app)] == expected
    create_app()
    assert [tuple(row) for row in _rows(app)] == expected

    with app.app_context():
        assert clear_ledger(device_id) == 1
    assert [tuple(row) for row in _rows(app)] == expected


def test_revoking_a_device_forgets_what_it_reported(app, client, epub):
    """SQLite reuses a rowid, so the next device paired would inherit it."""
    from app.models import ReaderDevice, db
    from app.services import kobo_auth, reader_devices

    item_id, book_uuid = _make_item(app, epub)
    kobo_id, kobo_token = _kobo(app)
    reader_token = _reader(app)
    _kobo_put(client, kobo_token, book_uuid, "kobo.1.1", 10, _now_iso())
    _kosync_put(client, reader_token, epub, XPOINTER_START, 0.1)
    assert sorted(row[0] for row in _rows(app)) == ["kobo", "reader"]

    with app.app_context():
        reader_id = ReaderDevice.query.one().id
        assert kobo_auth.revoke_device(kobo_id)
        assert [row[0] for row in _rows(app)] == ["reader"]
        assert reader_devices.revoke_device(reader_id)
    assert _rows(app) == []
