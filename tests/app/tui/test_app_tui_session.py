from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic_ai.messages import BinaryContent
from pydantic_ai.exceptions import UserError
from rich.console import Console
from rich.text import Text
from textual import events
from textual.containers import VerticalScroll
from textual.widgets import Button, Static

from tabulaflow.app import runtime_paths as runtime_paths_module
from tabulaflow.app import session as session_module
from tabulaflow.agents.chat import ChatResult
from tabulaflow.agents.llm import ReasoningLevel
from tabulaflow.app.tui import app as tui
from tabulaflow.app.tui.commands import (
    CommandResult,
    HuggingFaceSubsetSelection,
)
from tabulaflow.app.config import LLM_OFF, LLMRoleConfig, LLMConfig, ResolvedLLMConfig
from tabulaflow.app.credentials import mask_api_key
from tabulaflow.app.model_catalog import VLLMDiscoveryResult, VLLMModelDiscovery
from tabulaflow.app.runtime_paths import RuntimePaths
from tabulaflow.app.session import AppSession
from tabulaflow.app.tui import TabulaflowApp
from tabulaflow.app.tui.widgets.chat import BannerWidget, SpinnerWidget, SystemMessage, UserMessage
from tabulaflow.app.tui.widgets.chat_log import ChatLog
from tabulaflow.app.tui.widgets.choice import InlineChoiceSelector
from tabulaflow.app.tui.widgets.input import HistoryInput
from tabulaflow.app.tui.widgets.result import AgentResultWidget
from tabulaflow.app.tui.widgets.suggestions import InputSuggestionMenu


@pytest.fixture(autouse=True)
def isolate_runtime_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_paths_module, "DEFAULT_HOME_DIR", tmp_path)


class _StatusCapture:
    def __init__(self) -> None:
        self.value = ""

    def update(self, value: object) -> None:
        self.value = str(value)


class _InactiveSession:
    selected_llm_config: LLMConfig | None = None
    requests_per_minute: int | None = None

    def select_llm_config(self, config: LLMConfig | None) -> None:
        self.selected_llm_config = config

    def apply_llm_request_rate(self, requests_per_minute: int) -> None:
        self.requests_per_minute = requests_per_minute

    def activate_llm_config(self, config: LLMConfig | None) -> tuple[None, None]:
        return None, None


def _llm_config(
    *,
    label: str = "Test",
    model: str = "test",
    reasoning: ReasoningLevel = "low",
    subagent_model: str = "test",
    subagent_reasoning: ReasoningLevel = "medium",
) -> LLMConfig:
    return LLMConfig(
        main=LLMRoleConfig(model=model, effort=reasoning),
        subagent=LLMRoleConfig(model=subagent_model, effort=subagent_reasoning),
    )


def _selection(
    config: LLMConfig | None,
    *,
    inferred: bool = False,
    automatic_env: str | None = None,
) -> ResolvedLLMConfig:
    selection = None if inferred else (config if config is not None else LLM_OFF)
    return ResolvedLLMConfig(selection, config, automatic_env)


def _app_for_selection(
    selection: ResolvedLLMConfig,
    *,
    runtime_paths: RuntimePaths | None = None,
    project_dir: Path | None = None,
    llm_service_tier: str = "default",
    enable_schema_cache: bool = False,
) -> TabulaflowApp:
    from tabulaflow.agents.llm import ServiceTier

    return TabulaflowApp(
        llm_config=selection,
        runtime_paths=runtime_paths or RuntimePaths.for_session("test-session"),
        project_dir=project_dir or Path.cwd(),
        llm_service_tier=cast(ServiceTier, llm_service_tier),
        enable_schema_cache=enable_schema_cache,
    )


def _app(
    config: LLMConfig | None,
    *,
    runtime_paths: RuntimePaths | None = None,
    project_dir: Path | None = None,
) -> TabulaflowApp:
    return _app_for_selection(_selection(config), runtime_paths=runtime_paths, project_dir=project_dir)


def _stub_app_startup(app: TabulaflowApp, monkeypatch: pytest.MonkeyPatch) -> None:
    async def warm_model_catalog() -> tuple[str, ...]:
        return ()

    async def warm_vllm_discovery() -> None:
        return None

    monkeypatch.setattr(app, "_setup_logging", lambda: None)
    monkeypatch.setattr(app, "_ensure_browser_pane", lambda: None)
    monkeypatch.setattr(app._model_catalog, "warm", warm_model_catalog)  # noqa: SLF001
    monkeypatch.setattr(app._vllm_discovery, "warm", warm_vllm_discovery)  # noqa: SLF001


def _session(*, llm_config: LLMConfig | None, tmp_path: Path) -> AppSession:
    return AppSession(
        llm_config=llm_config,
        runtime_paths=RuntimePaths.for_session("test-session", home_dir=tmp_path),
        workspace=None,
    )


def test_crash_console_disables_color(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Console, "_detect_color_system", lambda _console: "standard")

    assert _app(None).error_console.color_system is None


async def test_startup_input_uses_sample_data_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    activation_finished = asyncio.Event()
    submission_started = asyncio.Event()
    release_submission = asyncio.Event()

    async def fake_activate_llm_option(_selection: ResolvedLLMConfig) -> None:
        app._llm_activation_in_progress = False
        activation_finished.set()

    async def fake_run_submission(_question: object, _display_text: str, _input_bar: HistoryInput | None) -> None:
        submission_started.set()
        await release_submission.wait()

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_activate_llm_option", fake_activate_llm_option)
    monkeypatch.setattr(app, "_run_submission", fake_run_submission)

    async with app.run_test() as pilot:
        await asyncio.wait_for(activation_finished.wait(), timeout=2)
        input_bar = app.query_one("#input-bar", HistoryInput)
        assert input_bar.placeholder == "Show me a table and chart on sample data"

        await pilot.press("tab")
        assert input_bar.value == "Show me a table and chart on sample data"

        input_bar.value = ""
        await pilot.press("tab")
        assert input_bar.value == "Show me a table and chart on sample data"

        input_bar.action_submit()
        await asyncio.wait_for(submission_started.wait(), timeout=2)
        worker = app._submission_worker
        assert worker is not None
        release_submission.set()
        await worker.wait()
        assert input_bar.placeholder == "Ask anything or type /connect"
        await pilot.press("tab")
        assert input_bar.value == ""


