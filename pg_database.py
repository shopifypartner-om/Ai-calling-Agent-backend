# pg_database.py - PostgreSQL persistence for Shopify abandoned-checkout customers
#
# Tables (auto-created on startup via init_db()):
#   abandoned_customers — one row per abandoned checkout pulled from the feed API
#   sync_state          — key/value store; tracks the last feed id we ingested
#
# Phone numbers are normalized before storage so Twilio always dials a valid E.164
# number regardless of how the source stored them (0-prefixed, cc-prefixed, bare).

import os
import re
import logging
from typing import Optional, List, Dict, Any

logger = logging.getLogger(__name__)

DB_HOST     = os.getenv("DB_HOST", "localhost")
DB_PORT     = int(os.getenv("DB_PORT", 5432))
DB_NAME     = os.getenv("DB_NAME", "shopify_data")
DB_USER     = os.getenv("DB_USER", "postgres")
DB_PASSWORD = os.getenv("DB_PASSWORD", "root")
DEFAULT_COUNTRY_CODE = os.getenv("DEFAULT_COUNTRY_CODE", "91")  # India

_available = False   # set True once init_db() connects successfully


def is_available() -> bool:
    return _available


# ─── Connection ──────────────────────────────────────────────────────────────

def _connect():
    import psycopg
    from psycopg.rows import dict_row
    return psycopg.connect(
        host=DB_HOST, port=DB_PORT, dbname=DB_NAME,
        user=DB_USER, password=DB_PASSWORD,
        connect_timeout=10, row_factory=dict_row,
    )


# ─── Phone normalization ─────────────────────────────────────────────────────

def normalize_phone(raw: Any, default_cc: str = None) -> Optional[str]:
    """
    Normalize a phone number to E.164 (+<cc><number>).

    Handles the common messy formats:
      +917719937909   → +917719937909   (already international)
      917719937909    → +917719937909   (cc prefix, no plus)
      09129741072     → +919129741072   (leading 0, local)
      7719937909      → +917719937909   (bare 10-digit local)
    Returns None if the number is missing or too short to be valid.
    """
    if raw is None:
        return None
    default_cc = default_cc or DEFAULT_COUNTRY_CODE
    s = str(raw).strip()
    if not s:
        return None

    had_plus = s.startswith("+")
    digits = re.sub(r"\D", "", s)          # keep digits only
    if not digits:
        return None

    if had_plus:
        # Already international — trust it, just ensure the leading +
        return "+" + digits

    digits = digits.lstrip("0")            # drop national trunk prefix (e.g. 0XXXXXXXXXX)
    if not digits:
        return None

    # 10-digit local mobile → prepend country code
    if len(digits) == 10:
        return "+" + default_cc + digits

    # cc + 10 digits already present (e.g. 91XXXXXXXXXX)
    if len(digits) == len(default_cc) + 10 and digits.startswith(default_cc):
        return "+" + digits

    # anything longer than 10 digits → assume it already includes a country code
    if len(digits) > 10:
        return "+" + digits

    # too short to be a real number
    return None


# ─── Migration ───────────────────────────────────────────────────────────────

