import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import BinaryContent, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.test import TestModel

from tabulaflow.agents.chat import ChatSession
from tabulaflow.agents.chat.history import encode_messages
from tabulaflow.app.session_store import SessionStore
from tabulaflow.data import DataConnectorRegistry
from tabulaflow.data.source import ManualReconnect


def _chat(store: SessionStore) -> ChatSession:
    chat = ChatSession(
        DataConnectorRegistry(), model="test", reasoning="medium", conversation_store=store, compaction=None
    )
    chat._pydantic_ai_agent = cast(Any, Agent(TestModel(custom_output_text="ANSWER:\nok")))
    return chat


async def test_resume_then_clear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tabulaflow.agents.trace.compute_api_cost", lambda *args, **kwargs: 0)
    path = tmp_path / "session.sqlite"
    original: list[str | BinaryContent] = ["hello", BinaryContent(b"\xff", media_type="image/png")]
    with closing(SessionStore.create(path)) as store:
        store.add_registration("sales", ManualReconnect())
        async with _chat(store) as chat:
            await chat.run(original)
            chat.note_event("source changed")
            await chat.run("second")
            expected = chat._context_messages.copy()
    with closing(SessionStore.open(path)) as store:
        first, second = store.list_turns()
        assert first.user_input == original
        assert first.answer == second.answer == "ok"
        assert first.status == second.status == "completed"
        async with _chat(store) as restored:
            assert encode_messages(restored._context_messages) == encode_messages(expected)
            assert restored.last_usage == second.usage
            await restored.run("third")
            state = store.load_conversation()
            assert state is not None
            assert encode_messages(state.context) == encode_messages(restored._context_messages)
            assert "source changed" in encode_messages(restored._context_messages)
            restored.reset_conversation()
            assert not store.has_turns()
            assert store.list_registrations() == {"sales": ManualReconnect()}
            state = store.load_conversation()
            assert state is not None and len(state.context) == 1


async def test_restore_turn_without_model_messages(tmp_path: Path) -> None:
    with closing(SessionStore.create(tmp_path / "session.sqlite")) as store:
        assert store.load_conversation() is None
        store.start_turn("unfinished")
        async with _chat(store):
            assert store.list_turns()[0].user_input == "unfinished"


def test_checkpoint_and_tool_history(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    call = ModelResponse(parts=[ToolCallPart("query", {}, "abc")])
    reply = ModelRequest(parts=[ToolReturnPart("query", "result", "abc")])
    summary = ModelResponse(parts=[TextPart("summary")])
    with closing(SessionStore.create(path)) as store:
        turn = store.start_turn("question")
        store.finish_turn(turn, [call, reply], status="interrupted", usage=None)
        store.save_checkpoint([summary], [summary])
        store.append_event(reply)
        store.save_checkpoint([summary], [summary])
        store.append_event(call)
    with closing(SessionStore.open(path)) as store:
        history = store.load_conversation()
        assert history is not None
        assert history.context == [summary, call]
        assert history.transcript == [call, reply, summary, reply, summary, call]
        store.reset_history([])
        assert store.load_conversation() is None


def test_migrate_preserves_sources_and_offline_answers(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""PRAGMA user_version=1;
        CREATE TABLE data_sources(id INTEGER PRIMARY KEY, alias TEXT UNIQUE NOT NULL, source TEXT NOT NULL);
        INSERT INTO data_sources(alias,source) VALUES ('db','{"kind":"manual"}');""")
    with closing(SessionStore.open(path)) as store:
        assert store.list_registrations() == {"db": ManualReconnect()}
        store.finish_turn(
            store.start_turn("question"), [], status="completed", answer="result", output_id="OUT1", usage=None
        )
        store.start_turn("unfinished")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO messages(payload) VALUES ('{}')")
    with closing(SessionStore.open(path)) as store:
        first, last = store.list_turns()
        assert first.answer == "result" and first.output_id == "OUT1"
        assert last.status == "running"
        with pytest.raises(ValueError):
            store.load_conversation()


async def test_storage_failure_does_not_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tabulaflow.agents.trace.compute_api_cost", lambda *args, **kwargs: 0)
    path = tmp_path / "session.sqlite"
    with closing(SessionStore.create(path)) as store:
        async with _chat(store) as chat:
            old = chat._context_messages.copy()
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TRIGGER fail BEFORE INSERT ON messages BEGIN SELECT RAISE(ABORT,'full'); END")
            with pytest.raises(sqlite3.IntegrityError):
                await chat.run("question")
            assert store.list_turns()[0].status == "running"
            with pytest.raises(sqlite3.IntegrityError):
                chat.reset_conversation()
            state = store.load_conversation()
            assert state is not None and chat._context_messages == old == state.context
            assert store.has_turns()


async def test_failure_before_agent_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with closing(SessionStore.create(tmp_path / "session.sqlite")) as store:
        async with _chat(store) as chat:
            monkeypatch.setattr(
                chat, "_compact_before_turn", AsyncMock(side_effect=[ValueError("private"), asyncio.CancelledError()])
            )
            with pytest.raises(ValueError):
                await chat.run("one")
            with pytest.raises(asyncio.CancelledError):
                await chat.run("two")
            first, second = store.list_turns()
            assert first.status == "failed" and first.error == "ValueError"
            assert second.status == "interrupted"
