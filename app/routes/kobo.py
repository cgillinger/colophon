# Colophon – e-book metadata manager
"""Kobo sync endpoints.

A Kobo e-reader whose ``api_endpoint`` config has been pointed at
``http://<colophon-host>/kobo/<token>/`` calls these routes as if
Colophon were the Kobo store. Phase 1 returns every EPUB in the
library as a "new entitlement" on every sync (no delta yet); the
Kobo dedupes by RevisionId.

Protocol shape borrowed from gotson/komga (MIT-licensed) — see
THIRD_PARTY_LICENSES.md. No code copied; DTOs rebuilt in Python.
"""
import json
import logging
import os
import posixpath
import re
import uuid
from datetime import datetime, timezone
from functools import wraps

from flask import (
    Blueprint,
    abort,
    current_app,
    jsonify,
    request,
    send_file,
)
from sqlalchemy import or_, text

from app.models import LibraryItem, db
from app.services.device_positions import classify, remember
from app.services.kobo_auth import find_device_by_token, touch_device
from app.services.kobo_kepub import convert_epub_to_kepub
from app.services.kobo_location import location_for_offset, location_for_percent, range_for_source
from app.services.reading_state import _as_progress as _as_float, apply_reading_state, read_position
from app.services.kobo_sync import (
    SyncToken,
    compute_delta,
    forget_items,
    record_sync,
)

logger = logging.getLogger(__name__)

kobo_bp = Blueprint("kobo", __name__, url_prefix="/kobo")

KOBO_STORE_BASE = "https://storeapi.kobo.com"
EPUB_EXTENSIONS = (".epub", ".kepub", ".kepub.epub")

# Deterministic namespace for translating Colophon LibraryItem IDs into
# the UUIDs the Kobo protocol expects. Keep stable forever — changing
# it would cause every Kobo to re-download every book.
_KOBO_UUID_NAMESPACE = uuid.UUID("4c0fb9b1-2b3b-4a1f-9a8d-0c8b6c1a2b3a")

# Version suffix on CoverImageId: "-v" + the cover file's mtime.
_COVER_VERSION_SUFFIX = re.compile(r"-v\d+$")


def _book_uuid(item) -> str:
    """The device-facing UUID for a book.

    Derived from ``LibraryItem.book_uid``, which survives a row being deleted
    and re-created — unlike the primary key it replaced. Rows that predate the
    column are backfilled to ``"book-<id>"``, so this reproduces exactly the
    UUID they already have on every synced device.

    Accepts an item or a bare id/uid string; the id form is the pre-v1.43.0
    contract and still resolves to the same UUID for backfilled rows.
    """
    uid = getattr(item, "book_uid", None)
    if not uid:
        # Either a bare id was passed, or a row created before the backfill ran.
        raw = getattr(item, "id", item)
        uid = raw if isinstance(raw, str) else f"book-{raw}"
    return str(uuid.uuid5(_KOBO_UUID_NAMESPACE, uid))


# A Location that contradicts ProgressPercent is worse than no Location at
# all: the device obeys the position, recomputes a percentage from it, and
# sends that lower number back — which apply_reading_state then rejects as a
# regression. Server and device disagree forever, and re-syncing re-sends the
# same stale position. Hence the containment check below.
#
# The test is "does the percentage fall inside the document the location points
# at", not "is it close to where that document starts". A bookmark sits
# somewhere *within* its document, so reading through a long chapter moves the
# percentage far past that chapter's start while the location stays perfectly
# valid. The slack below only absorbs rounding between the device's span
# arithmetic and our byte-weighted estimate.
LOCATION_CONSISTENCY_SLACK = 2.0  # percentage points


def _faithful_location(item: LibraryItem) -> dict | None:
    """The ``CurrentBookmark.Location`` to send for ``item``, or ``None``.

    First choice is the latest position (``read_position_json``, any reader),
    translated to a span — since v1.64.2. Without one it prefers the exact
    object the device last sent (Value + Type + Source), so
    a book read only on the Kobo resumes on the precise span. But that stored
    location is only meaningful next to the percentage it was captured at: the
    in-browser reader moves ``read_progress`` without being able to supply a
    KoboSpan, so a location from an earlier Kobo session can end up paired
    with a much later percentage. When the percentage no longer falls inside
    the document the location names, we derive a fresh chapter-level location
    from the percentage instead (services/kobo_location.py), which also gives
    a browser-read book somewhere sensible to open.

    Falls back to ``None`` — the DTO then sends ``Location: null`` (as Komga
    does) and the device keeps its own local bookmark. We still never invent a
    ``Source`` out of nothing: the v1.28.2 bug was ``Source=book_uuid``, which
    resolves to no document on the device, whereas a derived Source is a real
    entry from this book's own spine."""
    # The latest position from any reader wins over the stored Location: that
    # is the furthest-read spot's span, so echoing it would pull a Kobo back
    # to wherever the high-water mark was set — on another device, or before
    # the user turned back. No containment check against the percentage here:
    # progress is the high-water mark and is allowed to be ahead of where the
    # reader now is (the same rule KOSync GET and the browser's resume follow).
    position = read_position(item)
    if position and position.get("source") and position.get("offset") is not None:
        try:
            exact = location_for_offset(item, position["source"], int(position["offset"]))
        except (TypeError, ValueError):
            exact = None
        if exact is not None:
            return exact

    raw = getattr(item, "read_location_json", None)
    stored = None
    if raw:
        try:
            loc = json.loads(raw)
        except (ValueError, TypeError):
            loc = None
        if isinstance(loc, dict) and loc:
            stored = loc

    if stored is not None:
        progress = item.read_progress
        if progress is None:
            return stored
        span = range_for_source(item, stored.get("Source"))
        if span is None or (
            span[0] - LOCATION_CONSISTENCY_SLACK
            <= progress
            <= span[1] + LOCATION_CONSISTENCY_SLACK
        ):
            # Either we can't judge it (unreadable spine, foreign Source) or the
            # percentage still lands inside that document — echo it verbatim.
            return stored
        logger.info(
            "Kobo DTO: stored location %s covers %.1f–%.1f%% but progress is "
            "%.1f%% — deriving location from progress instead (item=%s)",
            stored.get("Source"), span[0], span[1], progress, item.id,
        )

    return location_for_percent(item, item.read_progress)


def _iso(dt: datetime | None) -> str:
    """ISO 8601 with millisecond precision — the format the device sends.

    The milliseconds used to be hard-coded to ``.000``, which silently
    discarded up to 999 ms. ``read_last_modified`` is stored at full
    precision, so we echoed back a timestamp *older* than the one the device
    had just sent. The device read that as the server being behind, pushed
    the same state again, our furthest-read-wins dropped it as not-newer, and
    the two looped forever — visible as ``dropped (monotonic/older)`` on the
    same book id round after round.
    """
    if dt is None:
        dt = datetime.utcnow()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _parse_iso(raw) -> datetime | None:
    """Parse an ISO 8601 timestamp as the Kobo sends them, return a naive
    UTC datetime (matching how the rest of LibraryItem stores datetimes).
    Returns None on anything unparseable so callers can fall back."""
    if not raw:
        return None
    s = str(raw)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def require_device(f):
    """Decorator: resolve <token> path param to a KoboDevice or 401."""
    @wraps(f)
    def wrapper(token, *args, **kwargs):
        device = find_device_by_token(token)
        if device is None:
            logger.info("Kobo auth failed for token prefix %s...", token[:8])
            return jsonify({"error": "unauthorized"}), 401
        touch_device(device)
        return f(device, *args, **kwargs)
    return wrapper


