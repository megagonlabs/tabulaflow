"""SQLite-backed application session state."""

from __future__ import annotations

from contextlib import closing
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
_SCHEMA_VERSION = 4
_SOURCES = """
CREATE TABLE data_sources (
    id INTEGER PRIMARY KEY,
    alias TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL CHECK (json_valid(source))
);
"""
_HISTORY = """
CREATE TABLE conversations (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    checkpoint_message_id INTEGER REFERENCES messages(id),
    checkpoint TEXT CHECK (checkpoint IS NULL OR json_valid(checkpoint)),
    CHECK ((checkpoint_message_id IS NULL) = (checkpoint IS NULL))
);
CREATE TABLE session (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    active_conversation_id INTEGER NOT NULL REFERENCES conversations(id)
);
CREATE TABLE turns (
    id INTEGER PRIMARY KEY,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id),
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
    conversation_id INTEGER NOT NULL REFERENCES conversations(id),
    turn_id INTEGER REFERENCES turns(id),
    payload TEXT NOT NULL CHECK (json_valid(payload))
);
CREATE INDEX turns_by_conversation ON turns(conversation_id);
CREATE INDEX messages_by_conversation ON messages(conversation_id);
INSERT INTO conversations(id, created_at) VALUES (1, strftime('%Y-%m-%dT%H:%M:%fZ','now'));
INSERT INTO session VALUES (1, 1);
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


@dataclass(frozen=True)
class ConversationSummary:
    id: int
    title: str
    updated: datetime


@dataclass(frozen=True)
class SessionSummary:
    working_dir: str
    sources: tuple[str, ...]
    updated: datetime
    active: int
    conversations: list[ConversationSummary]


class SessionStore:
    """Application state independent of live workspace connections."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._lock = Lock()

    @staticmethod
    def read_summary(path: Path) -> SessionSummary:
        """Read picker metadata without migrating or recovering the session."""
        uri = path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
            db.execute("BEGIN")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (3, _SCHEMA_VERSION):
                raise ValueError(f"Unsupported session version {version}")
            column = "project_dir" if version == 3 else "working_dir"
            row = db.execute(f"SELECT {column}, last_active_at, active_conversation_id FROM session").fetchone()
            if not row:
                raise ValueError("Missing session metadata")
            directory, updated, active = row
            sources = tuple(alias for (alias,) in db.execute("SELECT alias FROM data_sources ORDER BY id"))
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
            return SessionSummary(directory or "", sources, datetime.fromisoformat(updated), active, conversations)

    @classmethod
    def create(cls, path: Path, *, working_dir: Path | None = None) -> Self:
        """Reserve a new private database without replacing existing state."""
        path.touch(mode=0o600, exist_ok=False)
        return cls._connect(path, create=True, working_dir=working_dir)

    @classmethod
    def open(cls, path: Path) -> Self:
        """Open an existing session and upgrade supported older schemas atomically."""
        if not path.is_file():
            raise FileNotFoundError(path)
        return cls._connect(path, create=False)

    @classmethod
    def _connect(cls, path: Path, *, create: bool, working_dir: Path | None = None) -> Self:
        db = sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, check_same_thread=False)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not create:
                if version not in (1, 2, 3, _SCHEMA_VERSION):
                    raise ValueError(f"Unsupported session version {version}; expected {_SCHEMA_VERSION}")
                db.execute("SELECT id, alias, source FROM data_sources LIMIT 0")
            if version == 3:
                with db:
                    db.execute("BEGIN")
                    db.execute("ALTER TABLE session RENAME COLUMN project_dir TO working_dir")
                    db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            elif version < 3:
                schema = (_SOURCES if create else "") + (_HISTORY if version < 2 else "")
                db.executescript(f"BEGIN;\n{schema}")
                with db:
                    db.execute("ALTER TABLE session ADD COLUMN working_dir TEXT")
                    db.execute("ALTER TABLE session ADD COLUMN created_at TEXT")
                    db.execute("ALTER TABLE session ADD COLUMN last_active_at TEXT")
                    db.execute(
                        "UPDATE session SET working_dir=?, created_at=(SELECT min(created_at) FROM conversations), "
                        "last_active_at=coalesce((SELECT max(started_at) FROM turns), ?)",
                        (str(working_dir.resolve()) if working_dir is not None else None, _now()),
                    )
                    db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            active = db.execute(
                "SELECT 1 FROM session s JOIN conversations c ON c.id=s.active_conversation_id WHERE s.id=1"
            ).fetchone()
            if active is None:
                raise ValueError("Missing session state")
            return cls(db)
        except BaseException:
            db.close()
            raise

    @property
    def working_dir(self) -> Path | None:
        """Saved working directory, if recorded."""
        with self._lock:
            (directory,) = self._db.execute("SELECT working_dir FROM session").fetchone()
        return Path(directory) if directory else None

    def recover(self) -> None:
        """Interrupt abandoned turns only after the caller has exclusive ownership."""
        with self._lock, self._db:
            now = _now()
            self._db.execute("UPDATE turns SET status='interrupted', finished_at=? WHERE status='running'", (now,))
            self._db.execute("UPDATE session SET last_active_at=?", (now,))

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

    @property
    def active_conversation(self) -> StoredConversation:
        with self._lock:
            (key,) = self._db.execute("SELECT active_conversation_id FROM session").fetchone()
        return StoredConversation(self, key)

    def select_conversation(self, conversation_id: int) -> StoredConversation:
        """Select the conversation to restore on the next chat activation."""
        with self._lock, self._db:
            self._db.execute("UPDATE session SET active_conversation_id=?, last_active_at=?", (conversation_id, _now()))
        return StoredConversation(self, conversation_id)

    def close(self) -> None:
        """Release the session database."""
        with self._lock:
            self._db.close()


