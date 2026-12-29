"""Non-visual runtime for one interactive app session."""

from __future__ import annotations

import logging
import os
import shutil
import threading
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from tabulaflow.app.config import LLMConfig, fanout_concurrency_for_rpm, model_supports_apply_patch
from tabulaflow._paths import SessionPaths, prepare_session_dirs

if TYPE_CHECKING:
    from tabulaflow.agents.chat import ChatEvent, ChatInput, ChatSession
    from tabulaflow.agents.llm import ServiceTier
    from tabulaflow.agents.trace import Usage
    from tabulaflow.app.session_store import SessionStore
    from tabulaflow.app.turn import TurnOutput
    from tabulaflow.data.sql import SQLConnector
    from tabulaflow.data.catalog import DataSourceDefinition
    from tabulaflow.data.config import DataSourceConnectorConfigs, SQLConnectorConfig
    from tabulaflow.output.specs import OutputSpec

WORKSPACE_ALIAS = "workspace"
logger = logging.getLogger(__name__)


def discard_runtime(paths: SessionPaths) -> None:
    """Remove disposable files after the runtime has stopped."""
    shutil.rmtree(paths.runtime_dir, ignore_errors=True)


def discard_working_files(paths: SessionPaths) -> None:
    """Discard working files only for non-resumable CLI sessions."""
    for directory in (paths.scratch_dir, paths.bash_logs_dir):
        shutil.rmtree(directory, ignore_errors=True)


def _app_connector_configs(*, enable_schema_cache: bool = False) -> DataSourceConnectorConfigs:
    """Return connector policies for an interactive session."""
    from tabulaflow.data.config import (
        DataSourceConnectorConfigs,
        Neo4jConnectorConfig,
        SPARQLConnectorConfig,
        SQLConnectorConfig,
    )

    schema_cache_mode: Literal["off", "read_write"] = "read_write" if enable_schema_cache else "off"
    return DataSourceConnectorConfigs(
        sql=SQLConnectorConfig(schema_cache_mode=schema_cache_mode, sql_query_cache_mode="off"),
        neo4j=Neo4jConnectorConfig(schema_cache_mode=schema_cache_mode),
        sparql=SPARQLConnectorConfig(),
    )


async def _create_workspace_connector(
    workspace_db_path: Path,
    config: SQLConnectorConfig | None = None,
) -> SQLConnector:
    """Create the session's writable DuckDB connector."""
    from tabulaflow.data.sql import SQLConnector

    workspace_db_path.parent.mkdir(parents=True, exist_ok=True)
    abspath = os.path.abspath(workspace_db_path)
    return await SQLConnector.from_url_async(
        global_id=f"cli+{WORKSPACE_ALIAS}",
        url=f"duckdb:///{abspath}",
        display_name=WORKSPACE_ALIAS,
        read_only=False,
        config=_app_connector_configs().sql if config is None else config,
        duckdb_init_sql=["SET TimeZone='UTC'"],
    )


