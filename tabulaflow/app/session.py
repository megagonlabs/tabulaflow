"""Non-visual runtime for one interactive app session."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import logging
import os
import shutil
import stat
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from filelock import FileLock, Timeout

from tabulaflow.app.config import LLMConfig, model_supports_apply_patch
from tabulaflow._paths import SessionPaths, prepare_session_dirs

if TYPE_CHECKING:
    from tabulaflow.agents.chat import ChatEvent, ChatInput, ChatSession
    from tabulaflow.agents.llm import ServiceTier
    from tabulaflow.agents.trace import Usage
    from tabulaflow.app.session_store import SessionStore, StoredTurn
    from tabulaflow.app.turn import TurnOutput
    from tabulaflow.data.sql import SQLConnector
    from tabulaflow.data.catalog import DataSourceDefinition
    from tabulaflow.data.config import DataSourceConnectorConfigs, SQLConnectorConfig
    from tabulaflow.output.specs import OutputSpec
    from tabulaflow.output.store import OutputStore

WORKSPACE_ALIAS = "workspace"
logger = logging.getLogger(__name__)


class ResumeError(Exception):
    """An actionable failure to open a saved session."""


class SessionInUseError(ResumeError):
    """Another runtime owns the session."""


def _check_directory(path: Path) -> None:
    if not stat.S_ISDIR(path.stat().st_mode):
        raise NotADirectoryError(path)
    if not os.access(path, os.X_OK):
        raise PermissionError(f"Cannot enter working directory: {path}")


def discard_runtime(paths: SessionPaths) -> None:
    """Remove disposable files after the runtime has stopped."""
    shutil.rmtree(paths.runtime_dir, ignore_errors=True)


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
        duckdb_search_db_dir=False,
        duckdb_init_sql=["SET TimeZone='UTC'"],
    )


class AppSession:
    """Owns data sources and agent state for one interactive app session."""

    @classmethod
    async def create(
        cls,
        *,
        llm_config: LLMConfig | None,
        session_paths: SessionPaths,
        working_dir: Path,
        llm_service_tier: ServiceTier = "default",
        data_source_definitions: Sequence[DataSourceDefinition] | None = None,
        enable_schema_cache: bool = False,
    ) -> AppSession:
        """Create an isolated session without replacing existing state."""
        _check_directory(working_dir)
        return await cls._start(
            session_paths, working_dir, llm_config, llm_service_tier, data_source_definitions, enable_schema_cache
        )

    @classmethod
    async def open(
        cls,
        *,
        llm_config: LLMConfig | None,
        session_paths: SessionPaths,
        launch_dir: Path | None = None,
        llm_service_tier: ServiceTier = "default",
        data_source_definitions: Sequence[DataSourceDefinition] | None = None,
        enable_schema_cache: bool = False,
    ) -> AppSession:
        """Restore a session without replaying turns or connecting external sources."""
        name = session_paths.root.name
        try:
            return await cls._start(
                session_paths,
                None,
                llm_config,
                llm_service_tier,
                data_source_definitions,
                enable_schema_cache,
                launch_dir=launch_dir,
            )
        except FileNotFoundError as error:
            if not session_paths.root.is_dir():
                raise ResumeError(f"Session {name} not found. Use tabulaflow -r to list saved sessions.") from error
            raise ResumeError(f"Cannot resume session {name}: required session files are missing.") from error
        except PermissionError as error:
            raise ResumeError(f"Cannot resume session {name}: permission denied.") from error

    @classmethod
    async def _start(
        cls,
        paths: SessionPaths,
        working_dir: Path | None,
        llm_config: LLMConfig | None,
        llm_service_tier: ServiceTier,
        definitions: Sequence[DataSourceDefinition] | None,
        enable_schema_cache: bool,
        *,
        launch_dir: Path | None = None,
    ) -> AppSession:

        from tabulaflow.app.session_store import SessionStore
        from tabulaflow.output.store import OutputStore

        create = working_dir is not None
        if create:
            paths.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif not paths.root.is_dir():
            raise FileNotFoundError(paths.root)
        async with AsyncExitStack() as resources:
            lock = FileLock(paths.session_lock_path, timeout=0, thread_local=False)
            try:
                resources.enter_context(lock)
            except Timeout as error:
                raise SessionInUseError(
                    f"Session {paths.root.name} is already open in another TabulaFlow process. "
                    "Close it there before resuming."
                ) from error
            if create:
                for path in (paths.workspace_db_path, paths.session_db_path, paths.outputs_dir):
                    if path.exists():
                        raise FileExistsError(path)
            elif not paths.workspace_db_path.is_file():
                raise FileNotFoundError(paths.workspace_db_path)
            await asyncio.to_thread(_warm_connector_imports)
            configs = _app_connector_configs(enable_schema_cache=enable_schema_cache)
            async with AsyncExitStack() as startup:
                workspace = await _create_workspace_connector(paths.workspace_db_path, configs.sql)
                startup.push_async_callback(workspace.close_async)
                try:
                    outputs = (OutputStore.create if create else OutputStore.open)(paths.outputs_dir)
                    startup.callback(outputs.close)
                    store = (
                        SessionStore.create(paths.session_db_path, working_dir=working_dir)
                        if create
                        else SessionStore.open(paths.session_db_path)
                    )
                except ValueError as error:
                    if create:
                        raise
                    raise ResumeError(f"Cannot resume session {paths.root.name}: {error}.") from error
                startup.callback(store.close)
                directory = store.working_dir
                notice = None
                if not create:
                    if directory is not None:
                        try:
                            _check_directory(directory)
                        except FileNotFoundError:
                            notice = f"Working directory {directory} no longer exists."
                            directory = None
                    if directory is None:
                        directory = (launch_dir or Path.cwd()).resolve(strict=True)
                        _check_directory(directory)
                        notice = f"{notice or 'No working directory was saved.'} Using {directory} for this session."
                assert directory is not None
                session = cls(
                    llm_config=llm_config,
                    session_paths=paths,
                    workspace=workspace,
                    session_store=store,
                    output_store=outputs,
                    llm_service_tier=llm_service_tier,
                    working_dir=directory,
                    data_source_definitions=definitions,
                    connector_configs=configs,
                )
                startup.pop_all()
            session.directory_notice = notice
            resources.push_async_callback(session.close)
            if not create:
                store.recover()
                discard_runtime(paths)
            prepare_session_dirs(paths)
            if create:
                from tabulaflow.app.sample_data import autoconnect_sample

                try:
                    await autoconnect_sample(session)
                except Exception:
                    logger.debug("sample data auto-connect failed", exc_info=True)
            session._lock = lock
            resources.pop_all()
            return session

    def __init__(
        self,
        llm_config: LLMConfig | None,
        session_paths: SessionPaths,
        workspace: SQLConnector,
        working_dir: Path,
        session_store: SessionStore,
        output_store: OutputStore,
        llm_service_tier: ServiceTier,
        data_source_definitions: Sequence[DataSourceDefinition] | None,
        connector_configs: DataSourceConnectorConfigs,
    ) -> None:
        from tabulaflow.data.registry import DataConnectorRegistry
        from tabulaflow.data.catalog import DEFAULT_DATA_SOURCE_DEFINITIONS

        self._session_paths = session_paths
        self._selected_llm_config = llm_config
        self._llm_service_tier = llm_service_tier
        self._workspace = workspace
        self.working_dir = working_dir
        self.directory_notice: str | None = None
        definitions = tuple(
            DEFAULT_DATA_SOURCE_DEFINITIONS if data_source_definitions is None else data_source_definitions
        )

        self._store = session_store
        self.registry = DataConnectorRegistry(
            registration_store=session_store,
            data_dir=session_paths.data_dir,
            definitions=definitions,
            configs=connector_configs,
        )
        self.registry.register(workspace, alias=WORKSPACE_ALIAS)
        self.output_store = output_store
        self._lock: FileLock | None = None
        self._chat_session: ChatSession | None = None
        self._activation_lock = asyncio.Lock()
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
            conversation_store=self._store.active_conversation,
            output_store=self.output_store,
            model=config.main.model,
            reasoning=config.main.effort,
            service_tier=self._llm_service_tier,
            workspace=self._workspace,
            record_trajectories=True,
            allow_new_connections=True,
            subagent_model=config.subagent.model,
            subagent_reasoning=config.subagent.effort,
            fanout_concurrency=config.fanout_concurrency,
            working_dir=self.working_dir,
            session_dir=self._session_paths.root,
            use_apply_patch=model_supports_apply_patch(config.main.model),
        )

    def select_llm_config(self, config: LLMConfig | None) -> None:
        """Select the only LLM configuration allowed to answer new turns."""
        self._selected_llm_config = config

    def apply_llm_request_rate(self, requests_per_minute: int | None) -> None:
        """Apply the app request rate between turns."""
        from tabulaflow.agents import set_llm_requests_per_minute

        set_llm_requests_per_minute(requests_per_minute)

    async def activate_llm_config(self, config: LLMConfig | None) -> tuple[str | None, str | None]:
        """Activate ``config`` without changing the session's current selection."""
        async with self._activation_lock:
            if config is None:
                if self._chat_session is not None:
                    await self._chat_session.suspend()
                return None, None
            if self._chat_session is None:
                agent = await asyncio.to_thread(self._build_chat_session, config=config)
                try:
                    keys = await asyncio.to_thread(agent.resolve_api_keys)
                except BaseException:
                    await agent.aclose()
                    raise
                if self.directory_notice:
                    agent.note_event(self.directory_notice)
                self._chat_session = agent
                return keys
            keys = await self._chat_session.activate_llm_profile(
                model=config.main.model,
                reasoning=config.main.effort,
                subagent_model=config.subagent.model,
                subagent_reasoning=config.subagent.effort,
                use_apply_patch=model_supports_apply_patch(config.main.model),
            )
            self._chat_session.set_fanout_concurrency(config.fanout_concurrency)
            return keys

    def note_event(self, description: str) -> None:
        """Append an app event to the chat session when LLM support is available."""
        if self._chat_session is not None:
            self._chat_session.note_event(description)

    async def reset_conversation(self) -> None:
        """Start a new conversation in the same analytical environment."""
        async with self._activation_lock:
            if self._chat_session is not None:
                await self._chat_session.reset_conversation()
            else:
                self._store.active_conversation.start_new([])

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

    async def resume_conversation(self, conversation_id: int | None) -> list[StoredTurn]:
        """Read history before committing a change of active conversation."""
        from tabulaflow.app.session_store import StoredConversation

        async with self._activation_lock:
            active = self._store.active_conversation
            if conversation_id is None or active.id == conversation_id:
                return active.list_turns()
            turns = StoredConversation(self._store, conversation_id).list_turns()
            self._store.select_conversation(conversation_id)
            previous, self._chat_session = self._chat_session, None
        if previous is not None:
            try:
                await previous.aclose()
            except Exception:
                logger.warning("Failed to release previous conversation", exc_info=True)
        return turns

    def list_turns(self) -> list[StoredTurn]:
        """Read the active conversation without activating a model or resolving outputs."""
        return self._store.active_conversation.list_turns()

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
        async with AsyncExitStack() as cleanup:
            if self._lock is not None:
                cleanup.callback(self._lock.release)
                cleanup.callback(discard_runtime, self._session_paths)
            cleanup.callback(self.output_store.close)
            cleanup.callback(self._store.close)
            cleanup.push_async_callback(self.registry.close_async)
            if self._chat_session is not None:
                await self._chat_session.aclose()


def _warm_connector_imports() -> None:
    """Load the connector stack away from the UI event loop."""
    import tabulaflow.data.sql  # noqa: F401
