"""T3 Code (Alpha) adapter.

Reads from ``~/.t3/userdata/state.sqlite``. Uses the event-sourced schema's
read-side projections: ``projection_projects`` maps a filesystem path to a
project_id, which we then use to filter ``projection_threads`` and join
``projection_thread_messages``.

Schema (verified 2026-04):
    projection_projects(project_id, title, workspace_root, ...)
    projection_threads(thread_id, project_id, title, created_at, updated_at,
                       deleted_at, archived_at, model_selection_json, ...)
    projection_thread_messages(message_id, thread_id, role, text,
                               is_streaming, created_at, ...)
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import ClassVar, Optional

from chatbridge.adapters.base import Adapter
from chatbridge.models import Chat, Message, Transcript
from chatbridge.project import Project
from chatbridge.utils import ro_connect, to_datetime


class T3Adapter(Adapter):
    name: ClassVar[str] = "t3"
    prefix: ClassVar[str] = "t3"
    display_name: ClassVar[str] = "T3 Code (Alpha)"

    DB_PATH = Path.home() / ".t3/userdata/state.sqlite"

    def available(self) -> bool:
        return self.DB_PATH.exists()

    def _find_project_ids(self, conn, project: Project) -> list[str]:
        keys = project.path_keys()
        placeholders = ",".join("?" * len(keys))
        rows = conn.execute(
            "SELECT project_id FROM projection_projects "
            f"WHERE workspace_root IN ({placeholders}) AND deleted_at IS NULL",
            list(keys),
        ).fetchall()
        return [r["project_id"] for r in rows]

    def list_chats(
        self,
        project: Project,
        since: Optional[datetime] = None,
        limit: Optional[int] = None,
    ) -> list[Chat]:
        if not self.available():
            return []
        with ro_connect(self.DB_PATH) as conn:
            project_ids = self._find_project_ids(conn, project)
            if not project_ids:
                return []
            placeholders = ",".join(["?"] * len(project_ids))
            # Note: we do NOT pass ``since`` into SQL — T3 stores ISO-8601
            # timestamps as TEXT (sometimes with 'Z', sometimes with '+00:00'),
            # so lexical comparison is not reliable. We filter in Python below.
            query = (
                "SELECT t.thread_id, t.title, t.created_at, t.updated_at, "
                "       t.model_selection_json, t.project_id, "
                "       (SELECT COUNT(*) FROM projection_thread_messages m "
                "        WHERE m.thread_id = t.thread_id) AS msg_count "
                f"FROM projection_threads t WHERE t.project_id IN ({placeholders}) "
                "AND t.deleted_at IS NULL "
                "ORDER BY t.updated_at DESC "
            )
            rows = conn.execute(query, list(project_ids)).fetchall()

            # Resolve project paths back for display.
            proj_map = {
                r["project_id"]: r["workspace_root"]
                for r in conn.execute(
                    "SELECT project_id, workspace_root FROM projection_projects"
                ).fetchall()
            }

        chats: list[Chat] = []
        for row in rows:
            model = None
            try:
                msel = json.loads(row["model_selection_json"] or "{}")
                model = msel.get("model") or msel.get("modelID")
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
            updated_at = to_datetime(row["updated_at"])
            if since is not None and (updated_at is None or updated_at < since):
                continue
            chats.append(
                Chat(
                    id=self.prefixed(row["thread_id"]),
                    tool=self.name,
                    title=row["title"] or "(untitled)",
                    project_path=proj_map.get(row["project_id"]),
                    created_at=to_datetime(row["created_at"]),
                    updated_at=updated_at,
                    model=model,
                    message_count=row["msg_count"],
                )
            )
            if limit is not None and len(chats) >= limit:
                break
        return chats

    def get_transcript(self, chat_id: str) -> Transcript:
        if not self.available():
            raise FileNotFoundError(self.DB_PATH)
        with ro_connect(self.DB_PATH) as conn:
            t_row = conn.execute(
                "SELECT thread_id, title, project_id, created_at, updated_at, "
                "       model_selection_json "
                "FROM projection_threads WHERE thread_id = ?",
                (chat_id,),
            ).fetchone()
            if t_row is None:
                raise KeyError(f"T3 thread not found: {chat_id}")

            proj_row = conn.execute(
                "SELECT workspace_root FROM projection_projects WHERE project_id = ?",
                (t_row["project_id"],),
            ).fetchone()
            project_path = proj_row["workspace_root"] if proj_row else None

            msg_rows = conn.execute(
                "SELECT role, text, created_at FROM projection_thread_messages "
                "WHERE thread_id = ? ORDER BY created_at, message_id",
                (chat_id,),
            ).fetchall()

        model = None
        try:
            msel = json.loads(t_row["model_selection_json"] or "{}")
            model = msel.get("model") or msel.get("modelID")
        except (TypeError, ValueError, json.JSONDecodeError):
            pass

        messages = [
            Message(
                role=row["role"],
                text=row["text"] or "",
                created_at=to_datetime(row["created_at"]),
                model=model,
            )
            for row in msg_rows
        ]

        chat = Chat(
            id=self.prefixed(t_row["thread_id"]),
            tool=self.name,
            title=t_row["title"] or "(untitled)",
            project_path=project_path,
            created_at=to_datetime(t_row["created_at"]),
            updated_at=to_datetime(t_row["updated_at"]),
            model=model,
            message_count=len(messages),
        )
        return Transcript(chat=chat, messages=messages)

    def health(self) -> dict:
        if not self.available():
            return {"ok": False, "reason": f"DB not found at {self.DB_PATH}"}
        try:
            with ro_connect(self.DB_PATH) as conn:
                threads = conn.execute(
                    "SELECT COUNT(*) FROM projection_threads WHERE deleted_at IS NULL"
                ).fetchone()[0]
                messages = conn.execute(
                    "SELECT COUNT(*) FROM projection_thread_messages"
                ).fetchone()[0]
                projects = conn.execute(
                    "SELECT COUNT(*) FROM projection_projects WHERE deleted_at IS NULL"
                ).fetchone()[0]
            return {
                "ok": True,
                "db": str(self.DB_PATH),
                "projects": projects,
                "threads": threads,
                "messages": messages,
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": str(exc)}
