# order_client.place_order — booking, idempotency, and address validation,
# with PostgreSQL mocked (no real DB needed).
import asyncio
import order_client as oc


class FakePG:
    def __init__(self):
        self.orders = {}
    def is_available(self):
        return True
    def order_exists(self, feed_id):
        return self.orders.get(feed_id)
    def get_all_orders(self, limit=100000):
        return list(self.orders.values())
    def create_confirmed_order(self, o):
        if o["feed_id"] in self.orders:
            return self.orders[o["feed_id"]]
        self.orders[o["feed_id"]] = o
        return o
    def set_order_forwarded(self, *a, **k):
        pass


def _run(coro):
    return asyncio.run(coro)


def test_place_order_success(monkeypatch):
    monkeypatch.setattr(oc, "pg", FakePG())
    monkeypatch.setattr(oc, "ORDER_FORWARD_ENABLED", False)
    r = _run(oc.place_order(
        feed_id=1, customer_name="T", phone="+91", products=[],
        total_price=299, currency="INR",
        delivery_address="House 12, MG Road, Bangalore 560001"))
    assert r["ok"] is True
    assert r["order_ref"].startswith("ORD-")
    assert r["payment_mode"] == "Cash on Delivery"


def test_place_order_idempotent(monkeypatch):
    monkeypatch.setattr(oc, "pg", FakePG())
    _run(oc.place_order(feed_id=5, customer_name="T", phone="+91", products=[],
                        delivery_address="House 12, MG Road, Bangalore 560001"))
    again = _run(oc.place_order(feed_id=5, customer_name="T", phone="+91", products=[],
                               delivery_address="whatever"))
    assert again["already_confirmed"] is True


def test_place_order_requires_address(monkeypatch):
    monkeypatch.setattr(oc, "pg", FakePG())
    r = _run(oc.place_order(feed_id=7, customer_name="T", phone="+91",
                            products=[], delivery_address=""))
    assert r["ok"] is False
    assert "address" in r["message"].lower()
