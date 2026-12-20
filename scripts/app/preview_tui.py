"""Run the Textual interface with representative result fixtures."""

from __future__ import annotations

import asyncio
from pathlib import Path

from textual.containers import VerticalScroll

from _preview_fixtures import mount_preview_widgets
from tabulaflow.app.paths import create_session_paths
from tabulaflow.app.config import AppConfig
from tabulaflow.app.tui import TabulaflowApp
from tabulaflow.app.tui.app import run_ephemeral_session


class PreviewApp(TabulaflowApp):
    CSS_PATH = str(Path(__file__).resolve().parents[2] / "tabulaflow" / "app" / "tui" / "tui.tcss")

    def on_mount(self) -> None:
        super().on_mount()
        mount_preview_widgets(self, self.query_one("#chat-log", VerticalScroll))


async def run() -> None:
    app = PreviewApp(
        app_config=AppConfig(llm_enabled=False),
        session_paths=create_session_paths(),
        project_dir=Path.cwd(),
    )
    await run_ephemeral_session(app)


if __name__ == "__main__":
    asyncio.run(run())
