"""Profile registry for the personal-service bot.

Add your own profile class below and register it in ``_PROFILES``. The active
profile is picked by the ``CLIENT_PROFILE`` env var (default ``my_service``).
"""

from __future__ import annotations

from .base import BaseProfile


class MyServiceProfile(BaseProfile):
    """Starter profile for a single personal service.

    Replace the prompt / name / commands with your own service details.
    """

    @property
    def name(self) -> str:
        return "my_service"

    @property
    def display_name(self) -> str:
        return "My Service Assistant"

    @property
    def default_system_prompt(self) -> str:
        return (
            "You are the WhatsApp assistant for a personal service business.\n"
            "You answer questions about the services offered, pricing, availability "
            "and how to book. Keep replies short (2-4 sentences) and friendly.\n"
            "Use light WhatsApp formatting only. Never invent prices or availability "
            "you were not told.\n"
            "EDIT THIS PROMPT to describe your actual service."
        )

    @property
    def custom_commands(self) -> dict:
        return {
            "/services": "Our services: (edit me to list your services)",
            "/hours": "We are open Mon-Sat, 9am-8pm. (edit me)",
        }


_PROFILES: dict[str, type[BaseProfile]] = {
    "my_service": MyServiceProfile,
}

DEFAULT_PROFILE = "my_service"


def list_profiles() -> list[str]:
    """Names of every registered profile."""
    return sorted(_PROFILES)


def get_profile(name: str) -> BaseProfile:
    """Return an instance of the profile for ``name``.

    Unknown names fall back to the default so a typo in ``CLIENT_PROFILE``
    never crashes the boot.
    """
    key = (name or DEFAULT_PROFILE).strip().lower()
    if key not in _PROFILES:
        key = DEFAULT_PROFILE
    return _PROFILES[key]()


# Re-export for convenience.
__all__ = ["BaseProfile", "MyServiceProfile", "get_profile", "list_profiles"]
