"""Persistent per-entry credibility scores for the model router.

One row per (provider, key, model) entry in SQLite (``data/bot.db``), so
scores survive restarts. The score (0-100) is *soft* circuit state:

- success bumps it by ``gain`` (capped at 100);
- a transient / 429 / empty failure drops it by ``transient_hit``;
- an auth (401/403) failure drops it by ``auth_hit``;
- entries scoring below ``skip_threshold`` are excluded from routing -
  "don't request a model that is frequently failing".

Self-heal after 24h (two mechanisms, both applied on read):
- (a) continuous decay: the *effective* score relaxes back toward 100 over
  ``reset_after_hours`` since the last event, so an overnight outage is
  fully recovered by the next day with no manual reset;
- (b) hard reset cap: if the last failure is older than the window, the
  stored score is snapped back to 100 once (written back to the DB).

The store is thread-safe (one connection per thread, same pattern as
``bot.store.Store``).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_credibility (
    entry_id      TEXT PRIMARY KEY,
    score         REAL NOT NULL DEFAULT 100,
    last_event_at TEXT NOT NULL,
    last_reset_at TEXT,
    updated_at    TEXT NOT NULL
);
"""


class CredibilityStore:
    """SQLite-backed credibility scores for model-router entries."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        gain: int = 5,
        transient_hit: int = 30,
        auth_hit: int = 80,
        skip_threshold: int = 20,
        reset_after_hours: int = 24,
    ) -> None:
        self.gain = max(0, gain)
        self.transient_hit = max(0, transient_hit)
        self.auth_hit = max(0, auth_hit)
        self.skip_threshold = max(0, min(100, skip_threshold))
        self.reset_after_hours = max(1, reset_after_hours)

        self._path = str(db_path)
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._lock = threading.Lock()
        # Schema init uses a throwaway connection so the per-thread
        # cached connections (stored in _local) are left open for later
        # use. Caching-then-closing in __init__ would leave a closed conn
        # on the init thread, breaking any later _conn() call on that
        # thread with "Cannot operate on a closed database".
        init_conn = sqlite3.connect(self._path, check_same_thread=False, timeout=5.0)
        try:
            init_conn.executescript(_SCHEMA)
            init_conn.commit()
        finally:
            init_conn.close()

    # -- plumbing -------------------------------------------------------

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self._path, check_same_thread=False, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._local.conn = conn
        return conn

    # -- scoring -------------------------------------------------------

    def record(self, entry_id: str, outcome: str) -> None:
        """Apply one LLM-call outcome to the entry's stored score.

        ``outcome`` is one of ``"success" | "transient" | "auth" | "empty"``.
        Never raises - a persistence hiccup must not break the reply.
        """
        now_iso = datetime.utcnow().isoformat(timespec="seconds")
        try:
            with self._lock:
                conn = self._conn()
                row = conn.execute(
                    "SELECT score FROM provider_credibility WHERE entry_id = ?",
                    (entry_id,),
                ).fetchone()
                base = float(row["score"]) if row else 100.0

                if outcome == "success":
                    new = min(100.0, base + self.gain)
                elif outcome == "auth":
                    new = max(0.0, base - self.auth_hit)
                else:  # transient / empty
                    new = max(0.0, base - self.transient_hit)

                conn.execute(
                    """
                    INSERT INTO provider_credibility
                        (entry_id, score, last_event_at, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(entry_id) DO UPDATE SET
                        score = excluded.score,
                        last_event_at = excluded.last_event_at,
                        updated_at = excluded.updated_at
                    """,
                    (entry_id, new, now_iso, now_iso),
                )
                conn.commit()
                logger.debug(
                    "[cred] %s: %s -> %.0f (outcome=%s)", entry_id, base, new, outcome
                )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("[cred] failed to record %s: %s", entry_id, exc)

    def effective_score(self, entry_id: str) -> float:
        """Score after 24h decay (and hard-reset-if-stale), in [0, 100]."""
        conn = self._conn()
        row = conn.execute(
            "SELECT score, last_event_at FROM provider_credibility WHERE entry_id = ?",
            (entry_id,),
        ).fetchone()
        stored = float(row["score"]) if row else 100.0
        if row is None:
            return 100.0

        last_event = _parse_iso(row["last_event_at"]) or datetime.utcnow()
        age_hours = (datetime.utcnow() - last_event).total_seconds() / 3600.0
        if age_hours <= 0:
            return stored

        # (b) hard reset cap: failures older than the window reset to full.
        if age_hours >= self.reset_after_hours:
            effective = 100.0
            if stored != 100.0:
                with self._lock:
                    now_iso = datetime.utcnow().isoformat(timespec="seconds")
                    conn.execute(
                        """
                        UPDATE provider_credibility
                        SET score = 100.0, last_reset_at = ?, updated_at = ?
                        WHERE entry_id = ?
                        """,
                        (now_iso, now_iso, entry_id),
                    )
                    conn.commit()
                logger.info("[cred] %s: stale failure - score reset to 100", entry_id)
        else:
            # (a) continuous decay toward 100 across the window.
            fraction = min(1.0, age_hours / float(self.reset_after_hours))
            effective = stored + (100.0 - stored) * fraction
        return max(0.0, min(100.0, effective))

    def select(self, entry_ids: list[str]) -> list[tuple[str, float]]:
        """Entry ids ordered by effective score (desc), skipping below threshold.

        Entries with no row yet score 100. If *every* entry is below the
        threshold we still return them all (ordered) - a slow failure is
        better than no answer.
        """
        scored = [(eid, self.effective_score(eid)) for eid in entry_ids]
        eligible = [s for s in scored if s[1] >= self.skip_threshold]
        ordered = eligible if eligible else scored
        ordered.sort(key=lambda pair: pair[1], reverse=True)
        return ordered

    def snapshot(self) -> dict[str, dict[str, float | str]]:
        """Per-entry state for /health (stored score, effective score, last event)."""
        conn = self._conn()
        rows = conn.execute(
            "SELECT entry_id, score, last_event_at FROM provider_credibility"
        ).fetchall()
        out: dict[str, dict[str, float | str]] = {}
        for row in rows:
            out[row["entry_id"]] = {
                "stored_score": float(row["score"]),
                "effective_score": round(self.effective_score(row["entry_id"]), 1),
                "last_event_at": row["last_event_at"],
            }
        return out


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def now_ts() -> float:
    """Small helper so callers/tests share one clock."""
    return time.time()