async def test_escape_returns_to_previously_focused_result(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    _stub_app_startup(app, monkeypatch)

    async with app.run_test(size=(100, 36)) as pilot:
        chat_log = app.query_one("#chat-log", ChatLog)
        first = AgentResultWidget(ChatResult(text="first"), [])
        second = AgentResultWidget(ChatResult(text="second"), [])
        await chat_log.mount(first, second)

        input_bar = app.query_one("#input-bar", HistoryInput)
        input_bar.focus()
        app._last_focused_result = None
        await pilot.press("escape")
        assert second.has_focus

        await pilot.press("escape")
        assert input_bar.has_focus

        first.focus()
        await pilot.pause()
        await pilot.press("escape")
        assert input_bar.has_focus

        await pilot.press("/")
        await pilot.pause()
        await pilot.press("escape")
        assert input_bar.has_focus
        assert not app.query_one(InputSuggestionMenu).suggestions

        await pilot.press("escape")
        assert first.has_focus


@pytest.mark.parametrize(
    ("aliases", "expected_status"),
    [
        (["workspace", "sample_data"], None),
        (["workspace", "sample_data", "sales", "inventory"], "Connected sources: sales, inventory"),
    ],
)
async def test_clear_resets_tui_and_browser_pane(
    monkeypatch: pytest.MonkeyPatch,
    aliases: list[str],
    expected_status: str | None,
) -> None:
    app = _app(None)
    _stub_app_startup(app, monkeypatch)

    class FakePane:
        cleared = False

        def clear(self) -> None:
            self.cleared = True

    pane = FakePane()
    app._browser_pane = pane  # type: ignore[assignment]

    class FakeRegistry:
        def list_aliases(self) -> list[str]:
            return aliases

    class FakeSession:
        registry = FakeRegistry()

    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        chat_log = app.query_one(ChatLog)
        await chat_log.mount(SystemMessage("old conversation"))

        await app._show_command_result(
            CommandResult(action="clear"),
            cast(AppSession, FakeSession()),
            chat_log,
        )

        assert pane.cleared
        statuses = [str(message.render()) for message in app.query(SystemMessage)]
        assert statuses == ([] if expected_status is None else [expected_status])
        assert len(app.query(BannerWidget)) == 1


async def test_selected_text_shows_temporary_copy_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    _stub_app_startup(app, monkeypatch)
    copied: list[str] = []
    monkeypatch.setattr(app, "_copy_to_clipboard", copied.append)
    monkeypatch.setattr(tui, "_COPY_HINT_DURATION", 0.01)

    async with app.run_test() as pilot:
        monkeypatch.setattr(app.screen, "get_selected_text", lambda: "selected text")
        app.on_text_selected(events.TextSelected())

        copy_hint = app.query_one("#copy-hint", Static)
        assert copied == ["selected text"]
        assert str(copy_hint.render()) == "Copied to clipboard"
        assert copy_hint.styles.visibility == "visible"

        await asyncio.sleep(0.02)
        await pilot.pause()
        assert copy_hint.styles.visibility == "hidden"


def test_text_selection_failure_is_contained(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(None)

    class BrokenSelectionScreen:
        selection_cleared = False

        def get_selected_text(self) -> str | None:
            raise IndexError("stale selection")

        def clear_selection(self) -> None:
            self.selection_cleared = True

    screen = BrokenSelectionScreen()
    monkeypatch.setattr(TabulaflowApp, "screen", property(lambda _app: screen))

    with caplog.at_level("DEBUG", logger=tui.__name__):
        app.on_text_selected(events.TextSelected())

    assert screen.selection_cleared is True
    assert "copying selected text failed" in caplog.text


async def test_huggingface_subset_selection_connects_inline(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_start_llm_activation", lambda _selection: None)
    session = object()
    app._session = session  # type: ignore[assignment]
    selected: list[str] = []

    async def complete_selection(
        _selection: HuggingFaceSubsetSelection,
        subset: str,
        _session: AppSession,
    ) -> CommandResult:
        selected.append(subset)
        return CommandResult(output=Text("✓ Connected to glue"))

    monkeypatch.setattr(tui, "complete_hf_subset_selection", complete_selection)
    request = HuggingFaceSubsetSelection(
        alias="glue",
        dataset_id="nyu-mll/glue",
        subsets=("cola", "mnli", "mrpc"),
    )

    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        chat_log = app.query_one(ChatLog)
        await app._show_command_result(
            CommandResult(action=request),
            session,  # type: ignore[arg-type]
            chat_log,
        )

        selector = app.query_one(InlineChoiceSelector)
        assert selector.has_focus
        assert app.query_one("#input-bar", HistoryInput).disabled

        await pilot.press("m", "r", "enter")
        await pilot.pause()

        assert selected == ["mrpc"]
        assert len(app.query(InlineChoiceSelector)) == 0
        assert app.query_one("#input-bar", HistoryInput).has_focus
        assert "✓ Connected to glue" in [cast(Text, message.render()).plain for message in app.query(SystemMessage)]


async def test_explorer_control_stays_aligned_with_bottom_of_multiline_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(None)
    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_start_llm_activation", lambda _selection: None)

    async with app.run_test(size=(100, 36)) as pilot:
        input_bar = app.query_one("#input-bar", HistoryInput)
        input_row = app.query_one("#input-row")
        assert input_row.size.height == input_bar.size.height == 1

        input_bar.value = "x" * 500
        await pilot.pause()

        explorer_button = app.query_one("#open-explorer-btn", Button)
        assert input_bar.size.height == 5
        assert input_row.size.height == input_bar.size.height
        assert explorer_button.region.bottom == input_bar.region.bottom


async def test_huggingface_subset_connection_uses_submission_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_start_llm_activation", lambda _selection: None)
    session = object()
    app._session = session  # type: ignore[assignment]
    started = asyncio.Event()
    cancelled = asyncio.Event()
    opened_explorer: list[bool] = []

    async def complete_selection(
        _selection: HuggingFaceSubsetSelection,
        _subset: str,
        _session: AppSession,
    ) -> CommandResult:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("unreachable")

    monkeypatch.setattr(tui, "complete_hf_subset_selection", complete_selection)
    monkeypatch.setattr(app, "action_open_data_explorer", lambda: opened_explorer.append(True))
    request = HuggingFaceSubsetSelection(
        alias="glue",
        dataset_id="nyu-mll/glue",
        subsets=("cola", "mnli", "mrpc"),
    )

    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        await app._show_command_result(
            CommandResult(action=request),
            session,  # type: ignore[arg-type]
            app.query_one(ChatLog),
        )
        await pilot.press("enter")
        await started.wait()

        input_bar = app.query_one("#input-bar", HistoryInput)
        assert app._submission_worker is not None
        assert input_bar.has_focus
        assert not input_bar.disabled

        await pilot.press("n", "e", "x", "t")
        await pilot.press("ctrl+o")
        await pilot.pause()

        assert input_bar.value == "next"
        assert opened_explorer == [True]

        await pilot.press("ctrl+c")
        await cancelled.wait()
        await pilot.pause()

        assert app._submission_worker is None
        assert input_bar.value == "next"
        assert "Interrupted" in [cast(Text, message.render()).plain for message in app.query(SystemMessage)]


def test_close_browser_pane_removes_session_artifacts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    app = _app(None, runtime_paths=RuntimePaths.for_session("test-session"))
    pane_dir = app._runtime_paths.pane_dir
    pane_dir.mkdir(parents=True)
    (pane_dir / "card_test.data.json").write_text("{}")
    stopped: list[bool] = []

    class FakePane:
        def stop(self) -> None:
            stopped.append(True)

    app._browser_pane = FakePane()  # type: ignore[assignment]

    app._close_browser_pane(remove_artifacts=True)

    assert stopped == [True]
    assert app._browser_pane is None
    assert not pane_dir.exists()


async def test_agent_failure_is_logged_with_traceback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = _app(None)
    monkeypatch.setattr(app, "_setup_logging", lambda: None)
    monkeypatch.setattr(app, "_ensure_browser_pane", lambda: None)
    monkeypatch.setattr(app, "_start_llm_activation", lambda _selection: None)

    class FailingSession:
        last_usage = None

        async def run_stream(self, _question: object) -> Any:
            raise RuntimeError("agent failure detail")
            yield

    async with app.run_test() as pilot:
        await pilot.pause()
        with caplog.at_level("ERROR", logger=tui.__name__):
            await app._run_agent("question", FailingSession(), app.query_one(ChatLog), "question")  # type: ignore[arg-type]
        messages = [str(message.render()) for message in app.query(SystemMessage)]

    assert "agent turn failed (pane_turn_id=None)" in caplog.text
    assert "RuntimeError: agent failure detail" in caplog.text
    assert messages == ["Agent turn failed: agent failure detail."]


async def test_agent_failure_without_message_shows_exception_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(None)
    monkeypatch.setattr(app, "_setup_logging", lambda: None)
    monkeypatch.setattr(app, "_ensure_browser_pane", lambda: None)
    monkeypatch.setattr(app, "_start_llm_activation", lambda _selection: None)

    class FailingSession:
        last_usage = None

        async def run_stream(self, _question: object) -> Any:
            raise TimeoutError
            yield

    async with app.run_test() as pilot:
        await pilot.pause()
        await app._run_agent("question", FailingSession(), app.query_one(ChatLog), "question")  # type: ignore[arg-type]
        messages = [str(message.render()) for message in app.query(SystemMessage)]

    assert messages == ["Agent turn failed: TimeoutError."]


async def test_table_result_focus_does_not_scroll_chat_to_banner(monkeypatch: pytest.MonkeyPatch) -> None:
    from tabulaflow.agents.chat import ToolFinished, ToolStarted, TurnFinished

    app = _app(None)
    _stub_app_startup(app, monkeypatch)
    focus_scroll_visible: list[bool] = []

    class TableResultWidget(Static):
        can_focus = True

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            super().__init__("\n".join(f"table row {index}" for index in range(20)))

        def focus(self, scroll_visible: bool = True) -> TableResultWidget:
            focus_scroll_visible.append(scroll_visible)
            return super().focus(scroll_visible=scroll_visible)

    class TurnOutput:
        async def resolve(self) -> object:
            return object()

    class Session:
        async def run_stream(self, _question: object) -> Any:
            for index in range(20):
                tool_call_id = str(index)
                yield ToolStarted(tool_call_id=tool_call_id, name="run_query", args={"query": "SELECT 1"})
                yield ToolFinished(tool_call_id=tool_call_id, name="run_query")
            app.post_message(events.AppBlur())
            yield TurnFinished(result=ChatResult(text="answer"))

        def turn_output(self, _output: object) -> TurnOutput:
            return TurnOutput()

    async def ignore_pane_update(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(tui, "AgentResultWidget", TableResultWidget)
    monkeypatch.setattr(tui, "build_resolved_output_card_views", lambda *_args: [object()])
    monkeypatch.setattr(app, "_push_turn_to_browser_pane", ignore_pane_update)

    async with app.run_test(size=(80, 15)) as pilot:
        chat_log = app.query_one(ChatLog)
        await app._run_agent("question", Session(), chat_log, "question")  # type: ignore[arg-type]
        app.post_message(events.AppFocus())
        await pilot.pause()
        await pilot.pause()

        assert chat_log.scroll_y > 0
        assert chat_log.is_vertical_scroll_end
        assert focus_scroll_visible == [False]


async def test_ensure_session_creates_app_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.chdir(project_dir)

    config = _llm_config(model="test:model", subagent_model="test:subagent")
    runtime_paths = RuntimePaths.for_session("test-session")
    app = _app_for_selection(
        _selection(config),
        runtime_paths=runtime_paths,
        project_dir=project_dir,
        enable_schema_cache=True,
    )

    session = object()
    captured: dict[str, Any] = {}

    async def fake_create_session(**kwargs: Any) -> object:
        captured["session_kwargs"] = kwargs
        return session

    monkeypatch.setattr(session_module.AppSession, "create", staticmethod(fake_create_session))
    monkeypatch.setattr(app, "_enable_explorer_button", lambda: None)

    result = await app._ensure_session()

    assert result is session
    assert captured["session_kwargs"] == {
        "llm_config": config,
        "runtime_paths": runtime_paths,
        "project_dir": project_dir,
        "llm_service_tier": "default",
        "enable_schema_cache": True,
    }


@pytest.mark.parametrize(
    ("llm_enabled", "inferred", "session_ready", "expected"),
    [
        (True, False, True, "claude-opus-4-8 · "),
        (True, False, False, "claude-opus-4-8 · "),
        (False, False, False, "LLM off · "),
        (False, True, False, "No model · "),
    ],
)
def test_bottom_status_uses_selected_startup_profile(
    llm_enabled: bool,
    inferred: bool,
    session_ready: bool,
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = (
        _llm_config(
            model="anthropic:claude-opus-4-8",
            reasoning="high",
            subagent_model="anthropic:claude-sonnet-4-5-20250929",
        )
        if llm_enabled
        else None
    )
    app = _app_for_selection(_selection(config, inferred=inferred), project_dir=tmp_path)
    if session_ready:
        app._session = _session(llm_config=config, tmp_path=tmp_path)
    model_status = _StatusCapture()
    url_status = _StatusCapture()

    def fake_query_one(selector: str, _type: object) -> _StatusCapture:
        return model_status if selector == "#bottom-status-model" else url_status

    monkeypatch.setattr(app, "query_one", fake_query_one)
    app._refresh_bottom_status()

    assert model_status.value.startswith(expected)


def test_bottom_status_hides_priority_llm_service_tier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _llm_config(model="openai:gpt-5.6-sol")
    app = _app_for_selection(_selection(config), project_dir=tmp_path, llm_service_tier="priority")
    model_status = _StatusCapture()
    url_status = _StatusCapture()

    def fake_query_one(selector: str, _type: object) -> _StatusCapture:
        return model_status if selector == "#bottom-status-model" else url_status

    monkeypatch.setattr(app, "query_one", fake_query_one)
    app._refresh_bottom_status()

    assert model_status.value.startswith("gpt-5.6-sol · ")
    assert "Priority" not in model_status.value


async def test_startup_llm_activation_reports_session_then_agent_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _llm_config(model="test:model")
    app = _app(config)
    labels: list[str] = []

    async def fake_show(label: str) -> None:
        labels.append(label)

    class FakeSession:
        def activate_llm_config(self, _llm_config: LLMConfig) -> tuple[None, None]:
            return None, None

    async def fake_ensure_session() -> object:
        return FakeSession()

    async def fake_finish(
        _selection: ResolvedLLMConfig,
        *,
        result: tuple[str | None, str | None] | Exception,
    ) -> None:
        assert result == (None, None)

    monkeypatch.setattr(app, "_show_initialization_spinner", fake_show)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)
    monkeypatch.setattr(app, "_finish_llm_activation", fake_finish)

    await app._activate_llm_option(_selection(config))

    assert labels == ["Initializing session...", "Initializing agent..."]


@pytest.mark.parametrize(
    ("api_keys", "detected_env", "expected"),
    [
        (
            ("sk-shared123456789ABCD", "sk-shared123456789ABCD"),
            None,
            "✓ Main: claude-opus-4-8 · high · Subagent: gpt-5.4-mini · medium [API key sk-***ABCD]",
        ),
        (
            ("sk-main123456789AAAA", "sk-subagent123456BBBB"),
            None,
            "✓ Main: claude-opus-4-8 · high [API key sk-***AAAA] · Subagent: gpt-5.4-mini · medium [API key sk-***BBBB]",
        ),
        (
            ("sk-shared123456789ABCD", "sk-shared123456789ABCD"),
            "ANTHROPIC_API_KEY",
            "✓ ANTHROPIC_API_KEY detected (sk-***ABCD) · using claude-opus-4-8. Change models in /config.",
        ),
        (
            ("short", "short"),
            "ANTHROPIC_API_KEY",
            "✓ ANTHROPIC_API_KEY detected · using claude-opus-4-8. Change models in /config.",
        ),
        (
            ("api-key-not-set", "api-key-not-set"),
            "VLLM_BASE_URL",
            "✓ VLLM_BASE_URL detected · using claude-opus-4-8. Change models in /config.",
        ),
    ],
)
def test_llm_config_success_message(
    api_keys: tuple[str, str],
    detected_env: str | None,
    expected: str,
) -> None:
    config = _llm_config(
        model="anthropic:claude-opus-4-8",
        reasoning="high",
        subagent_model="openai:gpt-5.4-mini",
    )

    message = tui._llm_config_success_message(config, api_keys, automatic_env=detected_env)

    assert message.plain == expected
    assert str(message.style) == "dim"


@pytest.mark.parametrize(
    ("api_key", "expected"),
    [("fw-api123456789WXYZ", "fw-***WXYZ"), ("short", None)],
)
def test_masked_api_key(api_key: str, expected: str | None) -> None:
    assert mask_api_key(api_key) == expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            UserError("Set the ANTHROPIC_API_KEY environment variable via AnthropicProvider."),
            "ANTHROPIC_API_KEY is not set. Set it and restart TabulaFlow, or choose another model in /config.",
        ),
        (
            RuntimeError("Set the OPENAI_API_KEY environment variable."),
            "OPENAI_API_KEY is not set. Set it and restart TabulaFlow, or choose another model in /config.",
        ),
        (
            UserError("Set the `ZAI_API_KEY` environment variable or pass it via `ZaiProvider(api_key=...)`."),
            "ZAI_API_KEY is not set. Set it and restart TabulaFlow, or choose another model in /config.",
        ),
        (
            UserError("Unknown model: invalid"),
            "Unknown model: invalid. Choose another model in /config.",
        ),
        (
            ValueError("Unknown provider: invalid"),
            "Unknown provider: invalid. Choose another model in /config.",
        ),
        (
            KeyError("GOOGLE_CLOUD_PROJECT"),
            "GOOGLE_CLOUD_PROJECT is not set. Set it and restart TabulaFlow, or choose another model in /config.",
        ),
        (
            UserError("Set the `HF_TOKEN` environment variable or pass it via `HuggingFaceProvider(api_key=...)`."),
            "HF_TOKEN is not set. Set it and restart TabulaFlow, or choose another model in /config.",
        ),
        (
            UserError(
                "Set the `SNOWFLAKE_ACCOUNT` environment variable or pass it via `SnowflakeProvider(account=...)`."
            ),
            "SNOWFLAKE_ACCOUNT is not set. Set it and restart TabulaFlow, or choose another model in /config.",
        ),
        (
            UserError("Set the `HEROKU_INFERENCE_KEY` environment variable."),
            "HEROKU_INFERENCE_KEY is not set. Set it and restart TabulaFlow, or choose another model in /config.",
        ),
    ],
)
def test_llm_activation_error_is_actionable(error: Exception, expected: str) -> None:
    assert tui._normalize_llm_activation_error(error) == expected


def test_llm_activation_error_normalizes_cloud_credentials() -> None:
    from google.auth.exceptions import DefaultCredentialsError

    error = cast(type[Exception], DefaultCredentialsError)("missing ADC")
    assert tui._normalize_llm_activation_error(error) == (
        "Google Cloud credentials were not found. Configure Application Default Credentials and restart TabulaFlow."
    )
    assert (
        tui._normalize_llm_activation_error(
            UserError("You must provide a `region_name` or a boto3 client for Bedrock Runtime."),
            model="bedrock:amazon.nova",
        )
        == "AWS region is not set. Set AWS_REGION or AWS_DEFAULT_REGION and restart TabulaFlow."
    )


def test_llm_activation_error_is_redacted_and_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    api_key = "secret-api-key-1234"
    monkeypatch.setenv("VENDOR_API_KEY", api_key)

    normalized = tui._normalize_llm_activation_error(
        RuntimeError(f"first line\nsecond line leaked {api_key}"),
    )
    bounded = tui._normalize_llm_activation_error(RuntimeError("x" * 500))

    assert normalized == (
        "Initialization failed: RuntimeError: first line second line leaked sec***1234. "
        "Choose another model in /config."
    )
    assert api_key not in normalized
    assert "… Choose another model in /config." in bounded
    assert len(bounded) < 400


async def test_session_failure_does_not_enter_llm_error_path(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _llm_config()
    app = _app(config)
    error = OSError("workspace unavailable")
    reported: list[Exception] = []

    async def fake_show(_label: str) -> None:
        return None

    async def fake_ensure_session() -> object:
        raise error

    async def fake_report(caught: Exception) -> None:
        reported.append(caught)

    async def unexpected_finish(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("LLM activation should not finish after a session failure")

    monkeypatch.setattr(app, "_show_initialization_spinner", fake_show)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)
    monkeypatch.setattr(app, "_report_session_initialization_failure", fake_report)
    monkeypatch.setattr(app, "_finish_llm_activation", unexpected_finish)

    await app._activate_llm_option(_selection(config))

    assert reported == [error]
    assert app._llm_activation_error is None


async def test_starting_llm_off_reports_available_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(None)
    session_started = asyncio.Event()
    release_session = asyncio.Event()

    async def fake_ensure_session() -> object:
        session_started.set()
        await release_session.wait()
        return _InactiveSession()

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)

    async with app.run_test() as pilot:
        await asyncio.wait_for(session_started.wait(), timeout=2)
        await pilot.pause()
        assert app.query_one(SpinnerWidget)._label == "Initializing session..."

        release_session.set()
        for _ in range(3):
            await pilot.pause()
        assert len(app.query(SpinnerWidget)) == 0
        messages = [str(message.render()) for message in app.query(SystemMessage)]
        assert messages == ["LLM off · /connect and the data explorer remain available."]
        app._llm_activation_error = "old failure"
        app._llm_activation_in_progress = True

        app._start_llm_activation(_selection(None))
        for _ in range(2):
            await pilot.pause()

        assert not app._llm_activation_in_progress
        assert app._llm_activation_error is None
        assert not app.query_one("#input-bar", HistoryInput).disabled
        messages = [str(message.render()) for message in app.query(SystemMessage)]
        assert messages == [
            "LLM off · /connect and the data explorer remain available.",
            "LLM off · /connect and the data explorer remain available.",
        ]


async def test_startup_paints_banner_before_starting_initialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(None)
    started: list[bool] = []

    def fake_start(_selection: ResolvedLLMConfig) -> None:
        banner = app.query_one(BannerWidget)
        started.append(banner.query_one(".banner-art", Static).is_mounted)

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_start_llm_activation", fake_start)

    async with app.run_test() as pilot:
        await pilot.pause()

        chat_log = app.query_one("#chat-log", VerticalScroll)
        assert [type(child) for child in chat_log.children[:2]] == [BannerWidget, SpinnerWidget]
        assert started == [True]


async def test_unconfigured_startup_skipping_model_connection_reports_no_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app_for_selection(_selection(None, inferred=True))
    prompted: list[ResolvedLLMConfig] = []

    async def fake_ensure_session() -> object:
        app._session = _InactiveSession()  # type: ignore[assignment]
        return app._session

    async def skip(_app: object, current: ResolvedLLMConfig, **_kwargs: object) -> None:
        prompted.append(current)

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)
    monkeypatch.setattr("tabulaflow.app.tui.screens.config.connect_first_model", skip)

    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert prompted == [_selection(None, inferred=True)]
        messages = [str(message.render()) for message in app.query(SystemMessage)]
        assert messages == ["No model connected · Run /config to connect one."]
        assert len(app.query(SpinnerWidget)) == 0


