# shopify_client.py - Shopify Admin API integration
# Fetches customers, abandoned checkouts, and orders
# Auto-classifies each customer into: abandoned_cart | reorder | win_back

import os
import logging
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

SHOPIFY_STORE_URL        = os.getenv("SHOPIFY_STORE_URL", "")
SHOPIFY_ACCESS_TOKEN     = os.getenv("SHOPIFY_ACCESS_TOKEN", "")
SHOPIFY_API_VERSION      = os.getenv("SHOPIFY_API_VERSION", "2024-01")
REORDER_THRESHOLD_DAYS   = int(os.getenv("REORDER_THRESHOLD_DAYS", 30))
WIN_BACK_THRESHOLD_DAYS  = int(os.getenv("WIN_BACK_THRESHOLD_DAYS", 90))


def shopify_enabled() -> bool:
    return bool(SHOPIFY_STORE_URL and SHOPIFY_ACCESS_TOKEN)


class ShopifyClient:
    def __init__(self):
        if not shopify_enabled():
            raise RuntimeError(
                "Shopify not configured. Add SHOPIFY_STORE_URL and "
                "SHOPIFY_ACCESS_TOKEN to your .env file."
            )
        self.base_url = (
            f"https://{SHOPIFY_STORE_URL}/admin/api/{SHOPIFY_API_VERSION}"
        )
        self.headers = {
            "X-Shopify-Access-Token": SHOPIFY_ACCESS_TOKEN,
            "Content-Type": "application/json",
        }

    # ─── Raw API calls ────────────────────────────────────────────────────────

    async def _get(self, path: str, params: Dict = None) -> Dict:
        url = f"{self.base_url}{path}"
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(url, headers=self.headers, params=params or {})
            resp.raise_for_status()
            return resp.json()

    # ─── Data fetchers ────────────────────────────────────────────────────────

    async def fetch_customers(self, limit: int = 50) -> List[Dict]:
        data = await self._get(
            "/customers.json",
            {
                "limit": min(limit, 250),
                "fields": (
                    "id,first_name,last_name,phone,email,"
                    "orders_count,total_spent,created_at,updated_at"
                ),
            },
        )
        return data.get("customers", [])

    async def fetch_abandoned_checkouts(self, limit: int = 50) -> List[Dict]:
        data = await self._get(
            "/checkouts.json",
            {
                "limit": min(limit, 250),
                "status": "open",
                "fields": (
                    "id,email,abandoned_checkout_url,line_items,"
                    "created_at,updated_at,total_price,customer"
                ),
            },
        )
        return data.get("checkouts", [])

    async def fetch_customer_orders(
        self, customer_id: str, limit: int = 5
    ) -> List[Dict]:
        data = await self._get(
            f"/customers/{customer_id}/orders.json",
            {
                "limit": min(limit, 250),
                "status": "any",
                "fields": (
                    "id,created_at,total_price,line_items,fulfillment_status"
                ),
            },
        )
        return data.get("orders", [])

    # ─── Type detection ───────────────────────────────────────────────────────

    def detect_customer_type(
        self,
        customer: Dict,
        abandoned_checkouts: List[Dict],
        orders: List[Dict],
    ) -> Tuple[str, List[Dict]]:
        """
        Classify customer into a call type and return matching product list.

        Priority order:
          1. Has open abandoned checkout → abandoned_cart
          2. Last order older than REORDER_THRESHOLD_DAYS → reorder
          3. No order in WIN_BACK_THRESHOLD_DAYS → win_back
          4. Fallback → abandoned_cart
        """
        cid    = customer.get("id")
        cemail = customer.get("email", "")

        # 1. Abandoned checkout check
        for checkout in abandoned_checkouts:
            c = checkout.get("customer") or {}
            if c.get("id") == cid or checkout.get("email") == cemail:
                return "abandoned_cart", self._checkout_products(checkout)

        # 2. Order recency check
        if orders:
            last_order_str = orders[0].get("created_at", "")
            if last_order_str:
                try:
                    last_dt   = datetime.fromisoformat(
                        last_order_str.replace("Z", "+00:00")
                    )
                    now_tz    = datetime.now(timezone.utc)
                    days_ago  = (now_tz - last_dt).days
                    products  = self._order_products(orders[0])
                    if days_ago >= WIN_BACK_THRESHOLD_DAYS:
                        return "win_back", products
                    elif days_ago >= REORDER_THRESHOLD_DAYS:
                        return "reorder", products
                    else:
                        return "reorder", products
                except (ValueError, TypeError):
                    pass

        return "abandoned_cart", []

    # ─── Product extraction helpers ────────────────────────────────────────────

    def _checkout_products(self, checkout: Dict) -> List[Dict]:
        return [
            {
                "product_name": item.get("title", "Unknown"),
                "product_id":   str(item.get("product_id", "")),
                "price":        float(item.get("price", 0)),
                "quantity":     int(item.get("quantity", 1)),
                "description":  item.get("variant_title") or "",
            }
            for item in checkout.get("line_items", [])
        ]

    def _order_products(self, order: Dict) -> List[Dict]:
        return [
            {
                "product_name": item.get("title", "Unknown"),
                "product_id":   str(item.get("product_id", "")),
                "price":        float(item.get("price", 0)),
                "quantity":     int(item.get("quantity", 1)),
                "description":  item.get("variant_title") or "",
            }
            for item in order.get("line_items", [])
        ]

    # ─── Convenience helpers ──────────────────────────────────────────────────

    @staticmethod
    def customer_name(customer: Dict) -> str:
        first = customer.get("first_name") or ""
        last  = customer.get("last_name") or ""
        return f"{first} {last}".strip() or customer.get("email", "Customer")

    @staticmethod
    def customer_phone(customer: Dict) -> Optional[str]:
        return customer.get("phone") or None

    # ─── Full sync ────────────────────────────────────────────────────────────

    async def sync_customers(self, limit: int = 50) -> List[Dict]:
        """
        Fetch customers + abandoned checkouts, classify each customer,
        and return a list of enriched customer dicts ready for DB upsert.
        """
        try:
            customers, checkouts = (
                await self.fetch_customers(limit),
                await self.fetch_abandoned_checkouts(limit),
            )
        except Exception as e:
            logger.error(f"[SHOPIFY] fetch error: {e}")
            return []

        enriched = []
        for cust in customers:
            phone = self.customer_phone(cust)
            if not phone:
                continue  # skip customers without a phone number

            try:
                orders = await self.fetch_customer_orders(str(cust["id"]))
            except Exception:
                orders = []

            tag, products = self.detect_customer_type(cust, checkouts, orders)
            enriched.append(
                {
                    "shopify_id":      str(cust["id"]),
                    "name":            self.customer_name(cust),
                    "phone":           phone,
                    "email":           cust.get("email", ""),
                    "type":            tag,
                    "product_details": products,
                    "raw_data":        cust,
                }
            )
            logger.info(
                f"[SHOPIFY] classified {self.customer_name(cust)} → {tag}"
            )

        logger.info(
            f"[SHOPIFY] synced {len(enriched)}/{len(customers)} customers "
            f"(with phone numbers)"
        )
        return enriched
