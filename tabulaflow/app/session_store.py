"""SQLite-backed application session state."""

from pathlib import Path
import sqlite3
from threading import Lock
from typing import Self

from pydantic import TypeAdapter

from tabulaflow.data.source import SavedSource

_SAVED_SOURCE: TypeAdapter[SavedSource] = TypeAdapter(SavedSource)
_SCHEMA_VERSION = 1
_SCHEMA = """
CREATE TABLE data_sources (
    id INTEGER PRIMARY KEY,
    alias TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL CHECK (json_valid(source))
);
"""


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
        """Open an existing session without creating files or tables."""
        if not path.is_file():
            raise FileNotFoundError(path)
        return cls._connect(path, create=False)

    @classmethod
    def _connect(cls, path: Path, *, create: bool) -> Self:
        db = sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, check_same_thread=False)
        try:
            if create:
                db.executescript(f"BEGIN;\n{_SCHEMA}\nPRAGMA user_version = {_SCHEMA_VERSION};\nCOMMIT;")
            else:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version != _SCHEMA_VERSION:
                    raise ValueError(f"Unsupported session version {version}; expected {_SCHEMA_VERSION}")
                db.execute("SELECT id, alias, source FROM data_sources LIMIT 0")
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

    def close(self) -> None:
        """Release the session database."""
        with self._lock:
            self._db.close()