async def test_unconfigured_startup_applies_connected_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app_for_selection(_selection(None, inferred=True))
    config = _llm_config(model="openai:gpt-5.6-sol", subagent_model="openai:gpt-5.6-luna")
    connected = ResolvedLLMConfig(config, config)
    updates: list[dict[str, object]] = []
    activated: list[LLMConfig | None] = []

    class FakeSession(_InactiveSession):
        def activate_llm_config(self, llm_config: LLMConfig | None) -> tuple[None, None]:
            activated.append(llm_config)
            return None, None

    async def fake_ensure_session() -> object:
        app._session = FakeSession()  # type: ignore[assignment]
        return app._session

    async def connect(_app: object, _current: ResolvedLLMConfig, **_kwargs: object) -> ResolvedLLMConfig:
        return connected

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)
    monkeypatch.setattr(tui, "update_app_config", lambda **prefs: updates.append(prefs))
    monkeypatch.setattr("tabulaflow.app.tui.screens.config.connect_first_model", connect)

    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert updates == [{"llm": config, "connection_preferences": {}, "endpoint_connections": {}}]
        assert activated == [None, config]
        assert app._llm_config == connected
        messages = [str(message.render()) for message in app.query(SystemMessage)]
        assert len(messages) == 1
        assert messages[0].startswith("✓ Main: gpt-5.6-sol")


