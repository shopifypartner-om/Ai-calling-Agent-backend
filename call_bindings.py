# call_bindings.py — in-memory "bound" call data (NO database).
#
# The other party POSTs cart/customer data to the bind API; we hold it in memory
# keyed by (store_id, caller_id) until the call API is triggered. Entries expire
# after CALL_BIND_TTL seconds so nothing lingers. This is intentionally NOT
# persisted — the source of truth stays on the other party's side.

import os
import time
from typing import Optional, Dict

CALL_BIND_TTL = int(os.getenv("CALL_BIND_TTL", 3600))     # 1 hour

_bindings: Dict[str, dict] = {}    # "store:caller" -> {"data": {...}, "expires": float}


def _key(store_id, caller_id) -> str:
    return f"{store_id}:{caller_id}"


def bind(store_id, caller_id, data: dict, now: Optional[float] = None) -> None:
    """Store (or refresh) the bound call data for one (store_id, caller_id)."""
    now = time.time() if now is None else now
    _bindings[_key(store_id, caller_id)] = {"data": data, "expires": now + CALL_BIND_TTL}


def get(store_id, caller_id, now: Optional[float] = None) -> Optional[dict]:
    """Return the bound data (fresh) for (store_id, caller_id), or None if missing/expired."""
    now = time.time() if now is None else now
    k = _key(store_id, caller_id)
    e = _bindings.get(k)
    if not e:
        return None
    if e["expires"] < now:
        _bindings.pop(k, None)
        return None
    return e["data"]


def pop(store_id, caller_id) -> Optional[dict]:
    """Remove and return the bound data (used to consume a one-shot binding)."""
    e = _bindings.pop(_key(store_id, caller_id), None)
    return e["data"] if e else None


def purge_expired(now: Optional[float] = None) -> int:
    """Drop expired entries. Returns the number removed."""
    now = time.time() if now is None else now
    dead = [k for k, e in _bindings.items() if e["expires"] < now]
    for k in dead:
        _bindings.pop(k, None)
    return len(dead)


def count() -> int:
    return len(_bindings)
