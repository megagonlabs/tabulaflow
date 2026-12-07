from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic_ai.exceptions import UserError
from pydantic_ai.models.openai_codex import OpenAICodexModel
from pydantic_ai.providers.openai_codex import OpenAICodexCredentials, OpenAICodexCredentialSource

from tabulaflow.agents.chat.session import ChatSession
from tabulaflow.agents.llm import _build_base, make_model_settings, uses_openai_responses
from tabulaflow.agents.runtime import (
    _reset_agent_runtime_for_tests,
    set_openai_codex_credentials,
)
from tabulaflow.app.config import model_supports_apply_patch


class _Source(OpenAICodexCredentialSource):
    async def load(self) -> OpenAICodexCredentials:
        return OpenAICodexCredentials(access_token="access", refresh_token="refresh", account_id="account")

    async def save(self, credentials: OpenAICodexCredentials) -> None:
        pass


@pytest.fixture(autouse=True)
async def reset_runtime() -> AsyncIterator[None]:
    await _reset_agent_runtime_for_tests()
    yield
    await _reset_agent_runtime_for_tests()


def test_selected_credentials_serve_openai_codex_models() -> None:
    source = _Source()
    set_openai_codex_credentials(source)

    model = _build_base("openai-codex:gpt-5.6-sol")

    assert isinstance(model, OpenAICodexModel)
    assert model.model_name == "gpt-5.6-sol"
    assert model.provider._credential_source is source  # type: ignore[union-attr]
    assert ChatSession._api_key_from_model(model) is None


def test_openai_codex_models_default_to_the_codex_cli_login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    with pytest.raises(UserError, match="codex login"):
        _build_base("openai-codex:gpt-5.6-sol")


def test_openai_codex_models_use_openai_responses_settings() -> None:
    assert uses_openai_responses("openai-codex:gpt-5.6-sol")
    assert model_supports_apply_patch("openai-codex:gpt-5.6-sol")
    assert make_model_settings(model="openai-codex:gpt-5.6-sol", reasoning="high") == {
        "thinking": "high",
        "openai_reasoning_summary": "detailed",
    }