async def test_unconfigured_startup_can_choose_no_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app_for_selection(_selection(None, inferred=True))
    updates: list[dict[str, object]] = []

    async def fake_ensure_session() -> object:
        app._session = _InactiveSession()  # type: ignore[assignment]
        return app._session

    async def choose_no_model(_app: object, _current: ResolvedLLMConfig, **_kwargs: object) -> ResolvedLLMConfig:
        return ResolvedLLMConfig(LLM_OFF, None)

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)
    monkeypatch.setattr(tui, "update_app_config", lambda **prefs: updates.append(prefs))
    monkeypatch.setattr("tabulaflow.app.tui.screens.config.connect_first_model", choose_no_model)

    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert updates == [{"llm": LLM_OFF, "connection_preferences": {}, "endpoint_connections": {}}]
        messages = [str(message.render()) for message in app.query(SystemMessage)]
        assert messages == ["LLM off · /connect and the data explorer remain available."]


@pytest.mark.parametrize(("inferred", "opens_connection"), [(True, True), (False, False)])
async def test_config_command_connects_a_model_until_one_is_chosen(
    monkeypatch: pytest.MonkeyPatch,
    inferred: bool,
    opens_connection: bool,
) -> None:
    from tabulaflow.app.tui.screens.config import ConfigScreen

    app = _app_for_selection(_selection(None, inferred=inferred))
    prompted: list[ResolvedLLMConfig] = []

    async def fake_ensure_session() -> object:
        app._session = _InactiveSession()  # type: ignore[assignment]
        return app._session

    async def skip(_app: object, current: ResolvedLLMConfig, **_kwargs: object) -> None:
        prompted.append(current)

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)
    monkeypatch.setattr("tabulaflow.app.tui.screens.config.connect_first_model", skip)

    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        prompted.clear()
        chat_log = app.query_one(ChatLog)
        messages_before = len(app.query(SystemMessage))

        await app._show_command_result(
            CommandResult(action="open_config"),
            cast(AppSession, app._session),
            chat_log,
        )
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert prompted == ([app._llm_config] if opens_connection else [])
        assert isinstance(app.screen, ConfigScreen) is not opens_connection
        assert len(app.query(SystemMessage)) == messages_before


