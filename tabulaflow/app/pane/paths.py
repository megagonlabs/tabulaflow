"""Browser pane working directories."""

from pathlib import Path


def ensure_pane_dir(pane_dir: Path) -> Path:
    """Create the per-session pane artifact dir, locked to 0700 where possible.

    0700 on the parent and pane directories means no other user on a shared box
    can traverse in to read pane data. Returns ``pane_dir``. A chmod failure
    (e.g. an exotic filesystem) is swallowed.
    """
    for directory in (pane_dir.parent, pane_dir):
        directory.mkdir(parents=True, exist_ok=True)
        try:
            directory.chmod(0o700)
        except OSError:
            pass
    return pane_dir
