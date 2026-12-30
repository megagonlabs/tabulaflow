"""Interactive LLM configuration screens."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from rich.cells import cell_len, split_graphemes
from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import Screen
from textual.widgets import Static

from tabulaflow.agents.llm import ReasoningLevel
from tabulaflow.app.chatgpt_oauth import ChatGPTOAuth
from tabulaflow.app import claude_code
from tabulaflow.app.config import (
    APP_CONFIG_PATH,
    LLM_REQUEST_RATE_OPTIONS,
    SUBAGENT_AUTO,
    ChatGPTPreference,
    ClaudeCodePreference,
    ConnectionPreference,
    EndpointConnection,
    LLMConfig,
    LLMRoleConfig,
    AppConfig,
    auto_subagent_model,
)
from tabulaflow.app.chatgpt_usage import ChatGPTUsage, describe_reset, describe_window, fetch_chatgpt_usage
from tabulaflow.app.credentials import (
    APIKeyStore,
    ChatGPTAccountStore,
    InvalidCredentialStoreError,
    SavedChatGPTAccount,
    mask_api_key,
    selected_api_key,
)
from tabulaflow.app.model_catalog import (
    ChatGPTDiscoveryResult,
    ChatGPTModelDiscovery,
    VLLMModelDiscovery,
    llm_model_catalog,
    load_local_model_catalog,
)
from tabulaflow.app.providers import (
    CHATGPT_ACCOUNT_LABEL,
    ProviderConnectionSpec,
    ConnectionRoute,
    ProviderSpec,
    connection_label,
    connection_route,
    connection_lists_models,
    model_matches_connection,
    provider_recommendations,
    provider_spec,
    resolve_provider_connection,
)
from tabulaflow.app.tui.screens.providers import (
    NO_MODEL,
    ProviderConnection,
    ProviderPickerScreen,
    connect_provider,
)
from tabulaflow.app.tui.theme import ACCENT_BOLD, ERROR, KEY_HINT, filter_line

# Value details such as "(auto)" stay plain dim on the selected row instead of inheriting its accent.
_VALUE_DETAIL_STYLE = Style(color="default", bold=False, dim=True)
_ERROR_DETAIL_STYLE = Style(color=ERROR, bold=False)
_EFFORT_LEVELS: tuple[ReasoningLevel, ...] = ("minimal", "low", "medium", "high", "xhigh")


def _fit_model_id(model: str, width: int) -> str:
    if width <= 0:
        return ""
    if cell_len(model) <= width:
        return model
    if width == 1:
        return "…"

    provider, separator, name = model.partition(":")
    if not separator:
        name = model
    prefix = f"{provider}{separator}…" if separator else "…"
    prefix_width = cell_len(prefix)
    if prefix_width >= width:
        source = provider if separator else model
        graphemes, _ = split_graphemes(source)
        fitted: list[str] = []
        used = 0
        for start, end, size in graphemes:
            if used + size > width - 1:
                break
            fitted.append(source[start:end])
            used += size
        return f"{''.join(fitted)}…"

    graphemes, _ = split_graphemes(name)
    used = 0
    suffix: list[str] = []
    suffix_width = width - prefix_width
    for start, end, size in reversed(graphemes):
        if used + size > suffix_width:
            break
        suffix.append(name[start:end])
        used += size

    return f"{prefix}{''.join(reversed(suffix))}"


def _describe_usage(usage: ChatGPTUsage, *, now: datetime) -> tuple[str, Style]:
    """Summarize the ChatGPT usage window closest to its limit, styled as an error once a limit is reached."""
    window = usage.closest_window
    if window is None:
        return usage.plan, _VALUE_DETAIL_STYLE
    name = describe_window(window.seconds)
    reset = f"resets {describe_reset(window.resets_at, now=now)}"
    if usage.limit_reached:
        return f"{usage.plan} · {name} limit reached · {reset}", _ERROR_DETAIL_STYLE
    return f"{usage.plan} · {name} {window.used_percent}% used · {reset}", _VALUE_DETAIL_STYLE


def _provider_of(model: str) -> str:
    return model.partition(":")[0]


def _fit_middle(value: str, width: int) -> str:
    """Shorten a value to ``width`` cells with a middle ellipsis, keeping its start and end."""
    if cell_len(value) <= width:
        return value
    if width <= 1:
        return "…" if width == 1 else ""
    head = (width - 1) // 2
    return f"{value[:head]}…{value[len(value) - (width - 1 - head) :]}"


class ModelPickerScreen(Screen[str | None]):
    """Full-screen type-to-filter model picker for one agent role.

    Lists the models of the provider's current connection. With ``auto`` (the
    model an automatic subagent resolves to), a first row selects ``"auto"``.
    """

    can_focus = True

    DEFAULT_CSS = """
    ModelPickerScreen { background: $background; }
    ModelPickerScreen #model-picker { height: 1fr; padding: 1 3; }
    ModelPickerScreen #model-picker-title { height: auto; }
    ModelPickerScreen #model-picker-filter { height: 1; margin-bottom: 1; }
    ModelPickerScreen #model-picker-auto { height: 1; }
    ModelPickerScreen #model-options { height: 1fr; }
    ModelPickerScreen #model-picker-hint { dock: bottom; padding: 0 1; color: #f5f5f5; background: #2a2a2a; }
    """

    BINDINGS = [
        Binding("escape,ctrl+c", "cancel", "Back", show=False, priority=True),
        Binding("up", "move(-1)", "Previous", show=False, priority=True),
        Binding("down", "move(1)", "Next", show=False, priority=True),
        Binding("enter", "select", "Select", show=False, priority=True),
        Binding("backspace", "erase_filter", "Edit filter", show=False, priority=True),
    ]

    def __init__(
        self,
        role: str,
        current: str,
        *,
        provider: str | None = None,
        auto: str | None = None,
        catalog_loader: Callable[[], Awaitable[tuple[str, ...]]] | None = None,
        vllm_discovery: VLLMModelDiscovery | None = None,
        credential_store: APIKeyStore | None = None,
        connection_preferences: Mapping[str, ConnectionPreference] | None = None,
        endpoint_connections: Mapping[str, EndpointConnection] | None = None,
        chatgpt_discovery: ChatGPTModelDiscovery | None = None,
    ) -> None:
        super().__init__()
        self._role = role
        self._auto = auto
        self._first_model_row = 1 if auto is not None else 0
        self._auto_selected = current == SUBAGENT_AUTO
        if self._auto_selected:
            current = ""
        self._provider = provider or current.partition(":")[0]
        self._catalog_loader = catalog_loader or load_local_model_catalog
        self._vllm_discovery = vllm_discovery or VLLMModelDiscovery()
        self._credential_store = credential_store or APIKeyStore()
        self._connection_preferences = dict(connection_preferences or {})
        self._endpoint_connections = dict(endpoint_connections or {})
        self._chatgpt_discovery = chatgpt_discovery or ChatGPTModelDiscovery(
            ChatGPTAccountStore(self._credential_store.path)
        )
        self._chatgpt_result: ChatGPTDiscoveryResult | None = None
        self._discovered_models: tuple[str, ...] | None = None
        self._current = current if model_matches_connection(current, self._provider_connection()) else ""
        self._models = llm_model_catalog(
            current=self._current,
            provider=self._provider,
            recommended=self._recommended(),
            pinned=self._provider_models(),
        )
        self._visible = self._models
        self._cursor = 0 if self._auto_selected else self._model_row(self._current)
        self._filter = ""

    def _model_row(self, model: str) -> int:
        """Return the cursor row of a visible model, else the first model row."""
        index = self._visible.index(model) if model in self._visible else 0
        return self._first_model_row + index

    def compose(self) -> ComposeResult:
        with Vertical(id="model-picker"):
            yield Static(id="model-picker-title")
            yield Static(id="model-picker-filter")
            yield Static(id="model-picker-auto")
            yield Static(id="model-options")
        yield Static(id="model-picker-hint")

    def on_mount(self) -> None:
        self.focus()
        self._refresh()
        self.run_worker(self._load_catalog(), exclusive=True)

    async def _load_catalog(self) -> None:
        preference = self._connection_preferences.get(self._provider)
        if isinstance(preference, ChatGPTPreference):
            await self._discover_chatgpt_models(preference.credential_id)
            return
        if self._provider == "vllm":
            result = await self._vllm_discovery.warm()
            if result is not None and result.error is None:
                self._discovered_models = result.models
            self._update_catalog()
            return
        self._update_catalog(await self._catalog_loader() if self._uses_model_catalog() else ())

    async def _discover_chatgpt_models(self, account_id: str) -> None:
        self._discovered_models = await self._chatgpt_discovery.saved(account_id)
        self._update_catalog()
        self._chatgpt_result = await self._chatgpt_discovery.discover(account_id)
        if self._chatgpt_result.error is None:
            self._discovered_models = self._chatgpt_result.models
        self._update_catalog()

    def _update_catalog(self, available: tuple[str, ...] = ()) -> None:
        connection = self._provider_connection()
        self._models = llm_model_catalog(
            current=self._current,
            recommended=self._recommended(),
            provider=self._provider,
            pinned=self._provider_models(),
            available=tuple(model for model in available if model_matches_connection(model, connection)),
        )
        if self._filter:
            self._apply_filter()
        else:
            auto_selected = self._cursor < self._first_model_row
            index = self._cursor - self._first_model_row
            selected = self._visible[index] if 0 <= index < len(self._visible) else self._current
            self._visible = self._models
            self._cursor = 0 if auto_selected else self._model_row(selected)
            self._refresh()

    def on_resize(self) -> None:
        self.call_after_refresh(self._refresh)

    def on_key(self, event: events.Key) -> None:
        if not event.is_printable or event.character is None:
            return
        self._filter += event.character
        self._apply_filter()
        event.stop()
        event.prevent_default()

    def action_move(self, delta: int) -> None:
        option_count = self._first_model_row + len(self._visible) + (self._custom_model is not None)
        self._cursor = max(0, min(option_count - 1, self._cursor + delta))
        self._refresh()

    def action_select(self) -> None:
        if self._cursor < self._first_model_row:
            self.dismiss(SUBAGENT_AUTO)
            return
        model_index = self._cursor - self._first_model_row
        if model_index < len(self._visible):
            self.dismiss(self._visible[model_index])
        elif (custom_model := self._custom_model) is not None:
            self.dismiss(custom_model)

    def action_erase_filter(self) -> None:
        if self._filter:
            self._filter = self._filter[:-1]
            self._apply_filter()

    def _apply_filter(self) -> None:
        query = self._filter.casefold()
        self._visible = tuple(model for model in self._models if query in model.casefold())
        has_models = bool(self._visible) or self._custom_model is not None
        self._cursor = self._first_model_row if has_models or self._auto is None else 0
        self._refresh()

    def action_cancel(self) -> None:
        self.dismiss(None)

    @property
    def _custom_model(self) -> str | None:
        """The typed model ID for the current connection, offered when its list may be incomplete."""
        if not self._filter or self._lists_provider_models():
            return None
        prefix = f"{self._provider}:"
        model = self._filter if self._filter.startswith(prefix) else f"{prefix}{self._filter}"
        try:
            model = LLMRoleConfig(model=model).model
        except ValueError:
            return None
        if not model_matches_connection(model, self._provider_connection()):
            return None
        return model if model not in self._models else None

    def _refresh(self) -> None:
        title_text = "Choose main model" if self._role == "main" else "Choose subagent model"
        context = connection_label(
            provider_spec(self._provider),
            self._provider_connection(),
            self._connection_preferences.get(self._provider),
        )
        title = Text.assemble((title_text, "bold"), (f" · {context}", "dim"))
        self.query_one("#model-picker-title", Static).update(title)

        self.query_one("#model-picker-filter", Static).update(filter_line(self._filter))

        custom_model = self._custom_model
        recommended = frozenset(self._recommended())
        rows = [(model, False) for model in self._visible]
        if custom_model is not None:
            rows.append((custom_model, True))
        status = self._status()
        show_no_matches = not rows and (bool(self._filter) or status is None)

        options_widget = self.query_one("#model-options", Static)
        options = Text(overflow="ellipsis", no_wrap=True)
        if show_no_matches:
            options.append(f"  No matching models from {context}\n", style="dim")
        status_lines: list[Text] = (
            list(Text(status, style="dim").wrap(self.app.console, max(1, options_widget.content_size.width - 2)))
            if status is not None
            else []
        )
        status_height = (2 + len(status_lines) if status_lines else 0) + (1 if show_no_matches else 0)
        if rows:
            start, end, show_above, show_below = self._model_window(
                len(rows), options_widget.content_size.height - status_height
            )
            if show_above:
                options.append(f"  ↑ {start} more\n", style="dim")
            for index in range(start, end):
                model, is_custom = rows[index]
                selected = index + self._first_model_row == self._cursor
                current = model == self._current
                options.append("❯ " if selected else "  ", style=ACCENT_BOLD if selected else "")
                options.append("● " if current else "  ", style=ACCENT_BOLD if current else "")
                leading = "Use " if is_custom else ""
                annotation = self._annotation(model, is_custom=is_custom, recommended=recommended)
                model_width = max(
                    1,
                    options_widget.content_size.width - 4 - cell_len(leading) - cell_len(annotation),
                )
                model_style = ACCENT_BOLD if current else "bold" if selected else ""
                options.append(leading, style=model_style)
                options.append(_fit_model_id(model.partition(":")[2], model_width), style=model_style)
                options.append(annotation, style="dim")
                options.append("\n")
            if show_below:
                options.append(f"  ↓ {len(rows) - end} more", style="dim")
        if status_lines:
            if options.plain and not options.plain.endswith("\n"):
                options.append("\n")
            options.append("\n")
            for line in status_lines:
                line.rstrip()
                options.append("\n  ")
                options.append_text(line)
        options_widget.update(options)

        auto_row = self.query_one("#model-picker-auto", Static)
        auto_row.display = self._auto is not None
        if self._auto is not None:
            auto_cursor = self._cursor == 0
            auto = Text(overflow="ellipsis", no_wrap=True)
            auto.append("❯ " if auto_cursor else "  ", style=ACCENT_BOLD if auto_cursor else "")
            auto.append("● " if self._auto_selected else "  ", style=ACCENT_BOLD if self._auto_selected else "")
            auto.append("Auto", style=ACCENT_BOLD if self._auto_selected else "bold" if auto_cursor else "")
            auto.append(f" ({self._auto.partition(':')[2]})", style="dim")
            auto_row.update(auto)

        hint = Text.assemble(
            ("Esc", KEY_HINT),
            (" Back    ", "dim"),
            ("Enter", KEY_HINT),
            (" Select", "dim"),
        )
        self.query_one("#model-picker-hint", Static).update(hint)

    def _provider_connection(self) -> ProviderConnectionSpec | None:
        return resolve_provider_connection(provider_spec(self._provider), self._endpoint_connections)

    def _provider_models(self) -> tuple[str, ...]:
        if isinstance(self._connection_preferences.get(self._provider), ClaudeCodePreference):
            return ("anthropic:claude-opus-5-5", "anthropic:claude-sonnet-5-5", "anthropic:claude-fable-5-2")
        if self._lists_provider_models():
            return self._discovered_models or ()
        connection = self._provider_connection()
        return connection.models if connection is not None else ()

    def _recommended(self) -> tuple[str, ...]:
        """Return the recommended main model, the first recommendation the connection offers, if any."""
        if self._role != "main":
            return ()
        recommendations = provider_recommendations(provider_spec(self._provider), self._provider_connection())
        if self._lists_provider_models():
            recommendations = tuple(model for model in recommendations if model in (self._discovered_models or ()))
        return recommendations[:1]

    def _lists_provider_models(self) -> bool:
        return connection_lists_models(self._provider, self._connection_preferences)

    def _annotation(self, model: str, *, is_custom: bool, recommended: frozenset[str]) -> str:
        if is_custom:
            return "  (custom)"
        if self._discovered_models is not None and model not in self._discovered_models:
            return "  (not available)"
        return "  (recommended)" if model in recommended else ""

    def _uses_model_catalog(self) -> bool:
        if isinstance(self._connection_preferences.get(self._provider), ClaudeCodePreference):
            return False
        if self._lists_provider_models():
            return False
        connection = self._provider_connection()
        return connection is None or connection.uses_model_catalog

    def _uses_chatgpt(self) -> bool:
        return isinstance(self._connection_preferences.get(self._provider), ChatGPTPreference)

    def _status(self) -> str | None:
        if self._uses_chatgpt():
            return self._chatgpt_status()
        return self._vllm_status() if self._show_vllm_status() else None

    def _chatgpt_status(self) -> str | None:
        if self._filter:
            return None
        if self._chatgpt_result is None:
            return f"{CHATGPT_ACCOUNT_LABEL} · discovering models…"
        error = self._chatgpt_result.error
        return f"{CHATGPT_ACCOUNT_LABEL} · {error}" if error is not None else None

    def _show_vllm_status(self) -> bool:
        if self._provider != "vllm":
            return False
        result = self._vllm_discovery.result()
        if result is not None and result.error is None:
            return False
        query = self._filter.casefold()
        return not query or query in "vllm local"

    def _vllm_status(self) -> str:
        if not self._vllm_discovery.base_url:
            return "vLLM · no endpoint connected"
        result = self._vllm_discovery.result()
        if result is None:
            return "vLLM · discovering models…"
        assert result.error is not None
        detail = result.error
        endpoint = f"{self._vllm_discovery.endpoint_label}: " if self._vllm_discovery.endpoint_label else ""
        return f"vLLM · {endpoint}{detail}"

    def _model_window(self, row_count: int, height: int) -> tuple[int, int, bool, bool]:
        available = max(1, height)
        cursor = min(max(self._cursor - self._first_model_row, 0), row_count - 1)
        for capacity in range(min(row_count, available), 0, -1):
            start = max(0, min(cursor - capacity // 2, row_count - capacity))
            end = start + capacity
            show_above = start > 0
            show_below = end < row_count
            if capacity + show_above + show_below <= available:
                return start, end, show_above, show_below

        start = cursor
        end = start + 1
        show_above = start > 0 and available > 1
        show_below = end < row_count and available > 1 + show_above
        return start, end, show_above, show_below


_FIELD_LABELS = {
    "provider": "Model provider",
    "main-model": "Model",
    "main-effort": "Effort",
    "subagent-model": "Subagent model",
    "subagent-effort": "Subagent effort",
    "concurrency": "Parallel subagents",
    "request-limit": "Request limit",
}
_LABEL_WIDTH = max(map(len, _FIELD_LABELS.values())) + 2
_CYCLED_FIELDS = frozenset({"main-effort", "subagent-effort", "concurrency", "request-limit"})


class ConfigScreen(Screen[AppConfig | None]):
    """Full-screen editor for the model provider and the main-agent and subagent model settings.

    Choosing no model as the provider hides the model settings and keeps them
    for when a model is connected again.
    """

    DEFAULT_CSS = """
    ConfigScreen { background: $background; }
    ConfigScreen #config-body { padding: 1 3; }
    ConfigScreen .config-field { height: 1; padding: 0 1; }
    ConfigScreen #config-hint { dock: bottom; padding: 0 1; color: #f5f5f5; background: #2a2a2a; }
    """

    BINDINGS = [
        Binding("escape,ctrl+c", "close", "Back", show=False),
        Binding("up", "move(-1)", "Previous", show=False),
        Binding("down", "move(1)", "Next", show=False),
        Binding("left", "change(-1)", "Previous value", show=False),
        Binding("right", "change(1)", "Next value", show=False),
        Binding("enter", "edit", "Select", show=False),
    ]

    def __init__(
        self,
        current: AppConfig,
        *,
        catalog_loader: Callable[[], Awaitable[tuple[str, ...]]] | None = None,
        vllm_discovery: VLLMModelDiscovery | None = None,
        credential_store: APIKeyStore | None = None,
        chatgpt_oauth: ChatGPTOAuth | None = None,
        chatgpt_usage: Callable[[str], Awaitable[ChatGPTUsage | None]] | None = None,
    ) -> None:
        super().__init__()
        self._catalog_loader = catalog_loader or load_local_model_catalog
        self._vllm_discovery = vllm_discovery or VLLMModelDiscovery()
        self._credential_store = credential_store or APIKeyStore()
        self._chatgpt_oauth = chatgpt_oauth or ChatGPTOAuth()
        self._chatgpt_usage = chatgpt_usage or self._fetch_saved_account_usage
        self._usage: ChatGPTUsage | None = None
        self._connection_preferences = dict(current.connection_preferences)
        self._endpoint_connections = dict(current.endpoint_connections)
        self._credentials_changed = False
        self._enabled = current.llm_enabled
        self._config = current.llm.model_copy(deep=True) if current.llm is not None else None
        self._initial = (self._enabled, current.llm)
        self._provider = self._describe_provider()
        self._cursor = 0

    @property
    def dirty(self) -> bool:
        return (self._enabled, self._config) != self._initial or self._credentials_changed

    @property
    def _llm(self) -> LLMConfig | None:
        """The model settings in use, or None without a model."""
        return self._config if self._enabled else None

    @property
    def _runtime(self) -> LLMConfig | None:
        return AppConfig(llm=self._llm, connection_preferences=self._connection_preferences).runtime_config

    @property
    def _fields(self) -> tuple[str, ...]:
        runtime = self._runtime
        if runtime is None:
            return ("provider",)
        return tuple(field for field in _FIELD_LABELS if field != "request-limit" or runtime.request_limit is not None)

    def compose(self) -> ComposeResult:
        config_path = APP_CONFIG_PATH.replace(str(Path.home()), "~", 1)
        with Vertical(id="config-body"):
            yield Static(
                Text.assemble(("Configuration", "bold"), (f" · saved to {config_path}", "dim")), id="config-title"
            )
            yield Static("")
            for field in _FIELD_LABELS:
                yield Static(id=f"field-{field}", classes="config-field")
                if field == "provider":
                    yield Static(id="provider-usage", classes="config-field")
        yield Static(id="config-hint")

    def on_mount(self) -> None:
        self._load_usage()
        self._refresh()

    def on_resize(self) -> None:
        self._refresh()

    def action_move(self, delta: int) -> None:
        self._cursor = max(0, min(len(self._fields) - 1, self._cursor + delta))
        self._refresh()

    def action_change(self, delta: int) -> None:
        field = self._fields[self._cursor]
        if (config := self._llm) is None:
            return
        if field == "request-limit":
            index = LLM_REQUEST_RATE_OPTIONS.index(config.requests_per_minute)
            config.requests_per_minute = LLM_REQUEST_RATE_OPTIONS[(index + delta) % len(LLM_REQUEST_RATE_OPTIONS)]
        elif field == "concurrency":
            runtime = self._runtime
            assert runtime is not None
            presets = (1, 2, 4, 8) if runtime.uses_claude_workers else (1, 2, 4, 8, 16, 32, 50, 100, 250, 500, 1000)
            current = config.subagent.concurrency
            options = [None, *sorted(set(presets) | ({current} if current is not None else set()))]
            config.subagent = config.subagent.model_copy(
                update={"concurrency": options[(options.index(current) + delta) % len(options)]}
            )
        elif field.endswith("-effort"):
            role_name = field.split("-", 1)[0]
            role = cast(LLMRoleConfig, getattr(config, role_name))
            index = _EFFORT_LEVELS.index(role.effort) if role.effort in _EFFORT_LEVELS else 2
            role.effort = _EFFORT_LEVELS[(index + delta) % len(_EFFORT_LEVELS)]
        self._refresh()

    def action_edit(self) -> None:
        field = self._fields[self._cursor]
        if field in _CYCLED_FIELDS:
            self.action_change(1)
        elif field == "provider":
            self.run_worker(self._change_provider(), group="provider", exclusive=True)
        elif (config := self._llm) is not None:
            role_name = field.removesuffix("-model")
            role = cast(LLMRoleConfig, getattr(config, role_name))
            picker = ModelPickerScreen(
                role_name,
                role.model,
                provider=_provider_of(config.main.model),
                auto=auto_subagent_model(config.main.model) if role_name == "subagent" else None,
                catalog_loader=self._catalog_loader,
                vllm_discovery=self._vllm_discovery,
                credential_store=self._credential_store,
                connection_preferences=self._connection_preferences,
                endpoint_connections=self._endpoint_connections,
            )
            self.app.push_screen(picker, lambda model: self._set_model(role, model))

    def _set_model(self, role: LLMRoleConfig, model: str | None) -> None:
        if model is not None:
            role.model = model
        self._refresh()

    async def _change_provider(self) -> None:
        """Connect a provider and its main model, or choose no model while keeping the model settings."""
        kept_model = self._config.main.model if self._config is not None else None
        previous_route = self._route(kept_model)
        result = await connect_model(
            self.app,
            self._connection_preferences,
            self._endpoint_connections,
            current_model=kept_model or "",
            no_model_selected=self._llm is None,
            catalog_loader=self._catalog_loader,
            vllm_discovery=self._vllm_discovery,
            credential_store=self._credential_store,
            chatgpt_oauth=self._chatgpt_oauth,
        )
        if result is None:
            return
        if result == NO_MODEL:
            self._enabled = False
        else:
            assert isinstance(result, ModelConnection)
            self._credentials_changed = True
            self._connection_preferences = result.connection_preferences
            self._endpoint_connections = result.endpoint_connections
            if self._config is None:
                self._config = LLMConfig(main=LLMRoleConfig(model=result.model))
            else:
                self._config.main.model = result.model
                if self._route(result.model) != previous_route:
                    self._config.subagent = self._config.subagent.model_copy(
                        update={"model": SUBAGENT_AUTO, "concurrency": None}
                    )
            self._enabled = True
        self._provider = self._describe_provider()
        self._load_usage()
        self._refresh()

    def _load_usage(self) -> None:
        """Fetch details of the selected subscription."""
        self._usage = None
        self.workers.cancel_group(self, "usage")
        if self._llm is None:
            return
        preference = self._connection_preferences.get(_provider_of(self._llm.main.model))
        if isinstance(preference, ChatGPTPreference):
            self.run_worker(self._show_usage(preference.credential_id), group="usage")
        elif isinstance(preference, ClaudeCodePreference):
            self.run_worker(self._show_claude_account(), group="usage")

    async def _show_claude_account(self) -> None:
        try:
            account = await claude_code.account()
        except claude_code.ClaudeCodeError:
            self._provider = ("Claude subscription", "check Claude Code sign-in", _ERROR_DETAIL_STYLE)
        else:
            self._provider = (
                "Claude subscription",
                account.label if account else "not signed in",
                _VALUE_DETAIL_STYLE if account else _ERROR_DETAIL_STYLE,
            )
        self._refresh()

    async def _show_usage(self, account_id: str) -> None:
        self._usage = await self._chatgpt_usage(account_id)
        self._refresh()

    async def _fetch_saved_account_usage(self, account_id: str) -> ChatGPTUsage | None:
        return await fetch_chatgpt_usage(
            SavedChatGPTAccount(ChatGPTAccountStore(self._credential_store.path), account_id)
        )

    def _route(self, model: str | None) -> ConnectionRoute | None:
        if model is None:
            return None
        return connection_route(_provider_of(model), self._connection_preferences, self._endpoint_connections)

    def _describe_provider(self) -> tuple[str, str, Style]:
        """Name the main model's connection, and the account, endpoint, or API key that tells it apart."""
        if self._llm is None:
            return "No model", "explore data only", _VALUE_DETAIL_STYLE
        provider = provider_spec(_provider_of(self._llm.main.model))
        preference = self._connection_preferences.get(provider.id)
        label = connection_label(
            provider, resolve_provider_connection(provider, self._endpoint_connections), preference
        )
        if isinstance(preference, ClaudeCodePreference):
            return label, "via Claude Code", _VALUE_DETAIL_STYLE
        if isinstance(preference, ChatGPTPreference):
            try:
                account = ChatGPTAccountStore(self._credential_store.path).get(preference.credential_id)
            except InvalidCredentialStoreError:
                account = None
            if account is None:
                return label, "account not found", _ERROR_DETAIL_STYLE
            return label, account.display_label, _VALUE_DETAIL_STYLE
        if provider.id == "vllm":
            return label, self._vllm_discovery.endpoint_label or "", _VALUE_DETAIL_STYLE
        if not provider.api_key_vars:
            return label, "", _VALUE_DETAIL_STYLE
        try:
            saved = self._credential_store.load()
        except InvalidCredentialStoreError:
            saved = {}
        selected = selected_api_key(provider, preference, saved)
        if selected is None:
            return label, "no API key", _ERROR_DETAIL_STYLE
        return label, f"API key {mask_api_key(selected.key) or '••••'}", _VALUE_DETAIL_STYLE

    def action_close(self) -> None:
        if not self.dirty:
            self.dismiss(None)
        else:
            self.dismiss(
                AppConfig(
                    llm=self._config.model_copy(deep=True) if self._config is not None else None,
                    llm_enabled=self._enabled,
                    connection_preferences=self._connection_preferences,
                    endpoint_connections=self._endpoint_connections,
                )
            )

    def _refresh(self) -> None:
        fields = self._fields
        self._cursor = min(self._cursor, len(fields) - 1)
        for field in _FIELD_LABELS:
            widget = self.query_one(f"#field-{field}", Static)
            widget.display = field in fields
            if field in fields:
                cursor = fields.index(field) == self._cursor
                widget.update(self._render_field(field, cursor=cursor, width=widget.content_size.width))

        usage_line = self.query_one("#provider-usage", Static)
        usage_line.display = self._usage is not None
        if self._usage is not None:
            usage, style = _describe_usage(self._usage, now=datetime.now().astimezone())
            usage_line.update(Text(" " * (2 + _LABEL_WIDTH) + usage, style=style, overflow="ellipsis", no_wrap=True))

        hint = Text.assemble(("Esc", KEY_HINT), (" Back    ", "dim"))
        field = self._fields[self._cursor]
        if field in _CYCLED_FIELDS:
            hint.append_text(Text.assemble(("←→", KEY_HINT), (" Change", "dim")))
        else:
            hint.append_text(Text.assemble(("Enter", KEY_HINT), (" Change", "dim")))
        self.query_one("#config-hint", Static).update(hint)

    def _render_field(self, field: str, *, cursor: bool, width: int) -> Text:
        text = Text("❯ " if cursor else "  ", style=ACCENT_BOLD if cursor else "", overflow="ellipsis", no_wrap=True)
        text.append(f"{_FIELD_LABELS[field]:<{_LABEL_WIDTH}}", style="bold" if cursor else "")
        value_style = "bold" if cursor else ""
        if field == "provider":
            label, detail, detail_style = self._provider
            text.append(label, style=value_style)
            if detail:
                text.append(" · ", style=_VALUE_DETAIL_STYLE)
                detail_width = width - 2 - _LABEL_WIDTH - cell_len(label) - 3
                text.append(_fit_middle(detail, detail_width), style=detail_style)
            return text
        config = self._llm
        assert config is not None
        if field.endswith("-model"):
            auto = field == "subagent-model" and config.subagent.model == SUBAGENT_AUTO
            model = config.subagent_model if field == "subagent-model" else config.main.model
            suffix = " (auto)" if auto else ""
            model_width = width - 2 - _LABEL_WIDTH - cell_len(suffix)
            name = model.partition(":")[2] or model
            text.append(_fit_model_id(name, model_width) if model_width > 0 else name, style=value_style)
            text.append(suffix, style=_VALUE_DETAIL_STYLE)
            return text
        if field == "concurrency":
            runtime = self._runtime
            assert runtime is not None
            text.append("‹ ", style="dim")
            text.append(str(runtime.fanout_concurrency), style=value_style)
            if config.subagent.concurrency is None:
                text.append(" (auto)", style=_VALUE_DETAIL_STYLE)
            text.append(" ›", style="dim")
            return text
        values = {
            "main-effort": str(config.main.effort),
            "subagent-effort": str(config.subagent.effort),
            "request-limit": f"{config.requests_per_minute:,}/min",
        }
        if field in _CYCLED_FIELDS:
            text.append("‹ ", style="dim")
            text.append(values[field], style=value_style)
            text.append(" ›", style="dim")
        else:
            text.append(values[field], style=value_style)
        return text


