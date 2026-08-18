# app.py - Dynamic API-triggered multi-call agent with ChromaDB RAG
# Architecture:
#   POST /api/trigger-calls  →  asyncio.Queue  →  Call Dispatcher (semaphore-limited)
#   →  Twilio outbound call  →  /outgoing-call (TwiML)  →  /media-stream (WebSocket)
#   →  OpenAI Realtime API (gpt-4o-realtime)  +  ChromaDB RAG  →  Audio to customer
#
# Key features:
#   • Accepts JSON payload: name, phone, tag, product_details
#   • Tag-based dynamic prompts  (abandoned_cart | reorder | win_back | custom)
#   • Concurrent call workers   (MAX_CONCURRENT_CALLS env var)
#   • ChromaDB local vector store for zero-network-latency RAG
#   • Product context pre-injected into system prompt (true 0-latency per call)
#   • Transcript logging per call
#   • Auto-disconnect after farewell exchange
# =============================================================================

import os
import re
import json
import base64
import asyncio
from pathlib import Path
from typing import List, Optional, Dict
import logging
from datetime import datetime
import queue as stdlib_queue

import uuid

import websockets
from fastapi import FastAPI, WebSocket, Request, Query, HTTPException, Depends
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.websockets import WebSocketDisconnect
from twilio.twiml.voice_response import VoiceResponse, Connect
from twilio.rest import Client
from dotenv import load_dotenv
from pydantic import BaseModel

import hashlib
import hmac as hmac_module

import httpx

import database as db
import pg_database as pg
from shopify_client import ShopifyClient, shopify_enabled
import scheduler as sched_module
import disposition as disp
import order_client
import store_client
import auth
import call_bindings
import call_results
from rate_limit import SlidingWindowLimiter, PhoneCooldown

import openai
import chromadb
from chromadb.utils.embedding_functions import OpenAIEmbeddingFunction
from twilio.base.exceptions import TwilioRestException

# GA Realtime model. Override in .env with REALTIME_MODEL if your account
# has a different snapshot (e.g. gpt-realtime-2, gpt-4o-realtime-preview-2024-12-17).
REALTIME_MODEL = os.getenv('REALTIME_MODEL', 'gpt-realtime')

load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# ---------- ASSEMBLYAI (optional) ----------
try:
    from twilio_assemblyai_transcriber import TwilioUserTranscriber
    ASSEMBLYAI_AVAILABLE = True
except Exception as e:
    logger.warning(f"AssemblyAI transcriber disabled: {e}")
    ASSEMBLYAI_AVAILABLE = False

# =============================================================================
# CONFIG
# =============================================================================
OPENAI_API_KEY        = os.getenv('OPENAI_API_KEY')
PUBLIC_URL            = os.getenv('PUBLIC_URL', '').rstrip('/')
TWILIO_ACCOUNT_SID    = os.getenv('TWILIO_ACCOUNT_SID')
TWILIO_AUTH_TOKEN     = os.getenv('TWILIO_AUTH_TOKEN')
TWILIO_CALLER_NUMBER  = os.getenv('TWILIO_CALLER_NUMBER')
ASSEMBLYAI_API_KEY    = os.getenv('ASSEMBLYAI_API_KEY')
PORT                  = int(os.getenv('PORT', 5050))
MAX_CONCURRENT_CALLS  = int(os.getenv('MAX_CONCURRENT_CALLS', 5))
# On restart: re-dial calls that were still queued? Default false (safe — no surprise
# auto-dials). When false, interrupted calls are marked failed and rows freed for re-call.
RESUME_QUEUE_ON_STARTUP = os.getenv('RESUME_QUEUE_ON_STARTUP', 'false').lower() == 'true'

# ---- Rate limiting ----
# Max trigger requests per IP per window (stops loops / double-clicks).
TRIGGER_RATE_MAX      = int(os.getenv('TRIGGER_RATE_MAX', 30))
TRIGGER_RATE_WINDOW   = int(os.getenv('TRIGGER_RATE_WINDOW', 60))
# Don't dial the SAME phone number again within this many seconds.
PHONE_DIAL_COOLDOWN   = int(os.getenv('PHONE_DIAL_COOLDOWN', 300))
CHROMA_PERSIST_DIR    = os.getenv('CHROMA_PERSIST_DIR', 'chroma_db')
TOP_K                 = int(os.getenv('TOP_K', 3))
AUTO_DISCONNECT_ENABLED = os.getenv('AUTO_DISCONNECT_ENABLED', 'true').lower() == 'true'
AUTO_DISCONNECT_TIMEOUT = int(os.getenv('AUTO_DISCONNECT_TIMEOUT', 7))
# Hard safety cap — force-end any call after this many seconds (0 = disabled).
# Prevents a stuck call from burning Realtime audio tokens indefinitely.
MAX_CALL_DURATION       = int(os.getenv('MAX_CALL_DURATION', 360))
VOICE                 = os.getenv('VOICE', 'shimmer')
SHOPIFY_WEBHOOK_SECRET = os.getenv('SHOPIFY_WEBHOOK_SECRET', '')

# ---- Admin authentication (protects the UI + all /api endpoints) ----
# Auth is ON whenever ADMIN_PASSWORD or ADMIN_API_KEY is set. If neither is set,
# auth is OFF (fine for local dev) and a loud warning is logged at startup.
ADMIN_USER            = os.getenv('ADMIN_USER', 'admin')
ADMIN_PASSWORD        = os.getenv('ADMIN_PASSWORD', '')
ADMIN_API_KEY         = os.getenv('ADMIN_API_KEY', '')      # optional: for Postman/curl via X-API-Key
AUTH_ENABLED          = bool(ADMIN_PASSWORD or ADMIN_API_KEY)

# ---- Twilio webhook signature validation ----
# Rejects forged POSTs to Twilio-facing endpoints. ON by default whenever a Twilio
# auth token is present; set TWILIO_VALIDATE=false to disable (e.g. local testing).
TWILIO_VALIDATE       = os.getenv('TWILIO_VALIDATE', 'true').lower() == 'true'

# ---- Background-noise / voice-activity tuning (ignore background voices) ----
# NOISE_REDUCTION: near_field (phone held close) | far_field (speakerphone) | off
NOISE_REDUCTION       = os.getenv('NOISE_REDUCTION', 'near_field').lower()
# VAD_TYPE: server_vad (energy-based, tunable) | semantic_vad (smarter turn detection)
VAD_TYPE              = os.getenv('VAD_TYPE', 'server_vad').lower()
# Higher threshold => softer/background speech is ignored (0.0–1.0)
VAD_THRESHOLD         = float(os.getenv('VAD_THRESHOLD', 0.6))
VAD_PREFIX_PADDING_MS = int(os.getenv('VAD_PREFIX_PADDING_MS', 300))
# Longer silence => waits for a clear pause before responding (ignores brief blips)
VAD_SILENCE_MS        = int(os.getenv('VAD_SILENCE_MS', 700))
# AssemblyAI turn filtering — this is what actually drives replies, so gating it
# on confidence is the real defense against background voices / phantom transcripts.
AAI_MIN_CONFIDENCE    = float(os.getenv('AAI_MIN_CONFIDENCE', 0.5))
AAI_MIN_WORDS         = int(os.getenv('AAI_MIN_WORDS', 1))
ABANDONED_FEED_URL     = os.getenv('ABANDONED_FEED_URL', 'https://demo4.vcto.in/api/abandoned/feed')
DEFAULT_PAYMENT_MODE   = os.getenv('DEFAULT_PAYMENT_MODE', 'Cash on Delivery')
# Which call tags may confirm/book an order in-call (comma-separated). Abandoned cart only for now.
ORDER_FLOW_TAGS        = [t.strip() for t in os.getenv('ORDER_FLOW_TAGS', 'abandoned_cart').split(',') if t.strip()]

TRANSCRIPTS_DIR = Path("transcripts")
TRANSCRIPTS_DIR.mkdir(exist_ok=True)

if not OPENAI_API_KEY:
    raise ValueError("OPENAI_API_KEY required in .env")
if not PUBLIC_URL:
    raise ValueError("PUBLIC_URL required in .env")

openai.api_key = OPENAI_API_KEY

# =============================================================================
# CHROMADB  (local — zero network latency)
# =============================================================================
_chroma_client = chromadb.PersistentClient(path=CHROMA_PERSIST_DIR)
_openai_ef = OpenAIEmbeddingFunction(
    api_key=OPENAI_API_KEY,
    model_name="text-embedding-3-small"   # fast & cost-efficient
)
product_collection = _chroma_client.get_or_create_collection(
    name="product_knowledge",
    embedding_function=_openai_ef,
    metadata={"hnsw:space": "cosine"}
)
# Per-call customer context — upserted at dispatch, deleted after call
call_context_collection = _chroma_client.get_or_create_collection(
    name="call_context",
    embedding_function=_openai_ef,
    metadata={"hnsw:space": "cosine"}
)
logger.info(f"ChromaDB ready: {CHROMA_PERSIST_DIR} | knowledge={product_collection.count()} | call_ctx={call_context_collection.count()}")

# =============================================================================
# TWILIO CLIENT
# =============================================================================
twilio_client = None
if TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN:
    twilio_client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
else:
    logger.warning("Twilio credentials missing — calling disabled")

# =============================================================================
# DATA MODELS + PROMPTS  (extracted into models.py / prompts.py)
# =============================================================================
from models import (
    ProductDetail, CustomerCallJob, TriggerCallsRequest, KnowledgeItem,
    ManualAbandonedCustomer, ManualOrderConfirm, CallBindData,
)
from prompts import (
    PROMPT_TEMPLATES, NAME_USAGE_RULE, format_product_context, build_system_prompt,
    format_shipping_address, CONFIRM_ORDER_TOOL, build_order_flow_block,
    SCRIPT_TEMPLATES, generate_call_script,
    PROCESS_ORDER_TOOL, build_process_order_prompt,
)



# =============================================================================
# GLOBAL CALL STATE
# =============================================================================
pending_call_data: Dict[str, CustomerCallJob] = {}  # call_sid → CustomerCallJob
call_sid_to_abandoned: Dict[str, int] = {}          # call_sid → abandoned feed_id (for auto-check)
_call_queue:     asyncio.Queue     = None  # type: ignore  — set at startup
_call_semaphore: asyncio.Semaphore = None  # type: ignore  — set at startup

# Rate limiters
_trigger_limiter = SlidingWindowLimiter(TRIGGER_RATE_MAX, TRIGGER_RATE_WINDOW)
_phone_cooldown  = PhoneCooldown(PHONE_DIAL_COOLDOWN)
# Brute-force guard on login / password-reset (per IP)
_login_limiter   = SlidingWindowLimiter(10, 60)


def _rate_limit_trigger(request: Request):
    """FastAPI dependency — throttle call-triggering endpoints per client IP."""
    ip = request.client.host if request.client else "unknown"
    if not _trigger_limiter.allow(f"trigger:{ip}"):
        raise HTTPException(429, f"Rate limit exceeded (max {TRIGGER_RATE_MAX} "
                                 f"requests / {TRIGGER_RATE_WINDOW}s). Slow down.")

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================




def query_chroma(user_text: str, top_k: int = TOP_K, job_id: Optional[str] = None) -> List[str]:
    """
    Query ChromaDB for relevant context.
    - product_knowledge: general product/brand knowledge (global)
    - call_context: per-call customer & product data (job-scoped)
    """
    if not user_text:
        return []
    docs: List[str] = []

    # General product knowledge
    try:
        count = product_collection.count()
        if count > 0:
            res = product_collection.query(
                query_texts=[user_text],
                n_results=min(top_k, count)
            )
            docs.extend(d for d in res.get("documents", [[]])[0] if d)
    except Exception as e:
        logger.debug(f"ChromaDB product query: {e}")

    # Per-call customer context (inserted at dispatch time)
    if job_id:
        try:
            ctx_count = call_context_collection.count()
            if ctx_count > 0:
                res = call_context_collection.query(
                    query_texts=[user_text],
                    n_results=1,
                    where={"job_id": job_id}
                )
                docs.extend(d for d in res.get("documents", [[]])[0] if d)
        except Exception as e:
            logger.debug(f"ChromaDB call_ctx query: {e}")

    return docs


def upsert_call_context(job: "CustomerCallJob") -> None:
    """Insert per-call customer context into ChromaDB before the call starts."""
    if not job.job_id:
        return
    doc = (
        f"Customer: {job.name}\n"
        f"Call Type: {job.tag}\n"
        f"Products:\n{format_product_context(job)}\n"
        f"Extra Context: {job.extra_context or 'None'}\n"
        f"Custom Notes: {job.custom_prompt or 'None'}"
    )
    try:
        call_context_collection.upsert(
            ids=[f"ctx_{job.job_id}"],
            documents=[doc],
            metadatas=[{"job_id": job.job_id, "tag": job.tag, "name": job.name}],
        )
    except Exception as e:
        logger.warning(f"[CHROMA] call_context upsert failed: {e}")


def delete_call_context(job_id: str) -> None:
    """Remove per-call context from ChromaDB after the call ends."""
    try:
        call_context_collection.delete(ids=[f"ctx_{job_id}"])
    except Exception:
        pass

# =============================================================================
# CALL DISPATCHER  (background async task)
# =============================================================================

