# database.py - SQLite persistence for call records
# Tables:
#   call_records — one row per outbound call
#     status lifecycle: queued → dispatching → in_progress → completed | failed
import sqlite3
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any

DB_PATH = os.getenv("DB_PATH", "calls.db")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")   # better concurrency
    return conn


def init_db():
    """Create tables if they don't exist. Safe to call multiple times."""
    with _connect() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS call_records (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id           TEXT    UNIQUE NOT NULL,
            call_sid         TEXT,
            name             TEXT    NOT NULL,
            phone            TEXT    NOT NULL,
            tag              TEXT    NOT NULL DEFAULT 'abandoned_cart',
            product_details  TEXT,
            extra_context    TEXT,
            status           TEXT    NOT NULL DEFAULT 'queued',
            queued_at        TEXT    NOT NULL,
            dispatched_at    TEXT,
            started_at       TEXT,
            ended_at         TEXT,
            duration_seconds INTEGER,
            transcript_file  TEXT,
            notes            TEXT
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS shopify_customers (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            shopify_id      TEXT    UNIQUE NOT NULL,
            name            TEXT    NOT NULL DEFAULT '',
            phone           TEXT,
            email           TEXT,
            type            TEXT    NOT NULL DEFAULT 'abandoned_cart',
            product_details TEXT,
            raw_data        TEXT,
            synced_at       TEXT    NOT NULL,
            status          TEXT    NOT NULL DEFAULT 'pending'
        )
        """)
        # Persist abandoned_id so a queued job can be fully reconstructed after a restart
        _ensure_column(conn, "call_records", "abandoned_id", "INTEGER")
        conn.commit()


def _ensure_column(conn, table: str, col: str, coltype: str) -> None:
    """Add a column if it doesn't already exist (SQLite has no ADD COLUMN IF NOT EXISTS)."""
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {coltype}")


# ─── Write operations ────────────────────────────────────────────────────────

def create_record(
    job_id: str,
    name: str,
    phone: str,
    tag: str,
    product_details: Any,
    extra_context: Optional[str] = None,
    abandoned_id: Optional[int] = None,
) -> None:
    """Insert a new call record with status 'queued'."""
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO call_records
                (job_id, name, phone, tag, product_details, extra_context, abandoned_id, queued_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                name,
                phone,
                tag,
                json.dumps(product_details) if product_details is not None else None,
                extra_context,
                abandoned_id,
                datetime.now().isoformat(),
            ),
        )
        conn.commit()


# ─── Restart recovery ────────────────────────────────────────────────────────

def get_resumable_jobs() -> List[Dict]:
    """Queued (never dispatched) call records — used to resume the queue after a restart."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM call_records WHERE status='queued' ORDER BY queued_at ASC"
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def reset_stale_calls(fail_queued: bool = True) -> int:
    """
    Mark calls left mid-flight by a crash/restart as 'failed'.
    Always fails 'dispatching'/'in_progress'; also fails 'queued' unless they are
    being resumed (fail_queued=False).
    """
    statuses = ["dispatching", "in_progress"] + (["queued"] if fail_queued else [])
    placeholders = ",".join("?" * len(statuses))
    with _connect() as conn:
        cur = conn.execute(
            f"UPDATE call_records SET status='failed', ended_at=?, notes=? "
            f"WHERE status IN ({placeholders})",
            [datetime.now().isoformat(), "interrupted by server restart"] + statuses,
        )
        conn.commit()
        return cur.rowcount


def set_dispatching(job_id: str) -> None:
    """Mark call as dispatching (Twilio API call in flight)."""
    _update(job_id, status="dispatching", dispatched_at=datetime.now().isoformat())


def set_call_sid(job_id: str, call_sid: str) -> None:
    """Store the Twilio call SID returned after call creation."""
    with _connect() as conn:
        conn.execute(
            "UPDATE call_records SET call_sid=? WHERE job_id=?",
            (call_sid, job_id),
        )
        conn.commit()


def set_in_progress(job_id: str) -> None:
    """Mark call as in-progress (WebSocket / audio stream started)."""
    _update(job_id, status="in_progress", started_at=datetime.now().isoformat())


def set_completed(
    job_id: str,
    duration_seconds: Optional[int] = None,
    transcript_file: Optional[str] = None,
    notes: Optional[str] = None,
) -> None:
    """Mark call as completed."""
    _update(
        job_id,
        status="completed",
        ended_at=datetime.now().isoformat(),
        duration_seconds=duration_seconds,
        transcript_file=transcript_file,
        notes=notes,
    )


def set_failed(job_id: str, notes: Optional[str] = None) -> None:
    """Mark call as failed."""
    _update(
        job_id,
        status="failed",
        ended_at=datetime.now().isoformat(),
        notes=notes,
    )


def _update(job_id: str, **fields) -> None:
    """Generic UPDATE helper — only sets columns that are provided."""
    if not fields:
        return
    clauses = ", ".join(f"{k}=?" for k in fields)
    values  = list(fields.values()) + [job_id]
    with _connect() as conn:
        conn.execute(
            f"UPDATE call_records SET {clauses} WHERE job_id=?", values
        )
        conn.commit()


# ─── Read operations ─────────────────────────────────────────────────────────

def get_all(
    limit: int = 200,
    status_filter: Optional[str] = None,
    tag_filter: Optional[str] = None,
) -> List[Dict]:
    """Return call records newest-first."""
    query  = "SELECT * FROM call_records"
    params: list = []
    wheres: list = []

    if status_filter:
        wheres.append("status=?");  params.append(status_filter)
    if tag_filter:
        wheres.append("tag=?");     params.append(tag_filter)
    if wheres:
        query += " WHERE " + " AND ".join(wheres)
    query += " ORDER BY queued_at DESC LIMIT ?"
    params.append(limit)

    with _connect() as conn:
        rows = conn.execute(query, params).fetchall()
    return [_row_to_dict(r) for r in rows]


def get_by_call_sid(call_sid: str) -> Optional[Dict]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM call_records WHERE call_sid=?", (call_sid,)
        ).fetchone()
    return _row_to_dict(row) if row else None


def get_by_job_id(job_id: str) -> Optional[Dict]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM call_records WHERE job_id=?", (job_id,)
        ).fetchone()
    return _row_to_dict(row) if row else None


def get_stats() -> Dict:
    """Aggregate summary of all call records."""
    with _connect() as conn:
        total     = conn.execute("SELECT COUNT(*) FROM call_records").fetchone()[0]
        by_status = conn.execute(
            "SELECT status, COUNT(*) as cnt FROM call_records GROUP BY status"
        ).fetchall()
        by_tag    = conn.execute(
            "SELECT tag, COUNT(*) as cnt FROM call_records GROUP BY tag"
        ).fetchall()
    return {
        "total_calls": total,
        "by_status":   {r["status"]: r["cnt"] for r in by_status},
        "by_tag":      {r["tag"]:    r["cnt"] for r in by_tag},
    }


# ─── Shopify customer operations ─────────────────────────────────────────────

def upsert_shopify_customer(
    shopify_id: str,
    name: str,
    phone: Optional[str],
    email: Optional[str],
    customer_type: str,
    product_details: Any,
    raw_data: Any,
) -> None:
    """Insert or replace a Shopify customer record, resetting status to 'pending'."""
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO shopify_customers
                (shopify_id, name, phone, email, type, product_details, raw_data, synced_at, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')
            ON CONFLICT(shopify_id) DO UPDATE SET
                name            = excluded.name,
                phone           = excluded.phone,
                email           = excluded.email,
                type            = excluded.type,
                product_details = excluded.product_details,
                raw_data        = excluded.raw_data,
                synced_at       = excluded.synced_at,
                status          = 'pending'
            """,
            (
                shopify_id,
                name,
                phone,
                email,
                customer_type,
                json.dumps(product_details) if product_details is not None else None,
                json.dumps(raw_data) if raw_data is not None else None,
                datetime.now().isoformat(),
            ),
        )
        conn.commit()