async def test_unconfigured_single_vllm_model_is_selected_automatically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app_for_selection(_selection(None, inferred=True))
    app._vllm_discovery = VLLMModelDiscovery(base_url="http://localhost:8000/v1")  # noqa: SLF001
    discovered = VLLMDiscoveryResult(models=("vllm:Qwen/Qwen3-8B",))
    events: list[str] = []

    async def warm_vllm() -> VLLMDiscoveryResult:
        if not events:
            events.append("discovery")
        return discovered

    class FakeSession:
        def activate_llm_config(self, config: LLMConfig) -> tuple[None, None]:
            events.append("activation")
            assert config.main.model == "vllm:Qwen/Qwen3-8B"
            assert config.subagent.model == "vllm:Qwen/Qwen3-8B"
            return None, None

    async def fake_ensure_session() -> object:
        events.append("session")
        return FakeSession()

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app._vllm_discovery, "warm", warm_vllm)  # noqa: SLF001
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)

    async with app.run_test() as pilot:
        for _ in range(3):
            await pilot.pause()

        messages = [str(message.render()) for message in app.query(SystemMessage)]
        assert messages == ["✓ VLLM_BASE_URL detected · using Qwen3-8B. Change models in /config."]
        assert events == ["discovery", "session", "activation"]
        assert app._llm_config.config is not None  # noqa: SLF001
        assert app._llm_config.config.main.model == "vllm:Qwen/Qwen3-8B"  # noqa: SLF001


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (
            VLLMDiscoveryResult(models=("vllm:main", "vllm:fast")),
            "No model connected · 2 vLLM models discovered at localhost:8000/v1. Choose one in /config.",
        ),
        (
            VLLMDiscoveryResult(error="authentication failed — check VLLM_API_KEY"),
            "No model connected · vLLM discovery failed at localhost:8000/v1: authentication failed — check "
            "VLLM_API_KEY. Retry in /config.",
        ),
        (
            VLLMDiscoveryResult(error="no valid vLLM models API found — check VLLM_BASE_URL"),
            "No model connected · vLLM discovery failed at localhost:8000/v1: no valid vLLM models API found — "
            "check VLLM_BASE_URL. Retry in /config.",
        ),
    ],
)
async def test_unconfigured_vllm_without_one_model_offers_connection_then_reports_discovery(
    monkeypatch: pytest.MonkeyPatch,
    result: VLLMDiscoveryResult,
    expected: str,
) -> None:
    app = _app_for_selection(_selection(None, inferred=True))
    app._vllm_discovery = VLLMModelDiscovery(base_url="http://localhost:8000/v1")  # noqa: SLF001
    prompted: list[ResolvedLLMConfig] = []

    async def warm_vllm() -> VLLMDiscoveryResult:
        return result

    async def fake_ensure_session() -> object:
        app._session = _InactiveSession()  # type: ignore[assignment]
        return app._session

    async def skip(_app: object, current: ResolvedLLMConfig, **_kwargs: object) -> None:
        prompted.append(current)

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app._vllm_discovery, "warm", warm_vllm)  # noqa: SLF001
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)
    monkeypatch.setattr("tabulaflow.app.tui.screens.config.connect_first_model", skip)

    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert len(prompted) == 1

        messages = [str(message.render()) for message in app.query(SystemMessage)]
        assert messages == [expected]
        assert app._llm_config.config is None  # noqa: SLF001
        assert not app._llm_activation_in_progress  # noqa: SLF001