async def _dispatch_one_call(job: CustomerCallJob):
    """Initiate one Twilio call; release semaphore on failure."""
    try:
        if not twilio_client:
            logger.error("Twilio not configured")
            if job.job_id: db.set_failed(job.job_id, "Twilio not configured")
            _call_semaphore.release()
            return
        if job.job_id: db.set_dispatching(job.job_id)

        # Inject per-call customer context into ChromaDB before call connects
        upsert_call_context(job)

        call = twilio_client.calls.create(
            to=job.phone,
            from_=TWILIO_CALLER_NUMBER,
            url=f"{PUBLIC_URL}/outgoing-call",
            # Twilio calls this when the call ends — a reliable backup that marks
            # the abandoned customer 'checked' independent of the WebSocket teardown.
            status_callback=f"{PUBLIC_URL}/call-status-callback",
            status_callback_event=["completed"],
            status_callback_method="POST",
        )
        pending_call_data[call.sid] = job
        # Map call_sid → abandoned feed_id so we can auto-check even if call_job
        # resolution is imperfect (recovered from call_sid in the finally block).
        if job.abandoned_id is not None:
            call_sid_to_abandoned[call.sid] = job.abandoned_id
        if job.job_id: db.set_call_sid(job.job_id, call.sid)
        logger.info(f"[DISPATCH] sid={call.sid}  phone={job.phone}  tag={job.tag}  name={job.name}")
    except Exception as e:
        logger.error(f"[DISPATCH ERROR] phone={job.phone}: {e}")
        if job.job_id: db.set_failed(job.job_id, str(e))
        _phone_cooldown.clear(job.phone)   # dial failed → allow immediate re-call
        _call_semaphore.release()


async def _call_dispatcher_loop():
    """Drain the call queue, honouring MAX_CONCURRENT_CALLS via semaphore."""
    logger.info(f"Call dispatcher running (max_concurrent={MAX_CONCURRENT_CALLS})")
    while True:
        try:
            job: CustomerCallJob = await _call_queue.get()
            await _call_semaphore.acquire()          # blocks until a slot is free
            asyncio.create_task(_dispatch_one_call(job))
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Dispatcher error: {e}")

# =============================================================================
# CONVERSATION HELPERS
# =============================================================================

class ConversationEndDetector:
    """
    Permission-based call ending:
      1. When the info is complete + user thanks, the AI asks permission to
         disconnect (a line containing 'disconnect' / 'call ko band').
      2. If the user then affirms (haan / yes / theek hai ...) → disconnect.
      3. Otherwise, if the user stays SILENT for `timeout_seconds` after the
         permission question → auto-disconnect.
    """
    def __init__(self, timeout_seconds: int = 7):
        self.timeout_seconds = timeout_seconds
        self.last_activity_time = None
        self.disconnect_requested = False        # AI has asked to end the call
        self.disconnect_request_time = None

        # AI's permission-to-disconnect question markers (Latin + Devanagari,
        # because both AssemblyAI and OpenAI may transcribe Hindi in either script)
        self._disconnect_markers = [
            "disconnect", "call ko band", "call band kar", "call end",
            "end the call", "hang up", "call ko disconnect", "call samapt",
            "call kaat", "call katm",
            # Devanagari
            "डिस्कनेक्ट", "कॉल बंद", "कॉल काट", "कॉल समाप्त", "कॉल ख़त्म",
            "कॉल खत्म", "बंद कर", "डिसकनेक्ट",
        ]
        # User's affirmative replies (deliberately excludes bare "ji" / "जी")
        self._affirmatives = [
            "haan", "haanji", "haan ji", "ji haan", "haa", "ha ji",
            "yes", "yeah", "yep", "yup", "sure",
            "theek hai", "thik hai", "ok", "okay", "bilkul",
            "kar do", "kardo", "kar dijiye", "kar dena",
            "kar sakti", "kar sakte", "kar sakat", "please karo", "zaroor", "jaroor",
            # Devanagari
            "हाँ", "हां", "हा", "जी हाँ", "जी हां", "हाँजी", "हांजी",
            "ठीक है", "ठीक", "बिल्कुल", "कर दीजिए", "कर दो", "कर दें",
            "कर सकती", "कर सकते", "ज़रूर", "जरूर", "हां जी", "हाँ जी",
        ]

    def update_activity(self):
        self.last_activity_time = datetime.now()

    def check_disconnect_request(self, assistant_text: str) -> bool:
        """True if the AI just asked permission to end the call."""
        t = (assistant_text or "").lower()
        return any(k in t for k in self._disconnect_markers)

    def mark_disconnect_requested(self):
        self.disconnect_requested = True
        self.disconnect_request_time = datetime.now()
        self.update_activity()

    def check_user_affirmative(self, user_text: str) -> bool:
        t = (user_text or "").lower().strip()
        return any(k in t for k in self._affirmatives)

    def silence_exceeded(self) -> bool:
        """True if the AI asked to disconnect and the user has been silent past the timeout."""
        if not self.disconnect_requested or not self.last_activity_time:
            return False
        return (datetime.now() - self.last_activity_time).total_seconds() >= self.timeout_seconds


