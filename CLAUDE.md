# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A voice AI outbound/inbound calling agent for **Wellness Forever** (a pharmacy/wellness retailer), built as a single FastAPI service (`app.py`, ~2650 lines). It dials customers via Twilio, streams audio bidirectionally to the OpenAI Realtime API for conversation, uses AssemblyAI to transcribe the customer's side for reliable turn-taking, and grounds responses in a local ChromaDB vector store. It's wired into Shopify (abandoned carts, reorders, win-backs) and a separate multi-store cart/order platform, with Postgres as the source of truth for customer/order data and SQLite as the call-job/dispatch log.

**Note:** README.md is stale (describes an older Pinecone-based version). Trust this file and the code over the README. `CLIENT_DEMO_DOCUMENTATION.md` and `CLIENT_REQUIREMENTS_CHECKLIST.md` describe client-facing feature scope, not implementation.

## Commands

```bash
# Install
pip install -r requirements.txt

# Run the server (reads .env, binds 0.0.0.0:$PORT, default 5050)
python app.py

# Run the full test suite
pytest                     # uses pytest.ini: testpaths=tests, quiet mode
pytest tests/test_prompts.py               # single file
pytest tests/test_prompts.py::test_each_type_produces_distinct_prompt  # single test
pytest -k order_guard      # by keyword

# Offline architecture smoke test (no real call, no server needed)
python test_architecture.py

# Docker (app + Postgres, ChromaDB/transcripts as named volumes)
docker compose up --build
```

There is no lint/format command wired up as a script; `black` is in `requirements.txt` if formatting is needed. Tests are plain `pytest` (no async plugin) — async code under test is invoked via `asyncio.run(...)` inside sync test functions (see `tests/test_order_client.py`).

## Architecture

### Call flow (the core of the system)

```
POST /api/trigger-calls (or /api/call/bind-and-dial, /api/abandoned/call/{id}, ...)
  → CustomerCallJob queued on asyncio.Queue
  → _call_dispatcher_loop() (app.py:333), semaphore-limited by MAX_CONCURRENT_CALLS
  → Twilio outbound call → TwiML from /outgoing-call
  → Twilio opens WebSocket to /media-stream (app.py:826)
  → app.py opens its OWN WebSocket to OpenAI Realtime API (wss://api.openai.com/v1/realtime)
  → 4 concurrent coroutines per call (asyncio.gather/create_task):
      receive_from_twilio() — Twilio media→OpenAI input_audio_buffer, feeds AssemblyAI
      send_to_twilio()      — OpenAI audio deltas→Twilio media, handles tool calls + barge-in
      _process_user_text()  — drains finalized user utterances, does RAG lookup, injects into OpenAI
      _silence_watchdog()   — enforces AUTO_DISCONNECT_TIMEOUT and MAX_CALL_DURATION
  → AssemblyAI transcribes the Twilio audio in parallel (twilio_assemblyai_transcriber.py)
    and drives turn-taking / auto-disconnect (if ASSEMBLYAI_API_KEY is unset, falls back
    to OpenAI Realtime's own built-in transcription)
  → ChromaDB RAG (query_chroma, app.py:225) injects product/context snippets — two
    collections: `product_knowledge` (global, from docs/ PDFs) and `call_context`
    (per-call, upserted at dispatch time before the call connects, deleted on call end)
  → TranscriptLogger (app.py:412) writes transcripts/{call_sid}_CALL.txt + persists to DB on call end
```

Barge-in (customer interrupts the AI mid-sentence) is handled via `input_audio_buffer.speech_started` → `_handle_interruption()`, which truncates the in-flight OpenAI response item and sends Twilio a `clear` event.

Twilio strips WebSocket query params on connect, so per-call context (`CustomerCallJob`) is resolved from the Twilio "start" event's `customParameters`, not the URL — see the comment at `app.py:831`. `pending_call_data` (a dict keyed by call_sid) is how the job set up before dialing is handed to the WebSocket handler once Twilio connects.

Inside `/media-stream`, everything is closures over per-call state (`stream_sid`, `call_sid`, `last_user_msg`, etc.) — there's no per-call object; look for `nonlocal` to trace state mutation. Key inner functions (all defined inside `handle_media_stream`, app.py:826+):
- `_start_openai_session()` — picks the system prompt/tools based on job type (see "Call types" below) and starts the Realtime session.
- `receive_from_twilio()` / `send_to_twilio()` — the audio pump, run concurrently via `asyncio.gather`.
- `_handle_confirm_order()` / `_handle_process_order()` — tool-call handlers for the two order-related OpenAI function tools.
- `_silence_watchdog()`, `ConversationEndDetector` (app.py:350) — auto-disconnect logic (farewell detection in Latin + Devanagari script, e.g. "haan ji" / "हाँ जी").
- `terminate_call()` — ends the call via the Twilio REST API.

### Call types / prompt selection

`prompts.py` builds the OpenAI system prompt per call, branching on `CustomerCallJob.tag`:
- `abandoned_cart` / `reorder` / `win_back` — Shopify-classified customer types (`build_system_prompt`), each gets a distinct prompt template (`PROMPT_TEMPLATES` dict) plus, if `ORDER_FLOW_TAGS` includes the tag and Postgres is up, an order-confirmation tool (`CONFIRM_ORDER_TOOL`) is added via `build_order_flow_block`.
- `process_order` — the DB-free "bind and dial" flow (external caller data posted to `/api/call/bind`, no discounts/booking) — uses `build_process_order_prompt` and `PROCESS_ORDER_TOOL`; the tool call posts to `UPDATE_CART_URL` (calling_status/call_summary tracking) and `SEND_CHECKOUT_URL` (the actual email trigger — store emails the customer the checkout/order-process link).
- No job context resolved → falls back to `PROMPT_TEMPLATES["default"]`.

