from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from textual.app import App
from textual.widgets import Input, Static

from tabulaflow.agents.runtime import _reset_agent_runtime_for_tests
from tabulaflow.app.chatgpt_oauth import ChatGPTError, ChatGPTLoginSession, ChatGPTOAuth
from tabulaflow.app.config import AppConfig, ChatGPTPreference, LLMConfig, LLMRoleConfig
from tabulaflow.app.credentials import APIKeyStore, ChatGPTAccount, ChatGPTAccountStore
from tabulaflow.app.model_catalog import ChatGPTDiscoveryResult, ChatGPTModelDiscovery
from tabulaflow.app.providers import provider_spec
from tabulaflow.app.tui.screens.config import ModelPickerScreen, connect_first_model
from tabulaflow.app.tui.screens.providers import (
    APIKeyScreen,
    ChatGPTLoginScreen,
    ChatGPTSelection,
    ConnectionSelection,
)


@pytest.fixture(autouse=True)
async def reset_runtime() -> AsyncIterator[None]:
    await _reset_agent_runtime_for_tests()
    yield
    await _reset_agent_runtime_for_tests()


def _account(account_id: str = "account-1", *, email: str | None = "user@example.com") -> ChatGPTAccount:
    return ChatGPTAccount(
        account_id=account_id,
        email=email,
        access_token=f"access-{account_id}",
        refresh_token=f"refresh-{account_id}",
    )


class _LoginSession(ChatGPTLoginSession):
    def __init__(self, account: ChatGPTAccount) -> None:
        self._account = account
        self.submitted: list[str] = []
        self.release = asyncio.Event()
        self.release.set()

    async def wait(self) -> ChatGPTAccount:
        await self.release.wait()
        return self._account

    def submit(self, url: str) -> None:
        self.submitted.append(url)

    async def close(self) -> None:
        self.release.set()


class _OAuth(ChatGPTOAuth):
    def __init__(self, session: ChatGPTLoginSession | None = None, *, error: ChatGPTError | None = None) -> None:
        self._session = session
        self._error = error

    async def start(self, *, on_authorization_url: Callable[[str], None] | None = None) -> ChatGPTLoginSession:
        if self._error is not None:
            raise self._error
        assert self._session is not None
        if on_authorization_url is not None:
            on_authorization_url("https://example.test/authorize")
        return self._session


async def _select(screen: APIKeyScreen) -> ConnectionSelection | None:
    selected: list[ConnectionSelection | None] = []
    selection_made = asyncio.Event()

    class TestApp(App[None]):
        def on_mount(self) -> None:
            def record(value: ConnectionSelection | None) -> None:
                selected.append(value)
                selection_made.set()

            self.push_screen(screen, record)

    async with TestApp().run_test() as pilot:
        await pilot.press("enter")
        await asyncio.wait_for(selection_made.wait(), timeout=2)
    return selected[0]


async def test_sign_in_with_chatgpt_saves_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    store = APIKeyStore(tmp_path / "credentials.json")
    screen = APIKeyScreen(
        provider_spec("openai"),
        credential_store=store,
        chatgpt_oauth=_OAuth(_LoginSession(_account())),
    )

    selected = await _select(screen)

    assert isinstance(selected, ChatGPTSelection)
    assert ChatGPTAccountStore(store.path).list() == (selected.account,)
    assert (selected.account.access_token, selected.account.account_id) == ("access-account-1", "account-1")


async def test_saved_chatgpt_accounts_deduplicate_email(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    path = tmp_path / "credentials.json"
    store = ChatGPTAccountStore(path)
    first = store.save(_account("account-1"))
    store.save(_account("account-2"))
    screen = APIKeyScreen(
        provider_spec("openai"),
        credential_store=APIKeyStore(path),
        preferred_connection=ChatGPTPreference(source="chatgpt", credential_id=first.id),
    )

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen)

    async with TestApp().run_test() as pilot:
        await pilot.pause()
        options = str(screen.query_one("#api-key-options", Static).render())
        login_label = str(screen.query_one("#subscription-login-label", Static).render())

    assert options == "❯ ● ChatGPT account · user@example.com"
    assert login_label == "    Sign in with another ChatGPT account"
    assert screen._cursor == 0


