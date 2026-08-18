# store_client.py - Multi-store integration.
#   • sync_stores()          — pull the store list and store it (stores table)
#   • fetch_and_store_carts() — pull one store's abandoned carts and store them
#   • sync_all_carts()       — loop every store (used by the scheduler)
#
# Replaces the old single demo4 feed with the store-wise carts API.

import os
import logging
from typing import Dict, List, Optional

import httpx

import pg_database as pg

logger = logging.getLogger(__name__)

STORES_API_URL    = os.getenv("STORES_API_URL",    "https://dev.ecomm.apps.aivoicecart.vcto.in/api/stores")
CARTS_API_URL     = os.getenv("CARTS_API_URL",     "https://dev.ecomm.apps.aivoicecart.vcto.in/api/carts")
UPDATE_CART_URL   = os.getenv("UPDATE_CART_URL",   "https://dev.ecomm.apps.aivoicecart.vcto.in/api/update-cart")
SEND_CHECKOUT_URL = os.getenv("SEND_CHECKOUT_URL", "https://dev.ecomm.apps.aivoicecart.vcto.in/api/send-checkout")
STORES_MASTER_KEY = os.getenv("STORES_MASTER_KEY", "aicalling_master_k3y_2026")


async def update_cart(store_id, cart_id, caller_id=None, calling_status: str = "completed",
                      call_summary: str = "Customer interested") -> Dict:
    """
    Notify the store backend that the call is done and it should email the customer the
    order-process link. Fire-and-return: used by the in-call `process_order` tool.
    Sends both cart_id and caller_id so the backend can match either.
    """
    payload = {
        "store_id":       str(store_id),
        "cart_id":        cart_id,
        "calling_status": calling_status,
        "call_summary":   call_summary,
    }
    if caller_id is not None:
        payload["caller_id"] = caller_id
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(UPDATE_CART_URL, json=payload)
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "")
            body  = resp.json() if ctype.startswith("application/json") else resp.text
        logger.info(f"[UPDATE-CART] ok store={store_id} cart={cart_id} status={calling_status}")
        return {"ok": True, "response": body}
    except Exception as e:
        logger.error(f"[UPDATE-CART] error store={store_id} cart={cart_id}: {e}")
        return {"ok": False, "message": str(e)}


async def send_checkout(store_id, caller_id) -> Dict:
    """
    Trigger the store backend to email the customer their checkout/order-process link.
    This is the actual email trigger for the `process_order` in-call tool — called
    right after the customer gives an explicit yes (see update_cart() above, which
    only records calling_status/call_summary for tracking).
    """
    try:
        caller_id_val = int(caller_id)
    except (TypeError, ValueError):
        caller_id_val = caller_id
    payload = {"store_id": str(store_id), "caller_id": caller_id_val}
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(SEND_CHECKOUT_URL, json=payload)
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "")
            body  = resp.json() if ctype.startswith("application/json") else resp.text
        logger.info(f"[SEND-CHECKOUT] ok store={store_id} caller={caller_id}")
        return {"ok": True, "response": body}
    except Exception as e:
        logger.error(f"[SEND-CHECKOUT] error store={store_id} caller={caller_id}: {e}")
        return {"ok": False, "message": str(e)}


async def sync_stores() -> Dict:
    """Fetch the store list from the stores API and upsert into the stores table."""
    if not pg.is_available():
        return {"ok": False, "message": "PostgreSQL not available"}
    url = f"{STORES_API_URL}?master_key={STORES_MASTER_KEY}"
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
    except Exception as e:
        logger.error(f"[STORES] fetch error: {e}")
        return {"ok": False, "message": f"Stores API error: {e}"}

    stores = data.get("stores", []) or []
    for s in stores:
        pg.upsert_store(s)
    logger.info(f"[STORES] synced {len(stores)} store(s)")
    return {"ok": True, "synced": len(stores),
            "stores": [{"store_id": s.get("storeId"), "name": s.get("storeName")} for s in stores]}


