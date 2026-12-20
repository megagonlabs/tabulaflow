"""Filesystem layout for CLI sessions."""

from __future__ import annotations

from pathlib import Path
import secrets
import string

from tabulaflow._paths import DEFAULT_HOME_DIR, SessionPaths

_SESSION_ID_ALPHABET = string.digits + string.ascii_lowercase
_SESSION_ID_LENGTH = 6


def generate_session_id() -> str:
    """Create a collision-resistant session identifier."""
    return "".join(secrets.choice(_SESSION_ID_ALPHABET) for _ in range(_SESSION_ID_LENGTH))


def history_path() -> Path:
    """Return the CLI input history shared by all sessions."""
    return DEFAULT_HOME_DIR / "history.jsonl"


def session_paths_for_id(session_id: str, *, home_dir: Path | None = None) -> SessionPaths:
    """Locate a CLI session without creating it."""
    if not session_id or session_id in {".", ".."} or Path(session_id).name != session_id:
        raise ValueError("Expected a single session directory name")
    return SessionPaths((home_dir or DEFAULT_HOME_DIR) / "sessions" / session_id)


def create_session_paths(*, home_dir: Path | None = None) -> SessionPaths:
    """Atomically reserve a private directory for a new CLI session."""
    while True:
        paths = session_paths_for_id(generate_session_id(), home_dir=home_dir)
        try:
            paths.root.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            continue
        return paths
