from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from typing import cast
from pathlib import Path

import pytest
from textual.app import App
from textual.content import Content
from textual.screen import Screen
from textual.style import Style
from textual.widget import Widget
from textual.widgets import Input, Static

from tabulaflow.app.config import (
    SUBAGENT_AUTO,
    APIKeyPreference,
    ChatGPTPreference,
    ClaudeCodePreference,
    ConnectionPreference,
    EndpointConnection,
    LLMConfig,
    LLMRoleConfig,
    SubagentConfig,
    AppConfig,
    load_app_config,
    save_app_config,
)
from tabulaflow.app.chatgpt_usage import ChatGPTUsage, UsageWindow, describe_reset
from tabulaflow.app.credentials import APIKeyStore, ChatGPTAccount, ChatGPTAccountStore
from tabulaflow.app.model_catalog import (
    ChatGPTDiscoveryResult,
    ChatGPTModelDiscovery,
    VLLMDiscoveryResult,
    VLLMModelDiscovery,
)
from tabulaflow.app.providers import PROVIDER_SPECS, provider_spec
from tabulaflow.app.tui.screens.config import (
    _FIELD_LABELS,
    ConfigScreen,
    ModelConnection,
    ModelPickerScreen,
    connect_first_model,
    connect_model,
)
from tabulaflow.app.tui.screens.providers import (
    APIKeySelection,
    APIKeyScreen,
    ProviderConnection,
    ProviderConnectionScreen,
    ProviderPickerScreen,
    VLLMConnectionScreen,
    VLLMConnectionSelection,
)
from tabulaflow.app.tui.theme import ACCENT_BOLD, ACCENT_RGB

_TEST_MODEL_CATALOG = (
    "openai:gpt-6-astra",
    "anthropic:claude-sonnet-5",
    *(f"openai:model-{index}" for index in range(40)),
)


@pytest.fixture(autouse=True)
def _clear_provider_api_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    async def signed_out() -> None:
        return None

    monkeypatch.setattr("tabulaflow.app.claude_code.account", signed_out)
    for provider in PROVIDER_SPECS:
        for variable in provider.api_key_vars:
            monkeypatch.delenv(variable, raising=False)


@pytest.fixture(autouse=True)
def _stub_local_model_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test_catalog() -> tuple[str, ...]:
        return _TEST_MODEL_CATALOG

    monkeypatch.setattr("tabulaflow.app.tui.screens.config.load_local_model_catalog", test_catalog)


_CONFIG = LLMConfig(
    main=LLMRoleConfig(model="openai:gpt-5.6-sol", effort="medium"),
    subagent=SubagentConfig(model="openai:gpt-5.4-mini", effort="low"),
)


class _VLLMDiscovery(VLLMModelDiscovery):
    def __init__(
        self,
        *,
        base_url: str = "",
        result: VLLMDiscoveryResult | None = None,
        endpoint_label: str | None = None,
    ) -> None:
        self.base_url = base_url
        self.endpoint_label = endpoint_label
        self._result = result

    def configure(self, base_url: str, api_key: str, result: VLLMDiscoveryResult | None = None) -> None:
        self.base_url = base_url
        self.endpoint_label = base_url
        self._result = result

    def result(self) -> VLLMDiscoveryResult | None:
        return self._result

    async def warm(self) -> VLLMDiscoveryResult | None:
        return self._result


class _App(App[None]):
    def __init__(self, screen: ConfigScreen) -> None:
        super().__init__()
        self.screen_to_open = screen
        self.results: list[AppConfig | None] = []

    def on_mount(self) -> None:
        self.push_screen(self.screen_to_open, self.results.append)


def _text(screen: Widget, selector: str) -> str:
    return str(screen.query_one(selector, Static).render())


async def _no_usage(_account_id: str) -> ChatGPTUsage | None:
    return None


def _option_text(screen: ModelPickerScreen) -> str:
    options = str(screen.query_one("#model-options", Static).render()).rstrip("\n")
    auto = screen.query_one("#model-picker-auto", Static)
    return f"{auto.render()}\n{options}" if auto.display else options


def _settings(screen: ConfigScreen) -> LLMConfig:
    settings = screen._llm
    assert settings is not None
    return settings


def _active_screen(app: App[None]) -> Screen[object]:
    return app.screen


async def test_config_screen_shows_role_fields_and_exact_identifiers(tmp_path: Path) -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG), credential_store=APIKeyStore(tmp_path / "credentials.json"))
    async with _App(screen).run_test() as pilot:
        await pilot.pause()
        assert _text(screen, "#field-provider") == f"❯ {'Model provider':<20}OpenAI · no API key"
        assert _text(screen, "#field-main-model") == f"  {'Model':<20}gpt-5.6-sol"
        assert _text(screen, "#field-main-effort") == f"  {'Effort':<20}‹ medium ›"
        assert _text(screen, "#field-subagent-model") == f"  {'Subagent model':<20}gpt-5.4-mini"
        assert _text(screen, "#field-subagent-effort") == f"  {'Subagent effort':<20}‹ low ›"
        assert _text(screen, "#field-concurrency").endswith("‹ 50 (auto) ›")
        assert _text(screen, "#field-request-limit") == f"  {'Request limit':<20}‹ 300/min ›"
        assert not list(screen.query("#config-credentials"))
        rendered = {str(widget.render()) for widget in screen.query(Static)}
        assert "MAIN AGENT" not in rendered
        assert "SUBAGENT" not in rendered


async def test_chatgpt_provider_row_names_the_account(tmp_path: Path) -> None:
    store = APIKeyStore(tmp_path / "credentials.json")
    account = ChatGPTAccountStore(store.path).save(
        ChatGPTAccount(account_id="account-1", email="user@example.com", access_token="a", refresh_token="r")
    )
    preferences: dict[str, ConnectionPreference] = {
        "openai": ChatGPTPreference(source="chatgpt", credential_id=account.id)
    }
    screen = ConfigScreen(
        AppConfig(llm=_CONFIG, connection_preferences=preferences), credential_store=store, chatgpt_usage=_no_usage
    )
    async with _App(screen).run_test() as pilot:
        await pilot.pause()
        assert _text(screen, "#field-provider") == f"❯ {'Model provider':<20}ChatGPT account · user@example.com"


_LATER = datetime.now(timezone.utc) + timedelta(days=20)


@pytest.mark.parametrize(
    ("usage", "line"),
    [
        (ChatGPTUsage("Free", (UsageWindow(1, 2592000, _LATER),)), "Free · 30-day 1% used"),
        (
            ChatGPTUsage("Plus", (UsageWindow(12, 18000, _LATER), UsageWindow(30, 604800, _LATER))),
            "Plus · weekly 30% used",
        ),
        (ChatGPTUsage("Free", (UsageWindow(100, 2592000, _LATER),), limit_reached=True), "Free · 30-day limit reached"),
    ],
    ids=["one-window", "two-windows", "limit-reached"],
)
async def test_chatgpt_usage_is_shown_under_the_provider_row(tmp_path: Path, usage: ChatGPTUsage, line: str) -> None:
    store = APIKeyStore(tmp_path / "credentials.json")
    account = ChatGPTAccountStore(store.path).save(
        ChatGPTAccount(account_id="account-1", email="user@example.com", access_token="a", refresh_token="r")
    )
    preferences: dict[str, ConnectionPreference] = {
        "openai": ChatGPTPreference(source="chatgpt", credential_id=account.id)
    }
    requested: list[str] = []

    async def read_usage(account_id: str) -> ChatGPTUsage:
        requested.append(account_id)
        return usage

    screen = ConfigScreen(
        AppConfig(llm=_CONFIG, connection_preferences=preferences), credential_store=store, chatgpt_usage=read_usage
    )
    app = _App(screen)
    async with app.run_test() as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        reset = describe_reset(_LATER, now=datetime.now().astimezone())
        assert _text(screen, "#provider-usage") == f"{'':<22}{line} · resets {reset}"
        content = screen.query_one("#provider-usage", Static).render()
        assert isinstance(content, Content)
        style = content.get_style_at_offset(len(str(content)) - 1)
        assert bool(style.dim) is not usage.limit_reached
        assert requested == [account.id]


async def test_api_key_connections_show_no_usage(tmp_path: Path) -> None:
    requested: list[str] = []

    async def read_usage(account_id: str) -> None:
        requested.append(account_id)

    screen = ConfigScreen(
        AppConfig(llm=_CONFIG), credential_store=APIKeyStore(tmp_path / "credentials.json"), chatgpt_usage=read_usage
    )
    app = _App(screen)
    async with app.run_test() as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert not screen.query_one("#provider-usage", Static).display
        assert requested == []