async def fetch_and_store_carts(store_id: str) -> Dict:
    """Fetch one store's abandoned carts and store them (scoped to store_id)."""
    if not pg.is_available():
        return {"ok": False, "message": "PostgreSQL not available"}
    url = f"{CARTS_API_URL}?store_id={store_id}"
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
    except Exception as e:
        logger.error(f"[CARTS] fetch error store={store_id}: {e}")
        return {"ok": False, "store_id": store_id, "message": f"Carts API error: {e}"}

    carts = data.get("carts", []) or []
    stored = 0
    for c in carts:
        if pg.upsert_cart(store_id, c):        # only carts with a valid phone are stored
            stored += 1
    skipped = len(carts) - stored
    pg.delete_no_phone(store_id)               # purge any legacy no-phone rows for this store
    logger.info(f"[CARTS] store={store_id} received={len(carts)} stored={stored} "
                f"skipped_no_phone={skipped}")
    return {"ok": True, "store_id": store_id, "store_name": data.get("store_name"),
            "received": len(carts), "stored": stored, "with_phone": stored,
            "skipped_no_phone": skipped}


def normalize_cart_fields(cart: Dict, store_id: str = None) -> Dict:
    """
    Normalize one cart from the carts API into the fields the call needs, tolerating
    BOTH the current shape (id/customerName/customerPhone/amount/productTitle) and the
    newer shape (caller_id/first_name/last_name/phone/total_price/product_title).
    """
    import re

    # caller_id — prefer explicit caller_id, else the cart's id
    caller_id = cart.get("caller_id")
    if caller_id is None:
        caller_id = cart.get("id")

    # name
    fn, ln = cart.get("first_name"), cart.get("last_name")
    if fn or ln:
        name = f"{fn or ''} {ln or ''}".strip()
    else:
        name = (cart.get("customerName") or "").strip() or "Customer"

    # phone → E.164
    phone_raw = cart.get("phone") or cart.get("customerPhone") or ""
    phone     = pg.normalize_phone(phone_raw)

    # product + quantity
    product = cart.get("product_title") or cart.get("productTitle") or "your order"
    qty     = cart.get("quantity") or cart.get("productCount") or 1

    # price — total_price if present, else parse "INR 46020"
    total_price = cart.get("total_price")
    if total_price is None:
        m = re.search(r"([\d.]+)", str(cart.get("amount") or ""))
        total_price = float(m.group(1)) if m else None
    currency = cart.get("currency") or "INR"

    return {
        "caller_id":     caller_id,
        "store_id":      str(cart.get("store_id") or store_id or ""),
        "name":          name,
        "first_name":    fn or (name.split(" ")[0] if name else ""),
        "last_name":     ln or "",
        "email":         cart.get("email") or cart.get("customerEmail"),
        "phone":         phone,
        "phone_raw":     str(phone_raw),
        "product_title": product,
        "quantity":      int(qty),
        "total_price":   total_price,
        "currency":      currency,
    }


async def fetch_cart_for_call(store_id: str, caller_id) -> Optional[Dict]:
    """
    Live-fetch a single cart for a call — NO database. Pulls the store's carts from
    the carts API and returns the normalized cart matching caller_id, or None.
    """
    url = f"{CARTS_API_URL}?store_id={store_id}"
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
    except Exception as e:
        logger.error(f"[CALL-DIRECT] carts fetch error store={store_id}: {e}")
        return None

    carts = data.get("carts", []) or []
    want  = str(caller_id)
    for c in carts:
        fields = normalize_cart_fields(c, store_id)
        if str(fields["caller_id"]) == want:
            return fields
    return None


async def sync_all_carts() -> Dict:
    """Sync stores, then ingest every store's carts (used by the scheduler)."""
    await sync_stores()
    results: List[Dict] = []
    for s in pg.get_all_stores():
        results.append(await fetch_and_store_carts(s["store_id"]))
    total = sum(r.get("stored", 0) for r in results if r.get("ok"))
    return {"ok": True, "stores": len(results), "total_carts": total, "results": results}
