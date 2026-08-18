# auth.py - store-based password hashing + in-memory sessions (stdlib only).
#
# Passwords: PBKDF2-HMAC-SHA256 with a per-password salt, stored as "salt$hash".
# Sessions: opaque token -> {store_id, expires}. In-memory (fine for one instance;
#           move to Redis/DB for multi-worker). Cleared on logout / expiry.

import os
import time
import hashlib
import secrets
from typing import Optional, Dict

SESSION_TTL       = int(os.getenv("SESSION_TTL", 86400))       # 24h
RESET_TOKEN_TTL   = int(os.getenv("RESET_TOKEN_TTL", 3600))    # 1h (used in Phase 3)
_PBKDF2_ROUNDS    = 200_000

_sessions: Dict[str, dict] = {}    # token -> {"store_id": str, "expires": float}


# ─── Password hashing ────────────────────────────────────────────────────────

def hash_password(password: str, salt: Optional[str] = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             bytes.fromhex(salt), _PBKDF2_ROUNDS)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored: Optional[str]) -> bool:
    if not stored or "$" not in stored:
        return False
    try:
        salt, expected = stored.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt), _PBKDF2_ROUNDS)
        return secrets.compare_digest(dk.hex(), expected)
    except Exception:
        return False


# ─── Sessions ────────────────────────────────────────────────────────────────

def create_session(store_id: Optional[str] = None, now: Optional[float] = None) -> str:
    """Open a session. store_id=None means an admin session (sees every store and
    picks one from the UI). A store id scopes the session to that single store."""
    now = time.time() if now is None else now
    token = secrets.token_urlsafe(32)
    _sessions[token] = {"store_id": (str(store_id) if store_id else None),
                        "expires": now + SESSION_TTL}
    return token


def get_session(token: Optional[str], now: Optional[float] = None) -> Optional[dict]:
    """Return the (non-expired) session dict for a token, or None. Use this to test
    whether a request is authenticated at all (admin OR store)."""
    if not token:
        return None
    s = _sessions.get(token)
    if not s:
        return None
    now = time.time() if now is None else now
    if s["expires"] < now:
        _sessions.pop(token, None)
        return None
    return s


def get_session_store(token: Optional[str], now: Optional[float] = None) -> Optional[str]:
    """The store id a session is scoped to (None for an admin session)."""
    s = get_session(token, now)
    return s["store_id"] if s else None


def destroy_session(token: Optional[str]) -> None:
    if token:
        _sessions.pop(token, None)


# ─── Reset tokens (Phase 3 helpers) ──────────────────────────────────────────

def make_reset_token() -> str:
    return secrets.token_urlsafe(32)