class AppSession:
    """Owns data sources and agent state for one interactive app session."""

    @classmethod
    async def start(
        cls,
        *,
        llm_config: LLMConfig | None,
        session_paths: SessionPaths,
        project_dir: Path,
        workspace_mode: Literal["create", "open"],
        llm_service_tier: ServiceTier = "default",
        data_source_definitions: Sequence[DataSourceDefinition] | None = None,
        enable_schema_cache: bool = False,
    ) -> AppSession:
        """Open the workspace and session store. Chat history loads on agent activation."""
        import asyncio

        from tabulaflow.app.session_store import SessionStore

        path = session_paths.workspace_db_path
        if workspace_mode == "open":
            if not path.is_file():
                raise FileNotFoundError(path)
        elif workspace_mode == "create":
            if path.exists():
                raise FileExistsError(path)
            if session_paths.session_db_path.exists():
                raise FileExistsError(session_paths.session_db_path)
            prepare_session_dirs(session_paths)
        else:
            raise ValueError(f"Unknown workspace mode: {workspace_mode}")
        await asyncio.to_thread(_warm_connector_imports)
        connector_configs = _app_connector_configs(enable_schema_cache=enable_schema_cache)
        store: SessionStore | None = None
        workspace: SQLConnector | None = None
        try:
            workspace = await _create_workspace_connector(path, connector_configs.sql)
            factory = SessionStore.open if workspace_mode == "open" else SessionStore.create
            store = factory(session_paths.session_db_path)
            session = cls(
                llm_config=llm_config,
                session_paths=session_paths,
                workspace=workspace,
                session_store=store,
                llm_service_tier=llm_service_tier,
                project_dir=project_dir,
                data_source_definitions=data_source_definitions,
                connector_configs=connector_configs,
            )
        except BaseException:
            if store is not None:
                store.close()
            if workspace is not None:
                try:
                    await workspace.close_async()
                except Exception:
                    logger.debug("workspace cleanup failed during session creation", exc_info=True)
            raise

        if workspace_mode == "open":
            try:
                discard_runtime(session_paths)
                prepare_session_dirs(session_paths)
            except BaseException:
                await session.close()
                raise
            return session

        from tabulaflow.app.sample_data import autoconnect_sample

        try:
            await autoconnect_sample(session)
        except Exception:
            logger.debug("sample data auto-connect failed", exc_info=True)
        return session

    def __init__(
        self,
        llm_config: LLMConfig | None,
        session_paths: SessionPaths,
        workspace: SQLConnector | None,
        llm_service_tier: ServiceTier = "default",
        project_dir: Path | None = None,
        data_source_definitions: Sequence[DataSourceDefinition] | None = None,
        connector_configs: DataSourceConnectorConfigs | None = None,
        session_store: SessionStore | None = None,
    ) -> None:
        from tabulaflow.data.registry import DataConnectorRegistry
        from tabulaflow.data.catalog import DEFAULT_DATA_SOURCE_DEFINITIONS
        from tabulaflow.output.store import OutputStore

        self._session_paths = session_paths
        self._selected_llm_config = llm_config
        self._llm_service_tier = llm_service_tier
        self._workspace = workspace
        self.project_dir = project_dir
        definitions = tuple(
            DEFAULT_DATA_SOURCE_DEFINITIONS if data_source_definitions is None else data_source_definitions
        )

        self._store = session_store
        self.registry = DataConnectorRegistry(
            registration_store=session_store,
            data_dir=session_paths.data_dir,
            definitions=definitions,
            configs=connector_configs or _app_connector_configs(),
        )
        if workspace is not None:
            self.registry.register(workspace, alias=WORKSPACE_ALIAS)
        self.output_store = OutputStore(spill_dir=session_paths.result_spill_dir)
        self._chat_session: ChatSession | None = None
        self._activation_lock = threading.Lock()
        self._closed = False

    @property
    def selected_llm_config(self) -> LLMConfig | None:
        """Return the LLM configuration selected for this session."""
        return self._selected_llm_config

    @property
    def active_chat_session(self) -> ChatSession | None:
        """Return the chat session active for the selected LLM configuration, if initialized."""
        if self._selected_llm_config is None or not self._chat_session_matches_config(self._selected_llm_config):
            return None
        return self._chat_session

    @property
    def llm_available(self) -> bool:
        """Whether the selected LLM configuration is ready to run turns."""
        return self.active_chat_session is not None

    def _chat_session_matches_config(self, config: LLMConfig) -> bool:
        agent = self._chat_session
        return (
            agent is not None
            and agent.model == config.main.model
            and agent.reasoning == config.main.effort
            and agent.subagent_model == config.subagent.model
            and agent.subagent_reasoning == config.subagent.effort
            and agent.use_apply_patch == model_supports_apply_patch(config.main.model)
        )

    def _build_chat_session(
        self,
        *,
        config: LLMConfig,
    ) -> ChatSession:
        from tabulaflow.agents.chat import ChatSession

        return ChatSession(
            registry=self.registry,
            conversation_store=self._store,
            output_store=self.output_store,
            model=config.main.model,
            reasoning=config.main.effort,
            service_tier=self._llm_service_tier,
            workspace=self._workspace,
            record_trajectories=True,
            allow_new_connections=True,
            subagent_model=config.subagent.model,
            subagent_reasoning=config.subagent.effort,
            fanout_concurrency=fanout_concurrency_for_rpm(config.requests_per_minute),
            project_dir=self.project_dir,
            session_dir=self._session_paths.root,
            use_apply_patch=model_supports_apply_patch(config.main.model),
        )

    def select_llm_config(self, config: LLMConfig | None) -> None:
        """Select the only LLM configuration allowed to answer new turns."""
        self._selected_llm_config = config

    def apply_llm_request_rate(self, requests_per_minute: int) -> None:
        """Apply app request-rate and fan-out limits between turns."""
        from tabulaflow.agents import set_llm_requests_per_minute

        set_llm_requests_per_minute(requests_per_minute)
        if self._chat_session is not None:
            self._chat_session.set_fanout_concurrency(fanout_concurrency_for_rpm(requests_per_minute))

    def activate_llm_config(self, config: LLMConfig | None) -> tuple[str | None, str | None]:
        """Activate ``config`` without changing the session's current selection."""
        if config is None:
            return None, None
        with self._activation_lock:
            if self._chat_session is None:
                agent = self._build_chat_session(config=config)
                keys = agent.resolve_api_keys()
                self._chat_session = agent
                return keys
            return self._chat_session.activate_llm_profile(
                model=config.main.model,
                reasoning=config.main.effort,
                subagent_model=config.subagent.model,
                subagent_reasoning=config.subagent.effort,
                use_apply_patch=model_supports_apply_patch(config.main.model),
            )

    def note_event(self, description: str) -> None:
        """Append an app event to the chat session when LLM support is available."""
        if self._chat_session is not None:
            self._chat_session.note_event(description)

    def has_conversation_history(self) -> bool:
        return self._store is not None and self._store.has_turns()

    def reset_conversation(self) -> None:
        """Reset LLM conversation state while preserving data sources and workspace state."""
        if self._chat_session is not None:
            self._chat_session.reset_conversation()
        elif self._store is not None:
            self._store.reset_history([])

    def run_stream(self, question: "ChatInput") -> AsyncIterator[ChatEvent]:
        """Run one agent turn with the active LLM preset."""
        chat_session = self.active_chat_session
        if chat_session is None:
            raise RuntimeError("LLM is not available")
        return chat_session.run_stream(question)

    @property
    def last_usage(self) -> Usage | None:
        """Return usage from the most recent agent turn, if available."""
        return self._chat_session.last_usage if self._chat_session is not None else None

    def turn_output(self, output: OutputSpec) -> TurnOutput:
        """Bind an output specification to this session's result store."""
        from tabulaflow.app.turn import TurnOutput

        return TurnOutput(output, self.output_store, self.registry)

    async def disconnect_source(self, alias: str) -> bool:
        """Disconnect ``alias`` and notify the active conversation."""
        if not await self.registry.remove_async(alias):
            return False
        self.note_event(f"the user disconnected the data source `{alias}`; it is no longer available.")
        return True

    async def close(self) -> None:
        """Release session-owned runtime resources."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._chat_session is not None:
                await self._chat_session.aclose()
        finally:
            try:
                await self.registry.close_async()
            finally:
                if self._store is not None:
                    self._store.close()
                self.output_store.close()
                discard_runtime(self._session_paths)


def _warm_connector_imports() -> None:
    """Load the connector stack away from the UI event loop."""
    import tabulaflow.data.sql  # noqa: F401