@pytest.mark.parametrize(
    ("environment_key", "saved_key", "preference", "detail"),
    [
        ("sk-environment-1234", None, None, "API key sk-***1234"),
        (
            "sk-environment-1234",
            "sk-saved-key-5678",
            APIKeyPreference(source="saved", variable="OPENAI_API_KEY"),
            "API key sk-***5678",
        ),
        (None, "sk-saved-key-5678", None, "API key sk-***5678"),
        (None, None, None, "no API key"),
    ],
    ids=["environment", "selected-saved", "saved-fallback", "missing"],
)
async def test_provider_row_names_the_api_key_in_use(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    environment_key: str | None,
    saved_key: str | None,
    preference: APIKeyPreference | None,
    detail: str,
) -> None:
    if environment_key is not None:
        monkeypatch.setenv("OPENAI_API_KEY", environment_key)
    store = APIKeyStore(tmp_path / "credentials.json")
    if saved_key is not None:
        store.save("OPENAI_API_KEY", saved_key)
    preferences: dict[str, ConnectionPreference] = {"openai": preference} if preference is not None else {}
    screen = ConfigScreen(AppConfig(llm=_CONFIG, connection_preferences=preferences), credential_store=store)
    async with _App(screen).run_test() as pilot:
        await pilot.press("down")
        row = screen.query_one("#field-provider", Static).render()
        assert isinstance(row, Content)
        assert str(row) == f"  {'Model provider':<20}OpenAI · {detail}"
        detail_style = row.get_style_at_offset(len(str(row)) - 1)
        assert bool(detail_style.dim) is (detail != "no API key")


async def test_provider_row_shortens_a_long_detail_in_the_middle(tmp_path: Path) -> None:
    store = APIKeyStore(tmp_path / "credentials.json")
    email = "firstname.lastname.with.a.long.team.name@example-company.com"
    account = ChatGPTAccountStore(store.path).save(
        ChatGPTAccount(account_id="account-1", email=email, access_token="a", refresh_token="r")
    )
    preferences: dict[str, ConnectionPreference] = {
        "openai": ChatGPTPreference(source="chatgpt", credential_id=account.id)
    }
    screen = ConfigScreen(
        AppConfig(llm=_CONFIG, connection_preferences=preferences), credential_store=store, chatgpt_usage=_no_usage
    )
    async with _App(screen).run_test(size=(70, 20)) as pilot:
        await pilot.pause()
        row = _text(screen, "#field-provider")
        assert row.startswith(f"❯ {'Model provider':<20}ChatGPT account · firstname")
        assert row.endswith("company.com")
        assert "…" in row and email not in row
        assert len(row) <= screen.query_one("#field-provider", Static).content_size.width


class _ChatGPTDiscovery(ChatGPTModelDiscovery):
    def __init__(self, models: tuple[str, ...]) -> None:
        self._models = models

    async def saved(self, account_id: str) -> tuple[str, ...] | None:
        return self._models

    async def discover(self, account_id: str) -> ChatGPTDiscoveryResult:
        return ChatGPTDiscoveryResult(self._models)


@pytest.mark.parametrize(
    ("offered", "expected"),
    [
        (("openai:gpt-6-luna", "openai:gpt-6.2-sol"), "openai:gpt-6.2-sol"),
        (("openai:gpt-6-luna", "openai:gpt-5.6-luna"), "openai:gpt-6-luna"),
    ],
    ids=["still-offered", "no-longer-offered"],
)
async def test_reconnecting_keeps_the_model_only_while_the_connection_offers_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offered: tuple[str, ...], expected: str
) -> None:
    preferences: dict[str, ConnectionPreference] = {
        "openai": ChatGPTPreference(source="chatgpt", credential_id="account-1")
    }
    picker_opened = asyncio.Event()
    done = asyncio.Event()
    results: list[object] = []

    async def reconnect(
        _app: object,
        _provider: object,
        prefs: dict[str, ConnectionPreference],
        endpoints: dict[str, EndpointConnection],
        **_kwargs: object,
    ) -> object:
        return ProviderConnection(dict(prefs), dict(endpoints))

    original_on_mount = ModelPickerScreen.on_mount

    def on_mount(picker: ModelPickerScreen) -> None:
        original_on_mount(picker)
        picker_opened.set()

    monkeypatch.setattr("tabulaflow.app.tui.screens.config.connect_provider", reconnect)
    monkeypatch.setattr(ModelPickerScreen, "on_mount", on_mount)

    class ConnectApp(App[None]):
        def on_mount(self) -> None:
            self.run_worker(self._connect())

        async def _connect(self) -> None:
            results.append(
                await connect_model(
                    self,
                    preferences,
                    {},
                    current_model="openai:gpt-6.2-sol",
                    credential_store=APIKeyStore(tmp_path / "credentials.json"),
                    chatgpt_discovery=_ChatGPTDiscovery(offered),
                )
            )
            done.set()

    app = ConnectApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, ProviderPickerScreen)
        await pilot.press("enter")
        if expected != "openai:gpt-6.2-sol":
            await asyncio.wait_for(picker_opened.wait(), timeout=2)
            await pilot.pause()
            assert _option_text(cast(ModelPickerScreen, app.screen)).splitlines()[0] == "❯   gpt-6-luna  (recommended)"
            await pilot.press("enter")
        await asyncio.wait_for(done.wait(), timeout=2)

    assert not picker_opened.is_set() or expected != "openai:gpt-6.2-sol"
    assert results == [ModelConnection(expected, preferences, {})]


async def test_request_rate_cycles_through_presets() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press(*["down"] * 6, "right")
        assert _text(screen, "#field-concurrency").endswith("‹ 100 (auto) ›")
        await pilot.press("escape")
        await pilot.pause()

    result = app.results[0]
    assert result is not None and result.llm_config is not None
    assert result.llm_config.requests_per_minute == 600


async def test_claude_parallelism_replaces_request_limit(tmp_path: Path) -> None:
    config = AppConfig(
        llm=LLMConfig(main=LLMRoleConfig(model="anthropic:claude-opus-5-5")),
        connection_preferences={"anthropic": ClaudeCodePreference(source="claude-code")},
    )
    screen = ConfigScreen(config)
    app = _App(screen)
    async with app.run_test() as pilot:
        assert not screen.query_one("#field-request-limit").display
        await pilot.press(*["down"] * 5)
        row = screen.query_one("#field-concurrency", Static).render()
        assert isinstance(row, Content)
        assert str(row).endswith("‹ 2 (auto) ›")
        rendered = screen._render_field("concurrency", cursor=True, width=80)
        assert not rendered.get_style_at_offset(app.console, rendered.plain.index("2")).dim
        assert rendered.get_style_at_offset(app.console, rendered.plain.index("(auto)")).dim
        await pilot.press("left", "left")
        assert _text(screen, "#field-concurrency").endswith("‹ 4 ›")
        await pilot.press("escape")
    result = app.results[0]
    assert result is not None
    path = str(tmp_path / "app_config.json")
    save_app_config(result, path)
    saved = load_app_config(path)
    assert saved.requests_per_minute is None
    runtime = saved.runtime_config
    assert runtime is not None and runtime.fanout_concurrency == 4


async def test_config_title_and_spacing_match_the_plain_style() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    async with _App(screen).run_test() as pilot:
        await pilot.pause()
        title = screen.query_one("#config-title", Static).render()
        assert isinstance(title, Content)
        title_style = title.get_style_at_offset(0)
        assert title_style.bold
        assert title_style.foreground is None
        assert str(screen.query("#config-body > Static").nodes[1].render()) == ""


async def test_config_hint_omits_navigation_arrows() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    async with _App(screen).run_test() as pilot:
        await pilot.pause()
        hint = _text(screen, "#config-hint")
        assert "Esc Back    " in hint
        assert "↑↓" not in hint
        assert "Navigate" not in hint
        assert "Enter Change" in hint
        await pilot.press("down", "down")
        assert "←→ Change" in _text(screen, "#config-hint")


async def test_fields_are_edited_and_applied_atomically() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        assert "(recommended)" in _option_text(picker)
        assert not list(picker.query("#model-search"))
        await pilot.press("down", "enter")
        await pilot.pause()
        assert screen.dirty
        await pilot.press("escape")
        await pilot.pause()
        result = app.results[0]
        assert result is not None and result.llm_config is not None
        assert result.llm_config.main.model == "openai:gpt-6.2-sol"
        assert result.llm_config.subagent == _CONFIG.subagent