def get_pending_shopify_customers(limit: int = 50) -> List[Dict]:
    """Return pending customers who have a phone number."""
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM shopify_customers
            WHERE status = 'pending' AND phone IS NOT NULL AND phone != ''
            ORDER BY synced_at DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [_shopify_row_to_dict(r) for r in rows]


def set_shopify_customer_status(shopify_id: str, status: str) -> None:
    """Update status of a Shopify customer (pending|queued|called|skipped)."""
    with _connect() as conn:
        conn.execute(
            "UPDATE shopify_customers SET status=? WHERE shopify_id=?",
            (status, shopify_id),
        )
        conn.commit()


def get_all_shopify_customers(
    limit: int = 200,
    type_filter: Optional[str] = None,
    status_filter: Optional[str] = None,
) -> List[Dict]:
    query  = "SELECT * FROM shopify_customers"
    params: list = []
    wheres: list = []
    if type_filter:
        wheres.append("type=?"); params.append(type_filter)
    if status_filter:
        wheres.append("status=?"); params.append(status_filter)
    if wheres:
        query += " WHERE " + " AND ".join(wheres)
    query += " ORDER BY synced_at DESC LIMIT ?"
    params.append(limit)
    with _connect() as conn:
        rows = conn.execute(query, params).fetchall()
    return [_shopify_row_to_dict(r) for r in rows]


def get_shopify_stats() -> Dict:
    with _connect() as conn:
        total    = conn.execute("SELECT COUNT(*) FROM shopify_customers").fetchone()[0]
        by_type  = conn.execute(
            "SELECT type, COUNT(*) as cnt FROM shopify_customers GROUP BY type"
        ).fetchall()
        by_status = conn.execute(
            "SELECT status, COUNT(*) as cnt FROM shopify_customers GROUP BY status"
        ).fetchall()
    return {
        "total":     total,
        "by_type":   {r["type"]: r["cnt"] for r in by_type},
        "by_status": {r["status"]: r["cnt"] for r in by_status},
    }


def _shopify_row_to_dict(row: sqlite3.Row) -> Dict:
    d = dict(row)
    for field in ("product_details", "raw_data"):
        if d.get(field):
            try:
                d[field] = json.loads(d[field])
            except (json.JSONDecodeError, TypeError):
                pass
    return d


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _row_to_dict(row: sqlite3.Row) -> Dict:
    d = dict(row)
    # Parse product_details JSON back to list
    if d.get("product_details"):
        try:
            d["product_details"] = json.loads(d["product_details"])
        except (json.JSONDecodeError, TypeError):
            pass
    return d
