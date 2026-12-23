"""ModelRouter: walk an ordered pool of (provider, key, model) entries.

For one LLM call the router:

1. asks the :class:`~bot.credibility.CredibilityStore` for the entry order
   (highest effective credibility first, low-scoring entries skipped),
2. for each candidate entry, makes the OpenAI-compatible call with up to
   ``max_attempts`` transient retries (exponential backoff),
3. on failure records the outcome for credibility scoring and moves to the
   next entry - a dead key/provider never blocks the reply for long,
4. on success records ``"success"`` and returns the content.

If every entry fails, ``AllProvidersError`` is raised and the caller sends
its existing fallback text - the customer never sees a raw error.

Failure policy by error category (see ``bot.llm``):

    transient   -> retry same entry (backoff), then fall through
    auth        -> record big hit, fall through (skip-fast on next call)
    bad_request -> fall through ONLY when it's a context/token overflow;
                  a plain 400 stops the chain (all entries fail the same)
    content     -> fall through (another model may answer)
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from .credibility import CredibilityStore
from .llm import (
    AuthLLMError,
    ContentLLMError,
    LLMClient,
    RequestLLMError,
    TransientLLMError,
)
from .modelconfig import ModelEntry, RouterSettings

logger = logging.getLogger(__name__)


class AllProvidersError(RuntimeError):
    """Every entry in the chain failed. Message is user-safe."""


class _EntryClient:
    """One OpenAI-compatible endpoint: (base_url, key, model) + client."""

    def __init__(self, entry: ModelEntry, *, max_tokens: int, temperature: float, timeout: float) -> None:
        self.entry = entry
        self.client = LLMClient(
            api_key=entry.api_key,
            base_url=entry.base_url,
            model=entry.model,
            timeout=timeout,
            max_tokens=max_tokens,
            temperature=temperature,
        )

    def close(self) -> None:
        self.client.close()


class ModelRouter:
    """Ordered failover across provider pools, guided by credibility scores."""

    def __init__(
        self,
        settings: RouterSettings,
        *,
        credibility: CredibilityStore,
        max_tokens: int = 800,
        temperature: float = 0.7,
        timeout: float = 30.0,
    ) -> None:
        self.settings = settings
        self.credibility = credibility
        self._max_attempts = max(1, settings.router_max_attempts)
        self._budget = max(5.0, settings.router_total_budget)

        pools = settings.pools
        self._entries: list[ModelEntry] = (
            [e for pool in pools for e in pool.entries] if pools else []
        )
        # One client per entry (its own key/model), shared across calls.
        self._clients: dict[str, _EntryClient] = {
            e.entry_id: _EntryClient(e, max_tokens=max_tokens, temperature=temperature, timeout=timeout)
            for e in self._entries
        }
        self._round_robin: dict[str, int] = {e.entry_id: 0 for e in self._entries}
        self._rr_counter = 0
        self._rr_lock = threading.Lock()

        if not self._entries:
            logger.warning("[router] no model entries configured - all LLM calls will fail")

    # -- public API ------------------------------------------------------

    def reply(self, system_prompt: str, history: list[dict[str, str]]) -> str:
        """Return one assistant reply, falling over entries on failure."""
        if not self._entries:
            raise AllProvidersError("No model endpoints configured.")

        order = self.credibility.select([e.entry_id for e in self._entries])
        # Deterministic tie-break by key policy (see _tie_break).
        order = self._apply_policy(order)

        deadline = time.monotonic() + self._budget
        last_error = "all entries skipped (credibility below threshold)"
        attempts_log: list[str] = []

        for entry_id, _score in order:
            if time.monotonic() > deadline:
                logger.warning("[router] total budget %.0fs exhausted - stopping chain", self._budget)
                break
            client = self._clients[entry_id]
            entry = client.entry

            # Per-entry transient retries with backoff.
            attempt = 0
            while True:
                attempt += 1
                try:
                    result = client.client.reply(system_prompt, history)
                except TransientLLMError as exc:
                    last_error = f"{entry.label}: {exc}"
                    if attempt < self._max_attempts:
                        delay = 0.5 * (2 ** (attempt - 1))
                        attempts_log.append(f"{entry.label} transient (retry {attempt})")
                        time.sleep(min(delay, 2.0))
                        continue
                    self.credibility.record(entry_id, "transient")
                    attempts_log.append(f"{entry.label} failed ({attempt}x) -> next")
                    logger.warning("[router] %s: transient, giving up entry: %s", entry.label, exc)
                    break
                except AuthLLMError as exc:
                    last_error = f"{entry.label}: {exc}"
                    self.credibility.record(entry_id, "auth")
                    attempts_log.append(f"{entry.label} auth rejected -> next")
                    logger.warning("[router] %s: auth failure: %s", entry.label, exc)
                    break
                except RequestLLMError as exc:
                    last_error = f"{entry.label}: {exc}"
                    if exc.overflow:
                        # Another provider/model may fit the context - fall through.
                        self.credibility.record(entry_id, "transient")
                        attempts_log.append(f"{entry.label} context overflow -> next")
                        logger.warning("[router] %s: context overflow, falling through", entry.label)
                        break
                    # Plain 400: every entry will reject this payload the same way.
                    logger.error("[router] bad request (stopping chain): %s", exc)
                    raise AllProvidersError(f"Bad request to {entry.label}: {exc}") from exc
                except ContentLLMError as exc:
                    last_error = f"{entry.label}: {exc}"
                    self.credibility.record(entry_id, "empty")
                    attempts_log.append(f"{entry.label} empty content -> next")
                    logger.warning("[router] %s: empty content, falling through", entry.label)
                    break

                # Success.
                self.credibility.record(entry_id, "success")
                if attempts_log:
                    logger.info("[router] -> %s via %s (%s)", entry.label, "OK", " | ".join(attempts_log))
                else:
                    logger.info("[router] -> %s OK", entry.label)
                return result

        logger.error("[router] ALL PROVIDERS FAILED. last=%s chain=%s", last_error, " -> ".join(attempts_log) or "(none)")
        raise AllProvidersError(last_error)

    def close(self) -> None:
        for client in self._clients.values():
            client.close()

    # -- internals -------------------------------------------------------

    def _apply_policy(self, order: list[tuple[str, float]]) -> list[tuple[str, float]]:
        """Reorder equal-score candidates per KEY_POLICY.

        round-robin: rotate the tie-group by one position per call so traffic
        spreads across keys. first-healthy/weighted: keep provider-priority
        (config) order inside the tie-group.
        """
        if self.settings.key_policy != "round-robin" or not order:
            return order

        with self._rr_lock:
            # Rotate the highest-score group by one position per call so
            # traffic spreads across equal-scoring keys.
            top_score = order[0][1]
            top_group = [eid for eid, s in order if s == top_score]
            if len(top_group) > 1:
                n = len(top_group)
                start = self._rr_counter % n
                rotated = top_group[start:] + top_group[:start]
                self._rr_counter += 1
                # Rebuild: replace the top-score positions (in original order)
                # with the rotation, keeping all lower-score entries put.
                rotated_set = set(top_group)
                new_order: list[tuple[str, float]] = []
                it = iter(rotated)
                for eid, s in order:
                    if s == top_score and eid in rotated_set:
                        new_order.append((next(it), s))
                    else:
                        new_order.append((eid, s))
                return new_order
        return order

    def _select(self, entry_ids: list[str]) -> list[tuple[str, float]]:
        """Credibility-ordered candidates (public helper for tests/health)."""
        return self.credibility.select(entry_ids)

    # -- structured intent call ------------------------------------------

    #: How many top-credibility entries to try for the cheap intent call
    #: before giving up. The intent call is tiny (small prompt, low
    #: max_tokens, temp=0), so a single dead entry shouldn't cost the
    #: highest-accuracy signal for every subsequent message.
    _CLASSIFY_FAILOVER_DEPTH = 3

    def classify(self, prompt: str, user_text: str) -> dict[str, Any]:
        """Cheap intent classification across the top-N highest-credibility
        entries. A tiny, deterministic call that should not burn the whole
        round-robin chain, but *can* fall over the top few on transient /
        auth failures so a single dead key doesn't silently degrade the
        intent signal for every subsequent message.

        Returns the first successfully parsed JSON object; ``{}`` when no
        entry in the top-N produces a parseable result (e.g. all 401/400 or
        empty). Callers treat ``{}`` as "no LLM intent available" and fall
        back to their safety-net path (router tag + keyword).
        """
        if not self._entries:
            return {}
        order = self.credibility.select([e.entry_id for e in self._entries])
        candidates = [eid for eid, _ in order[: self._CLASSIFY_FAILOVER_DEPTH]]
        for entry_id in candidates:
            entry_client = self._clients.get(entry_id)
            if entry_client is None:
                continue
            result = entry_client.client.classify(prompt, user_text)
            if result:
                return result
        return {}
