"""SQLite-backed persistence for the personal-service bot (Option A).

Two tables:

* ``conversations`` - one row per chat session (the "what happened" facts we
  already know in code, no extra LLM call).
* ``reminders``     - scheduled follow-ups. Anything that fits inside the
  WhatsApp 24-hour window is auto-fired by the reminder loop; anything the
  customer asks to be reminded about *later* is stored here for you to review.

The DB file lives next to the project root (``data/bot.db``) and survives a
bot restart - so a reminder whose due time passed while the bot was down is
still sent on the next boot.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Project-root relative default for the SQLite file.
_DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "bot.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    sender         TEXT NOT NULL,
    summary        TEXT,
    interested     TEXT,
    interested_in  TEXT,
    last_user_msg  TEXT,
    last_bot_reply TEXT,
    synced         INTEGER NOT NULL DEFAULT 0,   -- 0 = not yet in Google Sheets
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_conversations_sender
    ON conversations (sender, created_at);

CREATE TABLE IF NOT EXISTS reminders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sender      TEXT NOT NULL,
    due_at      TEXT NOT NULL,
    message     TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders (status, due_at);

-- Qualification details the bot collects while pitching services.
CREATE TABLE IF NOT EXISTS leads (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    sender        TEXT NOT NULL,          -- phone number
    business_name TEXT,
    interested_in TEXT,                   -- which service(s): bot/leads/faq/booking
    budget        TEXT,
    urgency       TEXT,                   -- e.g. 'asap' / 'this month' / 'just exploring'
    notes         TEXT,
    status        TEXT NOT NULL DEFAULT 'new',  -- new / contacted / closed
    synced        INTEGER NOT NULL DEFAULT 0,    -- 0 = not yet in Google Sheets
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_leads_sender ON leads (sender, created_at);

CREATE TABLE IF NOT EXISTS conversation_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    sender     TEXT NOT NULL,
    role       TEXT NOT NULL,
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_history_sender ON conversation_history (sender, created_at);
"""


