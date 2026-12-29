"""Conversation state independent of the application storage backend."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import ConfigDict, TypeAdapter
from pydantic_ai.messages import BinaryContent, ModelMessage, ModelMessagesTypeAdapter

from tabulaflow.agents.chat.input import ChatInput
from tabulaflow.agents.trace import Usage

_INPUT: TypeAdapter[str | list[str | BinaryContent]] = TypeAdapter(
    str | list[str | BinaryContent], config=ConfigDict(ser_json_bytes="base64", val_json_bytes="base64")
)


def encode_input(question: ChatInput) -> str:
    """Preserve the original input before any workspace offloading."""
    return _INPUT.dump_json(question if isinstance(question, str) else list(question)).decode()


def decode_input(payload: str) -> ChatInput:
    return _INPUT.validate_json(payload)


def encode_messages(messages: list[ModelMessage]) -> str:
    return ModelMessagesTypeAdapter.dump_json(messages).decode()


def decode_messages(payload: str) -> list[ModelMessage]:
    return ModelMessagesTypeAdapter.validate_json(payload)


@dataclass(frozen=True)
class ConversationState:
    transcript: list[ModelMessage]
    context: list[ModelMessage]
    last_usage: Usage | None


class ConversationStore(Protocol):
    """A handle to one conversation. Each mutation commits atomically."""

    def load_conversation(self) -> ConversationState | None: ...
    def start_new(self, initial: list[ModelMessage]) -> ConversationStore: ...
    def append_events(self, messages: list[ModelMessage]) -> None: ...
    def save_checkpoint(self, messages: list[ModelMessage], context: list[ModelMessage]) -> None: ...
    def start_turn(self, question: ChatInput) -> int: ...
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
    ) -> None: ...