# ---------------------------------------------------------------------------
# Basic device handshake
# ---------------------------------------------------------------------------

@kobo_bp.route("/<token>/ping")
def ping(token):
    """First request a Kobo makes — must respond quickly so the device
    treats the endpoint as reachable."""
    device = find_device_by_token(token)
    if device is None:
        return ("unauthorized", 401)
    touch_device(device)
    return "pong"


@kobo_bp.route("/<token>/v1/initialization")
@require_device
def initialization(device):
    """Returns a map of named resource URLs. The Kobo uses this to
    decide which endpoint to call for each operation.

    We require an Authorization: Bearer header here. Without it we
    return 401, which is what Komga does. The 401 forces the device
    to POST /v1/auth/device first to obtain a bearer token, and only
    then retry initialization. Without that ordering, the device
    happily takes our Resources map and starts calling URLs that
    happen to still point at storeapi.kobo.com (autocomplete,
    user_profile, configuration_data, ...) — those calls fail because
    we've hijacked the device's api_endpoint, and the device loops on
    affiliate -> initialization forever.
    """
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return jsonify({"error": "unauthorized"}), 401

    # The Kobo Libra Color empirically sends `Host: 192.168.1.100`
    # without the port even when api_endpoint has :5055, so
    # request.host_url comes back without the port and our image
    # URLs in the conf end up pointing at port 80. Prefer an explicit
    # COLOPHON_PUBLIC_URL when configured (e.g. set in
    # docker-compose.yml) so the URLs survive Kobo's Host-header
    # mangling.
    base = _public_base_url()
    token = _token_from_path()
    if not token:
        return jsonify({"error": "bad_request"}), 400
    prefix = f"{base}/kobo/{token}"

    # Strategy: mirror Komga's initialization response as closely as
    # possible. Empirically the device follows api_endpoint (i.e. our
    # prefix) for /v1/... calls regardless of what Resources says, so
    # most of these URLs are de-facto unused for the sync flow. But
    # the firmware does check for specific keys and feature flags;
    # missing entries or wrong values (e.g. use_one_store=False where
    # Komga has True) make the device bail out silently after init.
    # Override only the image-related keys to point at us; everything
    # else stays at the real Kobo hosts, matching Komga's working
    # response on this exact device.
    img_template = (
        f"{base}/kobo/{token}/v1/books/{{ImageId}}/thumbnail/"
        f"{{Width}}/{{Height}}/false/image.jpg"
    )
    img_quality_template = (
        f"{base}/kobo/{token}/v1/books/{{ImageId}}/thumbnail/"
        f"{{Width}}/{{Height}}/{{Quality}}/{{IsGreyscale}}/image.jpg"
    )

    resources = {
        "account_page": "https://www.kobo.com/account/settings",
        "account_page_rakuten": "https://my.rakuten.co.jp/",
        "add_device": "https://storeapi.kobo.com/v1/user/add-device",
        "add_entitlement": "https://storeapi.kobo.com/v1/library/{RevisionIds}",
        "affiliaterequest": "https://storeapi.kobo.com/v1/affiliate",
        "assets": "https://storeapi.kobo.com/v1/assets",
        "audiobook": "https://storeapi.kobo.com/v1/products/audiobooks/{ProductId}",
        "audiobook_detail_page": "https://www.kobo.com/{region}/{language}/audiobook/{slug}",
        "audiobook_get_credits": "https://www.kobo.com/{region}/{language}/audiobooks/plans",
        "audiobook_landing_page": "https://www.kobo.com/{region}/{language}/audiobooks",
        "audiobook_preview": "https://storeapi.kobo.com/v1/products/audiobooks/{Id}/preview",
        "audiobook_purchase_withcredit": "https://storeapi.kobo.com/v1/store/audiobook/{Id}",
        "audiobook_subscription_management": "https://www.kobo.com/{region}/{language}/account/subscriptions",
        "audiobook_subscription_orange_deal_inclusion_url": "https://authorize.kobo.com/inclusion",
        "audiobook_subscription_purchase": "https://www.kobo.com/{region}/{language}/checkoutoption/21C6D938-934B-4A91-B979-E14D70B2F280",
        "audiobook_subscription_tiers": "https://www.kobo.com/{region}/{language}/checkoutoption/21C6D938-934B-4A91-B979-E14D70B2F280",
        "authorproduct_recommendations": "https://storeapi.kobo.com/v1/products/books/authors/recommendations",
        "autocomplete": "https://storeapi.kobo.com/v1/products/autocomplete",
        "bam": "https://storeapi.kobo.com/v2/activity/bam/success",
        "blackstone_header": {"key": "x-amz-request-payer", "value": "requester"},
        "book": "https://storeapi.kobo.com/v1/products/books/{ProductId}",
        "book_detail_page": "https://www.kobo.com/{region}/{language}/ebook/{slug}",
        "book_detail_page_rakuten": "http://books.rakuten.co.jp/rk/{crossrevisionid}",
        "book_landing_page": "https://www.kobo.com/ebooks",
        "book_subscription": "https://storeapi.kobo.com/v1/products/books/subscriptions",
        "browse_history": "https://storeapi.kobo.com/v1/user/browsehistory",
        "categories": "https://storeapi.kobo.com/v1/categories",
        "categories_page": "https://www.kobo.com/ebooks/categories",
        "categoriesv2": "https://storeapi.kobo.com/api/v2/Categories/Top",
        "category": "https://storeapi.kobo.com/v1/categories/{CategoryId}",
        "category_featured_lists": "https://storeapi.kobo.com/v1/categories/{CategoryId}/featured",
        "category_products": "https://storeapi.kobo.com/v1/categories/{CategoryId}/products",
        "checkout_borrowed_book": "https://storeapi.kobo.com/v1/library/borrow",
        "client_authd_referral": "https://authorize.kobo.com/api/AuthenticatedReferral/client/v1/getLink",
        "configuration_data": "https://storeapi.kobo.com/v1/configuration",
        "content_access_book": "https://storeapi.kobo.com/v1/products/books/{ProductId}/access",
        "contributorsv2": "https://storeapi.kobo.com/v2/contributors/author",
        "customer_care_live_chat": "https://v2.zopim.com/widget/livechat.html?key=Y6gwUmnu4OATxN3Tli4Av9bYN319BTdO",
        "daily_deal": "https://storeapi.kobo.com/v1/products/dailydeal",
        "deals": "https://storeapi.kobo.com/v1/deals",
        "delete_entitlement": "https://storeapi.kobo.com/v1/library/{Ids}",
        "delete_tag": "https://storeapi.kobo.com/v1/library/tags/{TagId}",
        "delete_tag_items": "https://storeapi.kobo.com/v1/library/tags/{TagId}/items/delete",
        "device_auth": "https://storeapi.kobo.com/v1/auth/device",
        "device_refresh": "https://storeapi.kobo.com/v1/auth/refresh",
        "dictionary_host": "https://ereaderfiles.kobo.com",
        "discovery_host": "https://discovery.kobobooks.com",
        "display_accessibility_enabled": "False",
        "display_parental_controls_enabled": "True",
        "dropbox_link_account_poll": "https://authorize.kobo.com/{region}/{language}/LinkDropbox",
        "dropbox_link_account_start": "https://authorize.kobo.com/LinkDropbox/start",
        "ereaderdevices": "https://storeapi.kobo.com/v2/products/EReaderDeviceFeeds",
        "eula_page": "https://www.kobo.com/termsofuse?style=onestore",
        "exchange_auth": "https://storeapi.kobo.com/v1/auth/exchange",
        "external_book": "https://storeapi.kobo.com/v1/products/books/external/{Ids}",
        "facebook_sso_page": "https://authorize.kobo.com/signin/provider/Facebook/login?returnUrl=https://kobo.com/",
        "featured_list": "https://storeapi.kobo.com/v1/products/featured/{FeaturedListId}",
        "featured_lists": "https://storeapi.kobo.com/v1/products/featured",
        "featuredlist2": "https://storeapi.kobo.com/v2/products/list/featured",
        "fixed_layout_page_cache_enabled": "True",
        "free_books_page": {
            "EN": "https://www.kobo.com/{region}/{language}/p/free-ebooks",
            "FR": "https://www.kobo.com/{region}/{language}/p/livres-gratuits",
            "IT": "https://www.kobo.com/{region}/{language}/p/libri-gratuiti",
            "NL": "https://www.kobo.com/{region}/{language}/List/bekijk-het-overzicht-van-gratis-ebooks/QpkkVWnUw8sxmgjSlCbJRg",
            "PT": "https://www.kobo.com/{region}/{language}/p/livros-gratis",
        },
        "fte_feedback": "https://storeapi.kobo.com/v1/products/ftefeedback",
        "funnel_metrics": "https://storeapi.kobo.com/v1/funnelmetrics",
        "geography_data": "https://storeapi.kobo.com/v2/configuration/geography/country",
        "get_download_keys": "https://storeapi.kobo.com/v1/library/downloadkeys",
        "get_download_link": "https://storeapi.kobo.com/v1/library/downloadlink",
        "get_tests_request": "https://storeapi.kobo.com/v1/analytics/gettests",
        "giftcard_epd_redeem_url": "https://www.kobo.com/{storefront}/{language}/redeem-ereader",
        "giftcard_redeem_url": "https://www.kobo.com/{storefront}/{language}/redeem",
        "googledrive_link_account_start": "https://authorize.kobo.com/{region}/{language}/linkcloudstorage/provider/google_drive",
        "gpb_flow_enabled": "False",
        "help_page": "https://www.kobo.com/help",
        "image_host": base,
        "image_url_quality_template": img_quality_template,
        "image_url_template": img_template,
        "instapaper_enabled": "True",
        "instapaper_env_url": "https://www.instapaper.com/api/kobo",
        "instapaper_link_account_start": "https://authorize.kobo.com/{region}/{language}/linkinstapaper",
        "kobo_audiobooks_credit_redemption": "True",
        "kobo_audiobooks_enabled": "True",
        "kobo_audiobooks_orange_deal_enabled": "True",
        "kobo_audiobooks_subscriptions_enabled": "True",
        "kobo_display_price": "True",
        "kobo_dropbox_link_account_enabled": "True",
        "kobo_google_tax": "False",
        "kobo_googledrive_link_account_enabled": "True",
        "kobo_nativeborrow_enabled": "False",
        "kobo_onedrive_link_account_enabled": "False",
        "kobo_onestorelibrary_enabled": "False",
        "kobo_privacyCentre_url": "https://www.kobo.com/privacy",
        "kobo_redeem_enabled": "True",
        "kobo_shelfie_enabled": "False",
        "kobo_subscriptions_enabled": "True",
        "kobo_superpoints_enabled": "False",
        "kobo_wishlist_enabled": "True",
        "library_book": "https://storeapi.kobo.com/v1/user/library/books/{LibraryItemId}",
        "library_items": "https://storeapi.kobo.com/v1/user/library",
        "library_metadata": "https://storeapi.kobo.com/v1/library/{Ids}/metadata",
        "library_prices": "https://storeapi.kobo.com/v1/user/library/previews/prices",
        "library_search": "https://storeapi.kobo.com/v1/library/search",
        "library_sync": "https://storeapi.kobo.com/v1/library/sync",
        "love_dashboard_page": "https://www.kobo.com/{region}/{language}/kobosuperpoints",
        "love_points_redemption_page": "https://www.kobo.com/{region}/{language}/KoboSuperPointsRedemption?productId={ProductId}",
        "magazine_landing_page": "https://www.kobo.com/emagazines",
        "more_sign_in_options": "https://authorize.kobo.com/signin?returnUrl=https://kobo.com/#allProviders",
        "morebyauthor": "https://storeapi.kobo.com/v2/products/recommendations/morebyauthor",
        "notebooks": "https://storeapi.kobo.com/api/internal/notebooks",
        "notifications_registration_issue": "https://storeapi.kobo.com/v1/notifications/registration",
        "oauth_host": "https://oauth.kobo.com",
        "password_retrieval_page": "https://www.kobo.com/passwordretrieval.html",
        "personalizedrecommendations": "https://storeapi.kobo.com/v2/users/personalizedrecommendations",
        "pocket_link_account_start": "https://authorize.kobo.com/{region}/{language}/linkpocket",
        "post_analytics_event": "https://storeapi.kobo.com/v1/analytics/event",
        "ppx_purchasing_url": "https://purchasing.kobo.com",
        "privacy_page": "https://www.kobo.com/privacypolicy?style=onestore",
        "product_nextread": "https://storeapi.kobo.com/v1/products/{ProductIds}/nextread",
        "product_prices": "https://storeapi.kobo.com/v1/products/{ProductIds}/prices",
        "product_recommendations": "https://storeapi.kobo.com/v1/products/{ProductId}/recommendations",
        "product_reviews": "https://storeapi.kobo.com/v1/products/{ProductIds}/reviews",
        "productbyid": "https://storeapi.kobo.com/v2/products/itemDetailById/{ProductType}/{Id}",
        "productbyslug": "https://storeapi.kobo.com/v2/products/itemDetail/{ProductType}/{Slug}",
        "products": "https://storeapi.kobo.com/v1/products",
        "productstatebyid": "https://storeapi.kobo.com/v2/products/itemStateById/{ProductType}/{Id}",
        "productstatebyslug": "https://storeapi.kobo.com/v2/products/itemState/{ProductType}/{Slug}",
        "productsv2": "https://storeapi.kobo.com/v2/products",
        "provider_external_sign_in_page": "https://authorize.kobo.com/ExternalSignIn/{providerName}?returnUrl=https://kobo.com/",
        "purchase_buy": "https://www.kobo.com/checkoutoption/",
        "purchase_buy_templated": "https://www.kobo.com/{region}/{language}/checkoutoption/{ProductId}",
        "quickbuy_checkout": "https://storeapi.kobo.com/v1/store/quickbuy/{PurchaseId}/checkout",
        "quickbuy_create": "https://storeapi.kobo.com/v1/store/quickbuy/purchase",
        "rakuten_token_exchange": "https://storeapi.kobo.com/v1/auth/rakuten_token_exchange",
        "rating": "https://storeapi.kobo.com/v1/products/{ProductId}/rating/{Rating}",
        "reading_services_host": "https://readingservices.kobo.com",
        "reading_state": "https://storeapi.kobo.com/v1/library/{Ids}/state",
        "redeem_interstitial_page": "https://www.kobo.com",
        "reflowable_page_cache_enabled": "True",
        "registration_page": "https://authorize.kobo.com/signup?returnUrl=https://kobo.com/",
        "related": "https://storeapi.kobo.com/v2/products/recommendations/related",
        "related_items": "https://storeapi.kobo.com/v1/products/{Id}/related",
        "remaining_book_series": "https://storeapi.kobo.com/v1/products/books/series/{SeriesId}",
        "rename_tag": "https://storeapi.kobo.com/v1/library/tags/{TagId}",
        "review": "https://storeapi.kobo.com/v1/products/reviews/{ReviewId}",
        "review_sentiment": "https://storeapi.kobo.com/v1/products/reviews/{ReviewId}/sentiment/{Sentiment}",
        "shelfie_recommendations": "https://storeapi.kobo.com/v1/user/recommendations/shelfie",
        "sign_in_page": "https://auth.kobobooks.com/ActivateOnWeb",
        "social_authorization_host": "https://social.kobobooks.com:8443",
        "social_host": "https://social.kobobooks.com",
        # Plain hostname form, not markdown. These two values were once
        # copied out of a *rendered* version of the protocol documentation,
        # where the URL had been auto-linked, and the syntax came along. The
        # Kobo persists the Resources map into its own Kobo eReader.conf, so
        # "[www.kobo.com](https://www.kobo.com)" got written onto users'
        # physical devices, where it stays. Found in a conf from the field.
        "store_home": "www.kobo.com/{region}/{language}",
        "store_host": "www.kobo.com",
        "store_newreleases": "https://www.kobo.com/{region}/{language}/List/new-releases/961XUjtsU0qxkFItWOutGA",
        "store_search": "https://www.kobo.com/{region}/{language}/Search?Query={query}",
        "store_top50": "https://www.kobo.com/{region}/{language}/ebooks/Top",
        "subs_landing_page": "https://www.kobo.com/{region}/{language}/plus",
        "subs_management_page": "https://www.kobo.com/{region}/{language}/account/subscriptions",
        "subs_purchase_buy_templated": "https://www.kobo.com/{region}/{language}/Checkoutoption/{ProductId}/{TierId}",
        "subscription_publisher_price_page": "https://www.kobo.com/{region}/{language}/subscriptionpublisherprice",
        "tag_items": "https://storeapi.kobo.com/v1/library/tags/{TagId}/Items",
        "tags": "https://storeapi.kobo.com/v1/library/tags",
        "taste_profile": "https://storeapi.kobo.com/v1/products/tasteprofile",
        "terms_of_sale_page": "https://authorize.kobo.com/{region}/{language}/terms/termsofsale",
        "topproducts": "https://storeapi.kobo.com/v2/products/list/topproducts",
        "tracking": "https://storeapi.kobo.com/v2/tracking/searchperformed",
        "update_accessibility_to_preview": "https://storeapi.kobo.com/v1/library/{EntitlementIds}/preview",
        "use_one_store": "True",
        "user_currencyconversion": "https://storeapi.kobo.com/v1/user/currency/convert",
        "user_loyalty_benefits": "https://storeapi.kobo.com/v1/user/loyalty/benefits",
        "user_platform": "https://storeapi.kobo.com/v1/user/platform",
        "user_profile": "https://storeapi.kobo.com/v1/user/profile",
        "user_ratings": "https://storeapi.kobo.com/v1/user/ratings",
        "user_recommendations": "https://storeapi.kobo.com/v1/user/recommendations",
        "user_reviews": "https://storeapi.kobo.com/v1/user/reviews",
        "user_tasteprofile_complete": "https://storeapi.kobo.com/v2/user/tasteprofile/complete",
        "user_tasteprofile_genre": "https://storeapi.kobo.com/v2/user/tasteprofile/genre",
        "user_wishlist": "https://storeapi.kobo.com/v1/user/wishlist",
        "userguide_host": "https://ereaderfiles.kobo.com",
        "wishlist_page": "https://www.kobo.com/{region}/{language}/account/wishlist",
    }
    # Suppress unused-variable warning for prefix; the mirror-Komga
    # strategy makes the device follow api_endpoint directly for all
    # /v1/ paths, so we don't need to splice prefix into Resources.
    del prefix

    return jsonify({"Resources": resources})