@dataclass(frozen=True)
class ModelConnection:
    """A main model and the connection settings that serve it."""

    model: str
    connection_preferences: dict[str, ConnectionPreference]
    endpoint_connections: dict[str, EndpointConnection]


async def connect_model(
    app: App[Any],
    connection_preferences: Mapping[str, ConnectionPreference],
    endpoint_connections: Mapping[str, EndpointConnection],
    *,
    current_model: str = "",
    no_model_selected: bool = False,
    first_launch: bool = False,
    catalog_loader: Callable[[], Awaitable[tuple[str, ...]]] | None = None,
    vllm_discovery: VLLMModelDiscovery | None = None,
    credential_store: APIKeyStore | None = None,
    chatgpt_oauth: ChatGPTOAuth | None = None,
    chatgpt_discovery: ChatGPTModelDiscovery | None = None,
) -> ModelConnection | Literal["no-model"] | None:
    """Choose a provider, connect it, and choose its main model, or choose no model; must run in a worker.

    ``no_model_selected`` marks no model as the current choice while
    ``current_model`` keeps the model to restore. The model picker opens, on the recommended model, whenever a model must be
    chosen. Reconnecting the route that serves ``current_model``, such as
    replacing its API key, keeps that model unless the connection no longer
    offers it, and a connection offering a single model uses it. Backing out of
    a connection or the model picker returns to the provider picker.

    Returns:
        The chosen model and its connection settings, ``NO_MODEL`` when the user
        chooses to explore data without a model, or None when the user backs out.
    """
    credential_store = credential_store or APIKeyStore()
    vllm_discovery = vllm_discovery or VLLMModelDiscovery()
    chatgpt_oauth = chatgpt_oauth or ChatGPTOAuth()
    chatgpt_discovery = chatgpt_discovery or ChatGPTModelDiscovery(ChatGPTAccountStore(credential_store.path))
    current_provider = current_model.partition(":")[0]
    current_route = (
        connection_route(current_provider, connection_preferences, endpoint_connections) if current_model else None
    )
    while True:
        current = NO_MODEL if no_model_selected else current_provider
        provider = await app.push_screen_wait(ProviderPickerScreen(current, first_launch=first_launch))
        if not isinstance(provider, ProviderSpec):
            return provider
        connected = await connect_provider(
            app,
            provider,
            connection_preferences,
            endpoint_connections,
            credential_store=credential_store,
            vllm_discovery=vllm_discovery,
            chatgpt_oauth=chatgpt_oauth,
        )
        if connected is None:
            continue
        preferences, endpoints = connected.connection_preferences, connected.endpoint_connections
        reconnected = connection_route(provider.id, preferences, endpoints) == current_route
        offered = await _offered_models(provider, connected, chatgpt_discovery) if reconnected else connected.models
        if reconnected and (offered is None or current_model in offered):
            return ModelConnection(current_model, preferences, endpoints)
        if offered is not None and len(offered) == 1:
            return ModelConnection(offered[0], preferences, endpoints)
        picker = ModelPickerScreen(
            "main",
            "",
            provider=provider.id,
            catalog_loader=catalog_loader,
            vllm_discovery=vllm_discovery,
            credential_store=credential_store,
            connection_preferences=preferences,
            endpoint_connections=endpoints,
            chatgpt_discovery=chatgpt_discovery,
        )
        if (model := await app.push_screen_wait(picker)) is not None:
            return ModelConnection(model, preferences, endpoints)