def init_db() -> bool:
    """
    Create the abandoned_customers + sync_state tables if missing.
    Returns True if Postgres is reachable and tables are ready.
    Never raises — the app still runs (feature disabled) if Postgres is down.
    """
    global _available
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                CREATE TABLE IF NOT EXISTS abandoned_customers (
                    id                  SERIAL PRIMARY KEY,
                    feed_id             INTEGER UNIQUE NOT NULL,
                    shopify_checkout_id BIGINT,
                    checkout_token      TEXT,
                    customer_id         TEXT,
                    first_name          TEXT,
                    last_name           TEXT,
                    email               TEXT,
                    phone_raw           TEXT,
                    phone               TEXT,
                    total_price         NUMERIC,
                    currency            TEXT,
                    line_items          JSONB,
                    product_title       TEXT,
                    recovery_url        TEXT,
                    call_status         TEXT NOT NULL DEFAULT 'pending',
                    checked             BOOLEAN NOT NULL DEFAULT FALSE,
                    call_sid            TEXT,
                    transcript_file     TEXT,
                    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS sync_state (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                )
                """)
                # Disposition columns (added July 2026) — safe to run repeatedly
                cur.execute("ALTER TABLE abandoned_customers ADD COLUMN IF NOT EXISTS disposition JSONB")
                cur.execute("ALTER TABLE abandoned_customers ADD COLUMN IF NOT EXISTS disposition_at TIMESTAMPTZ")
                # Shipping address from the feed (so the AI can confirm the existing address)
                cur.execute("ALTER TABLE abandoned_customers ADD COLUMN IF NOT EXISTS shipping_address JSONB")
                # Confirmed orders booked during a call
                cur.execute("""
                CREATE TABLE IF NOT EXISTS confirmed_orders (
                    id               SERIAL PRIMARY KEY,
                    feed_id          INTEGER UNIQUE,          -- one active order per abandoned customer
                    order_ref        TEXT    UNIQUE NOT NULL, -- our internal reference
                    customer_name    TEXT,
                    phone            TEXT,
                    products         JSONB,
                    total_price      NUMERIC,
                    currency         TEXT,
                    payment_mode     TEXT    NOT NULL DEFAULT 'Cash on Delivery',
                    delivery_address TEXT,
                    address_changed  BOOLEAN NOT NULL DEFAULT FALSE,
                    status           TEXT    NOT NULL DEFAULT 'confirmed', -- confirmed | failed
                    source           TEXT    NOT NULL DEFAULT 'call',      -- call | api
                    forwarded        BOOLEAN NOT NULL DEFAULT FALSE,       -- pushed to external API?
                    forward_status   TEXT,
                    forward_response JSONB,
                    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """)

                # ── Multi-store support (added July 2026) ──
                # stores table — synced from the stores API; password set via reset flow.
                cur.execute("""
                CREATE TABLE IF NOT EXISTS stores (
                    store_id      TEXT PRIMARY KEY,
                    shop          TEXT,
                    store_name    TEXT,
                    store_url     TEXT,
                    api_key       TEXT,
                    email         TEXT,          -- store-admin email (for password reset)
                    password_hash TEXT,          -- NULL until the admin sets it via reset
                    reset_token   TEXT,
                    reset_expires TIMESTAMPTZ,
                    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """)
                # Scope carts to a store. Dedup key becomes (store_id, feed_id) so cart
                # ids from different stores don't collide.
                cur.execute("ALTER TABLE abandoned_customers ADD COLUMN IF NOT EXISTS store_id TEXT")
                cur.execute("ALTER TABLE abandoned_customers DROP CONSTRAINT IF EXISTS abandoned_customers_feed_id_key")
                cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_abandoned_store_feed "
                            "ON abandoned_customers (store_id, feed_id)")
                # caller_id — a GLOBALLY unique id per row (feed_id only unique per store).
                # Calls are placed/tracked by caller_id so same-feed_id rows from different
                # stores never collide. Backfilled for existing rows by the identity sequence.
                cur.execute("ALTER TABLE abandoned_customers ADD COLUMN IF NOT EXISTS "
                            "caller_id BIGINT GENERATED BY DEFAULT AS IDENTITY")
                cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_abandoned_caller "
                            "ON abandoned_customers (caller_id)")

                # Results for DB-free (bind/dial) calls — status/transcript/disposition,
                # keyed by (store_id, caller_id). Replaces the old in-memory-only store so
                # results survive restarts and aren't lost after CALL_RESULT_TTL.
                cur.execute("""
                CREATE TABLE IF NOT EXISTS call_results (
                    store_id    TEXT NOT NULL,
                    caller_id   TEXT NOT NULL,
                    data        JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (store_id, caller_id)
                )
                """)
            conn.commit()
        _available = True
        logger.info(f"[PG] Connected + migrated: {DB_NAME}@{DB_HOST}:{DB_PORT}")
        return True
    except Exception as e:
        _available = False
        logger.warning(f"[PG] Postgres unavailable — abandoned-feed feature disabled: {e}")
        return False


# ─── Sync state (last ingested feed id) ──────────────────────────────────────

def get_last_feed_id() -> int:
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT value FROM sync_state WHERE key='last_feed_id'")
            row = cur.fetchone()
            return int(row["value"]) if row and row["value"] else 0
    except Exception as e:
        logger.error(f"[PG] get_last_feed_id: {e}")
        return 0


def set_last_feed_id(feed_id: int) -> None:
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO sync_state (key, value) VALUES ('last_feed_id', %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """, (str(feed_id),))
            conn.commit()
    except Exception as e:
        logger.error(f"[PG] set_last_feed_id: {e}")


# ─── Abandoned customer writes ───────────────────────────────────────────────

def upsert_abandoned_customer(record: Dict) -> Optional[str]:
    """
    Insert/refresh one abandoned-checkout record from the feed.
    Returns the normalized phone if stored, or None if skipped (no valid phone).
    """
    from psycopg.types.json import Json

    phone = normalize_phone(record.get("phone"))
    if not phone:
        # Fall back to shipping-address phone if the top-level phone is null
        shipping = record.get("shipping_address") or {}
        phone = normalize_phone(shipping.get("phone"))
    if not phone:
        return None  # no usable phone → skip (caller counts as skipped)

    line_items    = record.get("line_items") or []
    product_title = line_items[0].get("title") if line_items else None

    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO abandoned_customers (
                    feed_id, shopify_checkout_id, checkout_token, customer_id,
                    first_name, last_name, email, phone_raw, phone,
                    total_price, currency, line_items, product_title, recovery_url,
                    shipping_address
                ) VALUES (
                    %(feed_id)s, %(scid)s, %(token)s, %(cid)s,
                    %(fn)s, %(ln)s, %(email)s, %(praw)s, %(phone)s,
                    %(price)s, %(cur)s, %(items)s, %(ptitle)s, %(rurl)s,
                    %(ship)s
                )
                ON CONFLICT (feed_id) DO UPDATE SET
                    phone            = EXCLUDED.phone,
                    phone_raw        = EXCLUDED.phone_raw,
                    email            = EXCLUDED.email,
                    line_items       = EXCLUDED.line_items,
                    product_title    = EXCLUDED.product_title,
                    total_price      = EXCLUDED.total_price,
                    shipping_address = EXCLUDED.shipping_address,
                    updated_at       = now()
            """, {
                "feed_id": record.get("id"),
                "scid":    record.get("shopify_checkout_id"),
                "token":   record.get("shopify_checkout_token"),
                "cid":     str(record.get("customer_id") or ""),
                "fn":      record.get("first_name"),
                "ln":      record.get("last_name"),
                "email":   record.get("email"),
                "praw":    str(record.get("phone") or (record.get("shipping_address") or {}).get("phone") or ""),
                "phone":   phone,
                "price":   record.get("total_price"),
                "cur":     record.get("currency"),
                "items":   Json(line_items),
                "ptitle":  product_title,
                "rurl":    record.get("recovery_url"),
                "ship":    Json(record.get("shipping_address")) if record.get("shipping_address") else None,
            })
            conn.commit()
        return phone
    except Exception as e:
        logger.error(f"[PG] upsert_abandoned_customer feed_id={record.get('id')}: {e}")
        return None


def insert_manual_abandoned(
    first_name: str,
    last_name: str,
    phone_raw: str,
    product_title: str,
    price: float = None,
    quantity: int = 1,
    currency: str = "INR",
    store_id: str = None,
) -> Optional[Dict]:
    """
    Insert a manual/test abandoned customer. Uses a NEGATIVE feed_id so manual
    rows never clash with the positive ids coming from the real feed API.
    caller_id is auto-assigned by the DB (globally unique). Optionally scope to a store.
    Returns the inserted row (incl. caller_id), or None if the phone can't be normalized.
    """
    from psycopg.types.json import Json

    phone = normalize_phone(phone_raw)
    if not phone:
        return None

    line_items = [{
        "title": product_title or "Test Product",
        "price": str(price) if price is not None else "0",
        "quantity": quantity,
    }]
    try:
        with _connect() as conn, conn.cursor() as cur:
            # Negative feed_id per store (LEAST(min,0)-1) → never 0, never clashes with real ids
            cur.execute("SELECT LEAST(COALESCE(MIN(feed_id), 0), 0) - 1 AS next_id "
                        "FROM abandoned_customers WHERE store_id IS NOT DISTINCT FROM %s",
                        (str(store_id) if store_id else None,))
            next_id = cur.fetchone()["next_id"]
            cur.execute("""
                INSERT INTO abandoned_customers (
                    store_id, feed_id, first_name, last_name, phone_raw, phone,
                    total_price, currency, line_items, product_title
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING *
            """, (
                (str(store_id) if store_id else None), next_id,
                first_name, last_name, phone_raw, phone,
                price, currency, Json(line_items), product_title,
            ))
            row = cur.fetchone()
            conn.commit()
        return row
    except Exception as e:
        logger.error(f"[PG] insert_manual_abandoned: {e}")
        return None


def set_call_status(caller_id: int, status: str, call_sid: str = None) -> None:
    """Update call status for one row, keyed by the globally-unique caller_id."""
    try:
        with _connect() as conn, conn.cursor() as cur:
            if call_sid:
                cur.execute(
                    "UPDATE abandoned_customers SET call_status=%s, call_sid=%s, updated_at=now() WHERE caller_id=%s",
                    (status, call_sid, caller_id))
            else:
                cur.execute(
                    "UPDATE abandoned_customers SET call_status=%s, updated_at=now() WHERE caller_id=%s",
                    (status, caller_id))
            conn.commit()
    except Exception as e:
        logger.error(f"[PG] set_call_status caller_id={caller_id}: {e}")


def mark_checked(caller_id: int, transcript_file: str = None) -> None:
    """Mark that the AI actually called + talked to this customer (keyed by caller_id)."""
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("""
                UPDATE abandoned_customers
                SET checked=TRUE, call_status='called',
                    transcript_file=COALESCE(%s, transcript_file), updated_at=now()
                WHERE caller_id=%s
            """, (transcript_file, caller_id))
            conn.commit()
    except Exception as e:
        logger.error(f"[PG] mark_checked caller_id={caller_id}: {e}")


# ─── Stores (multi-store) ────────────────────────────────────────────────────

def upsert_store(store: Dict) -> None:
    """Insert/refresh a store from the stores API. Never overwrites an existing password."""
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO stores (store_id, shop, store_name, store_url, api_key, email)
                VALUES (%(id)s, %(shop)s, %(name)s, %(url)s, %(key)s, %(email)s)
                ON CONFLICT (store_id) DO UPDATE SET
                    shop       = EXCLUDED.shop,
                    store_name = EXCLUDED.store_name,
                    store_url  = EXCLUDED.store_url,
                    api_key    = EXCLUDED.api_key,
                    email      = COALESCE(EXCLUDED.email, stores.email),
                    updated_at = now()
            """, {
                "id":    str(store.get("storeId")),
                "shop":  store.get("shop"),
                "name":  store.get("storeName"),
                "url":   store.get("storeUrl"),
                "key":   store.get("apiKey"),
                "email": store.get("email"),
            })
            conn.commit()
    except Exception as e:
        logger.error(f"[PG] upsert_store: {e}")


def get_all_stores() -> List[Dict]:
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT store_id, shop, store_name, store_url, "
                        "(password_hash IS NOT NULL) AS has_password, email "
                        "FROM stores ORDER BY store_name")
            return cur.fetchall()
    except Exception as e:
        logger.error(f"[PG] get_all_stores: {e}")
        return []


def get_store(store_id: str) -> Optional[Dict]:
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM stores WHERE store_id=%s", (str(store_id),))
            return cur.fetchone()
    except Exception as e:
        logger.error(f"[PG] get_store: {e}")
        return None


def set_store_password(store_id: str, password_hash: str) -> None:
    """Set a store's password and clear any pending reset token."""
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE stores SET password_hash=%s, reset_token=NULL, "
                        "reset_expires=NULL, updated_at=now() WHERE store_id=%s",
                        (password_hash, str(store_id)))
            conn.commit()
    except Exception as e:
        logger.error(f"[PG] set_store_password: {e}")


