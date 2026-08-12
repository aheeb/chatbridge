"""opencode adapter.

Reads from ``~/.local/share/opencode/opencode.db``. Scoping to a project is
trivial because ``session.directory`` holds the absolute project path.

Schema (verified 2026-04):
    session(id, project_id, directory, title, version, time_created, time_updated, ...)
    message(id, session_id, time_created, time_updated, data)  -- data is JSON
    part(id, message_id, session_id, time_created, data)       -- data is JSON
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


class OpencodeAdapter(Adapter):
    name: ClassVar[str] = "opencode"
    prefix: ClassVar[str] = "oc"
    display_name: ClassVar[str] = "opencode"

    DB_PATH = Path.home() / ".local/share/opencode/opencode.db"

    # --- adapter protocol --------------------------------------------------

    def available(self) -> bool:
        return self.DB_PATH.exists()

    def list_chats(
        self,
        project: Project,
        since: Optional[datetime] = None,
        limit: Optional[int] = None,
    ) -> list[Chat]:
        if not self.available():
            return []
        with ro_connect(self.DB_PATH) as conn:
            cur = conn.cursor()
            keys = project.path_keys()
            placeholders = ",".join("?" * len(keys))
            query = (
                "SELECT s.id, s.title, s.directory, s.version, s.time_created, s.time_updated, "
                "       (SELECT COUNT(*) FROM message m WHERE m.session_id = s.id) AS msg_count "
                "FROM session s "
                f"WHERE s.directory IN ({placeholders}) "
            )
            params: list = list(keys)
            if since is not None:
                query += "AND s.time_updated >= ? "
                params.append(int(since.timestamp() * 1000))
            query += "ORDER BY s.time_updated DESC "
            if limit is not None:
                query += "LIMIT ? "
                params.append(limit)
            rows = cur.execute(query, params).fetchall()

        return [
            Chat(
                id=self.prefixed(row["id"]),
                tool=self.name,
                title=row["title"] or "(untitled)",
                project_path=row["directory"],
                created_at=to_datetime(row["time_created"]),
                updated_at=to_datetime(row["time_updated"]),
                model=None,
                message_count=row["msg_count"],
                extra={"version": row["version"]},
            )
            for row in rows
        ]

    def get_transcript(self, chat_id: str) -> Transcript:
        if not self.available():
            raise FileNotFoundError(self.DB_PATH)
        with ro_connect(self.DB_PATH) as conn:
            cur = conn.cursor()
            session_row = cur.execute(
                "SELECT id, title, directory, time_created, time_updated, version "
                "FROM session WHERE id = ?",
                (chat_id,),
            ).fetchone()
            if session_row is None:
                raise KeyError(f"opencode session not found: {chat_id}")

            message_rows = cur.execute(
                "SELECT id, time_created, data FROM message "
                "WHERE session_id = ? ORDER BY time_created, id",
                (chat_id,),
            ).fetchall()

            messages: list[Message] = []
            for m_row in message_rows:
                try:
                    m_data = json.loads(m_row["data"])
                except json.JSONDecodeError:
                    m_data = {}
                role = m_data.get("role", "unknown")
                model_obj = m_data.get("model") or {}
                model_id = None
                if isinstance(model_obj, dict):
                    model_id = model_obj.get("modelID") or model_obj.get("model")

                part_rows = cur.execute(
                    "SELECT data FROM part WHERE message_id = ? ORDER BY time_created, id",
                    (m_row["id"],),
                ).fetchall()

                for p_row in part_rows:
                    try:
                        p_data = json.loads(p_row["data"])
                    except json.JSONDecodeError:
                        continue
                    msg = _render_part(role, p_data, model_id, to_datetime(m_row["time_created"]))
                    if msg is not None:
                        messages.append(msg)

        chat = Chat(
            id=self.prefixed(session_row["id"]),
            tool=self.name,
            title=session_row["title"] or "(untitled)",
            project_path=session_row["directory"],
            created_at=to_datetime(session_row["time_created"]),
            updated_at=to_datetime(session_row["time_updated"]),
            message_count=len(messages),
            extra={"version": session_row["version"]},
        )
        return Transcript(chat=chat, messages=messages)

    def health(self) -> dict:
        if not self.available():
            return {"ok": False, "reason": f"DB not found at {self.DB_PATH}"}
        try:
            with ro_connect(self.DB_PATH) as conn:
                cur = conn.cursor()
                sessions = cur.execute("SELECT COUNT(*) FROM session").fetchone()[0]
                messages = cur.execute("SELECT COUNT(*) FROM message").fetchone()[0]
                parts = cur.execute("SELECT COUNT(*) FROM part").fetchone()[0]
            return {
                "ok": True,
                "db": str(self.DB_PATH),
                "sessions": sessions,
                "messages": messages,
                "parts": parts,
            }
        except Exception as exc:  # noqa: BLE001 - surface any backend failure
            return {"ok": False, "reason": str(exc)}


# ---------------------------------------------------------------------------
# Part rendering. opencode splits each message into multiple "parts" (text,
# reasoning, tool-call, tool-result, step-start, file, image, ...). We turn
# every interesting part into a single Message row so the transcript reads
# naturally.
# ---------------------------------------------------------------------------


def _render_part(
    role: str,
    p_data: dict,
    model: Optional[str],
    created_at: Optional[datetime],
) -> Optional[Message]:
    kind = p_data.get("type")
    if kind == "text":
        text = (p_data.get("text") or "").strip()
        if not text:
            return None
        return Message(role=role, text=text, created_at=created_at, model=model)
    if kind == "reasoning":
        text = (p_data.get("text") or "").strip()
        if not text:
            return None
        return Message(role="reasoning", text=text, created_at=created_at, model=model)
    if kind in ("tool", "tool-call", "tool-invocation"):
        tool_name = p_data.get("tool") or p_data.get("name") or "tool"
        state = p_data.get("state") or {}
        summary_parts: list[str] = []
        if isinstance(state, dict):
            args = state.get("input") or state.get("args") or {}
            if args:
                try:
                    summary_parts.append(
                        "args: " + json.dumps(args, ensure_ascii=False)[:400]
                    )
                except (TypeError, ValueError):
                    pass
            output = state.get("output") or state.get("result")
            if isinstance(output, str) and output:
                summary_parts.append("output: " + output[:400])
        body = "\n".join(summary_parts) if summary_parts else ""
        return Message(
            role="tool",
            tool_name=str(tool_name),
            text=body,
            created_at=created_at,
            model=model,
        )
    if kind == "file":
        path = p_data.get("filename") or p_data.get("path") or "?"
        return Message(
            role="tool",
            tool_name="file",
            text=f"[attached file: {path}]",
            created_at=created_at,
            model=model,
        )
    # step-start, step-finish, snapshot, etc. are skipped.
    return None
