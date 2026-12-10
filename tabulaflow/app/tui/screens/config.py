"""Interactive LLM configuration screens."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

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
from tabulaflow.app.config import (
    APP_CONFIG_PATH,
    LLM_REQUEST_RATE_OPTIONS,
    SUBAGENT_AUTO,
    ChatGPTPreference,
    ConnectionPreference,
    EndpointConnection,
    LLMConfig,
    LLMRoleConfig,
    AppConfig,
    auto_subagent_model,
)
from tabulaflow.app.credentials import APIKeyStore, ChatGPTAccountStore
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
    ProviderSpec,
    connection_label,
    connection_lists_models,
    default_llm_config,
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
from tabulaflow.app.tui.theme import ACCENT_BOLD, KEY_HINT, filter_line

# Connection labels stay plain dim on the selected row instead of inheriting its accent.
_CONNECTION_LABEL_STYLE = Style(color="default", bold=False, dim=True)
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


class ModelPickerScreen(Screen[str | None]):
    """Full-screen type-to-filter model picker for one agent role.

    The first row changes the provider, or with ``auto`` (the model an automatic
    subagent resolves to) selects ``"auto"``.
    """

    can_focus = True

    DEFAULT_CSS = """
    ModelPickerScreen { background: $background; }
    ModelPickerScreen #model-picker { height: 1fr; padding: 1 3; }
    ModelPickerScreen #model-picker-title { height: auto; }
    ModelPickerScreen #model-picker-filter { height: 1; margin-bottom: 1; }
    ModelPickerScreen #model-picker-action { height: 1; }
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
        connection_preferences: dict[str, ConnectionPreference] | None = None,
        endpoint_connections: dict[str, EndpointConnection] | None = None,
        chatgpt_oauth: ChatGPTOAuth | None = None,
        chatgpt_discovery: ChatGPTModelDiscovery | None = None,
    ) -> None:
        super().__init__()
        self._role = role
        self._auto = auto
        self._auto_selected = current == SUBAGENT_AUTO
        if self._auto_selected:
            current = ""
        self._provider = provider or current.partition(":")[0]
        self._catalog_loader = catalog_loader or load_local_model_catalog
        self._vllm_discovery = vllm_discovery or VLLMModelDiscovery()
        self._credential_store = credential_store or APIKeyStore()
        self._connection_preferences = dict(connection_preferences or {})
        self._endpoint_connections = dict(endpoint_connections or {})
        self._chatgpt_oauth = chatgpt_oauth or ChatGPTOAuth()
        self._chatgpt_discovery = chatgpt_discovery or ChatGPTModelDiscovery(
            ChatGPTAccountStore(self._credential_store.path)
        )
        self._chatgpt_result: ChatGPTDiscoveryResult | None = None
        self._discovered_models: tuple[str, ...] | None = None
        self._credentials_changed = False
        self._current = current if model_matches_connection(current, self._provider_connection()) else ""
        self._models = llm_model_catalog(
            current=self._current,
            provider=self._provider,
            recommended=self._listed_recommendations(),
            pinned=self._provider_models(),
        )
        self._visible = self._models
        self._cursor = (
            0 if self._auto_selected else self._visible.index(self._current) + 1 if self._current in self._visible else 1
        )
        self._filter = ""

    @property
    def credentials_changed(self) -> bool:
        return self._credentials_changed

    @property
    def connection_preferences(self) -> dict[str, ConnectionPreference]:
        return self._connection_preferences

    @property
    def endpoint_connections(self) -> dict[str, EndpointConnection]:
        return self._endpoint_connections

    def compose(self) -> ComposeResult:
        with Vertical(id="model-picker"):
            yield Static(id="model-picker-title")
            yield Static(id="model-picker-filter")
            yield Static(id="model-picker-action")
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
            recommended=self._listed_recommendations(),
            provider=self._provider,
            pinned=self._provider_models(),
            available=tuple(model for model in available if model_matches_connection(model, connection)),
        )
        if self._filter:
            self._apply_filter()
        else:
            provider_selected = self._cursor == 0
            selected = self._visible[self._cursor - 1] if 1 <= self._cursor <= len(self._visible) else self._current
            self._visible = self._models
            if provider_selected:
                self._cursor = 0
            elif selected in self._visible:
                self._cursor = self._visible.index(selected) + 1
            else:
                self._cursor = 1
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
        option_count = len(self._visible) + (self._custom_model is not None) + 1
        self._cursor = max(0, min(option_count - 1, self._cursor + delta))
        self._refresh()

    def action_select(self) -> None:
        if self._cursor == 0:
            if self._auto is not None:
                self.dismiss(SUBAGENT_AUTO)
            else:
                self.run_worker(self._change_connection(), group="connection", exclusive=True)
            return
        model_index = self._cursor - 1
        if model_index < len(self._visible):
            self.dismiss(self._visible[model_index])
        elif (custom_model := self._custom_model) is not None:
            self.dismiss(custom_model)

    async def _change_connection(self) -> None:
        provider = await self.app.push_screen_wait(ProviderPickerScreen(self._provider))
        if not isinstance(provider, ProviderSpec):
            return
        connected = await connect_provider(
            self.app,
            provider,
            self._connection_preferences,
            self._endpoint_connections,
            credential_store=self._credential_store,
            vllm_discovery=self._vllm_discovery,
            chatgpt_oauth=self._chatgpt_oauth,
        )
        if connected is None:
            return
        self._credentials_changed = True
        self._connection_preferences = connected.connection_preferences
        self._endpoint_connections = connected.endpoint_connections
        if connected.models is not None and len(connected.models) == 1:
            self.dismiss(connected.models[0])
            return
        self._change_provider(provider.id)

    def _change_provider(self, provider: str) -> None:
        self._provider = provider
        self._chatgpt_result = None
        self._discovered_models = None
        self._current = ""
        self._filter = ""
        self._models = llm_model_catalog(
            current="",
            recommended=self._listed_recommendations(provider),
            provider=provider,
            pinned=self._provider_models(provider),
        )
        self._visible = self._models
        self._cursor = 1
        self._refresh()
        self.focus()
        self.run_worker(self._load_catalog(), exclusive=True)

    def action_erase_filter(self) -> None:
        if self._filter:
            self._filter = self._filter[:-1]
            self._apply_filter()

    def _apply_filter(self) -> None:
        query = self._filter.casefold()
        self._visible = tuple(model for model in self._models if query in model.casefold())
        self._cursor = 1 if self._visible or self._custom_model is not None else 0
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
        provider = provider_spec(self._provider)
        context = connection_label(
            provider, self._provider_connection(), self._connection_preferences.get(self._provider)
        )
        title = Text.assemble((title_text, "bold"), (f" · {context}", "dim"))
        self.query_one("#model-picker-title", Static).update(title)

        self.query_one("#model-picker-filter", Static).update(filter_line(self._filter))

        custom_model = self._custom_model
        recommended = frozenset(self._listed_recommendations())
        rows = [(model, False) for model in self._visible]
        if custom_model is not None:
            rows.append((custom_model, True))
        status = self._status()
        show_no_matches = not rows and (bool(self._filter) or status is None)

        options_widget = self.query_one("#model-options", Static)
        options = Text(overflow="ellipsis", no_wrap=True)
        if show_no_matches:
            options.append("  No matching models\n", style="dim")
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
                selected = index + 1 == self._cursor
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

        action_selected = self._cursor == 0
        action = Text(overflow="ellipsis", no_wrap=True)
        action.append("❯ " if action_selected else "  ", style=ACCENT_BOLD if action_selected else "")
        if self._auto is not None:
            action.append("● " if self._auto_selected else "  ", style=ACCENT_BOLD if self._auto_selected else "")
            label_style = ACCENT_BOLD if self._auto_selected else "bold" if action_selected else ""
            action.append("Auto", style=label_style)
            action.append(f" ({self._auto.partition(':')[2]})", style="dim")
        else:
            action.append("  ")
            label = "Change provider or connection" if provider.connections else "Change provider"
            action.append(label, style="bold" if action_selected else "")
        self.query_one("#model-picker-action", Static).update(action)

        hint = Text.assemble(
            ("Esc", KEY_HINT),
            (" Back    ", "dim"),
            ("Enter", KEY_HINT),
            (" Select", "dim"),
        )
        self.query_one("#model-picker-hint", Static).update(hint)

    def _provider_connection(self, provider: str | None = None) -> ProviderConnectionSpec | None:
        return resolve_provider_connection(provider_spec(provider or self._provider), self._endpoint_connections)

    def _provider_models(self, provider: str | None = None) -> tuple[str, ...]:
        if self._lists_provider_models(provider):
            return self._discovered_models or ()
        connection = self._provider_connection(provider)
        return connection.models if connection is not None else ()

    def _listed_recommendations(self, provider: str | None = None) -> tuple[str, ...]:
        if self._role != "main":
            return ()
        provider_id = provider or self._provider
        recommendations = provider_recommendations(provider_spec(provider_id), self._provider_connection(provider_id))
        if not self._lists_provider_models(provider):
            return recommendations
        return tuple(model for model in recommendations if model in (self._discovered_models or ()))

    def _lists_provider_models(self, provider: str | None = None) -> bool:
        return connection_lists_models(provider or self._provider, self._connection_preferences)

    def _annotation(self, model: str, *, is_custom: bool, recommended: frozenset[str]) -> str:
        if is_custom:
            return "  (custom)"
        if self._discovered_models is not None and model not in self._discovered_models:
            return "  (not available)"
        return "  (recommended)" if model in recommended else ""

    def _uses_model_catalog(self, provider: str | None = None) -> bool:
        if self._lists_provider_models(provider):
            return False
        connection = self._provider_connection(provider)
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
        cursor = min(max(self._cursor - 1, 0), row_count - 1)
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


