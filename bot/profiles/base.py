"""Base class and interface for personal-service profiles.

Every service domain implements a Profile that bundles:
1. System prompt and conversation persona
2. Custom commands & user-facing messages (help, clear, fallback)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable


class BaseProfile(ABC):
    """Abstract base class for all personal-service profiles."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Short identifier for this profile, e.g. 'consulting' or 'photography'."""

    @property
    @abstractmethod
    def display_name(self) -> str:
        """Human-readable name, e.g. 'Consulting Bot' or 'Photo Studio'."""

    @property
    @abstractmethod
    def default_system_prompt(self) -> str:
        """System instructions given to the LLM."""

    @property
    def help_text(self) -> str:
        """Text returned for /help or /start."""
        return (
            f"*{self.display_name}*\n\n"
            "Send a message to get started, or use /reset to clear history.\n"
            "Use /help at any time to see what I can do."
        )

    @property
    def cleared_text(self) -> str:
        """Text returned when the conversation is cleared with /reset."""
        return "🧹 Conversation cleared - let's start fresh. What can I do for you?"

    @property
    def unsupported_text(self) -> str:
        """Text returned for media or non-text messages."""
        return (
            "I can only read text messages for now. "
            "Please type your question and I'll be happy to help 🙂"
        )

    @property
    def fallback_text(self) -> str:
        """Text returned if the LLM cannot be reached."""
        return (
            "Sorry, I couldn't reach my brain just now 🤖💤 "
            "Please send that again in a moment."
        )

    @property
    def custom_commands(self) -> dict[str, Callable[[Any], str]]:
        """Map of slash command strings (lowercase) to handler functions.

        Example:
            {
                "/services": lambda: "Our services: ...",
                "/hours": lambda: "We are open Mon-Sat 9am-8pm.",
            }

        Handlers may take a single argument (the db, which is None in a
        personal-bot setup) or be plain callables / strings.
        """
        return {}