def _public_base_url() -> str:
    """The URL the Kobo will use to reach us. Reads COLOPHON_PUBLIC_URL
    when set, otherwise falls back to request.host_url.

    Why we can't trust request.host_url alone: the Kobo Libra Color
    sends Host: 192.168.1.100 (no port) even when api_endpoint includes
    :5055, so Flask reconstructs host_url without the port. URLs we
    bake into responses then point at port 80 and silent-fail when
    the device follows them. The env var sidesteps this entirely.
    """
    explicit = os.environ.get("COLOPHON_PUBLIC_URL", "").rstrip("/")
    return explicit or request.host_url.rstrip("/")


def _token_from_path() -> str | None:
    """Extract the token from /kobo/<token>/... — used from inside
    routes after auth has already passed."""
    parts = request.path.split("/", 3)
    return parts[2] if len(parts) >= 3 else None


@kobo_bp.route("/<token>/v1/affiliate")
@require_device
def affiliate(device):
    """Stub for the Kobo affiliate/referral endpoint. The real Kobo
    store returns affiliate tracking data here; if we let the catch-all
    proxy forward to storeapi.kobo.com without proper signing it
    answers 400, and the device then loops on affiliate forever and
    never moves on to /v1/auth/device or /v1/library/sync. Returning a
    minimal 200 lets it proceed."""
    return jsonify({"Name": "Kobo"})


