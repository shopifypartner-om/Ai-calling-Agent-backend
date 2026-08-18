# Prompt building — type-specific prompts, name/closing rules, order-flow facts,
# and pre-call scripts. Guards against prompt regressions (a big source of live bugs).
from models import CustomerCallJob, ProductDetail
from prompts import build_system_prompt, build_order_flow_block, generate_call_script


def _job(tag):
    return CustomerCallJob(name="Rahul", phone="+919876543210", tag=tag,
                           product_details=[ProductDetail(product_name="Vitamin D3", price=299)])


def test_each_type_produces_distinct_prompt():
    prompts = {t: build_system_prompt(_job(t)) for t in ("abandoned_cart", "reorder", "win_back")}
    assert len(set(prompts.values())) == 3


def test_name_and_closing_rules_present():
    p = build_system_prompt(_job("abandoned_cart"))
    assert "NAME USAGE" in p
    assert "Politeness is NOT a request to hang up" in p            # eager-close fix
    assert "customer asks ANYTHING" in p


def test_order_flow_block_has_known_facts():
    rec = {"total_price": 299, "currency": "INR", "product_title": "Vitamin D3",
           "shipping_address": {"address1": "12 MG Road", "city": "Bangalore", "zip": "560001"}}
    b = build_order_flow_block(rec, "Cash on Delivery")
    assert "INR 299" in b
    assert "Cash on Delivery" in b
    assert "12 MG Road" in b
    assert "Bangalore" in b
    assert "LISTEN FIRST" in b                                       # one-go address fix
    assert "digit-by-digit" in b.lower() or "one-one-zero" in b.lower()   # PIN accuracy fix


def test_generate_call_script():
    s = generate_call_script(CustomerCallJob(
        name="Priya", phone="+919812345678", tag="abandoned_cart",
        product_details=[ProductDetail(product_name="Ashwagandha")]))
    assert s["call_type"] == "abandoned_cart"
    assert "Priya" in s["opening_line"]
    assert s["talking_points"]
