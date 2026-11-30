from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from textual.app import App
from textual.widgets import Input, Static

from tabulaflow.agents.chatgpt import (
    ChatGPTAuth,
    ChatGPTAuthenticationError,
    ChatGPTCredential,
    ChatGPTError,
    ChatGPTModel,
    ChatGPTModelCatalog,
)
from tabulaflow.agents.runtime import _reset_agent_runtime_for_tests, get_chatgpt_auth
from tabulaflow.app.chatgpt_oauth import ChatGPTLoginSession, ChatGPTOAuth
from tabulaflow.app.config import ChatGPTPreference
from tabulaflow.app.credentials import APIKeyStore, ChatGPTCredentialStore
from tabulaflow.app.providers import provider_spec
from tabulaflow.app.tui.screens.config import ModelPickerScreen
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


def _credential(credential_id: str = "credential-1", *, subject: str = "subject-1") -> ChatGPTCredential:
    return ChatGPTCredential(
        id=credential_id,
        issuer="https://auth.openai.com",
        subject=subject,
        client_id=f"client-{credential_id}",
        ext_agent_host_id="urn:uuid:host-1",
        email="user@example.com",
        id_token="id-token",
        access_token="access-token",
        refresh_token="refresh-token",
        expires_at=5000,
        scopes=("offline_access", "resource.invoke", "chatgpt.tokens.use.direct"),
        saved_at=1000,
    )


class _LoginSession(ChatGPTLoginSession):
    def __init__(self, credential: ChatGPTCredential) -> None:
        self._credential = credential
        self.submitted: list[str] = []
        self.release = asyncio.Event()
        self.release.set()

    async def wait(self) -> ChatGPTCredential:
        await self.release.wait()
        return self._credential

    def submit(self, url: str) -> None:
        self.submitted.append(url)

    async def close(self) -> None:
        self.release.set()


class _OAuth(ChatGPTOAuth):
    def __init__(self, credential: ChatGPTCredential) -> None:
        self._credential = credential
        self.existing: ChatGPTCredential | None = None

    async def start(
        self,
        *,
        host_id: str,
        existing: ChatGPTCredential | None = None,
        on_authorization_url: Callable[[str], None] | None = None,
    ) -> ChatGPTLoginSession:
        self.existing = existing
        if on_authorization_url is not None:
            on_authorization_url("https://example.test/authorize")
        return _LoginSession(self._credential.model_copy(update={"ext_agent_host_id": host_id}))


async def test_continue_with_chatgpt_subscription_saves_and_activates_validated_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential = _credential()
    models = (ChatGPTModel("gpt-main"), ChatGPTModel("gpt-fast"))

    async def discover(self: ChatGPTAuth) -> tuple[ChatGPTModel, ...]:
        return models

    monkeypatch.setattr(ChatGPTAuth, "models", discover)
    store = APIKeyStore(tmp_path / "credentials.json")
    screen = APIKeyScreen(
        provider_spec("openai"),
        credential_store=store,
        environment_variables={"OPENAI_API_KEY": ""},
        chatgpt_host_id="urn:uuid:host-1",
        chatgpt_oauth=_OAuth(credential),
    )
    selected: list[ConnectionSelection | None] = []
    selection_made = asyncio.Event()

    class TestApp(App[None]):
        def on_mount(self) -> None:
            def record(value: ConnectionSelection | None) -> None:
                selected.append(value)
                selection_made.set()

            self.push_screen(screen, record)

    async with TestApp().run_test() as pilot:
        await pilot.pause()
        label = str(screen.query_one("#chatgpt-login-label", Static).render())
        assert "Continue with ChatGPT subscription" in label

        await pilot.press("enter")
        await asyncio.wait_for(selection_made.wait(), timeout=2)

    assert selected == [ChatGPTSelection(credential, models)]
    assert ChatGPTCredentialStore(store.path).get(credential.id) == credential
    active = get_chatgpt_auth()
    assert active is not None and active.credential == credential


