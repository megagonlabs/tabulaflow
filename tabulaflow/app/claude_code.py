"""Use Claude Code's own local sign-in without handling its credentials."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil


class ClaudeCodeError(Exception):
    """A safe, user-facing Claude Code connection error."""


@dataclass(frozen=True)
class ClaudeAccount:
    email: str | None
    plan: str | None

    @property
    def label(self) -> str:
        return " · ".join(filter(None, (self.email, self.plan))) or "Claude Code"


def _executable() -> str:
    try:
        import claude_agent_sdk
    except ImportError:
        raise ClaudeCodeError("Install tabulaflow-slim[claude-agent] to use Claude Code.") from None
    name = "claude.exe" if os.name == "nt" else "claude"
    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / name
    if bundled.is_file():
        return str(bundled)
    path = shutil.which(name)
    if not path or not os.path.isabs(path):
        raise ClaudeCodeError("Install Claude Code 2.1.248 or later and add it to PATH.")
    return path


def _environment() -> dict[str, str]:
    """Exclude competing API and cloud credentials as ClaudeAgentProvider does."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_")) and key != "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR"
    }


@asynccontextmanager
async def _auth(*args: str) -> AsyncIterator[asyncio.subprocess.Process]:
    try:
        process = await asyncio.create_subprocess_exec(
            _executable(),
            "auth",
            *args,
            env=_environment(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if args[0] == "login" else asyncio.subprocess.DEVNULL,
        )
        try:
            yield process
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
    except TimeoutError:
        raise ClaudeCodeError("Claude Code timed out. Try again.") from None
    except OSError:
        raise ClaudeCodeError("Could not run Claude Code. Check your installation.") from None


async def account() -> ClaudeAccount | None:
    """Return the shared Claude account, not an API key or Console login."""
    async with _auth("status", "--json") as process, asyncio.timeout(20):
        output, _ = await process.communicate()
    try:
        info = json.loads(output)
    except (ValueError, UnicodeError):
        info = None
    if not isinstance(info, dict) or process.returncode not in (0, 1):
        raise ClaudeCodeError("Could not check Claude Code sign-in. Run claude auth status in a terminal.")
    if info.get("loggedIn") is False:
        return None
    if process.returncode or info.get("loggedIn") is not True or info.get("authMethod") != "claude.ai":
        raise ClaudeCodeError(
            "Claude Code is not using a Claude subscription. Run claude auth login or select an API key."
        )
    return ClaudeAccount(info.get("email"), info.get("subscriptionType"))


class ClaudeLogin:
    """Forward the official login link and optional manual code to the terminal UI."""

    def __init__(self) -> None:
        self._stdin: asyncio.StreamWriter | None = None

    def submit(self, code: str) -> None:
        if self._stdin is None or self._stdin.is_closing() or len(code.splitlines()) != 1:
            raise ClaudeCodeError("Paste the authorization code from your browser.")
        self._stdin.write((code + "\n").encode())

    async def connect(self, show_url: Callable[[str], None]) -> ClaudeAccount:
        current = await account()
        if current is not None:
            return current
        async with _auth("login") as process, asyncio.timeout(300):
            assert process.stdout is not None
            self._stdin = process.stdin
            try:
                async for line in process.stdout:
                    match = re.search(r"https://[^\s\x1b\x07]+", line.decode(errors="replace"))
                    if match:
                        show_url(match.group())
                result = await process.wait()
            finally:
                self._stdin = None
        signed_in = await account() if result == 0 else None
        if signed_in is None:
            raise ClaudeCodeError("Claude sign-in failed. Retry or run claude auth login in a terminal.")
        return signed_in
