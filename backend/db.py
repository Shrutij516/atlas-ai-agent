from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

# This database also backs phase 2's human-in-the-loop audit log, so this
# module stays generic — a connection helper plus table-specific functions,
# not itinerary-only.
#
# ATLAS_DB_PATH lets Docker point this at a mounted volume (/data/atlas.db) so
# itinerary items, the audit log, and pending-approval checkpoints survive a
# container replacement. Unset/empty falls back to backend/atlas.db, which is
# also what evals/common.py's install_isolated_db relies on (it re-execs this
# file with a scratch __file__).
DB_PATH = Path(os.environ.get("ATLAS_DB_PATH") or Path(__file__).resolve().parent / "atlas.db")

# How long a connection waits on another writer's lock before raising
# "database is locked". Writes here are single short statements/transactions.
BUSY_TIMEOUT_SECONDS = 10.0

# Proposal lifecycle (audit_log.status). Rows written before this column
# existed are 'legacy' and belong to no user. 'abandoned' is only ever set by
# an operator — see README "Stuck proposals".
PROPOSAL_STATUSES = ("legacy", "pending", "deciding", "decided", "abandoned")
DECISIONS = ("approve", "edit", "reject")
HUMAN_DECISION_LABELS = {"approve": "approved", "edit": "edited", "reject": "rejected"}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(isolation_level: str | None = "") -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=isolation_level)
    conn.row_factory = sqlite3.Row
    # Off by default in SQLite, per connection. Must run outside a transaction.
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


