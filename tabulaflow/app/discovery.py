"""Browse local conversations without opening a live session."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import logging
import sqlite3
from pathlib import Path

from filelock import lock_descriptor

from tabulaflow._paths import DEFAULT_HOME_DIR, SessionPaths


@dataclass(frozen=True)
class ConversationSummary:
    id: int
    title: str
    updated: datetime


@dataclass(frozen=True)
class SessionSummary:
    paths: SessionPaths
    working_dir: str
    sources: str
    updated: datetime
    active: int
    conversations: list[ConversationSummary]
    in_use: bool


def _in_use(location: SessionPaths) -> bool:
    try:
        with (location.root / "session.lock").open("rb") as lock:
            return not lock_descriptor(lock.fileno(), blocking=False)
    except FileNotFoundError:
        return False


def _summary(location: SessionPaths) -> SessionSummary | None:
    uri = location.session_db_path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
        db.execute("BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (3, 4):
            raise ValueError(f"Unsupported session version {version}")
        column = "working_dir" if version == 4 else "project_dir"
        row = db.execute(f"SELECT {column}, last_active_at, active_conversation_id FROM session").fetchone()
        if not row:
            raise ValueError("Missing session metadata")
        directory, updated, active = row
        sources = ", ".join(alias for (alias,) in db.execute("SELECT alias FROM data_sources ORDER BY id"))
        rows = db.execute("""
            WITH activity AS (
                SELECT conversation_id, min(id) AS first_id, max(started_at) AS updated
                FROM turns GROUP BY conversation_id
            )
            SELECT activity.conversation_id, updated, substr(CASE json_type(user_input)
                WHEN 'text' THEN json_extract(user_input, '$')
                ELSE (SELECT value FROM json_each(user_input) WHERE type='text' LIMIT 1)
            END, 1, 180) FROM activity JOIN turns ON turns.id=first_id
            ORDER BY updated DESC
        """)
        conversations = [
            ConversationSummary(key, " ".join((title or "").split()) or "Attachment", datetime.fromisoformat(when))
            for key, when, title in rows
        ]
        if not conversations and not sources:
            return None
        timestamp = datetime.fromisoformat(updated)
        return SessionSummary(
            location,
            directory or "",
            sources,
            timestamp,
            active,
            conversations or [ConversationSummary(active, "Open workspace", timestamp)],
            _in_use(location),
        )


def discover_sessions(*, home_dir: Path | None = None) -> list[SessionSummary]:
    """List sessions with saved turns or user sources, most recently active first."""
    sessions = []
    for root in ((home_dir or DEFAULT_HOME_DIR) / "sessions").glob("*"):
        location = SessionPaths(root)
        if root.is_symlink() or not location.session_db_path.is_file():
            continue
        try:
            if summary := _summary(location):
                sessions.append(summary)
        except (sqlite3.Error, ValueError, TypeError, OSError):
            logging.getLogger(__name__).debug("Skipping unreadable session %s", root.name, exc_info=True)
    return sorted(sessions, key=lambda item: item.updated, reverse=True)