async def test_llm_activation_flag_is_cleared_after_unexpected_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selection = _selection(None, inferred=True)
    app = _app_for_selection(selection)
    app._llm_activation_in_progress = True  # noqa: SLF001

    async def fail(_selection: ResolvedLLMConfig) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(app, "_activate_llm_selection", fail)

    with pytest.raises(RuntimeError, match="unexpected"):
        await app._activate_llm_option(selection)  # noqa: SLF001

    assert not app._llm_activation_in_progress  # noqa: SLF001


async def test_inferred_startup_reports_masked_api_key_in_chat_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _llm_config(
        model="openai:gpt-5",
        reasoning="medium",
        subagent_model="openai:gpt-5-mini",
        subagent_reasoning="medium",
    )
    app = _app_for_selection(_selection(config, inferred=True, automatic_env="OPENAI_API_KEY"))

    class FakeSession:
        def activate_llm_config(self, selected: LLMConfig) -> tuple[str | None, str | None]:
            assert selected == config
            return "sk-main123456789E0QA", "sk-main123456789E0QA"

    async def fake_ensure_session() -> object:
        return FakeSession()

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)

    async with app.run_test() as pilot:
        for _ in range(3):
            await pilot.pause()
        messages = [str(message.render()) for message in app.query(SystemMessage)]
        assert messages == ["✓ OPENAI_API_KEY detected (sk-***E0QA) · using gpt-5. Change models in /config."]
        assert not app._llm_activation_in_progress
        assert not app.query_one("#input-bar", HistoryInput).disabled