async def test_failed_chatgpt_model_discovery_does_not_save_or_activate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(self: ChatGPTAuth) -> tuple[ChatGPTModel, ...]:
        raise ChatGPTError("discovery failed")

    monkeypatch.setattr(ChatGPTAuth, "models", fail)
    store = APIKeyStore(tmp_path / "credentials.json")
    screen = APIKeyScreen(
        provider_spec("openai"),
        credential_store=store,
        environment_variables={"OPENAI_API_KEY": ""},
        chatgpt_host_id="urn:uuid:host-1",
        chatgpt_oauth=_OAuth(_credential()),
    )
    failed = asyncio.Event()
    original_sync = screen._sync_focus

    def track_sync() -> None:
        original_sync()
        if screen._error == "discovery failed":
            failed.set()

    monkeypatch.setattr(screen, "_sync_focus", track_sync)

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen)

    async with TestApp().run_test() as pilot:
        await pilot.press("enter")
        await asyncio.wait_for(failed.wait(), timeout=2)

        assert pilot.app.screen is screen
        assert "discovery failed" in str(screen.query_one("#api-key-status", Static).render())

    assert ChatGPTCredentialStore(store.path).list() == ()
    assert get_chatgpt_auth() is None


async def test_saved_chatgpt_accounts_deduplicate_email(tmp_path: Path) -> None:
    path = tmp_path / "credentials.json"
    store = ChatGPTCredentialStore(path)
    store.save(_credential("credential-1", subject="subject-1"))
    store.save(_credential("credential-2", subject="subject-2"))
    screen = APIKeyScreen(
        provider_spec("openai"),
        credential_store=APIKeyStore(path),
        environment_variables={"OPENAI_API_KEY": ""},
        preferred_connection=ChatGPTPreference(source="chatgpt", credential_id="credential-1"),
    )

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen)

    async with TestApp().run_test() as pilot:
        await pilot.pause()
        options = str(screen.query_one("#api-key-options", Static).render())
        assert "Add another ChatGPT account" in str(screen.query_one("#chatgpt-login-label", Static).render())

    assert options == "❯ ● ChatGPT subscription · user@example.com"
    assert "(al-" not in options
    assert screen._cursor == 0


async def test_chatgpt_single_model_is_selected_and_preference_is_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential = _credential()

    async def discover(self: ChatGPTAuth) -> tuple[ChatGPTModel, ...]:
        return (ChatGPTModel("gpt-only"),)

    async def catalog() -> tuple[str, ...]:
        return ("openai:gpt-default",)

    monkeypatch.setattr(ChatGPTAuth, "models", discover)
    picker = ModelPickerScreen(
        "main",
        "openai:gpt-default",
        catalog_loader=catalog,
        credential_store=APIKeyStore(tmp_path / "credentials.json"),
        environment_variables={"OPENAI_API_KEY": ""},
        chatgpt_oauth=_OAuth(credential),
    )
    selected: list[str | None] = []
    selection_made = asyncio.Event()

    class TestApp(App[None]):
        def on_mount(self) -> None:
            def record(value: str | None) -> None:
                selected.append(value)
                selection_made.set()

            self.push_screen(picker, record)

    async with TestApp().run_test() as pilot:
        await pilot.pause()
        picker._cursor = 0
        await pilot.press("enter", "enter", "enter")
        await asyncio.wait_for(selection_made.wait(), timeout=2)

    assert selected == ["openai:gpt-only"]
    preference = picker.connection_preferences["openai"]
    assert isinstance(preference, ChatGPTPreference)
    assert preference.credential_id == credential.id
    assert picker.chatgpt_host_id is not None and picker.chatgpt_host_id.startswith("urn:uuid:")