def set_store_email(store_id: str, email: str) -> None:
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE stores SET email=%s, updated_at=now() WHERE store_id=%s",
                        (email, str(store_id)))
            conn.commit()
    except Exception as e:
        logger.error(f"[PG] set_store_email: {e}")


def set_reset_token(store_id: str, token: str, expires) -> None:
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE stores SET reset_token=%s, reset_expires=%s, "
                        "updated_at=now() WHERE store_id=%s",
                        (token, expires, str(store_id)))
            conn.commit()
    except Exception as e:
        logger.error(f"[PG] set_reset_token: {e}")


def get_store_by_reset_token(token: str) -> Optional[Dict]:
    """Return the store for a valid, non-expired reset token, or None."""
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM stores WHERE reset_token=%s AND "
                        "reset_expires > now()", (token,))
            return cur.fetchone()
    except Exception as e:
        logger.error(f"[PG] get_store_by_reset_token: {e}")
        return None


# ─── Carts (store-wise ingestion → abandoned_customers) ──────────────────────

def upsert_cart(store_id: str, cart: Dict) -> bool:
    """
    Map one cart from the store-wise carts API into abandoned_customers.
    Only carts with a valid (normalizable) phone number are stored — no-phone
    carts can't be called, so they're skipped. Dedup key: (store_id, feed_id).
    Returns True if the cart was stored, False if skipped.
    """
    from psycopg.types.json import Json
    import re

    phone = normalize_phone(cart.get("customerPhone"))
    if not phone:
        return False                       # no usable phone → don't store

    amount_raw  = str(cart.get("amount") or "")
    m           = re.search(r"([\d.]+)", amount_raw)
    total_price = float(m.group(1)) if m else None
    currency    = cart.get("currency") or (amount_raw.split()[0] if amount_raw else "INR")
    checkout_id = str(cart.get("checkoutId") or "")
    scid_m      = re.search(r"(\d+)$", checkout_id)
    shopify_cid = int(scid_m.group(1)) if scid_m else None
    product     = cart.get("productTitle")
    line_items  = [{"title": product, "quantity": cart.get("productCount") or 1,
                    "price": str(total_price) if total_price is not None else "0"}]
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO abandoned_customers (
                    store_id, feed_id, shopify_checkout_id, checkout_token,
                    first_name, last_name, email, phone_raw, phone,
                    total_price, currency, line_items, product_title,
                    call_status, checked
                ) VALUES (
                    %(store)s, %(fid)s, %(scid)s, %(token)s,
                    %(name)s, '', %(email)s, %(praw)s, %(phone)s,
                    %(price)s, %(cur)s, %(items)s, %(ptitle)s,
                    %(status)s, %(checked)s
                )
                ON CONFLICT (store_id, feed_id) DO UPDATE SET
                    phone         = EXCLUDED.phone,
                    phone_raw     = EXCLUDED.phone_raw,
                    email         = EXCLUDED.email,
                    first_name    = EXCLUDED.first_name,
                    line_items    = EXCLUDED.line_items,
                    product_title = EXCLUDED.product_title,
                    total_price   = EXCLUDED.total_price,
                    currency      = EXCLUDED.currency,
                    updated_at    = now()
            """, {
                "store":   str(store_id),
                "fid":     cart.get("id"),
                "scid":    shopify_cid,
                "token":   checkout_id,
                "name":    cart.get("customerName"),
                "email":   cart.get("customerEmail"),
                "praw":    str(cart.get("customerPhone") or ""),
                "phone":   phone,
                "price":   total_price,
                "cur":     currency,
                "items":   Json(line_items),
                "ptitle":  product,
                "status":  cart.get("status") or "pending",
                "checked": bool(cart.get("checked")),
            })
            conn.commit()
        return True
    except Exception as e:
        logger.error(f"[PG] upsert_cart store={store_id} id={cart.get('id')}: {e}")
        return False


# ─── Abandoned customer reads ────────────────────────────────────────────────

def delete_no_phone(store_id: Optional[str] = None) -> int:
    """Remove abandoned rows that have no usable phone number (legacy data cleanup).
    Scoped to one store when store_id is given. Returns rows deleted."""
    try:
        with _connect() as conn, conn.cursor() as cur:
            if store_id:
                cur.execute("DELETE FROM abandoned_customers "
                            "WHERE (phone IS NULL OR phone = '') AND store_id = %s",
                            (str(store_id),))
            else:
                cur.execute("DELETE FROM abandoned_customers WHERE phone IS NULL OR phone = ''")
            n = cur.rowcount
            conn.commit()
        return n
    except Exception as e:
        logger.error(f"[PG] delete_no_phone: {e}")
        return 0


def get_abandoned_customers(limit: int = 200, only_pending: bool = False,
                            store_id: Optional[str] = None) -> List[Dict]:
    try:
        q = "SELECT * FROM abandoned_customers"
        wheres, params = [], []
        if store_id:
            wheres.append("store_id = %s"); params.append(str(store_id))
        if only_pending:
            wheres.append("checked = FALSE")
        if wheres:
            q += " WHERE " + " AND ".join(wheres)
        q += " ORDER BY feed_id DESC LIMIT %s"
        params.append(limit)
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(q, params)
            return cur.fetchall()
    except Exception as e:
        logger.error(f"[PG] get_abandoned_customers: {e}")
        return []


def get_abandoned_by_feed_id(feed_id: int, store_id: Optional[str] = None) -> Optional[Dict]:
    """Look up one abandoned row. When store_id is given, scope to (store_id, feed_id)
    so a store admin can never read/act on another store's row with the same feed_id."""
    try:
        with _connect() as conn, conn.cursor() as cur:
            if store_id:
                cur.execute("SELECT * FROM abandoned_customers WHERE feed_id=%s AND store_id=%s",
                            (feed_id, str(store_id)))
            else:
                cur.execute("SELECT * FROM abandoned_customers WHERE feed_id=%s ORDER BY updated_at DESC LIMIT 1",
                            (feed_id,))
            return cur.fetchone()
    except Exception as e:
        logger.error(f"[PG] get_abandoned_by_feed_id: {e}")
        return None