class TranscriptLogger:
    def __init__(self, call_sid: str, tag: str = "unknown"):
        self.call_sid = call_sid
        self.transcript_file = TRANSCRIPTS_DIR / f"{call_sid}_CALL.txt"
        self.conversation_log: List[str] = []
        self.call_started = datetime.now()
        self.last_user_message = ""
        self.last_assistant_message = ""
        self.placeholder_logged_time = None
        self.placeholder_timeout = 3.0
        with open(self.transcript_file, 'w', encoding='utf-8') as f:
            f.write(f"CALL TRANSCRIPT\nCall SID: {call_sid}\nTag: {tag}\n"
                    f"Call Started: {self.call_started.strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"{'='*50}\n\n")

    def log_user_message(self, text: str, replace_placeholder: bool = False):
        if text == self.last_user_message or text.startswith("The user asked:"):
            return
        clean = text.strip()
        if self.last_user_message:
            import difflib
            ratio = difflib.SequenceMatcher(None, self.last_user_message.lower(), clean.lower()).ratio()
            if ratio > 0.8:
                return
        if clean and len(clean) > 1:
            entry = f"[{datetime.now().strftime('%H:%M:%S')}] USER: {clean}\n"
            if replace_placeholder:
                self._replace_last_placeholder(entry)
            else:
                self.conversation_log.append(entry)
                self._write(entry)
            self.last_user_message = text

    def log_assistant_message(self, text: str):
        if text == self.last_assistant_message:
            return
        clean = text.strip()
        if clean and len(clean) > 3:
            entry = f"[{datetime.now().strftime('%H:%M:%S')}] ASSISTANT: {clean}\n"
            self.conversation_log.append(entry)
            self._write(entry)
            self.last_assistant_message = text

    def log_system_event(self, event: str):
        entry = f"[{datetime.now().strftime('%H:%M:%S')}] SYSTEM: {event}\n"
        self.conversation_log.append(entry)
        self._write(entry)

    def log_placeholder(self, text: str = "[USER SPEAKING...]"):
        self.placeholder_logged_time = datetime.now()
        entry = f"[{self.placeholder_logged_time.strftime('%H:%M:%S')}] USER: {text}\n"
        self.conversation_log.append(entry)
        self._write(entry)

    def has_recent_placeholder(self) -> bool:
        if not self.placeholder_logged_time:
            return False
        return (datetime.now() - self.placeholder_logged_time).total_seconds() <= self.placeholder_timeout

    def _replace_last_placeholder(self, new_entry: str):
        for i in range(len(self.conversation_log) - 1, -1, -1):
            if "USER:" in self.conversation_log[i]:
                self.conversation_log[i] = new_entry
                self._rewrite()
                return
        self.conversation_log.append(new_entry)
        self._write(new_entry)

    def _write(self, text: str):
        try:
            with open(self.transcript_file, 'a', encoding='utf-8') as f:
                f.write(text); f.flush()
        except Exception as e:
            logger.error(f"Transcript write error: {e}")

    def _rewrite(self):
        try:
            with open(self.transcript_file, 'w', encoding='utf-8') as f:
                f.write(f"CALL TRANSCRIPT\nCall SID: {self.call_sid}\n"
                        f"Call Started: {self.call_started.strftime('%Y-%m-%d %H:%M:%S')}\n"
                        f"{'='*50}\n\n")
                for entry in self.conversation_log:
                    f.write(entry)
                f.flush()
        except Exception as e:
            logger.error(f"Transcript rewrite error: {e}")

    def finalize_transcript(self):
        ended = datetime.now()
        duration = ended - self.call_started
        self._write(
            f"\n{'='*50}\nCall Ended: {ended.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"Duration:   {str(duration).split('.')[0]}\n"
            f"Exchanges:  {len([l for l in self.conversation_log if 'SYSTEM' not in l])}\n"
        )
        logger.info(f"Transcript saved: {self.transcript_file}")


active_transcripts: Dict[str, TranscriptLogger] = {}

# =============================================================================
# FASTAPI APP
# =============================================================================
app = FastAPI(title="Wellness Forever AI Calling Agent", version="3.0")

# CORS — restricted to localhost only (safe for the local Call UI / preview panels).
# This lets the Call UI reach the API even when opened from a different local port
# (e.g. a VS Code preview panel) without exposing the API to the public internet.
from fastapi.middleware.cors import CORSMiddleware
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Admin authentication middleware
# Protects the UI + all /api endpoints with HTTP Basic auth (browser login dialog)
# OR an X-API-Key header (for Postman/curl). Twilio-facing webhooks are exempt —
# Twilio can't send admin credentials; those are protected by signature checks.
# ---------------------------------------------------------------------------
import secrets as _secrets

# Paths that must be reachable WITHOUT a store session:
#  - Twilio / webhook endpoints (signature-checked instead)
#  - the login / password-reset pages + their APIs
_AUTH_EXEMPT_PATHS = {
    "/outgoing-call", "/incoming-call", "/call-status-callback",
    "/shopify/webhook", "/favicon.ico", "/health",
    "/login", "/logout", "/api/login",
}


def _session_store_id(request: Request) -> Optional[str]:
    """Store id from the session cookie, or None."""
    return auth.get_session_store(request.cookies.get("session"))


def current_store_id(request: Request) -> Optional[str]:
    """FastAPI dependency: the logged-in store's id, or None for a master
    (X-API-Key / Basic) session that is allowed to see every store."""
    return _session_store_id(request)


def _check_admin_auth(request: Request) -> bool:
    # 1) Logged-in session cookie (admin session, or store-scoped session)
    if auth.get_session(request.cookies.get("session")):
        return True
    # 2) X-API-Key header (master — API clients / testing)
    if ADMIN_API_KEY:
        key = request.headers.get("X-API-Key", "")
        if key and _secrets.compare_digest(key, ADMIN_API_KEY):
            return True
    # 3) HTTP Basic auth (master — curl -u / legacy)
    if ADMIN_PASSWORD:
        header = request.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(header[6:]).decode("utf-8").partition(":")
                if (_secrets.compare_digest(user, ADMIN_USER)
                        and _secrets.compare_digest(pw, ADMIN_PASSWORD)):
                    return True
            except Exception:
                pass
    return False


def _twilio_signature_valid(request: Request, params: dict) -> bool:
    """
    Verify the request genuinely came from Twilio using X-Twilio-Signature.
    Reconstructs the URL from PUBLIC_URL (the address Twilio actually signed against)
    rather than request.url, which behind ngrok/proxy shows the internal host.
    """
    if not TWILIO_VALIDATE or not TWILIO_AUTH_TOKEN:
        return True   # validation disabled or no token configured
    signature = request.headers.get("X-Twilio-Signature", "")
    if not signature:
        return False
    try:
        from twilio.request_validator import RequestValidator
        validator = RequestValidator(TWILIO_AUTH_TOKEN)
        url = (PUBLIC_URL or str(request.base_url).rstrip("/")) + request.url.path
        if request.url.query:
            url += "?" + request.url.query
        return validator.validate(url, params, signature)
    except Exception as e:
        logger.error(f"[TWILIO VALIDATE] error: {e}")
        return False


@app.middleware("http")
async def admin_auth_middleware(request: Request, call_next):
    if not AUTH_ENABLED:
        return await call_next(request)                 # auth disabled (dev)
    if request.method == "OPTIONS":
        return await call_next(request)                 # CORS preflight
    path = request.url.path
    if path in _AUTH_EXEMPT_PATHS:
        return await call_next(request)                 # login pages / Twilio webhooks
    if _check_admin_auth(request):
        return await call_next(request)
    # Not authenticated. Browsers → login page; API/XHR → 401 JSON.
    from starlette.responses import RedirectResponse, JSONResponse
    accept = request.headers.get("accept", "")
    if "text/html" in accept and request.method == "GET":
        return RedirectResponse(url="/login", status_code=302)
    return JSONResponse({"detail": "Authentication required"}, status_code=401)

# ---------------------------------------------------------------------------
# POST /api/trigger-calls  — Main entry point for dynamic call campaigns
# ---------------------------------------------------------------------------
@app.post("/api/trigger-calls", dependencies=[Depends(_rate_limit_trigger)])
async def trigger_calls(body: TriggerCallsRequest):
    """
    Accepts a JSON list of customers and enqueues outbound calls.

    Request body example:
    {
      "customers": [
        {
          "name": "Rahul Sharma",
          "phone": "+919876543210",
          "tag": "abandoned_cart",
          "product_details": [
            {"product_name": "Vitamin D3", "price": 299.0, "quantity": 1}
          ]
        }
      ]
    }

    Supported tags: abandoned_cart | reorder | win_back | custom | (any -> default)
    """
    if not twilio_client:
        raise HTTPException(503, "Twilio not configured")
    if not body.customers:
        raise HTTPException(400, "No customers provided")

    queued, skipped = [], []
    for c in body.customers:
        # Per-phone cooldown — don't double-dial the same number
        if not _phone_cooldown.try_reserve(c.phone):
            skipped.append({"name": c.name, "phone": c.phone,
                            "reason": f"dialed recently (cooldown {PHONE_DIAL_COOLDOWN}s)"})
            logger.info(f"[SKIP] {c.name} ({c.phone}) — phone cooldown")
            continue
        job = c.model_copy(update={"job_id": str(uuid.uuid4())})
        await _call_queue.put(job)
        db.create_record(
            job_id=job.job_id,
            name=job.name,
            phone=job.phone,
            tag=job.tag,
            product_details=[p.model_dump() for p in job.product_details],
            extra_context=job.extra_context,
            abandoned_id=job.abandoned_id,
        )
        queued.append({"job_id": job.job_id, "name": job.name, "phone": job.phone, "tag": job.tag})
        logger.info(f"[QUEUED] job_id={job.job_id} {job.name} ({job.phone}) tag={job.tag}")

    return {
        "status": "queued",
        "queued_count": len(queued),
        "skipped_count": len(skipped),
        "skipped": skipped,
        "queue_size": _call_queue.qsize(),
        "customers": queued,
    }

# ---------------------------------------------------------------------------
# GET /api/call-status
# ---------------------------------------------------------------------------
@app.get("/api/call-status")
async def call_status():
    """Live queue and concurrency status."""
    return {
        "queue_size":             _call_queue.qsize() if _call_queue else 0,
        "active_slots_available": _call_semaphore._value if _call_semaphore else 0,
        "max_concurrent_calls":   MAX_CONCURRENT_CALLS,
        "pending_call_sids":      list(pending_call_data.keys()),
        "shopify_enabled":        shopify_enabled(),
        "scheduler_running":      sched_module.is_running(),
        "scheduler_next_run":     sched_module.get_next_run(),
        "call_context_docs":      call_context_collection.count(),
    }

# ---------------------------------------------------------------------------
# POST /api/add-knowledge  — Upsert product docs into ChromaDB
# ---------------------------------------------------------------------------
@app.post("/api/add-knowledge")
async def add_knowledge(items: List[KnowledgeItem]):
    """
    Add product knowledge documents to ChromaDB for RAG retrieval during calls.

    Example:
    [{"doc_id": "vitd3-001",
      "content": "Vitamin D3 500 IU tablet. Supports bone health. Take 1 daily.",
      "metadata": {"category": "supplements"}}]
    """
    if not items:
        raise HTTPException(400, "No items provided")
    try:
        product_collection.upsert(
            ids=[i.doc_id for i in items],
            documents=[i.content for i in items],
            metadatas=[i.metadata or {} for i in items],
        )
        return {"status": "ok", "upserted": len(items), "total_docs": product_collection.count()}
    except Exception as e:
        raise HTTPException(500, str(e))

# ---------------------------------------------------------------------------
# GET /api/knowledge-stats
# ---------------------------------------------------------------------------
@app.get("/api/knowledge-stats")
async def knowledge_stats():
    return {"total_docs": product_collection.count(), "collection": "product_knowledge"}

# ---------------------------------------------------------------------------
# GET/POST /make-call  — Legacy single-call trigger (unchanged)
# ---------------------------------------------------------------------------
@app.api_route("/make-call", methods=["GET", "POST"], dependencies=[Depends(_rate_limit_trigger)])
async def make_call(to_number: str = Query(None)):
    if not twilio_client:
        return {"status": "error", "message": "Twilio not configured"}
    to = to_number or os.getenv("TO_NUMBER")
    if not _phone_cooldown.try_reserve(to):
        left = int(_phone_cooldown.seconds_left(to))
        raise HTTPException(429, f"This number was just dialed — try again in {left}s.")
    call = twilio_client.calls.create(
        to=to, from_=TWILIO_CALLER_NUMBER, url=f"{PUBLIC_URL}/outgoing-call"
    )
    return {"status": "initiated", "call_sid": call.sid}

# ---------------------------------------------------------------------------
# /outgoing-call  — TwiML response; passes call_sid to WebSocket URL
# ---------------------------------------------------------------------------
@app.api_route("/outgoing-call", methods=["GET", "POST"])
async def handle_outgoing_call(request: Request):
    form_data = await request.form()
    if not _twilio_signature_valid(request, dict(form_data)):
        logger.warning("[OUTGOING-CALL] invalid Twilio signature — rejected")
        raise HTTPException(403, "Invalid Twilio signature")
    call_sid  = form_data.get('CallSid', '')
    wss_base  = PUBLIC_URL.replace("https://", "wss://")
    ws_url    = f"{wss_base}/media-stream"
    response  = VoiceResponse()
    connect   = Connect()
    stream    = connect.stream(url=ws_url)
    # Twilio strips URL query params on WebSocket connect, so pass call_sid as a
    # <Parameter> — it arrives in the "start" event's customParameters.
    if call_sid:
        stream.parameter(name="call_sid", value=call_sid)
    response.append(connect)
    logger.info(f"[OUTGOING-CALL] call_sid={call_sid}  ws_url={ws_url}")
    return HTMLResponse(content=str(response), media_type="application/xml")

# ---------------------------------------------------------------------------
# /call-status-callback  — Twilio hits this when a call ends (reliable auto-check)
# ---------------------------------------------------------------------------
@app.api_route("/call-status-callback", methods=["POST"])
async def call_status_callback(request: Request):
    form        = await request.form()
    if not _twilio_signature_valid(request, dict(form)):
        logger.warning("[STATUS CALLBACK] invalid Twilio signature — rejected")
        raise HTTPException(403, "Invalid Twilio signature")
    call_sid    = form.get("CallSid", "")
    call_status = form.get("CallStatus", "")
    logger.info(f"[STATUS CALLBACK] sid={call_sid} status={call_status}")

    abandoned_id = call_sid_to_abandoned.get(call_sid)
    if abandoned_id is not None and pg.is_available():
        try:
            if call_status == "completed":
                # Call connected and finished → AI called + talked → checked.
                pg.mark_checked(abandoned_id)
                logger.info(f"[STATUS CALLBACK] Marked abandoned_id={abandoned_id} checked")
            else:
                # busy / no-answer / failed / canceled → customer did NOT pick up.
                # Revert to 'pending' so the admin can call again — unless the call
                # was already successfully completed/checked.
                rec = pg.get_abandoned_by_caller_id(abandoned_id)
                if rec and not rec.get("checked"):
                    pg.set_call_status(abandoned_id, "pending")
                    if rec.get("phone"):
                        _phone_cooldown.clear(rec["phone"])   # not picked → allow immediate re-call
                    logger.info(f"[STATUS CALLBACK] abandoned_id={abandoned_id} not picked ({call_status}) → pending")
        except Exception as e:
            logger.error(f"[STATUS CALLBACK] error: {e}")
    return {"ok": True}

# ---------------------------------------------------------------------------
# /incoming-call  — TwiML for inbound calls
# ---------------------------------------------------------------------------
@app.api_route("/incoming-call", methods=["GET", "POST"])
async def handle_incoming_call(request: Request):
    form_data = await request.form()
    if not _twilio_signature_valid(request, dict(form_data)):
        logger.warning("[INCOMING-CALL] invalid Twilio signature — rejected")
        raise HTTPException(403, "Invalid Twilio signature")
    call_sid  = form_data.get('CallSid', '')
    wss_base  = PUBLIC_URL.replace("https://", "wss://")
    ws_url    = f"{wss_base}/media-stream"
    response  = VoiceResponse()
    connect   = Connect()
    stream    = connect.stream(url=ws_url, track="inbound_track")
    if call_sid:
        stream.parameter(name="call_sid", value=call_sid)
    response.append(connect)
    return HTMLResponse(content=str(response), media_type="application/xml")

# ---------------------------------------------------------------------------
# /media-stream  — Core WebSocket handler (one instance per active call)
# ---------------------------------------------------------------------------
@app.websocket("/media-stream")
async def handle_media_stream(websocket: WebSocket):
    await websocket.accept()

    # Twilio strips URL query params on WebSocket connect, so the call context is
    # resolved from the "start" event's customParameters (see receive_from_twilio).
    # This best-effort query-param lookup stays as a harmless fallback.
    call_sid_param = websocket.query_params.get('call_sid', '')
    call_job: Optional[CustomerCallJob] = pending_call_data.get(call_sid_param)
    system_message: Optional[str] = None
    call_tag = "unknown"

    try:
        async with websockets.connect(
            f'wss://api.openai.com/v1/realtime?model={REALTIME_MODEL}',
            extra_headers={
                "Authorization": f"Bearer {OPENAI_API_KEY}",
                # GA Realtime API — the beta "OpenAI-Beta: realtime=v1" header is removed
            }
        ) as openai_ws:
            logger.info(f"OpenAI Realtime connected: {REALTIME_MODEL}")
            # NOTE: session config + greeting are sent from _start_openai_session(),
            # called on the Twilio "start" event once call context is resolved.

            # ------ Per-call state ------
            stream_sid          = None
            call_sid            = call_sid_param or None
            session_started     = False
            transcript_logger   = None
            latest_media_ts     = 0
            last_assistant_item = None
            mark_queue          = []
            response_start_ts   = None
            asst_speech_buf     = ""
            greeting_logged     = False
            auto_disconnected   = False
            last_assistant_msg  = ""
            last_user_msg       = ""
            stream_started_at   = None          # datetime the call audio actually started

            auto_disconnect  = ConversationEndDetector(timeout_seconds=AUTO_DISCONNECT_TIMEOUT)
            disconnect_q     = stdlib_queue.Queue(maxsize=5)
            user_text_queue: asyncio.Queue = asyncio.Queue()
            loop = asyncio.get_running_loop()

            # ------ Terminate Twilio call ------
            async def terminate_call(reason: str = "auto-disconnect"):
                if not twilio_client:
                    return
                sid = call_sid
                if sid and sid.startswith('CA'):
                    try:
                        twilio_client.calls(sid).update(status="completed")
                        logger.info(f"[TERMINATE] {sid} — {reason}")
                        return
                    except Exception as e:
                        logger.error(f"[TERMINATE ERROR] {sid}: {e}")
                try:
                    for c in twilio_client.calls.list(status='in-progress', limit=5):
                        try:
                            c.update(status="completed")
                            logger.info(f"[TERMINATE FALLBACK] {c.sid}")
                            return
                        except Exception:
                            pass
                except Exception as fe:
                    logger.error(f"[TERMINATE FALLBACK ERROR] {fe}")

            # ------ AssemblyAI user-speech callback ------
            def on_user_speech_detected(user_text: str):
                nonlocal last_user_msg
                auto_disconnect.update_activity()   # resets the silence timer
                last_user_msg = user_text
                # If the AI asked permission to end the call:
                if auto_disconnect.disconnect_requested:
                    if auto_disconnect.check_user_affirmative(user_text):
                        # "haan / हाँ / yes" → end now
                        try:
                            disconnect_q.put_nowait(("user_confirmed", user_text))
                        except stdlib_queue.Full:
                            pass
                    else:
                        # The customer said something ELSE (a question / new request) →
                        # they are still engaged → DISARM so we don't hang up on them.
                        auto_disconnect.disconnect_requested = False

            # ------ Init AssemblyAI (optional) ------
            assemblyai_transcriber = None
            if ASSEMBLYAI_AVAILABLE and ASSEMBLYAI_API_KEY:
                try:
                    assemblyai_transcriber = TwilioUserTranscriber(
                        ASSEMBLYAI_API_KEY,
                        auto_disconnect_callback=on_user_speech_detected,
                        min_confidence=AAI_MIN_CONFIDENCE,
                        min_words=AAI_MIN_WORDS,
                    )
                    logger.info(
                        f"AssemblyAI transcriber initialized "
                        f"(min_confidence={AAI_MIN_CONFIDENCE}, min_words={AAI_MIN_WORDS})")
                except Exception as e:
                    logger.error(f"AssemblyAI init failed: {e}")

            # ------ Configure OpenAI session once call context is resolved ------
            async def _start_openai_session():
                nonlocal system_message, call_tag, session_started
                if session_started:
                    return
                session_started = True
                tools = None
                if call_job and call_job.caller_id:
                    # DB-free bind/dial call → process-order flow (no discounts, no booking).
                    # The AI confirms interest, then process_order emails the order link.
                    system_message = build_process_order_prompt(call_job)
                    call_tag = "process_order"
                    tools = [PROCESS_ORDER_TOOL]
                    logger.info(f"[WS] Process-order flow for caller_id={call_job.caller_id} "
                                f"store={call_job.store_id} name={call_job.name}")
                elif call_job:
                    # Decide order-flow eligibility BEFORE building the prompt, so
                    # build_system_prompt can tell the model whether it actually has a
                    # booking tool (see ORDER_FLOW_DISABLED_NOTE in prompts.py).
                    order_flow_enabled = bool(
                        call_job.tag in ORDER_FLOW_TAGS
                        and call_job.abandoned_id is not None and pg.is_available()
                    )
                    system_message = build_system_prompt(call_job, order_flow_enabled=order_flow_enabled)
                    call_tag = call_job.tag
                    logger.info(f"[WS] Dynamic prompt for '{call_job.name}' tag={call_job.tag}")
                    # Enable the in-call order-confirmation flow for eligible calls
                    if order_flow_enabled:
                        rec = pg.get_abandoned_by_caller_id(call_job.abandoned_id)
                        system_message += build_order_flow_block(rec, DEFAULT_PAYMENT_MODE)
                        tools = [CONFIRM_ORDER_TOOL]
                        logger.info(f"[WS] Order-confirmation flow enabled for caller_id={call_job.abandoned_id}")
                else:
                    system_message = PROMPT_TEMPLATES["default"].format(
                        customer_name="the customer", company_name="Wellness Forever",
                        product_context="", extra_context="", custom_prompt="", product_names=""
                    )
                    call_tag = "unknown"
                    logger.info("[WS] No call context resolved — using default prompt")
                await _send_session_update(openai_ws, system_message, tools=tools)
                await asyncio.sleep(0.5)
                await openai_ws.send(json.dumps({"type": "response.create"}))

            # ------ confirm_order tool handler ------
            async def _handle_confirm_order(call_id: str, args_raw):
                try:
                    args = json.loads(args_raw) if isinstance(args_raw, str) else (args_raw or {})
                except Exception:
                    args = {}

                address = (args.get("delivery_address") or "").strip()
                pincode = (args.get("pincode") or "").strip()
                if not pincode:
                    m = re.search(r"\b(\d{6})\b", address)
                    pincode = m.group(1) if m else ""

                # Server-side guard chain (pure, unit-tested in tests/). NEVER trusts
                # the model's final_confirmed flag — checks the customer's real reply.
                rejection = order_client.check_order_ready(
                    args, last_user_msg, auto_disconnect.check_user_affirmative)
                if rejection is not None:
                    result = rejection
                elif not (call_job and call_job.abandoned_id is not None and pg.is_available()):
                    result = {"ok": False, "status": "failed", "message": "Order storage unavailable."}
                else:
                    # All checks passed → book the order
                    rec = pg.get_abandoned_by_caller_id(call_job.abandoned_id)
                    products  = (rec.get("line_items") if rec else None) or []
                    full_addr = f"{address}, PIN {pincode}" if pincode not in address else address
                    result = await order_client.place_order(
                        feed_id=(rec.get("feed_id") if rec else None),   # real feed_id keeps orders scoping intact
                        customer_name=call_job.name,
                        phone=call_job.phone,
                        products=products,
                        total_price=(rec.get("total_price") if rec else None),
                        currency=((rec.get("currency") if rec else None) or "INR"),
                        delivery_address=full_addr,
                        payment_mode=args.get("payment_mode") or DEFAULT_PAYMENT_MODE,
                        address_changed=bool(args.get("address_changed")),
                        source="call",
                    )
                    logger.info(f"[TOOL confirm_order] caller_id={call_job.abandoned_id} → "
                                f"{result.get('status')} ref={result.get('order_ref')}")
                    if transcript_logger:
                        transcript_logger.log_system_event(
                            f"confirm_order → {result.get('order_ref')} ({result.get('status')})")
                if not result.get("ok"):
                    logger.info(f"[TOOL confirm_order] rejected: {result.get('need') or result.get('message')}")
                # Return the tool result to the model, then let it speak the confirmation
                try:
                    await openai_ws.send(json.dumps({
                        "type": "conversation.item.create",
                        "item": {"type": "function_call_output",
                                 "call_id": call_id, "output": json.dumps(result)}
                    }))
                    await openai_ws.send(json.dumps({"type": "response.create"}))
                except Exception as e:
                    logger.error(f"[TOOL confirm_order] send output error: {e}")

            # ------ process_order tool handler (DB-free bind/dial flow) ------
            async def _handle_process_order(call_id: str, args_raw):
                store_id  = call_job.store_id if call_job else None
                caller_id = call_job.caller_id if call_job else None
                cart_id   = getattr(call_job, "cart_id", None)
                if cart_id is None and caller_id:
                    cart_id = _caller_to_cart_id(caller_id)

                # 1) Record calling_status/call_summary against the cart (tracking only).
                api = await store_client.update_cart(
                    store_id, cart_id, caller_id=caller_id,
                    calling_status="completed", call_summary="Customer interested")

                # 2) Trigger the actual email — the store backend sends the checkout link.
                checkout = await store_client.send_checkout(store_id, caller_id)

                if call_job and call_job.caller_id:
                    call_results.record(call_job.store_id, call_job.caller_id,
                                        order_processed=bool(checkout.get("ok")),
                                        calling_status="completed")
                if transcript_logger:
                    transcript_logger.log_system_event(
                        f"process_order → update-cart ok={api.get('ok')} "
                        f"send-checkout ok={checkout.get('ok')} store={store_id} caller={caller_id}")
                logger.info(f"[TOOL process_order] store={store_id} cart={cart_id} "
                            f"update_cart_ok={api.get('ok')} send_checkout_ok={checkout.get('ok')}")

                # Tell the model what to say next — success is gated on the email actually
                # being triggered (send_checkout), not just the tracking update.
                result = {
                    "ok": bool(checkout.get("ok")),
                    "message": ("Order-process link has been sent to the customer's registered email. "
                                "Tell the customer their registered email has the link and to open it "
                                "to complete their order, then thank them.")
                               if checkout.get("ok") else
                               ("Could not send the order-process link right now. Apologize briefly and "
                                "say the team will follow up. Do NOT promise the email."),
                }
                try:
                    await openai_ws.send(json.dumps({
                        "type": "conversation.item.create",
                        "item": {"type": "function_call_output",
                                 "call_id": call_id, "output": json.dumps(result)}
                    }))
                    await openai_ws.send(json.dumps({"type": "response.create"}))
                except Exception as e:
                    logger.error(f"[TOOL process_order] send output error: {e}")

            # ------ Process user text: ChromaDB lookup + response.create ------
            async def _process_user_text():
                while True:
                    user_text = await user_text_queue.get()
                    if not openai_ws.open:
                        continue
                    try:
                        # ChromaDB lookup: product knowledge + per-call customer context
                        _job_id = call_job.job_id if call_job else None
                        contexts = query_chroma(user_text, top_k=TOP_K, job_id=_job_id)
                        extra    = "\n".join(contexts) if contexts else ""
                        prompt   = (
                            f"User said: {user_text}\n\nAdditional product info:\n{extra}"
                            if extra else f"User said: {user_text}"
                        )
                        await openai_ws.send(json.dumps({
                            "type": "conversation.item.create",
                            "item": {
                                "type": "message", "role": "user",
                                "content": [{"type": "input_text", "text": prompt}]
                            }
                        }))
                        await openai_ws.send(json.dumps({"type": "response.create"}))
                    except Exception as e:
                        logger.error(f"User text queue error: {e}")

            # ------ receive_from_twilio ------
            async def receive_from_twilio():
                nonlocal stream_sid, call_sid, latest_media_ts, transcript_logger, auto_disconnected, call_job, stream_started_at
                try:
                    async for message in websocket.iter_text():
                        try:
                            dtype, dreason = disconnect_q.get_nowait()
                            logger.info(f"[DISCONNECT] {dtype}: {dreason}")
                            auto_disconnected = True
                            await terminate_call(dreason)
                            # Close OpenAI so send_to_twilio returns → finally runs.
                            try:
                                if openai_ws.open:
                                    await openai_ws.close()
                            except Exception:
                                pass
                            break
                        except stdlib_queue.Empty:
                            pass
                        if auto_disconnected:
                            break

                        data  = json.loads(message)
                        etype = data.get("event")

                        if etype == "media" and openai_ws.open:
                            latest_media_ts = int(data['media']['timestamp'])
                            await openai_ws.send(json.dumps({
                                "type": "input_audio_buffer.append",
                                "audio": data['media']['payload']
                            }))
                            if assemblyai_transcriber:
                                try:
                                    assemblyai_transcriber.stream_audio(
                                        base64.b64decode(data['media']['payload'])
                                    )
                                except Exception:
                                    pass

                        elif etype == "start":
                            stream_sid = data['start']['streamSid']
                            call_sid   = data['start'].get('callSid') or call_sid
                            stream_started_at = datetime.now()   # for the max-duration cap
                            # Resolve call context from Twilio customParameters
                            # (URL query params are stripped by Twilio on WS connect).
                            if not call_job:
                                params       = data['start'].get('customParameters', {}) or {}
                                resolved_sid = params.get('call_sid') or call_sid
                                # Loud diagnostics — shows exactly why resolution succeeds/fails
                                logger.info(
                                    f"[WS RESOLVE] customParameters={params} | "
                                    f"start.callSid={data['start'].get('callSid')} | "
                                    f"resolved_sid={resolved_sid} | "
                                    f"pending_keys={list(pending_call_data.keys())}"
                                )
                                if resolved_sid and resolved_sid in pending_call_data:
                                    call_job = pending_call_data[resolved_sid]
                                    logger.info(f"[WS] Resolved call context via start event: sid={resolved_sid}")
                                elif len(pending_call_data) == 1:
                                    # Safe fallback: exactly one call in flight → it must be this one.
                                    only_sid, only_job = next(iter(pending_call_data.items()))
                                    call_job = only_job
                                    logger.warning(
                                        f"[WS] customParameters missing/mismatched — "
                                        f"using single pending call as fallback: sid={only_sid}"
                                    )
                                else:
                                    logger.warning(
                                        "[WS] Could not resolve call context "
                                        "(no customParameters match and multiple/zero pending calls)"
                                    )
                            # Configure the OpenAI session now that context is known,
                            # then send the greeting with the correct type-based prompt.
                            await _start_openai_session()
                            logger.info(f"[STREAM START] stream={stream_sid} call={call_sid}")
                            tag = call_job.tag if call_job else call_tag
                            transcript_logger = TranscriptLogger(stream_sid, tag=tag)
                            active_transcripts[stream_sid] = transcript_logger
                            transcript_logger.log_system_event(
                                f"Call started | customer={call_job.name if call_job else 'unknown'}"
                                f" | tag={tag} | call_sid={call_sid}"
                            )
                            if call_job and call_job.job_id:
                                db.set_in_progress(call_job.job_id)
                            # Mark abandoned customer as live-calling (drives the "Watch" button)
                            if call_job and call_job.abandoned_id is not None and pg.is_available():
                                try:
                                    pg.set_call_status(call_job.abandoned_id, "calling", call_sid)
                                except Exception:
                                    pass
                            if assemblyai_transcriber:
                                def _on_speech(text: str):
                                    if transcript_logger:
                                        transcript_logger.log_user_message(
                                            text,
                                            replace_placeholder=transcript_logger.has_recent_placeholder()
                                        )
                                    loop.call_soon_threadsafe(user_text_queue.put_nowait, text)
                                assemblyai_transcriber.transcript_logger = transcript_logger
                                assemblyai_transcriber.set_user_speech_callback(_on_speech)
                                assemblyai_transcriber.start_transcription()

                        elif etype == "mark":
                            if mark_queue:
                                mark_queue.pop(0)

                        elif etype == "stop":
                            if assemblyai_transcriber:
                                try:
                                    assemblyai_transcriber.stop_transcription()
                                except Exception:
                                    pass
                            if transcript_logger:
                                transcript_logger.log_system_event("Call ended")
                                transcript_logger.finalize_transcript()
                                active_transcripts.pop(stream_sid, None)
                            logger.info("Twilio stream stopped")
                            # Close the OpenAI socket + exit so send_to_twilio returns
                            # promptly and the cleanup/finally (mark_checked) runs.
                            try:
                                if openai_ws.open:
                                    await openai_ws.close()
                            except Exception:
                                pass
                            break

                except WebSocketDisconnect:
                    logger.info("Twilio WebSocket disconnected")
                    if assemblyai_transcriber:
                        try: assemblyai_transcriber.stop_transcription()
                        except Exception: pass
                    if transcript_logger:
                        transcript_logger.log_system_event("Disconnected")
                        transcript_logger.finalize_transcript()
                    if openai_ws.open:
                        await openai_ws.close()
                except RuntimeError as e:
                    if "WebSocket is not connected" not in str(e):
                        logger.error(f"RuntimeError recv_twilio: {e}")
                except Exception as e:
                    logger.exception(f"Error recv_twilio: {e}")

            # ------ send_to_twilio ------
            async def send_to_twilio():
                nonlocal last_assistant_item, response_start_ts
                nonlocal asst_speech_buf, greeting_logged
                nonlocal last_assistant_msg, last_user_msg, auto_disconnected

                try:
                    async for msg in openai_ws:
                        try:
                            dtype, dreason = disconnect_q.get_nowait()
                            auto_disconnected = True
                            await terminate_call(dreason)
                            try:
                                if openai_ws.open:
                                    await openai_ws.close()
                            except Exception:
                                pass
                            break
                        except stdlib_queue.Empty:
                            pass
                        if auto_disconnected:
                            break

                        ev    = json.loads(msg)
                        rtype = ev.get("type")

                        if rtype not in ["response.audio.delta", "response.output_audio.delta",
                                         "input_audio_buffer.speech_stopped"]:
                            logger.debug(f"OpenAI: {rtype}")

                        # Log initial greeting on first audio event
                        if not greeting_logged and rtype in [
                            "response.audio.delta", "response.output_audio.delta",
                            "response.audio_transcript.delta", "response.output_audio_transcript.delta"
                        ]:
                            if transcript_logger and call_job:
                                transcript_logger.log_assistant_message(
                                    f"Hello {call_job.name}! I am calling from Wellness Forever."
                                )
                                greeting_logged = True

                        # User transcript — OpenAI fallback (when AssemblyAI is off)
                        if rtype == "conversation.item.input_audio_transcription.completed":
                            user_text = ev.get("transcript", "").strip()
                            if user_text and transcript_logger and not assemblyai_transcriber:
                                transcript_logger.log_user_message(user_text)
                                auto_disconnect.update_activity()   # resets silence timer
                                last_user_msg = user_text
                                # If the AI asked to disconnect:
                                if auto_disconnect.disconnect_requested:
                                    if auto_disconnect.check_user_affirmative(user_text):
                                        auto_disconnected = True
                                        transcript_logger.log_system_event("User confirmed disconnect")
                                        await terminate_call(f"user confirmed: {user_text}")
                                        try:
                                            if openai_ws.open:
                                                await openai_ws.close()
                                        except Exception:
                                            pass
                                        break
                                    else:
                                        # Customer asked/said something else → still engaged → disarm
                                        auto_disconnect.disconnect_requested = False
                                # Queue for ChromaDB lookup + response.create
                                await user_text_queue.put(user_text)

                        # speech_stopped: only trigger response if no AssemblyAI
                        # (with AssemblyAI, the callback puts text in user_text_queue)
                        elif rtype == "input_audio_buffer.speech_stopped":
                            if not assemblyai_transcriber:
                                await openai_ws.send(json.dumps({"type": "response.create"}))

                        # Accumulate assistant transcript
                        elif rtype in ("response.audio_transcript.delta",
                                       "response.output_audio_transcript.delta"):
                            asst_speech_buf += ev.get("delta", "")

                        elif rtype in ("response.audio_transcript.done",
                                       "response.output_audio_transcript.done"):
                            full = ev.get("transcript", "").strip()
                            if full and transcript_logger:
                                transcript_logger.log_assistant_message(full)
                                auto_disconnect.update_activity()
                                last_assistant_msg = full
                                # Did the AI just ask permission to end the call?
                                if (AUTO_DISCONNECT_ENABLED
                                        and not auto_disconnect.disconnect_requested
                                        and auto_disconnect.check_disconnect_request(full)):
                                    auto_disconnect.mark_disconnect_requested()
                                    transcript_logger.log_system_event(
                                        f"Disconnect permission asked — awaiting user 'yes' "
                                        f"or {AUTO_DISCONNECT_TIMEOUT}s silence"
                                    )
                            asst_speech_buf = ""

                        # ── confirm_order tool call from the model ──
                        elif rtype == "response.function_call_arguments.done":
                            if ev.get("name") == "confirm_order":
                                await _handle_confirm_order(ev.get("call_id"), ev.get("arguments", "{}"))
                            elif ev.get("name") == "process_order":
                                await _handle_process_order(ev.get("call_id"), ev.get("arguments", "{}"))

                        # Stream audio to Twilio (skip once the call is ending / socket closed)
                        if (rtype in ("response.audio.delta", "response.output_audio.delta")
                                and "delta" in ev and not auto_disconnected):
                            try:
                                await websocket.send_json({
                                    "event": "media",
                                    "streamSid": stream_sid,
                                    "media": {"payload": ev["delta"]}
                                })
                                if response_start_ts is None:
                                    response_start_ts = latest_media_ts
                                if ev.get("item_id"):
                                    last_assistant_item = ev["item_id"]
                                await _send_mark(websocket, stream_sid)
                            except (WebSocketDisconnect, RuntimeError):
                                # Twilio socket already closed at call teardown — safe to ignore
                                break

                        # Barge-in / interruption
                        if rtype == "input_audio_buffer.speech_started" and last_assistant_item:
                            await _handle_interruption()

                except Exception as e:
                    logger.exception(f"Error send_to_twilio: {e}")

            async def _handle_interruption():
                nonlocal response_start_ts, last_assistant_item
                if mark_queue and response_start_ts is not None:
                    elapsed = latest_media_ts - response_start_ts
                    if last_assistant_item:
                        await openai_ws.send(json.dumps({
                            "type": "conversation.item.truncate",
                            "item_id": last_assistant_item,
                            "content_index": 0,
                            "audio_end_ms": elapsed
                        }))
                    await websocket.send_json({"event": "clear", "streamSid": stream_sid})
                    mark_queue.clear()
                    last_assistant_item = None
                    response_start_ts   = None

            async def _send_mark(conn, sid):
                if sid:
                    await conn.send_json({
                        "event": "mark", "streamSid": sid,
                        "mark": {"name": "responsePart"}
                    })
                    mark_queue.append("responsePart")

            # ------ Silence watchdog + hard max-duration cap ------
            async def _silence_watchdog():
                while True:
                    await asyncio.sleep(1)
                    if auto_disconnected:
                        break
                    # Hard safety cap — force-end a call that runs too long (protects
                    # against auto-disconnect silently failing → runaway token cost).
                    if (MAX_CALL_DURATION > 0 and stream_started_at is not None
                            and (datetime.now() - stream_started_at).total_seconds() >= MAX_CALL_DURATION):
                        logger.warning(f"[MAX-DURATION] call exceeded {MAX_CALL_DURATION}s — force ending")
                        if transcript_logger:
                            transcript_logger.log_system_event(
                                f"Force-ended — reached {MAX_CALL_DURATION}s max duration")
                        try:
                            disconnect_q.put_nowait(
                                ("max_duration", f"reached {MAX_CALL_DURATION}s max call duration"))
                        except stdlib_queue.Full:
                            pass
                        break
                    if AUTO_DISCONNECT_ENABLED and auto_disconnect.silence_exceeded():
                        logger.info(
                            f"[AUTO-DISCONNECT] {AUTO_DISCONNECT_TIMEOUT}s silence "
                            f"after disconnect request")
                        if transcript_logger:
                            transcript_logger.log_system_event(
                                f"Auto-disconnected — {AUTO_DISCONNECT_TIMEOUT}s silence "
                                f"after disconnect request")
                        try:
                            disconnect_q.put_nowait(
                                ("silence_timeout",
                                 f"{AUTO_DISCONNECT_TIMEOUT}s silence after disconnect request"))
                        except stdlib_queue.Full:
                            pass
                        break

            # Run coroutines concurrently. Only receive/send actually finish when
            # the call ends; _process_user_text and _silence_watchdog are infinite
            # loops, so we cancel them once the call is over — otherwise gather()
            # would hang forever and the cleanup/finally (mark_checked, semaphore
            # release) would never run.
            user_text_task = asyncio.create_task(_process_user_text())
            watchdog_task  = asyncio.create_task(_silence_watchdog())
            try:
                await asyncio.gather(receive_from_twilio(), send_to_twilio())
            finally:
                for _t in (user_text_task, watchdog_task):
                    _t.cancel()
                for _t in (user_text_task, watchdog_task):
                    try:
                        await _t
                    except (asyncio.CancelledError, Exception):
                        pass

            # Cleanup
            if transcript_logger and not auto_disconnected:
                transcript_logger.log_system_event("Call ended normally")
                transcript_logger.finalize_transcript()
            if assemblyai_transcriber:
                try: assemblyai_transcriber.stop_transcription()
                except Exception: pass

    except Exception as e:
        logger.exception(f"Media stream error: {e}")
        await websocket.close()
    finally:
        # Update DB — mark call completed/failed
        if call_job and call_job.job_id:
            try:
                duration = None
                tf_name  = None
                if transcript_logger:
                    duration = int((datetime.now() - transcript_logger.call_started).total_seconds())
                    tf_name  = transcript_logger.transcript_file.name
                db.set_completed(call_job.job_id, duration, tf_name)
            except Exception as db_err:
                logger.error(f"DB finalize error: {db_err}")
        # Clean up per-call ChromaDB context
        if call_job and call_job.job_id:
            delete_call_context(call_job.job_id)

        # Resolve which call_sid this connection used (query params are stripped
        # by Twilio, so call_sid_param is usually empty → use resolved call_sid).
        release_sid = call_sid or call_sid_param

        # Auto-check the abandoned customer — AI called + talked to them.
        # abandoned_id can come from the resolved call_job OR (fallback) from the
        # call_sid→abandoned_id map recorded at dispatch time. feed_id can be 0.
        abandoned_id = None
        if call_job and call_job.abandoned_id is not None:
            abandoned_id = call_job.abandoned_id
        elif release_sid and release_sid in call_sid_to_abandoned:
            abandoned_id = call_sid_to_abandoned[release_sid]
        logger.info(f"[PG CHECK] call_job={'yes' if call_job else 'None'} "
                    f"resolved_sid={release_sid} abandoned_id={abandoned_id} "
                    f"pg_available={pg.is_available()}")
        if abandoned_id is not None and pg.is_available():
            try:
                tf = transcript_logger.transcript_file.name if transcript_logger else None
                pg.mark_checked(abandoned_id, tf)
                logger.info(f"[PG] Marked abandoned_id={abandoned_id} as checked")
            except Exception as pg_err:
                logger.error(f"[PG] mark_checked error: {pg_err}")

        # DB-free (bind/dial) calls → capture transcript in the in-memory results store,
        # so the summary can be fetched via GET /api/call/{caller_id}/details.
        if call_job and getattr(call_job, "caller_id", None):
            try:
                tfile = transcript_logger.transcript_file if transcript_logger else None
                text  = tfile.read_text(encoding="utf-8") if (tfile and tfile.exists()) else ""
                call_results.record(
                    call_job.store_id, call_job.caller_id,
                    status="called", call_sid=release_sid,
                    cart_id=getattr(call_job, "cart_id", None),
                    transcript_file=(tfile.name if tfile else None),
                    transcript_text=text, name=call_job.name, phone=call_job.phone,
                )
                logger.info(f"[CALL-RESULT] captured store={call_job.store_id} "
                            f"caller_id={call_job.caller_id} chars={len(text)}")
            except Exception as cr_err:
                logger.error(f"[CALL-RESULT] capture error: {cr_err}")

        if release_sid:
            call_sid_to_abandoned.pop(release_sid, None)

        # Release concurrency slot for managed (API-dispatched) calls.
        if release_sid and release_sid in pending_call_data:
            del pending_call_data[release_sid]
            if _call_semaphore:
                _call_semaphore.release()
                logger.info(f"[SEMAPHORE] Released slot for {release_sid}")


async def _send_session_update(openai_ws, system_message: str, tools: Optional[list] = None):
    """
    Push session config + per-call system prompt to OpenAI Realtime API.
    Uses the GA (generally-available) Realtime API shape:
      - session.type = "realtime"
      - audio config nested under session.audio.input / session.audio.output
      - g711 u-law (Twilio phone audio) → format type "audio/pcmu"
      - output_modalities replaces the old top-level "modalities"

    Background-voice rejection (env-tunable):
      - noise_reduction (near_field/far_field) filters ambient audio before VAD
      - server_vad threshold + silence_duration make it ignore soft/background speech
    """
    # Turn detection: server_vad (tunable) or semantic_vad (smarter)
    if VAD_TYPE == "semantic_vad":
        turn_detection = {"type": "semantic_vad", "create_response": False}
    else:
        turn_detection = {
            "type": "server_vad",
            "threshold": VAD_THRESHOLD,               # higher → ignores soft/background speech
            "prefix_padding_ms": VAD_PREFIX_PADDING_MS,
            "silence_duration_ms": VAD_SILENCE_MS,    # waits for a clear pause
            "create_response": False,                 # we trigger response.create manually
        }

    audio_input = {
        "format": {"type": "audio/pcmu"},             # g711 u-law from Twilio
        "turn_detection": turn_detection,
        "transcription": {"model": "whisper-1"},
    }
    # Noise reduction (near_field = phone held close; far_field = speakerphone).
    # Toggle off via NOISE_REDUCTION=off if an account rejects the field.
    if NOISE_REDUCTION in ("near_field", "far_field"):
        audio_input["noise_reduction"] = {"type": NOISE_REDUCTION}

    session = {
        "type": "realtime",
        "instructions": system_message,
        "output_modalities": ["audio"],
        "audio": {
            "input": audio_input,
            "output": {
                "format": {"type": "audio/pcmu"},   # g711 u-law back to Twilio
                "voice": VOICE
            }
        }
    }
    # Attach the confirm_order tool for calls that can book an order
    if tools:
        session["tools"] = tools
        session["tool_choice"] = "auto"

    await openai_ws.send(json.dumps({"type": "session.update", "session": session}))
    logger.info(f"[SESSION] vad={VAD_TYPE} threshold={VAD_THRESHOLD} "
                f"silence_ms={VAD_SILENCE_MS} noise_reduction={NOISE_REDUCTION} "
                f"tools={'yes' if tools else 'no'}")

# =============================================================================
# CALL RECORDS ENDPOINTS  (database)
# =============================================================================

@app.get("/api/calls")
async def list_calls(
    status: Optional[str] = Query(None, description="Filter: queued|dispatching|in_progress|completed|failed"),
    tag:    Optional[str] = Query(None, description="Filter by tag: abandoned_cart|reorder|win_back|custom"),
    limit:  int           = Query(200, le=1000),
):
    """List all call records from the database."""
    return db.get_all(limit=limit, status_filter=status, tag_filter=tag)


@app.get("/api/calls/stats")
async def call_stats():
    """Aggregate statistics: total calls, breakdown by status and tag."""
    return db.get_stats()


@app.get("/api/calls/{identifier}")
async def get_call(identifier: str):
    """
    Lookup a call record by Twilio call_sid (CA...) or by job_id (UUID).
    """
    record = (
        db.get_by_call_sid(identifier)
        if identifier.startswith("CA")
        else db.get_by_job_id(identifier)
    )
    if not record:
        raise HTTPException(404, "Call record not found")
    return record


# =============================================================================
# TRANSCRIPT ENDPOINTS
# =============================================================================
@app.get("/transcripts")
async def list_transcripts():
    files = sorted(
        TRANSCRIPTS_DIR.glob("*.txt"),
        key=lambda f: f.stat().st_mtime,
        reverse=True
    )
    return {"total": len(files), "files": [f.name for f in files]}

@app.get("/transcripts/{sid}")
async def get_transcript(sid: str):
    f = TRANSCRIPTS_DIR / f"{sid}_CALL.txt"
    if not f.exists():
        raise HTTPException(404, "Transcript not found")
    return {"call_sid": sid, "content": f.read_text(encoding='utf-8')}

# =============================================================================
# UI + DEBUG ENDPOINTS
# =============================================================================
# =============================================================================
# STORE LOGIN / LOGOUT  (Phase 2)
# =============================================================================
from pydantic import BaseModel as _BaseModel


class _LoginBody(_BaseModel):
    username: str
    password: str


def _login_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@app.get("/login", response_class=HTMLResponse)
async def login_page():
    """Admin login page (username + password). Exempt from auth."""
    p = Path(__file__).parent / "login.html"
    if p.exists():
        return HTMLResponse(content=p.read_text(encoding="utf-8"))
    raise HTTPException(404, "login.html not found")


@app.post("/api/login")
async def api_login(body: _LoginBody, request: Request):
    """Verify the admin credentials (ADMIN_USER / ADMIN_PASSWORD), open an admin
    session, and set the `session` cookie. The admin then picks a store in the UI."""
    if not _login_limiter.allow(f"login:{_login_ip(request)}"):
        raise HTTPException(429, "Too many login attempts. Wait a minute and try again.")

    username = str(body.username).strip()
    ok = bool(ADMIN_PASSWORD) and \
        _secrets.compare_digest(username, ADMIN_USER) and \
        _secrets.compare_digest(body.password, ADMIN_PASSWORD)
    if not ok:
        raise HTTPException(401, "Invalid username or password")

    token = auth.create_session(store_id=None)          # admin session — sees all stores
    resp = JSONResponse({"ok": True, "username": username})
    resp.set_cookie("session", token, httponly=True, samesite="lax",
                    max_age=auth.SESSION_TTL, path="/")
    return resp


@app.get("/logout")
async def logout(request: Request):
    """Destroy the session and return to the login page."""
    auth.destroy_session(request.cookies.get("session"))
    resp = RedirectResponse(url="/login", status_code=302)
    resp.delete_cookie("session", path="/")
    return resp


@app.get("/api/whoami")
async def whoami(request: Request):
    """Who is logged in — used by the UI header."""
    s = auth.get_session(request.cookies.get("session"))
    if s and s.get("store_id") and pg.is_available():
        st = pg.get_store(s["store_id"]) or {}
        return {"store_id": s["store_id"], "store_name": st.get("store_name"),
                "role": "store", "scoped": True}
    return {"store_id": None, "username": ADMIN_USER, "role": "admin", "scoped": False}


@app.get("/", response_class=HTMLResponse)
async def home():
    shopify_status  = "✅ Connected" if shopify_enabled() else "❌ Not configured"
    scheduler_status = "✅ Running" if sched_module.is_running() else "❌ Off"
    next_run         = sched_module.get_next_run() or "N/A"
    return f"""<!DOCTYPE html><html><body style="font-family:sans-serif;max-width:860px;margin:40px auto">
<h1>Wellness Forever — AI Calling Agent v3.0</h1>
<table style="border-collapse:collapse;width:100%;margin-bottom:20px">
  <tr><td style="padding:6px 12px;font-weight:bold">Shopify</td><td>{shopify_status}</td></tr>
  <tr><td style="padding:6px 12px;font-weight:bold">Scheduler</td><td>{scheduler_status} | next: {next_run}</td></tr>
</table>
<h3>Navigation</h3>
<ul>
  <li><a href="/call-ui">Call UI (manual trigger)</a></li>
  <li><a href="/transcripts">Call Transcripts</a></li>
  <li><a href="/shopify/customers">Shopify Customers (local DB)</a></li>
  <li><a href="/shopify/stats">Shopify Stats</a></li>
  <li><a href="/api/call-status">Queue &amp; Concurrency Status</a></li>
  <li><a href="/api/knowledge-stats">ChromaDB Knowledge Stats</a></li>
  <li><a href="/docs">API Docs (Swagger UI)</a></li>
</ul>
<h3>Architecture Flow</h3>
<ol>
  <li>POST <code>/shopify/sync</code> — pull customers from Shopify, classify by type</li>
  <li>POST <code>/shopify/trigger-pending</code> — trigger calls for all pending customers</li>
  <li>OR: POST <code>/api/trigger-calls</code> — manual call trigger with custom data</li>
  <li>Webhooks: POST <code>/shopify/webhook</code> — real-time abandoned cart triggers</li>
  <li>Scheduler auto-runs steps 1+2 every {os.getenv("SCHEDULER_INTERVAL_MINUTES", 30)} minutes if enabled</li>
</ol>
<h3>Quick Start — Manual Trigger</h3>
<pre style="background:#f4f4f4;padding:16px;border-radius:4px;overflow:auto">POST /api/trigger-calls
Content-Type: application/json

{{
  "customers": [
    {{
      "name": "Rahul Sharma",
      "phone": "+919876543210",
      "tag": "abandoned_cart",
      "product_details": [
        {{"product_name": "Vitamin D3", "price": 299.0, "quantity": 1}}
      ]
    }}
  ]
}}</pre>
<p>Tags: <code>abandoned_cart</code> | <code>reorder</code> | <code>win_back</code> | <code>custom</code></p>
</body></html>"""

@app.get("/call-ui", response_class=HTMLResponse)
async def call_ui():
    p = Path(__file__).parent / "call_page.html"
    if not p.exists():
        raise HTTPException(404, "call_page.html not found")
    return HTMLResponse(content=p.read_text(encoding='utf-8'))

@app.get("/debug/query-chroma")
async def debug_query_chroma(q: str):
    results = query_chroma(q, top_k=TOP_K)
    return {"q": q, "results": results, "total_docs": product_collection.count()}




# =============================================================================
# SHOPIFY ENDPOINTS
# =============================================================================

@app.post("/shopify/sync")
async def shopify_sync(limit: int = Query(50, le=250)):
    """
    Fetch customers from Shopify, classify each by type, and store in DB.
    Returns a summary of what was synced.
    """
    if not shopify_enabled():
        raise HTTPException(503, "Shopify not configured. Add SHOPIFY_STORE_URL and SHOPIFY_ACCESS_TOKEN to .env")
    try:
        client    = ShopifyClient()
        enriched  = await client.sync_customers(limit=limit)
    except Exception as e:
        raise HTTPException(500, f"Shopify sync error: {e}")

    counts: Dict[str, int] = {}
    for c in enriched:
        db.upsert_shopify_customer(
            shopify_id      = c["shopify_id"],
            name            = c["name"],
            phone           = c["phone"],
            email           = c["email"],
            customer_type   = c["type"],
            product_details = c["product_details"],
            raw_data        = c["raw_data"],
        )
        counts[c["type"]] = counts.get(c["type"], 0) + 1

    return {
        "status":   "synced",
        "total":    len(enriched),
        "by_type":  counts,
    }


@app.get("/shopify/customers")
async def shopify_customers(
    type_filter:   Optional[str] = Query(None, alias="type"),
    status_filter: Optional[str] = Query(None, alias="status"),
    limit:         int            = Query(200, le=1000),
):
    """List Shopify customers stored in the local DB."""
    return db.get_all_shopify_customers(
        limit=limit, type_filter=type_filter, status_filter=status_filter
    )


@app.get("/shopify/stats")
async def shopify_stats():
    """Counts of Shopify customers by type and status."""
    return db.get_shopify_stats()


@app.post("/shopify/trigger-pending")
async def shopify_trigger_pending(limit: int = Query(20, le=100)):
    """
    Trigger outbound calls for all pending Shopify customers who have a phone number.
    Marks them as 'queued' so they won't be triggered again.
    """
    if not twilio_client:
        raise HTTPException(503, "Twilio not configured")

    pending = db.get_pending_shopify_customers(limit=limit)
    if not pending:
        return {"status": "no_pending", "queued_count": 0}

    queued = []
    for cust in pending:
        job = CustomerCallJob(
            name            = cust["name"],
            phone           = cust["phone"],
            tag             = cust["type"],
            product_details = [ProductDetail(**p) for p in (cust["product_details"] or [])],
            extra_context   = f"Shopify ID: {cust['shopify_id']}",
            job_id          = str(uuid.uuid4()),
        )
        await _call_queue.put(job)
        db.create_record(
            job_id          = job.job_id,
            name            = job.name,
            phone           = job.phone,
            tag             = job.tag,
            product_details = [p.model_dump() for p in job.product_details],
            extra_context   = job.extra_context,
        )
        db.set_shopify_customer_status(cust["shopify_id"], "queued")
        queued.append({"job_id": job.job_id, "name": job.name, "tag": job.tag})
        logger.info(f"[SHOPIFY→CALL] {job.name} ({job.phone}) tag={job.tag}")

    return {
        "status":       "queued",
        "queued_count": len(queued),
        "customers":    queued,
    }


# =============================================================================
# ABANDONED CHECKOUT FEED  (external API → PostgreSQL → per-row calling)
# =============================================================================

@app.post("/api/stores/sync")
async def stores_sync():
    """Pull the store list from the stores API into the stores table."""
    if not pg.is_available():
        raise HTTPException(503, "PostgreSQL not available")
    return await store_client.sync_stores()


class _ManualStore(_BaseModel):
    store_id:   str
    store_name: Optional[str] = None
    shop:       Optional[str] = None
    store_url:  Optional[str] = None
    api_key:    Optional[str] = None
    email:      Optional[str] = None


@app.post("/api/stores/add")
async def stores_add(body: _ManualStore):
    """Insert/refresh a single store manually (no password — set that later with
    set_store_password.py or the reset flow). Master/admin only."""
    if not pg.is_available():
        raise HTTPException(503, "PostgreSQL not available")
    pg.upsert_store({
        "storeId":   body.store_id,
        "storeName": body.store_name,
        "shop":      body.shop,
        "storeUrl":  body.store_url,
        "apiKey":    body.api_key,
        "email":     body.email,
    })
    s = pg.get_store(body.store_id) or {}
    return {"status": "stored", "store_id": body.store_id,
            "store_name": s.get("store_name"), "has_password": bool(s.get("password_hash"))}


@app.get("/api/stores")
async def list_stores():
    """List stores (for the store selector / login)."""
    if not pg.is_available():
        raise HTTPException(503, "PostgreSQL not available")
    return {"stores": pg.get_all_stores()}


@app.post("/api/abandoned/fetch")
async def abandoned_fetch(store_id: Optional[str] = Query(None),
                          session_store: Optional[str] = Depends(current_store_id)):
    """
    Pull abandoned carts from the store-wise carts API into PostgreSQL.
    - logged-in store → always fetches just that store's carts.
    - master + store_id given  → fetch just that store's carts.
    - master, store_id omitted → sync all stores, then ingest every store's carts.
    All carts are stored (rows without a phone can't be called, but are shown).
    """
    if not pg.is_available():
        raise HTTPException(503, "PostgreSQL not available — check DB_* settings in .env")
    scope = session_store or store_id
    if scope:
        return await store_client.fetch_and_store_carts(scope)
    return await store_client.sync_all_carts()


@app.get("/api/abandoned/customers")
async def abandoned_customers(limit: int = Query(200, le=1000), only_pending: bool = False,
                              store_id: Optional[str] = Query(None),
                              session_store: Optional[str] = Depends(current_store_id)):
    """List abandoned-checkout customers stored in PostgreSQL (for the admin table).
    A logged-in store only ever sees its own rows; the query param is ignored for them."""
    if not pg.is_available():
        raise HTTPException(503, "PostgreSQL not available")
    scope = session_store or store_id            # store session wins over any query param
    rows = pg.get_abandoned_customers(limit=limit, only_pending=only_pending, store_id=scope)
    # Convert non-JSON-native types (Decimal, datetime) to strings
    for r in rows:
        for k, v in list(r.items()):
            if hasattr(v, "isoformat"):
                r[k] = v.isoformat()
            elif type(v).__name__ == "Decimal":
                r[k] = float(v)
    return {"total": len(rows), "customers": rows}


@app.get("/api/abandoned/stats")
async def abandoned_stats():
    if not pg.is_available():
        raise HTTPException(503, "PostgreSQL not available")
    return pg.get_stats()





@app.post("/api/abandoned/add")
async def abandoned_add(body: ManualAbandonedCustomer,
                        session_store: Optional[str] = Depends(current_store_id)):
    """Insert a manual/test abandoned customer. feed_id is a negative test id, caller_id
    is auto-assigned (globally unique), and the row can be scoped to a store."""
    if not pg.is_available():
        raise HTTPException(503, "PostgreSQL not available")
    store_id = session_store or body.store_id      # store session wins over the body value
    row = pg.insert_manual_abandoned(
        first_name=body.first_name, last_name=body.last_name,
        phone_raw=body.phone, product_title=body.product_title,
        price=body.price, quantity=body.quantity, store_id=store_id,
    )
    if not row:
        raise HTTPException(400, "Could not insert — phone number could not be normalized")
    return {
        "status": "inserted",
        "caller_id": row["caller_id"],
        "store_id": row.get("store_id"),
        "feed_id": row["feed_id"],
        "name": f"{row['first_name']} {row['last_name']}",
        "phone": row["phone"],
    }


@app.post("/api/abandoned/call/{caller_id}", dependencies=[Depends(_rate_limit_trigger)])
async def abandoned_call(caller_id: int, store_id: Optional[str] = Query(None),
                         session_store: Optional[str] = Depends(current_store_id)):
    """
    Trigger an outbound AI call for one abandoned-checkout customer.
    Keyed by the globally-unique caller_id (+ optional store_id scope) so same-feed_id
    rows from different stores never collide.
    On completion the row is auto-marked 'checked' (see /media-stream finally block).
    """
    if not twilio_client:
        raise HTTPException(503, "Twilio not configured")
    if not pg.is_available():
        raise HTTPException(503, "PostgreSQL not available")

    scope = session_store or store_id          # store session wins; else optional query scope
    rec = pg.get_abandoned_by_caller_id(caller_id, store_id=scope)
    if not rec:
        raise HTTPException(404, f"Abandoned customer caller_id={caller_id} not found")
    if not rec.get("phone"):
        raise HTTPException(400, "Customer has no valid phone number")

    # Per-phone cooldown — block re-dialing the same number too soon
    if not _phone_cooldown.try_reserve(rec["phone"]):
        left = int(_phone_cooldown.seconds_left(rec["phone"]))
        raise HTTPException(429, f"This number was just dialed — try again in {left}s.")

    line_items = rec.get("line_items") or []
    products   = [
        ProductDetail(
            product_name = li.get("title", "Product"),
            product_id   = str(li.get("product_id", "")),
            price        = float(li["price"]) if li.get("price") else None,
            quantity     = int(li.get("quantity", 1)),
        )
        for li in line_items
    ]
    name = f"{rec.get('first_name') or ''} {rec.get('last_name') or ''}".strip() or "Customer"

    job = CustomerCallJob(
        name            = name,
        phone           = rec["phone"],
        tag             = "abandoned_cart",
        product_details = products,
        extra_context   = f"Abandoned checkout store={rec.get('store_id')} feed_id={rec.get('feed_id')}",
        job_id          = str(uuid.uuid4()),
        abandoned_id    = caller_id,           # abandoned_id carries the globally-unique caller_id
    )
    await _call_queue.put(job)
    db.create_record(
        job_id          = job.job_id,
        name            = job.name,
        phone           = job.phone,
        tag             = job.tag,
        product_details = [p.model_dump() for p in job.product_details],
        extra_context   = job.extra_context,
        abandoned_id    = job.abandoned_id,
    )
    pg.set_call_status(caller_id, "queued")
    logger.info(f"[ABANDONED→CALL] caller_id={caller_id} store={rec.get('store_id')} "
                f"feed_id={rec.get('feed_id')} {name} ({rec['phone']})")
    return {"status": "queued", "caller_id": caller_id, "store_id": rec.get("store_id"),
            "feed_id": rec.get("feed_id"), "name": name, "phone": rec["phone"], "job_id": job.job_id}


def _caller_to_cart_id(caller_id):
    """Cart id for the update-cart API. Defaults to caller_id (numeric if possible)."""
    s = str(caller_id)
    return int(s) if s.lstrip("-").isdigit() else caller_id


# ---------------------------------------------------------------------------
# BIND + CALL  — two-step, NO database. The other party binds the call data
# (their DB is the source of truth); the call API then dials using it.
#   1) POST /api/call/bind      → store {store_id, caller_id, name, phone, ...}
#   2) POST /api/call/{caller_id}?store_id=…  → dial using the bound data
# ---------------------------------------------------------------------------
@app.post("/api/call/bind")
async def call_bind(body: CallBindData):
    """
    Bind (register) the call data for one (store_id, caller_id). Held in memory only
    (expires after CALL_BIND_TTL); nothing is written to any database.
    The other party calls this with the data from THEIR system before the call.
    """
    phone = pg.normalize_phone(body.phone)
    if not phone:
        raise HTTPException(400, "phone could not be normalized to a valid number")

    name = f"{body.first_name or ''} {body.last_name or ''}".strip() or "Customer"
    data = {
        "store_id":      str(body.store_id),
        "caller_id":     str(body.caller_id),
        "cart_id":       body.cart_id if body.cart_id is not None else _caller_to_cart_id(body.caller_id),
        "store_name":    (body.store_name or "").strip() or None,
        "name":          name,
        "first_name":    body.first_name or "",
        "last_name":     body.last_name or "",
        "email":         body.email,
        "phone":         phone,
        "product_title": body.product_title or "your order",
        "quantity":      int(body.quantity or 1),
        "total_price":   body.total_price,
        "currency":      body.currency or "INR",
    }
    call_bindings.bind(body.store_id, body.caller_id, data)
    logger.info(f"[CALL-BIND] bound store={body.store_id} caller_id={body.caller_id} "
                f"{name} ({phone})")
    return {"status": "bound", "store_id": data["store_id"], "caller_id": data["caller_id"],
            "name": name, "phone": phone, "expires_in_seconds": call_bindings.CALL_BIND_TTL}


@app.post("/api/call/bind-and-dial", dependencies=[Depends(_rate_limit_trigger)])
async def call_bind_and_dial(body: CallBindData):
    """
    ONE-SHOT: bind the data AND place the call in a single request. The other party
    only needs to hit this one endpoint with the full data in the body — no separate
    bind step, no ordering to worry about. Still DB-free (in-memory binding only).
    NOTE: declared BEFORE /api/call/{caller_id} so the literal path wins the route match.
    """
    if not twilio_client:
        raise HTTPException(503, "Twilio not configured")

    phone = pg.normalize_phone(body.phone)
    if not phone:
        raise HTTPException(400, "phone could not be normalized to a valid number")

    # Per-phone cooldown — block re-dialing the same number too soon
    if not _phone_cooldown.try_reserve(phone):
        left = int(_phone_cooldown.seconds_left(phone))
        raise HTTPException(429, f"This number was just dialed — try again in {left}s.")

    name = f"{body.first_name or ''} {body.last_name or ''}".strip() or "Customer"
    cart_id = body.cart_id if body.cart_id is not None else _caller_to_cart_id(body.caller_id)
    data = {
        "store_id":      str(body.store_id),
        "caller_id":     str(body.caller_id),
        "cart_id":       cart_id,
        "store_name":    (body.store_name or "").strip() or None,
        "name":          name,
        "first_name":    body.first_name or "",
        "last_name":     body.last_name or "",
        "email":         body.email,
        "phone":         phone,
        "product_title": body.product_title or "your order",
        "quantity":      int(body.quantity or 1),
        "total_price":   body.total_price,
        "currency":      body.currency or "INR",
    }
    # Keep a binding too, so a later /api/call/{caller_id} retry works within the TTL.
    call_bindings.bind(body.store_id, body.caller_id, data)

    products = [ProductDetail(
        product_name = data["product_title"],
        price        = data.get("total_price"),
        quantity     = data.get("quantity", 1),
    )]
    job = CustomerCallJob(
        name            = data["name"],
        phone           = data["phone"],
        tag             = "abandoned_cart",
        product_details = products,
        extra_context   = f"Bind+dial store={data['store_id']} caller_id={data['caller_id']} "
                          f"(no DB) product={data['product_title']} "
                          f"amount={data.get('currency')} {data.get('total_price')}",
        job_id          = str(uuid.uuid4()),
        abandoned_id    = None,                # None → call flow never touches Postgres
        store_id        = data["store_id"],
        caller_id       = data["caller_id"],
        store_name      = data["store_name"],
        cart_id         = cart_id,
    )
    await _call_queue.put(job)
    db.create_record(
        job_id          = job.job_id,
        name            = job.name,
        phone           = job.phone,
        tag             = job.tag,
        product_details = [p.model_dump() for p in job.product_details],
        extra_context   = job.extra_context,
        abandoned_id    = None,
    )
    call_results.record(data["store_id"], data["caller_id"], status="queued",
                        cart_id=cart_id, name=data["name"], phone=phone,
                        job_id=job.job_id, product=data["product_title"])
    logger.info(f"[CALL-BIND-DIAL] store={data['store_id']} caller_id={data['caller_id']} "
                f"{data['name']} ({phone}) — one-shot, no DB")
    return {
        "status":    "queued",
        "caller_id": data["caller_id"],
        "store_id":  data["store_id"],
        "name":      data["name"],
        "phone":     phone,
        "product":   data["product_title"],
        "amount":    f"{data.get('currency') or ''} {data.get('total_price') or ''}".strip(),
        "job_id":    job.job_id,
        "source":    "bind-and-dial",
    }


@app.get("/api/call/{caller_id}/status")
async def call_status_lite(caller_id: str, store_id: str = Query(...),
                           session_store: Optional[str] = Depends(current_store_id)):
    """
    Lightweight check: is this DB-free (bind/dial) call completed yet?
    Returns a simple message + status for (store_id, caller_id). No transcript.
    """
    scope = session_store or store_id
    res = call_results.get(scope, caller_id)
    if not res:
        return {
            "store_id": scope, "caller_id": caller_id, "cart_id": None,
            "call_status": "not_found", "completed": False,
            "message": "No call found for this store_id + caller_id (not placed yet or expired).",
        }
    status = res.get("status")                          # queued | called
    completed = (status == "called")
    return {
        "store_id":    res.get("store_id"),
        "caller_id":   caller_id,
        "cart_id":     res.get("cart_id"),
        "call_status": status,
        "completed":   completed,
        "message":     "Call completed." if completed else "Call is in progress / ringing.",
    }


@app.get("/api/call/{caller_id}/details")
async def call_details(caller_id: str, store_id: str = Query(...), regenerate: bool = False,
                       session_store: Optional[str] = Depends(current_store_id)):
    """
    Call details + transcript + AI summary for a DB-free (bind/dial) call.
    The disposition is generated lazily from the transcript on first request, then cached.
    """
    scope = session_store or store_id
    res = call_results.get(scope, caller_id)
    if not res:
        raise HTTPException(404, f"No call result for store_id={scope} caller_id={caller_id} "
                                 f"(call not placed yet, still ringing, or expired).")

    disposition = res.get("disposition")
    transcript  = res.get("transcript_text") or ""
    if transcript and (not disposition or regenerate):
        disposition = disp.generate_disposition(transcript, {
            "name": res.get("name"), "tag": "abandoned_cart", "product": res.get("product"),
        })
        call_results.record(scope, caller_id, disposition=disposition)

    return {
        "caller_id":       caller_id,
        "store_id":        res.get("store_id"),
        "cart_id":         res.get("cart_id"),
        "name":            res.get("name"),
        "phone":           res.get("phone"),
        "product":         res.get("product"),
        "call_status":     res.get("status"),          # queued | called
        "completed":       (res.get("status") == "called"),
        "call_sid":        res.get("call_sid"),
        "job_id":          res.get("job_id"),
        "transcript_file": res.get("transcript_file"),
        "transcript":      transcript,                 # full turn-by-turn text
        "disposition":     disposition,                # AI summary (null until a transcript exists)
    }


@app.post("/api/call/{caller_id}", dependencies=[Depends(_rate_limit_trigger)])
async def call_bound(caller_id: str, store_id: str = Query(...),
                     session_store: Optional[str] = Depends(current_store_id)):
    """
    Trigger the call using the data bound via /api/call/bind for (store_id, caller_id).
    No database read/write — the call runs entirely off the bound (in-memory) data.
    """
    if not twilio_client:
        raise HTTPException(503, "Twilio not configured")

    scope = session_store or store_id          # a store session can only call its own store
    data = call_bindings.get(scope, caller_id)
    if not data:
        raise HTTPException(404, f"No bound data for store_id={scope} caller_id={caller_id}. "
                                 f"POST /api/call/bind first.")
    if not data.get("phone"):
        raise HTTPException(400, "Bound data has no valid phone number")

    # Per-phone cooldown — block re-dialing the same number too soon
    if not _phone_cooldown.try_reserve(data["phone"]):
        left = int(_phone_cooldown.seconds_left(data["phone"]))
        raise HTTPException(429, f"This number was just dialed — try again in {left}s.")

    products = [ProductDetail(
        product_name = data["product_title"],
        price        = data.get("total_price"),
        quantity     = data.get("quantity", 1),
    )]
    job = CustomerCallJob(
        name            = data["name"],
        phone           = data["phone"],
        tag             = "abandoned_cart",
        product_details = products,
        extra_context   = f"Bound call store={data.get('store_id')} caller_id={caller_id} "
                          f"(no DB) product={data['product_title']} "
                          f"amount={data.get('currency')} {data.get('total_price')}",
        job_id          = str(uuid.uuid4()),
        abandoned_id    = None,                # None → call flow never touches Postgres
        store_id        = data.get("store_id"),
        caller_id       = str(caller_id),
        store_name      = data.get("store_name"),
        cart_id         = data.get("cart_id") if data.get("cart_id") is not None else _caller_to_cart_id(caller_id),
    )
    await _call_queue.put(job)
    db.create_record(
        job_id          = job.job_id,
        name            = job.name,
        phone           = job.phone,
        tag             = job.tag,
        product_details = [p.model_dump() for p in job.product_details],
        extra_context   = job.extra_context,
        abandoned_id    = None,
    )
    call_results.record(data.get("store_id"), caller_id, status="queued",
                        cart_id=job.cart_id, name=data["name"], phone=data["phone"],
                        job_id=job.job_id, product=data["product_title"])
    logger.info(f"[CALL-BOUND] store={data.get('store_id')} caller_id={caller_id} "
                f"{data['name']} ({data['phone']}) — bound data, no DB")
    return {
        "status":    "queued",
        "caller_id": caller_id,
        "store_id":  data.get("store_id"),
        "name":      data["name"],
        "phone":     data["phone"],
        "product":   data["product_title"],
        "amount":    f"{data.get('currency') or ''} {data.get('total_price') or ''}".strip(),
        "job_id":    job.job_id,
        "source":    "bound-data",
    }





@app.post("/api/orders/confirm")
async def orders_confirm(body: ManualOrderConfirm):
    """
    Confirm/book an order (internal endpoint). Used for testing the flow and by the
    admin UI; the in-call `confirm_order` tool books through the same order_client.
    """
    if not pg.is_available():
        raise HTTPException(503, "PostgreSQL not available")

    name, phone, products, price, currency = "Customer", "", [], None, "INR"
    if body.feed_id is not None:
        rec = pg.get_abandoned_by_feed_id(body.feed_id)
        if rec:
            name     = f"{rec.get('first_name') or ''} {rec.get('last_name') or ''}".strip() or "Customer"
            phone    = rec.get("phone") or ""
            products = rec.get("line_items") or []
            price    = rec.get("total_price")
            currency = rec.get("currency") or "INR"

    result = await order_client.place_order(
        feed_id=body.feed_id, customer_name=name, phone=phone, products=products,
        total_price=price, currency=currency, delivery_address=body.delivery_address,
        payment_mode=body.payment_mode or DEFAULT_PAYMENT_MODE,
        address_changed=body.address_changed, source="api",
    )
    if not result.get("ok"):
        raise HTTPException(400, result.get("message", "Order could not be confirmed"))
    return result


@app.get("/api/orders")
async def list_orders(limit: int = Query(200, le=1000),
                      session_store: Optional[str] = Depends(current_store_id)):
    """List confirmed orders for the admin Orders table (store-scoped when logged in)."""
    if not pg.is_available():
        raise HTTPException(503, "PostgreSQL not available")
    rows = pg.get_all_orders(limit=limit, store_id=session_store)
    for r in rows:
        for k, v in list(r.items()):
            if hasattr(v, "isoformat"):
                r[k] = v.isoformat()
            elif type(v).__name__ == "Decimal":
                r[k] = float(v)
    return {"total": len(rows), "orders": rows}


@app.get("/api/abandoned/{caller_id}/status")
async def abandoned_status(caller_id: int, store_id: Optional[str] = Query(None),
                           session_store: Optional[str] = Depends(current_store_id)):
    """Lightweight live status for the 'Watch' modal (poll while a call is active)."""
    if not pg.is_available():
        raise HTTPException(503, "PostgreSQL not available")
    rec = pg.get_abandoned_by_caller_id(caller_id, store_id=(session_store or store_id))
    if not rec:
        raise HTTPException(404, "Not found")
    return {
        "caller_id":     caller_id,
        "feed_id":       rec.get("feed_id"),
        "name":          f"{rec.get('first_name') or ''} {rec.get('last_name') or ''}".strip(),
        "phone":         rec.get("phone"),
        "product":       rec.get("product_title"),
        "call_status":   rec.get("call_status"),     # queued | calling | called | failed
        "checked":       rec.get("checked"),
        "has_disposition": bool(rec.get("disposition")),
    }


@app.get("/api/abandoned/{caller_id}/disposition")
async def abandoned_disposition(caller_id: int, regenerate: bool = False,
                                store_id: Optional[str] = Query(None),
                                session_store: Optional[str] = Depends(current_store_id)):
    """
    Return the AI-generated call disposition for this customer.
    Generated lazily from the saved transcript on first View (then cached).
    """
    if not pg.is_available():
        raise HTTPException(503, "PostgreSQL not available")
    rec = pg.get_abandoned_by_caller_id(caller_id, store_id=(session_store or store_id))
    if not rec:
        raise HTTPException(404, "Customer not found")

    # Return cached disposition unless a regenerate is requested
    if rec.get("disposition") and not regenerate:
        return {"caller_id": caller_id, "cached": True, "disposition": rec["disposition"], "meta": _disp_meta(rec)}

    # Locate the transcript for this call
    tf = rec.get("transcript_file")
    transcript_text = ""
    if tf:
        path = TRANSCRIPTS_DIR / tf
        if path.exists():
            transcript_text = path.read_text(encoding="utf-8")

    context = {
        "name":    f"{rec.get('first_name') or ''} {rec.get('last_name') or ''}".strip(),
        "tag":     "abandoned_cart",
        "product": rec.get("product_title"),
    }
    disposition = disp.generate_disposition(transcript_text, context)
    pg.save_disposition(caller_id, disposition)
    return {"caller_id": caller_id, "cached": False, "disposition": disposition, "meta": _disp_meta(rec)}


def _disp_meta(rec: Dict) -> Dict:
    """Non-AI metadata shown alongside the disposition (facts we already know)."""
    return {
        "name":            f"{rec.get('first_name') or ''} {rec.get('last_name') or ''}".strip(),
        "phone":           rec.get("phone"),
        "product":         rec.get("product_title"),
        "amount":          f"{rec.get('currency') or ''} {rec.get('total_price') or ''}".strip(),
        "call_status":     rec.get("call_status"),
        "checked":         rec.get("checked"),
        "transcript_file": rec.get("transcript_file"),
    }


@app.post("/shopify/webhook")
async def shopify_webhook(request: Request):
    """
    Handle real-time Shopify webhooks (abandoned_checkouts/create, orders/create, etc.)
    Set SHOPIFY_WEBHOOK_SECRET in .env and configure webhooks in your Shopify admin.
    """
    raw_body = await request.body()

    # Verify HMAC signature if secret is configured
    if SHOPIFY_WEBHOOK_SECRET:
        hmac_header = request.headers.get("X-Shopify-Hmac-Sha256", "")
        computed    = base64.b64encode(
            hmac_module.new(
                SHOPIFY_WEBHOOK_SECRET.encode("utf-8"),
                raw_body,
                hashlib.sha256,
            ).digest()
        ).decode("utf-8")
        if not hmac_module.compare_digest(computed, hmac_header):
            raise HTTPException(401, "Invalid webhook signature")

    topic = request.headers.get("X-Shopify-Topic", "")
    try:
        payload = json.loads(raw_body)
    except Exception:
        raise HTTPException(400, "Invalid JSON payload")

    logger.info(f"[WEBHOOK] topic={topic}")

    if topic == "checkouts/create" or topic == "checkouts/update":
        # Abandoned checkout — extract customer info and trigger a call
        customer = payload.get("customer") or {}
        phone    = customer.get("phone") or payload.get("phone")
        if phone and twilio_client:
            line_items = payload.get("line_items", [])
            products   = [
                ProductDetail(
                    product_name = item.get("title", "Unknown"),
                    product_id   = str(item.get("product_id", "")),
                    price        = float(item.get("price", 0)),
                    quantity     = int(item.get("quantity", 1)),
                )
                for item in line_items
            ]
            name = (
                f"{customer.get('first_name', '')} {customer.get('last_name', '')}".strip()
                or customer.get("email", "Customer")
            )
            job = CustomerCallJob(
                name            = name,
                phone           = phone,
                tag             = "abandoned_cart",
                product_details = products,
                extra_context   = f"Shopify abandoned checkout ID: {payload.get('id')}",
                job_id          = str(uuid.uuid4()),
            )
            await _call_queue.put(job)
            db.create_record(
                job_id          = job.job_id,
                name            = job.name,
                phone           = job.phone,
                tag             = job.tag,
                product_details = [p.model_dump() for p in job.product_details],
                extra_context   = job.extra_context,
            )
            logger.info(f"[WEBHOOK→CALL] abandoned_cart for {name} ({phone})")

    return {"status": "received", "topic": topic}


# =============================================================================
# SCRIPT ENDPOINT
# =============================================================================

@app.get("/api/calls/{identifier}/script")
async def get_call_script(identifier: str):
    """
    Generate a structured call script for a queued/pending call.
    Works with job_id (UUID) or call_sid (CA...).
    """
    record = (
        db.get_by_call_sid(identifier)
        if identifier.startswith("CA")
        else db.get_by_job_id(identifier)
    )
    if not record:
        raise HTTPException(404, "Call record not found")

    products = [
        ProductDetail(**p) for p in (record.get("product_details") or [])
    ]
    job = CustomerCallJob(
        name            = record["name"],
        phone           = record["phone"],
        tag             = record["tag"],
        product_details = products,
        extra_context   = record.get("extra_context"),
        job_id          = record["job_id"],
    )
    return generate_call_script(job)


# =============================================================================
# SCHEDULER JOB  (defined here so it can access app globals)
# =============================================================================

async def _scheduled_shopify_sync_and_trigger():
    """Auto-run by APScheduler: sync stores + carts, sync Shopify, trigger pending calls."""
    logger.info("[SCHEDULER] Running auto sync + trigger")
    # Multi-store: sync every store's abandoned carts
    if pg.is_available():
        try:
            r = await store_client.sync_all_carts()
            logger.info(f"[SCHEDULER] carts sync: {r.get('stores')} store(s), {r.get('total_carts')} carts")
        except Exception as e:
            logger.error(f"[SCHEDULER] carts sync error: {e}")

    if shopify_enabled():
        try:
            client   = ShopifyClient()
            enriched = await client.sync_customers(limit=50)
            for c in enriched:
                db.upsert_shopify_customer(
                    shopify_id      = c["shopify_id"],
                    name            = c["name"],
                    phone           = c["phone"],
                    email           = c["email"],
                    customer_type   = c["type"],
                    product_details = c["product_details"],
                    raw_data        = c["raw_data"],
                )
        except Exception as e:
            logger.error(f"[SCHEDULER] Shopify sync error: {e}")

    # Trigger pending customers (up to 10 per cycle to avoid flooding)
    if twilio_client:
        pending = db.get_pending_shopify_customers(limit=10)
        for cust in pending:
            job = CustomerCallJob(
                name            = cust["name"],
                phone           = cust["phone"],
                tag             = cust["type"],
                product_details = [ProductDetail(**p) for p in (cust["product_details"] or [])],
                extra_context   = f"Shopify ID: {cust['shopify_id']}",
                job_id          = str(uuid.uuid4()),
            )
            await _call_queue.put(job)
            db.create_record(
                job_id          = job.job_id,
                name            = job.name,
                phone           = job.phone,
                tag             = job.tag,
                product_details = [p.model_dump() for p in job.product_details],
                extra_context   = job.extra_context,
            )
            db.set_shopify_customer_status(cust["shopify_id"], "queued")
            logger.info(f"[SCHEDULER→CALL] {job.name} ({job.phone}) tag={job.tag}")


# =============================================================================
# STARTUP
# =============================================================================
@app.on_event("startup")
async def startup_event():
    global _call_queue, _call_semaphore
    db.init_db()
    logger.info(f"[DB] Initialized: {db.DB_PATH}")
    pg.init_db()   # Postgres migration for abandoned_customers (safe if PG is down)
    _call_queue     = asyncio.Queue()
    _call_semaphore = asyncio.Semaphore(MAX_CONCURRENT_CALLS)
    asyncio.create_task(_call_dispatcher_loop())

    # ── Restart recovery ──────────────────────────────────────────────────────
    # Un-stick abandoned customers left mid-call by a previous crash/restart.
    if pg.is_available():
        freed = pg.reset_stuck_calls()
        if freed:
            logger.info(f"[RECOVERY] reset {freed} stuck abandoned customer(s) → pending")

    if RESUME_QUEUE_ON_STARTUP:
        # Re-enqueue calls that were still 'queued' (never dispatched) before restart
        resumed = 0
        for r in db.get_resumable_jobs():
            try:
                job = CustomerCallJob(
                    name=r["name"], phone=r["phone"], tag=r["tag"],
                    product_details=[ProductDetail(**p) for p in (r.get("product_details") or [])],
                    extra_context=r.get("extra_context"),
                    job_id=r["job_id"], abandoned_id=r.get("abandoned_id"),
                )
                await _call_queue.put(job)
                resumed += 1
            except Exception as e:
                logger.error(f"[RECOVERY] could not resume job {r.get('job_id')}: {e}")
        db.reset_stale_calls(fail_queued=False)   # only fail dispatching/in_progress
        logger.info(f"[RECOVERY] resumed {resumed} queued call(s) from last run")
    else:
        # Not resuming → mark all interrupted calls (incl. queued) as failed
        stale = db.reset_stale_calls(fail_queued=True)
        if stale:
            logger.info(f"[RECOVERY] marked {stale} interrupted call record(s) as failed")

    # Start APScheduler if enabled
    sched_module.start_scheduler(_scheduled_shopify_sync_and_trigger)

    if AUTH_ENABLED:
        logger.info(f"[AUTH] Admin auth ENABLED (Basic user='{ADMIN_USER}'"
                    f"{', X-API-Key' if ADMIN_API_KEY else ''})")
    else:
        logger.warning("[AUTH] *** ADMIN AUTH DISABLED — the UI and /api endpoints are OPEN. "
                       "Set ADMIN_PASSWORD (and/or ADMIN_API_KEY) in .env before exposing publicly. ***")
    logger.info(
        f"[STARTUP] port={PORT} | max_concurrent_calls={MAX_CONCURRENT_CALLS} | "
        f"chromadb_docs={product_collection.count()} | voice={VOICE} | "
        f"shopify={'enabled' if shopify_enabled() else 'disabled'} | "
        f"scheduler={'running' if sched_module.is_running() else 'off'} | "
        f"auth={'on' if AUTH_ENABLED else 'OFF'}"
    )

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)