@contextmanager
def write_transaction() -> Iterator[sqlite3.Connection]:
    """One explicit BEGIN IMMEDIATE ... COMMIT transaction.

    IMMEDIATE takes SQLite's write lock up front, so a read-then-write inside
    the block can't interleave with another writer's read-then-write.
    Everything in the block commits together or not at all.
    """
    conn = _connect(isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    if column not in _columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def init_db() -> None:
    """Create tables if missing and apply additive migrations. Called from
    main.py's FastAPI lifespan, not at import time, so importing this module
    never creates a database file.

    Existing databases are migrated in place with ADD COLUMN only; nothing is
    dropped or rewritten. Pre-existing audit rows become status 'legacy' with
    no owner, so no user can see or decide them.
    """
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS itinerary_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                city TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                notes TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT NOT NULL,
                proposed_city TEXT NOT NULL,
                proposed_start_date TEXT NOT NULL,
                proposed_end_date TEXT NOT NULL,
                proposed_notes TEXT,
                risk_level TEXT NOT NULL,
                risk_reasons TEXT NOT NULL,
                context_note TEXT,
                human_decision TEXT,
                final_city TEXT,
                final_start_date TEXT,
                final_end_date TEXT,
                final_notes TEXT,
                proposed_at TEXT NOT NULL,
                decided_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                csrf_token TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS threads (
                thread_id TEXT PRIMARY KEY,
                owner_user_id INTEGER NOT NULL REFERENCES users(id),
                created_at TEXT NOT NULL
            )
            """
        )

        statuses = ", ".join(f"'{s}'" for s in PROPOSAL_STATUSES)
        decisions = ", ".join(f"'{d}'" for d in DECISIONS)
        _add_column_if_missing(conn, "audit_log", "proposal_id", "TEXT")
        _add_column_if_missing(conn, "audit_log", "owner_user_id", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(
            conn,
            "audit_log",
            "status",
            f"TEXT NOT NULL DEFAULT 'legacy' CHECK (status IN ({statuses}))",
        )
        _add_column_if_missing(
            conn,
            "audit_log",
            "claimed_decision",
            f"TEXT CHECK (claimed_decision IS NULL OR claimed_decision IN ({decisions}))",
        )
        _add_column_if_missing(conn, "audit_log", "claimed_payload", "TEXT")
        _add_column_if_missing(conn, "audit_log", "claimed_by", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(conn, "audit_log", "claimed_at", "TEXT")
        # Which backend process instance last drove this decision, and how many
        # times it has been (re)driven. Recovery uses these instead of time.
        _add_column_if_missing(conn, "audit_log", "claim_instance", "TEXT")
        _add_column_if_missing(conn, "audit_log", "claim_attempt", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "itinerary_items", "user_id", "INTEGER")
        _add_column_if_missing(
            conn, "itinerary_items", "proposal_id", "TEXT REFERENCES audit_log(proposal_id)"
        )

        # A full (not partial) unique index: it is also the parent key for
        # itinerary_items.proposal_id's foreign key. NULLs (legacy rows) are
        # distinct under UNIQUE, so they don't collide.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS audit_log_proposal_id ON audit_log(proposal_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS audit_log_owner ON audit_log(owner_user_id, id)"
        )
        # At most one itinerary row per proposal, whatever the caller does.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS itinerary_items_proposal_id "
            "ON itinerary_items(proposal_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS itinerary_items_user ON itinerary_items(user_id)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id)")

        # Decided/abandoned/legacy audit rows are immutable, and status only
        # moves pending -> deciding -> decided (or deciding -> abandoned).
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS audit_log_terminal_rows_immutable
            BEFORE UPDATE ON audit_log
            WHEN OLD.status IN ('decided', 'abandoned', 'legacy')
            BEGIN
                SELECT RAISE(ABORT, 'audit_log row is final and cannot be changed');
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS audit_log_status_transitions
            BEFORE UPDATE OF status ON audit_log
            WHEN NOT (
                OLD.status = NEW.status
                OR (OLD.status = 'pending' AND NEW.status = 'deciding')
                OR (OLD.status = 'deciding' AND NEW.status IN ('decided', 'abandoned'))
            )
            BEGIN
                SELECT RAISE(ABORT, 'invalid audit_log status transition');
            END
            """
        )
        # An itinerary row tied to a proposal can only exist once that
        # proposal is decided as approved/edited, in the same transaction.
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS itinerary_items_require_decided_approval
            BEFORE INSERT ON itinerary_items
            WHEN NEW.proposal_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM audit_log
                WHERE proposal_id = NEW.proposal_id
                  AND status = 'decided'
                  AND human_decision IN ('approved', 'edited')
                  AND owner_user_id IS NEW.user_id
            )
            BEGIN
                SELECT RAISE(ABORT, 'itinerary item requires a decided approval for its proposal');
            END
            """
        )


# --- itinerary -----------------------------------------------------------


def insert_itinerary_item(
    city: str, start_date: str, end_date: str, notes: str = "", user_id: int | None = None
) -> int:
    """Insert a row directly, outside the approval flow. Used to seed tests and
    the deterministic risk eval; the app itself writes only via
    finalize_proposal."""
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO itinerary_items (city, start_date, end_date, notes, created_at, user_id)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (city, start_date, end_date, notes, _utc_now_iso(), user_id),
        )
        return cursor.lastrowid


def list_itinerary_items(user_id: int | None = None) -> list[dict]:
    """All rows, or only `user_id`'s rows when given. Not exposed over HTTP."""
    query = """
        SELECT id, city, start_date, end_date, notes, created_at, user_id, proposal_id
        FROM itinerary_items
    """
    params: tuple = ()
    if user_id is not None:
        query += " WHERE user_id = ?"
        params = (user_id,)
    with get_connection() as conn:
        rows = conn.execute(query + " ORDER BY id", params).fetchall()
        return [dict(row) for row in rows]


# --- users, sessions, threads ---------------------------------------------


def insert_user(username: str, password_hash: str) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
            (username, password_hash, _utc_now_iso()),
        )
        return cursor.lastrowid


def get_user_by_username(username: str) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, username, password_hash FROM users WHERE username = ?", (username,)
        ).fetchone()
        return dict(row) if row else None


def insert_session(token_hash: str, user_id: int, csrf_token: str, expires_at: int) -> None:
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO sessions (token_hash, user_id, csrf_token, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (token_hash, user_id, csrf_token, int(time.time()), expires_at),
        )


