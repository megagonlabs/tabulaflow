"""Shared filesystem defaults and session layout."""

from dataclasses import dataclass
from pathlib import Path

DEFAULT_HOME_DIR = Path.home() / ".tabulaflow"


@dataclass(frozen=True)
class SessionPaths:
    """Locations within a session directory, independent of its lifecycle."""

    root: Path

    @property
    def session_lock_path(self) -> Path:
        return self.root / "session.lock"

    @property
    def session_db_path(self) -> Path:
        """Application state independent of the SQL workspace."""
        return self.root / "session.sqlite"

    @property
    def outputs_dir(self) -> Path:
        """Durable analytical outputs."""
        return self.root / "outputs"

    @property
    def result_spill_dir(self) -> Path:
        """Temporary storage for nonpersistent results."""
        return self.runtime_dir / "result_dataframes"

    @property
    def logs_dir(self) -> Path:
        """Directory for session logs."""
        return self.root / "logs"

    @property
    def trajectories_dir(self) -> Path:
        """Directory for agent trajectory records."""
        return self.logs_dir / "trajectories"

    @property
    def data_dir(self) -> Path:
        """Disposable DuckDB caches for connected files."""
        return self.runtime_dir / "data"

    @property
    def scratch_dir(self) -> Path:
        """Working files shared across runs of this session."""
        return self.root / "scratch"

    @property
    def workspace_db_path(self) -> Path:
        """Path to the writable workspace database."""
        return self.root / "workspace.duckdb"

    @property
    def runtime_dir(self) -> Path:
        """Disposable process files, never required to reopen the workspace."""
        return self.root / "runtime"

    @property
    def bash_logs_dir(self) -> Path:
        """Historical command output, independent of live shell jobs."""
        return self.logs_dir / "bash-jobs"


def prepare_session_dirs(paths: SessionPaths) -> None:
    """Create the private session root and agent scratch directory."""
    paths.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths.scratch_dir.mkdir(mode=0o700, exist_ok=True)