class Store:
    """Thread-safe SQLite access for conversations + reminders.

    Uses WAL mode so reads never block the one writer, and a short
    ``busy_timeout`` so concurrent writes wait instead of erroring.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        path = Path(db_path) if db_path else _DEFAULT_DB_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = str(path)

        self._local = threading.local()
        self._lock = threading.Lock()
        # Initialize the schema on the main thread so the file is created here.
        conn = sqlite3.connect(self._path, timeout=5.0)
        try:
            conn.executescript(_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    # -- plumbing -------------------------------------------------------

    def _conn(self) -> sqlite3.Connection:
        """One connection per thread (sqlite3 connections are not shareable)."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                self._path,
                check_same_thread=False,
                timeout=5.0,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # pragma: no cover - best effort
                pass
            self._local.conn = None

    # -- conversations --------------------------------------------------

    def save_conversation(
        self,
        sender: str,
        *,
        summary: str = "",
        interested: str = "",
        interested_in: str = "",
        last_user_msg: str = "",
        last_bot_reply: str = "",
    ) -> int:
        """Record one conversation row. Returns the new id."""
        with self._lock:
            conn = self._conn()
            cur = conn.execute(
                """
                INSERT INTO conversations
                    (sender, summary, interested, interested_in,
                     last_user_msg, last_bot_reply)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    sender,
                    summary,
                    interested,
                    interested_in,
                    last_user_msg,
                    last_bot_reply,
                ),
            )
            conn.commit()
            row_id = int(cur.lastrowid or 0)
        return row_id

    def list_conversations(self, limit: int = 50) -> list[dict[str, Any]]:
        """Most recent conversations first."""
        conn = self._conn()
        rows = conn.execute(
            "SELECT * FROM conversations ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    # -- reminders ------------------------------------------------------

    def add_reminder(
        self,
        sender: str,
        due_at: str,
        message: str = "",
    ) -> int:
        """Store a reminder. ``due_at`` is an ISO-8601 UTC timestamp string."""
        with self._lock:
            conn = self._conn()
            cur = conn.execute(
                "INSERT INTO reminders (sender, due_at, message) VALUES (?, ?, ?)",
                (sender, due_at, message),
            )
            conn.commit()
            row_id = int(cur.lastrowid or 0)
        return row_id

    def due_reminders(self, now: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """All pending reminders whose due time has passed."""
        if now is None:
            now = datetime.utcnow().isoformat(timespec="seconds")
        conn = self._conn()
        rows = conn.execute(
            """
            SELECT * FROM reminders
            WHERE status = 'pending' AND due_at <= ?
            ORDER BY due_at LIMIT ?
            """,
            (now, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def mark_reminder_sent(self, reminder_id: int) -> None:
        with self._lock:
            conn = self._conn()
            conn.execute(
                "UPDATE reminders SET status = 'sent' WHERE id = ?",
                (reminder_id,),
            )
            conn.commit()

    def pending_reminders(self, limit: int = 100) -> list[dict[str, Any]]:
        """All reminders not yet sent - for you to review late follow-ups."""
        conn = self._conn()
        rows = conn.execute(
            "SELECT * FROM reminders WHERE status = 'pending' ORDER BY due_at LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def recent_reminders(self, limit: int = 50) -> list[dict[str, Any]]:
        conn = self._conn()
        rows = conn.execute(
            "SELECT * FROM reminders ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    # -- leads ----------------------------------------------------------

    def save_lead(
        self,
        sender: str,
        *,
        business_name: str = "",
        interested_in: str = "",
        budget: str = "",
        urgency: str = "",
        notes: str = "",
    ) -> int:
        """Record a qualified lead. Returns the new id."""
        with self._lock:
            conn = self._conn()
            cur = conn.execute(
                """
                INSERT INTO leads
                    (sender, business_name, interested_in, budget,
                     urgency, notes)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (sender, business_name, interested_in, budget, urgency, notes),
            )
            conn.commit()
            row_id = int(cur.lastrowid or 0)
        return row_id

    def list_leads(self, limit: int = 50) -> list[dict[str, Any]]:
        """Most recent leads first."""
        conn = self._conn()
        rows = conn.execute(
            "SELECT * FROM leads ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    # -- full history ---------------------------------------------------

    def save_history_message(self, sender: str, role: str, content: str) -> None:
        """Record one turn in the full conversation history."""
        with self._lock:
            conn = self._conn()
            conn.execute(
                "INSERT INTO conversation_history (sender, role, content) VALUES (?, ?, ?)",
                (sender, role, content),
            )
            conn.commit()

    def load_history(self, sender: str, limit: int = 20) -> list[dict[str, str]]:
        """Fetch the last N messages for a sender, oldest first."""
        conn = self._conn()
        rows = conn.execute(
            """
            SELECT role, content FROM (
                SELECT role, content, id FROM conversation_history
                WHERE sender = ?
                ORDER BY id DESC LIMIT ?
            ) ORDER BY id ASC
            """,
            (sender, limit),
        ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in rows]

    def clear_history(self, sender: str) -> None:
        """Wipe the full history for a sender."""
        with self._lock:
            conn = self._conn()
            conn.execute("DELETE FROM conversation_history WHERE sender = ?", (sender,))
            conn.commit()

    # -- sync tracking ----------------------------------------------------

    def unsynced_conversations(self, limit: int = 200) -> list[dict[str, Any]]:
        """Conversations not yet pushed to Google Sheets, oldest first."""
        conn = self._conn()
        rows = conn.execute(
            "SELECT * FROM conversations WHERE synced = 0 ORDER BY id LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def mark_conversations_synced(self, ids: list[int]) -> None:
        """Mark a batch of conversation rows as synced."""
        if not ids:
            return
        with self._lock:
            conn = self._conn()
            placeholders = ",".join("?" * len(ids))
            conn.execute(
                f"UPDATE conversations SET synced = 1 WHERE id IN ({placeholders})",
                ids,
            )
            conn.commit()

    def unsynced_leads(self, limit: int = 200) -> list[dict[str, Any]]:
        """Leads not yet pushed to Google Sheets, oldest first."""
        conn = self._conn()
        rows = conn.execute(
            "SELECT * FROM leads WHERE synced = 0 ORDER BY id LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def mark_lead_synced(self, lead_id: int) -> None:
        with self._lock:
            conn = self._conn()
            conn.execute("UPDATE leads SET synced = 1 WHERE id = ?", (lead_id,))
            conn.commit()

    def mark_leads_synced(self, ids: list[int]) -> None:
        """Mark a batch of leads as synced in one statement."""
        if not ids:
            return
        with self._lock:
            conn = self._conn()
            placeholders = ",".join("?" * len(ids))
            conn.execute(
                f"UPDATE leads SET synced = 1 WHERE id IN ({placeholders})",
                ids,
            )
            conn.commit()

    # -- conversation history (for lazy-loading) ------------------------

    def save_message(self, sender: str, role: str, content: str) -> None:
        """Persist one message to the conversation_history table."""
        with self._lock:
            conn = self._conn()
            conn.execute(
                "INSERT INTO conversation_history (sender, role, content) VALUES (?, ?, ?)",
                (sender, role, content),
            )
            conn.commit()

    def load_history(self, sender: str, limit: int = 20) -> list[dict[str, str]]:
        """Load the last N messages for a sender, oldest first."""
        conn = self._conn()
        rows = conn.execute(
            """
            SELECT role, content FROM conversation_history
            WHERE sender = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (sender, limit),
        ).fetchall()
        return [
            {"role": row["role"], "content": row["content"]}
            for row in reversed(rows)
        ]


def reminder_loop(
    store: Store,
    send_fn,
    *,
    interval: float = 30.0,
    stop_event: threading.Event | None = None,
    max_age_hours: float = 24.0,
) -> None:
    """Background worker: fire due reminders inside the WhatsApp window.

    Only reminders whose due time is within ``max_age_hours`` (default 24h)
    of *now* are auto-sent - WhatsApp only allows business-initiated messages
    inside the 24-hour customer window. Anything older stays ``pending`` so
    you can review it via /reminders and send it manually (or later via a
    pre-approved template).

    ``send_fn(phone, text)`` is called for each eligible reminder, then the
    reminder is marked ``sent`` so it is never fired twice.
    """
    while not (stop_event and stop_event.is_set()):
        try:
            now = datetime.utcnow()
            cutoff = now + timedelta(hours=max_age_hours)
            due = store.due_reminders(now.isoformat(timespec="seconds"))
            for row in due:
                # Parse the stored due_at; only fire if it's not past the window.
                try:
                    due_dt = datetime.fromisoformat(row["due_at"])
                except ValueError:
                    continue
                if due_dt > cutoff:
                    # Outside the auto-fire window: leave pending for review.
                    continue
                try:
                    send_fn(row["sender"], row.get("message") or "Reminder")
                    store.mark_reminder_sent(row["id"])
                    logger.info(
                        "[reminder] fired id=%s to %s", row["id"], row["sender"]
                    )
                except Exception as exc:  # pragma: no cover - keep the loop alive
                    logger.warning(
                        "[reminder] failed to send id=%s to %s: %s",
                        row["id"],
                        row["sender"],
                        exc,
                    )
                    break
        except Exception as exc:  # pragma: no cover - keep the loop alive
            logger.error("[reminder] loop error: %s", exc)
        time.sleep(interval)


def within_24h(due_at: str) -> bool:
    """True when ``due_at`` (ISO-8601 UTC) is within 24 hours from now."""
    try:
        when = datetime.fromisoformat(due_at)
    except ValueError:
        return False
    now = datetime.utcnow()
    return (when - now) <= timedelta(hours=24) and (when - now) >= timedelta(0, seconds=-60)
