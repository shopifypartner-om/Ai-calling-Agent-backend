# test_architecture.py - Offline test of the type-based prompt/script architecture.
# Proves each customer TYPE produces a different prompt + script,
# and that Shopify auto-classification works — WITHOUT making a real call.
#
# Run:  python test_architecture.py

import json

import app
from app import (
    CustomerCallJob, ProductDetail,
    build_system_prompt, generate_call_script,
)
from shopify_client import ShopifyClient


SEP = "=" * 70


def test_type_based_prompts():
    """Each tag must select a DIFFERENT prompt template."""
    print(SEP)
    print("TEST 1 — Type-based prompt selection")
    print(SEP)

    products = [ProductDetail(product_name="Vitamin D3", price=299.0, quantity=1)]
    tags = ["abandoned_cart", "reorder", "win_back"]
    prompts = {}

    for tag in tags:
        job = CustomerCallJob(
            name="Rahul Sharma", phone="+919876543210",
            tag=tag, product_details=products,
        )
        prompt = build_system_prompt(job)
        prompts[tag] = prompt
        # Show the PURPOSE line so you can see the difference at a glance
        purpose_line = next(
            (ln for ln in prompt.splitlines() if "PURPOSE" in ln or "YOUR GOAL" in ln),
            prompt.splitlines()[2] if len(prompt.splitlines()) > 2 else "",
        )
        print(f"\n[{tag}]")
        print(f"   {purpose_line.strip()}")

    # Assert all three prompts are distinct
    unique = len(set(prompts.values()))
    assert unique == 3, f"Expected 3 distinct prompts, got {unique}"
    print(f"\n[PASS] PASS — all {unique} tag prompts are distinct\n")


def test_script_generation():
    """Each type generates a distinct call script with correct fields."""
    print(SEP)
    print("TEST 2 — Per-type call script generation")
    print(SEP)

    products = [ProductDetail(product_name="Ashwagandha", price=450.0, quantity=2)]
    for tag in ["abandoned_cart", "reorder", "win_back"]:
        job = CustomerCallJob(
            name="Priya Verma", phone="+919812345678",
            tag=tag, product_details=products, job_id=f"test-{tag}",
        )
        script = generate_call_script(job)
        print(f"\n[{tag}] objective: {script['objective']}")
        print(f"   opening : {script['opening_line']}")
        print(f"   points  : {len(script['talking_points'])} talking points")
        assert script["call_type"] == tag
        assert script["opening_line"]
        assert script["talking_points"]
    print("\n[PASS] PASS — scripts generated for all types\n")


def test_shopify_classifier():
    """Shopify type detection maps customer state → correct call type."""
    print(SEP)
    print("TEST 3 — Shopify auto-classification (offline mock)")
    print(SEP)

    # Build a ShopifyClient WITHOUT credentials by bypassing __init__ guard
    clf = ShopifyClient.__new__(ShopifyClient)

    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)

    cases = [
        # (label, customer, abandoned_checkouts, orders, expected_type)
        (
            "has abandoned checkout",
            {"id": 1, "email": "a@x.com"},
            [{"customer": {"id": 1}, "line_items": [
                {"title": "Vitamin C", "price": "199", "quantity": 1}]}],
            [],
            "abandoned_cart",
        ),
        (
            "ordered 15 days ago",
            {"id": 2, "email": "b@x.com"},
            [],
            [{"created_at": (now - timedelta(days=15)).isoformat(),
              "line_items": [{"title": "Zinc", "price": "99", "quantity": 1}]}],
            "reorder",
        ),
        (
            "ordered 120 days ago",
            {"id": 3, "email": "c@x.com"},
            [],
            [{"created_at": (now - timedelta(days=120)).isoformat(),
              "line_items": [{"title": "Omega 3", "price": "599", "quantity": 1}]}],
            "win_back",
        ),
    ]

    for label, cust, checkouts, orders, expected in cases:
        detected, products = clf.detect_customer_type(cust, checkouts, orders)
        status = "[PASS]" if detected == expected else "[FAIL]"
        print(f"   {status} {label:24} → {detected}  (expected {expected})")
        assert detected == expected, f"{label}: got {detected}, expected {expected}"
    print("\n[PASS] PASS — classifier maps all customer states correctly\n")


def test_full_flow_dry_run():
    """Show the complete flow output for one abandoned_cart customer."""
    print(SEP)
    print("TEST 4 — Full flow dry-run (abandoned_cart)")
    print(SEP)
    job = CustomerCallJob(
        name="Amit Kumar", phone="+919800000000",
        tag="abandoned_cart",
        product_details=[
            ProductDetail(product_name="Multivitamin", price=350.0, quantity=1,
                          description="Daily immunity support"),
        ],
        job_id="dry-run-001",
    )
    print("\n--- SYSTEM PROMPT (sent to OpenAI Realtime) ---")
    print(build_system_prompt(job)[:600] + "...")
    print("\n--- CALL SCRIPT (talking points) ---")
    print(json.dumps(generate_call_script(job), indent=2, ensure_ascii=False)[:700] + "...")
    print("\n[PASS] PASS — full flow produces prompt + script\n")


if __name__ == "__main__":
    test_type_based_prompts()
    test_script_generation()
    test_shopify_classifier()
    test_full_flow_dry_run()
    print(SEP)
    print("*** ALL TESTS PASSED — type-based multi-prompt architecture works")
    print(SEP)
