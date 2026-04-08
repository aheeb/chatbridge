"""Core data models for chats and messages."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


@dataclass(slots=True)
class Message:
    role: str                        # "user" | "assistant" | "tool" | "system" | "reasoning"
    text: str
    created_at: Optional[datetime] = None
    tool_name: Optional[str] = None  # when role == "tool"
    model: Optional[str] = None


@dataclass(slots=True)
class Chat:
    id: str                          # prefixed: "oc:<id>", "t3:<id>", "cur:<id>"
    tool: str                        # "opencode" | "t3" | "cursor"
    title: str
    project_path: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    model: Optional[str] = None
    message_count: Optional[int] = None
    extra: dict = field(default_factory=dict)


@dataclass(slots=True)
class Transcript:
    chat: Chat
    messages: list[Message]
