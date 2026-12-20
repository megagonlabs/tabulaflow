from __future__ import annotations

import os
from pathlib import Path

import pandas as pd
import pytest

from tabulaflow.agents import ChatSession
from tabulaflow.core import ExecResult
from tabulaflow.data.registry import DataConnectorRegistry
from tabulaflow.output.store import OutputStore
from tabulaflow._paths import SessionPaths


@pytest.mark.skipif(os.name != "posix", reason="Shell jobs require POSIX")
async def test_session_files_keep_infrastructure_out_of_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    paths = SessionPaths(tmp_path / "analysis")
    async with ChatSession(
        registry=DataConnectorRegistry(),
        model="test",
        reasoning="medium",
        project_dir=Path.cwd(),
        session_dir=Path("analysis"),
    ) as chat:
        bash = chat._tools.bash
        assert bash is not None
        await bash.execute('echo note > "$SCRATCH/note.txt"; echo logged')
        await chat.output_store.add_fixed_artifact_source(
            "workspace", "duckdb", "SELECT 1 AS a", ExecResult(df=pd.DataFrame({"a": [1]}))
        )
        spill = next(paths.result_spill_dir.rglob("*.parquet"))
        sibling = paths.result_spill_dir / "other"
        sibling.touch()
        assert chat._tools.connect_data_source is None
        assert chat._trajectory_log_dir is None
    assert not spill.exists()
    assert sibling.exists()
    assert list(paths.scratch_dir.iterdir()) == [paths.scratch_dir / "note.txt"]
    assert "logged" in (paths.bash_logs_dir / "J1.log").read_text()


def test_trajectory_recording_requires_session_directory() -> None:
    with pytest.raises(ValueError, match="session_dir"):
        ChatSession(registry=DataConnectorRegistry(), model="test", reasoning="medium", record_trajectories=True)


async def test_connections_without_session_directory_and_caller_owned_store() -> None:
    with OutputStore() as store:
        async with ChatSession(
            registry=DataConnectorRegistry(),
            model="test",
            reasoning="medium",
            output_store=store,
            allow_new_connections=True,
        ) as chat:
            assert chat._tools.connect_data_source is not None
        assert store.list_results() == []


async def test_default_store_closed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    closed = []
    close = OutputStore.close

    def record_close(store: OutputStore) -> None:
        closed.append(store)
        close(store)

    monkeypatch.setattr(OutputStore, "close", record_close)
    async with ChatSession(registry=DataConnectorRegistry(), model="test", reasoning="medium") as chat:
        assert not closed
    await chat.aclose()
    assert closed == [chat.output_store]
