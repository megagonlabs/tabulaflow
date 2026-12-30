from __future__ import annotations

import asyncio
from pathlib import Path
import sys

import pytest
from textual.app import App
from textual.widgets import Static

from tabulaflow.agents.chat import ChatSession
from tabulaflow.app import claude_code
from tabulaflow.app.config import (
    AppConfig,
    ClaudeCodePreference,
    LLMConfig,
    LLMRoleConfig,
    load_app_config,
    save_app_config,
)
from tabulaflow.app.credentials import APIKeyStore, selected_api_key
from tabulaflow.app.providers import provider_spec
from tabulaflow.app.tui.screens.providers import APIKeyScreen, ConnectionSelection
from tabulaflow.data.registry import DataConnectorRegistry


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    program = tmp_path / "claude"
    program.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, sys
from pathlib import Path
state = Path(__file__).with_name('state')
assert 'ANTHROPIC_API_KEY' not in os.environ and 'ANTHROPIC_BASE_URL' not in os.environ
if sys.argv[1:] == ['auth', 'status', '--json']:
    method = state.read_text() if state.exists() else 'none'
    print(json.dumps(dict(loggedIn=method!='none', authMethod=method, email='user@example.com', subscriptionType='max')))
    sys.exit(int(method=='none'))
assert sys.argv[1:] == ['auth', 'login'] and not state.exists()
print('Sign in at https://claude.ai/authorize', flush=True)
assert input() == 'test-code'
state.write_text('claude.ai')
"""
    )
    program.chmod(0o700)
    monkeypatch.setattr(claude_code, "_executable", lambda: str(program))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.invalid")
    return tmp_path / "state"


async def test_manual_login_and_reuse(cli: Path) -> None:
    login = claude_code.ClaudeLogin()

    def submit(url: str) -> None:
        assert url == "https://claude.ai/authorize"
        login.submit("test-code")

    result = await asyncio.wait_for(login.login(submit), 5)
    assert result.label == "user@example.com · Max"
    assert await claude_code.account() == result


async def test_cancel_login(cli: Path) -> None:
    started = asyncio.Event()
    task = asyncio.create_task(claude_code.ClaudeLogin().login(lambda _: started.set()))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not cli.exists()


async def test_reject_non_subscription(cli: Path) -> None:
    cli.write_text("api_key")
    with pytest.raises(claude_code.ClaudeCodeError, match="subscription"):
        await claude_code.account()


@pytest.mark.parametrize("early", [True, False])
async def test_select_shared_login(cli: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, early: bool) -> None:
    cli.write_text("claude.ai")
    ready = asyncio.Event()
    checks = 0
    original = claude_code.account

    async def check() -> claude_code.ClaudeAccount | None:
        nonlocal checks
        checks += 1
        await ready.wait()
        return await original()

    monkeypatch.setattr(claude_code, "account", check)
    store = APIKeyStore(tmp_path / "credentials.json")
    provider = provider_spec("anthropic")
    selected: asyncio.Future[ConnectionSelection | None] = asyncio.get_running_loop().create_future()

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(APIKeyScreen(provider, credential_store=store), selected.set_result)

    app = TestApp()
    async with app.run_test() as pilot:
        label = app.screen.query_one("#subscription-login-label", Static)
        assert "checking…" in str(label.render())
        if early:
            await pilot.press("down", "enter")
        ready.set()
        if not early:
            await app.workers.wait_for_complete()
            assert "Claude subscription · user@example.com · Max" in str(label.render())
            assert "❯" not in str(label.render())
            await pilot.press("down", "enter")
        preference = await asyncio.wait_for(selected, 5)
    assert checks == 1
    assert isinstance(preference, ClaudeCodePreference)
    assert not store.path.exists()
    assert selected_api_key(provider, preference, {}) is None
    settings = AppConfig(
        llm=LLMConfig(main=LLMRoleConfig(model="anthropic:claude-opus-5-5")),
        connection_preferences={"anthropic": preference},
    )
    assert settings.model_dump()["connection_preferences"] == {"anthropic": {"source": "claude-code"}}
    path = str(tmp_path / "app_config.json")
    save_app_config(settings, path)
    runtime = load_app_config(path).runtime_config
    assert runtime is not None
    assert runtime.main.model == "claude-agent:claude-opus-5-5"
    assert runtime.subagent.model == "claude-agent:claude-sonnet-5-5"


async def test_claude_agent_runtime() -> None:
    pytest.importorskip("claude_agent_sdk")
    async with ChatSession(
        DataConnectorRegistry(), model="claude-agent:sonnet", reasoning="medium", subagent_model="claude-agent:sonnet"
    ) as chat:
        assert chat.resolve_api_keys() == (None, None)
        tool = chat._tools.add_canonical_name
        assert tool.max_concurrency == 2
        chat.set_fanout_concurrency(20)
        assert tool.max_concurrency == 20
        await chat.activate_llm_profile(
            model="test", reasoning="medium", subagent_model="test", subagent_reasoning="medium", use_apply_patch=False
        )
        assert tool.max_concurrency == 20
