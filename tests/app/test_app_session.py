from __future__ import annotations
from collections.abc import AsyncIterator

from datetime import date
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pandas as pd
import pytest

from tabulaflow.app.paths import create_session_paths, session_paths_for_id
from tabulaflow.app import sample_data, session as session_module
from tabulaflow.agents.llm import ReasoningLevel
from tabulaflow.agents.message_store import MessageStore
from tabulaflow.app.config import LLMConfig, LLMRoleConfig, SubagentConfig
from tabulaflow.app.session import (
    AppSession,
    ResumeError,
    SessionInUseError,
    _app_connector_configs,
    _create_workspace_connector,
)
from tabulaflow.core import ExecResult
from tabulaflow.data.config import SQLConnectorConfig
from tabulaflow.data.sql import SQLConnector
from tabulaflow.output.resolver import ResolvedTableArtifact, UnavailableArtifact
from tabulaflow.output.specs import NumberParameter, OutputSpec, TableArtifactSpec

if TYPE_CHECKING:
    from tabulaflow.agents.chat import ChatSession


class _Workspace:
    global_id = "cli+workspace"

    def __init__(self) -> None:
        self.close_count = 0

    async def close_async(self) -> None:
        self.close_count += 1


async def test_workspace_relative_globs_follow_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    session_dir = tmp_path / "session"
    for directory in (project, session_dir):
        topic = directory / "topics" / "example" / "topic.yaml"
        topic.parent.mkdir(parents=True)
        topic.write_text(directory.name)

    monkeypatch.chdir(tmp_path)
    workspace = await _create_workspace_connector(session_dir / "workspace.duckdb")
    try:
        monkeypatch.chdir(project)
        result = await workspace.run_query_async("SELECT content FROM read_text('topics/*/topic.yaml')")
    finally:
        await workspace.close_async()

    assert result.error is None and result.df is not None
    assert result.df["content"].tolist() == ["project"]


async def test_workspace_uses_utc_for_timezone_aware_timestamps(tmp_path: Path) -> None:
    workspace = await _create_workspace_connector(tmp_path / "workspace.duckdb")
    timestamp = pd.Timestamp("1952-03-11T00:00:00Z")

    try:
        await workspace.write_dataframe_async(pd.DataFrame({"value": [timestamp]}), "events")
        result = await workspace.run_query_async(
            "SELECT value, CAST(value AS DATE) AS day, current_setting('TimeZone') AS timezone FROM events"
        )
    finally:
        await workspace.close_async()

    assert result.error is None and result.df is not None
    row = result.df.iloc[0]
    assert row["value"] == timestamp
    assert row["day"] == date(1952, 3, 11)
    assert row["timezone"] == "UTC"


def _llm_config(
    *,
    model: str = "test",
    reasoning: ReasoningLevel = "low",
    subagent_model: str = "test",
    subagent_reasoning: ReasoningLevel = "medium",
) -> LLMConfig:
    return LLMConfig(
        main=LLMRoleConfig(model=model, effort=reasoning),
        subagent=SubagentConfig(model=subagent_model, effort=subagent_reasoning),
    )


@pytest.fixture
async def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AppSession]:
    monkeypatch.chdir(tmp_path)
    app = await AppSession.create(
        llm_config=None, session_paths=create_session_paths(home_dir=tmp_path), working_dir=tmp_path
    )
    try:
        yield app
    finally:
        await app.close()


async def _activate_selected(session: AppSession) -> ChatSession:
    assert session.selected_llm_config is not None
    await session.activate_llm_config(session.selected_llm_config)
    agent = session.active_chat_session
    assert agent is not None
    return agent