def get_active_session(token_hash: str, now: int) -> dict | None:
    """The session plus its user, or None if missing or expired. An expired
    session row is deleted on the way out."""
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT s.token_hash, s.user_id, s.csrf_token, s.expires_at, u.username
            FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ?
            """,
            (token_hash,),
        ).fetchone()
        if row is None:
            return None
        if row["expires_at"] <= now:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            return None
        return dict(row)


def delete_session(token_hash: str) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def _has_ownerless_history(conn: sqlite3.Connection, thread_id: str) -> bool:
    """True if this thread already has data but no owner row.

    Every thread created through the authenticated API gets its `threads` row
    before any graph run touches it, so data without an owner can only predate
    authentication (or come from tooling that bypasses the API). Such a
    thread must never become claimable just because someone knows its id.
    LangGraph's checkpointer tables ('checkpoints', 'writes') live in this same
    file but are created lazily, so check that they exist first.
    """
    for table in ("checkpoints", "writes"):
        if _table_exists(conn, table) and conn.execute(
            f"SELECT 1 FROM {table} WHERE thread_id = ? LIMIT 1", (thread_id,)
        ).fetchone():
            return True
    return conn.execute(
        "SELECT 1 FROM audit_log WHERE thread_id = ? AND owner_user_id IS NULL LIMIT 1",
        (thread_id,),
    ).fetchone() is not None


def claim_thread(thread_id: str, user_id: int) -> bool:
    """Bind an unseen thread to `user_id`, then report whether `user_id` owns it.

    First use wins; afterwards only the owner gets True. A thread that already
    has ownerless history (pre-authentication conversations) is never bound to
    anyone: everybody gets False, so its old messages stay private. Thread ids
    are client-generated random UUIDs, so pre-claiming someone else's new
    thread is not practical.
    """
    with write_transaction() as conn:
        row = conn.execute(
            "SELECT owner_user_id FROM threads WHERE thread_id = ?", (thread_id,)
        ).fetchone()
        if row is not None:
            return row["owner_user_id"] == user_id
        if _has_ownerless_history(conn, thread_id):
            return False
        conn.execute(
            "INSERT INTO threads (thread_id, owner_user_id, created_at) VALUES (?, ?, ?)",
            (thread_id, user_id, _utc_now_iso()),
        )
        return True


# --- proposals / audit log ------------------------------------------------


def insert_proposal(
    proposal_id: str,
    thread_id: str,
    owner_user_id: int,
    proposed_city: str,
    proposed_start_date: str,
    proposed_end_date: str,
    proposed_notes: str,
    risk_level: str,
    risk_reasons: list[str],
    context_note: str,
) -> dict:
    """Record a proposal as 'pending', once, and return the stored row.

    Idempotent: the tool that calls this re-runs from the top when the graph
    resumes, and the second call is a no-op because proposal_id is unique.
    The caller compares the returned row with what it meant to insert, so an
    id collision with a *different* proposal is detected, not silently reused.
    """
    with get_connection() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO audit_log (
                proposal_id, thread_id, owner_user_id, status,
                proposed_city, proposed_start_date, proposed_end_date,
                proposed_notes, risk_level, risk_reasons, context_note, proposed_at
            )
            VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                proposal_id,
                thread_id,
                owner_user_id,
                proposed_city,
                proposed_start_date,
                proposed_end_date,
                proposed_notes,
                risk_level,
                json.dumps(risk_reasons),
                context_note,
                _utc_now_iso(),
            ),
        )
        row = conn.execute(
            "SELECT * FROM audit_log WHERE proposal_id = ?", (proposal_id,)
        ).fetchone()
        return dict(row)


def get_proposal(proposal_id: str) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM audit_log WHERE proposal_id = ?", (proposal_id,)
        ).fetchone()
        return dict(row) if row else None


def claim_proposal(
    proposal_id: str,
    user_id: int,
    decision: str,
    payload: dict[str, Any] | None,
    instance_id: str,
) -> bool:
    """Atomically move a proposal pending -> deciding for its owner.

    A single conditional UPDATE: of any number of concurrent callers, exactly
    one sees rowcount == 1. Everyone else gets False and must not resume the
    graph. The claimed decision (and edited values) are recorded: they are
    the decision from here on — finalization applies exactly these, including
    on a recovery re-drive — and the audit row shows what the human submitted
    even if finalization never runs.
    """
    with get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE audit_log
            SET status = 'deciding',
                claimed_decision = ?,
                claimed_payload = ?,
                claimed_by = ?,
                claimed_at = ?,
                claim_instance = ?,
                claim_attempt = 1
            WHERE proposal_id = ? AND owner_user_id = ? AND status = 'pending'
            """,
            (
                decision,
                json.dumps(payload) if payload is not None else None,
                user_id,
                _utc_now_iso(),
                instance_id,
                proposal_id,
                user_id,
            ),
        )
        return cursor.rowcount == 1


