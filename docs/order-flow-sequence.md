# Order confirmation — sequence diagrams

What happens once the customer says they want to place an order. Two distinct
tool-call flows fire depending on how the call was dispatched — both are
triggered by the OpenAI Realtime model calling a function tool mid-conversation.

- **Path A — order booking** (`confirm_order` tool): `abandoned_cart` /
  `reorder` / `win_back` calls, where `call_job.tag` is in `ORDER_FLOW_TAGS`
  and the row has an `abandoned_id`. Books a real order into Postgres.
- **Path B — process-order link** (`process_order` tool): DB-free bind/dial
  calls (`call_job.caller_id` set). No address is collected and nothing is
  booked — a single explicit yes emails the customer an order-process link.

> **Guard invariant:** `order_client.check_order_ready()` never trusts the
> model's own `final_confirmed` flag — it independently re-verifies the PIN,
> address length, and that the customer's actual last transcribed reply was a
> genuine affirmative, before `place_order()` runs. This exists because bad
> model output previously booked orders on "Hello" with a 5-digit PIN — see
> `tests/test_order_guard.py`.

## Path A — Order booking

Files: `app.py:966` `_handle_confirm_order`, `order_client.py:30`
`check_order_ready`, `order_client.py:79` `place_order`.

```mermaid
sequenceDiagram
    autonumber
    actor C as Customer
    participant T as AssemblyAI<br/>transcriber
    participant M as OpenAI Realtime<br/>(model)
    participant H as _handle_confirm_order<br/>app.py
    participant G as check_order_ready<br/>order_client.py
    participant O as place_order<br/>order_client.py
    participant PG as Postgres

    M->>C: reads back product, amount,<br/>address & PIN — asks to confirm
    C->>T: "Haan, order confirm kar do"
    T->>H: last_user_msg updated
    M->>H: function_call confirm_order<br/>(delivery_address, pincode, final_confirmed)
    H->>G: check_order_ready(args, last_user_msg, is_affirmative)

    alt any guard fails (bad PIN / short address / no real "yes")
        G-->>H: {ok:false, need, message}
        H-->>M: function_call_output (rejection)
        M->>C: re-reads summary, asks again
    else all checks pass
        G-->>H: None — safe to book
        H->>O: place_order(feed_id, name, phone,<br/>products, address, payment_mode)
        O->>PG: order_exists(feed_id)?
        alt already booked
            PG-->>O: existing row
        else new order
            O->>PG: create_confirmed_order(...)
            PG-->>O: row + order_ref
            opt ORDER_FORWARD_ENABLED
                O->>O: forward to external order API
            end
        end
        O-->>H: {ok:true, order_ref, status:confirmed}
        H-->>M: function_call_output (result)
        M->>C: "Aapka order confirm ho gaya hai — ORD-…"
    end
```

## Path B — Process-order link

Files: `app.py:1022` `_handle_process_order`, `store_client.py`
`update_cart` + `send_checkout`, `call_results.py` `record`.

Two backend calls fire, in order: `update_cart` records
`calling_status`/`call_summary` for tracking only; `send_checkout` is the
actual email trigger. The tool's success (and what the model tells the
customer) is gated on `send_checkout`, not on `update_cart`.

```mermaid
sequenceDiagram
    autonumber
    actor C as Customer
    participant M as OpenAI Realtime<br/>(model)
    participant H as _handle_process_order<br/>app.py
    participant U as store_client<br/>.update_cart
    participant S as store_client<br/>.send_checkout
    participant API as External store API<br/>(/update-cart, /send-checkout)
    participant R as call_results<br/>(in-memory TTL)

    M->>C: "Kya main aapke order ko<br/>process kar doon?"
    C->>M: "Haan / theek hai"
    M->>H: function_call process_order (no args)
    H->>U: update_cart(store_id, cart_id, caller_id,<br/>calling_status="completed")
    U->>API: POST /update-cart
    API-->>U: {ok}
    U-->>H: {ok}  (tracking only — does not gate success)
    H->>S: send_checkout(store_id, caller_id)
    S->>API: POST /send-checkout<br/>{store_id, caller_id}
    API-->>S: {ok}
    S-->>H: {ok}
    H->>R: record(order_processed=send_checkout.ok,<br/>calling_status="completed")
    H-->>M: function_call_output<br/>{ok: send_checkout.ok, message}
    M->>C: "Aapke registered email par<br/>order-process link bhej diya gaya hai"
```

Both handlers reply with a `function_call_output` item over the same OpenAI
Realtime WebSocket, then send `response.create` so the model speaks the
outcome — Path A only after Postgres confirms the write, Path B as soon as
the external API acknowledges.

---

*Rendered version with custom styling: see the published artifact from this
session (ask Claude Code to relink it if the URL was lost).*