async def test_choosing_no_model_hides_and_keeps_the_model_settings() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ProviderPickerScreen)
        assert _text(picker, "#provider-picker-title") == "Choose model provider"
        assert _text(picker, "#no-model") == "    No model  explore data only"
        await pilot.press("up", "enter")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app.screen is screen
        assert _text(screen, "#field-provider") == f"❯ {'Model provider':<20}No model · explore data only"
        assert [field for field in _FIELD_LABELS if screen.query_one(f"#field-{field}").display] == ["provider"]
        await pilot.press("down", "escape")
        await pilot.pause()

    assert app.results == [AppConfig(llm=_CONFIG, llm_enabled=False)]


@pytest.mark.parametrize("current", [AppConfig(llm=_CONFIG, llm_enabled=False), AppConfig()], ids=["off", "never"])
async def test_without_a_model_only_the_provider_row_is_shown(current: AppConfig) -> None:
    screen = ConfigScreen(current)
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("down", "down")
        await pilot.pause()
        assert screen._cursor == 0
        assert _text(screen, "#field-provider") == f"❯ {'Model provider':<20}No model · explore data only"
        assert [field for field in _FIELD_LABELS if screen.query_one(f"#field-{field}").display] == ["provider"]
        assert "Enter Change" in _text(screen, "#config-hint")

        await pilot.press("enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ProviderPickerScreen)
        assert _text(picker, "#no-model") == "❯ ● No model  explore data only"


@pytest.mark.parametrize(
    ("current", "expected"),
    [
        (AppConfig(llm=_CONFIG, llm_enabled=False), AppConfig(llm=_CONFIG)),
        (AppConfig(), AppConfig(llm=LLMConfig(main=LLMRoleConfig(model="openai:gpt-5.6-sol")))),
    ],
    ids=["restores-kept-settings", "first-model"],
)
async def test_connecting_a_model_from_no_model_shows_its_settings(
    monkeypatch: pytest.MonkeyPatch, current: AppConfig, expected: AppConfig
) -> None:
    calls: list[dict[str, object]] = []

    async def connect(_app: object, _preferences: object, _endpoints: object, **kwargs: object) -> ModelConnection:
        calls.append(kwargs)
        return ModelConnection("openai:gpt-5.6-sol", {}, {})

    monkeypatch.setattr("tabulaflow.app.tui.screens.config.connect_model", connect)
    screen = ConfigScreen(current)
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert all(screen.query_one(f"#field-{field}").display for field in _FIELD_LABELS)
        await pilot.press("escape")
        await pilot.pause()

    [call] = calls
    assert call["no_model_selected"] is True
    assert call["current_model"] == (current.llm.main.model if current.llm is not None else "")
    assert app.results == [expected]


async def test_escape_discards_clean_screen() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("escape")
        await pilot.pause()
        assert app.results == [None]


async def test_reasoning_changes_inline_with_left_and_right() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("down", "down", "right")
        await pilot.pause()
        assert "high" in _text(screen, "#field-main-effort")
        assert app.screen is screen
        await pilot.press("left", "escape")
        await pilot.pause()
        assert app.results == [None]


async def test_non_model_options_rotate() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("down", "down", "right", "right", "right")
        assert "minimal" in _text(screen, "#field-main-effort")
        await pilot.press("left")
        assert "xhigh" in _text(screen, "#field-main-effort")


async def test_model_picker_filters_without_search_input() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("down", "enter", *"astra")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        assert _text(picker, "#model-picker-title") == "Choose main model · OpenAI"
        filter_line = picker.query_one("#model-picker-filter", Static).render()
        assert isinstance(filter_line, Content)
        assert str(filter_line) == "Filter: astra"
        assert filter_line.get_style_at_offset(0).dim
        assert filter_line.get_style_at_offset(-1) == Style()
        options = _option_text(picker)
        assert "gpt-6-astra" in options
        assert "openai:" not in options
        assert "anthropic:" not in options
        assert "Change provider" not in options
        await pilot.press(*(["backspace"] * len("astra")))
        assert _text(picker, "#model-picker-filter") == "Type to filter"


async def test_model_picker_loads_only_available_models_from_current_provider() -> None:
    async def available_catalog() -> tuple[str, ...]:
        return ("fireworks:accounts/fireworks/models/kimi-k3", "anthropic:claude-sonnet-5")

    picker = ModelPickerScreen(
        "main",
        "fireworks:accounts/fireworks/models/glm-5p3",
        catalog_loader=available_catalog,
    )

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test() as pilot:
        await pilot.pause()
        options = _option_text(picker)
        assert "accounts/fireworks/models/kimi-k3" in options
        assert "fireworks:" not in options
        assert "anthropic:" not in options


async def test_long_model_ids_stay_on_one_line_and_preserve_the_full_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = "fireworks:accounts/fireworks/models/nemotron-lightning-3p5-30b-a3b"

    async def available_catalog() -> tuple[str, ...]:
        return (model, *(f"fireworks:model-{index}" for index in range(30)))

    picker = ModelPickerScreen(
        "main",
        model,
        catalog_loader=available_catalog,
        vllm_discovery=_VLLMDiscovery(),
    )
    selected: list[str | None] = []
    catalog_rendered = asyncio.Event()
    original_refresh = picker._refresh

    def track_refresh() -> None:
        original_refresh()
        if picker.size.width == 60 and "fireworks:model-29" in picker._models:
            catalog_rendered.set()

    monkeypatch.setattr(picker, "_refresh", track_refresh)

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker, selected.append)

    async with PickerApp().run_test(size=(60, 18)) as pilot:
        await asyncio.wait_for(catalog_rendered.wait(), timeout=2)
        options = _option_text(picker)
        assert model not in options
        assert "❯ ● …" in options
        assert "nemotron-lightning-3p5-30b-a3b" in options
        assert "↓" in options
        assert all(len(line) <= 54 for line in options.splitlines())

        await pilot.press("enter")
        await pilot.pause()

    assert selected == [model]


async def test_model_picker_marks_the_current_model_independently_of_the_cursor() -> None:
    current = "fireworks:accounts/fireworks/models/kimi-k3"
    alternative = "fireworks:accounts/fireworks/models/glm-5p3"

    async def available_catalog() -> tuple[str, ...]:
        return (current, alternative)

    picker = ModelPickerScreen("main", current, catalog_loader=available_catalog)

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test() as pilot:
        await pilot.pause()
        await pilot.press("down")
        options = _option_text(picker)

    assert "  ● accounts/fireworks/models/kimi-k3" in options
    assert "❯   accounts/fireworks/models/glm-5p3" in options


