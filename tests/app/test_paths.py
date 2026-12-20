from __future__ import annotations

import os
from pathlib import Path
import re

import pytest

from tabulaflow.app.paths import create_session_paths, session_paths_for_id, generate_session_id
from tabulaflow.app import paths as app_paths
from tabulaflow.app.pane.paths import ensure_pane_dir


def test_generate_session_id_is_short_lowercase_base36() -> None:
    assert re.fullmatch(r"[0-9a-z]{6}", generate_session_id())


def test_create_session_paths_retries_id_collision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = iter(("k3x9qe", "p07mzt"))
    monkeypatch.setattr(app_paths, "generate_session_id", lambda: next(ids))
    home_dir = tmp_path / ".tabulaflow"
    existing = session_paths_for_id("k3x9qe", home_dir=home_dir).root
    existing.mkdir(parents=True)

    paths = create_session_paths(home_dir=home_dir)

    assert paths.root.name == "p07mzt"
    assert paths.root.is_dir()


def test_session_paths_are_derived_from_app_and_session(tmp_path: Path) -> None:
    paths = session_paths_for_id("sess-123", home_dir=tmp_path)
    assert paths.root.name == "sess-123"
    assert paths.root == tmp_path / "sessions" / "sess-123"
    assert paths.logs_dir == paths.root / "logs"
    assert paths.trajectories_dir == paths.logs_dir / "trajectories"
    assert paths.data_dir == paths.runtime_dir / "data"
    assert paths.scratch_dir == paths.root / "scratch"
    assert paths.workspace_db_path == paths.root / "workspace.duckdb"
    assert paths.runtime_dir == paths.root / "runtime"
    assert paths.result_spill_dir == paths.runtime_dir / "result_dataframes"
    assert paths.bash_logs_dir == paths.logs_dir / "bash-jobs"
    assert paths.outputs_dir == paths.root / "outputs"
    assert not paths.root.exists()


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX directory permissions only")
def test_ensure_pane_dir_locks_to_0700(tmp_path: Path) -> None:
    pane_dir = tmp_path / "tabulaflow-test" / "sess-1"
    returned = ensure_pane_dir(pane_dir)
    assert returned == pane_dir
    assert pane_dir.is_dir()
    assert pane_dir.stat().st_mode & 0o777 == 0o700
    assert pane_dir.parent.stat().st_mode & 0o777 == 0o700
