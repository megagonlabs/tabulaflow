"""SQLite-backed application session state."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from threading import Lock
from typing import TYPE_CHECKING, Literal, Self

from pydantic import TypeAdapter

from tabulaflow.data.source import SavedSource

if TYPE_CHECKING:
    from pydantic_ai.messages import ModelMessage
    from tabulaflow.agents.chat.history import ConversationState
    from tabulaflow.agents.chat.input import ChatInput
    from tabulaflow.agents.trace import Usage

_SAVED_SOURCE: TypeAdapter[SavedSource] = TypeAdapter(SavedSource)
_SCHEMA_VERSION = 2
_SOURCES = """
CREATE TABLE data_sources (
    id INTEGER PRIMARY KEY,
    alias TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL CHECK (json_valid(source))
);
"""
_HISTORY = """
CREATE TABLE turns (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'interrupted', 'failed')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    user_input TEXT NOT NULL CHECK (json_valid(user_input)),
    answer TEXT,
    output_id TEXT,
    usage TEXT CHECK (usage IS NULL OR json_valid(usage)),
    error TEXT,
    CHECK ((status = 'running') = (finished_at IS NULL))
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY,
    turn_id INTEGER REFERENCES turns(id),
    payload TEXT NOT NULL CHECK (json_valid(payload))
);
CREATE TABLE session (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    checkpoint_message_id INTEGER REFERENCES messages(id),
    checkpoint TEXT CHECK (checkpoint IS NULL OR json_valid(checkpoint)),
    CHECK ((checkpoint_message_id IS NULL) = (checkpoint IS NULL))
);
INSERT INTO session(id) VALUES (1);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class StoredTurn:
    id: int
    status: Literal["running", "completed", "failed", "interrupted"]
    started_at: str
    finished_at: str | None
    user_input: ChatInput
    answer: str | None
    output_id: str | None
    usage: Usage | None
    error: str | None