@kobo_bp.route("/<token>/v1/auth/device", methods=["POST"])
@require_device
def auth_device(device):
    """Token refresh handshake. The Kobo sends its DeviceId etc;
    we just return synthetic tokens. Real auth is by URL-path-key."""
    return jsonify({
        "AccessToken": "colophon-stub-access-token",
        "RefreshToken": "colophon-stub-refresh-token",
        "TokenType": "Bearer",
        "TrackingId": str(uuid.uuid4()),
        "UserKey": f"device-{device.id}",
    })


@kobo_bp.route("/<token>/v1/auth/refresh", methods=["POST"])
@require_device
def auth_refresh(device):
    return jsonify({
        "AccessToken": "colophon-stub-access-token",
        "RefreshToken": "colophon-stub-refresh-token",
        "TokenType": "Bearer",
        "TrackingId": str(uuid.uuid4()),
        "UserKey": f"device-{device.id}",
    })


# ---------------------------------------------------------------------------
# Library sync — the heart of Phase 1
# ---------------------------------------------------------------------------

def _epub_items_query():
    """All LibraryItems whose file extension is an EPUB variant.
    Extensions are stored lowercased and with leading dot by the scanner."""
    patterns = list(EPUB_EXTENSIONS) + [ext.lstrip(".") for ext in EPUB_EXTENSIONS]
    return LibraryItem.query.filter(
        or_(*[LibraryItem.extension == ext for ext in patterns])
    )


