from __future__ import annotations

from datetime import datetime, timedelta, timezone

from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError

from tabulaflow.app.chatgpt_usage import describe_reset
from tabulaflow.app.tui.app import LLM_UNAVAILABLE_MESSAGE, _format_agent_turn_failure
from tabulaflow.agents.llm import model_label


def test_llm_unavailable_message_is_provider_neutral() -> None:
    assert LLM_UNAVAILABLE_MESSAGE == ("Configure models in /config. Data connections and browsing remain available.")
    assert "Anthropic" not in LLM_UNAVAILABLE_MESSAGE
    assert "ANTHROPIC_API_KEY" not in LLM_UNAVAILABLE_MESSAGE
    assert "AnthropicProvider" not in LLM_UNAVAILABLE_MESSAGE


def test_model_label_removes_provider_namespaces_and_release_date() -> None:
    assert model_label("openai:gpt-5.6-sol") == "gpt-5.6-sol"
    assert model_label("openai:gpt-5-2025-08-07") == "gpt-5"
    assert model_label("anthropic:claude-sonnet-4-5-20250929") == "claude-sonnet-4-5"
    assert model_label("fireworks:accounts/fireworks/models/kimi-k3") == "kimi-k3"
    assert model_label("together:owner/model") == "model"
    assert model_label("test") == "test"


def test_agent_turn_failure_shows_provider_and_http_status() -> None:
    error = ModelHTTPError(429, "gpt-5", {"error": "sensitive provider body"})

    assert _format_agent_turn_failure(error, model="openai-responses:gpt-5") == (
        "Model provider (openai-responses) request failed (HTTP 429): Rate limit exceeded. Wait and retry."
    )


def test_agent_turn_failure_explains_a_reached_chatgpt_usage_limit() -> None:
    resets_at = datetime.now(timezone.utc) + timedelta(days=20)
    error = ModelHTTPError(
        429, "gpt-6-luna", {"type": "usage_limit_reached", "plan_type": "free", "resets_at": int(resets_at.timestamp())}
    )
    reset = describe_reset(resets_at.replace(microsecond=0), now=datetime.now().astimezone())

    assert _format_agent_turn_failure(error, model="openai-codex:gpt-6-luna") == (
        f"ChatGPT usage limit reached (Free plan). Resets {reset}. Switch provider in /config."
    )


def test_agent_turn_failure_classifies_chained_connection_error() -> None:
    class APIConnectionError(Exception):
        pass

    error = ModelAPIError("claude-sonnet", "Connection error.")
    error.__cause__ = APIConnectionError("DNS lookup included internal details")

    assert _format_agent_turn_failure(error, model="anthropic:claude-sonnet") == (
        "Couldn’t connect to model provider (anthropic). "
        "Check your network, proxy, and provider endpoint, then retry."
    )


def test_agent_turn_failure_classifies_chained_timeout() -> None:
    error = ModelAPIError("gemini", "Request failed.")
    error.__cause__ = TimeoutError("internal timeout detail")

    assert _format_agent_turn_failure(error, model="google-cloud:gemini") == (
        "Model provider (google-cloud) request timed out after retries. Try again."
    )


def test_agent_turn_failure_preserves_non_model_error() -> None:
    assert _format_agent_turn_failure(RuntimeError("agent failure detail"), model="openai:gpt-5") == (
        "agent failure detail."
    )