async def test_chatgpt_model_picker_uses_canonical_slugs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tabulaflow.agents.runtime import set_chatgpt_auth

    models = (ChatGPTModel("gpt-main"), ChatGPTModel("gpt-fast"))

    async def discover(self: ChatGPTAuth) -> tuple[ChatGPTModel, ...]:
        return models

    async def unexpected_catalog() -> tuple[str, ...]:
        raise AssertionError("models.dev must not be used for ChatGPT accounts")

    monkeypatch.setattr(ChatGPTAuth, "models", discover)
    store = ChatGPTCredentialStore(tmp_path / "credentials.json")
    credential = _credential()
    store.save(credential)
    set_chatgpt_auth(ChatGPTAuth(credential, store))
    picker = ModelPickerScreen(
        "main",
        "openai:gpt-main",
        catalog_loader=unexpected_catalog,
        chatgpt_catalog=ChatGPTModelCatalog(tmp_path / "cache"),
        connection_preferences={
            "openai": ChatGPTPreference(source="chatgpt", credential_id=credential.id)
        },
    )
    rendered = asyncio.Event()
    original_refresh = picker._refresh

    def track_refresh() -> None:
        original_refresh()
        if len(picker._chatgpt_models) == 2 and "openai:gpt-fast" in picker._models:
            rendered.set()

    monkeypatch.setattr(picker, "_refresh", track_refresh)

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with TestApp().run_test() as pilot:
        await asyncio.wait_for(rendered.wait(), timeout=2)
        options = str(picker.query_one("#model-options", Static).render())
        assert "gpt-main" in options and "gpt-fast" in options
        assert "GPT Main" not in options and "GPT Fast" not in options

        await pilot.press(*"fast")
        options = str(picker.query_one("#model-options", Static).render())
        assert "gpt-fast" in options
        assert "gpt-main" not in options


async def test_stale_chatgpt_catalog_renders_before_refresh_and_survives_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tabulaflow.agents.runtime import set_chatgpt_auth

    now = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
    store = ChatGPTCredentialStore(tmp_path / "credentials.json")
    credential = _credential()
    auth = ChatGPTAuth(credential, store)
    catalog = ChatGPTModelCatalog(tmp_path / "cache", clock=lambda: now[0])

    async def cached_models() -> tuple[ChatGPTModel, ...]:
        return (ChatGPTModel("gpt-cached"),)

    monkeypatch.setattr(auth, "models", cached_models)
    assert await catalog.get(auth) == (ChatGPTModel("gpt-cached"),)
    now[0] += timedelta(minutes=16)
    refresh_started = asyncio.Event()
    finish_refresh = asyncio.Event()

    async def blocked_refresh() -> tuple[ChatGPTModel, ...]:
        refresh_started.set()
        await finish_refresh.wait()
        raise ChatGPTError("offline")

    monkeypatch.setattr(auth, "models", blocked_refresh)
    set_chatgpt_auth(auth)
    picker = ModelPickerScreen(
        "main",
        "openai:gpt-cached",
        chatgpt_catalog=catalog,
    )
    cached_rendered = asyncio.Event()
    failure_rendered = asyncio.Event()
    original_refresh = picker._refresh

    def track_refresh() -> None:
        original_refresh()
        if picker._chatgpt_models == (ChatGPTModel("gpt-cached"),) and not refresh_started.is_set():
            cached_rendered.set()
        if picker._catalog_error.startswith("showing cached models"):
            failure_rendered.set()

    monkeypatch.setattr(picker, "_refresh", track_refresh)

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(picker)

    async with TestApp().run_test():
        await asyncio.wait_for(cached_rendered.wait(), timeout=2)
        options = str(picker.query_one("#model-options", Static).render())
        assert "gpt-cached" in options
        await asyncio.wait_for(refresh_started.wait(), timeout=2)

        finish_refresh.set()
        await asyncio.wait_for(failure_rendered.wait(), timeout=2)
        options = str(picker.query_one("#model-options", Static).render())
        assert "gpt-cached" in options
        assert "showing cached models · offline" in options


