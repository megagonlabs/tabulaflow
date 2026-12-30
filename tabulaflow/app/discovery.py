"""Browse local conversations without opening a live session."""

from dataclasses import dataclass
import logging
import sqlite3
from pathlib import Path

from filelock import lock_descriptor

from tabulaflow._paths import DEFAULT_HOME_DIR, SessionPaths
from tabulaflow.app.session_store import SessionStore, SessionSummary


@dataclass(frozen=True)
class DiscoveredSession:
    paths: SessionPaths
    summary: SessionSummary
    in_use: bool


def _in_use(location: SessionPaths) -> bool:
    try:
        with location.session_lock_path.open("rb") as lock:
            return not lock_descriptor(lock.fileno(), blocking=False)
    except FileNotFoundError:
        return False


def discover_sessions(*, home_dir: Path | None = None) -> list[DiscoveredSession]:
    """List sessions with saved turns or user sources, most recently active first."""
    sessions = []
    for root in ((home_dir or DEFAULT_HOME_DIR) / "sessions").glob("*"):
        location = SessionPaths(root)
        if root.is_symlink() or not location.session_db_path.is_file():
            continue
        try:
            summary = SessionStore.read_summary(location.session_db_path)
            if summary.conversations or summary.sources:
                sessions.append(DiscoveredSession(location, summary, _in_use(location)))
        except (sqlite3.Error, ValueError, TypeError, OSError):
            logging.getLogger(__name__).debug("Skipping unreadable session %s", root.name, exc_info=True)
    return sorted(sessions, key=lambda item: item.summary.updated, reverse=True)