class _Discovery(ChatGPTModelDiscovery):
    def __init__(self, saved: tuple[str, ...] | None, result: ChatGPTDiscoveryResult) -> None:
        self._saved = saved
        self._result = result
        self.release = asyncio.Event()
        self.discovered = asyncio.Event()
        self.accounts: list[str] = []

    async def saved(self, account_id: str) -> tuple[str, ...] | None:
        return self._saved

    async def discover(self, account_id: str) -> ChatGPTDiscoveryResult:
        self.accounts.append(account_id)
        await self.release.wait()
        self.discovered.set()
        return self._result


@asynccontextmanager
async def _chatgpt_picker(
    discovery: _Discovery, tmp_path: Path, *, role: str = "main", current: str = "openai:gpt-5.6-sol"
) -> AsyncIterator[tuple[ModelPickerScreen, Callable[[], str]]]:
    async def unexpected_catalog() -> tuple[str, ...]:
        raise AssertionError("models.dev must not be used for ChatGPT accounts")

    picker = ModelPickerScreen(
        role,
        current,
        catalog_loader=unexpected_catalog,
        credential_store=APIKeyStore(tmp_path / "credentials.json"),
        connection_preferences={"openai": ChatGPTPreference(source="chatgpt", credential_id="account-1")},
        chatgpt_discovery=discovery,
    )

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    def options() -> str:
        return str(picker.query_one("#model-options", Static).render())

    async with TestApp().run_test() as pilot:
        await pilot.pause()
        yield picker, options


async def test_chatgpt_model_picker_shows_saved_models_then_discovered_models(tmp_path: Path) -> None:
    discovery = _Discovery(
        ("openai:gpt-saved", "openai:gpt-6.2-sol"),
        ChatGPTDiscoveryResult(("openai:gpt-6-luna", "openai:gpt-6.2-sol")),
    )

    async with _chatgpt_picker(discovery, tmp_path, current="openai:gpt-6.2-sol") as (picker, options):
        title = str(picker.query_one("#model-picker-title", Static).render())
        assert title == "Choose main model · ChatGPT account"
        assert picker._models == ("openai:gpt-6.2-sol", "openai:gpt-saved")
        assert "ChatGPT account · discovering models…" in options()

        discovery.release.set()
        await picker.workers.wait_for_complete()

        assert discovery.accounts == ["account-1"]
        assert picker._models == ("openai:gpt-6.2-sol", "openai:gpt-6-luna")
        assert "gpt-6.2-sol  (recommended)" in options()
        assert "gpt-6-luna  (recommended)" not in options()
        assert "discovering" not in options()


@pytest.mark.parametrize(
    ("offered", "recommended"),
    [
        (("openai:gpt-6-mini", "openai:gpt-6.2-sol", "openai:gpt-6-luna"), "gpt-6.2-sol"),
        (("openai:gpt-6-mini", "openai:gpt-6-luna"), "gpt-6-luna"),
        (("openai:gpt-6-mini",), None),
    ],
    ids=["preferred", "fallback", "none"],
)
async def test_chatgpt_model_picker_recommends_the_first_recommendation_the_account_offers(
    tmp_path: Path, offered: tuple[str, ...], recommended: str | None
) -> None:
    discovery = _Discovery(None, ChatGPTDiscoveryResult(offered))
    discovery.release.set()

    async with _chatgpt_picker(discovery, tmp_path, current="openai:gpt-6-retired") as (picker, options):
        await picker.workers.wait_for_complete()

        assert picker._models[0] == "openai:gpt-6-retired"
        assert set(picker._models[1:]) == set(offered)
        assert "gpt-6-retired  (not available)" in options()
        tagged = [line.split()[-2] for line in options().splitlines() if line.endswith("(recommended)")]
        assert tagged == ([recommended] if recommended else [])


async def test_chatgpt_model_picker_lists_only_the_current_model_until_models_are_known(tmp_path: Path) -> None:
    discovery = _Discovery(None, ChatGPTDiscoveryResult(("openai:gpt-6-luna",)))

    async with _chatgpt_picker(discovery, tmp_path) as (picker, options):
        assert picker._models == ("openai:gpt-5.6-sol",)
        assert "(recommended)" not in options()
        assert "(not available)" not in options()
        assert "No matching models" not in options()
        assert "ChatGPT account · discovering models…" in options()
        discovery.release.set()