def _entitlement_dtos(item: LibraryItem, base_url: str, token: str) -> dict:
    """Build a NewEntitlement wrapper for one LibraryItem."""
    from app.services.kobo_kepub import resolve_kepubify_path

    # Cache the UUID in its indexed column while we have the item in hand —
    # the device is about to ask for this book's cover by exactly this value.
    book_uuid = _stamp_kobo_book_id(item)
    last_modified = _iso(item.updated_at)
    created = _iso(item.created_at)
    download_url = f"{base_url}/kobo/{token}/v1/books/{item.id}/file/epub"

    # Kobo silently skips metadata updates when Description is null or
    # empty (per Komga's KoboDtoDao comment). Force at least a single
    # space so the device commits the row.
    description = (item.description or "").strip() or " "

    # Komga uses "KEPUB" when a kepubify binary is reachable, "EPUB3"
    # otherwise. We do the same — the actual conversion is handled
    # on-demand by book_file().
    download_format = "KEPUB" if resolve_kepubify_path() else "EPUB3"

    # PublicationDate must be a real ISO 8601 datetime with timezone;
    # the embedded item.published_date is often a year-only string or
    # missing entirely, so normalise to created when we can't trust it.
    published = item.published_date
    if not published or len(str(published)) < 10:
        publication_date = created
    else:
        # Pad year-only / date-only values out to a full timestamp.
        s = str(published)
        if len(s) == 4:
            publication_date = f"{s}-01-01T00:00:00.000Z"
        elif len(s) == 10:
            publication_date = f"{s}T00:00:00.000Z"
        else:
            publication_date = s

    contributors = []
    contributor_roles = []
    if item.author:
        for name in [a.strip() for a in item.author.split(",") if a.strip()]:
            contributors.append(name)
            contributor_roles.append({"Name": name, "Role": "Author"})

    series_obj = None
    if item.series:
        num_float = _series_number_float(item.series_index)
        series_obj = {
            "Name": item.series,
            # Komga's DTO has Number as a string ("3") and NumberFloat as
            # a float (3.0). We had both as float, which the device
            # rejects type-strictly — symptom: Kobo fetches metadata
            # but never proceeds to /file/epub.
            "Number": str(item.series_index) if item.series_index else "",
            "NumberFloat": num_float,
            "Id": str(uuid.uuid5(_KOBO_UUID_NAMESPACE, f"series-{item.series}")),
        }

    book_entitlement = {
        "Accessibility": "Full",
        "ActivePeriod": {"From": created},
        "Created": created,
        "CrossRevisionId": book_uuid,
        "Id": book_uuid,
        "IsHiddenFromArchive": False,
        "IsLocked": False,
        "IsRemoved": False,
        "LastModified": last_modified,
        "OriginCategory": "Imported",
        "RevisionId": book_uuid,
        "Status": "Active",
    }

    book_metadata = {
        "Categories": ["00000000-0000-0000-0000-000000000001"],
        "Contributors": contributors,
        "ContributorRoles": contributor_roles,
        "CoverImageId": _cover_image_id(item, book_uuid),
        "CrossRevisionId": book_uuid,
        "CurrentDisplayPrice": {"CurrencyCode": "USD", "TotalAmount": 0},
        "CurrentLoveDisplayPrice": {"TotalAmount": 0},
        "Description": description,
        "DownloadUrls": [
            {
                "Format": download_format,
                "Url": download_url,
                "Size": item.size_bytes or 0,
                "Platform": "Generic",
                "DrmType": "None",
            }
        ],
        "EntitlementId": book_uuid,
        "ExternalIds": [],
        "Genre": "00000000-0000-0000-0000-000000000001",
        "IsEligibleForKoboLove": False,
        "IsInternetArchived": False,
        "IsPreOrder": False,
        "IsSocialEnabled": True,
        "Language": (item.language or "en")[:2],
        "PhoneticPronunciations": {},
        "PublicationDate": publication_date,
        "Publisher": {"Imprint": "", "Name": item.publisher or "Colophon"},
        "RevisionId": book_uuid,
        "Title": item.title or item.file_name or "Untitled",
        "WorkId": book_uuid,
    }
    if series_obj:
        book_metadata["Series"] = series_obj

    state_last_modified = _iso(item.read_last_modified) if item.read_last_modified else last_modified
    current_bookmark = {
        "LastModified": state_last_modified,
        # The device's own Location echoed back verbatim, or null — never a
        # fabricated Source (see _faithful_location). Null lets the Kobo keep
        # its intact local bookmark; Komga sends null here too.
        "Location": _faithful_location(item),
        "ProgressPercent": item.read_progress,
        "ContentSourceProgressPercent": item.read_progress,
    }
    reading_state = {
        "Created": created,
        "CurrentBookmark": current_bookmark,
        "EntitlementId": book_uuid,
        "LastModified": state_last_modified,
        "PriorityTimestamp": state_last_modified,
        "StatusInfo": {
            "LastModified": state_last_modified,
            "Status": item.read_status or "ReadyToRead",
            "TimesStartedReading": int(item.times_started or 0),
        },
        "Statistics": {
            "LastModified": state_last_modified,
            "SpentReadingMinutes": 0,
            "RemainingTimeMinutes": 0,
        },
    }

    full = {
        "BookEntitlement": book_entitlement,
        "BookMetadata": book_metadata,
        "ReadingState": reading_state,
    }
    return full


def _new_entitlement_wrapper(item: LibraryItem, base_url: str, token: str) -> dict:
    return {"NewEntitlement": _entitlement_dtos(item, base_url, token)}


def _changed_entitlement_wrapper(item: LibraryItem, base_url: str, token: str) -> dict:
    return {"ChangedEntitlement": _entitlement_dtos(item, base_url, token)}


def _changed_reading_state_wrapper(item: LibraryItem, base_url: str, token: str) -> dict:
    """Progress-only update. Carries just the ReadingState, so the device
    advances its bookmark without discarding the downloaded file. Sending a
    full ChangedEntitlement here (which has DownloadUrls) makes the Kobo
    archive and re-download the book on every sync — the bug this avoids."""
    dtos = _entitlement_dtos(item, base_url, token)
    return {"ChangedReadingState": {"ReadingState": dtos["ReadingState"]}}


def _deleted_entitlement_wrapper(book_uuid: str) -> dict:
    """The Kobo expects a minimal BookEntitlement for deletions.

    Takes the UUID rather than an item id: by the time we withdraw a book its
    row is usually gone, so the identity has to come from what we recorded when
    we shipped it (``KoboBookState.revision_id``).
    """
    now = _iso(None)
    return {
        "DeletedEntitlement": {
            "Accessibility": "Full",
            "ActivePeriod": {"From": now},
            "Created": now,
            "CrossRevisionId": book_uuid,
            "Id": book_uuid,
            "IsHiddenFromArchive": True,
            "IsLocked": False,
            "IsRemoved": True,
            "LastModified": now,
            "OriginCategory": "Imported",
            "RevisionId": book_uuid,
            "Status": "Active",
        }
    }


def _series_number_float(value):
    if not value:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@kobo_bp.route("/<token>/v1/library/sync")
