"""Interactive app launcher."""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

from tabulaflow.app.config import AppConfig

if TYPE_CHECKING:
    from tabulaflow.agents import AgentRuntimeConfig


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


def _load_startup_config() -> AppConfig:
    from tabulaflow.app.config import load_app_config
    from tabulaflow.app.credentials import activate_connections

    config = load_app_config()
    activate_connections(config.connection_preferences, config.endpoint_connections)
    return config


def run_chat(
    *,
    resume: str | None = None,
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

    from tabulaflow.agents import initialize_agent_runtime, set_llm_requests_per_minute
    from tabulaflow.app.tui import run_tui

    initialize_agent_runtime(_app_agent_runtime_config())
    app_config = _load_startup_config()
    set_llm_requests_per_minute(app_config.requests_per_minute)

    logging.basicConfig(level=logging.WARNING)
    asyncio.run(
        run_tui(
            resume=resume,
            app_config=app_config,
            llm_service_tier=llm_service_tier.value,
            enable_schema_cache=enable_schema_cache,
            log_level=getattr(logging, log_level.name),
            browser_pane_host=browser_pane_host,
            browser_pane_port=browser_pane_port,
            browser_pane_public_url=browser_pane_public_url,
        )
    )
