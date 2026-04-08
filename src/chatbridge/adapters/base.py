"""Adapter base class. Each tool implements this ABC."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import ClassVar, Optional

from chatbridge.models import Chat, Transcript
from chatbridge.project import Project


class Adapter(ABC):
    name: ClassVar[str]     # "opencode" | "t3" | "cursor"
    prefix: ClassVar[str]   # "oc" | "t3" | "cur"
    display_name: ClassVar[str]

    @abstractmethod
    def available(self) -> bool:
        """Whether the backing store exists on this machine."""

    @abstractmethod
    def list_chats(
        self,
        project: Project,
        since: Optional[datetime] = None,
        limit: Optional[int] = None,
    ) -> list[Chat]:
        """List chats for the given project, newest first."""

    @abstractmethod
    def get_transcript(self, chat_id: str) -> Transcript:
        """Full transcript for one chat. ``chat_id`` is the *unprefixed* id."""

    @abstractmethod
    def health(self) -> dict:
        """Return a dict describing the adapter's state (paths, counts, errors)."""

    def prefixed(self, unprefixed_id: str) -> str:
        return f"{self.prefix}:{unprefixed_id}"
