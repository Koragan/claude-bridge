"""
Sqlite-backed request queue. The database file lives on a shared volume
(./data on the host, bind-mounted at /data in the brain container) so the
native host-side executor (agent/executor.py) can poll the exact same
database the containerized services write to.
"""
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DB_PATH = os.environ.get("CLAUDE_BRIDGE_DB_PATH", "/data/queue.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id            TEXT PRIMARY KEY,
    action        TEXT NOT NULL,
    summary       TEXT NOT NULL,
    detail        TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    created_at    REAL NOT NULL,
    expires_at    REAL NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending',
    decided_at    REAL,
    output        TEXT,
    error         TEXT
);
"""

# Columns added after the initial release. Each is (name, ddl-type-and-default).
# Applied idempotently in init_db() via PRAGMA table_info, since ALTER TABLE
# ADD COLUMN has no IF NOT EXISTS form and the db already has live rows.
MIGRATIONS = [
    ("path", "TEXT NOT NULL DEFAULT ''"),
    ("timeout_seconds", "INTEGER"),
    ("window_name", "TEXT NOT NULL DEFAULT ''"),
]


@contextmanager
def _conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with _conn() as conn:
        conn.execute(SCHEMA)
        existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(requests)")}
        for col_name, ddl in MIGRATIONS:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE requests ADD COLUMN {col_name} {ddl}")
    # The brain container and the native host-side executor are different
    # users (different UIDs entirely) sharing one bind-mounted file --
    # whichever side creates it first would otherwise leave it readable
    # but not writable by the other.
    try:
        os.chmod(DB_PATH, 0o666)
    except OSError:
        pass


def insert_request(req) -> None:
    with _conn() as conn:
        conn.execute(
            "INSERT INTO requests (id, action, summary, detail, path, window_name, timeout_seconds, "
            "content_hash, created_at, expires_at, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
            (req.id, req.action, req.summary, req.detail, req.path, req.window_name, req.timeout_seconds,
             req.content_hash, req.created_at, req.expires_at),
        )


def get_request(request_id: str):
    with _conn() as conn:
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
        return dict(row) if row else None


def list_pending():
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM requests WHERE status IN ('pending', 'awaiting_totp') ORDER BY created_at"
        ).fetchall()
        return [dict(r) for r in rows]


def decide(request_id: str, approved: bool, content_hash: str) -> bool:
    """
    Mark a request approved/denied/awaiting_totp, but only if the supplied
    content_hash matches exactly what was stored at creation time. This is
    what prevents an approval meant for one request being replayed against
    another.

    exec_sudo requests that are approved move to 'awaiting_totp' instead of
    'approved' directly -- the executor will not run anything in that state
    until a matching TOTP code is separately submitted.
    """
    with _conn() as conn:
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
        if not row:
            return False
        if row["content_hash"] != content_hash:
            return False
        if row["status"] != "pending":
            return False
        if time.time() > row["expires_at"]:
            conn.execute("UPDATE requests SET status='expired' WHERE id=?", (request_id,))
            return False

        if not approved:
            conn.execute(
                "UPDATE requests SET status='denied', decided_at=? WHERE id=?",
                (time.time(), request_id),
            )
            return True

        next_status = "awaiting_totp" if row["action"] == "exec_sudo" else "approved"
        conn.execute(
            "UPDATE requests SET status=?, decided_at=? WHERE id=?",
            (next_status, time.time(), request_id),
        )
        return True


def confirm_totp(request_id: str, content_hash: str) -> bool:
    """
    Second-factor step for exec_sudo requests only. Moves a request from
    'awaiting_totp' to 'approved'. The caller (executor's sudo path) is
    responsible for actually checking the TOTP code before calling this --
    this function only enforces state + hash correctness.
    """
    with _conn() as conn:
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
        if not row:
            return False
        if row["content_hash"] != content_hash:
            return False
        if row["status"] != "awaiting_totp":
            return False
        if time.time() > row["expires_at"]:
            conn.execute("UPDATE requests SET status='expired' WHERE id=?", (request_id,))
            return False
        conn.execute("UPDATE requests SET status='approved' WHERE id=?", (request_id,))
        return True


def cancel(request_id: str) -> bool:
    """
    Lets the MCP client withdraw its own not-yet-executed request (pending
    or awaiting_totp only). Unlike decide()/confirm_totp(), this doesn't
    require a content_hash: cancelling can only move a request further
    from execution, never closer to it, so there's no approval-replay risk
    to guard against here.
    """
    with _conn() as conn:
        row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
        if not row:
            return False
        if row["status"] not in ("pending", "awaiting_totp"):
            return False
        conn.execute(
            "UPDATE requests SET status='cancelled', decided_at=? WHERE id=?",
            (time.time(), request_id),
        )
        return True


def set_result(request_id: str, output: str = None, error: str = None):
    with _conn() as conn:
        conn.execute(
            "UPDATE requests SET output=?, error=? WHERE id=?",
            (output, error, request_id),
        )


def expire_stale():
    with _conn() as conn:
        conn.execute(
            "UPDATE requests SET status='expired' WHERE status IN ('pending', 'awaiting_totp') AND expires_at < ?",
            (time.time(),),
        )


def list_approved_unexecuted():
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM requests WHERE status = 'approved'").fetchall()
        return [dict(r) for r in rows]


def list_awaiting_totp():
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM requests WHERE status = 'awaiting_totp'").fetchall()
        return [dict(r) for r in rows]


def mark_executed(request_id: str, output: str = None, error: str = None):
    with _conn() as conn:
        conn.execute(
            "UPDATE requests SET status='executed', output=?, error=? WHERE id=?",
            (output, error, request_id),
        )