def get_abandoned_by_caller_id(caller_id: int, store_id: Optional[str] = None) -> Optional[Dict]:
    """Look up one abandoned row by its globally-unique caller_id. When store_id is
    given, also require the row to belong to that store (defense-in-depth scoping)."""
    try:
        with _connect() as conn, conn.cursor() as cur:
            if store_id:
                cur.execute("SELECT * FROM abandoned_customers WHERE caller_id=%s AND store_id=%s",
                            (caller_id, str(store_id)))
            else:
                cur.execute("SELECT * FROM abandoned_customers WHERE caller_id=%s", (caller_id,))
            return cur.fetchone()
    except Exception as e:
        logger.error(f"[PG] get_abandoned_by_caller_id: {e}")
        return None


def save_disposition(caller_id: int, disposition: Dict) -> None:
    """Store the AI-generated disposition JSON for a call (keyed by caller_id)."""
    from psycopg.types.json import Json
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE abandoned_customers SET disposition=%s, disposition_at=now() WHERE caller_id=%s",
                (Json(disposition), caller_id),
            )
            conn.commit()
    except Exception as e:
        logger.error(f"[PG] save_disposition caller_id={caller_id}: {e}")


def get_disposition(feed_id: int) -> Optional[Dict]:
    """Return the stored disposition dict, or None if not generated yet."""
    row = get_abandoned_by_feed_id(feed_id)
    if row and row.get("disposition"):
        return row["disposition"]
    return None