@require_device
def library_sync(device):
    """Phase 2: delta sync.

    The Kobo sends back the ``x-kobo-synctoken`` we issued on the
    previous response. We return only items whose ``updated_at`` is
    newer, paginated at SYNC_PAGE_SIZE per request. Books that
    disappeared from the library since the device last saw them are
    sent as DeletedEntitlement on the first page of the run.
    """
    touch_device(device, mark_sync=True)

    base_url = _public_base_url()
    token = _token_from_path()

    incoming = SyncToken.parse(request.headers.get("x-kobo-synctoken"))
    # Read SYNC_PAGE_SIZE at request time (not at function-def time) so
    # tests can monkeypatch it via the module attribute.
    from app.services import kobo_sync as _kobo_sync
    from app.services.app_settings import get_setting, set_setting

    # One-shot escape hatch for the mass-delete guard. Without it the guard is
    # a trap you can't get out of: it suppresses the delete, leaves the stale
    # bookkeeping rows in place, and re-suppresses the same delete on every
    # later sync. Armed by the operator when the library really did shrink.
    allow_mass_delete = str(get_setting("KOBO_ALLOW_MASS_DELETE", "")).lower() in (
        "1", "true", "yes", "on",
    )
    delta = compute_delta(
        device.id,
        incoming,
        _epub_items_query,
        page_size=_kobo_sync.SYNC_PAGE_SIZE,
        scan_budget=_kobo_sync.SYNC_SCAN_BUDGET,
        allow_mass_delete=allow_mass_delete,
    )
    if allow_mass_delete and delta.deleted_item_ids:
        # Spend it — a standing permission to mass-delete is the hazard the
        # guard exists to prevent.
        set_setting("KOBO_ALLOW_MASS_DELETE", "")
        logger.warning(
            "Kobo sync: mass-delete unblock consumed (%d deletes emitted to "
            "device=%s); the guard is armed again.",
            len(delta.deleted_item_ids), device.name,
        )

    # A withdrawal has to quote the UUID the device was given, and by now the
    # book's row is gone — so the only source is what we recorded when we
    # shipped it. A ledger row without one cannot be named at all. There is no
    # fallback: the previous code called _book_uuid(item_id) with an integer,
    # which reads .book_uid off an int and takes the whole sync down with a
    # 500 rather than losing one withdrawal.
    withdrawals = []
    unnameable = []
    for item_id in delta.deleted_item_ids:
        revision = delta.deleted_revisions.get(item_id)
        if not revision:
            unnameable.append(item_id)
            continue
        withdrawals.append(_deleted_entitlement_wrapper(revision))
    if unnameable:
        logger.warning(
            "Kobo sync: skipped %d withdrawal(s) for device=%s — no revision "
            "was recorded when those books were sent, so there is no id to "
            "quote. Their bookkeeping is dropped below so this does not "
            "repeat every sync; the entitlements stay on the device.",
            len(unnameable), device.name,
        )

    payload = (
        [_new_entitlement_wrapper(item, base_url, token) for item in delta.new_items]
        + [_changed_entitlement_wrapper(item, base_url, token) for item in delta.changed_items]
        + [_changed_reading_state_wrapper(item, base_url, token) for item in delta.reading_state_items]
        + withdrawals
    )

    # Persist what we just sent so the next sync knows
    record_sync(
        device.id,
        delta.new_items + delta.changed_items + delta.reading_state_items,
        _book_uuid,
    )
    forget_items(device.id, delta.deleted_item_ids)

    logger.info(
        "Kobo sync: device=%s new=%d changed=%d reading=%d deleted=%d "
        "scanned=%d more=%s",
        device.name,
        len(delta.new_items),
        len(delta.changed_items),
        len(delta.reading_state_items),
        len(delta.deleted_item_ids),
        delta.scanned,
        delta.has_more,
    )
    if delta.blocked_mass_delete:
        logger.warning(
            "Kobo sync: device=%s has stale books Colophon can no longer "
            "match, but the delete signal was suppressed as implausible. "
            "Verify the library, then set KOBO_ALLOW_MASS_DELETE to let the "
            "next sync through.",
            device.name,
        )

    response = jsonify(payload)
    response.headers["x-kobo-sync"] = "continue" if delta.has_more else "done"
    response.headers["x-kobo-synctoken"] = delta.next_token.encode()
    response.headers["x-kobo-apitoken"] = "e30="  # base64("{}") — placeholder
    return response


@kobo_bp.route("/<token>/v1/library/<book_id>/metadata")
@require_device
def library_metadata(device, book_id):
    """Returns fresh download URL for a single book (called by the
    device just before download). book_id is the UUID we minted at
    sync time, not the raw DB primary key — use the reverse lookup."""
    item = _find_item_by_uuid(book_id)
    if item is None:
        return jsonify({"error": "not_found"}), 404
    base_url = _public_base_url()
    token = _token_from_path()
    full = _entitlement_dtos(item, base_url, token)
    return jsonify([full["BookMetadata"]])


# ---------------------------------------------------------------------------
# Book file streaming
# ---------------------------------------------------------------------------

@kobo_bp.route("/<token>/v1/books/<int:book_id>/file/epub")
@require_device
def book_file(device, book_id):
    """Stream the book to the Kobo, converted to KEPUB if kepubify
    is available (better reading-position tracking on-device).
    Falls back to raw EPUB if conversion is unavailable or fails."""
    item = LibraryItem.query.get(book_id)
    if item is None or not item.file_path:
        abort(404)
    if not os.path.exists(item.file_path):
        logger.warning("Kobo download: file missing on disk: %s", item.file_path)
        abort(404)

    # Already a .kepub.epub? Serve as-is.
    ext = (item.extension or "").lower()
    if ext in (".kepub", ".kepub.epub"):
        return send_file(
            item.file_path,
            mimetype="application/epub+zip",
            as_attachment=True,
            download_name=os.path.basename(item.file_path),
        )

    kepub_path = convert_epub_to_kepub(item.id, item.file_path)
    if kepub_path and os.path.exists(kepub_path):
        download_name = os.path.basename(item.file_path).rsplit(".", 1)[0] + ".kepub.epub"
        return send_file(
            kepub_path,
            mimetype="application/epub+zip",
            as_attachment=True,
            download_name=download_name,
        )

    # Fallback: raw EPUB. The Kobo accepts it (position tracking degraded).
    logger.info("Kobo download: kepubify unavailable, serving raw EPUB for book %d", item.id)
    return send_file(
        item.file_path,
        mimetype="application/epub+zip",
        as_attachment=True,
        download_name=os.path.basename(item.file_path),
    )


# ---------------------------------------------------------------------------
# Cover thumbnails
# ---------------------------------------------------------------------------

@kobo_bp.route("/<token>/v1/books/<book_id>/thumbnail/<int:width>/<int:height>/<is_grey>/image.jpg")
@kobo_bp.route("/<token>/v1/books/<book_id>/thumbnail/<int:width>/<int:height>/<int:quality>/<is_grey>/image.jpg")
@require_device
def book_thumbnail(device, book_id, width, height, is_grey, quality=85):
    """Serve the book's cover, downscaled to the width the Kobo asked for.

    Originals are large — several MB is common — and the device fetches one
    cover per book. A few hundred books is then hundreds of MB over WiFi,
    which is exactly why the cover phase feels hung. get_or_make_thumbnail
    caches on disk and returns None if Pillow is missing or generation
    fails; then we send the original.
    """
    from app.services.cover_thumbs import get_or_make_thumbnail, snap_width

    item = _find_item_by_uuid(book_id)
    cover_path = _cover_file(item) if item is not None else None
    if cover_path is None:
        abort(404)

    # Snap against the allowlist — the device asks for arbitrary widths and
    # each unique one would otherwise be its own cache file.
    thumb = get_or_make_thumbnail(cover_path, snap_width(width))
    return send_file(thumb or cover_path, mimetype="image/jpeg")


