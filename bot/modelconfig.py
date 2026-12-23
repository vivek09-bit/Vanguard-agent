"""Multi-provider, multi-key, multi-model LLM routing configuration.

Reads the ``MODEL_*`` env vars into an ordered pool of *entries*. An entry
is one (provider, base_url, api_key, model) tuple - the unit the router and
the credibility store reason about.

Env vars (see .env.example):

    MODEL_CHAIN=agnes,gemini,deepseek     # provider priority order
    AGNES_BASE_URL=…  AGNES_KEYS=…  AGNES_MODELS=…
    GEMINI_BASE_URL=… GEMINI_KEYS=… GEMINI_MODELS=…
    DEEPSEEK_BASE_URL=… DEEPSEEK_KEYS=… DEEPSEEK_MODELS=…
    KEY_POLICY=round-robin                # round-robin | first-healthy | weighted

Legacy single-provider support: when ``MODEL_CHAIN`` is absent, the classic
``DEEPSEEK_API_KEY`` / ``OMNIROUTE_API_KEY`` vars produce a one-entry chain so
existing .env files keep working.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from .config import ConfigError, PROJECT_ROOT, _is_placeholder, _raw

#: Providers with no env vars at all are skipped silently; a provider named
#: in MODEL_CHAIN but missing a base URL / keys raises ConfigError.
KNOWN_PROVIDERS = ("agnes", "gemini", "deepseek")


@dataclass(frozen=True, slots=True)
class ModelEntry:
    """One routable endpoint: (provider, key, model) at a shared base_url."""

    entry_id: str          # "<provider>:<key>:<model>" - credibility store key
    provider: str
    base_url: str
    api_key: str
    model: str
    index: int             # position within its provider pool (0-based)

    @property
    def label(self) -> str:
        """Short human label for logs, e.g. 'agnes/ak_1/flash'."""
        key_tag = "key" + str(self.index + 1)
        return f"{self.provider}/{key_tag}/{self.model}"


@dataclass(frozen=True, slots=True)
class ProviderPool:
    """All entries of one provider, in config order."""

    name: str
    base_url: str
    entries: tuple[ModelEntry, ...] = field(compare=False)


@dataclass(frozen=True, slots=True)
class RouterSettings:
    """Everything the ModelRouter + credibility store need from config."""

    pools: tuple[ProviderPool, ...]
    key_policy: str                  # "round-robin" | "first-healthy" | "weighted"
    # Credibility tuning (all optional, see .env.example for defaults).
    cred_gain: int
    cred_transient_hit: int
    cred_auth_hit: int
    cred_skip_threshold: int         # skip entries scoring below this (0..100)
    cred_reset_after_hours: int      # 24h self-heal window
    router_max_attempts: int         # transient retries per entry before failing over
    router_total_budget: float       # seconds across the whole chain
    db_path: str                     # SQLite file for credibility scores

    @property
    def all_entries(self) -> list[ModelEntry]:
        out: list[ModelEntry] = []
        for pool in self.pools:
            out.extend(pool.entries)
        return out


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _provider_env(name: str) -> tuple[str | None, list[str], list[str]]:
    """Read ``<NAME>_BASE_URL`` / ``<NAME>_KEYS`` / ``<NAME>_MODELS``."""
    upper = name.upper()
    base_url = _raw(f"{upper}_BASE_URL")
    keys = [
        k for k in (_raw(f"{upper}_KEYS") or "").split(",") if k.strip()
    ]
    keys = [k.strip() for k in keys]
    models_raw = (_raw(f"{upper}_MODELS") or "").split(",")
    models = [m.strip() for m in models_raw if m.strip()]
    return base_url, keys, models


def _legacy_entries() -> list[ModelEntry]:
    """Build the classic single-provider chain from DEEPSEEK_*/OMNIROUTE_*."""
    omniroute_key = _raw("OMNIROUTE_API_KEY")
    if _is_placeholder(omniroute_key or ""):
        omniroute_key = None
    if omniroute_key:
        base_url = _raw("OMNIR_BASE_URL") or "http://127.0.0.1:20128/v1"
        model = _raw("OMNIROUTE_MODEL") or _raw("DEEPSEEK_MODEL") or "auto/chat"
        return [ModelEntry("omniroute:key1:auto", "omniroute", base_url, omniroute_key, model, 0)]
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key or _is_placeholder(key):
        return []
    base_url = _raw("DEEPSEEK_BASE_URL") or "https://api.deepseek.com"
    model = _raw("DEEPSEEK_MODEL") or "deepseek-chat"
    return [ModelEntry(f"deepseek:{key[:8]}:{model}", "deepseek", base_url, key, model, 0)]


def load_router_settings() -> RouterSettings:
    """Parse the multi-model env vars into a RouterSettings.

    Raises ConfigError listing every problem (missing base URL, placeholder
    key, key/model count mismatch) so all fixes can be made in one pass.
    """
    problems: list[str] = []

    chain = _split_csv(_raw("MODEL_CHAIN") or "")
    if not chain:
        # Legacy path: keep working with the old DEEPSEEK_*/OMNIROUTE_* vars.
        entries = _legacy_entries()
        pools = (
            ProviderPool(entries[0].provider, entries[0].base_url, tuple(entries)),
        ) if entries else ()
    else:
        pools = []
        for name in chain:
            provider = name.strip().lower()
            if not provider:
                continue
            base_url, keys, models = _provider_env(provider)
            if not base_url:
                problems.append(f"  - {name.upper()}_BASE_URL is not set")
                continue
            if not keys:
                problems.append(f"  - {name.upper()}_KEYS is not set (provider '{provider}' listed in MODEL_CHAIN)")
                continue
            if _is_placeholder(base_url):
                problems.append(f"  - {name.upper()}_BASE_URL still has the example value")
            for i, key in enumerate(keys):
                if _is_placeholder(key):
                    problems.append(f"  - {name.upper()}_KEYS entry #{i + 1} is still a placeholder")
            if models:
                if len(models) != len(keys):
                    problems.append(
                        f"  - {name.upper()}_MODELS has {len(models)} entries but "
                        f"{name.upper()}_KEYS has {len(keys)} (counts must match, or omit MODELS)"
                    )
                entry_models = models
            else:
                # No MODELS var: every key uses one shared model.
                entry_models = [_raw(f"{provider.upper()}_MODEL") or "auto" for _ in keys]
            entries = tuple(
                ModelEntry(
                    entry_id=f"{provider}:{key[:8]}:{model}",
                    provider=provider,
                    base_url=base_url,
                    api_key=key,
                    model=model,
                    index=i,
                )
                for i, (key, model) in enumerate(zip(keys, entry_models))
            )
            pools.append(ProviderPool(provider, base_url, entries))

        # Primary provider must be fully configured - refuse to boot on a gap.
        primary = chain[0].strip().lower() if chain else ""
        primary_pool = next((p for p in pools if p.name == primary), None)
        if primary_pool is None or not primary_pool.entries:
            problems.append(f"  - primary provider '{primary}' has no usable entries")

    key_policy = (_raw("KEY_POLICY") or "round-robin").lower()
    if key_policy not in {"round-robin", "first-healthy", "weighted"}:
        problems.append(f"  - KEY_POLICY must be round-robin | first-healthy | weighted, got {key_policy!r}")

    if problems:
        raise ConfigError(
            f"Fix these MODEL_* entries in {PROJECT_ROOT / '.env'} and start again:\n" + "\n".join(problems)
        )

    return RouterSettings(
        pools=tuple(pools),
        key_policy=key_policy,
        cred_gain=_int_cfg("CRED_GAIN", 5),
        cred_transient_hit=_int_cfg("CRED_TRANSIENT_HIT", 30),
        cred_auth_hit=_int_cfg("CRED_AUTH_HIT", 80),
        cred_skip_threshold=_int_cfg("CRED_SKIP_THRESHOLD", 20),
        cred_reset_after_hours=_int_cfg("CRED_RESET_AFTER_HOURS", 24),
        router_max_attempts=_int_cfg("MODEL_MAX_ATTEMPTS", 2),
        router_total_budget=_float_cfg("MODEL_TOTAL_BUDGET_SECONDS", 20.0),
        db_path=str(PROJECT_ROOT / "data" / "bot.db"),
    )


def _int_cfg(name: str, default: int) -> int:
    value = _raw(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _float_cfg(name: str, default: float) -> float:
    value = _raw(name)
    if value is None:
        return default
    try:
        return float(value)
    except ValueError:
        return default
