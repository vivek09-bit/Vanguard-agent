"""OpenAI-compatible LLM client (DeepSeek direct or a local OmniRoute router).

The bot talks to any OpenAI-compatible endpoint. When the ``openai`` SDK is
available it uses it; otherwise it falls back to a plain ``requests`` call
against ``/chat/completions``. Tool calling is optional.
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)


class LLMError(RuntimeError):
    """Base error for all model failures (message is user-safe to log).

    Subclasses carry a ``category`` the ModelRouter uses to decide whether
    to retry the same entry, fall through to the next entry/provider, or
    stop the chain entirely:

    - ``transient``  - 429 / 5xx / timeout / network: retry, then fall through
    - ``auth``       - 401 / 403: big credibility hit, fall through (skip-fast)
    - ``bad_request``- 400: fall through ONLY when it's a context/token overflow
    - ``content``    - empty / unparseable response: fall through
    """

    category: str = "transient"

    def __init__(self, message: str, *, category: str | None = None) -> None:
        super().__init__(message)
        if category:
            self.category = category


class TransientLLMError(LLMError):
    """429 / 5xx / timeout / network reset - retry this entry, then fall through."""

    category = "transient"


class AuthLLMError(LLMError):
    """401 / 403 - the key is bad or quota-exhausted at the auth layer."""

    category = "auth"


class RequestLLMError(LLMError):
    """400 bad request. ``overflow=True`` means context/token limit (fall through)."""

    category = "bad_request"

    def __init__(self, message: str, *, overflow: bool = False) -> None:
        super().__init__(message, category="bad_request")
        self.overflow = overflow


class ContentLLMError(LLMError):
    """The endpoint answered but gave no usable content."""

    category = "content"


class LLMClient:
    """Turns a conversation history into a single assistant reply.

    Works with any OpenAI-compatible ``/chat/completions`` endpoint - DeepSeek
    directly, or a local OmniRoute router.
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        timeout: float = 30.0,
        max_tokens: int = 800,
        temperature: float = 0.7,
        **_unused: Any,
    ) -> None:
        import requests

        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.timeout = timeout

        self._session = requests.Session()
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

    def close(self) -> None:
        """Release the underlying connection pool."""
        self._session.close()

    # -- public API ------------------------------------------------------

    def reply(self, system_prompt: str, history: list[dict[str, str]]) -> str:
        """Return the assistant's answer for ``history`` (ending with the user turn).

        Raises:
            LLMError: for any API, network or shape problem. The message is safe
                to log but not to forward verbatim to the end user.
        """
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        messages.extend(history)

        payload = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "stream": False,
        }
        return self._complete(payload)

    # -- internals -------------------------------------------------------

    def _complete(self, payload: dict[str, Any]) -> str:
        import requests

        try:
            response = self._session.post(
                self._url,
                json=payload,
                headers=self._headers,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise TransientLLMError(f"Could not reach the model endpoint: {exc}") from exc

        if not response.ok:
            status = response.status_code
            snippet = response.text[:300]
            if status in (401, 403):
                raise AuthLLMError(f"Model endpoint rejected auth (HTTP {status}): {snippet}")
            if status == 400:
                overflow = any(
                    marker in snippet.lower()
                    for marker in ("context", "token", "too long", "maximum", "exceed")
                )
                raise RequestLLMError(
                    f"Model endpoint rejected request (HTTP 400): {snippet}",
                    overflow=overflow,
                )
            raise TransientLLMError(f"Model endpoint returned HTTP {status}: {snippet}")

        try:
            data = response.json()
        except ValueError as exc:
            raise ContentLLMError("Model endpoint returned non-JSON.") from exc

        try:
            choice = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ContentLLMError(
                f"Unexpected model response shape: {json.dumps(data)[:300]}"
            ) from exc

        content = (choice.get("content") or "").strip()
        if not content:
            raise ContentLLMError("Model returned an empty reply.")
        return content

    # -- structured / intent calls ---------------------------------------

    def complete(self, payload: dict[str, Any]) -> str:
        """Run a raw payload and return the assistant text (no error mapping beyond
        the standard ``_complete`` behaviour). Exposed so callers can send
        custom payloads (e.g. a low-temperature JSON-classification request).
        """
        return self._complete(payload)

    def classify(self, prompt: str, user_text: str, *, max_tokens: int = 120) -> dict[str, Any]:
        """A cheap, deterministic JSON-only intent call.

        Sends a two-message request (``prompt`` as system, ``user_text`` as user)
        at temperature 0 and returns the parsed JSON object. Any failure - bad
        endpoint, non-JSON, or unparseable - returns ``{}`` so the caller can
        fall back to its keyword path without crashing the reply.
        """
        payload = {
            "model": self.model,
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "stream": False,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": user_text},
            ],
        }
        try:
            raw = self._complete(payload)
        except LLMError:
            return {}
        return self._parse_json_object(raw)

    @staticmethod
    def _parse_json_object(raw: str) -> dict[str, Any]:
        """Best-effort parse of a JSON object that may be wrapped in prose or a
        ```json fence. Returns ``{}`` when nothing parseable is found."""
        text = (raw or "").strip()
        if not text:
            return {}
        # Fast path: the whole reply is the object.
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            pass
        # Slow path: pull the first {...} block out of surrounding text.
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(text[start : end + 1])
                return parsed if isinstance(parsed, dict) else {}
            except ValueError:
                return {}
        return {}