# ─── Confirmed orders ────────────────────────────────────────────────────────

def order_exists(feed_id: int) -> Optional[Dict]:
    """Return an existing confirmed order for this customer, or None (idempotency)."""
    if feed_id is None:
        return None
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM confirmed_orders WHERE feed_id=%s AND status='confirmed'", (feed_id,))
            return cur.fetchone()
    except Exception as e:
        logger.error(f"[PG] order_exists: {e}")
        return None


def create_confirmed_order(order: Dict) -> Optional[Dict]:
    """Insert a confirmed order. Returns the stored row (or existing one if already booked)."""
    from psycopg.types.json import Json

    # Idempotency — one confirmed order per feed_id
    existing = order_exists(order.get("feed_id"))
    if existing:
        return existing

    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO confirmed_orders (
                    feed_id, order_ref, customer_name, phone, products,
                    total_price, currency, payment_mode, delivery_address,
                    address_changed, status, source
                ) VALUES (
                    %(feed_id)s, %(ref)s, %(name)s, %(phone)s, %(products)s,
                    %(price)s, %(cur)s, %(pay)s, %(addr)s,
                    %(changed)s, %(status)s, %(source)s
                )
                ON CONFLICT (feed_id) DO NOTHING
                RETURNING *
            """, {
                "feed_id":  order.get("feed_id"),
                "ref":      order["order_ref"],
                "name":     order.get("customer_name"),
                "phone":    order.get("phone"),
                "products": Json(order.get("products") or []),
                "price":    order.get("total_price"),
                "cur":      order.get("currency"),
                "pay":      order.get("payment_mode") or "Cash on Delivery",
                "addr":     order.get("delivery_address"),
                "changed":  bool(order.get("address_changed")),
                "status":   order.get("status") or "confirmed",
                "source":   order.get("source") or "call",
            })
            row = cur.fetchone()
            conn.commit()
        return row or order_exists(order.get("feed_id"))
    except Exception as e:
        logger.error(f"[PG] create_confirmed_order: {e}")
        return None


def set_order_forwarded(order_ref: str, status: str, response: Any = None) -> None:
    """Record the result of forwarding an order to the external API."""
    from psycopg.types.json import Json
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE confirmed_orders SET forwarded=TRUE, forward_status=%s, forward_response=%s WHERE order_ref=%s",
                (status, Json(response) if response is not None else None, order_ref),
            )
            conn.commit()
    except Exception as e:
        logger.error(f"[PG] set_order_forwarded: {e}")


def get_order_by_feed_id(feed_id: int) -> Optional[Dict]:
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM confirmed_orders WHERE feed_id=%s ORDER BY created_at DESC LIMIT 1", (feed_id,))
            return cur.fetchone()
    except Exception as e:
        logger.error(f"[PG] get_order_by_feed_id: {e}")
        return None


def reset_stuck_calls() -> int:
    """
    On startup, un-stick abandoned customers left mid-call by a crash/restart:
    any in-flight status (queued/calling/dispatching/in_progress) that was never
    checked → back to 'pending' so the admin can call again. Returns rows reset.
    """
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("""
                UPDATE abandoned_customers
                SET call_status='pending', updated_at=now()
                WHERE call_status IN ('queued','calling','dispatching','in_progress')
                  AND checked = FALSE
            """)
            n = cur.rowcount
            conn.commit()
        return n
    except Exception as e:
        logger.error(f"[PG] reset_stuck_calls: {e}")
        return 0


def get_all_orders(limit: int = 200, store_id: Optional[str] = None) -> List[Dict]:
    """List confirmed orders. When store_id is given, only orders whose feed_id
    belongs to that store's carts are returned (store-scoped Orders table)."""
    try:
        with _connect() as conn, conn.cursor() as cur:
            if store_id:
                cur.execute(
                    "SELECT o.* FROM confirmed_orders o "
                    "WHERE o.feed_id IN (SELECT feed_id FROM abandoned_customers WHERE store_id=%s) "
                    "ORDER BY o.created_at DESC LIMIT %s",
                    (str(store_id), limit))
            else:
                cur.execute("SELECT * FROM confirmed_orders ORDER BY created_at DESC LIMIT %s", (limit,))
            return cur.fetchall()
    except Exception as e:
        logger.error(f"[PG] get_all_orders: {e}")
        return []


