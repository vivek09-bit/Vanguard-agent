"""YCloud WhatsApp client.

Sends WhatsApp messages through YCloud's JSON API:

- Base URL: ``https://api.ycloud.com``
- Auth header: ``X-API-Key: <YCLOUD_API_KEY>``
- Body (JSON): ``{"from": "+91...", "to": "+91...", "type": "text",
  "text": {"body": "..."}}``

The ``from``/``to``/``text.body`` field names mirror YCloud's inbound
webhook shape.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)

#: WhatsApp rejects text bodies longer than this.
MAX_TEXT_LENGTH = 4096

#: Long answers are sent as one WhatsApp message per paragraph so a wall of
#: text never reaches the phone in a single bubble (mobile readability).
_SPLIT_PARAGRAPH_LIMIT = 250

#: Status codes that are worth retrying.
_RETRY_STATUS = {429, 500, 502, 503, 504}


class YCloudError(RuntimeError):
    """Raised when the YCloud API rejects a request."""


def split_text(text: str, limit: int = MAX_TEXT_LENGTH) -> list[str]:
    """Break ``text`` into chunks of at most ``limit`` characters.

    Splits on paragraph, then line, then word boundaries so a message is never
    cut in the middle of a word.
    """
    remaining = text.strip()
    if not remaining:
        return []

    chunks: list[str] = []
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n\n")
        if cut < limit // 2:
            cut = window.rfind("\n")
        if cut < limit // 2:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = limit  # no boundary in sight: hard cut
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()

    if remaining:
        chunks.append(remaining)
    return chunks


def to_messages(text: str) -> list[str]:
    """Break a reply into one WhatsApp message per paragraph.

    The reply is first hard-split on the API limit (``split_text``), then each
    part is broken into paragraphs at ``\\n\\n`` (falling back to single
    ``\\n`` when there are none). Consecutive paragraphs are packed into one
    WhatsApp message until that message would exceed
    ``_SPLIT_PARAGRAPH_LIMIT`` characters, so a big section like pricing
    lands as a few tidy messages instead of one scroll.

    Used by :meth:`YCloudClient.send_text` so callers never need to split
    answers themselves.
    """
    parts = split_text(text, MAX_TEXT_LENGTH)
    if not parts:
        return []

    messages: list[str] = []
    for part in parts:
        # Prefer double-newline paragraphs; fall back to single lines.
        paragraphs = [p.strip() for p in part.split("\n\n") if p.strip()]
        if len(paragraphs) <= 1:
            paragraphs = [ln for ln in part.split("\n") if ln.strip()]

        # Pack consecutive paragraphs into one message until adding the next
        # would make it a wall of text.
        buf: list[str] = []
        length = 0
        for para in paragraphs:
            if buf:
                # Would adding this paragraph (plus its separator) overflow?
                if length + 2 + len(para) > _SPLIT_PARAGRAPH_LIMIT:
                    messages.append("\n\n".join(buf))
                    buf, length = [], 0
                else:
                    buf.append(para)
                    length += 2 + len(para)
            else:
                buf.append(para)
                length = len(para)
        if buf:
            messages.append("\n\n".join(buf))
    return [m for m in messages if m]


def _normalize_phone(phone: str) -> str:
    """Ensure a WhatsApp number is in ``+<digits>`` form for YCloud."""
    digits = str(phone).lstrip("+").strip()
    return f"+{digits}"


def _describe(response: requests.Response) -> str:
    """Turn a YCloud error response into something readable in the logs."""
    try:
        data = response.json()
    except ValueError:
        return f"HTTP {response.status_code}: {response.text[:300]}"

    if isinstance(data, dict):
        parts = [f"HTTP {response.status_code}"]
        error = data.get("error")
        if isinstance(error, dict):
            if error.get("code"):
                parts.append(f"code {error['code']}")
            if error.get("message"):
                parts.append(str(error["message"]))
            if error.get("target"):
                parts.append(f"target {error['target']}")
            if error.get("requestId"):
                parts.append(f"requestId {error['requestId']}")
            if len(parts) > 1:
                return " - ".join(parts)
        if data.get("message"):
            parts.append(str(data["message"]))
        if len(parts) > 1:
            return " - ".join(parts)

    return f"HTTP {response.status_code}: {response.text[:300]}"


class YCloudClient:
    """Sends messages through YCloud's WhatsApp API, with retries on transient errors."""

    def __init__(
        self,
        *,
        api_key: str,
        from_number: str,
        base_url: str = "https://api.ycloud.com",
        send_path: str = "/v2/whatsapp/messages",
        timeout: float = 30.0,
        max_attempts: int = 3,
        **_unused: Any,
    ) -> None:
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self._url = f"{base_url.rstrip('/')}{send_path}"
        self._from = _normalize_phone(from_number)

        self._session = requests.Session()
        headers = {
            "X-API-Key": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        self._session.headers.update(headers)

    def close(self) -> None:
        """Release the underlying connection pool."""
        self._session.close()

    # -- public API ------------------------------------------------------

    def send_text(self, to: str, body: str, *, preview_url: bool = False) -> None:
        """Send ``body`` to the WhatsApp number ``to``.

        Long replies are split - first on the API limit, then one message per
        paragraph - so a big answer lands as a few tidy bubbles.
        """
        chunks = to_messages(body)
        if not chunks:
            return

        recipient = _normalize_phone(to)
        if len(chunks) > 1:
            logger.info(
                "[ycloud] reply to %s is %d chars - sending it in %d messages",
                recipient,
                len(body),
                len(chunks),
            )

        for chunk in chunks:
            self._post(self._payload(recipient, chunk))

    def mark_read(self, message_id: str) -> None:
        """No-op: YCloud exposes no read-receipt API.

        Kept so the callers in :mod:`app` do not have to branch on provider.
        """
        logger.debug("Read receipt for %s skipped (YCloud has no read API).", message_id)

    # -- internals -------------------------------------------------------

    def _payload(self, to: str, body: str) -> dict[str, Any]:
        """One JSON send request for a single text chunk."""
        return {
            "from": self._from,
            "to": to,
            "type": "text",
            "text": {"body": body},
        }

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        last_error = "unknown error"

        for attempt in range(1, self.max_attempts + 1):
            try:
                response = self._session.post(self._url, json=payload, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = f"network error: {exc}"
            else:
                if response.ok:
                    result = response.json() if response.content else {}
                    logger.info(
                        "[ycloud] send to %s accepted: HTTP %d -> %s",
                        payload.get("to"),
                        response.status_code,
                        json.dumps(result, ensure_ascii=False)[:300] if result else "(empty response)",
                    )
                    return result
                last_error = _describe(response)
                if response.status_code not in _RETRY_STATUS:
                    raise YCloudError(last_error)

            if attempt < self.max_attempts:
                delay = 0.5 * 2 ** (attempt - 1)
                logger.warning(
                    "%s - retrying in %.1fs (attempt %d/%d)",
                    last_error,
                    delay,
                    attempt,
                    self.max_attempts,
                )
                time.sleep(delay)

        raise YCloudError(last_error)
