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
    """Raised when the model could not produce a reply (message is user-safe)."""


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
            raise LLMError(f"Could not reach the model endpoint: {exc}") from exc

        if not response.ok:
            raise LLMError(f"Model endpoint returned HTTP {response.status_code}: {response.text[:300]}")

        try:
            data = response.json()
        except ValueError as exc:
            raise LLMError("Model endpoint returned non-JSON.") from exc

        try:
            choice = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"Unexpected model response shape: {json.dumps(data)[:300]}") from exc

        content = (choice.get("content") or "").strip()
        if not content:
            raise LLMError("Model returned an empty reply.")
        return content