async def test_app_session_owns_runtime_creation_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = session_paths_for_id("test-session", home_dir=tmp_path)
    workspace = _Workspace()
    created_paths: list[Path] = []
    sample_sessions: list[AppSession] = []

    async def create_workspace(path: Path, config: SQLConnectorConfig) -> SQLConnector:
        created_paths.append(path)
        assert config.schema_cache_mode == "off"
        assert config.sql_query_cache_mode == "off"
        return cast(SQLConnector, workspace)

    async def connect_sample(session: AppSession) -> bool:
        sample_sessions.append(session)
        return True

    monkeypatch.setattr(session_module, "_warm_connector_imports", lambda: None)
    monkeypatch.setattr(session_module, "_create_workspace_connector", create_workspace)
    monkeypatch.setattr(sample_data, "autoconnect_sample", connect_sample)

    session = await AppSession.create(llm_config=None, session_paths=paths, working_dir=tmp_path)

    assert created_paths == [paths.workspace_db_path]
    assert session.registry.list_aliases() == ["workspace"]
    assert sample_sessions == [session]
    assert paths.scratch_dir.is_dir()

    paths.scratch_dir.joinpath("intermediate.parquet").write_text("scratch")
    assert not paths.runtime_dir.exists()
    paths.data_dir.mkdir(parents=True)
    paths.data_dir.joinpath("sales.duckdb").write_text("cache")
    paths.workspace_db_path.write_text("workspace")
    paths.logs_dir.mkdir()
    paths.logs_dir.joinpath("cli.log").write_text("log")
    paths.trajectories_dir.mkdir()
    paths.trajectories_dir.joinpath("trajectory.md").write_text("trajectory")

    await session.close()
    await session.close()

    assert workspace.close_count == 1
    assert not paths.runtime_dir.exists()
    assert paths.scratch_dir.joinpath("intermediate.parquet").read_text() == "scratch"
    assert not paths.data_dir.exists()
    assert paths.workspace_db_path.read_text() == "workspace"
    assert (paths.logs_dir / "cli.log").read_text() == "log"
    assert paths.trajectories_dir.joinpath("trajectory.md").read_text() == "trajectory"


async def test_reopen_workspace_after_process_exit(tmp_path: Path) -> None:
    paths = create_session_paths(home_dir=tmp_path)
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import asyncio, os, sys
from pathlib import Path
from tabulaflow.app.session import AppSession
from tabulaflow._paths import SessionPaths
from tabulaflow.agents.message_store import MessageStore

async def main():
    paths = SessionPaths(Path(sys.argv[1]))
    session = await AppSession.create(llm_config=None, session_paths=paths, working_dir=Path.cwd())
    db = session.registry.get_connected('workspace')
    file = paths.scratch_dir / 'numbers.csv'
    file.write_text('n\\n42\\n')
    assert not (await db.run_query_async('CREATE TABLE numbers AS SELECT 1 AS n')).error
    assert not (await db.run_query_async(f"CREATE VIEW extra AS SELECT * FROM read_csv_auto('{file}')")).error
    assert await MessageStore(db).add(kind='user_prompt', content='original') == 'M1'
    from tabulaflow.output.specs import OutputSpec, TableArtifactSpec
    for value in (1, 2):
        if value == 2:
            await session.reset_conversation()
        query = f'SELECT {value} AS n'
        source = await session.output_store.add_fixed_artifact_source('workspace', 'duckdb', query, await db.run_query_async(query))
        output = session.output_store.add_output(OutputSpec(sources=[source], artifacts=[TableArtifactSpec(id='table', source_id=source.id)]))
        history = session._store.active_conversation
        history.finish_turn(history.start_turn(query), [], status='completed', answer=str(value), output_id=output.id, usage=None)
        history.start_turn('unfinished')