async def test_chatgpt_model_picker_keeps_saved_models_when_discovery_fails(tmp_path: Path) -> None:
    discovery = _Discovery(("openai:gpt-saved",), ChatGPTDiscoveryResult(error="sign-in expired — sign in again"))
    discovery.release.set()

    async with _chatgpt_picker(discovery, tmp_path) as (picker, options):
        await picker.workers.wait_for_complete()

        assert "openai:gpt-saved" in picker._models
        assert "ChatGPT account · sign-in expired — sign in again" in options()


async def test_first_model_through_chatgpt_offers_only_the_accounts_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    discovery = _Discovery(None, ChatGPTDiscoveryResult(("openai:gpt-6-luna",)))
    discovery.release.set()
    monkeypatch.setattr("tabulaflow.app.tui.screens.config.ChatGPTModelDiscovery", lambda *args, **kwargs: discovery)
    store = APIKeyStore(tmp_path / "credentials.json")
    result: list[AppConfig | None] = []
    done = asyncio.Event()
    credentials_shown = asyncio.Event()
    original_mount = APIKeyScreen.on_mount

    def mount_credentials(screen: APIKeyScreen) -> None:
        original_mount(screen)
        credentials_shown.set()

    monkeypatch.setattr(APIKeyScreen, "on_mount", mount_credentials)

    class FirstModelApp(App[None]):
        def on_mount(self) -> None:
            self.run_worker(self._connect())

        async def _connect(self) -> None:
            result.append(
                await connect_first_model(
                    self,
                    AppConfig(),
                    credential_store=store,
                    chatgpt_oauth=_OAuth(_LoginSession(_account())),
                )
            )
            done.set()

    async with FirstModelApp().run_test() as pilot:
        await pilot.press(*"openai", "enter")
        await asyncio.wait_for(credentials_shown.wait(), timeout=2)
        await pilot.press("enter")
        await asyncio.wait_for(discovery.discovered.wait(), timeout=2)
        picker = pilot.app.screen
        assert isinstance(picker, ModelPickerScreen)
        for worker in [worker for worker in pilot.app.workers if worker.node is picker]:
            await asyncio.wait_for(worker.wait(), timeout=2)
        assert picker._models == ("openai:gpt-6-luna",)
        await pilot.press("enter")
        await asyncio.wait_for(done.wait(), timeout=2)

    (account,) = ChatGPTAccountStore(store.path).list()
    assert result == [
        AppConfig(
            llm=LLMConfig(main=LLMRoleConfig(model="openai:gpt-6-luna")),
            connection_preferences={"openai": ChatGPTPreference(source="chatgpt", credential_id=account.id)},
        )
    ]