async def test_failed_startup_activation_reports_error_on_first_submission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _llm_config(model="anthropic:claude-opus-4-8", reasoning="high")
    app = _app(config)

    class FakeRegistry:
        def list_aliases(self) -> list[str]:
            return ["workspace"]

    class FakeSession:
        registry = FakeRegistry()
        llm_available = False

        def activate_llm_config(self, _selected: LLMConfig) -> tuple[str | None, str | None]:
            raise RuntimeError("missing credential")

    async def fake_ensure_session() -> object:
        return FakeSession()

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)

    async with app.run_test() as pilot:
        for _ in range(3):
            await pilot.pause()
        messages = [str(message.render()) for message in app.query(SystemMessage)]
        assert messages == [
            "LLM unavailable: Initialization failed: RuntimeError: missing credential. "
            "Choose another model in /config. Data connections and browsing remain available."
        ]
        assert app._llm_unavailable_message() == (
            "Initialization failed: RuntimeError: missing credential. "
            "Choose another model in /config. Data connections and browsing remain available."
        )
        assert not app._llm_activation_in_progress
        assert not app.query_one("#input-bar", HistoryInput).disabled

        input_bar = app.query_one("#input-bar", HistoryInput)
        input_bar.value = "show recent orders"
        await pilot.press("enter")
        for _ in range(2):
            await pilot.pause()

        messages = [str(message.render()) for message in app.query(SystemMessage)]
        assert messages[-1] == (
            "LLM unavailable: Initialization failed: RuntimeError: missing credential. "
            "Choose another model in /config. Data connections and browsing remain available."
        )


async def test_llm_activation_preserves_blocked_submissions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(None)

    async def fake_ensure_session() -> object:
        return _InactiveSession()

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)

    async with app.run_test() as pilot:
        for _ in range(3):
            await pilot.pause()
        input_bar = app.query_one("#input-bar", HistoryInput)
        initial_history = list(input_bar._history)
        app._llm_activation_in_progress = True

        input_bar.value = "show recent orders"
        await pilot.press("enter")
        await pilot.pause()

        assert input_bar.value == "show recent orders"
        assert input_bar._history == initial_history
        assert len(app.query(UserMessage)) == 0

        input_bar.value = "/help"
        await pilot.press("enter")
        await pilot.pause()

        assert input_bar.value == "/help"
        assert input_bar._history == initial_history
        assert len(app.query(UserMessage)) == 0


async def test_submission_builds_ordered_multimodal_input(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    captured: list[tuple[object, str]] = []

    async def fake_run_submission(question: object, display_text: str, input_bar: HistoryInput | None) -> None:
        captured.append((question, display_text))

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_run_submission", fake_run_submission)

    async with app.run_test() as pilot:
        input_bar = app.query_one("#input-bar", HistoryInput)
        image = BinaryContent(b"image", media_type="image/png")
        input_bar._active_images[1] = image
        input_bar._image_counter = 1
        input_bar.value = "inspect [Image #1] now"
        input_bar.focus()

        await pilot.press("enter")
        worker = app._submission_worker
        assert worker is not None
        await worker.wait()

    assert captured == [(["inspect [Image #1]", image, " now"], "inspect [Image #1] now")]


async def test_unknown_slash_prefixed_submission_reaches_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    captured: list[tuple[object, str]] = []

    async def fake_run_submission(question: object, display_text: str, input_bar: HistoryInput | None) -> None:
        captured.append((question, display_text))

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_run_submission", fake_run_submission)

    async with app.run_test() as pilot:
        input_bar = app.query_one("#input-bar", HistoryInput)
        image = BinaryContent(b"image", media_type="image/png")
        input_bar._active_images[1] = image
        input_bar._image_counter = 1
        input_bar.value = "/summarize [Image #1]"
        input_bar.focus()

        await pilot.press("enter")
        worker = app._submission_worker
        assert worker is not None
        await worker.wait()

    assert captured == [(["/summarize [Image #1]", image], "/summarize [Image #1]")]


async def test_submission_expands_paste_reference_in_transcript(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)

    class _EmptyRegistry:
        def list_aliases(self) -> list[str]:
            return []

    class _Session:
        registry = _EmptyRegistry()

    async def fake_ensure_session() -> _Session:
        return _Session()

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_start_llm_activation", lambda _selection: None)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)

    async with app.run_test():
        input_bar = app.query_one("#input-bar", HistoryInput)
        display_text = "inspect [Pasted text #1 +2 lines]"
        input_bar._pasted_contents[1] = {"id": 1, "type": "text", "content": "pasted\ntext"}
        await app._run_submission("inspect pasted\ntext", display_text, input_bar)

        user_message = app.query_one(UserMessage)
        assert str(user_message.render()) == "inspect pasted\ntext"


async def test_submission_worker_blocks_input_until_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    command_started = asyncio.Event()
    release_command = asyncio.Event()

    async def fake_ensure_session() -> object:
        return _InactiveSession()

    async def fake_handle_command(_text: str, _session: object) -> CommandResult:
        command_started.set()
        await release_command.wait()
        return CommandResult()

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)
    monkeypatch.setattr(tui, "handle_command", fake_handle_command)

    async with app.run_test() as pilot:
        for _ in range(3):
            await pilot.pause()
        input_bar = app.query_one("#input-bar", HistoryInput)
        input_bar.value = "/help"
        await pilot.press("enter")
        await asyncio.wait_for(command_started.wait(), timeout=2)

        assert app._submission_worker is not None
        input_bar.value = "next question"
        await pilot.press("enter")
        await pilot.pause()

        assert input_bar.value == "next question"
        assert len(app.query(UserMessage)) == 1

        release_command.set()
        for _ in range(2):
            await pilot.pause()

        assert app._submission_worker is None