asyncio.run(main())
os._exit(0)
""",
            str(paths.root),
        ],
        check=True,
    )
    session = await AppSession.open(llm_config=None, session_paths=paths)
    try:
        assert session.working_dir == Path.cwd().resolve()
        assert session.active_chat_session is None
        assert session._store is not None
        for value in (2, 1):
            if value == 1:
                session._store.select_conversation(1)
            completed, stopped = session.list_turns()
            assert stopped.status == "interrupted"
            assert completed.answer == str(value) and completed.output_id is not None
            spec = session.output_store.get_output(completed.output_id)
            artifact = (await session.turn_output(spec).resolve()).artifacts[0]
            assert isinstance(artifact, ResolvedTableArtifact)
            assert artifact.result.df is not None
            assert artifact.result.df.iat[0, 0] == value
        assert session.registry.list_aliases() == ["workspace"]
        db = session.registry.get_connected("workspace")
        assert isinstance(db, SQLConnector)
        result = await db.run_query_async("SELECT numbers.n + extra.n FROM numbers, extra")
        assert result.df is not None and result.df.iat[0, 0] == 43
        assert await MessageStore(db).add(kind="user_prompt", content="next") == "M2"
        result = await db.run_query_async("SELECT content FROM _internal.messages ORDER BY message_id")
        assert result.df is not None and result.df.content.tolist() == ["original", "next"]
    finally:
        await session.close()


@pytest.mark.skipif(os.name != "posix", reason="Shell jobs require POSIX")
async def test_reopen_preserves_shell_files_and_logs(tmp_path: Path) -> None:
    paths = create_session_paths(home_dir=tmp_path)
    config = _llm_config()
    session = await AppSession.create(llm_config=config, session_paths=paths, working_dir=Path.cwd())
    try:
        bash = (await _activate_selected(session))._tools.bash
        assert bash is not None
        await bash.execute('echo hello > "$SCRATCH/note.txt"; echo original')
    finally:
        await session.close()
    paths.runtime_dir.mkdir()
    stale = paths.runtime_dir / "stale"
    stale.touch()
    reopened = await AppSession.open(llm_config=config, session_paths=paths)
    try:
        assert not stale.exists()
        bash = (await _activate_selected(reopened))._tools.bash
        assert bash is not None
        assert "hello" in await bash.execute('cat "$SCRATCH/note.txt"')
        assert "original" in (paths.bash_logs_dir / "J1.log").read_text()
        assert "hello" in (paths.bash_logs_dir / "J2.log").read_text()
    finally:
        await reopened.close()


async def test_missing_directory_fallback_is_temporary(tmp_path: Path) -> None:
    paths = create_session_paths(home_dir=tmp_path)
    saved = tmp_path / "saved"
    saved.mkdir()
    session = await AppSession.create(llm_config=None, session_paths=paths, working_dir=saved)
    await session.close()
    original = Path.cwd()
    moved = saved.rename(tmp_path / "moved")
    resumed = await AppSession.open(llm_config=None, session_paths=paths, launch_dir=tmp_path)
    try:
        assert resumed.working_dir == tmp_path.resolve()
        assert resumed.directory_notice and str(saved) in resumed.directory_notice
        assert Path.cwd() == original
    finally:
        await resumed.close()
    moved.rename(saved)
    reopened = await AppSession.open(llm_config=None, session_paths=paths)
    try:
        assert reopened.working_dir == saved.resolve()
        assert reopened.directory_notice is None
        assert Path.cwd() == original
    finally:
        await reopened.close()


async def test_exclusive_session_and_failed_open(tmp_path: Path) -> None:
    paths = create_session_paths(home_dir=tmp_path)
    session = await AppSession.create(llm_config=None, session_paths=paths, working_dir=tmp_path)
    try:
        paths.runtime_dir.mkdir(exist_ok=True)
        marker = paths.runtime_dir / "live"
        marker.touch()
        with pytest.raises(SessionInUseError, match="already open"):
            await AppSession.open(llm_config=None, session_paths=paths)
        assert marker.exists()
    finally:
        await session.close()
    backup = paths.outputs_dir.rename(paths.root / "backup")
    with pytest.raises(ResumeError, match="missing"):
        await AppSession.open(llm_config=None, session_paths=paths)
    assert not paths.outputs_dir.exists()
    backup.rename(paths.outputs_dir)
    reopened = await AppSession.open(llm_config=None, session_paths=paths)
    await reopened.close()


async def test_workspace_never_replaces_existing_work(tmp_path: Path) -> None:
    paths = create_session_paths(home_dir=tmp_path)
    paths.scratch_dir.mkdir()
    marker = paths.scratch_dir / "script.py"
    marker.write_text("original")
    with pytest.raises(ResumeError, match="missing"):
        await AppSession.open(llm_config=None, session_paths=paths)
    assert not paths.workspace_db_path.exists()
    paths.workspace_db_path.write_text("invalid database")
    with pytest.raises(FileExistsError):
        await AppSession.create(llm_config=None, session_paths=paths, working_dir=tmp_path)
    with pytest.raises(Exception, match="not a valid DuckDB|not a valid database"):
        await AppSession.open(llm_config=None, session_paths=paths)
    assert marker.read_text() == "original"
    assert paths.workspace_db_path.read_text() == "invalid database"


def test_app_disables_persistent_caches_regardless_of_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TABULAFLOW_SCHEMA_CACHE_MODE", "read_write")
    monkeypatch.setenv("TABULAFLOW_SQL_QUERY_CACHE_MODE", "read_write")

    configs = _app_connector_configs()

    assert configs.sql.schema_cache_mode == "off"
    assert configs.sql.sql_query_cache_mode == "off"
    assert configs.neo4j.schema_cache_mode == "off"


def test_app_can_explicitly_enable_schema_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TABULAFLOW_SCHEMA_CACHE_MODE", "refresh")
    monkeypatch.setenv("TABULAFLOW_SQL_QUERY_CACHE_MODE", "read_write")

    configs = _app_connector_configs(enable_schema_cache=True)

    assert configs.sql.schema_cache_mode == "read_write"
    assert configs.sql.sql_query_cache_mode == "off"
    assert configs.neo4j.schema_cache_mode == "read_write"


async def test_turn_output_resolves_without_llm(session: AppSession) -> None:
    df = pd.DataFrame({"value": [42]})
    source = await session.output_store.add_fixed_artifact_source(
        "workspace", "duckdb", "SELECT 42 AS value", ExecResult(df=df)
    )
    output = OutputSpec(sources=[source], artifacts=[TableArtifactSpec(id="table", source_id=source.id)])

    resolved = await session.turn_output(output).resolve()

    artifact = resolved.artifacts[0]
    assert isinstance(artifact, ResolvedTableArtifact)
    pd.testing.assert_frame_equal(artifact.result.df, df)


async def test_turn_only_queries_for_explicit_selections(session: AppSession) -> None:
    parameter = NumberParameter(id="n", label="Value", min=0, max=10, step=1, default=1)
    source = session.output_store.add_parameterized_artifact_source("workspace", [parameter], "SELECT {{ n }} AS n")
    output = OutputSpec(
        parameters=[parameter], sources=[source], artifacts=[TableArtifactSpec(id="table", source_id=source.id)]
    )
    turn = session.turn_output(output)
    assert isinstance((await turn.resolve()).artifacts[0], UnavailableArtifact)
    assert isinstance((await turn.resolve({})).artifacts[0], UnavailableArtifact)
    original = (await turn.resolve({"n": 1})).artifacts[0]
    explored = (await turn.resolve({"n": 2})).artifacts[0]
    assert isinstance(original, ResolvedTableArtifact)
    assert isinstance(explored, ResolvedTableArtifact)
    assert original.result.metadata.id != explored.result.metadata.id
    await session.disconnect_source("workspace")
    reopened = session.turn_output(output)
    default = (await reopened.resolve()).artifacts[0]
    revisited = (await reopened.resolve({"n": 2})).artifacts[0]
    assert isinstance(default, ResolvedTableArtifact)
    assert isinstance(revisited, ResolvedTableArtifact)
    assert default.result.metadata.id == original.result.metadata.id
    assert revisited.result.metadata.id == explored.result.metadata.id
    missing = (await reopened.resolve({"n": 3})).artifacts[0]
    assert isinstance(missing, UnavailableArtifact)
    assert "workspace" in missing.reason


async def test_reset_conversation_preserves_session_environment(session: AppSession) -> None:
    session.select_llm_config(_llm_config())
    agent = await _activate_selected(session)
    initial_history = list(agent._context_messages)
    output_store = session.output_store
    agent.note_event("old conversation detail")

    await session.reset_conversation()

    assert session.active_chat_session is agent
    assert len(agent._context_messages) == len(initial_history)
    reset_part: Any = agent._context_messages[0].parts[0]
    initial_part: Any = initial_history[0].parts[0]
    assert reset_part.content == initial_part.content
    assert agent.output_store is output_store
    assert agent._registry is session.registry


async def test_session_starts_with_unverified_llm_config(session: AppSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    session.select_llm_config(
        _llm_config(
            model="anthropic:claude-sonnet-4-5-20250929",
            reasoning="medium",
            subagent_model="anthropic:claude-haiku-4-5-20251001",
            subagent_reasoning="medium",
        )
    )

    assert session.active_chat_session is None
    assert session.selected_llm_config is not None
    assert session.selected_llm_config.main.model == "anthropic:claude-sonnet-4-5-20250929"
    assert "workspace" in session.registry.list_aliases()
    session.note_event("ignored without an LLM")

    with pytest.raises(Exception, match="ANTHROPIC_API_KEY"):
        await _activate_selected(session)
    assert session.active_chat_session is None


async def test_initial_activation_requires_subagent_provider(
    session: AppSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    session.select_llm_config(
        _llm_config(
            model="test",
            subagent_model="anthropic:claude-haiku-4-5-20251001",
        )
    )

    with pytest.raises(Exception, match="ANTHROPIC_API_KEY"):
        await _activate_selected(session)
    assert session.active_chat_session is None


def test_session_starts_without_llm_config(session: AppSession) -> None:
    assert session.selected_llm_config is None
    assert session.active_chat_session is None


async def test_llm_off_keeps_initialized_agent_dormant(session: AppSession) -> None:
    config = _llm_config()
    session.select_llm_config(config)
    agent = await _activate_selected(session)

    session.select_llm_config(None)

    assert session.selected_llm_config is None
    assert session.active_chat_session is None
    session.select_llm_config(config)
    assert session.active_chat_session is agent


async def test_unverified_session_can_select_and_then_build_valid_llm(
    session: AppSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    session.select_llm_config(
        _llm_config(
            model="anthropic:claude-sonnet-4-5-20250929",
            reasoning="medium",
            subagent_model="anthropic:claude-haiku-4-5-20251001",
            subagent_reasoning="medium",
        )
    )

    session.select_llm_config(_llm_config())
    await session.activate_llm_config(_llm_config())

    assert session.selected_llm_config == _llm_config()
    assert session.active_chat_session is not None


async def test_selecting_unusable_llm_config_defers_error_until_agent_build(
    session: AppSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    session.select_llm_config(_llm_config())
    old_agent = await _activate_selected(session)
    old_model = old_agent.model

    selected_llm_config = _llm_config(
        model="anthropic:claude-sonnet-4-5-20250929",
        reasoning="medium",
        subagent_model="anthropic:claude-haiku-4-5-20251001",
        subagent_reasoning="medium",
    )
    session.select_llm_config(selected_llm_config)
    with pytest.raises(Exception, match="ANTHROPIC_API_KEY"):
        await session.activate_llm_config(selected_llm_config)
    assert session.selected_llm_config == selected_llm_config
    assert session.active_chat_session is None
    assert old_agent.model == old_model
    session.select_llm_config(_llm_config())
    assert session.active_chat_session is old_agent


async def test_switching_llm_config_preserves_live_chat_session_state(
    session: AppSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test123456789ab4x")
    session.select_llm_config(
        _llm_config(
            model="openai:gpt-5",
            reasoning="medium",
            subagent_model="openai:gpt-5-mini",
            subagent_reasoning="low",
        )
    )
    agent = await _activate_selected(session)
    agent.note_event("remember this")
    message_history = agent._context_messages
    output_store = session.output_store

    selected_llm_config = _llm_config(
        model="openai:gpt-5.4-mini",
        reasoning="high",
        subagent_model="openai:gpt-5-mini",
        subagent_reasoning="medium",
    )
    session.select_llm_config(selected_llm_config)
    await session.activate_llm_config(selected_llm_config)

    assert session.active_chat_session is agent
    assert agent.resolve_api_keys()[0] == "sk-test123456789ab4x"
    assert agent._context_messages is message_history
    assert agent.output_store is output_store
