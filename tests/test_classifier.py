# Shopify customer-type auto-classification (abandoned_cart | reorder | win_back).
from datetime import datetime, timezone, timedelta
from shopify_client import ShopifyClient


def _clf():
    # bypass __init__ (which requires Shopify creds) — we only test detect_customer_type
    return ShopifyClient.__new__(ShopifyClient)


def test_open_checkout_is_abandoned_cart():
    clf = _clf()
    t, _ = clf.detect_customer_type(
        {"id": 1, "email": "a@x.com"},
        [{"customer": {"id": 1}, "line_items": [{"title": "V", "price": "1", "quantity": 1}]}],
        [])
    assert t == "abandoned_cart"


def test_recent_order_is_reorder():
    clf = _clf(); now = datetime.now(timezone.utc)
    t, _ = clf.detect_customer_type(
        {"id": 2}, [],
        [{"created_at": (now - timedelta(days=15)).isoformat(), "line_items": []}])
    assert t == "reorder"


def test_old_order_is_win_back():
    clf = _clf(); now = datetime.now(timezone.utc)
    t, _ = clf.detect_customer_type(
        {"id": 3}, [],
        [{"created_at": (now - timedelta(days=120)).isoformat(), "line_items": []}])
    assert t == "win_back"