class ConfigScreen(Screen[AppConfig | None]):
    """Full-screen editor for main-agent and subagent model settings.

    Opens on a configuration with model settings; without them, connect a
    first model with ``connect_first_model`` instead.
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
    ) -> None:
        super().__init__()
        self._current = current
        self._catalog_loader = catalog_loader or load_local_model_catalog
        self._vllm_discovery = vllm_discovery or VLLMModelDiscovery()
        self._credential_store = credential_store or APIKeyStore()
        self._chatgpt_oauth = chatgpt_oauth or ChatGPTOAuth()
        self._connection_preferences = dict(current.connection_preferences)
        self._endpoint_connections = dict(current.endpoint_connections)
        self._credentials_changed = False
        if current.llm is None:
            raise ValueError("ConfigScreen needs model settings; connect a first model instead.")
        self._enabled = current.llm_enabled
        self._config = current.llm.model_copy(deep=True)
        self._initial_enabled = self._enabled
        self._initial_config = self._config.model_copy(deep=True)
        self._cursor = 0
        self._fields = (
            "enabled",
            "main-model",
            "main-effort",
            "subagent-model",
            "subagent-effort",
            "requests-per-minute",
        )

    @property
    def dirty(self) -> bool:
        return (
            self._enabled != self._initial_enabled or self._config != self._initial_config or self._credentials_changed
        )

    def compose(self) -> ComposeResult:
        config_path = APP_CONFIG_PATH.replace(str(Path.home()), "~", 1)
        with Vertical(id="config-body"):
            yield Static(
                Text.assemble(("Configuration", "bold"), (f" · saved to {config_path}", "dim")), id="config-title"
            )
            yield Static("")
            yield Static(id="field-enabled", classes="config-field")
            yield Static(id="field-main-model", classes="config-field")
            yield Static(id="field-main-effort", classes="config-field")
            yield Static(id="field-subagent-model", classes="config-field")
            yield Static(id="field-subagent-effort", classes="config-field")
            yield Static(id="field-requests-per-minute", classes="config-field")
        yield Static(id="config-hint")

    def on_mount(self) -> None:
        self._refresh()

    def on_resize(self) -> None:
        self._refresh()

    def action_move(self, delta: int) -> None:
        if not self._enabled:
            return
        self._cursor = max(0, min(len(self._fields) - 1, self._cursor + delta))
        self._refresh()

    def action_change(self, delta: int) -> None:
        field = self._fields[self._cursor]
        if field == "enabled":
            self._enabled = not self._enabled
        elif self._enabled and field == "requests-per-minute":
            index = LLM_REQUEST_RATE_OPTIONS.index(self._config.requests_per_minute)
            self._config.requests_per_minute = LLM_REQUEST_RATE_OPTIONS[(index + delta) % len(LLM_REQUEST_RATE_OPTIONS)]
        elif self._enabled and field.endswith("-effort"):
            role_name = field.split("-", 1)[0]
            role = cast(LLMRoleConfig, getattr(self._config, role_name))
            index = _EFFORT_LEVELS.index(role.effort) if role.effort in _EFFORT_LEVELS else 2
            role.effort = _EFFORT_LEVELS[(index + delta) % len(_EFFORT_LEVELS)]
        self._refresh()

    def action_edit(self) -> None:
        field = self._fields[self._cursor]
        if field == "enabled":
            self._enabled = not self._enabled
            self._refresh()
            return
        if not self._enabled:
            return
        if field == "requests-per-minute":
            self.action_change(1)
            return
        role_name, setting = field.split("-", 1)
        role = cast(LLMRoleConfig, getattr(self._config, role_name))
        if setting == "model":
            main_model = self._config.main.model
            picker = ModelPickerScreen(
                role_name,
                role.model,
                provider=main_model.partition(":")[0],
                auto=auto_subagent_model(main_model) if role_name == "subagent" else None,
                catalog_loader=self._catalog_loader,
                vllm_discovery=self._vllm_discovery,
                credential_store=self._credential_store,
                connection_preferences=self._connection_preferences,
                endpoint_connections=self._endpoint_connections,
                chatgpt_oauth=self._chatgpt_oauth,
            )
            self.app.push_screen(picker, lambda value: self._set_model(role_name, value, picker=picker))
        else:
            self.action_change(1)

    def _set_model(self, role_name: str, model: str | None, *, picker: ModelPickerScreen) -> None:
        previous_route = self._main_route()
        self._credentials_changed = self._credentials_changed or picker.credentials_changed
        self._connection_preferences = dict(picker.connection_preferences)
        self._endpoint_connections = dict(picker.endpoint_connections)
        if model is not None:
            getattr(self._config, role_name).model = model
        if self._main_route() != previous_route:
            self._config.subagent.model = SUBAGENT_AUTO
            main = self._config.main
            provider = provider_spec(main.model.partition(":")[0])
            connection = self._provider_connection(provider.id)
            if not model_matches_connection(main.model, connection) and (
                recommendations := provider_recommendations(provider, connection)
            ):
                main.model = recommendations[0]
        self._refresh()

    def _main_route(self) -> tuple[str, ProviderConnectionSpec | None, ChatGPTPreference | None]:
        """Identify what serves the main model; a chosen subagent model only holds within one route."""
        provider = self._config.main.model.partition(":")[0]
        preference = self._connection_preferences.get(provider)
        chatgpt = preference if isinstance(preference, ChatGPTPreference) else None
        return provider, self._provider_connection(provider), chatgpt

    def _provider_connection(self, provider: str) -> ProviderConnectionSpec | None:
        return resolve_provider_connection(provider_spec(provider), self._endpoint_connections)

    def _connection_label(self, provider: str) -> str:
        return connection_label(
            provider_spec(provider), self._provider_connection(provider), self._connection_preferences.get(provider)
        )

    def action_close(self) -> None:
        if not self.dirty:
            self.dismiss(None)
        else:
            self.dismiss(
                AppConfig(
                    llm=self._config.model_copy(deep=True),
                    llm_enabled=self._enabled,
                    connection_preferences=self._connection_preferences,
                    endpoint_connections=self._endpoint_connections,
                )
            )

    def _refresh(self) -> None:
        values = {
            "enabled": "on" if self._enabled else "off",
            "main-model": self._config.main.model,
            "main-effort": str(self._config.main.effort),
            "subagent-model": self._config.subagent_model,
            "subagent-effort": str(self._config.subagent.effort),
            "requests-per-minute": f"{self._config.requests_per_minute:,} RPM",
        }
        labels = {
            "enabled": "LLM",
            "main-model": "Model",
            "main-effort": "Effort",
            "subagent-model": "Subagent model",
            "subagent-effort": "Subagent effort",
            "requests-per-minute": "Max model requests/min",
        }
        for index, field in enumerate(self._fields):
            widget = self.query_one(f"#field-{field}", Static)
            cursor = index == self._cursor
            enabled = self._enabled or field == "enabled"
            prefix = "❯ " if cursor else "  "
            text = Text(
                prefix,
                style=ACCENT_BOLD if cursor else "",
                overflow="ellipsis",
                no_wrap=True,
            )
            text.append(f"{labels[field]:<26}", style="bold" if cursor else ("" if enabled else "dim"))
            if field == "enabled" or field.endswith("-effort") or field == "requests-per-minute":
                text.append("‹ ", style="dim")
            value_style = "bold" if cursor else ("" if enabled else "dim")
            if field.endswith("-model"):
                provider, _, model_name = values[field].partition(":")
                model_name = model_name or values[field]
                auto = field == "subagent-model" and self._config.subagent.model == SUBAGENT_AUTO
                context = f"{' (auto)' if auto else ''} · {self._connection_label(provider)}"
                model_width = widget.content_size.width - 28 - cell_len(context)
                text.append(_fit_model_id(model_name, model_width) if model_width > 0 else model_name, style=value_style)
                text.append(context, style=_CONNECTION_LABEL_STYLE)
            else:
                text.append(values[field], style=value_style)
            if field == "enabled" or field.endswith("-effort") or field == "requests-per-minute":
                text.append(" ›", style="dim")
            widget.update(text)

        field = self._fields[self._cursor]
        hint = Text()
        hint.append("Esc", style=KEY_HINT)
        hint.append(" Back    ", style="dim")
        if field == "enabled" or field.endswith("-effort") or field == "requests-per-minute":
            hint.append("←→", style=KEY_HINT)
            hint.append(" Change", style="dim")
        elif self._enabled:
            hint.append("Enter", style=KEY_HINT)
            hint.append(" Change", style="dim")
        self.query_one("#config-hint", Static).update(hint)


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

    Connections start with the provider's recommended model. When the
    connection's own model list decides what is offered, as for vLLM and
    ChatGPT, a single served model is used directly; otherwise the model picker
    opens. The subagent model is automatic.

    Returns:
        The connected configuration, the model switched off when the user
        chooses to explore data without one, or None when the user skips.
    """
    credential_store = credential_store or APIKeyStore()
    vllm_discovery = vllm_discovery or VLLMModelDiscovery()
    chatgpt_oauth = chatgpt_oauth or ChatGPTOAuth()
    preferences = dict(current.connection_preferences)
    endpoints = dict(current.endpoint_connections)
    while True:
        provider = await app.push_screen_wait(ProviderPickerScreen("", offer_no_model=True))
        if provider is None:
            return None
        if provider == NO_MODEL:
            return AppConfig(llm_enabled=False, connection_preferences=preferences, endpoint_connections=endpoints)
        connected = await connect_provider(
            app,
            provider,
            preferences,
            endpoints,
            credential_store=credential_store,
            vllm_discovery=vllm_discovery,
            chatgpt_oauth=chatgpt_oauth,
        )
        if connected is None:
            continue
        preferences, endpoints = connected.connection_preferences, connected.endpoint_connections
        config = _starting_config(provider, connected)
        if config is None:
            picker = ModelPickerScreen(
                "main",
                "",
                provider=provider.id,
                catalog_loader=catalog_loader,
                vllm_discovery=vllm_discovery,
                credential_store=credential_store,
                connection_preferences=preferences,
                endpoint_connections=endpoints,
                chatgpt_oauth=chatgpt_oauth,
            )
            model = await app.push_screen_wait(picker)
            preferences, endpoints = picker.connection_preferences, picker.endpoint_connections
            if model is None:
                continue
            config = LLMConfig(main=LLMRoleConfig(model=model))
        return AppConfig(llm=config, connection_preferences=preferences, endpoint_connections=endpoints)


def _starting_config(provider: ProviderSpec, connected: ProviderConnection) -> LLMConfig | None:
    if connected.models is not None and len(connected.models) == 1:
        return LLMConfig(main=LLMRoleConfig(model=connected.models[0]))
    if connection_lists_models(provider.id, connected.connection_preferences):
        return None
    return default_llm_config(provider, resolve_provider_connection(provider, connected.endpoint_connections))
