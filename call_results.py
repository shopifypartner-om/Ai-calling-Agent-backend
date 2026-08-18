# call_results.py — results for DB-free (bind/dial) calls.
#
# Holds status + transcript + disposition per (store_id, caller_id) so the caller
# can fetch the summary afterward. Persisted in Postgres (the `call_results` table,
# see pg_database.py) whenever Postgres is available, so results survive restarts
# and aren't lost after a TTL window. Falls back to an in-memory dict (entries
# expire after CALL_RESULT_TTL seconds) if Postgres is unreachable, so the DB-free
# flow still works even without a database.

import os
import time
from typing import Optional, Dict

import pg_database as pg

CALL_RESULT_TTL = int(os.getenv("CALL_RESULT_TTL", 86400))     # in-memory fallback only

_results: Dict[str, dict] = {}     # "store:caller" -> {status, transcript_text, disposition, ...}


def _key(store_id, caller_id) -> str:
    return f"{store_id}:{caller_id}"


def record(store_id, caller_id, now: Optional[float] = None, **fields) -> None:
    """Create/update the result for one (store_id, caller_id). Merges fields."""
    if pg.is_available():
        pg.record_call_result(store_id, caller_id, **fields)
        return

    now = time.time() if now is None else now
    k = _key(store_id, caller_id)
    e = _results.get(k) or {}
    e.update(fields)
    e["store_id"]   = str(store_id)
    e["caller_id"]  = str(caller_id)
    e["updated_at"] = now
    e["expires"]    = now + CALL_RESULT_TTL
    _results[k] = e


def get(store_id, caller_id, now: Optional[float] = None) -> Optional[dict]:
    """Return the (non-expired, when using the in-memory fallback) result, or None."""
    if pg.is_available():
        return pg.get_call_result(store_id, caller_id)

    now = time.time() if now is None else now
    k = _key(store_id, caller_id)
    e = _results.get(k)
    if not e:
        return None
    if e["expires"] < now:
        _results.pop(k, None)
        return None
    return e


def purge_expired(now: Optional[float] = None) -> int:
    """Only relevant to the in-memory fallback — Postgres-backed results aren't expired."""
    now = time.time() if now is None else now
    dead = [k for k, e in _results.items() if e["expires"] < now]
    for k in dead:
        _results.pop(k, None)
    return len(dead)
