"""Interactive app launcher."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import replace
from enum import StrEnum
from typing import TYPE_CHECKING

from tabulaflow.app.config import ConnectionPreference, ResolvedLLMConfig

if TYPE_CHECKING:
    from tabulaflow.agents import AgentRuntimeConfig
    from tabulaflow.app.credentials import ChatGPTCredentialStore


class AppLLMServiceTier(StrEnum):
    """Service tiers intentionally exposed by the interactive app."""

    DEFAULT = "default"
    PRIORITY = "priority"


class AppLogLevel(StrEnum):
    """Operational log levels exposed by the interactive app."""

    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


def _app_agent_runtime_config(max_llm_requests_per_minute: int = 300) -> AgentRuntimeConfig:
    """Return agent policy that keeps interactive sessions cache-free."""
    from tabulaflow.agents import AgentRuntimeConfig

    from tabulaflow.app.config import APP_MAX_LLM_CONCURRENCY

    return AgentRuntimeConfig(
        preprocessing_cache_mode="off",
        max_llm_concurrency=APP_MAX_LLM_CONCURRENCY,
        max_llm_requests_per_minute=max_llm_requests_per_minute,
    )


def _resolve_startup_llm_config() -> ResolvedLLMConfig:
    from tabulaflow.app.config import load_app_config, resolve_llm_config
    from tabulaflow.app.credentials import activate_vllm_connection, load_saved_api_keys
    from tabulaflow.app.providers import provider_spec

    config = load_app_config()
    overridden = load_saved_api_keys(preferences=config.connection_preferences)
    endpoint = config.endpoint_connections.get("vllm")
    if endpoint is not None and endpoint.source == "saved":
        overridden.setdefault("VLLM_BASE_URL", os.getenv("VLLM_BASE_URL", ""))
        overridden.setdefault("VLLM_API_KEY", os.getenv("VLLM_API_KEY", ""))
        preference = config.connection_preferences.get("vllm")
        api_key = os.getenv("VLLM_API_KEY", "") if preference is not None and preference.source == "saved" else ""
        activate_vllm_connection(endpoint.base_url, api_key)
    for provider_id, saved_endpoint in config.endpoint_connections.items():
        base_url_var = provider_spec(provider_id).base_url_var
        if saved_endpoint.source == "saved" and base_url_var is not None:
            overridden.setdefault(base_url_var, os.getenv(base_url_var, ""))
            os.environ[base_url_var] = saved_endpoint.base_url
    return replace(resolve_llm_config(config), environment_variables=overridden)


def _restore_chatgpt_auth(
    preferences: Mapping[str, ConnectionPreference],
    store: ChatGPTCredentialStore | None = None,
) -> None:
    """Restore the explicitly selected ChatGPT account into the agent runtime."""
    from tabulaflow.agents.chatgpt import ChatGPTAuth
    from tabulaflow.agents.runtime import set_chatgpt_auth
    from tabulaflow.app.config import ChatGPTPreference
    from tabulaflow.app.credentials import ChatGPTCredentialStore

    preference = preferences.get("openai")
    if not isinstance(preference, ChatGPTPreference):
        set_chatgpt_auth(None)
        return
    credentials = store or ChatGPTCredentialStore()
    credential = credentials.get(preference.credential_id)
    set_chatgpt_auth(ChatGPTAuth(credential, credentials) if credential is not None else None)


def run_chat(
    *,
    llm_service_tier: AppLLMServiceTier = AppLLMServiceTier.DEFAULT,
    enable_schema_cache: bool = False,
    log_level: AppLogLevel = AppLogLevel.INFO,
    browser_pane_port: int | None = None,
    browser_pane_host: str = "127.0.0.1",
    browser_pane_public_url: str | None = None,
) -> None:
    """Start an interactive data session."""
    import asyncio
    import logging

    startup_llm = _resolve_startup_llm_config()

    logging.basicConfig(level=logging.WARNING)

    from tabulaflow.agents import initialize_agent_runtime
    from tabulaflow.app.tui import run_tui

    initialize_agent_runtime(_app_agent_runtime_config(startup_llm.requests_per_minute))
    _restore_chatgpt_auth(startup_llm.connection_preferences)
    asyncio.run(
        run_tui(
            llm_config=startup_llm,
            llm_service_tier=llm_service_tier.value,
            enable_schema_cache=enable_schema_cache,
            log_level=getattr(logging, log_level.name),
            browser_pane_host=browser_pane_host,
            browser_pane_port=browser_pane_port,
            browser_pane_public_url=browser_pane_public_url,
        )
    )