# ─── Call results (DB-free bind/dial call outcomes) ──────────────────────────

def record_call_result(store_id: Any, caller_id: Any, **fields) -> None:
    """Merge fields into the stored result for one (store_id, caller_id)."""
    from psycopg.types.json import Json
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO call_results (store_id, caller_id, data)
                VALUES (%s, %s, %s)
                ON CONFLICT (store_id, caller_id) DO UPDATE SET
                    data       = call_results.data || EXCLUDED.data,
                    updated_at = now()
            """, (str(store_id), str(caller_id), Json(fields)))
            conn.commit()
    except Exception as e:
        logger.error(f"[PG] record_call_result store={store_id} caller_id={caller_id}: {e}")


def get_call_result(store_id: Any, caller_id: Any) -> Optional[Dict]:
    """Return the stored result dict for (store_id, caller_id), or None."""
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT data, updated_at FROM call_results WHERE store_id=%s AND caller_id=%s",
                        (str(store_id), str(caller_id)))
            row = cur.fetchone()
            if not row:
                return None
            result = dict(row["data"] or {})
            result["store_id"]   = str(store_id)
            result["caller_id"]  = str(caller_id)
            result["updated_at"] = row["updated_at"].timestamp()
            return result
    except Exception as e:
        logger.error(f"[PG] get_call_result store={store_id} caller_id={caller_id}: {e}")
        return None


def get_stats() -> Dict:
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM abandoned_customers")
            total = cur.fetchone()["c"]
            cur.execute("SELECT COUNT(*) AS c FROM abandoned_customers WHERE checked=TRUE")
            checked = cur.fetchone()["c"]
            cur.execute("SELECT call_status, COUNT(*) AS c FROM abandoned_customers GROUP BY call_status")
            by_status = {r["call_status"]: r["c"] for r in cur.fetchall()}
        return {"total": total, "checked": checked, "by_status": by_status}
    except Exception as e:
        logger.error(f"[PG] get_stats: {e}")
        return {"total": 0, "checked": 0, "by_status": {}}
