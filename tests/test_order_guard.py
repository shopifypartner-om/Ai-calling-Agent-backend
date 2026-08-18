# The order-confirmation guard chain — the safety net that stops the AI booking an
# order without a complete address AND a genuine final "yes". Directly guards the two
# live bugs we hit: (1) booked on "Hello", (2) booked a 5-digit PIN.
import order_client as oc

# Self-contained affirmative check (Latin + Devanagari), so this test needs no app import
_AFFIRM = ["haan", "yes", "theek hai", "हाँ", "हां", "ठीक है"]
def is_affirmative(t: str) -> bool:
    t = (t or "").lower()
    return any(a in t for a in _AFFIRM)

COMPLETE = {
    "delivery_address": "House 24/248, near Tejam City, Dwarka, Delhi",
    "pincode": "110077",
    "final_confirmed": True,
}


def test_reject_without_final_confirmed():
    args = {"delivery_address": COMPLETE["delivery_address"], "pincode": "110077"}
    r = oc.check_order_ready(args, "haan", is_affirmative)
    assert r and r["need"] == "final_confirmation"


def test_reject_5_digit_pin():
    args = dict(COMPLETE); args["pincode"] = "11007"     # dropped a digit (the live bug)
    r = oc.check_order_ready(args, "haan", is_affirmative)
    assert r and r["need"] == "pincode"


def test_reject_incomplete_address():
    args = dict(COMPLETE); args["delivery_address"] = "Dwarka"   # too short
    r = oc.check_order_ready(args, "haan", is_affirmative)
    assert r and r["need"] == "complete_address"


def test_reject_when_customer_said_hello_not_yes():
    # THE key live bug: model set final_confirmed=true but customer said "हेलो"
    r = oc.check_order_ready(COMPLETE, "हेलो", is_affirmative)
    assert r and r["need"] == "explicit_yes"


def test_ok_to_book_with_genuine_yes():
    assert oc.check_order_ready(COMPLETE, "हाँ जी", is_affirmative) is None


def test_pin_extracted_from_address_text():
    args = {"delivery_address": "House 24/248, Dwarka, Delhi 110077", "final_confirmed": True}
    assert oc.check_order_ready(args, "haan", is_affirmative) is None


def test_order_ref_negative_feed_id():
    assert oc._make_order_ref(-4, 2) == "ORD-M4-0002"
    assert oc._make_order_ref(6, 1)  == "ORD-6-0001"
