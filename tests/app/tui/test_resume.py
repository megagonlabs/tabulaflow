from contextlib import closing
from pathlib import Path
import asyncio

from filelock import FileLock
import pytest
from textual.app import App
from textual.widgets import Static

from tabulaflow.app.discovery import discover_sessions
from tabulaflow.app.config import AppConfig
from tabulaflow.app.tui import app as tui
from tabulaflow.app.paths import create_session_paths
from tabulaflow.app.session_store import SessionStore
from tabulaflow.app.tui.screens.resume import ResumePicker, ResumeScreen, Selection
from tabulaflow.data.source import ManualReconnect


async def test_locked_rows(tmp_path: Path) -> None:
    paths = create_session_paths(home_dir=tmp_path)
    with closing(SessionStore.create(paths.session_db_path)) as store:
        store.active_conversation.start_turn("Busy")
    lock = paths.root / "session.lock"
    with FileLock(lock):
        sessions = discover_sessions(home_dir=tmp_path)
        assert sessions[0].in_use
        picker = ResumePicker(sessions)
        async with picker.run_test() as pilot:
            await pilot.press("b", "down", "enter")
            await pilot.click("#resume-options", offset=(5, 1))
            rendered = str(picker.screen.query_one("#resume-options", Static).render())
            assert "In use" in rendered and "Busy" in rendered and "❯" not in rendered
            await pilot.press("escape")
        assert picker.return_value is None
    lock.write_text("stale")
    assert not discover_sessions(home_dir=tmp_path)[0].in_use
    assert lock.read_text() == "stale"


async def test_startup_refreshes_after_lock_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = create_session_paths(home_dir=tmp_path)
    with closing(SessionStore.create(paths.session_db_path)) as store:
        store.active_conversation.start_turn("Busy")
    lock = FileLock(paths.root / "session.lock")
    seen = []

    async def select(picker: ResumePicker) -> Selection | None:
        session = picker.sessions[0]
        seen.append(session.in_use)
        if len(seen) == 1:
            lock.acquire()
            return paths, session.summary.active
        return None

    monkeypatch.setattr(tui, "discover_sessions", lambda: discover_sessions(home_dir=tmp_path))
    monkeypatch.setattr(ResumePicker, "run_async", select)
    try:
        await tui.run_tui(AppConfig(), resume="")
        assert seen == [False, True]
    finally:
        lock.release()


async def test_global_picker(tmp_path: Path) -> None:
    paths = create_session_paths(home_dir=tmp_path)
    with closing(SessionStore.create(paths.session_db_path, working_dir=tmp_path)) as store:
        store.add_registration("sales", ManualReconnect())
        original = store.active_conversation
        original.start_turn("First\nquestion")
        original.start_new([]).start_turn("Next")
        store.active_conversation.start_new([])
    other = create_session_paths(home_dir=tmp_path)
    with closing(SessionStore.create(other.session_db_path, working_dir=tmp_path / "other")) as store:
        store.add_registration("inventory", ManualReconnect())
    empty = create_session_paths(home_dir=tmp_path)
    SessionStore.create(empty.session_db_path, working_dir=tmp_path).close()
    before = paths.session_db_path.read_bytes()
    sessions = discover_sessions(home_dir=tmp_path)
    assert paths.session_db_path.read_bytes() == before
    assert [s.paths for s in sessions] == [other, paths]
    assert empty.session_db_path.is_file()
    assert not sessions[0].summary.conversations
    assert sessions[1].summary.sources == ("sales",)
    assert [c.title for c in sessions[1].summary.conversations] == ["Next", "First question"]
    picker = ResumePicker(sessions)
    async with picker.run_test() as pilot:
        assert "Open workspace" in str(picker.screen.query_one("#resume-options", Static).render())
        await pilot.press("down")
        assert "❯   Next" in str(picker.screen.query_one("#resume-options", Static).render())
        await pilot.press("f", "i", "r", "s", "t", "enter")
    assert picker.return_value == (paths, original.id)


async def test_window_keeps_header_and_counts_conversations(tmp_path: Path) -> None:
    paths = create_session_paths(home_dir=tmp_path)
    directory = tmp_path / "long-directory-name" / "sales"
    with closing(SessionStore.create(paths.session_db_path, working_dir=directory)) as store:
        for index in range(12):
            store.active_conversation.start_new([]).start_turn(f"Question {index}")
    picker = ResumePicker(discover_sessions(home_dir=tmp_path))
    async with picker.run_test(size=(48, 13)) as pilot:
        await pilot.press(*(["down"] * 6))
        widget = picker.screen.query_one("#resume-options", Static)
        lines = str(widget.render()).splitlines()
        assert len(lines) <= widget.content_size.height
        assert lines[0].strip().startswith("↑") and lines[-1].strip().startswith("↓")
        assert f"…/sales · {paths.root.name}" in lines[1]
        assert int(lines[0].split()[1]) + int(lines[-1].split()[1]) + len(lines) - 3 == 12
        assert any(line.startswith("❯   Question 5 ") for line in lines)
        await pilot.click("#resume-options", offset=(5, 2))
    assert picker.return_value is not None


async def test_picker_prefers_last_active_until_search(tmp_path: Path) -> None:
    paths = create_session_paths(home_dir=tmp_path)
    with closing(SessionStore.create(paths.session_db_path)) as store:
        first = store.active_conversation
        first.start_turn("Sales by region")
        second = first.start_new([])
        second.start_turn("Sales by month")
        store.select_conversation(first.id)
    sessions = discover_sessions(home_dir=tmp_path)
    picker = ResumePicker(sessions)
    async with picker.run_test() as pilot:
        assert "❯   Sales by region" in str(picker.screen.query_one("#resume-options", Static).render())
        await pilot.press("s", "enter")
    assert picker.return_value == (paths, second.id)

    app: App[None] = App()
    async with app.run_test() as pilot:
        screen = ResumeScreen(sessions, paths)
        await app.push_screen(screen)
        ready = asyncio.Event()
        screen.call_after_refresh(ready.set)
        await asyncio.wait_for(ready.wait(), timeout=3)
        assert "❯   Sales by month" in str(screen.query_one("#resume-options", Static).render())
        await pilot.press("enter")
        assert app.screen is not screen
