"""Usage limits of a ChatGPT account, as the Codex backend reports them."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from openai import OpenAIError
from pydantic import BaseModel, ValidationError
from pydantic_ai.providers.openai_codex import (
    CredentialsRefreshError,
    OpenAICodexCredentialSource,
    OpenAICodexProvider,
)

from tabulaflow.app.credentials import ChatGPTAccountMissingError

CHATGPT_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CHATGPT_USAGE_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class UsageWindow:
    """One usage limit, such as a 5-hour or a 30-day window."""

    used_percent: int
    seconds: int
    resets_at: datetime


@dataclass(frozen=True)
class ChatGPTUsage:
    """A ChatGPT account's plan and how much of each usage limit it has used."""

    plan: str
    windows: tuple[UsageWindow, ...]
    limit_reached: bool = False

    @property
    def closest_window(self) -> UsageWindow | None:
        """Return the window nearest its limit."""
        return max(self.windows, key=lambda window: window.used_percent, default=None)


@dataclass(frozen=True)
class UsageLimitReached:
    """A request refused because the account's usage limit is reached."""

    plan: str | None
    resets_at: datetime | None


class _Window(BaseModel):
    used_percent: int
    limit_window_seconds: int
    reset_at: int


class _RateLimit(BaseModel):
    limit_reached: bool = False
    primary_window: _Window | None = None
    secondary_window: _Window | None = None


class _UsagePayload(BaseModel):
    plan_type: str
    rate_limit: _RateLimit | None = None


async def fetch_chatgpt_usage(credentials: OpenAICodexCredentialSource) -> ChatGPTUsage | None:
    """Fetch a ChatGPT account's usage without making a model request.

    Args:
        credentials: The account's credential source, which receives refreshed tokens.

    Returns:
        The account's usage, or None when it cannot be fetched.
    """
    try:
        async with OpenAICodexProvider(credential_source=credentials) as provider:
            client = provider.client.with_options(max_retries=0, timeout=CHATGPT_USAGE_TIMEOUT_SECONDS)
            body = await client.get(CHATGPT_USAGE_URL, cast_to=bytes)
        payload = _UsagePayload.model_validate_json(body)
    except (ChatGPTAccountMissingError, CredentialsRefreshError, OpenAIError, ValidationError):
        return None
    rate_limit = payload.rate_limit or _RateLimit()
    windows = tuple(
        UsageWindow(window.used_percent, window.limit_window_seconds, _timestamp(window.reset_at))
        for window in (rate_limit.primary_window, rate_limit.secondary_window)
        if window is not None
    )
    return ChatGPTUsage(_plan_name(payload.plan_type), windows, rate_limit.limit_reached)


def usage_limit_reached(error: BaseException) -> UsageLimitReached | None:
    """Recognize a model request refused because the ChatGPT usage limit is reached.

    Args:
        error: An error raised by a model request.

    Returns:
        The plan and reset time the refusal reports, or None for any other error.
    """
    body = getattr(error, "body", None)
    if getattr(error, "status_code", None) != 429 or not isinstance(body, Mapping):
        return None
    detail = body.get("error", body)
    if not isinstance(detail, Mapping) or detail.get("type") != "usage_limit_reached":
        return None
    plan, resets_at = detail.get("plan_type"), detail.get("resets_at")
    return UsageLimitReached(
        _plan_name(plan) if isinstance(plan, str) else None,
        _timestamp(resets_at) if isinstance(resets_at, int) else None,
    )


def describe_reset(resets_at: datetime, *, now: datetime) -> str:
    """Name a reset time briefly: a clock time within a day, otherwise a date.

    Args:
        resets_at: When the limit resets.
        now: The current time, in the zone to describe the reset in.

    Returns:
        A time such as ``3:40 PM`` or a date such as ``Jan 8``.
    """
    local = resets_at.astimezone(now.tzinfo)
    if (local - now).total_seconds() < 24 * 60 * 60:
        return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"
    return f"{local:%b} {local.day}"


def describe_window(seconds: int) -> str:
    """Name a usage window by its length, such as ``5-hour``, ``weekly``, or ``30-day``."""
    if seconds == 7 * 24 * 60 * 60:
        return "weekly"
    if seconds % (24 * 60 * 60) == 0:
        return f"{seconds // (24 * 60 * 60)}-day"
    if seconds % (60 * 60) == 0:
        return f"{seconds // (60 * 60)}-hour"
    return f"{seconds // 60}-minute"


def _plan_name(plan_type: str) -> str:
    return plan_type.replace("_", " ").title()


def _timestamp(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, tz=timezone.utc)
