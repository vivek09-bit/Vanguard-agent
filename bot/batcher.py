"""Per-sender message batching (debounce / coalescing).

When a customer fires off several WhatsApp messages back-to-back ("hi",
"are you free?", "let's go on a trip"), the bot should answer **once**
with a single reply that covers all of them - not three separate replies.

:class:`MessageBatcher` buffers the texts for each sender and, after a short
"quiet period" during which no more messages from that sender arrive,
hands the whole batch to a single callback. If more messages keep arriving,
the flush is deferred so the final batch always contains everything the
user typed before they paused.

Threading model: each batcher runs its own flush timer per sender, guarded
by a lock. The callback (``_respond``) is invoked on a short-lived worker
thread so a slow LLM call never blocks the next message's enqueue.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable

logger = logging.getLogger(__name__)


class MessageBatcher:
    """Coalesce rapid same-sender messages into one batched reply.

    Parameters
    ----------
    flush_callback:
        Called as ``flush_callback(sender, texts)`` where ``texts`` is the
        list of raw (already-extracted) message bodies, oldest first, that
        arrived in the current batch. The callback is responsible for doing
        the LLM work and sending exactly one reply.
    quiet_seconds:
        How long to wait for the sender to stop typing before flushing.
        A new message from the same sender resets the timer, so the batch
        keeps growing until there's a pause of at least this length.
    max_batch:
        Safety cap: flush immediately once this many messages are queued,
        even if the sender is still typing (prevents unbounded growth on a
        very talkative user).
    max_wait_seconds:
        Absolute cap: flush once the oldest queued message is this old, so
        a trickle of messages can't hold a reply hostage indefinitely.
        Disabled (``0``) to rely only on the quiet period + batch cap.
    """

    def __init__(
        self,
        flush_callback: Callable[[str, list[str]], Any],
        *,
        quiet_seconds: float = 4.0,
        max_batch: int = 10,
        max_wait_seconds: float = 30.0,
    ) -> None:
        self._flush = flush_callback
        self._quiet = max(0.5, quiet_seconds)
        self._max_batch = max(1, max_batch)
        self._max_wait = max(0.0, max_wait_seconds)

        # sender -> {"texts": [str, ...], "first_at": float, "timer": Timer|None}
        self._buffers: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def enqueue(self, sender: str, text: str | None) -> None:
        """Add one message to ``sender``'s buffer and (re)arm the flush timer.

        ``text`` may be ``None`` (a media / unsupported message). It is kept
        in the batch so the callback can acknowledge it (e.g. the "I can
        only read text" note) instead of being silently dropped.
        """
        import time as _time

        now = _time.time()
        with self._lock:
            entry = self._buffers.get(sender)
            if entry is None:
                entry = {"texts": [], "first_at": now, "timer": None}
                self._buffers[sender] = entry

            entry["texts"].append(text if text is not None else "")

            # Cancel any pending flush; we're extending the batch.
            if entry["timer"] is not None:
                entry["timer"].cancel()
                entry["timer"] = None

            # Decide the delay for the next flush.
            delay = self._quiet
            if self._max_wait and (now - entry["first_at"]) + self._quiet > self._max_wait:
                # Don't let the quiet timer push us past the absolute cap.
                delay = max(0.0, self._max_wait - (now - entry["first_at"]))

            # Batch cap -> flush now (no delay).
            if len(entry["texts"]) >= self._max_batch:
                delay = 0.0

            timer = threading.Timer(delay, self._fire, args=(sender,))
            timer.daemon = True
            entry["timer"] = timer
            timer.start()

            if len(entry["texts"]) > 1:
                logger.info(
                    "[batch] %s queued %d message(s) (delay=%.1fs)",
                    sender,
                    len(entry["texts"]),
                    delay,
                )

    def _fire(self, sender: str) -> None:
        """Timer callback: pop this sender's batch and run the flush on a thread."""
        with self._lock:
            entry = self._buffers.pop(sender, None)
            if entry is None:
                return
            # Make sure the timer that fired is the current one (avoid double-fire).
            entry["timer"] = None
            texts = entry["texts"]

        logger.info("[batch] %s flushing %d message(s)", sender, len(texts))
        worker = threading.Thread(
            target=self._run_flush,
            args=(sender, texts),
            name=f"batch-flush-{sender}",
            daemon=True,
        )
        worker.start()

    def _run_flush(self, sender: str, texts: list[str]) -> None:
        """Invoke the flush callback, swallowing errors so the bot stays alive."""
        try:
            self._flush(sender, texts)
        except Exception:
            logger.exception("[batch] flush callback failed for %s", sender)