@dataclass(frozen=True)
class StoredConversation:
    """History bound to one conversation, independent of which one is active."""

    _store: SessionStore
    id: int

    @property
    def _db(self) -> sqlite3.Connection:
        return self._store._db

    def start_new(self, initial: list[ModelMessage]) -> StoredConversation:
        """Create, seed and select a fresh conversation in one transaction."""
        with self._store._lock, self._db:
            cursor = self._db.execute("INSERT INTO conversations(created_at) VALUES (?)", (_now(),))
            assert cursor.lastrowid is not None
            new = StoredConversation(self._store, cursor.lastrowid)
            new._append(initial)
            self._db.execute("UPDATE session SET active_conversation_id=?, last_active_at=?", (new.id, _now()))
        return new

    def list_turns(self) -> list[StoredTurn]:
        """Read user-facing history without loading model messages or outputs."""
        from tabulaflow.agents.chat.history import decode_input
        from tabulaflow.agents.trace import Usage

        with self._store._lock:
            rows = self._db.execute(
                "SELECT id, status, started_at, finished_at, user_input, answer, output_id, usage, error FROM turns WHERE conversation_id=? ORDER BY id",
                (self.id,),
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

        with self._store._lock:
            boundary, checkpoint = self._db.execute(
                "SELECT checkpoint_message_id, checkpoint FROM conversations WHERE id=?", (self.id,)
            ).fetchone()
            rows = self._db.execute(
                "SELECT id, payload FROM messages WHERE conversation_id=? ORDER BY id", (self.id,)
            ).fetchall()
            last = self._db.execute(
                "SELECT usage FROM turns WHERE conversation_id=? ORDER BY id DESC LIMIT 1", (self.id,)
            ).fetchone()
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
            "INSERT INTO messages(conversation_id, turn_id, payload) SELECT ?, ?, value FROM json_each(?) ORDER BY key",
            (self.id, turn_id, encode_messages(messages)),
        )

    def append_events(self, messages: list[ModelMessage]) -> None:
        with self._store._lock, self._db:
            self._append(messages)

    def save_checkpoint(self, messages: list[ModelMessage], context: list[ModelMessage]) -> None:
        with self._store._lock, self._db:
            self._append(messages)
            self._checkpoint(context)

    def _checkpoint(self, context: list[ModelMessage]) -> None:
        from tabulaflow.agents.chat.history import encode_messages

        self._db.execute(
            "UPDATE conversations SET checkpoint_message_id=(SELECT max(id) FROM messages WHERE conversation_id=?), checkpoint=? WHERE id=?",
            (self.id, encode_messages(context), self.id),
        )

    def start_turn(self, question: ChatInput) -> int:
        from tabulaflow.agents.chat.history import encode_input

        with self._store._lock, self._db:
            cursor = self._db.execute(
                "INSERT INTO turns(conversation_id, status, started_at, user_input) VALUES (?, 'running', ?, ?)",
                (self.id, _now(), encode_input(question)),
            )
            assert cursor.lastrowid is not None
            self._db.execute("UPDATE session SET last_active_at=?", (_now(),))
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
        with self._store._lock, self._db:
            cursor = self._db.execute(
                "UPDATE turns SET status=?, finished_at=?, answer=?, output_id=?, usage=?, error=? "
                "WHERE id=? AND conversation_id=? AND status='running'",
                (
                    status,
                    _now(),
                    answer,
                    output_id,
                    usage.model_dump_json() if usage else None,
                    error,
                    turn_id,
                    self.id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("Turn is not running")
            self._append(messages, turn_id)
            if checkpoint is not None:
                self._checkpoint(checkpoint)
