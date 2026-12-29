"""Bundled sample database.

A single SQLite file (``app/assets/samples/sample.sqlite``) with bundled example
tables — ``bank_transactions``, ``product_reviews``, ``model_eval_results``,
``expense_documents``, and ``nyc_taxi_zones`` — backing the welcome-banner
examples and map demos. It
auto-connects when the app launches with no user data, so a first-time user can
run the examples without supplying anything.

Regenerate the file with ``scripts/app/generate_sample_database.py``.
"""

from __future__ import annotations

import os
import shutil
from hashlib import file_digest
from importlib.resources import as_file, files
from pathlib import Path
from typing import TYPE_CHECKING

from tabulaflow._paths import DEFAULT_HOME_DIR
from tabulaflow.app.session import WORKSPACE_ALIAS

if TYPE_CHECKING:
    from tabulaflow.app.session import AppSession

SAMPLE_ALIAS = "sample_data"
SAMPLE_TABLES = (
    "bank_transactions",
    "product_reviews",
    "model_eval_results",
    "expense_documents",
    "nyc_taxi_zones",
)
_RESOURCE = "tabulaflow.app.assets.samples"
_FILENAME = "sample.sqlite"
# Shared per-user location (not per-session): copy once, reuse across sessions.
_SHARED_DIR = DEFAULT_HOME_DIR / "sample_data"


def _sha256(path: Path) -> bytes:
    with path.open("rb") as file:
        return file_digest(file, "sha256").digest()


def _copy_if_changed(source: Path, destination: Path) -> None:
    if destination.exists() and _sha256(destination) == _sha256(source):
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def materialize_sample_db() -> Path:
    """Return a real, writable path to the sample DB, copying it once if needed.

    The copy lives in a shared per-user dir (``~/.tabulaflow/sample_data``) rather
    than each session's dir, so it isn't duplicated per session. It's refreshed
    only when the bundled file changes, so a new app version's schema is picked
    up. A copy (vs opening the packaged file in place) is
    required: the package file may be read-only / inside a zipped wheel, and the
    SQLite connector opens read-write at the driver level.
    """
    dest = _SHARED_DIR / _FILENAME
    with as_file(files(_RESOURCE).joinpath(_FILENAME)) as src:
        _copy_if_changed(Path(src), dest)
    return dest


def has_user_data(session: AppSession) -> bool:
    """Whether any database besides the built-in workspace is connected."""
    return any(alias != WORKSPACE_ALIAS for alias in session.registry.list_aliases())


async def autoconnect_sample(session: AppSession) -> bool:
    """Connect the bundled sample DB under ``SAMPLE_ALIAS`` when no user data exists.

    Returns True if it was connected, False if skipped (user data already present
    or the sample is already registered).
    """
    if has_user_data(session) or SAMPLE_ALIAS in session.registry:
        return False

    from tabulaflow.data.sql import SQLConnector
    from tabulaflow.data.config import SQLConnectorConfig

    path = os.path.abspath(materialize_sample_db())
    connector = await SQLConnector.from_url_async(
        global_id=f"cli+{SAMPLE_ALIAS}",
        url=f"sqlite+aiosqlite:///{path}",
        display_name=SAMPLE_ALIAS,
        read_only=True,
        # The sample is tiny (instant to introspect) and its schema can change
        # between versions under the same global_id — caching would risk serving a
        # stale schema for no speed benefit.
        config=SQLConnectorConfig(schema_cache_mode="off", sql_query_cache_mode="off"),
    )
    session.registry.register(connector, alias=SAMPLE_ALIAS)
    session.note_event(
        f"sample data is connected as `{SAMPLE_ALIAS}` so the welcome examples are runnable "
        f"(tables: {', '.join(SAMPLE_TABLES)}). It includes bundled demo data and public sample data; "
        "it never contains the user's own data."
    )
    return True