def _login_screen(
    session: _LoginSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[ChatGPTLoginScreen, asyncio.Event]:
    screen = ChatGPTLoginScreen(store=ChatGPTAccountStore(tmp_path / "credentials.json"), oauth=_OAuth(session))
    url_ready = asyncio.Event()
    original_set_url = screen._set_authorization_url

    def track_url(url: str) -> None:
        original_set_url(url)
        url_ready.set()

    monkeypatch.setattr(screen, "_set_authorization_url", track_url)
    return screen, url_ready


async def _wait_for_layout(screen: ChatGPTLoginScreen) -> None:
    layout_refreshed = asyncio.Event()
    screen.call_after_refresh(layout_refreshed.set)
    await asyncio.wait_for(layout_refreshed.wait(), timeout=2)


async def test_login_screen_accepts_full_redirect_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    account = _account()
    session = _LoginSession(account)
    session.release.clear()
    screen, url_ready = _login_screen(session, monkeypatch, tmp_path)
    selected: list[ChatGPTAccount | None] = []
    selection_made = asyncio.Event()

    class TestApp(App[None]):
        def on_mount(self) -> None:
            def record(value: ChatGPTAccount | None) -> None:
                selected.append(value)
                selection_made.set()

            self.push_screen(screen, record)

    url = "http://localhost:1455/auth/callback?code=authorization-code&state=test-state"
    async with TestApp().run_test() as pilot:
        await asyncio.wait_for(url_ready.wait(), timeout=2)
        await _wait_for_layout(screen)
        screen.query_one("#oauth-manual-input", Input).value = url
        await pilot.press("enter")
        session.release.set()
        await asyncio.wait_for(selection_made.wait(), timeout=2)

    assert session.submitted == [url]
    assert selected == [account]


async def test_login_screen_authorization_url_supports_native_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session = _LoginSession(_account())
    session.release.clear()
    screen, url_ready = _login_screen(session, monkeypatch, tmp_path)

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen)

    async with TestApp().run_test():
        await asyncio.wait_for(url_ready.wait(), timeout=2)
        url_widget = screen.query_one("#oauth-url", Static)
        assert str(url_widget.render()) == "   https://example.test/authorize"
        assert url_widget.styles.padding.left == 0
        assert url_widget.styles.padding.right == 0
        assert url_widget.styles.margin.left == 0
        assert url_widget.styles.margin.right == 0
        for selector in ("#oauth-title", "#oauth-status", "#oauth-copy-hint", "#oauth-manual"):
            widget = screen.query_one(selector)
            assert widget.styles.margin.left == 3
            assert widget.styles.margin.right == 3
        body = screen.query_one("#oauth-body")
        assert body.styles.padding.left == 0
        assert body.styles.padding.right == 0
        copy_hint = screen.query_one("#oauth-copy-hint", Static)
        assert str(copy_hint.render()) == "To copy the URL with your terminal, hold Fn while selecting it."
        assert copy_hint.styles.margin.top == 1
        assert str(screen.query_one("#oauth-manual-label", Static).render()) == (
            "After signing in, if the page fails to load, copy the full URL from the address bar and paste it here."
        )
        assert screen.query_one("#oauth-manual-input", Input).styles.margin.left == 0


async def test_login_screen_rejects_invalid_redirect_without_closing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session = _LoginSession(_account())
    session.release.clear()
    screen, url_ready = _login_screen(session, monkeypatch, tmp_path)
    error_rendered = asyncio.Event()
    original_refresh = screen._refresh

    def fail_submit(url: str) -> None:
        raise ChatGPTError("invalid redirect")

    monkeypatch.setattr(session, "submit", fail_submit)

    def track_refresh() -> None:
        original_refresh()
        if screen._error == "invalid redirect":
            error_rendered.set()

    monkeypatch.setattr(screen, "_refresh", track_refresh)

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen)

    async with TestApp().run_test() as pilot:
        await asyncio.wait_for(url_ready.wait(), timeout=2)
        await _wait_for_layout(screen)
        screen.query_one(
            "#oauth-manual-input", Input
        ).value = "http://localhost:1455/auth/callback?code=bad&state=wrong"
        await pilot.press("enter")
        await asyncio.wait_for(error_rendered.wait(), timeout=2)

        assert pilot.app.screen is screen
        assert screen._waiting
        assert "invalid redirect" in str(screen.query_one("#oauth-status", Static).render())


async def test_login_screen_shows_oauth_start_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    screen = ChatGPTLoginScreen(
        store=ChatGPTAccountStore(tmp_path / "credentials.json"), oauth=_OAuth(error=ChatGPTError("start failed"))
    )
    error_rendered = asyncio.Event()
    original_refresh = screen._refresh

    def track_refresh() -> None:
        original_refresh()
        if screen._error == "start failed":
            error_rendered.set()

    monkeypatch.setattr(screen, "_refresh", track_refresh)

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen)

    async with TestApp().run_test() as pilot:
        await asyncio.wait_for(error_rendered.wait(), timeout=2)

        assert pilot.app.screen is screen
        assert not screen._waiting
        assert "start failed" in str(screen.query_one("#oauth-status", Static).render())


async def test_login_screen_wraps_redirect_instructions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    session = _LoginSession(_account())
    session.release.clear()
    screen, url_ready = _login_screen(session, monkeypatch, tmp_path)

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen)

    async with TestApp().run_test(size=(80, 24)):
        await asyncio.wait_for(url_ready.wait(), timeout=2)
        await _wait_for_layout(screen)
        label = screen.query_one("#oauth-manual-label", Static)
        manual = screen.query_one("#oauth-manual")
        assert label.region.right <= manual.content_region.right
        assert label.region.height == 2