async def test_auth_failure_reauthorizes_existing_registration_without_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = _credential()
    renewed = original.model_copy(update={"access_token": "renewed-access"})
    oauth = _OAuth(renewed)
    path = tmp_path / "credentials.json"
    ChatGPTCredentialStore(path).save(original)
    screen = APIKeyScreen(
        provider_spec("openai"),
        credential_store=APIKeyStore(path),
        environment_variables={"OPENAI_API_KEY": ""},
        preferred_connection=ChatGPTPreference(source="chatgpt", credential_id=original.id),
        chatgpt_oauth=oauth,
        chatgpt_host_id=original.ext_agent_host_id,
    )
    selected: list[ConnectionSelection | None] = []
    selection_made = asyncio.Event()
    models = (ChatGPTModel("gpt-main"),)
    calls = 0

    async def discover(self: ChatGPTAuth) -> tuple[ChatGPTModel, ...]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ChatGPTAuthenticationError("expired")
        return models

    monkeypatch.setattr(ChatGPTAuth, "models", discover)
    login_started = asyncio.Event()
    finish_login = asyncio.Event()
    original_start = oauth.start

    async def controlled_start(
        *,
        host_id: str,
        existing: ChatGPTCredential | None = None,
        on_authorization_url: Callable[[str], None] | None = None,
    ) -> ChatGPTLoginSession:
        login_started.set()
        await finish_login.wait()
        return await original_start(
            host_id=host_id,
            existing=existing,
            on_authorization_url=on_authorization_url,
        )

    monkeypatch.setattr(oauth, "start", controlled_start)

    class TestApp(App[None]):
        def on_mount(self) -> None:
            def record(value: ConnectionSelection | None) -> None:
                selected.append(value)
                selection_made.set()

            self.push_screen(screen, record)

    async with TestApp().run_test() as pilot:
        await pilot.press("enter")
        await asyncio.wait_for(login_started.wait(), timeout=2)
        login_screen = pilot.app.screen
        assert isinstance(login_screen, ChatGPTLoginScreen)
        assert login_screen._existing == original
        assert "Sign in to ChatGPT again" in str(login_screen.query_one("#oauth-title", Static).render())

        finish_login.set()
        await asyncio.wait_for(selection_made.wait(), timeout=2)
        assert oauth.existing == original

    assert selected == [ChatGPTSelection(renewed, models)]
    accounts = ChatGPTCredentialStore(path).list()
    assert len(accounts) == 1
    assert accounts[0].id == original.id
    assert accounts[0].access_token == "renewed-access"


async def test_login_screen_accepts_full_redirect_url(monkeypatch: pytest.MonkeyPatch) -> None:
    credential = _credential()
    session = _LoginSession(credential)
    oauth = _OAuth(credential)

    async def start(
        *,
        host_id: str,
        existing: ChatGPTCredential | None = None,
        on_authorization_url: Callable[[str], None] | None = None,
    ) -> ChatGPTLoginSession:
        if on_authorization_url is not None:
            on_authorization_url("https://example.test/authorize")
        return session

    monkeypatch.setattr(oauth, "start", start)
    screen = ChatGPTLoginScreen(host_id="urn:uuid:host-1", oauth=oauth)
    selected: list[ChatGPTCredential | None] = []
    selection_made = asyncio.Event()
    manual_ready = asyncio.Event()
    original_set_url = screen._set_authorization_url

    def track_url(url: str) -> None:
        original_set_url(url)
        manual_ready.set()

    monkeypatch.setattr(screen, "_set_authorization_url", track_url)

    class TestApp(App[None]):
        def on_mount(self) -> None:
            def record(value: ChatGPTCredential | None) -> None:
                selected.append(value)
                selection_made.set()

            self.push_screen(screen, record)

    url = "http://127.0.0.1:1455/auth/callback?code=authorization-code&state=test-state"
    session.release.clear()
    async with TestApp().run_test() as pilot:
        await asyncio.wait_for(manual_ready.wait(), timeout=2)
        layout_refreshed = asyncio.Event()
        screen.call_after_refresh(layout_refreshed.set)
        await asyncio.wait_for(layout_refreshed.wait(), timeout=2)
        screen.query_one("#oauth-manual-input", Input).value = url
        await pilot.press("enter")
        session.release.set()
        await asyncio.wait_for(selection_made.wait(), timeout=2)

    assert session.submitted == [url]
    assert selected == [credential]


