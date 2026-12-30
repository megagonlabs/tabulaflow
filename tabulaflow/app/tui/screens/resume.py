"""Global conversation picker for startup and interactive resume."""

from datetime import datetime, timezone
from pathlib import Path

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import Screen
from textual.widgets import Static

from tabulaflow._paths import SessionPaths
from tabulaflow.app.discovery import DiscoveredSession
from tabulaflow.app.session_store import ConversationSummary
from tabulaflow.app.tui.theme import ACCENT_BOLD, KEY_HINT, filter_line

Selection = tuple[SessionPaths, int]


def _age(updated: datetime) -> str:
    seconds = (datetime.now(timezone.utc) - updated).total_seconds()
    for unit, scale in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= scale:
            return f"{int(seconds / scale)}{unit} ago"
    return "now"


class ResumeScreen(Screen[Selection | None]):
    can_focus = True
    DEFAULT_CSS = """
    ResumeScreen { background: $background; }
    ResumeScreen #resume-picker { height: 1fr; padding: 1 3; }
    ResumeScreen #resume-filter { height: 1; margin-bottom: 1; }
    ResumeScreen #resume-options { height: 1fr; overflow: hidden; }
    ResumeScreen #resume-hint { dock: bottom; padding: 0 1; color: #f5f5f5; background: #2a2a2a; }
    """
    BINDINGS = [
        Binding(key, action, priority=True, show=False)
        for key, action in (
            ("escape,ctrl+c", "cancel"),
            ("backspace", "erase_filter"),
            ("up", "move(-1)"),
            ("down", "move(1)"),
            ("enter", "resume"),
        )
    ]

    def __init__(self, sessions: list[DiscoveredSession], current: SessionPaths | None = None) -> None:
        super().__init__()
        self.sessions = sessions
        self.current = current
        self.rows: list[tuple[DiscoveredSession, ConversationSummary]] = []
        self._targets: dict[int, int] = {}
        self._query = ""
        self._cursor = 0

    def compose(self) -> ComposeResult:
        with Vertical(id="resume-picker"):
            yield Static(Text("Resume conversation", style="bold"))
            yield Static(id="resume-filter")
            yield Static(id="resume-options")
        yield Static(id="resume-hint")

    def on_mount(self) -> None:
        self.focus()
        self._filter()

    def on_resize(self) -> None:
        self.call_after_refresh(self._render_rows)

    def on_key(self, event: events.Key) -> None:
        if event.is_printable and event.character:
            self._query += event.character
            self._filter()
            event.stop()
            event.prevent_default()

    def action_erase_filter(self) -> None:
        if self._query:
            self._query = self._query[:-1]
            self._filter()

    def _locked(self, session: DiscoveredSession) -> bool:
        return session.in_use and session.paths != self.current

    def _line(self, index: int, width: int) -> Text:
        session, conversation = self.rows[index]
        selected = index == self._cursor and not self._locked(session)
        active = session.paths == self.current and conversation.id == session.summary.active
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append("❯ " if selected else "  ", style=ACCENT_BOLD if selected else "")
        line.append("● " if active else "  ", style=ACCENT_BOLD if active else "")
        line.append(conversation.title, style=ACCENT_BOLD if active else "bold" if selected else "")
        age = _age(conversation.updated)
        line.truncate(max(4, width - len(age) - 2), overflow="ellipsis", pad=True)
        line.append("  " + age, style="dim")
        if self._locked(session):
            line.stylize("dim")
        return line

    def _filter(self) -> None:
        self.query_one("#resume-filter", Static).update(filter_line(self._query))
        query = self._query.casefold().strip()
        self.rows.clear()
        for session in self.sessions:
            summary = session.summary
            group = " ".join((session.paths.root.name, *summary.sources, summary.working_dir)).casefold()
            for conversation in summary.conversations or [
                ConversationSummary(summary.active, "Open workspace", summary.updated)
            ]:
                if query not in group and query not in conversation.title.casefold():
                    continue
                self.rows.append((session, conversation))
        available = [i for i, (s, _) in enumerate(self.rows) if not self._locked(s)]
        self._cursor = available[0] if available else 0
        if available and not query:
            first = self.rows[self._cursor][0]
            newest = None
            for i in available:
                session, conversation = self.rows[i]
                active = conversation.id == session.summary.active
                if self.current is None:
                    if session is first and active:
                        self._cursor = i
                        break
                elif not (session.paths == self.current and active) and (
                    newest is None or conversation.updated > newest
                ):
                    newest = conversation.updated
                    self._cursor = i
        hint = Text.assemble(("Esc", KEY_HINT), (" Back", "dim"))
        if available:
            hint.append_text(Text.assemble("    ", ("Enter", KEY_HINT), (" Resume", "dim")))
        elif self.rows:
            hint.append("    Close the session in the other process before resuming.", style="dim")
        self.query_one("#resume-hint", Static).update(hint)
        self._render_rows()

    def _header(self, session: DiscoveredSession, width: int) -> Text:
        path = Path(session.summary.working_dir)
        directory = session.summary.working_dir or "Session"
        if path.is_relative_to(Path.home()):
            directory = str(Path("~") / path.relative_to(Path.home()))
        suffix = f" · {session.paths.root.name}"
        if self._locked(session):
            suffix += " · In use"
        if (
            session.paths == self.current
            and session.summary.conversations
            and not any(c.id == session.summary.active for c in session.summary.conversations)
        ):
            suffix += " · Current session"
        sources = f" · {', '.join(session.summary.sources)}" if session.summary.sources else ""
        limit = max(1, width - len(suffix) - min(width // 3, cell_len(sources)))
        if cell_len(directory) > limit:
            tail = "/" + path.name
            if cell_len(tail) >= limit:
                tail = tail[-max(1, limit - 1) :]
                while tail and cell_len(tail) >= limit:
                    tail = tail[1:]
            prefix = Text(directory)
            prefix.truncate(limit - cell_len(tail) - 1)
            directory = prefix.plain + "…" + tail
        return Text(directory + suffix + sources, style="dim")

    def _render_rows(self) -> None:
        widget = self.query_one("#resume-options", Static)
        width, height = widget.content_size
        self._targets.clear()
        if not self.rows:
            widget.update(Text("  No matching conversations" if self._query else "  No saved sessions", style="dim"))
            return
        start, end = self._cursor, self._cursor + 1
        groups = 1
        while start or end < len(self.rows):
            above = start > 0 and (end == len(self.rows) or self._cursor - start < end - self._cursor)
            for before in (above, not above):
                left, right = start - before, end + (not before)
                if left < 0 or right > len(self.rows):
                    continue
                edge = left if before else end - 1
                count = groups + (self.rows[edge][0] is not self.rows[edge + 1][0])
                if right - left + count + (left > 0) + (right < len(self.rows)) <= height:
                    start, end, groups = left, right, count
                    break
            else:
                break
        lines: list[Text] = []
        if start and height >= 3:
            lines.append(Text(f"  ↑ {start} more", style="dim"))
        spaced = end - start + 2 * groups - 1 + len(lines) + (end < len(self.rows)) <= height
        for index in range(start, end):
            session = self.rows[index][0]
            if height > 1 and (index == start or session is not self.rows[index - 1][0]):
                if spaced and index != start:
                    lines.append(Text())
                lines.append(self._header(session, width))
            if not self._locked(session):
                self._targets[len(lines)] = index
            lines.append(self._line(index, width))
        if end < len(self.rows) and len(lines) < height:
            lines.append(Text(f"  ↓ {len(self.rows) - end} more", style="dim"))
        widget.update(Text("\n", no_wrap=True, overflow="ellipsis").join(lines))

    def on_click(self, event: events.Click) -> None:
        if event.widget is not None and event.widget.id == "resume-options" and event.y in self._targets:
            self._cursor = self._targets[event.y]
            self.action_resume()

    def action_move(self, delta: int) -> None:
        index = self._cursor + delta
        while 0 <= index < len(self.rows):
            if not self._locked(self.rows[index][0]):
                self._cursor = index
                self._render_rows()
                return
            index += delta

    def action_resume(self) -> None:
        if self.rows and not self._locked(self.rows[self._cursor][0]):
            session, conversation = self.rows[self._cursor]
            self.dismiss((session.paths, conversation.id))

    def action_cancel(self) -> None:
        self.dismiss(None)


class ResumePicker(App[Selection]):
    def __init__(self, sessions: list[DiscoveredSession]) -> None:
        super().__init__()
        self.sessions = sessions

    def on_mount(self) -> None:
        self.push_screen(ResumeScreen(self.sessions), self.exit)