def _cover_image_id(item, book_uuid: str) -> str:
    """The ImageId for this book's cover — versioned with the file's mtime.

    The device builds the thumbnail URL out of this value and the template
    it got from /v1/initialization. A constant value means a constant
    address, and then the Kobo has no reason to re-fetch an image it already
    has: it shows its cached cover forever, even after we fixed the file on
    the server.

    The protocol allows it — ImageId is "whatever you put in
    BookMetadata.CoverImageId" (implementation guide §4.7), and Komga sends
    non-UUID values itself. _find_item_by_uuid strips the suffix, so devices
    already carrying the old unversioned form keep working.

    Note this cannot repair a book already on the device on its own: the
    Kobo fetches covers only when it ingests an entitlement, and the
    protocol has no cover-only signal. Settings → Kobo → "Force full
    resync" is the one-time remedy for a library with wrong covers out.
    """
    path = _cover_file(item)
    if not path:
        return book_uuid
    try:
        return f"{book_uuid}-v{int(os.stat(path).st_mtime)}"
    except OSError:
        return book_uuid


def _cover_file(item) -> str | None:
    """Absolute path to the cover, or None. cover_path is absolute in
    practice, but resolve relative values against COVER_DIR so a stat() can
    never silently miss."""
    path = getattr(item, "cover_path", None)
    if not path:
        return None
    if not os.path.isabs(path):
        path = os.path.join(current_app.config["COVER_DIR"], path)
    return path if os.path.exists(path) else None


def _find_item_by_uuid(image_id: str) -> LibraryItem | None:
    """Image IDs in the protocol are the UUIDs we minted in _book_uuid.

    The brute-force reverse lookup used to run on *every* thumbnail request:
    a full table load plus a uuid5 per book, thousands of times over during
    one cover phase. The UUID is stamped into an indexed column when the
    entitlement is built, so the common path is now a single indexed hit;
    brute force stays as the fallback and stamps as it goes.
    """
    # Cover requests carry a versioned id (<uuid>-v<mtime>, see
    # _cover_image_id) so a swapped cover gets a new address. Strip it here;
    # the book's identity is still the UUID. Anchored and digits-only, so a
    # UUID can never match it — "v" is not a hex digit.
    image_id = _COVER_VERSION_SUFFIX.sub("", image_id or "")
    if not image_id:
        return None

    row = db.session.execute(
        text("SELECT id FROM library_items WHERE kobo_book_id = :bid LIMIT 1"),
        {"bid": image_id},
    ).fetchone()
    if row:
        item = LibraryItem.query.get(row[0])
        if item is not None:
            return item

    # Some Kobo paths still use raw IDs.
    if image_id.isdigit():
        item = LibraryItem.query.get(int(image_id))
        if item:
            return item

    for item in _epub_items_query().all():
        if _book_uuid(item) == image_id:
            _stamp_kobo_book_id(item)
            db.session.commit()
            return item
    return None


def _stamp_kobo_book_id(item) -> str:
    """Record the item's device-facing UUID in the indexed column.

    Does not commit — the caller owns the transaction (the sync route
    commits once via record_sync).
    """
    bid = _book_uuid(item)
    if getattr(item, "kobo_book_id", None) != bid:
        db.session.execute(
            text("UPDATE library_items SET kobo_book_id = :bid WHERE id = :iid"),
            {"bid": bid, "iid": item.id},
        )
    return bid


# ---------------------------------------------------------------------------
# Reading state — Phase 3
# ---------------------------------------------------------------------------
#
# The Kobo PUTs to /v1/library/<book_uuid>/state every page turn. We treat
# the per-book row in `library_items` as the single source of truth for
# progress (see docs/kobo-sync-design.md §11 — "Progress is library-state,
# not device-state"). The handler is registered before `store_proxy` so it
# shadows the catch-all stub.

def _build_state_response(item: LibraryItem) -> dict:
    """Render a saved LibraryItem as the ReadingState DTO the Kobo expects
    back on GET /v1/library/<uuid>/state. Shape matches the ReadingState
    block we ship in /library/sync entitlements."""
    book_uuid = _book_uuid(item)
    last_modified = _iso(item.read_last_modified or item.updated_at)
    created = _iso(item.created_at)
    current_bookmark = {
        "LastModified": last_modified,
        # The device's own Location echoed back verbatim, or null — never a
        # fabricated Source (see _faithful_location). Null lets the Kobo keep
        # its intact local bookmark; Komga sends null here too.
        "Location": _faithful_location(item),
        "ProgressPercent": item.read_progress,
        "ContentSourceProgressPercent": item.read_progress,
    }
    return {
        "Created": created,
        "CurrentBookmark": current_bookmark,
        "EntitlementId": book_uuid,
        "LastModified": last_modified,
        "PriorityTimestamp": last_modified,
        "StatusInfo": {
            "LastModified": last_modified,
            "Status": item.read_status or "ReadyToRead",
            "TimesStartedReading": int(item.times_started or 0),
        },
        "Statistics": {
            "LastModified": last_modified,
            "SpentReadingMinutes": 0,
            "RemainingTimeMinutes": 0,
        },
    }


@kobo_bp.route("/<token>/v1/library/<book_id>/state", methods=["GET"])
@require_device
def get_reading_state(device, book_id):
    """Return the saved reading state to the device. The Kobo polls this
    before deciding whether to PUT its local state — if we 404 or return
    `{}` (which the catch-all does) the device assumes the server has no
    state and overwrites ours with its local default (often ReadyToRead
    for books the device hasn't actively tracked yet). Returning the
    saved DTO breaks that loop and lets a Colophon-side "Mark as read"
    survive a sync.
    """
    item = _find_item_by_uuid(book_id)
    if item is None:
        return jsonify({}), 200
    return jsonify({"ReadingStates": [_build_state_response(item)]})


