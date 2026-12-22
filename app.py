"""Personal-service WhatsApp bot (YCloud API).

Receives YCloud webhooks, routes commands / custom commands, calls the LLM
(DeepSeek or a local OmniRoute router), and replies through YCloud. No
property database - just a personal service chatbot.

Start it::

    python app.py

Then expose the port (ngrok, cloudflared, ...) and point the YCloud webhook
at ``https://<your-public-url>/webhook``.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from typing import Any

from flask import Flask, Response, jsonify, request

from bot.config import ConfigError, Settings, load_settings
from bot.llm import LLMClient, LLMError
from bot.memory import ConversationStore, SeenMessages
from bot.profiles import BaseProfile, get_profile
from bot.whatsapp import YCloudClient, YCloudError

logger = logging.getLogger("whatsappbot")

# Commands that never reach the model.
RESET_COMMANDS = {"/reset", "/new", "/clear", "/restart", "new chat", "start over"}
HELP_COMMANDS = {"/help", "/start", "help"}


def create_app(settings: Settings | None = None) -> Flask:
    """Build the Flask app (a factory so tests can inject their own settings)."""
    settings = settings or load_settings()
    profile = get_profile(settings.client_profile)

    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
        force=True,
    )

    whatsapp = YCloudClient(
        api_key=settings.ycloud_api_key,
        from_number=settings.ycloud_from,
        base_url=settings.ycloud_base_url,
        send_path=settings.ycloud_send_path,
        timeout=settings.request_timeout,
    )

    llm = LLMClient(
        api_key=settings.deepseek_api_key,
        base_url=settings.deepseek_base_url,
        model=settings.deepseek_model,
        timeout=settings.request_timeout,
        max_tokens=settings.max_reply_tokens,
        temperature=settings.temperature,
    )

    conversations = ConversationStore(
        max_messages=settings.max_history_messages,
        ttl_seconds=settings.session_ttl_seconds,
        max_conversations=settings.max_conversations,
    )
    seen = SeenMessages()
    started_at = time.time()

    app = Flask(__name__)
    app.config["SETTINGS"] = settings
    app.config["PROFILE"] = profile
    app.json.sort_keys = False

    # -- ops ------------------------------------------------------------

    @app.get("/")
    def index() -> Response:
        return jsonify(
            {
                "service": f"whatsapp-{profile.name}-bot",
                "profile": profile.name,
                "display_name": profile.display_name,
                "model": settings.deepseek_model,
                "webhook": "/webhook",
                "health": "/health",
            }
        )

    @app.get("/health")
    def health() -> Response:
        return jsonify(
            {
                "status": "ok",
                "profile": profile.name,
                "display_name": profile.display_name,
                "model": settings.deepseek_model,
                "uptime_seconds": round(time.time() - started_at, 1),
                "signature_check": settings.require_signature,
                **conversations.stats(),
            }
        )

    # -- webhook probe (liveness only) ------------------------------------

    @app.get("/webhook")
    def verify_webhook() -> Response:
        return jsonify({"service": "whatsapp-webhook", "ok": True, "docs": "POST YCloud webhooks to this URL"})

    # -- incoming messages ---------------------------------------------

    @app.post("/webhook")
    def receive_webhook() -> Response:
        body = request.get_data()
        logger.info("webhook body: %s", body.decode("utf-8", "replace")[:2000])

        if settings.require_signature:
            # YCloud's webhook signature scheme is not yet wired in. Keep this
            # off (REQUIRE_SIGNATURE=false) until it is confirmed.
            logger.warning("REQUIRE_SIGNATURE is on but no YCloud signature check is implemented yet.")

        payload = request.get_json(silent=True)
        if payload is None:
            logger.warning("Rejected a webhook call with a non-JSON body.")
            return Response("bad request", status=400)

        details = _inbound_messages(payload)
        if (
            not details
            and isinstance(payload, dict)
            and "entry" not in payload
            and payload.get("type") != "message"
            and "whatsappInboundMessage" not in payload
        ):
            logger.info(
                "webhook payload of unrecognized shape - ignoring: %s",
                json.dumps(payload, ensure_ascii=False)[:600],
            )

        for detail in details:
            message_id = detail.get("id")
            sender_obj = detail.get("sender") or {}
            sender = str(detail.get("from") or sender_obj.get("phone") or detail.get("source") or "").strip()
            if not message_id or not sender:
                logger.info("inbound message has no id/sender, ignoring: %s", json.dumps(detail, ensure_ascii=False)[:400])
                continue
            if not seen.first_seen(message_id):
                logger.debug("Ignoring duplicate delivery of %s.", message_id)
                continue

            text = _extract_text(detail)
            logger.info(
                "← inbound id=%s from %s (%s): %s",
                message_id,
                sender,
                "text" if text is not None else f"unsupported:{detail.get('type')}",
                text or "<no text>",
            )
            # Answer off-thread so we return 200 immediately.
            threading.Thread(
                target=_respond,
                args=(settings, profile, whatsapp, llm, conversations, sender, message_id, text),
                name=f"reply-{sender}",
                daemon=True,
            ).start()

        return Response("ok", status=200)

    return app


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _respond(
    settings: Settings,
    profile: BaseProfile,
    whatsapp: YCloudClient,
    llm: LLMClient,
    conversations: ConversationStore,
    sender: str,
    message_id: str,
    text: str | None,
) -> None:
    """Handle one incoming message: commands, history, model call, reply."""
    try:
        if text is None:
            logger.info("[reply] %s sent unsupported (media) text", sender)
            whatsapp.send_text(sender, profile.unsupported_text)
            return

        text = text.strip()
        if not text:
            return

        command = text.lower()
        if command in RESET_COMMANDS:
            conversations.clear(sender)
            logger.info("[reply] %s hit reset command -> cleared history", sender)
            whatsapp.send_text(sender, profile.cleared_text)
            return
        if command in HELP_COMMANDS:
            logger.info("[reply] %s hit help command", sender)
            whatsapp.send_text(sender, profile.help_text)
            return

        # Profile custom commands (e.g. /services, /hours) - answered without
        # calling the model.
        if command in profile.custom_commands:
            logger.info("[reply] %s hit profile command %r", sender, command)
            handler = profile.custom_commands[command]
            resp_text = handler(None) if callable(handler) else str(handler)
            whatsapp.send_text(sender, resp_text)
            return

        history = conversations.history(sender)
        history.append({"role": "user", "content": text})
        logger.info("[model] %s: calling %s with %d history messages", sender, settings.deepseek_model, len(history))

        started = time.time()
        try:
            answer = llm.reply(settings.system_prompt, history)
        except LLMError as exc:
            logger.error("[model] FAILED for %s after %.1fs: %s", sender, time.time() - started, exc)
            whatsapp.send_text(sender, profile.fallback_text)
            return

        conversations.extend(sender, [{"role": "user", "content": text}, {"role": "assistant", "content": answer}])
        logger.info("[model] OK for %s in %.1fs -> %d-char reply", sender, time.time() - started, len(answer))
        whatsapp.send_text(sender, answer)

    except YCloudError as exc:
        logger.error("[ycloud] COULD NOT REPLY to %s: %s", sender, exc)
    except Exception:  # pragma: no cover - defensive, keeps the thread from dying loudly
        logger.exception("Unhandled error while replying to %s", sender)


def _inbound_messages(payload: Any) -> list[dict[str, Any]]:
    """Return every user message in a webhook payload, whatever shape it has.

    - YCloud shape (verified from a live YCloud webhook):
      ``{"id": "evt_...", "type": "whatsapp.inbound_message.received",
      "whatsappInboundMessage": {"id", "from", "to", "type": "text",
      "text": {"body": "..."}, ...}}``
    - Meta Cloud API shape: ``{"entry": [...]}``
    - A list of either, and events with no user messages yield nothing.
    """
    if isinstance(payload, list):
        found: list[dict[str, Any]] = []
        for item in payload:
            found.extend(_inbound_messages(item))
        return found

    if not isinstance(payload, dict):
        return []

    if "whatsappInboundMessage" in payload:  # YCloud shape
        detail = payload.get("whatsappInboundMessage")
        return [detail] if isinstance(detail, dict) else []

    if "entry" in payload:  # Meta Cloud API shape
        found = []
        for entry in payload.get("entry") or []:
            if not isinstance(entry, dict):
                continue
            for change in entry.get("changes") or []:
                if not isinstance(change, dict):
                    continue
                value = change.get("value") or {}
                for message in value.get("messages") or []:
                    if isinstance(message, dict):
                        found.append(message)
        return found

    if payload.get("type") == "message":  # generic self-serve shape
        detail = payload.get("payload")
        return [detail] if isinstance(detail, dict) else []

    return []


def _extract_text(detail: dict[str, Any]) -> str | None:
    """Pull the text out of an inbound message, or ``None`` for media."""
    kind = detail.get("type")

    if kind == "text":
        text = detail.get("text")
        if isinstance(text, dict):
            return text.get("body")  # YCloud / Meta shape
        inner = detail.get("payload")
        if isinstance(inner, dict):
            return inner.get("text")
        if isinstance(inner, str):
            return inner
        return text if isinstance(text, str) else None

    if kind == "button":
        return (detail.get("button") or {}).get("text")

    if kind == "interactive":
        interactive = detail.get("interactive") or {}
        for key in ("button_reply", "list_reply"):
            reply = interactive.get(key) or {}
            if reply.get("title"):
                return reply["title"]

    return None


def main() -> int:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"\n⚠  Configuration problem\n\n{exc}\n", file=sys.stderr)
        return 1

    app = create_app(settings)
    profile: BaseProfile = app.config["PROFILE"]

    model_note = (
        f"{settings.deepseek_model} (via OmniRoute at {settings.deepseek_base_url})"
        if settings.omniroute_active
        else settings.deepseek_model
    )
    logger.info(
        "WhatsApp bot ready - profile=%s (%s), model=%s, port=%d",
        profile.name,
        profile.display_name,
        model_note,
        settings.port,
    )
    logger.info("Local webhook: http://127.0.0.1:%d/webhook", settings.port)
    logger.info("Expose it publicly (e.g. `ngrok http %d`) and set that URL in the YCloud console.", settings.port)

    try:
        app.run(host=settings.host, port=settings.port, threaded=True)
    except KeyboardInterrupt:
        logger.info("Stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