async def _offered_models(
    provider: ProviderSpec, connected: ProviderConnection, chatgpt_discovery: ChatGPTModelDiscovery
) -> tuple[str, ...] | None:
    """Return the models a connection reports offering, or None when it does not report them."""
    if connected.models is not None:
        return connected.models
    preference = connected.connection_preferences.get(provider.id)
    if isinstance(preference, ChatGPTPreference):
        result = await chatgpt_discovery.discover(preference.credential_id)
        return result.models if result.error is None else None
    return None


async def connect_first_model(
    app: App[Any],
    current: AppConfig,
    *,
    catalog_loader: Callable[[], Awaitable[tuple[str, ...]]] | None = None,
    vllm_discovery: VLLMModelDiscovery | None = None,
    credential_store: APIKeyStore | None = None,
    chatgpt_oauth: ChatGPTOAuth | None = None,
) -> AppConfig | None:
    """Guide connecting a first model provider; must run in a worker.

    The subagent model is automatic.

    Returns:
        The connected configuration, the model switched off when the user
        chooses to explore data without one, or None when the user skips.
    """
    result = await connect_model(
        app,
        current.connection_preferences,
        current.endpoint_connections,
        first_launch=True,
        catalog_loader=catalog_loader,
        vllm_discovery=vllm_discovery,
        credential_store=credential_store,
        chatgpt_oauth=chatgpt_oauth,
    )
    if result is None:
        return None
    if result == NO_MODEL:
        return AppConfig(
            llm_enabled=False,
            connection_preferences=current.connection_preferences,
            endpoint_connections=current.endpoint_connections,
        )
    assert isinstance(result, ModelConnection)
    return AppConfig(
        llm=LLMConfig(main=LLMRoleConfig(model=result.model)),
        connection_preferences=result.connection_preferences,
        endpoint_connections=result.endpoint_connections,
    )