async def test_model_picker_title_shows_provider_and_filter_guidance_has_its_own_line() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("down", "enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        title = picker.query_one("#model-picker-title", Static).render()
        assert isinstance(title, Content)
        assert str(title) == "Choose main model · OpenAI"
        title_style = title.get_style_at_offset(0)
        context_style = title.get_style_at_offset(-1)
        assert title_style.bold
        assert title_style.foreground is None
        assert context_style == Style.parse("dim")
        filter_line = picker.query_one("#model-picker-filter", Static).render()
        assert isinstance(filter_line, Content)
        assert str(filter_line) == "Type to filter"
        assert filter_line.get_style_at_offset(0) == Style.parse("dim")
        assert not picker.query_one("#model-picker-auto", Static).display
        hint = str(picker.query_one("#model-picker-hint", Static).render())
        assert "Navigate" not in hint
        assert "Type" not in hint

        await pilot.press("escape", "down", "down", "enter")
        await pilot.pause()
        assert str(app.screen.query_one("#model-picker-title", Static).render()).startswith("Choose subagent model")


async def test_filter_offers_a_custom_model_for_the_current_provider() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("down", "enter", *"gpt-9-preview")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        assert _option_text(picker).splitlines() == ["❯   Use gpt-9-preview  (custom)"]
        assert _text(picker, "#model-picker-filter") == "Filter: gpt-9-preview"

        await pilot.press("enter")
        await pilot.pause()
        assert app.screen is screen
        assert _settings(screen).main.model == "openai:gpt-9-preview"


@pytest.mark.parametrize(
    ("typed", "expected"), [("openai:gpt-9", "openai:gpt-9"), ("ft:gpt-9:org", "openai:ft:gpt-9:org")]
)
def test_custom_model_accepts_the_current_provider_prefix(typed: str, expected: str) -> None:
    picker = ModelPickerScreen("main", "openai:gpt-5.6-sol")
    picker._filter = typed

    assert picker._custom_model == expected


async def test_model_picker_shows_when_vllm_is_not_connected() -> None:
    discovery = _VLLMDiscovery()
    picker = ModelPickerScreen("main", "vllm:Qwen/Qwen3-8B", vllm_discovery=discovery)

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test() as pilot:
        await pilot.pause()
        options = _option_text(picker)
        assert "\n\n\n  vLLM · no endpoint connected" in options


async def test_model_picker_lists_discovered_vllm_models() -> None:
    discovery = _VLLMDiscovery(
        base_url="http://localhost:8000/v1",
        result=VLLMDiscoveryResult(models=("vllm:Qwen/Qwen3-8B",)),
        endpoint_label="localhost:8000/v1",
    )
    picker = ModelPickerScreen("main", "vllm:Qwen/Qwen3-8B", vllm_discovery=discovery)

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test() as pilot:
        await pilot.pause()
        options = _option_text(picker)
        assert "Qwen/Qwen3-8B" in options
        assert "vllm:" not in options
        assert "openai:" not in options
        await pilot.press(*"vllm")
        assert "Qwen/Qwen3-8B" in _option_text(picker)


@pytest.mark.parametrize(
    ("base_url", "region"),
    [("https://api.kimi.ai/coding/v1", "Global"), ("https://api.kimi.com/coding/v1", "Mainland China")],
)
async def test_model_picker_lists_documented_kimi_subscription_models(base_url: str, region: str) -> None:
    connection = EndpointConnection(base_url=base_url, source="saved")
    picker = ModelPickerScreen(
        "main",
        "moonshotai:k3.1-pro",
        endpoint_connections={"moonshotai": connection},
    )

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test() as pilot:
        await pilot.pause()
        options = _option_text(picker)
        assert "k3.1-pro  (recommended)" in options
        assert "k3.1-pro-highspeed" in options
        assert "k3-256k" in options
        assert "kimi-for-coding" in options
        assert "kimi-for-coding-highspeed" in options
        assert "kimi-for-coding  (recommended)" not in options
        assert "moonshotai:" not in options
        assert _text(picker, "#model-picker-title") == f"Choose main model · Kimi subscription ({region})"
        assert "Change provider" not in options


@pytest.mark.parametrize("saved_connection", [False, True])
async def test_moonshot_api_connection_uses_metered_model_catalog(
    monkeypatch: pytest.MonkeyPatch,
    saved_connection: bool,
) -> None:
    monkeypatch.delenv("MOONSHOTAI_BASE_URL", raising=False)

    async def catalog() -> tuple[str, ...]:
        return (
            "moonshotai:kimi-k3",
            "moonshotai:kimi-k3.1-pro",
            "moonshotai:kimi-k3.1-pro-highspeed",
            "moonshotai:k3.1-pro",
        )

    connection = EndpointConnection(base_url="https://api.moonshot.ai/v1", source="saved")
    picker = ModelPickerScreen(
        "main",
        "moonshotai:k3.1-pro",
        catalog_loader=catalog,
        endpoint_connections={"moonshotai": connection} if saved_connection else None,
    )

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test() as pilot:
        await pilot.pause()
        options = _option_text(picker)
        assert "kimi-k3" in options
        assert "kimi-k3.1-pro  (recommended)" in options
        assert not any(line.lstrip("❯ ●").startswith("k3.1-pro") for line in options.splitlines())
        assert "kimi-for-coding" not in options

        await pilot.press(*"moonshotai:k3.1-pro")
        assert "(custom)" not in _option_text(picker)

        await pilot.press(*(["backspace"] * len("moonshotai:k3.1-pro")), *"moonshotai:future-model")
        assert "Use future-model  (custom)" in _option_text(picker)


_SUBSCRIPTION = EndpointConnection(base_url="https://api.kimi.com/coding/v1", source="saved")
_METERED = EndpointConnection(base_url="https://api.moonshot.cn/v1", source="saved")


@pytest.mark.parametrize(
    ("connected", "expected_subagent"),
    [
        (ModelConnection("moonshotai:kimi-k3.1-pro", {}, {"moonshotai": _METERED}), SUBAGENT_AUTO),
        (ModelConnection("moonshotai:k3.1-pro", {}, {"moonshotai": _SUBSCRIPTION}), "moonshotai:kimi-for-coding"),
    ],
    ids=["new-connection", "same-connection"],
)
async def test_provider_row_applies_the_connected_model_and_resets_the_subagent_on_a_new_connection(
    monkeypatch: pytest.MonkeyPatch, connected: ModelConnection, expected_subagent: str
) -> None:
    config = LLMConfig(
        main=LLMRoleConfig(model="moonshotai:k3.1-pro", effort="high"),
        subagent=SubagentConfig(model="moonshotai:kimi-for-coding", effort="medium"),
    )
    screen = ConfigScreen(AppConfig(llm=config, endpoint_connections={"moonshotai": _SUBSCRIPTION}))
    calls: list[str] = []

    async def connect(_app: object, _preferences: object, _endpoints: object, **kwargs: object) -> ModelConnection:
        calls.append(cast(str, kwargs["current_model"]))
        return connected

    monkeypatch.setattr("tabulaflow.app.tui.screens.config.connect_model", connect)
    app = _App(screen)
    async with app.run_test() as pilot:
        assert "Kimi subscription (Mainland China)" in _text(screen, "#field-provider")
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert calls == ["moonshotai:k3.1-pro"]
        assert _settings(screen).main.model == connected.model
        assert _settings(screen).main.effort == "high"
        assert _settings(screen).subagent.model == expected_subagent
        assert screen._endpoint_connections == connected.endpoint_connections
        assert screen.dirty


async def test_model_picker_marks_a_model_the_vllm_server_no_longer_serves() -> None:
    discovery = _VLLMDiscovery(
        base_url="http://localhost:8000/v1",
        result=VLLMDiscoveryResult(models=("vllm:Qwen/Qwen3-8B",)),
        endpoint_label="localhost:8000/v1",
    )
    picker = ModelPickerScreen("main", "vllm:old-model", vllm_discovery=discovery)

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test():
        await picker.workers.wait_for_complete()
        options = _option_text(picker)

    assert "old-model  (not available)" in options
    assert "Qwen/Qwen3-8B" in options


async def test_model_picker_surfaces_vllm_discovery_failure() -> None:
    discovery = _VLLMDiscovery(
        base_url="http://localhost:8000/v1",
        result=VLLMDiscoveryResult(error="no valid vLLM models API found — check VLLM_BASE_URL"),
        endpoint_label="localhost:8000/v1",
    )
    picker = ModelPickerScreen("main", "vllm:Qwen/Qwen3-8B", vllm_discovery=discovery)

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test() as pilot:
        await pilot.pause()
        assert _option_text(picker).splitlines()[-2:] == [
            "  vLLM · localhost:8000/v1: no valid vLLM models API found — check",
            "  VLLM_BASE_URL",
        ]


async def test_model_matches_are_listed_before_the_custom_model() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("down", "enter", *"gpt-5.6")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        options = _option_text(picker).splitlines()
        assert options[0] == "❯ ● gpt-5.6-sol"
        assert options[-1] == "    Use gpt-5.6  (custom)"

        await pilot.press(*["down"] * len(picker._visible), "enter")
        await pilot.pause()
        assert app.screen is screen
        assert _text(screen, "#field-main-model").endswith(" gpt-5.6")


async def test_provider_listed_models_offer_no_custom_model() -> None:
    discovery = _VLLMDiscovery(
        base_url="http://localhost:8000/v1",
        result=VLLMDiscoveryResult(models=("vllm:Qwen/Qwen3-8B",)),
        endpoint_label="localhost:8000/v1",
    )
    picker = ModelPickerScreen("main", "vllm:Qwen/Qwen3-8B", vllm_discovery=discovery)

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test() as pilot:
        await picker.workers.wait_for_complete()
        await pilot.press(*"other-model")
        options = _option_text(picker)

    assert "No matching models" in options
    assert "(custom)" not in options
    assert picker._cursor == 0


async def test_subagent_picker_offers_auto_instead_of_recommendations() -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("down", "enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        assert "gpt-6.2-sol  (recommended)" in _option_text(picker)
        assert not picker.query_one("#model-picker-auto", Static).display

        await pilot.press("escape")
        await pilot.press("down", "down", "enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        assert _text(picker, "#model-picker-title") == "Choose subagent model · OpenAI"
        assert _text(picker, "#model-picker-auto") == "    Auto (gpt-5.6-luna)"
        assert "(recommended)" not in _option_text(picker)
        assert "❯ ● gpt-5.4-mini" in _option_text(picker)

        picker._cursor = 0
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen is screen
        assert _text(screen, "#field-subagent-model") == f"❯ {'Subagent model':<20}gpt-5.6-luna (auto)"

        await pilot.press("enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        assert _text(picker, "#model-picker-auto") == "❯ ● Auto (gpt-5.6-luna)"


async def test_model_list_resizes_with_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    screen = ConfigScreen(AppConfig(llm=_CONFIG))
    app = _App(screen)
    async with app.run_test(size=(80, 18)) as pilot:
        await pilot.press("down", "enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        options = picker.query_one("#model-options", Static)
        short_line_count = len(str(options.render()).splitlines())
        resize_rendered = asyncio.Event()
        original_refresh = picker._refresh

        def track_refresh() -> None:
            original_refresh()
            if picker.size.height == 40:
                resize_rendered.set()

        monkeypatch.setattr(picker, "_refresh", track_refresh)

        await pilot.resize_terminal(80, 40)
        await asyncio.wait_for(resize_rendered.wait(), timeout=2)

        assert len(str(options.render()).splitlines()) > short_line_count


async def test_long_configured_model_fits_the_config_field_and_expands_on_resize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = "fireworks:accounts/fireworks/models/nemotron-lightning-3p5-30b-a3b"
    config = _CONFIG.model_copy(deep=True)
    config.main.model = model
    screen = ConfigScreen(AppConfig(llm=config))

    async with _App(screen).run_test(size=(60, 18)) as pilot:
        await pilot.pause()
        compact = _text(screen, "#field-main-model")
        model_name = model.partition(":")[2]
        assert model_name not in compact
        assert "…" in compact
        assert compact.endswith("-30b-a3b")
        assert len(compact.splitlines()) == 1
        resize_rendered = asyncio.Event()
        original_refresh = screen._refresh

        def track_refresh() -> None:
            original_refresh()
            if screen.size.width == 120:
                resize_rendered.set()

        monkeypatch.setattr(screen, "_refresh", track_refresh)

        await pilot.resize_terminal(120, 18)
        await asyncio.wait_for(resize_rendered.wait(), timeout=2)

        assert _text(screen, "#field-main-model").endswith(f" {model_name}")


async def test_provider_picker_lists_only_provider_names() -> None:
    picker = ProviderPickerScreen("openai")

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test() as pilot:
        await pilot.pause()
        rendered = picker.query_one("#provider-options", Static).render()
        assert isinstance(rendered, Content)
        options = str(rendered)
        assert options.splitlines()[:2] == [
            "❯ ● OpenAI  ChatGPT sign-in or API key",
            "    Anthropic  Claude subscription or API key",
        ]
        assert " · " not in options
        assert all(rendered.get_style_at_offset(index) == Style.parse(ACCENT_BOLD) for index in (0, 2, 4))

        await pilot.press("down")
        rendered = picker.query_one("#provider-options", Static).render()
        assert isinstance(rendered, Content)
        options = str(rendered)
        assert options.splitlines()[:2] == [
            "  ● OpenAI  ChatGPT sign-in or API key",
            "❯   Anthropic  Claude subscription or API key",
        ]
        assert rendered.get_style_at_offset(options.index("Anthropic")) == Style.parse("bold")

        assert _text(picker, "#provider-picker-filter") == "Type to filter"
        await pilot.press(*"anth")
        assert _text(picker, "#provider-picker-title") == "Choose model provider"
        assert _text(picker, "#provider-picker-filter") == "Filter: anth"
        assert "Anthropic" in _text(picker, "#provider-options")
        assert "OpenAI" not in _text(picker, "#provider-options")

        await pilot.press(*["backspace"] * 4, *"chatgpt")
        assert _text(picker, "#provider-options").splitlines() == ["❯ ● OpenAI  ChatGPT sign-in or API key"]


async def test_provider_picker_starts_on_first_detected_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "gsk-groq-test")
    monkeypatch.setenv("MISTRAL_API_KEY", "mistral-test")
    picker = ProviderPickerScreen("")

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test() as pilot:
        await pilot.pause()
        options = _text(picker, "#provider-options").splitlines()
        assert "❯   Groq  key detected" in options
        assert "    Mistral  key detected" in options
        assert "    Cerebras" in options


async def test_provider_picker_lists_one_kimi_provider() -> None:
    picker = ProviderPickerScreen("moonshotai")

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test() as pilot:
        await pilot.pause()
        options = str(picker.query_one("#provider-options", Static).render())
        assert "❯ ● Kimi (Moonshot AI)  subscription or API key" in options.splitlines()
        assert options.count("Kimi (Moonshot AI)") == 1


async def test_provider_picker_lists_featured_providers_then_the_rest_alphabetically() -> None:
    picker = ProviderPickerScreen("groq")

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with PickerApp().run_test(size=(80, 50)) as pilot:
        await pilot.pause()
        names = [line[4:].partition("  ")[0] for line in _text(picker, "#provider-options").splitlines()]
        featured = ["OpenAI", "Anthropic", "Kimi (Moonshot AI)", "DeepSeek", "Google Gemini", "OpenRouter"]
        assert names[: len(featured)] == featured
        rest = names[len(featured) :]
        assert rest == sorted(rest, key=str.casefold)
        assert len(names) == len(PROVIDER_SPECS)


async def test_kimi_connection_and_key_are_separate_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOONSHOTAI_API_KEY", "sk-moonshot-test")
    monkeypatch.setenv("MOONSHOTAI_BASE_URL", "")
    screen = ConfigScreen(
        AppConfig(llm=_CONFIG),
        credential_store=APIKeyStore(tmp_path / "credentials.json"),
    )
    app = _App(screen)

    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ProviderPickerScreen)

        await pilot.press(*"kimi", "enter")
        connections = app.screen
        assert isinstance(connections, ProviderConnectionScreen)
        assert _text(connections, "#connection-picker-options").splitlines() == [
            "    Kimi subscription (Global)",
            "❯   Kimi subscription (Mainland China)",
            "    Moonshot API (Global)",
            "    Moonshot API (Mainland China)",
        ]

        await pilot.press("up", "enter")
        auth = app.screen
        assert isinstance(auth, APIKeyScreen)
        assert _text(auth, "#api-key-title") == "Connect Kimi (Moonshot AI) · Kimi subscription (Global)"
        assert "Use environment MOONSHOTAI_API_KEY" in _text(auth, "#api-key-options")

        await pilot.press("escape")
        assert app.screen is connections
        assert "❯   Kimi subscription (Global)" in _text(connections, "#connection-picker-options")

        await pilot.press("down", "enter", "enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        assert _text(picker, "#model-picker-title") == "Choose main model · Kimi subscription (Mainland China)"
        assert _option_text(picker).splitlines()[0] == "❯   k3.1-pro  (recommended)"

        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.screen is screen
        assert screen._config.main.model == "moonshotai:k3.1-pro"
        assert screen._endpoint_connections["moonshotai"].base_url == "https://api.kimi.com/coding/v1"
        assert "Kimi subscription (Mainland China) · " in _text(screen, "#field-provider")


@pytest.mark.parametrize("saved", [False, True])
async def test_kimi_key_replacement_preselects_configured_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    saved: bool,
) -> None:
    global_url = "https://api.kimi.ai/coding/v1"
    china_url = "https://api.kimi.com/coding/v1"
    monkeypatch.setenv("MOONSHOTAI_BASE_URL", china_url if saved else global_url)
    monkeypatch.setenv("MOONSHOTAI_API_KEY", "")
    config = _CONFIG.model_copy(deep=True)
    config.main.model = "moonshotai:k3-256k"
    endpoints = {"moonshotai": EndpointConnection(base_url=global_url, source="saved")} if saved else {}
    store = APIKeyStore(tmp_path / "credentials.json")
    screen = ConfigScreen(AppConfig(llm=config, endpoint_connections=endpoints), credential_store=store)
    app = _App(screen)

    async with app.run_test() as pilot:
        await pilot.press("enter", "enter")
        connections = app.screen
        assert isinstance(connections, ProviderConnectionScreen)
        assert "❯ ● Kimi subscription (Global)" in _text(connections, "#connection-picker-options")

        await pilot.press("enter", *"discard", "escape")
        assert app.screen is connections
        assert not store.path.exists()
        assert not os.environ["MOONSHOTAI_API_KEY"]
        assert os.environ["MOONSHOTAI_BASE_URL"] == (china_url if saved else global_url)

        await pilot.press("enter")
        auth = app.screen
        assert isinstance(auth, APIKeyScreen)
        assert _text(auth, "#api-key-title").endswith("Kimi subscription (Global)")
        await pilot.press(*"sk-test-replacement", "enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.screen is screen
        await pilot.press("escape")

    result = app.results[0]
    assert result is not None
    assert result.llm_config == config
    assert result.endpoint_connections == {"moonshotai": EndpointConnection(base_url=global_url, source="saved")}
    assert store.load()["MOONSHOTAI_API_KEY"] == "sk-test-replacement"


@pytest.mark.parametrize(
    ("provider_id", "connection_label", "credential", "url"),
    [
        ("openai", None, "an API key", "https://platform.openai.com/api-keys"),
        ("moonshotai", "Kimi subscription (Global)", "a Kimi Code membership key", "https://www.kimi.ai/code/console"),
        (
            "moonshotai",
            "Kimi subscription (Mainland China)",
            "a Kimi Code membership key",
            "https://www.kimi.com/code/console",
        ),
        ("moonshotai", "Moonshot API (Global)", "a Moonshot API key", "https://platform.kimi.ai/console/api-keys"),
        (
            "moonshotai",
            "Moonshot API (Mainland China)",
            "a Moonshot API key",
            "https://platform.kimi.com/console/api-keys",
        ),
        ("anthropic", None, "", ""),
    ],
)
async def test_api_key_screen_shows_setup_help_for_the_selected_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_id: str,
    connection_label: str | None,
    credential: str,
    url: str,
) -> None:
    provider = provider_spec(provider_id)
    for name in provider.api_key_vars:
        monkeypatch.delenv(name, raising=False)
    connection = (
        next(item for item in provider.connections if item.label == connection_label) if connection_label else None
    )
    auth = APIKeyScreen(
        provider,
        connection=connection,
        credential_store=APIKeyStore(tmp_path / "credentials.json"),
    )

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(auth)

    async with TestApp().run_test():
        if connection_label:
            assert _text(auth, "#api-key-header > #api-key-help") == f"Use {credential} from {url}"
        elif url:
            assert _text(auth, "#api-key-paste > #api-key-help") == f"Create {credential} at {url} and paste it below."
        else:
            assert not list(auth.query("#api-key-help"))


async def test_connection_screen_offers_both_sources_even_with_identical_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-shared-secret")
    store = APIKeyStore(tmp_path / "credentials.json")
    store.save("OPENAI_API_KEY", "sk-shared-secret")
    auth = APIKeyScreen(
        provider_spec("openai"),
        credential_store=store,
        preferred_connection=APIKeyPreference(source="saved", variable="OPENAI_API_KEY"),
    )

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(auth)

    async with PickerApp().run_test() as pilot:
        await pilot.pause()
        options = str(auth.query_one("#api-key-options", Static).render())
        paste = str(auth.query_one("#api-key-paste-label", Static).render())
        assert options.splitlines() == [
            "    Use environment OPENAI_API_KEY (sk-***cret)",
            "",
            "❯ ● Use saved OPENAI_API_KEY (sk-***cret)",
        ]
        assert paste == "    Paste API key"
        assert auth._cursor == 1

        await pilot.press("up")
        rendered = auth.query_one("#api-key-options", Static).render()
        assert isinstance(rendered, Content)
        options = str(rendered)
        assert options.splitlines()[0] == "❯   Use environment OPENAI_API_KEY (sk-***cret)"
        assert rendered.get_style_at_offset(4) == Style.parse("bold")


async def test_api_key_screen_saves_key_for_selected_kimi_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOONSHOTAI_API_KEY", "")
    store = APIKeyStore(tmp_path / "credentials.json")
    auth = APIKeyScreen(
        provider_spec("moonshotai"),
        credential_store=store,
        connection=provider_spec("moonshotai").connections[0],
    )
    results: list[object] = []
    completed = asyncio.Event()

    class PickerApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(auth, self._completed)

        def _completed(self, result: object) -> None:
            results.append(result)
            completed.set()

    async with PickerApp().run_test() as pilot:
        assert _text(auth, "#api-key-title") == "Connect Kimi (Moonshot AI) · Kimi subscription (Global)"
        key_input = auth.query_one("#api-key-input", Input)
        await pilot.press(*"xy", "left")
        assert key_input.has_focus
        assert key_input.cursor_position == 1
        key_input.clear()
        await pilot.press(*"sk-kimi-saved-secret", "enter")
        await asyncio.wait_for(completed.wait(), timeout=1)

    selection = results[0]
    assert selection == APIKeySelection(
        variable="MOONSHOTAI_API_KEY",
        source="saved",
        connection=provider_spec("moonshotai").connections[0],
    )
    assert store.get("MOONSHOTAI_API_KEY") == "sk-kimi-saved-secret"


async def test_provider_switch_uses_detected_key_and_resets_the_subagent_to_auto(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic-test")
    config = _CONFIG.model_copy(deep=True)
    config.subagent.concurrency = 100
    screen = ConfigScreen(
        AppConfig(llm=config),
        credential_store=APIKeyStore(tmp_path / "credentials.json"),
    )
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ProviderPickerScreen)

        await pilot.press(*"anthropic", "enter")
        await pilot.pause()
        auth = app.screen
        assert isinstance(auth, APIKeyScreen)
        options_widget = auth.query_one("#api-key-options", Static)
        rendered = options_widget.render()
        assert isinstance(rendered, Content)
        options = str(rendered)
        assert "Use environment ANTHROPIC_API_KEY (sk-***test)" in options
        assert not options.endswith("\n\n")
        assert all(rendered.get_style_at_offset(index) == Style.parse(ACCENT_BOLD) for index in (0, 2, 4))
        paste = auth.query_one("#api-key-paste")
        assert paste.styles.margin.top == 1
        login = auth.query_one("#subscription-login-label", Static)
        assert "Sign in with Claude · via Claude Code" in str(login.render())
        assert paste.region.y == login.region.bottom + 1
        key_input = auth.query_one("#api-key-input", Input)
        assert not key_input.has_focus
        await pilot.press("down", "down")
        await pilot.pause()
        assert key_input.has_focus
        paste_label = auth.query_one("#api-key-paste-label", Static).render()
        assert isinstance(paste_label, Content)
        assert str(paste_label).startswith("❯   Paste API key")
        assert paste_label.get_style_at_offset(0) == Style.parse(ACCENT_BOLD)
        assert paste_label.get_style_at_offset(4) == Style.parse("bold")
        await pilot.press("up", "up")
        await pilot.pause()
        assert not key_input.has_focus
        await pilot.press("enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        assert _option_text(picker).splitlines()[0] == "❯   claude-opus-5-5  (recommended)"
        assert "claude-sonnet-5" in _option_text(picker)

        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert _active_screen(app) == screen
        assert _text(screen, "#field-provider").endswith("Anthropic · API key sk-***test")
        assert _text(screen, "#field-main-model").endswith("claude-opus-5-5")
        await pilot.press("escape")
        await pilot.pause()

    result = app.results[0]
    assert result is not None and result.llm_config is not None
    assert result.llm_config.main.model == "anthropic:claude-opus-5-5"
    assert result.llm_config.subagent == SubagentConfig(effort=_CONFIG.subagent.effort)


async def test_pasted_key_is_masked_saved_and_applied_with_unchanged_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    store = APIKeyStore(tmp_path / "credentials.json")
    screen = ConfigScreen(AppConfig(llm=_CONFIG), credential_store=store)
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("enter", "enter")
        await pilot.pause()

        auth = app.screen
        assert isinstance(auth, APIKeyScreen)
        await pilot.press("down")
        key_input = auth.query_one("#api-key-input", Input)
        assert key_input.display
        assert key_input.password
        assert key_input.region.x == auth.query_one("#api-key-paste-label", Static).region.x + 4
        assert key_input.parent == auth.query_one("#api-key-paste")
        assert not auth.query_one("#api-key-options", Static).display
        assert auth.query_one("#api-key-paste").styles.margin.top == 1
        assert "Paste API key" in str(auth.query_one("#api-key-paste-label", Static).render())
        assert "credentials.json" not in str(auth.query_one("#api-key-status", Static).render())
        assert key_input.has_focus
        assert key_input.styles.border_top == ("round", key_input.styles.color)
        assert str(auth.query_one("#api-key-paste-label", Static).render()).startswith("❯   Paste API key")
        await pilot.press(*"sk-pasted-secret")
        assert "sk-pasted-secret" not in str(key_input.render())
        await pilot.press("enter")
        await pilot.pause()

        await app.workers.wait_for_complete()
        await pilot.pause()
        assert store.get("OPENAI_API_KEY") == "sk-pasted-secret"
        assert _active_screen(app) == screen
        assert screen.dirty
        await pilot.press("escape")
        await pilot.pause()

    result = app.results[0]
    assert result is not None and result.llm_config == _CONFIG
    assert result.connection_preferences == {"openai": APIKeyPreference(source="saved", variable="OPENAI_API_KEY")}


async def test_backing_out_of_a_new_providers_model_picker_keeps_the_configuration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "gsk-groq-test")
    screen = ConfigScreen(AppConfig(llm=_CONFIG), credential_store=APIKeyStore(tmp_path / "credentials.json"))
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("enter", *"groq", "enter", "enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        assert _text(picker, "#model-picker-title") == "Choose main model · Groq"

        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, ProviderPickerScreen)
        await pilot.press("escape")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert cast(object, app.screen) is screen
        assert not screen.dirty
        await pilot.press("escape")
        await pilot.pause()

    assert app.results == [None]


async def test_saved_key_can_be_selected_explicitly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    store = APIKeyStore(tmp_path / "credentials.json")
    store.save("ANTHROPIC_API_KEY", "sk-saved-secret")
    screen = ConfigScreen(AppConfig(llm=_CONFIG), credential_store=store)
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press(*"anthropic", "enter")
        await pilot.pause()

        auth = app.screen
        assert isinstance(auth, APIKeyScreen)
        options = str(auth.query_one("#api-key-options", Static).render())
        assert "Use saved ANTHROPIC_API_KEY" in options
        assert "sk-saved-secret" not in options
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ModelPickerScreen)
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert _active_screen(app) == screen
        assert _settings(screen).main.model == "anthropic:claude-opus-5-5"
        assert screen._connection_preferences == {
            "anthropic": APIKeyPreference(source="saved", variable="ANTHROPIC_API_KEY")
        }


async def test_environment_selection_restores_automatic_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-environment-secret")
    store = APIKeyStore(tmp_path / "credentials.json")
    store.save("OPENAI_API_KEY", "sk-saved-secret")
    preference = APIKeyPreference(source="saved", variable="OPENAI_API_KEY")
    screen = ConfigScreen(
        AppConfig(llm=_CONFIG, connection_preferences={"openai": preference}),
        credential_store=store,
    )
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("enter", "enter", "up", "enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert _active_screen(app) == screen
        assert screen._connection_preferences == {}
        await pilot.press("escape")
        await pilot.pause()

    result = app.results[0]
    assert result is not None and result.connection_preferences == {}


async def test_cancelling_provider_or_key_selection_preserves_configuration(tmp_path: Path) -> None:
    screen = ConfigScreen(
        AppConfig(llm=_CONFIG),
        credential_store=APIKeyStore(tmp_path / "credentials.json"),
    )
    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ProviderPickerScreen)
        await pilot.press("escape")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert _active_screen(app) == screen

        await pilot.press("enter", "enter")
        await pilot.pause()
        assert isinstance(app.screen, APIKeyScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, ProviderPickerScreen)
        await pilot.press("escape")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert _active_screen(app) == screen
        assert not screen.dirty
        await pilot.press("escape")
        await pilot.pause()

    assert app.results == [None]


async def test_vllm_provider_connects_and_auto_selects_single_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VLLM_BASE_URL", raising=False)
    monkeypatch.delenv("VLLM_API_KEY", raising=False)
    discovery = _VLLMDiscovery()
    store = APIKeyStore(tmp_path / "credentials.json")
    screen = ConfigScreen(AppConfig(llm=_CONFIG), vllm_discovery=discovery, credential_store=store)

    async def discover(base_url: str, api_key: str) -> VLLMDiscoveryResult:
        assert base_url == "http://127.0.0.1:8000/v1"
        assert api_key == ""
        return VLLMDiscoveryResult(models=("vllm:Qwen/Qwen3-8B",))

    monkeypatch.setattr("tabulaflow.app.tui.screens.providers.discover_vllm_models", discover)

    app = _App(screen)
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press(*"vllm", "enter")
        await pilot.pause()

        connection = app.screen
        assert isinstance(connection, VLLMConnectionScreen)
        url_input = connection.query_one("#connection-url-input", Input)
        key_input = connection.query_one("#connection-key-input", Input)
        assert url_input.value == "http://127.0.0.1:8000/v1"
        assert url_input.has_focus
        assert key_input.display
        url_label = connection.query_one("#connection-url-label", Static).render()
        assert isinstance(url_label, Content)
        assert url_label.get_style_at_offset(4) == Style.parse(ACCENT_BOLD)

        await pilot.press("down")
        assert key_input.has_focus
        assert str(connection.query_one("#connection-url-label", Static).render()).startswith("❯")
        assert str(connection.query_one("#connection-key-label", Static).render()).startswith("    ")
        await pilot.press("up")
        assert url_input.has_focus

        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app.screen is screen
        assert _text(screen, "#field-provider").endswith("vLLM · http://127.0.0.1:8000/v1")
        assert _settings(screen).main.model == "vllm:Qwen/Qwen3-8B"
        assert _settings(screen).subagent.model == SUBAGENT_AUTO
        assert screen._endpoint_connections == {
            "vllm": EndpointConnection(base_url="http://127.0.0.1:8000/v1", source="saved")
        }
        assert screen._connection_preferences == {}


async def test_vllm_connection_requests_key_after_authentication_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VLLM_BASE_URL", "http://127.0.0.1:8001/v1")
    monkeypatch.delenv("VLLM_API_KEY", raising=False)
    store = APIKeyStore(tmp_path / "credentials.json")
    discovery = _VLLMDiscovery()
    calls: list[str] = []

    async def discover(base_url: str, api_key: str) -> VLLMDiscoveryResult:
        calls.append(api_key)
        if not api_key:
            return VLLMDiscoveryResult(error="authentication required", authentication_required=True)
        return VLLMDiscoveryResult(models=("vllm:private",))

    connection = VLLMConnectionScreen(
        discovery=discovery,
        discovery_loader=discover,
        credential_store=store,
    )
    selected: list[VLLMConnectionSelection | None] = []
    selection_made = asyncio.Event()
    authentication_requested = asyncio.Event()
    original_sync_focus = connection._sync_focus

    def track_focus() -> None:
        original_sync_focus()
        if connection._key_selected and connection._error.startswith("Authentication required"):
            authentication_requested.set()

    monkeypatch.setattr(connection, "_sync_focus", track_focus)

    class ConnectionApp(App[None]):
        def on_mount(self) -> None:
            def record(value: VLLMConnectionSelection | None) -> None:
                selected.append(value)
                selection_made.set()

            self.push_screen(connection, record)

    async with ConnectionApp().run_test(size=(80, 50)) as pilot:
        await pilot.press("enter")
        await asyncio.wait_for(authentication_requested.wait(), timeout=2)
        layout_refreshed = asyncio.Event()
        connection.call_after_refresh(layout_refreshed.set)
        await asyncio.wait_for(layout_refreshed.wait(), timeout=2)

        url_input = connection.query_one("#connection-url-input", Input)
        key_input = connection.query_one("#connection-key-input", Input)
        key_label = connection.query_one("#connection-key-label", Static)
        custom_endpoint = connection.query_one("#custom-endpoint")
        assert url_input.value == "http://127.0.0.1:8001/v1"
        assert key_input.display
        assert key_input.has_focus
        assert key_input.parent is not None and key_input.parent.parent is custom_endpoint
        assert key_label.region.y == url_input.region.y + url_input.region.height + 1
        assert "Authentication required" in str(connection.query_one("#connection-status", Static).render())
        assert store.get("VLLM_API_KEY") is None

        options = connection.query_one("#connection-options", Static).render()
        assert isinstance(options, Content)
        assert options.get_style_at_offset(options.plain.index("Use environment")) == Style.parse(ACCENT_BOLD)
        rendered_url_label = connection.query_one("#connection-url-label", Static).render()
        assert isinstance(rendered_url_label, Content)
        assert str(rendered_url_label).startswith("❯")
        assert rendered_url_label.get_style_at_offset(0) == Style.parse(ACCENT_BOLD)
        assert rendered_url_label.get_style_at_offset(4) == Style.parse("bold")
        rendered_key_label = key_label.render()
        assert isinstance(rendered_key_label, Content)
        assert str(rendered_key_label).startswith("    ")
        assert rendered_key_label.get_style_at_offset(4) == Style.parse("bold")

        await pilot.press(*"secret-key", "enter")
        await asyncio.wait_for(selection_made.wait(), timeout=2)

    assert calls == ["", "secret-key"]
    assert selected == [VLLMConnectionSelection("http://127.0.0.1:8001/v1", "secret-key", "saved", ("vllm:private",))]
    assert store.get("VLLM_API_KEY") == "secret-key"


async def test_vllm_connection_switches_back_to_original_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VLLM_BASE_URL", "http://environment:8000/v1")
    monkeypatch.setenv("VLLM_API_KEY", "environment-key")
    store = APIKeyStore(tmp_path / "credentials.json")
    store.save("VLLM_API_KEY", "saved-key")
    saved = EndpointConnection(base_url="http://saved:8000/v1", source="saved")

    async def discover(base_url: str, api_key: str) -> VLLMDiscoveryResult:
        return VLLMDiscoveryResult(models=("vllm:main", "vllm:fast"))

    connection = VLLMConnectionScreen(
        connection=saved,
        discovery=_VLLMDiscovery(),
        discovery_loader=discover,
        credential_store=store,
    )
    selected: list[VLLMConnectionSelection | None] = []
    selection_made = asyncio.Event()

    class ConnectionApp(App[None]):
        def on_mount(self) -> None:
            def record(value: VLLMConnectionSelection | None) -> None:
                selected.append(value)
                selection_made.set()

            self.push_screen(connection, record)

    async with ConnectionApp().run_test() as pilot:
        await pilot.pause()
        options = str(connection.query_one("#connection-options", Static).render())
        assert "Use environment endpoint (http://environment:8000/v1)" in options
        assert "❯ ● Use saved endpoint (http://saved:8000/v1)" in options

        await pilot.press("up", "enter")
        await asyncio.wait_for(selection_made.wait(), timeout=2)

    assert selected == [
        VLLMConnectionSelection(
            "http://environment:8000/v1", "environment-key", "environment", ("vllm:main", "vllm:fast")
        )
    ]
    assert store.get("VLLM_API_KEY") == "saved-key"


async def test_failed_vllm_discovery_does_not_change_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VLLM_BASE_URL", "http://original:8000/v1")
    monkeypatch.setenv("VLLM_API_KEY", "original-key")

    async def discover(base_url: str, api_key: str) -> VLLMDiscoveryResult:
        return VLLMDiscoveryResult(error="could not connect to endpoint")

    connection = VLLMConnectionScreen(
        discovery=_VLLMDiscovery(),
        discovery_loader=discover,
        credential_store=APIKeyStore(tmp_path / "credentials.json"),
    )
    discovery_failed = asyncio.Event()
    original_sync_focus = connection._sync_focus

    def track_focus() -> None:
        original_sync_focus()
        if connection._error == "could not connect to endpoint":
            discovery_failed.set()

    monkeypatch.setattr(connection, "_sync_focus", track_focus)

    class ConnectionApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(connection)

    async with ConnectionApp().run_test() as pilot:
        await pilot.press("enter")
        await asyncio.wait_for(discovery_failed.wait(), timeout=2)

        assert pilot.app.screen is connection
        assert "could not connect" in str(connection.query_one("#connection-status", Static).render())

    assert os.environ["VLLM_BASE_URL"] == "http://original:8000/v1"
    assert os.environ["VLLM_API_KEY"] == "original-key"


async def test_selected_subagent_row_keeps_the_auto_label_plain() -> None:
    screen = ConfigScreen(AppConfig(llm=LLMConfig(main=LLMRoleConfig(model="openai:gpt-5.6-sol"))))
    async with _App(screen).run_test() as pilot:
        await pilot.press(*["down"] * 3)
        row = screen.query_one("#field-subagent-model", Static).render()
        assert isinstance(row, Content)
        styles = {segment.text: segment.style for segment in row.render_segments()}

    model_style, label_style = styles["gpt-5.6-luna"], styles[" (auto)"]
    assert model_style is not None and model_style.color is not None
    assert model_style.color.triplet == ACCENT_RGB
    assert label_style is not None and label_style.color is not None
    assert (label_style.color.is_default, label_style.bold, label_style.dim) == (True, False, True)


class _FirstModelApp(App[None]):
    def __init__(self, credential_store: APIKeyStore) -> None:
        super().__init__()
        self.credential_store = credential_store
        self.done = asyncio.Event()
        self.result: AppConfig | None = None

    def on_mount(self) -> None:
        self.run_worker(self._connect())

    async def _connect(self) -> None:
        self.result = await connect_first_model(
            self,
            AppConfig(llm=None),
            vllm_discovery=_VLLMDiscovery(),
            credential_store=self.credential_store,
        )
        self.done.set()


async def test_first_model_picker_offers_exploring_without_a_model(tmp_path: Path) -> None:
    app = _FirstModelApp(APIKeyStore(tmp_path / "credentials.json"))
    async with app.run_test() as pilot:
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ProviderPickerScreen)
        assert _text(picker, "#provider-picker-title") == "Connect a model"
        assert _text(picker, "#no-model") == "    No model  explore data only"
        assert _text(picker, "#provider-options").splitlines()[0] == "❯   OpenAI  ChatGPT sign-in or API key"
        assert "Esc Skip" in _text(picker, "#provider-picker-hint")

        await pilot.press(*"open")
        assert _text(picker, "#no-model") == ""
        await pilot.press(*["backspace"] * 4, "up")
        assert _text(picker, "#no-model").startswith("❯   No model")

        await pilot.press("enter")
        await asyncio.wait_for(app.done.wait(), timeout=2)

    assert app.result == AppConfig(llm_enabled=False)


async def test_skipping_first_model_picker_returns_nothing(tmp_path: Path) -> None:
    app = _FirstModelApp(APIKeyStore(tmp_path / "credentials.json"))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, ProviderPickerScreen)
        await pilot.press("escape")
        await asyncio.wait_for(app.done.wait(), timeout=2)

    assert app.result is None