**Order booking is guarded server-side, never trusted to the model.** `order_client.check_order_ready()` (order_client.py) independently verifies a complete delivery address + pincode AND a genuine final affirmative from the customer (not just the model's `final_confirmed` flag) before `place_order()` runs. `tests/test_order_guard.py` exists specifically because bad model output previously booked orders on "Hello" and with a 5-digit PIN — treat this guard as a hard invariant when touching order logic.

### Data storage — two databases, different purposes

- **SQLite** (`database.py`, `calls.db`) — the call-dispatch log: job queue state (queued/dispatching/in_progress/completed/failed), call_sid mapping, Shopify customer sync staging. Ephemeral/operational.
- **PostgreSQL** (`pg_database.py`) — source of truth for abandoned-checkout customers, multi-store carts, confirmed orders, store logins, dispositions. Guarded by `pg.is_available()` everywhere — the app must degrade gracefully (not crash) when Postgres is down; follow that pattern in new code.
- **ChromaDB** (`chroma_db/`, local persistent dir set by `CHROMA_PERSIST_DIR`) — vector store for RAG context, ingested from PDFs in `docs/`. This is what the README calls "Pinecone" — it's stale, the actual implementation is ChromaDB with OpenAI embeddings.
- **In-memory TTL stores** (`call_bindings.py`, `call_results.py`) — short-lived dicts (not DB-backed) for the "bind a call payload externally, dial it, fetch result later" flow (`CALL_BIND_TTL`, `CALL_RESULT_TTL`).

### Other modules

| File | Responsibility |
|---|---|
| `auth.py` | Password hashing, session tokens (admin login + per-store store-admin login). Auth is OFF by default in dev — turns on automatically once `ADMIN_PASSWORD`/`ADMIN_API_KEY` is set. |
| `disposition.py` | Post-call disposition classification (LLM call summarizing outcome) from the transcript. |
| `rate_limit.py` | `SlidingWindowLimiter` (per-IP request throttling on trigger endpoints) + `PhoneCooldown` (don't re-dial the same number too soon). Both are pure/deterministic (take an injectable `now`) — see `tests/test_rate_limit.py` for the pattern. |
| `scheduler.py` | Thin APScheduler wrapper; when `SCHEDULER_ENABLED=true`, periodically runs Shopify sync + auto-triggers pending calls. |
| `order_client.py` | `check_order_ready` (the safety guard, see above) + `place_order` (idempotent by `feed_id`, Postgres-backed). |
| `shopify_client.py` | Shopify Admin API client; `detect_customer_type` classifies a customer as abandoned_cart/reorder/win_back from checkout/order history. |
| `store_client.py` | Normalizes cart payloads from the external multi-store carts API (`STORES_API_URL`/`CARTS_API_URL`). |
| `call_page.html` / `login.html` | Server-rendered admin UI (call trigger UI, transcript viewer, store login) served directly as `HTMLResponse` from `app.py` — no separate frontend build. |
| `models.py` | Pydantic request/response schemas shared across routes. |
| `twilio_assemblyai_transcriber.py` | Bridges Twilio's mulaw audio chunks into AssemblyAI's streaming STT, invoking a callback per finalized user utterance. |

### Auth model

Two independent auth layers, both optional and off unless configured:
- **Admin auth** (`_check_admin_auth`, app.py:557) — HTTP Basic (`ADMIN_USER`/`ADMIN_PASSWORD`) or `X-API-Key: ADMIN_API_KEY`, applied via `admin_auth_middleware` (app.py:603) to the UI + `/api/*` (a small exempt-path set covers Twilio-facing and login routes). Auto-enables once either var is set; otherwise runs open with a loud startup warning. Sees every store.
- **Store login** (`/login`, `auth.py`) — a store admin logs in with `store_id` + password (set via `python set_store_password.py <store_id> <password>`); session-scoped to that store's own carts/orders only. Most `/api/abandoned/*`, `/api/orders`, `/api/call/*` routes resolve `current_store_id(request)` and let the session's store win over any query-param `store_id`.

Route-ordering gotcha: `/api/call/bind-and-dial` is declared *before* `/api/call/{caller_id}` (see comment at app.py:2086) so FastAPI's literal match wins over the path-param route — keep new literal routes ahead of path-param siblings that could shadow them.

Twilio webhook requests are separately verified via `X-Twilio-Signature` (`_twilio_signature_valid`, app.py:580) when `TWILIO_VALIDATE=true` — this requires `PUBLIC_URL` to exactly match the URL Twilio is configured to call.

### Config

All runtime config is environment variables loaded via `.env` (see `.env.example` for the full annotated list — it's the best reference for behavior toggles like `AUTO_DISCONNECT_TIMEOUT`, `MAX_CALL_DURATION`, VAD/noise tuning, and feature flags like `SCHEDULER_ENABLED`/`ORDER_FORWARD_ENABLED`). In Docker, `DB_HOST` is overridden to `db` (the Postgres service name) regardless of `.env`.

## Working conventions seen in this repo

- Tests are small, focused, and describe *why* a case exists in a header comment (often referencing a real bug that was fixed) — follow that style for new tests, especially around the order-confirmation guard and phone normalization, which have both caused production incidents before.
- Pure logic (rate limiting, phone normalization, prompt building, the order guard) is kept dependency-free and unit-testable; DB/network calls are mocked in tests rather than requiring real Postgres/Shopify/Twilio (see `tests/test_order_client.py`'s `FakePG`).
- Phone numbers are normalized to E.164 via `pg.normalize_phone()` before dialing — always route new phone-number handling through it rather than re-implementing formatting.
