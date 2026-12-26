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
import re
import sys
import threading
import time
from typing import Any

from flask import Flask, Response, jsonify, request

from bot.config import ConfigError, Settings, load_settings
from bot.batcher import MessageBatcher
from bot.credibility import CredibilityStore
from bot.llm import LLMError
from bot.memory import ConversationStore, SeenMessages
from bot.modelconfig import load_router_settings
from bot.router import AllProvidersError, ModelRouter
from bot.profiles import BaseProfile, get_profile
from bot.profiles import info as profile_info
from bot.store import Store, reminder_loop
from bot.whatsapp import YCloudClient, YCloudError

try:
    from bot.sheets import _ServiceAccountAuth, sheets_sync_loop
except ImportError:  # google-auth / PyJWT not installed yet
    _ServiceAccountAuth = None  # type: ignore
    sheets_sync_loop = None  # type: ignore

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

    # Multi-provider / multi-key / multi-model routing with credibility
    # scoring. Falls over keys, then providers, on failure; a down provider
    # is skipped fast via its score, and scores self-heal after 24h.
    router_settings = load_router_settings()
    credibility = CredibilityStore(
        router_settings.db_path,
        gain=router_settings.cred_gain,
        transient_hit=router_settings.cred_transient_hit,
        auth_hit=router_settings.cred_auth_hit,
        skip_threshold=router_settings.cred_skip_threshold,
        reset_after_hours=router_settings.cred_reset_after_hours,
    )
    llm = ModelRouter(
        router_settings,
        credibility=credibility,
        max_tokens=settings.max_reply_tokens,
        temperature=settings.temperature,
        timeout=settings.request_timeout,
    )

    store = Store()
    conversations = ConversationStore(
        store=store,
        max_messages=settings.max_history_messages,
        ttl_seconds=settings.session_ttl_seconds,
        max_conversations=settings.max_conversations,
    )
    seen = SeenMessages()
    reminder_stop = threading.Event()

    # Coalesce rapid same-sender messages into a single batched reply.
    # Each flush calls _respond_batch, which answers the whole burst with one
    # WhatsApp message instead of one reply per inbound.
    batcher = MessageBatcher(
        _make_batch_flush(settings, profile, whatsapp, llm, conversations, store),
        quiet_seconds=settings.batch_quiet_seconds,
        max_batch=settings.batch_max_messages,
        max_wait_seconds=settings.batch_max_wait_seconds,
    )

    # Background worker that fires any pending reminder whose due time has
    # passed (within the 24-hour WhatsApp window).
    threading.Thread(
        target=reminder_loop,
        args=(store, _make_send_fn(whatsapp)),
        kwargs={"stop_event": reminder_stop},
        name="reminder-loop",
        daemon=True,
    ).start()

    # Optional Google Sheets sync worker - only started when a spreadsheet ID
    # is configured. The unsynced flag keeps rows queued across restarts.
    sheets_stop = threading.Event()
    if settings.google_sheets_spreadsheet_id and _ServiceAccountAuth and sheets_sync_loop:
        try:
            sheets_auth = _ServiceAccountAuth(settings.google_sheets_sa_path)
            threading.Thread(
                target=sheets_sync_loop,
                args=(store, sheets_auth, settings.google_sheets_spreadsheet_id),
                kwargs={
                    "interval": settings.sheets_sync_interval,
                    "stop_event": sheets_stop,
                },
                name="sheets-sync-loop",
                daemon=True,
            ).start()
            logger.info(
                "[sheets] sync loop started (spreadsheet=%s..., interval=%ds)",
                settings.google_sheets_spreadsheet_id[:8],
                settings.sheets_sync_interval,
            )
        except FileNotFoundError as exc:
            logger.warning("[sheets] SA key missing, sheets sync disabled: %s", exc)
    else:
        logger.info("[sheets] sync disabled (no spreadsheet ID or deps missing)")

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
                # Per-entry credibility state: which key/model is hot, which
                # is suppressed, and when each last succeeded or failed.
                "model_router": {
                    "key_policy": router_settings.key_policy,
                    "entries": [e.label for e in llm._entries],
                    "credibility": credibility.snapshot(),
                },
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

        # Silently ignore YCloud's status-update webhooks (sent / delivered).
        # These confirm delivery but require no bot action.
        if payload.get("type") == "whatsapp.message.updated":
            return Response("ok", status=200)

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
            # Buffer this message; the batcher replies once after the sender
            # pauses (or hits the batch cap). No per-message thread here.
            batcher.enqueue(sender, text)

        return Response("ok", status=200)

    return app


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_send_fn(whatsapp: YCloudClient):
    """Adapt ``YCloudClient.send_text`` to the ``(phone, text)`` signature the
    reminder worker expects."""

    def _send(phone: str, text: str) -> None:
        whatsapp.send_text(phone, text)

    return _send


