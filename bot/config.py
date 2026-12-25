"""Environment loading and validation.

Configuration comes from `.env` in the project root. **`.env` itself wins over
real environment variables**, so editing the file always has the effect you
expect - a stale key left in your OS environment cannot silently shadow it.

For deployments, where the platform's environment variables should win instead,
set ``DOTENV_OVERRIDE=false`` in that real environment.

Everything is validated once at start-up so the server never boots with a
half-filled config.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Values shipped in .env.example - if we still see one we refuse to start.
_PLACEHOLDER_MARKERS = ("your_", "changeme", "replace_me", "placeholder", "xxx")

# Local development default - trust auth on the standard port.
DEFAULT_DATABASE_URL = "postgresql://postgres@127.0.0.1:5432/realestate"


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or left as a placeholder."""


def load_env(path: Path | None = None) -> bool:
    """Load the ``.env`` file no matter which directory we were started from.

    ``.env`` overrides real environment variables by default, because that is
    what people expect when they edit the file. Export ``DOTENV_OVERRIDE=false``
    in the real environment to flip it so the platform's variables win.

    Returns True when a file was found and loaded.
    """
    if path is None and not (PROJECT_ROOT / ".env").exists():
        return False
    setting = os.environ.get("DOTENV_OVERRIDE", "true").strip().lower()
    override = setting not in {"0", "false", "no", "off"}
    return bool(load_dotenv(path or (PROJECT_ROOT / ".env"), override=override))