async def test_login_screen_authorization_url_supports_native_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    credential = _credential()
    session = _LoginSession(credential)
    session.release.clear()
    oauth = _OAuth(credential)

    async def start(
        *,
        host_id: str,
        existing: ChatGPTCredential | None = None,
        on_authorization_url: Callable[[str], None] | None = None,
    ) -> ChatGPTLoginSession:
        if on_authorization_url is not None:
            on_authorization_url("https://example.test/authorize")
        return session

    monkeypatch.setattr(oauth, "start", start)
    screen = ChatGPTLoginScreen(host_id="urn:uuid:host-1", oauth=oauth)
    url_rendered = asyncio.Event()
    original_set_url = screen._set_authorization_url

    def track_url(url: str) -> None:
        original_set_url(url)
        url_rendered.set()

    monkeypatch.setattr(screen, "_set_authorization_url", track_url)

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen)

    async with TestApp().run_test():
        await asyncio.wait_for(url_rendered.wait(), timeout=2)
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


async def test_login_screen_rejects_invalid_redirect_without_closing(monkeypatch: pytest.MonkeyPatch) -> None:
    credential = _credential()
    session = _LoginSession(credential)
    oauth = _OAuth(credential)

    async def start(
        *,
        host_id: str,
        existing: ChatGPTCredential | None = None,
        on_authorization_url: Callable[[str], None] | None = None,
    ) -> ChatGPTLoginSession:
        if on_authorization_url is not None:
            on_authorization_url("https://example.test/authorize")
        return session

    monkeypatch.setattr(oauth, "start", start)
    screen = ChatGPTLoginScreen(host_id="urn:uuid:host-1", oauth=oauth)
    error_rendered = asyncio.Event()
    manual_ready = asyncio.Event()
    original_refresh = screen._refresh
    original_set_url = screen._set_authorization_url

    def fail_submit(url: str) -> None:
        raise ChatGPTError("invalid redirect")

    monkeypatch.setattr(session, "submit", fail_submit)

    def track_refresh() -> None:
        original_refresh()
        if screen._error == "invalid redirect":
            error_rendered.set()

    monkeypatch.setattr(screen, "_refresh", track_refresh)

    def track_url(url: str) -> None:
        original_set_url(url)
        manual_ready.set()

    monkeypatch.setattr(screen, "_set_authorization_url", track_url)

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen)

    session.release.clear()
    async with TestApp().run_test() as pilot:
        await asyncio.wait_for(manual_ready.wait(), timeout=2)
        layout_refreshed = asyncio.Event()
        screen.call_after_refresh(layout_refreshed.set)
        await asyncio.wait_for(layout_refreshed.wait(), timeout=2)
        screen.query_one("#oauth-manual-input", Input).value = "http://127.0.0.1:1455/auth/callback?code=bad&state=wrong"
        await pilot.press("enter")
        await asyncio.wait_for(error_rendered.wait(), timeout=2)

        assert pilot.app.screen is screen
        assert screen._waiting
        assert "invalid redirect" in str(screen.query_one("#oauth-status", Static).render())


async def test_login_screen_shows_oauth_start_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    oauth = _OAuth(_credential())

    async def fail_start(
        *,
        host_id: str,
        existing: ChatGPTCredential | None = None,
        on_authorization_url: Callable[[str], None] | None = None,
    ) -> ChatGPTLoginSession:
        raise ChatGPTError("start failed")

    monkeypatch.setattr(oauth, "start", fail_start)
    screen = ChatGPTLoginScreen(host_id="urn:uuid:host-1", oauth=oauth)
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