def _make_batch_flush(
    settings: Settings,
    profile: BaseProfile,
    whatsapp: YCloudClient,
    llm: "ModelRouter",
    conversations: ConversationStore,
    store: Store,
):
    """Build the batcher's flush callback.

    The callback receives ``(sender, texts)`` where ``texts`` is every message
    the sender typed during one quiet window. It answers the whole batch with
    a **single** WhatsApp reply (via :func:`_respond_batch`), so a burst of
    "hi", "are you free?", "let's go on a trip" produces one coherent response
    instead of three.
    """

    def _flush(sender: str, texts: list[str]) -> None:
        _respond_batch(
            settings=settings,
            profile=profile,
            whatsapp=whatsapp,
            llm=llm,
            conversations=conversations,
            store=store,
            sender=sender,
            texts=texts,
        )

    return _flush


def _save_conversation(store: Store, sender: str, text: str, answer: str) -> None:
    """Record the just-finished exchange (Option A: facts we already have).

    Never raises - a persistence hiccup must not break the reply.
    """
    try:
        store.save_conversation(
            sender,
            last_user_msg=text,
            last_bot_reply=answer,
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.error("[store] failed to save conversation for %s: %s", sender, exc)


_DETAIL_TAG_RE = re.compile(r"\[DETAIL:([a-z_]+)\]", re.IGNORECASE)


def _router_detail_topics(router_text: str) -> list[str]:
    """Extract the [DETAIL:topic] tags the router emitted, in order.

    Returns an empty list when the router answered normally (no tag), in which
    case the caller uses ``router_text`` as the final reply. Unknown topics
    are dropped so the detail prompt never receives an empty block.
    """
    valid = set(profile_info.topics())
    topics: list[str] = []
    for match in _DETAIL_TAG_RE.finditer(router_text or ""):
        topic = match.group(1).strip().lower()
        if topic in valid and topic not in topics:
            topics.append(topic)
    return topics


def _detail_answer(
    llm: "ModelRouter",
    settings: Settings,
    topics: list[str],
    customer_message: str,
    history: list[dict[str, str]],
) -> str:
    """Second-stage call: answer with the specific business facts injected.

    The router (stage 1) decided the user asked about About/Services/Pricing/
    Booking. Here we build a focused prompt that carries ONLY the relevant
    content block (from ``bot/profiles/info.py``) plus the established
    conversation, so the model answers grounded in that block instead of the
    slim router persona.
    """
    system_prompt, detail_user_msg = profile_info.detail_prompt_for(
        topics, customer_message
    )
    # Keep recent context so the reply matches the established tone and
    # names, but lead with the focused facts.
    detail_history = history[-6:]
    detail_history.append({"role": "user", "content": detail_user_msg})
    logger.info(
        "[detail] topics=%s: calling detail prompt with %d history msgs",
        topics,
        len(detail_history),
    )
    return llm.reply(system_prompt, detail_history)


def _verbatim_detail_answer(
    llm: "ModelRouter",
    settings: Settings,
    topics: list[str],
    customer_message: str,
    history: list[dict[str, str]],
) -> str:
    """Send the services/pricing block VERBATIM, then a short LLM-written
    personalization line.

    Used when the resolved topics are structured lists (``services`` /
    ``pricing``) that must not be summarized or truncated. The full content
    block is sent as-is (so every tier/price line reaches the customer), and
    a single cheap LLM call writes a 1-2 sentence line that ties it to the
    customer's specific question and recommends the right tier + next step.
    """
    body = profile_info.verbatim_content(topics)
    if not body:
        # No verbatim block for these topics - fall back to the normal call.
        return _detail_answer(llm, settings, topics, customer_message, history)

    # Part 1: the exact content block, unchanged.
    result = body.strip()

    # Part 2: one short grounded personalization line (optional - a failure
    # must not break the main reply; the verbatim block is already sent).
    try:
        system_prompt, user_msg = profile_info.personalize_prompt(
            topics, customer_message, body
        )
        personal = llm.reply(system_prompt, [{"role": "user", "content": user_msg}])
        if personal and personal.strip():
            result = f"{result}\n\n{personal.strip()}"
    except (LLMError, AllProvidersError):
        logger.warning("[detail] personalization line failed; sending verbatim block only")

    logger.info(
        "[detail] topics=%s: verbatim block (%d chars) + personalized line",
        topics,
        len(body),
    )
    return result


def _resolve_detail_topics(
    llm: "ModelRouter",
    router_answer: str,
    customer_text: str,
) -> list[str]:
    """Decide which detail topic(s), if any, a customer message maps to.

    Fuses three signals, in order of strength, with a deliberate gate so the
    grounded detail stage only runs when it is genuinely warranted:

      1. **LLM intent call** - a cheap, top-N failover JSON classification
         (``intent`` / ``topics`` / ``confidence``) on the *original* text.
         This is the primary, highest-accuracy signal.
      2. **Router stage-1 tag** - the ``[DETAIL:*]`` tag the conversational
         router may have emitted. Treated as *corroboration*, not proof: it
         only counts when the LLM intent did NOT confidently say "other", so
         a mistagged small-talk line is not forced into the facts block.
      3. **Keyword fallback** - the regex cues, used ONLY when no LLM intent
         is available at all (every top-N entry failed), so a pricing/
         services/about/booking/contact question is never silently dropped.
         It is deliberately NOT run when the LLM confidently classified the
         message - otherwise bare words like "about", "cost" or "book" in a
         normal sentence would drag chit-chat into the canned facts reply.

    Topic intent (LLM-confident OR tag-corroborated OR keyword-only-when-LLM
    absent) runs the detail stage and generates a fresh, fact-grounded
    answer; anything else stays in normal conversation.

    Returns valid topic keys in ``DETAIL_TOPICS`` order (deduped), or ``[]``
    when no detail stage should run.
    """
    valid = list(profile_info.topics())

    # 1) LLM intent (primary, highest accuracy). Never raises; {} when the
    #    top-N entries all fail (LLM intent unavailable).
    intent = llm.classify(profile_info.INTENT_PROMPT, customer_text) or {}
    llm_topics = [t for t in (intent.get("topics") or []) if t in valid]
    llm_confidence = float(intent.get("confidence") or 0.0)
    llm_intent_val = intent.get("intent")
    llm_present = bool(intent)  # an LLM intent classification was available
    llm_fires = (
        llm_intent_val in valid
        and llm_confidence >= profile_info.INTENT_MIN_CONFIDENCE
    )
    if llm_fires and not llm_topics:
        # Dominant intent named but no explicit topics list - use it.
        llm_topics = [llm_intent_val]
    if llm_present:
        logger.info(
            "[intent] %s: intent=%s conf=%.2f topics=%s",
            "llm",
            llm_intent_val,
            llm_confidence,
            llm_topics,
        )

    # LLM confidently said "other" -> strong evidence it is NOT a topic;
    # that suppresses both the lone-tag and the keyword safety nets.
    llm_rejects = llm_present and (
        llm_intent_val == "other"
        or (llm_intent_val is not None and llm_intent_val not in valid)
    ) and llm_confidence >= profile_info.INTENT_MIN_CONFIDENCE

    # 2) Router stage-1 tag - corroboration only (a lone tag that the LLM
    #    confidently rejected is dropped, so mistagged small talk doesn't
    #    force the facts block).
    tag_topics = [] if llm_rejects else _router_detail_topics(router_answer)

    # 3) Keyword fallback - only when the LLM intent was unavailable ({}),
    #    and only when the LLM did not confidently reject the topic.
    keyword_topics = []
    if not llm_present and not llm_rejects:
        keyword_topics = profile_info.detect_topics(customer_text)

    # Union, preserved in DETAIL_TOPICS order.
    merged = set(llm_topics) | set(tag_topics) | set(keyword_topics)
    return [t for t in valid if t in merged]


def _handle_remind(sender: str, raw: str, store: Store) -> str:
    """Parse ``/remind <time> [note]`` and store a reminder.

    Times are relative to the conversation start. Anything within 24h is
    auto-fired by the reminder worker; anything later is stored ``pending``
    for you to review (the bot cannot message a customer past the 24h window
    without a pre-approved template, so it deliberately does not fire it).
    """
    import re
    from datetime import datetime, timedelta

    # Strip the command word and leading space.
    args = raw[len("/remind"):].strip()
    parts = args.split(None, 1)
    if not parts:
        return (
            "Usage: /remind <when> [note]\n"
            "e.g. /remind 2h call about the quote\n"
            "e.g. /remind tomorrow follow up"
        )

    when_text = parts[0].lower()
    note = parts[1].strip() if len(parts) > 1 else ""

    now = datetime.utcnow()
    due = _parse_relative_time(when_text, now)
    if due is None:
        return (
            "I didn't understand the time. Use e.g. '30m', '2h', 'today', "
            "'tomorrow', or 'this week'."
        )

    is_within_24h = (due - now) <= timedelta(hours=24)
    due_iso = due.isoformat(timespec="seconds")
    reminder_id = store.add_reminder(sender, due_iso, note)

    if is_within_24h:
        return (
            f"✅ Noted - I'll remind you at {due.strftime('%H:%M')}. "
            f"(reminder #{reminder_id})"
        )
    # Past 24h: stored but NOT auto-sent (no template in place yet).
    return (
        f"📝 Stored reminder #{reminder_id} for {due.strftime('%d %b %H:%M')} "
        f"- it's past the 24h window, so I'll flag it for you to send manually."
    )


def _parse_relative_time(text: str, now: datetime):
    """Best-effort parse of common relative time phrases. Returns None if unknown."""
    import re
    from datetime import timedelta

    text = text.strip()
    m = re.match(r"^(\d+)\s*(m|min|mins|minutes)$", text)
    if m:
        return now + timedelta(minutes=int(m.group(1)))
    m = re.match(r"^(\d+)\s*(h|hr|hrs|hours)$", text)
    if m:
        return now + timedelta(hours=int(m.group(1)))
    if text in {"today", "tonight"}:
        return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=6)
    if text in {"tomorrow", "tmrw", "tomrrow"}:
        return (now + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    if text in {"this week", "next week", "week"}:
        return now + timedelta(days=7)
    m = re.match(r"^(\d+)\s*(d|day|days)$", text)
    if m:
        return now + timedelta(days=int(m.group(1)))
    return None


def _list_reminders_text(store: Store) -> str:
    """Render pending reminders for the /reminders command."""
    rows = store.pending_reminders(limit=20)
    if not rows:
        return "No pending reminders right now. Use /remind <time> [note] to add one."
    lines = ["*Pending reminders* 📝", ""]
    for r in rows:
        note = f" - {r['message']}" if r.get("message") else ""
        lines.append(f"#{r['id']} {r['sender']} due {r['due_at']}{note}")
    lines.append("\nSend each one manually (they're past the 24h window) or mark them done in the DB.")
    return "\n".join(lines)


def _list_conversations_text(store: Store) -> str:
    """Render the most recent saved conversations for the /conversations command."""
    rows = store.list_conversations(limit=10)
    if not rows:
        return "No conversations saved yet."
    lines = ["*Recent conversations* 💬", ""]
    for c in rows:
        when = (c.get("created_at") or "")[:16]
        last = (c.get("last_user_msg") or "")[:60]
        lines.append(f"{c['sender']} ({when})\n  asked: {last}")
    return "\n".join(lines)


def _list_leads_text(store: Store) -> str:
    """Render the most recent qualified leads for the /leads command."""
    rows = store.list_leads(limit=10)
    if not rows:
        return "No leads captured yet. Use /lead to start."
    lines = ["*Recent leads* 📇", ""]
    for lead in rows:
        when = (lead.get("created_at") or "")[:16]
        biz = lead.get("business_name") or "—"
        wants = lead.get("interested_in") or "unspecified"
        budget = f" | budget: {lead['budget']}" if lead.get("budget") else ""
        urgency = f" | {lead['urgency']}" if lead.get("urgency") else ""
        lines.append(
            f"#{lead['id']} {lead['sender']} ({when})\n"
            f"  {biz} → {wants}{budget}{urgency}"
        )
    return "\n".join(lines)


def _handle_sync(store: Store, settings: Settings) -> str:
    """Trigger a one-shot Google Sheets sync; report what happened."""
    if not settings.google_sheets_spreadsheet_id or not _ServiceAccountAuth:
        return "Google Sheets sync is not configured. Set GOOGLE_SHEETS_SPREADSHEET_ID in .env to enable it."

    try:
        from bot.sheets import _ServiceAccountAuth as _Auth, sync_conversations, sync_leads

        auth = _Auth(settings.google_sheets_sa_path)
        leads_written = sync_leads(store, auth, settings.google_sheets_spreadsheet_id)
        convs_written = sync_conversations(store, auth, settings.google_sheets_spreadsheet_id)

        parts = []
        if leads_written:
            parts.append(f"{leads_written} leads")
        if convs_written:
            parts.append(f"{convs_written} conversations")
        if parts:
            return f"✅ Synced: {' + '.join(parts)} → Google Sheets."
        return "✅ Nothing to sync - all rows are already in Google Sheets."
    except Exception as exc:
        logger.error("[sync] manual sync failed: %s", exc)
        return f"⚠️ Sync failed: {exc}. Check the service-account key and spreadsheet sharing."


def _handle_lead(sender: str, raw: str, store: Store) -> str:
    """Capture a sales lead from ``/lead <business> | <want> | <budget>``.

    Fields are optional; any missing ones are stored as ``""``. The raw
    message is kept in ``notes`` so you can review how the lead phrased it.
    """
    args = raw[len("/lead"):].strip()
    # Split on the pipe character, trimming each field.
    fields = [f.strip() for f in args.split("|")] if args else []
    # Pad up to three slots.
    business_name = fields[0] if len(fields) > 0 else ""
    interested_in = fields[1] if len(fields) > 1 else ""
    budget = fields[2] if len(fields) > 2 else ""

    if not args:
        return (
            "Send your details like this:\n"
            "/lead <business name> | <what you want: bot / leads / FAQ / booking> | <budget range>\n"
            "Example: /lead Sharma Salon | bot | ₹5-10k/mo"
        )

    lead_id = store.save_lead(
        sender,
        business_name=business_name or "—",
        interested_in=interested_in or "unspecified",
        budget=budget,
        urgency="captured",
        notes=f"raw: {args}",
    )
    return (
        f"Thanks, I've noted {business_name or sender} "
        f"interested in {interested_in or 'our services'}"
        + (f" (budget {budget})" if budget else "")
        + f". Captured as lead #{lead_id}. The founder will reach out within 24 hours."
    )


def _respond_batch(
    settings: Settings,
    profile: BaseProfile,
    whatsapp: YCloudClient,
    llm: "ModelRouter",
    conversations: ConversationStore,
    store: Store,
    sender: str,
    texts: list[str],
) -> None:
    """Answer a batch of rapid same-sender messages with ONE reply.

    ``texts`` is every message the sender typed during a quiet window,
    oldest first. Media/unsupported messages arrive as ``None`` and are
    rendered as an inline marker. Commands (``/reset``, ``/lead``, etc.) are
    still honored - if the *latest* message is a command, we run just that
    command; otherwise the whole batch is treated as conversation.
    """
    try:
        # Drop empties but keep a marker for None (media) so the LLM can
        # acknowledge it. ``texts`` here is already de-duped by the batcher.
        cleaned = [(t if t is not None else "[media]") for t in texts]
        # Trim leading empty strings so a burst of empty messages can't feed
        # the model nothing.
        while cleaned and cleaned[0].strip() == "":
            cleaned.pop(0)
        if not cleaned:
            logger.debug("[batch] %s sent only empty messages, nothing to answer", sender)
            return

        # If the most recent message is a command, handle just that one -
        # batching a "/reset" with prior chatter would be wrong.
        last_raw = texts[-1].strip() if texts[-1] else ""
        last_cmd = last_raw.lower()
        if last_cmd in RESET_COMMANDS or last_cmd in HELP_COMMANDS \
                or last_cmd.startswith("/remind") or last_cmd in ("/reminders", "/conversations", "/leads", "/sync") \
                or last_cmd.startswith("/lead ") or last_cmd in profile.custom_commands:
            logger.info("[batch] %s: last msg is a command %r, handling solo", sender, last_raw)
            _respond_batch(
                settings=settings,
                profile=profile,
                whatsapp=whatsapp,
                llm=llm,
                conversations=conversations,
                store=store,
                sender=sender,
                texts=[texts[-1]],
            )
            return

        # Combine the burst into a single customer turn so the model sees
        # "hi / are you free / let's go on a trip" as one request to answer.
        joined = " / ".join(t for t in cleaned if t.strip())
        logger.info("[batch] %s: answering %d message(s) as one: %s", sender, len(cleaned), joined[:200])

        _respond_single(
            settings=settings,
            profile=profile,
            whatsapp=whatsapp,
            llm=llm,
            conversations=conversations,
            store=store,
            sender=sender,
            text=joined,
            message_ids=len(cleaned),
        )

    except YCloudError as exc:
        logger.error("[ycloud] COULD NOT REPLY to %s: %s", sender, exc)
    except Exception:  # pragma: no cover - defensive, keeps the thread from dying loudly
        logger.exception("Unhandled error while replying to %s", sender)


def _respond_single(
    settings: Settings,
    profile: BaseProfile,
    whatsapp: YCloudClient,
    llm: "ModelRouter",
    conversations: ConversationStore,
    store: Store,
    sender: str,
    text: str,
    message_ids: int = 1,
) -> None:
    """Run the command handling + model call + reply for one logical turn.

    ``text`` may be a combined batch (multiple original messages joined).
    ``message_ids`` is only used for logging.
    """
    try:
        text = (text or "").strip()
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

        # /remind <time> [note] - store a follow-up reminder.
        # If it falls within 24h of now the worker will fire it automatically;
        # otherwise it is stored as "pending" so you can review it.
        if command.startswith("/remind"):
            resp = _handle_remind(sender, text, store)
            whatsapp.send_text(sender, resp)
            return

        # /reminders - list pending (unfired) reminders you can act on.
        if command == "/reminders":
            whatsapp.send_text(sender, _list_reminders_text(store))
            return

        # /conversations - show the last few saved chats.
        if command == "/conversations":
            whatsapp.send_text(sender, _list_conversations_text(store))
            return

        # /lead <business> | <want> | <budget> - capture a sales lead to the DB.
        if command.startswith("/lead "):
            resp = _handle_lead(sender, text, store)
            whatsapp.send_text(sender, resp)
            return

        # /leads - show recent captured leads.
        if command == "/leads":
            whatsapp.send_text(sender, _list_leads_text(store))
            return

        # /sync - force an immediate Google Sheets sync (or report status).
        if command == "/sync":
            resp = _handle_sync(store, settings)
            whatsapp.send_text(sender, resp)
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
        logger.info("[model] %s: calling router with %d history messages", sender, len(history))

        # Profile prompt is the default (the slim two-stage router persona for
        # my_service); SYSTEM_PROMPT in .env, when set, overrides it.
        router_prompt = settings.system_prompt or profile.default_system_prompt
        started = time.time()
        try:
            # Multi-provider router: walks keys -> providers in credibility
            # order, falling over on failure; records outcomes for scoring.
            answer = llm.reply(router_prompt, history)
        except (LLMError, AllProvidersError) as exc:
            logger.error("[model] FAILED for %s after %.1fs: %s", sender, time.time() - started, exc)
            whatsapp.send_text(sender, profile.fallback_text)
            return

        # Stage 1 (router) may have decided the user asked about About /
        # Services / Pricing / Booking. In that case it replies with a
        # [DETAIL:topic] tag instead of the final text.
        #
        # We now resolve the detail topics with a higher-accuracy, confidence-
        # gated helper that fuses a cheap LLM intent call, the router's own
        # [DETAIL:*] tag, and a keyword safety net - so a topic question
        # reliably reaches the grounded detail stage and a fresh answer is
        # generated rather than reusing the slim router's conversational text.
        detail_topics = _resolve_detail_topics(llm, answer, text)
        if detail_topics:
            logger.info(
                "[router] %s asked about %s -> running detail stage",
                sender,
                detail_topics,
            )

            # Auto-capture lead intent if the user is asking about booking
            if "booking" in detail_topics:
                try:
                    store.save_lead(
                        sender,
                        business_name="Unknown (from /booking)",
                        interested_in="Discovery Call",
                        urgency="booking_intent",
                        notes=f"User asked about booking a call: '{text}'"
                    )
                    logger.info("[lead] Auto-captured booking intent from %s", sender)
                except Exception as e:
                    logger.warning("[lead] Failed to capture booking intent: %s", e)

            # Structured lists (services / pricing) go out verbatim + a
            # short personalized line; everything else uses the grounded
            # summarizing detail call.
            verbatim_topics = [
                t for t in detail_topics if t in profile_info.VERBATIM_TOPICS
            ]
            try:
                if verbatim_topics:
                    answer = _verbatim_detail_answer(
                        llm, settings, verbatim_topics, text, conversations.history(sender)
                    )
                else:
                    answer = _detail_answer(
                        llm, settings, detail_topics, text, conversations.history(sender)
                    )
            except (LLMError, AllProvidersError) as exc:
                logger.error("[detail] FAILED for %s: %s", sender, exc)
                answer = profile.fallback_text

        conversations.extend(sender, [{"role": "user", "content": text}, {"role": "assistant", "content": answer}])
        logger.info("[model] OK for %s in %.1fs -> %d-char reply", sender, time.time() - started, len(answer))
        whatsapp.send_text(sender, answer)

        # Persist the exchange so it survives a restart and can be followed up on.
        _save_conversation(store, sender, text, answer)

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