async def test_first_model_picker_starts_on_the_recommended_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
    app = _FirstModelApp(APIKeyStore(tmp_path / "credentials.json"))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        auth = app.screen
        assert isinstance(auth, APIKeyScreen)

        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, ProviderPickerScreen)

        await pilot.press("enter")
        await pilot.pause()
        assert "❯ ● Use environment OPENAI_API_KEY" in _text(app.screen, "#api-key-options")
        await pilot.press("enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        assert _option_text(picker).splitlines()[0] == "❯   gpt-6.2-sol  (recommended)"
        await pilot.press("enter")
        await asyncio.wait_for(app.done.wait(), timeout=2)

    assert app.result == AppConfig(llm=LLMConfig(main=LLMRoleConfig(model="openai:gpt-6.2-sol")))


async def test_first_model_without_recommendations_accepts_a_typed_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "gsk-groq-test")
    app = _FirstModelApp(APIKeyStore(tmp_path / "credentials.json"))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press(*"groq", "enter")
        await pilot.pause()
        assert isinstance(app.screen, APIKeyScreen)
        await pilot.press("enter")
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, ModelPickerScreen)
        assert _text(picker, "#model-picker-title") == "Choose main model · Groq"

        await pilot.press(*"groq:llama-5-70b", "enter")
        await asyncio.wait_for(app.done.wait(), timeout=2)

    assert app.result == AppConfig(llm=LLMConfig(main=LLMRoleConfig(model="groq:llama-5-70b")))


async def test_escape_from_api_key_input_returns_to_providers(tmp_path: Path) -> None:
    app = _FirstModelApp(APIKeyStore(tmp_path / "credentials.json"))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press(*"groq", "enter")
        await pilot.pause()
        auth = app.screen
        assert isinstance(auth, APIKeyScreen)
        assert auth.query_one("#api-key-input", Input).has_focus

        await pilot.press(*"gsk-typed", "escape")
        await pilot.pause()
        assert isinstance(app.screen, ProviderPickerScreen)