load_env()


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated runtime configuration."""

    # Active profile ("my_service", etc.)
    client_profile: str

    # YCloud WhatsApp (JSON API under https://api.ycloud.com/v2)
    ycloud_api_key: str
    ycloud_base_url: str
    ycloud_send_path: str
    ycloud_from: str
    require_signature: bool

    # LLM (OpenAI-compatible endpoint - DeepSeek direct or OmniRoute router).
    deepseek_api_key: str
    deepseek_base_url: str
    deepseek_model: str
    omniroute_active: bool
    system_prompt: str
    max_reply_tokens: int
    temperature: float

    # Conversation state
    max_history_messages: int
    session_ttl_seconds: int
    max_conversations: int

    # Message batching (debounce) - coalesce rapid same-sender messages into
    # one reply. Quiet period before a batch flushes, cap on batch size, and
    # an absolute max wait so a slow trickle can't hold a reply hostage.
    batch_quiet_seconds: float
    batch_max_messages: int
    batch_max_wait_seconds: float

    # Server
    host: str
    port: int
    request_timeout: float
    log_level: str

    # Google Sheets sync (optional - leave blank to disable)
    google_sheets_spreadsheet_id: str   # "" = sync disabled
    google_sheets_sa_path: str          # path to service-account JSON
    sheets_sync_interval: int          # seconds between sync polls


def _raw(name: str) -> str | None:
    """Return a trimmed environment value, or ``None`` when it is empty."""
    value = os.environ.get(name, "").strip()
    return value or None


def _is_placeholder(value: str) -> bool:
    lowered = value.lower()
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def _int(name: str, default: int) -> int:
    value = _raw(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number, got {value!r}.") from exc


def _float(name: str, default: float) -> float:
    value = _raw(name)
    if value is None:
        return default
    try:
        return float(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {value!r}.") from exc


def _bool(name: str, default: bool) -> bool:
    value = _raw(name)
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def load_settings() -> Settings:
    """Read and validate configuration.

    Raises:
        ConfigError: when a required value is missing or still a placeholder.
            The message lists every problem at once so they can be fixed in one go.
    """
    problems: list[str] = []

    def required(name: str, hint: str) -> str:
        value = _raw(name)
        if value is None:
            problems.append(f"  - {name} is not set  ({hint})")
            return ""
        if _is_placeholder(value):
            problems.append(f"  - {name} still has the example value  ({hint})")
            return ""
        return value

    def optional(name: str) -> str | None:
        value = _raw(name)
        if value is None or _is_placeholder(value):
            return None
        return value

    ycloud_api_key = required("YCLOUD_API_KEY", "YCloud console → Settings/API Keys (sent as the 'X-API-Key' header)")
    ycloud_from = required("YCLOUD_FROM", "your YCloud WhatsApp number, digits + country code, no +")

    # Optional YCloud tuning. The send endpoint path defaults to
    # /v2/whatsapp/messages; override with YCLOUD_SEND_PATH if the console's
    # "Send message" curl sample shows a different one.
    ycloud_base_url = _raw("YCLOUD_BASE_URL") or "https://api.ycloud.com"
    ycloud_send_path = _raw("YCLOUD_SEND_PATH") or "/v2/whatsapp/messages"
    if not ycloud_send_path.startswith("/"):
        ycloud_send_path = "/" + ycloud_send_path

    # LLM routing (all optional).
    #   1. If OMNIROUTE_API_KEY is set -> route through the local OmniRoute gateway.
    #   2. Else if DEEPSEEK_API_KEY is set -> call DeepSeek directly.
    #   3. Otherwise leave empty; the multi-provider chain (Agnes/Gemini, etc.)
    #      drives actual model calls, so a missing DeepSeek/OmniRoute key is fine.
    omniroute_key = optional("OMNIROUTE_API_KEY")
    if omniroute_key:
        deepseek_api_key = omniroute_key
        deepseek_base_url = _raw("OMNIR_BASE_URL") or "http://127.0.0.1:20128/v1"
        deepseek_model = _raw("OMNIROUTE_MODEL") or _raw("DEEPSEEK_MODEL") or "auto/chat"
    else:
        deepseek_api_key = optional("DEEPSEEK_API_KEY") or ""
        deepseek_base_url = _raw("DEEPSEEK_BASE_URL") or "https://api.deepseek.com"
        deepseek_model = _raw("DEEPSEEK_MODEL") or "deepseek-chat"

    # Webhook signature check. Off by default so the bot works as soon as the
    # keys are filled in. YCloud's signature scheme is not yet wired in.
    require_signature = _bool("REQUIRE_SIGNATURE", default=False)

    # Google Sheets sync – all three optional; leaving spreadsheet ID blank
    # means the sync loop is not started (the module still imports cleanly).
    google_sheets_spreadsheet_id = _raw("GOOGLE_SHEETS_SPREADSHEET_ID") or ""
    google_sheets_sa_path = _raw("GOOGLE_SHEETS_SA_PATH") or "data/sheets-sa.json"
    sheets_sync_interval = _int("SHEETS_SYNC_INTERVAL", 60)

    max_history_messages = _int("MAX_HISTORY_MESSAGES", 20)
    if max_history_messages < 2:
        problems.append("  - MAX_HISTORY_MESSAGES must be at least 2 (otherwise replies have no memory)")

    max_conversations = _int("MAX_CONVERSATIONS", 1000)
    if max_conversations < 1:
        problems.append("  - MAX_CONVERSATIONS must be at least 1")

    # Message batching (debounce) knobs - all optional, sensible defaults.
    batch_quiet_seconds = _float("BATCH_QUIET_SECONDS", 4.0)
    batch_max_messages = _int("BATCH_MAX_MESSAGES", 10)
    batch_max_wait_seconds = _float("BATCH_MAX_WAIT_SECONDS", 30.0)

    port = _int("PORT", 5000)
    if not 1 <= port <= 65535:
        problems.append("  - PORT must be between 1 and 65535")

    if problems:
        raise ConfigError(
            f"Fix these entries in {PROJECT_ROOT / '.env'} and start again:\n" + "\n".join(problems)
        )

    client_profile_name = (_raw("CLIENT_PROFILE") or "my_service").strip().lower()

    # Empty when unset -> app.py falls back to the active profile's own
    # system prompt (e.g. the two-stage router persona). Setting SYSTEM_PROMPT
    # in .env overrides the profile prompt explicitly.
    system_prompt = _raw("SYSTEM_PROMPT") or ""

    return Settings(
        client_profile=client_profile_name,
        ycloud_api_key=ycloud_api_key,
        ycloud_base_url=ycloud_base_url,
        ycloud_send_path=ycloud_send_path,
        ycloud_from=ycloud_from,
        require_signature=require_signature,
        deepseek_api_key=deepseek_api_key,
        deepseek_base_url=deepseek_base_url,
        deepseek_model=deepseek_model,
        omniroute_active=omniroute_key is not None,
        system_prompt=system_prompt,
        max_reply_tokens=_int("MAX_REPLY_TOKENS", 800),
        temperature=_float("TEMPERATURE", 0.7),
        max_history_messages=max_history_messages,
        session_ttl_seconds=_int("SESSION_TTL_MINUTES", 180) * 60,
        max_conversations=max_conversations,
        batch_quiet_seconds=batch_quiet_seconds,
        batch_max_messages=batch_max_messages,
        batch_max_wait_seconds=batch_max_wait_seconds,
        host=_raw("HOST") or "0.0.0.0",
        port=port,
        request_timeout=_float("REQUEST_TIMEOUT", 30.0),
        log_level=(_raw("LOG_LEVEL") or "INFO").upper(),
        google_sheets_spreadsheet_id=google_sheets_spreadsheet_id,
        google_sheets_sa_path=google_sheets_sa_path,
        sheets_sync_interval=sheets_sync_interval,
    )


DEFAULT_SYSTEM_PROMPT = (
    "You are a friendly, concise WhatsApp assistant for a personal service business.\n"
    "Answer questions about the services offered, pricing, availability, and how to book.\n"
    "Keep replies short (2-4 sentences), use light WhatsApp formatting only, and never invent "
    "prices or availability you were not told."
)