def reclaim_for_redrive(
    proposal_id: str, user_id: int, instance_id: str, expected_attempt: int
) -> bool:
    """Atomically take over driving a 'deciding' proposal's recorded decision.

    Compare-and-set on claim_attempt, so of several concurrent recovery
    attempts exactly one wins. The recorded decision is not touched — a
    re-drive can only apply what the human already submitted. Whether a
    re-drive is safe at all (nothing else still driving it) is decided by the
    caller, never by elapsed time; see main.py's /approve.
    """
    with get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE audit_log
            SET claim_instance = ?, claim_attempt = claim_attempt + 1
            WHERE proposal_id = ? AND owner_user_id = ? AND status = 'deciding'
              AND claim_attempt = ?
            """,
            (instance_id, proposal_id, user_id, expected_attempt),
        )
        return cursor.rowcount == 1


def finalize_proposal(
    proposal_id: str,
    decision: str,
    final_city: str | None = None,
    final_start_date: str | None = None,
    final_end_date: str | None = None,
    final_notes: str | None = None,
) -> dict[str, Any]:
    """Apply a claimed decision exactly once: the audit update and (for
    approve/edit) the itinerary insert commit in one transaction.

    Returns {"outcome": ..., "audit": row, "item_id": id|None} where outcome is
      - "finalized": this call did the write;
      - "already_decided": an earlier call did; nothing was written now;
      - "not_claimed": the proposal isn't in 'deciding' for this decision.
    Exactly-once is enforced by the database, not by callers: the conditional
    UPDATE ... WHERE status='deciding', the status triggers, and the unique
    index on itinerary_items.proposal_id.
    """
    if decision not in DECISIONS:
        raise ValueError(f"Unknown decision {decision!r}.")

    with write_transaction() as conn:
        row = conn.execute(
            "SELECT * FROM audit_log WHERE proposal_id = ?", (proposal_id,)
        ).fetchone()
        if row is None:
            return {"outcome": "not_claimed", "audit": None, "item_id": None}
        if row["status"] == "decided":
            item = conn.execute(
                "SELECT id FROM itinerary_items WHERE proposal_id = ?", (proposal_id,)
            ).fetchone()
            return {
                "outcome": "already_decided",
                "audit": dict(row),
                "item_id": item["id"] if item else None,
            }
        if row["status"] != "deciding" or row["claimed_decision"] != decision:
            return {"outcome": "not_claimed", "audit": dict(row), "item_id": None}

        writes_item = decision in ("approve", "edit")
        updated = conn.execute(
            """
            UPDATE audit_log
            SET status = 'decided',
                human_decision = ?,
                final_city = ?,
                final_start_date = ?,
                final_end_date = ?,
                final_notes = ?,
                decided_at = ?
            WHERE proposal_id = ? AND status = 'deciding'
            """,
            (
                HUMAN_DECISION_LABELS[decision],
                final_city if writes_item else None,
                final_start_date if writes_item else None,
                final_end_date if writes_item else None,
                final_notes if writes_item else None,
                _utc_now_iso(),
                proposal_id,
            ),
        )
        if updated.rowcount != 1:  # unreachable under BEGIN IMMEDIATE; fail closed
            raise RuntimeError(f"Proposal {proposal_id} changed state during finalization.")

        item_id = None
        if writes_item:
            item_id = conn.execute(
                """
                INSERT INTO itinerary_items
                    (city, start_date, end_date, notes, created_at, user_id, proposal_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    final_city,
                    final_start_date,
                    final_end_date,
                    final_notes,
                    _utc_now_iso(),
                    row["owner_user_id"],
                    proposal_id,
                ),
            ).lastrowid

        audit = conn.execute(
            "SELECT * FROM audit_log WHERE proposal_id = ?", (proposal_id,)
        ).fetchone()
        return {"outcome": "finalized", "audit": dict(audit), "item_id": item_id}


def list_audit_log(user_id: int, limit: int = 50) -> list[dict[str, Any]]:
    """`user_id`'s proposals, most recent first, capped at `limit` rows.
    Legacy rows (no owner) are never returned."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE owner_user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]