@kobo_bp.route("/<token>/v1/library/<book_id>/state", methods=["PUT"])
@require_device
def update_reading_state(device, book_id):
    """Persist a reading-state PUT from a Kobo onto the LibraryItem.

    Returns 200 + {} regardless of whether the update was accepted —
    the Kobo doesn't differentiate, and we don't want a stuck book to
    block sync on the device.

    Rules:
      - Unknown UUIDs are acknowledged silently (might be from a
        previous server's catalogue still cached on the device).
      - Status is monotonic: ReadyToRead < Reading < Finished. A lower-
        ranked incoming status is dropped, regardless of timestamp.
      - Equal-or-higher status follows last-write-wins on
        ``LastModified``: an older timestamp loses to the existing row.
      - ``read_started_at`` / ``times_started`` are populated on the
        first transition into ``Reading``; ``read_finished_at`` on the
        first transition into ``Finished``.
    """
    from app.models import db

    item = _find_item_by_uuid(book_id)
    if item is None:
        # Not a UUID we ever minted — a sideloaded book, or an entitlement
        # from an earlier catalogue the device still holds. Its state can
        # never sync; say so, because silence here makes the book look like
        # it simply refuses to update (see docs/kobo-reading-state-sync.md).
        logger.warning(
            "Kobo state PUT: unknown book UUID %s from device=%s — sideloaded "
            "or foreign entitlement, reading state dropped",
            book_id, device.name,
        )
        return jsonify({}), 200

    payload = request.get_json(silent=True) or {}

    # Body shape verified in production 2026-05-23 — Kobo Libra Color
    # firmware 4.45.23684 sends {"ReadingStates":[{...}]} with the fields
    # we expect. Keep the debug log available for future firmware
    # surprises, but don't flood normal-level output.
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "Kobo state PUT body[:600]=%s",
            request.get_data(as_text=True)[:600],
        )

    # Empirically the Kobo wraps the actual state in a ReadingStates
    # array: {"ReadingStates": [ { StatusInfo, CurrentBookmark, ... } ]}.
    # Komga unwraps the same way. Older flat shape ({StatusInfo: ...} at
    # the top level) is supported as a fallback so future firmware shifts
    # don't silently break parsing.
    if isinstance(payload.get("ReadingStates"), list) and payload["ReadingStates"]:
        payload = payload["ReadingStates"][0] or {}

    status_info = payload.get("StatusInfo") or {}
    bookmark = payload.get("CurrentBookmark") or {}
    location = bookmark.get("Location")

    incoming_status = status_info.get("Status") or item.read_status or "ReadyToRead"
    incoming_mod = (
        _parse_iso(payload.get("LastModified"))
        or _parse_iso(status_info.get("LastModified"))
        or _parse_iso(bookmark.get("LastModified"))
    )

    progress = bookmark.get("ProgressPercent")
    if progress is None:
        progress = bookmark.get("ContentSourceProgressPercent")
    # Capture the WHOLE Location object (Value + Type + Source), not just Value,
    # so it can be stored verbatim and echoed back unchanged for exact resume.
    # Empty/missing Location -> None: the stored full location is left intact.
    incoming_location = location if isinstance(location, dict) and location else None

    # Monotonic / last-write-wins rules live in the shared helper so the
    # in-browser reader enforces them identically (services/reading_state.py).
    applied = apply_reading_state(
        item,
        incoming_status,
        progress=progress,
        location=incoming_location,
        modified_at=incoming_mod,
    )
    # Remember where the device is, apart from how far it has been — before
    # the dropped branch below, not after it. Progress is furthest-read-wins,
    # position last-write-wins, and the two readers measure percent on
    # different scales: the Kobo calls a sentence 18 % that a KOSync device
    # called 19.4 %, so reading on past it still arrives as "lower" and is
    # dropped. Recording the position only on an applied PUT threw away every
    # page read on the Kobo after another reader had been there.
    #
    # But a report is not a position unless the device has moved: a Kobo
    # parked since October synced and took the position back from another
    # reader, with nothing in its percentage or timestamp to tell
    # (services/device_positions.py). Recording also needs a resolvable span
    # (the KEPUB); otherwise the reader falls back to _resume_anchor as before.
    if incoming_location and incoming_location.get("Source") and incoming_location.get("Value"):
        from app.services.kobo_location import offset_for_span
        from app.services.page_map import load_page_map, page_for_position
        from app.services.reading_state import record_position

        pos_source = posixpath.normpath(str(incoming_location["Source"]).split("#", 1)[0])
        place = f"{pos_source}#{incoming_location['Value']}"
        verdict = classify("kobo", device.id, item, place)
        server_pos = read_position(item)  # before anything is written
        remember("kobo", device.id, item, place)

        # Standing on the span of the position we already hold: the device
        # adopted what we sent (or this is its own earlier report). Keep ours,
        # which is exact where a span start is not.
        echo = False
        if server_pos and server_pos.get("source") and server_pos.get("offset") is not None:
            held = location_for_offset(item, server_pos["source"], int(server_pos["offset"]))
            echo = held is not None and (
                held["Source"], str(held["Value"])
            ) == (pos_source, str(incoming_location["Value"]))

        # A book the device had before device_positions existed tells us
        # nothing about movement, so it may only replace a Kobo position.
        unmoved = verdict == "same" or (
            verdict == "unknown"
            and server_pos is not None
            and server_pos.get("origin") != "kobo"
        )
        if not echo and not unmoved:
            pos_offset = offset_for_span(item, incoming_location["Source"], incoming_location["Value"])
            if pos_offset is not None:
                at_dt = incoming_mod or datetime.utcnow()
                record_position(
                    item,
                    source=pos_source,
                    offset=pos_offset,
                    percent=_as_float(progress),
                    at_ms=int((at_dt - datetime(1970, 1, 1)).total_seconds() * 1000),
                    origin="kobo",
                    page=page_for_position(load_page_map(item, build=False), pos_source, pos_offset),
                )
        elif not echo and server_pos and server_pos.get("source"):
            # Parked somewhere other than the latest position, so it has to be
            # sent there: the Kobo only takes a state newer than its own. Set
            # after apply_reading_state, so it also wins when the PUT applied.
            # Both return paths below commit.
            item.read_last_modified = datetime.utcnow()
            logger.info(
                "Kobo state PUT: book_id=%s device=%s has not moved since its "
                "last report — keeping the position from %s and re-asserting "
                "so the device goes there",
                book_id, device.name, server_pos.get("origin"),
            )

    if not applied:
        logger.info(
            "Kobo state PUT: dropped (monotonic/older) book_id=%s device=%s "
            "current=%s/%s incoming=%s/%s",
            book_id, device.name, item.read_status, item.read_progress,
            incoming_status, progress,
        )
        # Dropping is only half the job. The Kobo resolves conflicts by
        # timestamp while we resolve by furthest-read, so whenever we override
        # the device it will keep ignoring our state until ours looks newer
        # than its own — and its own keeps getting newer every time it reports.
        # Re-assert as of now so the next sync out-ranks the device's local
        # copy. Without this the two never converge: we refuse its lower
        # progress, it refuses our older timestamp, and every re-sync repeats
        # the standoff. Progress, status and the stored Location are untouched
        # — only the "as of when do we claim this" marker moves. What goes back
        # is the latest position: the device's own if it was recorded above,
        # otherwise the one it has to move to.
        if incoming_mod is None or not item.read_last_modified or (
            incoming_mod >= item.read_last_modified
        ):
            item.read_last_modified = datetime.utcnow()
            logger.info(
                "Kobo state PUT: re-asserting our state for book_id=%s "
                "(device timestamp was newer than ours, so it would have "
                "ignored the correction)",
                book_id,
            )
        db.session.commit()
        return jsonify({}), 200

    db.session.commit()
    logger.info(
        "Kobo state PUT: book_id=%s device=%s status=%s progress=%s",
        book_id, device.name, item.read_status, item.read_progress,
    )
    return jsonify({}), 200


# ---------------------------------------------------------------------------
# Catch-all stub for unhandled Kobo endpoints
# ---------------------------------------------------------------------------

@kobo_bp.route(
    "/<token>/<path:rest>",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
)
@require_device
def store_proxy(device, rest):
    """Stub for any endpoint we don't explicitly handle.

    We used to forward to storeapi.kobo.com here, but the real store
    rejects unsigned requests with 4xx, which makes some firmwares
    treat the whole sync as broken and loop on affiliate+init forever.
    Returning an empty 200 instead lets the device move on. The user
    loses store browsing (which never worked over our proxy anyway)
    but sync works.

    Every fall-through is logged at WARNING so we can see which
    endpoints the device wants and add proper handlers for them.
    """
    logger.warning(
        "Kobo store_proxy fallthrough: %s %s args=%s",
        request.method, rest, dict(request.args),
    )
    return jsonify({}), 200
