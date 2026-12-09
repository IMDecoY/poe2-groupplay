from __future__ import annotations


class LlmError(Exception):
    """Base class for LLM backend failures."""


class ExtractionError(LlmError):
    """The model's output could not be parsed/validated (after repair)."""


class BackendUnavailable(LlmError):
    """The backend cannot be used right now (missing binary, usage limit...)."""


class RedditApiError(Exception):
    """The Reddit API refused or failed; callers log it and fall back."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RedditRateLimited(RedditApiError):
    """HTTP 429 (or a cooldown after one)."""


class RedditServerError(RedditApiError):
    """HTTP 5xx (or a cooldown after one)."""