async def test_submission_worker_covers_and_can_cancel_session_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    preflight_started = asyncio.Event()
    release_preflight = asyncio.Event()

    async def initial_session() -> object:
        return _InactiveSession()

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_ensure_session", initial_session)

    async with app.run_test() as pilot:
        for _ in range(3):
            await pilot.pause()

        async def blocking_session() -> object:
            preflight_started.set()
            await release_preflight.wait()
            return _InactiveSession()

        monkeypatch.setattr(app, "_ensure_session", blocking_session)
        input_bar = app.query_one("#input-bar", HistoryInput)
        image = BinaryContent(b"image", media_type="image/png")
        input_bar._active_images[1] = image
        input_bar._image_counter = 1
        input_bar.value = "show [Image #1]"
        await pilot.press("enter")
        await asyncio.wait_for(preflight_started.wait(), timeout=2)

        assert app._submission_worker is not None
        assert input_bar.placeholder == "Ctrl+C to interrupt"
        input_bar.value = "next question"
        await pilot.press("enter")
        await pilot.pause()
        assert input_bar.value == "next question"
        assert len(app.query(UserMessage)) == 1

        input_bar.clear()
        await pilot.press("ctrl+c")
        for _ in range(2):
            await pilot.pause()

        assert app._submission_worker is None
        assert input_bar.value == "show [Image #1]"
        assert input_bar.placeholder == "Ask anything or type /connect"
        assert input_bar._active_images == {1: image}
        messages = [str(message.render()) for message in app.query(SystemMessage)]
        assert messages[-1] == "Interrupted"


async def test_ctrl_c_only_interrupts_or_explains_how_to_quit(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    exits: list[bool] = []
    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_request_exit", lambda: exits.append(True))

    async with app.run_test() as pilot:
        for _ in range(3):
            await pilot.pause()

        input_bar = app.query_one("#input-bar", HistoryInput)
        await pilot.press("ctrl+c", "ctrl+c")

        assert exits == []
        assert input_bar.placeholder == "Press Ctrl+D twice to quit"

        await pilot.press("ctrl+d")

        assert exits == []
        assert input_bar.placeholder == "Press Ctrl+D again to quit"

        await pilot.press("ctrl+d")

        assert exits == [True]


async def test_ctrl_d_edits_draft_and_preserves_active_work(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    exits: list[bool] = []
    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_request_exit", lambda: exits.append(True))

    async with app.run_test() as pilot:
        for _ in range(3):
            await pilot.pause()

        input_bar = app.query_one("#input-bar", HistoryInput)
        input_bar.value = "unfinished draft"
        input_bar.cursor_position = 0
        await pilot.press("ctrl+d", "ctrl+d")

        assert input_bar.value == "finished draft"
        assert exits == []

        input_bar.clear()
        app._submission_worker = object()  # type: ignore[assignment]
        await pilot.press("ctrl+d")

        assert exits == []
        app._submission_worker = None

        await pilot.press("ctrl+d")
        input_bar.value = "changed my mind"
        input_bar.clear()
        await pilot.pause()
        await pilot.press("ctrl+d")

        assert exits == []


async def test_ctrl_c_backs_out_of_screens_and_quit_stays_on_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    from tabulaflow.app.tui.screens.config import ConfigScreen

    app = _app(None)
    exits: list[bool] = []
    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_request_exit", lambda: exits.append(True))

    async with app.run_test() as pilot:
        for _ in range(3):
            await pilot.pause()

        input_bar = app.query_one("#input-bar", HistoryInput)
        input_bar.value = "draft"
        await app.push_screen(ConfigScreen(app._llm_config))
        await pilot.press("ctrl+d", "ctrl+d", "ctrl+q")

        assert isinstance(app.screen, ConfigScreen)
        assert exits == []

        await pilot.press("ctrl+c")

        assert app.screen is app.default_screen
        assert input_bar.value == "draft"


async def test_builtin_quit_runs_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    exits: list[bool] = []
    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_request_exit", lambda: exits.append(True))

    async with app.run_test() as pilot:
        await pilot.pause()
        await app.action_quit()

        assert exits == [True]


async def test_config_selection_persists_and_starts_one_activation(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)
    session = _InactiveSession()
    updates: list[dict[str, object]] = []
    activations: list[ResolvedLLMConfig] = []

    async def fake_ensure_session() -> object:
        app._session = session  # type: ignore[assignment]
        return session

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)
    monkeypatch.setattr(tui, "update_app_config", lambda **prefs: updates.append(prefs))

    async with app.run_test() as pilot:
        for _ in range(3):
            await pilot.pause()
        monkeypatch.setattr(app, "_start_llm_activation", activations.append)
        config = _llm_config(label="Selected")

        selection = ResolvedLLMConfig(config, config)
        app._apply_llm_selection(selection)
        await pilot.pause()

        assert session.selected_llm_config == config
        assert updates == [{"llm": config, "connection_preferences": {}, "endpoint_connections": {}}]
        assert activations == [selection]


async def test_closing_config_restores_input_focus(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(None)

    async def fake_ensure_session() -> object:
        return _InactiveSession()

    _stub_app_startup(app, monkeypatch)
    monkeypatch.setattr(app, "_ensure_session", fake_ensure_session)

    async with app.run_test() as pilot:
        for _ in range(3):
            await pilot.pause()
        explorer_button = app.query_one("#open-explorer-btn", Button)
        explorer_button.disabled = False
        explorer_button.focus()
        await pilot.pause()
        assert explorer_button.has_focus

        app._apply_llm_selection(None)
        await pilot.pause()

        assert app.query_one("#input-bar", HistoryInput).has_focus
