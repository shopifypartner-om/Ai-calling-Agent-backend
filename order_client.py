# order_client.py - Order confirmation (booking) logic
#
# Shared by BOTH the /api/orders/confirm endpoint and the in-call `confirm_order`
# tool handler, so booking behaves identically either way.
#
# Flow:
#   1. Store the order in PostgreSQL (confirmed_orders) — idempotent per feed_id.
#   2. Optionally ALSO forward it to an external order API (ORDER_FORWARD_URL),
#      controlled by ORDER_FORWARD_ENABLED. Off by default for now — flip on later
#      to trigger the real system in parallel without touching this code.

import os
import re
import logging
from typing import Dict, Optional, Callable

import httpx

import pg_database as pg

logger = logging.getLogger(__name__)

DEFAULT_PAYMENT_MODE   = os.getenv("DEFAULT_PAYMENT_MODE", "Cash on Delivery")
ORDER_FORWARD_ENABLED  = os.getenv("ORDER_FORWARD_ENABLED", "false").lower() == "true"
ORDER_FORWARD_URL      = os.getenv("ORDER_FORWARD_URL", "")
ORDER_FORWARD_AUTH     = os.getenv("ORDER_FORWARD_AUTH", "")   # optional Bearer/token header value
ORDER_REF_PREFIX       = os.getenv("ORDER_REF_PREFIX", "ORD")


def check_order_ready(args: Dict, last_user_msg: str,
                      is_affirmative: Callable[[str], bool]) -> Optional[Dict]:
    """
    Server-side guard chain for the confirm_order tool. Returns a rejection dict
    (with a 'need' + guidance 'message') if the order must NOT be booked yet, or
    None if it's safe to book. NEVER trusts the model's own final_confirmed flag —
    verifies the customer's actual last utterance was a genuine affirmative.

    Pure function → unit-testable without Twilio/OpenAI.
    """
    address  = (args.get("delivery_address") or "").strip()
    pincode  = (args.get("pincode") or "").strip()
    final_ok = bool(args.get("final_confirmed"))
    if not pincode:
        m = re.search(r"\b(\d{6})\b", address)
        pincode = m.group(1) if m else ""

    if not final_ok:
        return {"ok": False, "need": "final_confirmation",
                "message": ("Do NOT book yet. First read back the full order summary "
                            "(product, amount, Cash on Delivery, and the complete address "
                            "with PIN code) and ask the customer to confirm. Only call "
                            "confirm_order again with final_confirmed=true after they say yes.")}
    if not pincode or not re.fullmatch(r"\d{6}", pincode):
        return {"ok": False, "need": "pincode",
                "message": "A valid 6-digit PIN code is missing or incomplete. Read back the PIN code digit-by-digit and ask the customer to confirm each digit, then try again."}
    if len(address) < 15:
        return {"ok": False, "need": "complete_address",
                "message": "The address is incomplete. Ask for the missing parts (house/flat number, street/area, city), then confirm the full address before booking."}
    if not is_affirmative(last_user_msg or ""):
        return {"ok": False, "need": "explicit_yes",
                "message": (f"The customer's last reply was '{last_user_msg}', which is NOT a clear "
                            "yes/haan to the order summary. Do NOT book. Re-read the full summary "
                            "(product, amount, address, PIN code) and ask again, then only call "
                            "confirm_order once the customer clearly says yes/haan/theek hai.")}
    return None   # all checks passed → safe to book


def _make_order_ref(feed_id, seq: int) -> str:
    """Deterministic-ish internal reference (no Date.now needed — seq from DB count)."""
    if feed_id is None:
        base = "M"
    elif feed_id < 0:
        base = f"M{abs(feed_id)}"     # manual/test rows use negative feed_ids → M4, M5...
    else:
        base = str(feed_id)
    return f"{ORDER_REF_PREFIX}-{base}-{seq:04d}"


async def place_order(
    *,
    feed_id: Optional[int],
    customer_name: str,
    phone: str,
    products: list,
    total_price=None,
    currency: str = "INR",
    delivery_address: str = "",
    payment_mode: Optional[str] = None,
    address_changed: bool = False,
    source: str = "call",
) -> Dict:
    """
    Book an order: store locally (+ optionally forward to external API).
    Idempotent — a second call for the same feed_id returns the existing order.
    Returns: {ok, order_ref, status, already_confirmed, forwarded, message}
    """
    if not pg.is_available():
        return {"ok": False, "status": "failed", "message": "Order storage unavailable (PostgreSQL down)."}

    payment_mode = payment_mode or DEFAULT_PAYMENT_MODE

    # Idempotency — already booked?
    existing = pg.order_exists(feed_id) if feed_id is not None else None
    if existing:
        return {
            "ok": True, "order_ref": existing["order_ref"], "status": "confirmed",
            "already_confirmed": True, "forwarded": existing.get("forwarded", False),
            "message": "Order was already confirmed.",
        }

    # Basic validation — must have an address to ship to
    if not (delivery_address or "").strip():
        return {"ok": False, "status": "failed", "message": "A delivery address is required to confirm the order."}

    seq = len(pg.get_all_orders(limit=100000)) + 1
    order_ref = _make_order_ref(feed_id, seq)

    row = pg.create_confirmed_order({
        "feed_id": feed_id,
        "order_ref": order_ref,
        "customer_name": customer_name,
        "phone": phone,
        "products": products,
        "total_price": total_price,
        "currency": currency,
        "payment_mode": payment_mode,
        "delivery_address": delivery_address,
        "address_changed": address_changed,
        "status": "confirmed",
        "source": source,
    })
    if not row:
        return {"ok": False, "status": "failed", "message": "Could not store the order."}

    order_ref = row["order_ref"]
    forwarded = False

    # Optional: forward to the external order system (parallel trigger — off by default)
    if ORDER_FORWARD_ENABLED and ORDER_FORWARD_URL:
        forwarded = await _forward_to_external(order_ref, {
            "order_ref": order_ref,
            "feed_id": feed_id,
            "customer_name": customer_name,
            "phone": phone,
            "products": products,
            "total_price": total_price,
            "currency": currency,
            "payment_mode": payment_mode,
            "delivery_address": delivery_address,
        })

    return {
        "ok": True, "order_ref": order_ref, "status": "confirmed",
        "already_confirmed": False, "forwarded": forwarded,
        "payment_mode": payment_mode,
        "message": "Order confirmed.",
    }


async def _forward_to_external(order_ref: str, payload: Dict) -> bool:
    """POST the order to the external order API. Never raises — logs + records status."""
    headers = {"Content-Type": "application/json"}
    if ORDER_FORWARD_AUTH:
        headers["Authorization"] = ORDER_FORWARD_AUTH
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(ORDER_FORWARD_URL, json=payload, headers=headers)
            ok = resp.is_success
            try:
                body = resp.json()
            except Exception:
                body = {"text": resp.text[:500]}
            pg.set_order_forwarded(order_ref, "ok" if ok else f"http_{resp.status_code}", body)
            logger.info(f"[ORDER] forwarded {order_ref} → {ORDER_FORWARD_URL} ({resp.status_code})")
            return ok
    except Exception as e:
        pg.set_order_forwarded(order_ref, "error", {"error": str(e)})
        logger.error(f"[ORDER] forward failed {order_ref}: {e}")
        return False