class SessionStore:
    """Application state independent of live workspace connections."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._lock = Lock()

    @classmethod
    def create(cls, path: Path) -> Self:
        """Reserve a new private database without replacing existing state."""
        path.touch(mode=0o600, exist_ok=False)
        return cls._connect(path, create=True)

    @classmethod
    def open(cls, path: Path) -> Self:
        """Open an existing session and upgrade supported older schemas atomically."""
        if not path.is_file():
            raise FileNotFoundError(path)
        return cls._connect(path, create=False)

    @classmethod
    def _connect(cls, path: Path, *, create: bool) -> Self:
        db = sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, check_same_thread=False)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not create:
                if version not in (1, _SCHEMA_VERSION):
                    raise ValueError(f"Unsupported session version {version}; expected {_SCHEMA_VERSION}")
                db.execute("SELECT id, alias, source FROM data_sources LIMIT 0")
            if create or version == 1:
                schema = _SOURCES + _HISTORY if create else _HISTORY
                db.executescript(f"BEGIN;\n{schema}\nPRAGMA user_version = {_SCHEMA_VERSION};\nCOMMIT;")
            if db.execute("SELECT checkpoint_message_id, checkpoint FROM session WHERE id=1").fetchone() is None:
                raise ValueError("Missing session state")
            return cls(db)
        except BaseException:
            db.close()
            raise

    def list_registrations(self) -> dict[str, SavedSource]:
        """Decode saved registrations without connecting to any sources."""
        with self._lock:
            return {
                alias: _SAVED_SOURCE.validate_json(document)
                for alias, document in self._db.execute("SELECT alias, source FROM data_sources ORDER BY id")
            }

    def add_registration(self, alias: str, source: SavedSource) -> None:
        """Commit a newly connected source before publishing it."""
        with self._lock, self._db:
            self._db.execute("INSERT INTO data_sources(alias, source) VALUES (?, ?)", (alias, source.model_dump_json()))

    def remove_registration(self, alias: str) -> None:
        """Forget an explicitly disconnected source."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM data_sources WHERE alias = ?", (alias,))

    def has_turns(self) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM turns LIMIT 1").fetchone() is not None

    def list_turns(self) -> list[StoredTurn]:
        """Read user-facing history without loading model messages or outputs."""
        from tabulaflow.agents.chat.history import decode_input
        from tabulaflow.agents.trace import Usage

        with self._lock:
            rows = self._db.execute(
                "SELECT id, status, started_at, finished_at, user_input, answer, output_id, usage, error FROM turns ORDER BY id"
            ).fetchall()
        return [
            StoredTurn(
                id,
                status,
                start,
                end,
                decode_input(question),
                answer,
                output,
                Usage.model_validate_json(usage) if usage else None,
                error,
            )
            for id, status, start, end, question, answer, output, usage, error in rows
        ]

    def load_conversation(self) -> ConversationState | None:
        """Restore the transcript and exact compacted context plus its subsequent messages."""
        from tabulaflow.agents.chat.history import ConversationState, decode_messages
        from tabulaflow.agents.trace import Usage

        with self._lock:
            boundary, checkpoint = self._db.execute("SELECT checkpoint_message_id, checkpoint FROM session").fetchone()
            rows = self._db.execute("SELECT id, payload FROM messages ORDER BY id").fetchall()
            last = self._db.execute("SELECT usage FROM turns ORDER BY id DESC LIMIT 1").fetchone()
        if not rows and last is None and boundary is None:
            return None
        transcript = decode_messages("[" + ",".join(payload for _, payload in rows) + "]")
        if boundary is None:
            context = transcript.copy()
        else:
            offset = next((i for i, (key, _) in enumerate(rows, 1) if key == boundary), None)
            if offset is None:
                raise ValueError("Missing checkpoint boundary")
            context = decode_messages(checkpoint) + transcript[offset:]
        return ConversationState(transcript, context, Usage.model_validate_json(last[0]) if last and last[0] else None)

    def _append(self, messages: list[ModelMessage], turn_id: int | None = None) -> None:
        from tabulaflow.agents.chat.history import encode_messages

        self._db.execute(
            "INSERT INTO messages(turn_id, payload) SELECT ?, value FROM json_each(?) ORDER BY key",
            (turn_id, encode_messages(messages)),
        )

    def append_event(self, message: ModelMessage) -> None:
        with self._lock, self._db:
            self._append([message])

    def reset_history(self, initial: list[ModelMessage]) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE session SET checkpoint_message_id=NULL, checkpoint=NULL")
            self._db.execute("DELETE FROM messages")
            self._db.execute("DELETE FROM turns")
            self._append(initial)

    def save_checkpoint(self, messages: list[ModelMessage], context: list[ModelMessage]) -> None:
        with self._lock, self._db:
            self._append(messages)
            self._checkpoint(context)

    def _checkpoint(self, context: list[ModelMessage]) -> None:
        from tabulaflow.agents.chat.history import encode_messages

        self._db.execute(
            "UPDATE session SET checkpoint_message_id=(SELECT max(id) FROM messages), checkpoint=?",
            (encode_messages(context),),
        )

    def start_turn(self, question: ChatInput) -> int:
        from tabulaflow.agents.chat.history import encode_input

        with self._lock, self._db:
            cursor = self._db.execute(
                "INSERT INTO turns(status, started_at, user_input) VALUES ('running', ?, ?)",
                (_now(), encode_input(question)),
            )
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    def finish_turn(
        self,
        turn_id: int,
        messages: list[ModelMessage],
        *,
        status: Literal["completed", "failed", "interrupted"],
        usage: Usage | None,
        checkpoint: list[ModelMessage] | None = None,
        answer: str | None = None,
        output_id: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE turns SET status=?, finished_at=?, answer=?, output_id=?, usage=?, error=? "
                "WHERE id=? AND status='running'",
                (status, _now(), answer, output_id, usage.model_dump_json() if usage else None, error, turn_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("Turn is not running")
            self._append(messages, turn_id)
            if checkpoint is not None:
                self._checkpoint(checkpoint)

    def close(self) -> None:
        """Release the session database."""
        with self._lock:
            self._db.close()
