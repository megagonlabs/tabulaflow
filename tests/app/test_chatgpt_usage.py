from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx2
import pytest
from pydantic_ai.exceptions import ModelHTTPError

from tabulaflow.app.chatgpt_usage import (
    ChatGPTUsage,
    UsageLimitReached,
    UsageWindow,
    describe_reset,
    describe_window,
    fetch_chatgpt_usage,
    usage_limit_reached,
)
from tabulaflow.app.credentials import ChatGPTAccount, ChatGPTAccountStore, SavedChatGPTAccount

_Requests = Callable[[Callable[[httpx2.Request], httpx2.Response]], list[httpx2.Request]]
_RESET = 1799209101
_RESET_AT = datetime.fromtimestamp(_RESET, tz=timezone.utc)


def _account(tmp_path: Path) -> SavedChatGPTAccount:
    store = ChatGPTAccountStore(tmp_path / "credentials.json")
    account = store.save(ChatGPTAccount(account_id="account-1", access_token="access", refresh_token="refresh"))
    return SavedChatGPTAccount(store, account.id)


def _window(used: int, seconds: int) -> dict[str, int]:
    return {"used_percent": used, "limit_window_seconds": seconds, "reset_after_seconds": 60, "reset_at": _RESET}


async def test_usage_is_read_from_the_accounts_usage_endpoint(tmp_path: Path, requests: _Requests) -> None:
    payload = {
        "plan_type": "plus",
        "rate_limit": {
            "allowed": True,
            "limit_reached": False,
            "primary_window": _window(12, 18000),
            "secondary_window": _window(30, 604800),
        },
        "credits": {"has_credits": False},
    }
    seen = requests(lambda request: httpx2.Response(200, json=payload))

    usage = await fetch_chatgpt_usage(_account(tmp_path))

    assert usage == ChatGPTUsage(
        "Plus", (UsageWindow(12, 18000, _RESET_AT), UsageWindow(30, 604800, _RESET_AT)), limit_reached=False
    )
    assert usage.closest_window == UsageWindow(30, 604800, _RESET_AT)
    [request] = seen
    assert str(request.url) == "https://chatgpt.com/backend-api/wham/usage"
    assert request.headers["authorization"] == "Bearer access"
    assert request.headers["chatgpt-account-id"] == "account-1"


@pytest.mark.parametrize(
    "response",
    [httpx2.Response(500), httpx2.Response(200, content=b"not json"), httpx2.Response(200, json={"rate_limit": {}})],
    ids=["error", "not-json", "unexpected"],
)
async def test_unavailable_usage_is_none(tmp_path: Path, requests: _Requests, response: httpx2.Response) -> None:
    requests(lambda request: response)

    assert await fetch_chatgpt_usage(_account(tmp_path)) is None


async def test_removed_account_has_no_usage(tmp_path: Path, requests: _Requests) -> None:
    seen = requests(lambda request: httpx2.Response(200, json={"plan_type": "free"}))
    store = ChatGPTAccountStore(tmp_path / "credentials.json")

    assert await fetch_chatgpt_usage(SavedChatGPTAccount(store, "missing")) is None
    assert seen == []


@pytest.mark.parametrize(
    "body",
    [
        {"type": "usage_limit_reached", "plan_type": "free", "resets_at": _RESET},
        {"error": {"type": "usage_limit_reached", "plan_type": "free", "resets_at": _RESET}},
    ],
    ids=["unwrapped", "wrapped"],
)
def test_usage_limit_refusal_is_recognized(body: dict[str, object]) -> None:
    error = ModelHTTPError(429, "gpt-6-luna", body)

    assert usage_limit_reached(error) == UsageLimitReached("Free", _RESET_AT)


@pytest.mark.parametrize(
    "error",
    [
        ModelHTTPError(429, "gpt-6-luna", {"code": "rate_limit_exceeded"}),
        ModelHTTPError(500, "gpt-6-luna", {"type": "usage_limit_reached"}),
        ValueError("usage_limit_reached"),
    ],
    ids=["rate-limit", "other-status", "other-error"],
)
def test_other_errors_are_not_usage_limits(error: Exception) -> None:
    assert usage_limit_reached(error) is None


def test_resets_within_a_day_show_the_time_and_later_ones_the_date() -> None:
    now = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)

    assert describe_reset(now + timedelta(hours=6, minutes=40), now=now) == "3:40 PM"
    assert describe_reset(now + timedelta(days=29), now=now) == "Jan 8"


@pytest.mark.parametrize(
    ("seconds", "label"),
    [(18000, "5-hour"), (604800, "weekly"), (2592000, "30-day"), (5400, "90-minute")],
)
def test_windows_are_named_by_length(seconds: int, label: str) -> None:
    assert describe_window(seconds) == label
