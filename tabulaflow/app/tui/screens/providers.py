"""Provider selection and connection screens for model configuration."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import Screen
from textual.widgets import Input, Static

from tabulaflow.app.chatgpt_oauth import ChatGPTError, ChatGPTLoginSession, ChatGPTOAuth
from tabulaflow.app import claude_code
from tabulaflow.app.claude_code import ClaudeCodeError, ClaudeLogin
from tabulaflow.app.config import (
    APIKeyPreference,
    ChatGPTPreference,
    ClaudeCodePreference,
    ConnectionPreference,
    EndpointConnection,
    normalize_endpoint_url,
)
from tabulaflow.app.credentials import (
    APIKeyStore,
    ChatGPTAccount,
    ChatGPTAccountStore,
    InvalidCredentialStoreError,
    mask_api_key,
)
from tabulaflow.app.model_catalog import (
    DEFAULT_VLLM_BASE_URL,
    VLLMDiscoveryResult,
    VLLMModelDiscovery,
    discover_vllm_models,
)
from tabulaflow.app.providers import (
    CHATGPT_ACCOUNT_LABEL,
    PROVIDER_SPECS,
    ProviderConnectionSpec,
    ProviderSpec,
    api_key_detected,
    resolve_provider_connection,
)
from tabulaflow.app.tui.theme import ACCENT_BOLD, KEY_HINT, filter_line


def _selection_window(cursor: int, row_count: int, height: int) -> tuple[int, int, bool, bool]:
    available = max(1, height)
    for capacity in range(min(row_count, available), 0, -1):
        start = max(0, min(cursor - capacity // 2, row_count - capacity))
        end = start + capacity
        show_above = start > 0
        show_below = end < row_count
        if capacity + show_above + show_below <= available:
            return start, end, show_above, show_below
    start = cursor
    end = start + 1
    return start, end, start > 0 and available > 1, end < row_count and available > 2


NO_MODEL: Literal["no-model"] = "no-model"


class ProviderPickerScreen(Screen[ProviderSpec | Literal["no-model"] | None]):
    """Full-screen type-to-filter provider picker.

    Rows note a detected API key, else other ways to connect, which the filter
    also matches. A row above the providers dismisses with ``NO_MODEL`` to use
    the app without a model. The cursor starts on the current choice, a provider
    or ``NO_MODEL``, else on the first provider whose API key the environment sets.
    """

    can_focus = True

    DEFAULT_CSS = """
    ProviderPickerScreen { background: $background; }
    ProviderPickerScreen #provider-picker { height: 1fr; padding: 1 3; }
    ProviderPickerScreen #provider-picker-title { height: auto; }
    ProviderPickerScreen #provider-picker-filter { height: 1; margin-bottom: 1; }
    ProviderPickerScreen #no-model { height: 1; }
    ProviderPickerScreen #provider-options { height: 1fr; padding: 0 0 1 0; }
    ProviderPickerScreen #provider-picker-hint { dock: bottom; padding: 0 1; color: #f5f5f5; background: #2a2a2a; }
    """

    BINDINGS = [
        Binding("escape,ctrl+c", "cancel", "Back", show=False, priority=True),
        Binding("up", "move(-1)", "Previous", show=False, priority=True),
        Binding("down", "move(1)", "Next", show=False, priority=True),
        Binding("enter", "select", "Select", show=False, priority=True),
        Binding("backspace", "erase_filter", "Edit filter", show=False, priority=True),
    ]

    def __init__(self, current: str, *, first_launch: bool = False) -> None:
        super().__init__()
        self._current = current
        self._first_launch = first_launch
        featured = [provider for provider in PROVIDER_SPECS if provider.featured]
        others = sorted((p for p in PROVIDER_SPECS if not p.featured), key=lambda p: p.name.casefold())
        self._providers = (*featured, *others)
        self._detected = frozenset(provider.id for provider in self._providers if api_key_detected(provider))
        self._visible = self._providers
        detected = next((index for index, provider in enumerate(self._providers) if provider.id in self._detected), 0)
        self._cursor = next(
            (index for index, provider in enumerate(self._providers) if provider.id == current),
            -1 if current == NO_MODEL else detected,
        )
        self._filter = ""

    def compose(self) -> ComposeResult:
        with Vertical(id="provider-picker"):
            title = "Connect a model" if self._first_launch else "Choose model provider"
            yield Static(Text(title, style="bold"), id="provider-picker-title")
            yield Static(id="provider-picker-filter")
            yield Static(id="no-model")
            yield Static(id="provider-options")
        yield Static(id="provider-picker-hint")

    def on_mount(self) -> None:
        self.focus()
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

    @property
    def _shows_no_model(self) -> bool:
        return not self._filter

    def action_move(self, delta: int) -> None:
        first = -1 if self._shows_no_model else 0
        self._cursor = max(first, min(len(self._visible) - 1, self._cursor + delta))
        self._refresh()

    def action_select(self) -> None:
        if self._cursor < 0:
            self.dismiss(NO_MODEL)
        elif self._visible:
            self.dismiss(self._visible[self._cursor])

    def action_erase_filter(self) -> None:
        if self._filter:
            self._filter = self._filter[:-1]
            self._apply_filter()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _apply_filter(self) -> None:
        query = self._filter.casefold()
        self._visible = tuple(
            provider
            for provider in self._providers
            if query in f"{provider.name} {provider.id} {provider.connect_hint}".casefold()
        )
        self._cursor = 0
        self._refresh()

    def _refresh(self) -> None:
        self.query_one("#provider-picker-filter", Static).update(filter_line(self._filter))

        no_model = Text(overflow="ellipsis", no_wrap=True)
        if self._shows_no_model:
            selected = self._cursor < 0
            active = self._current == NO_MODEL
            no_model.append("❯ " if selected else "  ", style=ACCENT_BOLD if selected else "")
            no_model.append("● " if active else "  ", style=ACCENT_BOLD if active else "")
            no_model.append("No model", style=ACCENT_BOLD if active else "bold" if selected else "")
            no_model.append("  explore data only", style="dim")
        self.query_one("#no-model", Static).update(no_model)

        options_widget = self.query_one("#provider-options", Static)
        options = Text(overflow="ellipsis", no_wrap=True)
        if self._visible:
            start, end, show_above, show_below = _selection_window(
                self._cursor,
                len(self._visible),
                options_widget.content_size.height,
            )
            if show_above:
                options.append(f"  ↑ {start} more\n", style="dim")
            for index in range(start, end):
                provider = self._visible[index]
                selected = index == self._cursor
                active = provider.id == self._current
                options.append("❯ " if selected else "  ", style=ACCENT_BOLD if selected else "")
                options.append("● " if active else "  ", style=ACCENT_BOLD if active else "")
                options.append(provider.name, style=ACCENT_BOLD if active else "bold" if selected else "")
                if hint := "key detected" if provider.id in self._detected else provider.connect_hint:
                    options.append(f"  {hint}", style="dim")
                options.append("\n")
            if show_below:
                options.append(f"  ↓ {len(self._visible) - end} more", style="dim")
        else:
            options.append("  No matching providers", style="dim")
        options_widget.update(options)
        back = " Skip    " if self._first_launch else " Back    "
        self.query_one("#provider-picker-hint", Static).update(
            Text.assemble(("Esc", KEY_HINT), (back, "dim"), ("Enter", KEY_HINT), (" Select", "dim"))
        )


@dataclass(frozen=True)
class APIKeySelection:
    """A credential source selected for the current provider."""

    variable: str
    source: Literal["environment", "saved"]
    connection: ProviderConnectionSpec | None = None


@dataclass(frozen=True)
class ChatGPTSelection:
    """A saved ChatGPT account selected for OpenAI models."""

    account: ChatGPTAccount


ConnectionSelection = APIKeySelection | ChatGPTSelection | ClaudeCodePreference


@dataclass(frozen=True)
class _ConnectionOption:
    label: str
    source: Literal["environment", "saved", "chatgpt"]
    variable: str = ""
    account: ChatGPTAccount | None = None


class APIKeyScreen(Screen[ConnectionSelection | None]):
    """Select an API key or subscription for one provider."""

    can_focus = True

    DEFAULT_CSS = """
    APIKeyScreen { background: $background; }
    APIKeyScreen #api-key-body { height: auto; padding: 1 3; }
    APIKeyScreen #api-key-header { height: auto; margin-bottom: 1; }
    APIKeyScreen #api-key-title, APIKeyScreen #api-key-help { height: auto; }
    APIKeyScreen #api-key-options { height: auto; }
    APIKeyScreen #subscription-login-label { height: 1; }
    APIKeyScreen #api-key-paste { height: auto; }
    APIKeyScreen #api-key-paste-label { width: auto; height: 1; }
    APIKeyScreen #api-key-paste > #api-key-help { margin-left: 4; }
    APIKeyScreen #api-key-input { height: 3; width: 1fr; max-width: 64; margin: 0 0 0 4; border: round #6a737d; padding: 0 1; background: transparent; }
    APIKeyScreen #api-key-input:focus { border: round $foreground; background: transparent; }
    APIKeyScreen #api-key-status { height: auto; color: $text-muted; }
    APIKeyScreen #api-key-hint { dock: bottom; padding: 0 1; color: #f5f5f5; background: #2a2a2a; }
    """

    BINDINGS = [
        Binding("escape,ctrl+c", "cancel", "Back", show=False, priority=True),
        Binding("up", "move(-1)", "Previous", show=False, priority=True),
        Binding("down", "move(1)", "Next", show=False, priority=True),
        Binding("enter", "select", "Select", show=False, priority=True),
    ]

    def __init__(
        self,
        provider: ProviderSpec,
        *,
        credential_store: APIKeyStore | None = None,
        preferred_connection: ConnectionPreference | None = None,
        connection: ProviderConnectionSpec | None = None,
        chatgpt_oauth: ChatGPTOAuth | None = None,
    ) -> None:
        super().__init__()
        self._provider = provider
        self._connection = connection
        self._store = credential_store or APIKeyStore()
        self._chatgpt_store = ChatGPTAccountStore(self._store.path)
        self._oauth = chatgpt_oauth or ChatGPTOAuth()
        self._preferred_connection = preferred_connection
        self._claude: claude_code.ClaudeAccount | Literal["checking", "failed"] | None = "checking"
        self._select_after_check = False
        self._error = ""
        self._options: list[_ConnectionOption] = []
        for name in provider.api_key_vars:
            if key := os.getenv(name, "").strip():
                label = f"Use environment {name} ({mask_api_key(key) or '••••'})"
                self._options.append(_ConnectionOption(label=label, variable=name, source="environment"))
        try:
            saved = self._store.load()
        except InvalidCredentialStoreError as error:
            saved = {}
            self._error = str(error)
        for name in provider.api_key_vars:
            saved_key = saved.get(name)
            if saved_key:
                label = f"Use saved {name} ({mask_api_key(saved_key) or '••••'})"
                self._options.append(_ConnectionOption(label=label, variable=name, source="saved"))
        if provider.id == "openai":
            try:
                accounts = self._chatgpt_store.list()
            except InvalidCredentialStoreError as error:
                accounts = ()
                self._error = str(error)
            for account in accounts:
                self._options.append(
                    _ConnectionOption(
                        label=f"{CHATGPT_ACCOUNT_LABEL} · {account.display_label}",
                        source="chatgpt",
                        account=account,
                    )
                )
        active_index = self._active_option_index()
        self._cursor = active_index if active_index is not None else self._login_index or 0

    @property
    def _login_index(self) -> int | None:
        return len(self._options) if self._provider.id in ("openai", "anthropic") else None

    @property
    def _paste_index(self) -> int:
        return len(self._options) + (self._login_index is not None)

    def _active_option_index(self) -> int | None:
        preference = self._preferred_connection
        if isinstance(preference, ClaudeCodePreference):
            return self._login_index
        if isinstance(preference, ChatGPTPreference):
            return next(
                (
                    index
                    for index, option in enumerate(self._options)
                    if option.account is not None and option.account.id == preference.credential_id
                ),
                None,
            )
        if isinstance(preference, APIKeyPreference) and preference.source == "saved":
            for index, option in enumerate(self._options):
                if option.source == "saved" and option.variable == preference.variable:
                    return index
        for source in ("environment", "saved"):
            for index, option in enumerate(self._options):
                if option.source == source:
                    return index
        return None

    def compose(self) -> ComposeResult:
        title = Text(f"Connect {self._provider.name}", style="bold")
        connection_help = ""
        if self._connection is not None:
            title.append(f" · {self._connection.label}", style="dim not bold")
            connection_help = self._connection.credential_help
        with Vertical(id="api-key-body"):
            with Vertical(id="api-key-header"):
                yield Static(title, id="api-key-title")
                if connection_help:
                    yield Static(Text(connection_help, style="dim"), id="api-key-help")
            yield Static(id="api-key-options")
            yield Static(id="subscription-login-label")
            with Vertical(id="api-key-paste"):
                yield Static(id="api-key-paste-label")
                if not connection_help and self._provider.credential_help:
                    yield Static(Text(self._provider.credential_help, style="dim"), id="api-key-help")
                yield Input(placeholder="API key", password=True, id="api-key-input")
            yield Static(id="api-key-status")
        yield Static(id="api-key-hint")

    def on_mount(self) -> None:
        self._sync_focus()
        if self._provider.id == "anthropic":
            self.run_worker(self._check_claude())

    async def _check_claude(self) -> None:
        try:
            self._claude = await claude_code.account()
        except ClaudeCodeError as error:
            self._claude = "failed"
            if self._select_after_check:
                self._error = str(error)
            self._select_after_check = False
        self._refresh()
        if self._select_after_check:
            self._select_after_check = False
            self.action_select()

    def action_move(self, delta: int) -> None:
        cursor = max(0, min(self._paste_index, self._cursor + delta))
        if cursor != self._cursor:
            self._select_after_check = False
            self._cursor = cursor
            self._error = ""
            self._sync_focus()

    def action_select(self) -> None:
        if self._cursor == self._login_index:
            if self._provider.id == "anthropic":
                if isinstance(self._claude, claude_code.ClaudeAccount):
                    self.dismiss(ClaudeCodePreference(source="claude-code"))
                elif self._claude is None:
                    self.app.push_screen(ClaudeLoginScreen(), self._claude_login_completed)
                else:
                    self._select_after_check = True
                    if self._claude == "failed":
                        self._claude = "checking"
                        self._error = ""
                        self._refresh()
                        self.run_worker(self._check_claude())
                return
            self.app.push_screen(
                ChatGPTLoginScreen(store=self._chatgpt_store, oauth=self._oauth), self._chatgpt_login_completed
            )
            return
        if self._cursor == self._paste_index:
            self._save_key(self.query_one("#api-key-input", Input).value)
            return
        option = self._options[self._cursor]
        if option.account is not None:
            self.dismiss(ChatGPTSelection(option.account))
            return
        assert option.source != "chatgpt"
        self.dismiss(APIKeySelection(option.variable, option.source, self._connection))

    def _claude_login_completed(self, preference: ClaudeCodePreference | None) -> None:
        if preference is not None:
            self.dismiss(preference)

    def _chatgpt_login_completed(self, account: ChatGPTAccount | None) -> None:
        if account is not None:
            self.dismiss(ChatGPTSelection(account))

    def _sync_focus(self) -> None:
        self._refresh()
        if self._cursor == self._paste_index:
            self.query_one("#api-key-input", Input).focus()
        else:
            self.focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _save_key(self, value: str) -> None:
        key = value.strip()
        if not key:
            self._error = "API key cannot be empty."
            self._refresh()
            return
        name = self._provider.api_key_vars[0]
        try:
            self._store.save(name, key)
        except (InvalidCredentialStoreError, OSError):
            self._error = "Could not save the API key. Check the credential file and try again."
            self._refresh()
            return
        self.dismiss(APIKeySelection(name, "saved", self._connection))

    def _refresh(self) -> None:
        options = Text()
        active_index = self._active_option_index()
        for index, option in enumerate(self._options):
            selected = index == self._cursor
            active = index == active_index
            options.append("❯ " if selected else "  ", style=ACCENT_BOLD if selected else "")
            options.append("● " if active else "  ", style=ACCENT_BOLD if active else "")
            options.append(option.label, style=ACCENT_BOLD if active else "bold" if selected else "")
            if index + 1 < len(self._options):
                options.append("\n\n")
        options_widget = self.query_one("#api-key-options", Static)
        options_widget.update(options)
        options_widget.display = bool(self._options)

        login_widget = self.query_one("#subscription-login-label", Static)
        login_widget.display = self._login_index is not None
        login_selected = self._cursor == self._login_index
        login_label = Text()
        login_label.append("❯   " if login_selected else "    ", style=ACCENT_BOLD if login_selected else "")
        if self._provider.id == "anthropic":
            title = "Sign in with Claude" if self._claude is None else "Claude subscription"
            if isinstance(self._claude, claude_code.ClaudeAccount):
                detail = self._claude.label
            elif self._claude == "checking":
                detail = "checking…"
            elif self._claude == "failed":
                detail = "couldn't verify sign-in"
            else:
                detail = "via Claude Code"
            login_label.append(title, style="bold" if login_selected else "")
            login_label.append(f" · {detail}", style="dim")
        elif any(option.account is not None for option in self._options):
            login_label.append("Sign in with another ChatGPT account", style="bold" if login_selected else "")
        else:
            login_label.append("Sign in with ChatGPT", style="bold" if login_selected else "")
            login_label.append(" · free or paid plan", style="dim")
        login_widget.update(login_label)
        login_widget.styles.margin = (1 if self._options else 0, 0, 0, 0)

        self.query_one("#api-key-paste").styles.margin = (
            1 if self._login_index is not None or self._options else 0,
            0,
            0,
            0,
        )
        paste_selected = self._cursor == self._paste_index
        paste_label = Text()
        paste_label.append("❯   " if paste_selected else "    ", style=ACCENT_BOLD if paste_selected else "")
        paste_label.append("Paste API key", style="bold" if paste_selected else "")
        self.query_one("#api-key-paste-label", Static).update(paste_label)
        self.query_one("#api-key-status", Static).update(Text(self._error, style="dim"))
        action = "Save" if paste_selected else "Select"
        self.query_one("#api-key-hint", Static).update(
            Text.assemble(("Esc", KEY_HINT), (" Back    ", "dim"), ("Enter", KEY_HINT), (f" {action}", "dim"))
        )


class ProviderConnectionScreen(Screen[ConnectionSelection | None]):
    """Choose a named connection before opening its credential screen."""

    can_focus = True

    DEFAULT_CSS = """
    ProviderConnectionScreen { background: $background; }
    ProviderConnectionScreen #connection-picker { height: auto; padding: 1 3; }
    ProviderConnectionScreen #connection-picker-title { height: auto; margin-bottom: 1; }
    ProviderConnectionScreen #connection-picker-options { height: auto; }
    ProviderConnectionScreen #connection-picker-hint { dock: bottom; padding: 0 1; color: #f5f5f5; background: #2a2a2a; }
    """

    BINDINGS = [
        Binding("escape,ctrl+c", "cancel", "Back", show=False, priority=True),
        Binding("up", "move(-1)", "Previous", show=False, priority=True),
        Binding("down", "move(1)", "Next", show=False, priority=True),
        Binding("enter", "select", "Continue", show=False, priority=True),
    ]

    def __init__(
        self,
        provider: ProviderSpec,
        current: ProviderConnectionSpec | None,
        credentials: Callable[[ProviderConnectionSpec], APIKeyScreen],
    ) -> None:
        super().__init__()
        self._provider = provider
        self._current = current
        self._credentials = credentials
        initial_url = current.base_url if current else provider.default_connection
        self._cursor = next(
            (index for index, connection in enumerate(provider.connections) if connection.base_url == initial_url),
            0,
        )

    def compose(self) -> ComposeResult:
        with Vertical(id="connection-picker"):
            yield Static(
                Text.assemble(("Choose connection", "bold"), (f" · {self._provider.name}", "dim")),
                id="connection-picker-title",
            )
            yield Static(id="connection-picker-options")
        yield Static(
            Text.assemble(("Esc", KEY_HINT), (" Back    ", "dim"), ("Enter", KEY_HINT), (" Continue", "dim")),
            id="connection-picker-hint",
        )

    def on_mount(self) -> None:
        self.focus()
        self._refresh()

    def action_move(self, delta: int) -> None:
        self._cursor = max(0, min(len(self._provider.connections) - 1, self._cursor + delta))
        self._refresh()

    def action_select(self) -> None:
        self.app.push_screen(self._credentials(self._provider.connections[self._cursor]), self._complete)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _complete(self, selection: ConnectionSelection | None) -> None:
        if selection is not None:
            self.dismiss(selection)

    def _refresh(self) -> None:
        options = Text()
        for index, connection in enumerate(self._provider.connections):
            if index:
                options.append("\n")
            selected = index == self._cursor
            active = connection == self._current
            options.append("❯ " if selected else "  ", style=ACCENT_BOLD if selected else "")
            options.append("● " if active else "  ", style=ACCENT_BOLD if active else "")
            options.append(connection.label, style=ACCENT_BOLD if active else "bold" if selected else "")
        self.query_one("#connection-picker-options", Static).update(options)


_Result = TypeVar("_Result")


class _LoginScreen(Screen[_Result | None]):
    """Browser authorization with an optional manual response."""

    login_title: str
    manual_label: str
    placeholder: str
    secret = False
    can_focus = True

    DEFAULT_CSS = """
    _LoginScreen { background: $background; }
    _LoginScreen #oauth-body { height: auto; padding: 1 0; }
    _LoginScreen #oauth-title { height: auto; margin: 0 3 1 3; }
    _LoginScreen #oauth-status, #oauth-url, #oauth-copy-hint { height: auto; color: $text-muted; }
    _LoginScreen #oauth-status { margin: 0 3; }
    _LoginScreen #oauth-url { margin: 1 0 0 0; padding: 0; }
    _LoginScreen #oauth-copy-hint { margin: 1 3 0 3; }
    _LoginScreen #oauth-manual { height: auto; margin: 1 3 0 3; }
    _LoginScreen #oauth-manual-label { width: 1fr; height: auto; color: $text-muted; }
    _LoginScreen #oauth-manual-input { height: 3; width: 1fr; max-width: 80; margin: 0; border: round #6a737d; padding: 0 1; background: transparent; }
    _LoginScreen #oauth-manual-input:focus { border: round $foreground; background: transparent; }
    _LoginScreen #oauth-hint { dock: bottom; padding: 0 1; color: #f5f5f5; background: #2a2a2a; }
    """

    BINDINGS = [
        Binding("escape,ctrl+c", "cancel", "Cancel", show=False, priority=True),
        Binding("enter", "submit", "Submit", show=False, priority=True),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._authorization_url = ""
        self._error = ""
        self._waiting = True

    def compose(self) -> ComposeResult:
        with Vertical(id="oauth-body"):
            yield Static(Text(self.login_title, style="bold"), id="oauth-title")
            yield Static(id="oauth-status")
            yield Static(id="oauth-url")
            yield Static(id="oauth-copy-hint")
            with Vertical(id="oauth-manual"):
                yield Static(
                    self.manual_label,
                    id="oauth-manual-label",
                )
                yield Input(placeholder=self.placeholder, password=self.secret, id="oauth-manual-input")
        yield Static(id="oauth-hint")

    def on_mount(self) -> None:
        self.focus()
        self._start()

    def _start(self) -> None:
        self._waiting = True
        self._error = ""
        self.query_one("#oauth-manual-input", Input).value = ""
        self._authorization_url = ""
        self._refresh()
        self.run_worker(self._login(), exclusive=True)

    async def _login(self) -> None:
        raise NotImplementedError

    def action_cancel(self) -> None:
        self.workers.cancel_node(self)
        self.dismiss(None)

    def _fail(self, error: str) -> None:
        self._waiting = False
        self._error = error
        self._refresh()

    def _set_authorization_url(self, url: str) -> None:
        self._authorization_url = url
        self._refresh()

    def _refresh(self) -> None:
        status = self._error or (
            "Complete sign-in in your browser. Waiting for authorization…"
            if self._authorization_url
            else "Checking sign-in…"
        )
        self.query_one("#oauth-status", Static).update(Text(status, style="dim"))
        self.query_one("#oauth-url", Static).update(
            Text(f"   {self._authorization_url}" if self._authorization_url else "", style="dim")
        )
        copy_hint = self.query_one("#oauth-copy-hint", Static)
        copy_hint.update("To copy the URL with your terminal, hold Fn while selecting it.")
        copy_hint.display = bool(self._authorization_url)
        manual = self.query_one("#oauth-manual")
        manual.display = bool(self._authorization_url)
        self.query_one("#oauth-manual-input", Input).disabled = not self._waiting
        action = "Submit" if self._waiting else "Retry"
        self.query_one("#oauth-hint", Static).update(
            Text.assemble(("Esc", KEY_HINT), (" Cancel    ", "dim"), ("Enter", KEY_HINT), (f" {action}", "dim"))
        )


class ClaudeLoginScreen(_LoginScreen[ClaudeCodePreference]):
    login_title = "Sign in with Claude"
    manual_label = "If Claude shows an authorization code, paste it here."
    placeholder = "Authorization code"
    secret = True

    async def _login(self) -> None:
        self._login_process = ClaudeLogin()
        try:
            await self._login_process.login(self._set_authorization_url)
        except ClaudeCodeError as error:
            self._fail(str(error))
        else:
            self.dismiss(ClaudeCodePreference(source="claude-code"))

    def action_submit(self) -> None:
        if not self._waiting:
            self._start()
        elif self._authorization_url:
            field = self.query_one("#oauth-manual-input", Input)
            try:
                self._login_process.submit(field.value.strip())
            except ClaudeCodeError as error:
                self._error = str(error)
            else:
                field.value = ""
                self._error = ""
            self._refresh()


class ChatGPTLoginScreen(_LoginScreen[ChatGPTAccount]):
    login_title = "Sign in with ChatGPT"
    manual_label = (
        "After signing in, if the page fails to load, copy the full URL from the address bar and paste it here."
    )
    placeholder = "Full redirect URL"

    def __init__(self, *, store: ChatGPTAccountStore, oauth: ChatGPTOAuth) -> None:
        super().__init__()
        self._store = store
        self._oauth = oauth
        self._session: ChatGPTLoginSession | None = None

    async def _login(self) -> None:
        session: ChatGPTLoginSession | None = None
        try:
            session = await self._oauth.start(on_authorization_url=self._set_authorization_url)
            self._session = session
            account = self._store.save(await session.wait())
        except (ChatGPTError, InvalidCredentialStoreError) as error:
            self._fail(str(error))
        except OSError:
            self._fail("Could not save the ChatGPT account.")
        else:
            self.dismiss(account)
        finally:
            if session is not None:
                await session.close()
            self._session = None

    def action_submit(self) -> None:
        if not self._waiting:
            self._start()
            return
        session = self._session
        if session is None:
            return
        url = self.query_one("#oauth-manual-input", Input).value.strip()
        if not url:
            self._error = "Paste the full redirect URL from your browser."
            self._refresh()
            return
        try:
            session.submit(url)
        except ChatGPTError as error:
            self._error = str(error)
            self._refresh()
            self.query_one("#oauth-manual-input", Input).focus()

    def action_cancel(self) -> None:
        if self._session is not None:
            self.run_worker(self._session.close(), exclusive=True)
        self.dismiss(None)


@dataclass(frozen=True)
class VLLMConnectionSelection:
    """A validated vLLM endpoint selected for model use."""

    base_url: str
    api_key: str
    source: Literal["environment", "saved"]
    models: tuple[str, ...]


@dataclass(frozen=True)
class _EndpointOption:
    base_url: str
    api_key: str
    source: Literal["environment", "saved"]


class VLLMConnectionScreen(Screen[VLLMConnectionSelection | None]):
    """Connect to a vLLM endpoint and discover its models."""

    can_focus = True

    DEFAULT_CSS = """
    VLLMConnectionScreen { background: $background; }
    VLLMConnectionScreen #connection-body { height: auto; padding: 1 3; }
    VLLMConnectionScreen #connection-title { height: auto; margin-bottom: 1; }
    VLLMConnectionScreen #connection-options { height: auto; }
    VLLMConnectionScreen #custom-endpoint { height: auto; }
    VLLMConnectionScreen #connection-url-label, #connection-key-label { width: auto; height: 1; }
    VLLMConnectionScreen #connection-url-input, #connection-key-input {
        height: 3; width: 1fr; max-width: 80; margin: 0 0 0 4;
        border: round #6a737d; padding: 0 1; background: transparent;
    }
    VLLMConnectionScreen #connection-url-input:focus, #connection-key-input:focus {
        border: round $foreground; background: transparent;
    }
    VLLMConnectionScreen #connection-key { height: auto; margin-top: 1; }
    VLLMConnectionScreen #connection-status { height: auto; color: $text-muted; }
    VLLMConnectionScreen #connection-hint { dock: bottom; padding: 0 1; color: #f5f5f5; background: #2a2a2a; }
    """

    BINDINGS = [
        Binding("escape,ctrl+c", "cancel", "Back", show=False, priority=True),
        Binding("up", "move(-1)", "Previous", show=False, priority=True),
        Binding("down", "move(1)", "Next", show=False, priority=True),
        Binding("enter", "select", "Connect", show=False, priority=True),
    ]

    def __init__(
        self,
        *,
        connection: EndpointConnection | None = None,
        discovery: VLLMModelDiscovery | None = None,
        discovery_loader: Callable[[str, str], Awaitable[VLLMDiscoveryResult]] | None = None,
        credential_store: APIKeyStore | None = None,
    ) -> None:
        super().__init__()
        self._connection = connection
        self._discovery = discovery or VLLMModelDiscovery()
        self._discovery_loader = discovery_loader or discover_vllm_models
        self._store = credential_store or APIKeyStore()
        environment_url = os.getenv("VLLM_BASE_URL", "").strip()
        environment_key = os.getenv("VLLM_API_KEY", "").strip()
        self._options: list[_EndpointOption] = []
        if environment_url:
            self._options.append(_EndpointOption(environment_url, environment_key, "environment"))
        self._error = ""
        try:
            saved_key = self._store.get("VLLM_API_KEY") or ""
        except InvalidCredentialStoreError as error:
            saved_key = ""
            self._error = str(error)
        if connection is not None:
            self._options.append(_EndpointOption(connection.base_url, saved_key, "saved"))
        active_index = self._active_option_index()
        self._cursor = active_index if active_index is not None else len(self._options)
        self._key_selected = False
        self._connecting = False
        self._initial_url = connection.base_url if connection is not None else DEFAULT_VLLM_BASE_URL

    def _active_option_index(self) -> int | None:
        source = self._connection.source if self._connection is not None else "environment"
        return next((index for index, option in enumerate(self._options) if option.source == source), None)

    def compose(self) -> ComposeResult:
        with Vertical(id="connection-body"):
            yield Static(Text("Connect vLLM", style="bold"), id="connection-title")
            yield Static(id="connection-options")
            with Vertical(id="custom-endpoint"):
                yield Static(id="connection-url-label")
                yield Input(value=self._initial_url, id="connection-url-input")
                with Vertical(id="connection-key"):
                    yield Static(id="connection-key-label")
                    yield Input(placeholder="API key", password=True, id="connection-key-input")
            yield Static(id="connection-status")
        yield Static(id="connection-hint")

    def on_mount(self) -> None:
        self._sync_focus()

    def action_move(self, delta: int) -> None:
        if self._connecting:
            return
        custom_index = len(self._options)
        if self._key_selected:
            if delta < 0:
                self._key_selected = False
                self._sync_focus()
            return
        if self._cursor == custom_index and delta > 0:
            self._key_selected = True
            self._error = ""
            self._sync_focus()
            return
        cursor = max(0, min(custom_index, self._cursor + delta))
        if cursor != self._cursor:
            self._cursor = cursor
            self._error = ""
            self._sync_focus()

    def action_select(self) -> None:
        if self._connecting:
            return
        source: Literal["environment", "saved"]
        if self._cursor < len(self._options):
            option = self._options[self._cursor]
            base_url = option.base_url
            api_key = option.api_key
            source = option.source
        else:
            base_url = self.query_one("#connection-url-input", Input).value
            api_key = self.query_one("#connection-key-input", Input).value.strip()
            source = "saved"
        try:
            base_url = normalize_endpoint_url(base_url)
        except ValueError as error:
            self._error = str(error)
            self._refresh()
            return
        self.run_worker(self._connect(base_url, api_key, source), exclusive=True)

    async def _connect(self, base_url: str, api_key: str, source: Literal["environment", "saved"]) -> None:
        self._connecting = True
        self._error = "Discovering models…"
        self._refresh()
        result = await self._discovery_loader(base_url, api_key)
        self._connecting = False
        if result.error is not None:
            self._error = result.error
            if result.authentication_required:
                self.query_one("#connection-url-input", Input).value = base_url
                self._cursor = len(self._options)
                self._key_selected = True
                self._error = "Authentication required. Enter an API key and retry."
            self._sync_focus()
            return
        try:
            if source == "saved" and api_key:
                self._store.save("VLLM_API_KEY", api_key)
            elif source == "saved":
                self._store.delete("VLLM_API_KEY")
        except (InvalidCredentialStoreError, OSError):
            self._error = "Could not save the API key. Check the credential file and try again."
            self._sync_focus()
            return
        self._discovery.configure(base_url, api_key, result)
        self.dismiss(VLLMConnectionSelection(base_url, api_key, source, result.models))

    def _sync_focus(self) -> None:
        self._refresh()
        if self._cursor != len(self._options):
            self.focus()
        elif self._key_selected:
            self.query_one("#connection-key-input", Input).focus()
        else:
            self.query_one("#connection-url-input", Input).focus()

    def action_cancel(self) -> None:
        if not self._connecting:
            self.dismiss(None)

    def _refresh(self) -> None:
        options = Text(overflow="ellipsis", no_wrap=True)
        active_index = self._active_option_index()
        cursor_style = "bold" if active_index is not None else ACCENT_BOLD
        for index, option in enumerate(self._options):
            selected = index == self._cursor
            active = index == active_index
            label = f"Use {option.source} endpoint ({option.base_url})"
            options.append("❯ " if selected else "  ", style=ACCENT_BOLD if selected else "")
            options.append("● " if active else "  ", style=ACCENT_BOLD if active else "")
            options.append(label, style=ACCENT_BOLD if active else cursor_style if selected else "")
            if index + 1 < len(self._options):
                options.append("\n\n")
        options_widget = self.query_one("#connection-options", Static)
        options_widget.update(options)
        options_widget.display = bool(self._options)
        self.query_one("#custom-endpoint").styles.margin = (1 if self._options else 0, 0, 0, 0)

        url_selected = self._cursor == len(self._options)
        url_label = Text()
        url_label.append("❯   " if url_selected else "    ", style=ACCENT_BOLD if url_selected else "")
        url_label.append("Server URL", style=cursor_style if url_selected else "")
        self.query_one("#connection-url-label", Static).update(url_label)
        self.query_one("#connection-url-input", Input).disabled = self._connecting

        key_label = Text()
        key_label.append("    ")
        key_label.append(
            "API key (optional)",
            style=cursor_style if self._key_selected else "dim",
        )
        self.query_one("#connection-key-label", Static).update(key_label)
        key_input = self.query_one("#connection-key-input", Input)
        key_input.disabled = self._connecting
        self.query_one("#connection-status", Static).update(Text(self._error, style="dim"))
        self.query_one("#connection-hint", Static).update(
            Text.assemble(("Esc", KEY_HINT), (" Back    ", "dim"), ("Enter", KEY_HINT), (" Connect", "dim"))
        )


@dataclass(frozen=True)
class ProviderConnection:
    """Connection settings after connecting one provider."""

    connection_preferences: dict[str, ConnectionPreference]
    endpoint_connections: dict[str, EndpointConnection]
    models: tuple[str, ...] | None = None
    """Models served by a connected vLLM endpoint."""


async def connect_provider(
    app: App[Any],
    provider: ProviderSpec,
    connection_preferences: Mapping[str, ConnectionPreference],
    endpoint_connections: Mapping[str, EndpointConnection],
    *,
    credential_store: APIKeyStore,
    vllm_discovery: VLLMModelDiscovery,
    chatgpt_oauth: ChatGPTOAuth,
) -> ProviderConnection | None:
    """Show the screens that connect one provider; must run in a worker.

    Returns:
        The updated connection settings, or None when the user backs out.
    """
    preferences = dict(connection_preferences)
    endpoints = dict(endpoint_connections)
    if provider.id == "vllm":
        endpoint = await app.push_screen_wait(
            VLLMConnectionScreen(
                connection=endpoints.get("vllm"),
                discovery=vllm_discovery,
                credential_store=credential_store,
            )
        )
        if endpoint is None:
            return None
        if endpoint.source == "saved":
            endpoints["vllm"] = EndpointConnection(base_url=endpoint.base_url, source="saved")
            if endpoint.api_key:
                preferences["vllm"] = APIKeyPreference(source="saved", variable="VLLM_API_KEY")
            else:
                preferences.pop("vllm", None)
        else:
            preferences["vllm"] = APIKeyPreference(source="environment", variable="VLLM_API_KEY")
            if (existing := endpoints.get("vllm")) is not None:
                endpoints["vllm"] = EndpointConnection(base_url=existing.base_url, source="environment")
        return ProviderConnection(preferences, endpoints, endpoint.models)
    if not provider.api_key_vars:
        return ProviderConnection(preferences, endpoints)

    def credentials(connection: ProviderConnectionSpec | None) -> APIKeyScreen:
        return APIKeyScreen(
            provider,
            credential_store=credential_store,
            preferred_connection=preferences.get(provider.id),
            connection=connection,
            chatgpt_oauth=chatgpt_oauth,
        )

    selected = await app.push_screen_wait(
        ProviderConnectionScreen(
            provider,
            resolve_provider_connection(provider, endpoints, use_default=False),
            credentials,
        )
        if provider.connections
        else credentials(None)
    )
    if selected is None:
        return None
    if isinstance(selected, ClaudeCodePreference):
        preferences["anthropic"] = selected
    elif isinstance(selected, ChatGPTSelection):
        preferences["openai"] = ChatGPTPreference(source="chatgpt", credential_id=selected.account.id)
    else:
        if selected.connection is not None:
            endpoints[provider.id] = EndpointConnection(base_url=selected.connection.base_url, source="saved")
        if selected.source == "saved":
            preferences[provider.id] = APIKeyPreference(source="saved", variable=selected.variable)
        else:
            preferences.pop(provider.id, None)
    return ProviderConnection(preferences, endpoints)
