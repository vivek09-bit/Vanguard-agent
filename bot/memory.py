"""In-memory conversation history and webhook de-duplication.

Everything here lives in this process, so restarting the bot forgets every
conversation. If you need persistence (or more than one worker) swap
`ConversationStore` for a Redis/SQLite-backed implementation - the interface
is deliberately tiny.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Iterable, TYPE_CHECKING

if TYPE_CHECKING:
    from .store import Store

Message = dict[str, str]


class ConversationStore:
    """Bounded, expiring, per-chat message history.

    Each chat keeps at most ``max_messages`` entries (user + assistant turns
    combined) and idle chats are dropped after ``ttl_seconds``. The least
    recently used chat is evicted once ``max_conversations`` is reached, which
    keeps memory flat even under abusive traffic.
    """

    def __init__(
        self,
        store: Store,
        *,
        max_messages: int = 20,
        ttl_seconds: int = 3 * 60 * 60,
        max_conversations: int = 1000,
    ) -> None:
        self.store = store
        self.max_messages = max(2, max_messages)
        self.ttl_seconds = max(0, ttl_seconds)
        self.max_conversations = max(1, max_conversations)
        self._chats: OrderedDict[str, tuple[float, list[Message]]] = OrderedDict()
        # Per-chat detected reply language (e.g. "Hinglish", "Hindi", "English").
        # Survives history trimming; cleared on reset, forgotten on restart.
        self._languages: dict[str, str] = {}
        self._lock = threading.Lock()

    def history(self, chat_id: str) -> list[Message]:
        """Return a copy of the stored history for ``chat_id`` (oldest first)."""
        with self._lock:
            self._purge()
            if chat_id not in self._chats:
                # Lazy load from DB
                history = self.store.load_history(chat_id, limit=self.max_messages)
                self._chats[chat_id] = (time.time(), history)

            entry = self._chats.get(chat_id)
            if entry is None:
                return []
            self._chats.move_to_end(chat_id)
            return [dict(message) for message in entry[1]]

    def append(self, chat_id: str, role: str, content: str) -> None:
        """Append one message, trimming the oldest turn when the limit is hit."""
        self.extend(chat_id, [{"role": role, "content": content}])

    def extend(self, chat_id: str, messages: Iterable[Message]) -> None:
        """Append several messages atomically."""
        new_messages = [dict(message) for message in messages]
        if not new_messages:
            return
        with self._lock:
            self._purge()
            _, history = self._chats.get(chat_id, (0.0, []))
            history.extend(new_messages)
            
            # Persist to DB
            for msg in new_messages:
                self.store.save_message(chat_id, msg["role"], msg["content"])

            # Trim in whole turns so a "user" message is never orphaned from its reply.
            while len(history) > self.max_messages:
                history.pop(0)
            if history and history[0].get("role") == "assistant":
                history.pop(0)
            self._chats[chat_id] = (time.time(), history)
            self._chats.move_to_end(chat_id)
            while len(self._chats) > self.max_conversations:
                self._chats.popitem(last=False)

            # Persist to DB
            for msg in new_messages:
                self.store.save_history_message(chat_id, msg["role"], msg["content"])

    def clear(self, chat_id: str) -> None:
        """Forget a single conversation (and its detected language)."""
        with self._lock:
            self._chats.pop(chat_id, None)
            self._languages.pop(chat_id, None)
            self.store.clear_history(chat_id)

    def set_language(self, chat_id: str, language: str) -> None:
        """Store the detected reply language for ``chat_id`` (e.g. 'Hinglish')."""
        value = (language or "").strip()
        if not value:
            return
        with self._lock:
            self._languages[chat_id] = value

    def get_language(self, chat_id: str) -> str:
        """Return the stored reply language for ``chat_id``, or '' if unset."""
        with self._lock:
            return self._languages.get(chat_id, "")

    def stats(self) -> dict[str, int]:
        """Small snapshot for the /health endpoint."""
        with self._lock:
            return {
                "conversations": len(self._chats),
                "messages": sum(len(history) for _, history in self._chats.values()),
            }

    def _purge(self) -> None:
        """Drop idle chats. Caller must hold the lock."""
        if self.ttl_seconds <= 0:
            return
        cutoff = time.time() - self.ttl_seconds
        stale = [chat_id for chat_id, (seen_at, _) in self._chats.items() if seen_at < cutoff]
        for chat_id in stale:
            del self._chats[chat_id]


class SeenMessages:
    """Remembers handled message ids so WhatsApp's retries are not answered twice."""

    def __init__(self, *, ttl_seconds: int = 10 * 60, max_entries: int = 5000) -> None:
        self.ttl_seconds = max(1, ttl_seconds)
        self.max_entries = max(1, max_entries)
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def first_seen(self, message_id: str) -> bool:
        """Record ``message_id``; return ``True`` only the first time we see it."""
        now = time.time()
        with self._lock:
            cutoff = now - self.ttl_seconds
            while self._seen:
                _, seen_at = next(iter(self._seen.items()))
                if seen_at >= cutoff:
                    break
                self._seen.popitem(last=False)

            if message_id in self._seen:
                self._seen.move_to_end(message_id)
                return False

            self._seen[message_id] = now
            while len(self._seen) > self.max_entries:
                self._seen.popitem(last=False)
            return True
