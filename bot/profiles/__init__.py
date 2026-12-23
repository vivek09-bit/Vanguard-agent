"""Profile registry for the personal-service bot.

Add your own profile class below and register it in ``_PROFILES``. The active
profile is picked by the ``CLIENT_PROFILE`` env var (default ``my_service``).
"""

from __future__ import annotations

from .base import BaseProfile
from .info import CONTENT, ROUTER_SYSTEM_PROMPT


class MyServiceProfile(BaseProfile):
    """Sales-pitch profile for automation services sold to businesses.

    Services pitched:
      - WhatsApp / Instagram chatbots for businesses
      - Lead qualification (capture + qualify inbound leads)
      - FAQ automation
      - Appointment booking against a calendar block

    The bot's job is to (a) pitch these to a business owner, (b) qualify the
    lead (who they are, what they need, budget/timeline), and (c) move them
    to the next step (a demo call / booking). All details collected here are
    handed to the persistence layer so they can be stored in the DB later.
    """

    @property
    def name(self) -> str:
        return "my_service"

    @property
    def display_name(self) -> str:
        return "Automation Assistant"

    @property
    def default_system_prompt(self) -> str:
        # The main LLM only carries the slim router persona. The detailed
        # About / Services / Pricing / Booking text lives in bot/profiles/
        # info.py and is injected into a SECOND, focused detail call only
        # when the router decides the user asked about one of those topics.
        return ROUTER_SYSTEM_PROMPT

    @property
    def custom_commands(self) -> dict:
        return {
            "/about": CONTENT["about"],
            "/services": (
                "We build automation that saves your team hours every day:\n"
                + CONTENT["services"]
                + "\n\nTell me which one you care about most, or /book for a call."
            ),
            "/pricing": (
                CONTENT["pricing"]
                + "\n\nSend /book and I'll get the founder to confirm your exact quote."
            ),
            "/book": (
                CONTENT["booking"]
            ),
            "/contact": (
                CONTENT["contact"]
                + "\n\nPrefer a quick chat? Send /book and I'll set up a call."
            ),
            "/lead": (
                "Let's capture your details so the founder can reach out. "
                "Send:\n"
                "/lead <business name> | <what you want: bot / leads / FAQ / booking> | <budget range>\n"
                "Example: /lead Sharma Salon | bot | ₹5-10k/mo\n"
                "All details are stored securely and reviewed within 24h."
            ),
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
