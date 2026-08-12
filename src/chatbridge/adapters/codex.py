"""Codex adapter.

Reads from ``~/.codex/state_5.sqlite`` and the JSONL rollout files it indexes.
The Codex CLI (sources ``cli``, ``exec``, ``unknown``) and the Codex VS Code
extension / desktop app (source ``vscode``) share the same state DB and
rollout directory, so one adapter covers both surfaces.

Schema (verified 2026-04):
    threads(id TEXT PK, rollout_path TEXT, created_at INTEGER, updated_at
            INTEGER, source TEXT, cwd TEXT, title TEXT, first_user_message
            TEXT, model TEXT, tokens_used INTEGER, archived INTEGER,
            archived_at INTEGER, git_branch TEXT, git_sha TEXT, ...)

Project scoping is ``WHERE cwd IN (path keys)`` so iCloud/symlink aliases
of the same checkout still match.

Subagent threads (where ``source`` is a JSON object like
``{"subagent":...}``) are excluded from the default listing: they are
children of a parent thread and would duplicate context. The first-char
filter ``substr(source, 1, 1) != '{'`` is the cheapest possible exclusion.

Messages live in ``rollout_path`` — a JSONL stream of events. We only care
about ``response_item`` records (message / function_call /
function_call_output / reasoning) and skip ``session_meta``, ``event_msg``,
and ``turn_context``. Archived threads may have their rollout moved under
``~/.codex/archived_sessions/``; we fall back there if the primary path is
gone.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import ClassVar, Iterator, Optional

from chatbridge.adapters.base import Adapter
from chatbridge.models import Chat, Message, Transcript
from chatbridge.project import Project
from chatbridge.utils import ro_connect, to_datetime


class CodexAdapter(Adapter):
    name: ClassVar[str] = "codex"
    prefix: ClassVar[str] = "cx"
    display_name: ClassVar[str] = "Codex (CLI + VS Code)"

    CODEX_ROOT = Path.home() / ".codex"
    STATE_DB = CODEX_ROOT / "state_5.sqlite"
    ARCHIVED_DIR = CODEX_ROOT / "archived_sessions"

    # --- adapter protocol --------------------------------------------------

    def available(self) -> bool:
        return self.STATE_DB.exists()

    def list_chats(
        self,
        project: Project,
        since: Optional[datetime] = None,
        limit: Optional[int] = None,
    ) -> list[Chat]:
        if not self.available():
            return []

        keys = project.path_keys()
        placeholders = ",".join("?" * len(keys))
        query = (
            "SELECT id, rollout_path, title, first_user_message, source, cwd, "
            "       model, created_at, updated_at, tokens_used, archived "
            "FROM threads "
            f"WHERE cwd IN ({placeholders}) "
            "  AND substr(source, 1, 1) != '{' "
        )
        params: list = list(keys)
        if since is not None:
            query += "AND updated_at >= ? "
            params.append(int(since.timestamp()))
        query += "ORDER BY updated_at DESC "
        if limit is not None:
            query += "LIMIT ? "
            params.append(limit)

        with ro_connect(self.STATE_DB) as conn:
            rows = conn.execute(query, params).fetchall()

        return [self._row_to_chat(row) for row in rows]

    def get_transcript(self, chat_id: str) -> Transcript:
        if not self.available():
            raise FileNotFoundError(self.STATE_DB)

        with ro_connect(self.STATE_DB) as conn:
            row = conn.execute(
                "SELECT id, rollout_path, title, first_user_message, source, "
                "       cwd, model, created_at, updated_at, tokens_used, archived "
                "FROM threads WHERE id = ?",
                (chat_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Codex thread not found: {chat_id}")

        rollout_path = self._resolve_rollout_path(row["rollout_path"])
        messages: list[Message] = []
        if rollout_path is not None:
            messages = list(_parse_rollout(rollout_path, row["model"]))

        chat = self._row_to_chat(row, message_count=len(messages))
        chat.extra["rollout_path"] = str(rollout_path) if rollout_path else None
        return Transcript(chat=chat, messages=messages)

    def health(self) -> dict:
        if not self.STATE_DB.exists():
            return {"ok": False, "reason": f"state DB not found at {self.STATE_DB}"}
        try:
            with ro_connect(self.STATE_DB) as conn:
                total = conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]
                user_facing = conn.execute(
                    "SELECT COUNT(*) FROM threads WHERE substr(source, 1, 1) != '{'"
                ).fetchone()[0]
                by_source = conn.execute(
                    "SELECT source, COUNT(*) FROM threads "
                    "WHERE substr(source, 1, 1) != '{' "
                    "GROUP BY source ORDER BY 2 DESC"
                ).fetchall()
            return {
                "ok": True,
                "state_db": str(self.STATE_DB),
                "threads_total": total,
                "threads_user_facing": user_facing,
                "by_source": {r[0]: r[1] for r in by_source},
                "archived_dir": str(self.ARCHIVED_DIR),
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": str(exc)}

    # --- internals ---------------------------------------------------------

    def _row_to_chat(self, row, message_count: Optional[int] = None) -> Chat:
        title = row["title"]
        if not title:
            fum = row["first_user_message"] or ""
            title = fum.strip().splitlines()[0][:120] if fum else "(untitled)"
        return Chat(
            id=self.prefixed(row["id"]),
            tool=self.name,
            title=title,
            project_path=row["cwd"],
            created_at=to_datetime(row["created_at"]),
            updated_at=to_datetime(row["updated_at"]),
            model=row["model"],
            message_count=message_count,
            extra={
                "source": row["source"],
                "archived": bool(row["archived"]),
                "tokens_used": row["tokens_used"],
            },
        )

    def _resolve_rollout_path(self, rollout_path: Optional[str]) -> Optional[Path]:
        if not rollout_path:
            return None
        p = Path(rollout_path)
        if p.exists():
            return p
        archived = self.ARCHIVED_DIR / p.name
        if archived.exists():
            return archived
        return None


# ---------------------------------------------------------------------------
# Rollout JSONL parsing
# ---------------------------------------------------------------------------


# User-role messages that start with any of these prefixes are auto-injected
# context (AGENTS.md content, env headers, etc) rather than a real user prompt.
# We drop them so the transcript shows only what the human actually typed.
_AUTO_USER_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<user_instructions>",
    "<permissions",
)

_TOOL_OUTPUT_MAX = 500  # cap tool-call bodies to keep transcripts readable


def _parse_rollout(path: Path, default_model: Optional[str]) -> Iterator[Message]:
    try:
        fh = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        session_started_at: Optional[datetime] = None
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = rec.get("type")
            ts = to_datetime(rec.get("timestamp"))
            payload = rec.get("payload") or {}
            if kind == "session_meta":
                session_started_at = ts or session_started_at
                continue
            if kind != "response_item":
                # event_msg, turn_context, and other internal events.
                continue
            msg = _render_response_item(
                payload,
                created_at=ts or session_started_at,
                model=default_model,
            )
            if msg is not None:
                yield msg


def _render_response_item(
    item: dict,
    created_at: Optional[datetime],
    model: Optional[str],
) -> Optional[Message]:
    itype = item.get("type")

    if itype == "message":
        role = item.get("role") or "unknown"
        if role in ("developer", "system"):
            return None  # base instructions, not chat
        text = _extract_message_text(item)
        if not text:
            return None
        if role == "user" and any(text.startswith(p) for p in _AUTO_USER_PREFIXES):
            return None
        return Message(role=role, text=text, created_at=created_at, model=model)

    if itype == "reasoning":
        summary = item.get("summary") or []
        if not isinstance(summary, list):
            return None
        parts = [
            s.get("text") or ""
            for s in summary
            if isinstance(s, dict) and s.get("text")
        ]
        text = "\n".join(p for p in parts if p).strip()
        if not text:
            return None
        return Message(role="reasoning", text=text, created_at=created_at, model=model)

    if itype == "function_call":
        name = str(item.get("name") or "tool")
        args = item.get("arguments")
        if isinstance(args, str):
            body = args[:_TOOL_OUTPUT_MAX]
        elif args is None:
            body = ""
        else:
            try:
                body = json.dumps(args, ensure_ascii=False)[:_TOOL_OUTPUT_MAX]
            except (TypeError, ValueError):
                body = str(args)[:_TOOL_OUTPUT_MAX]
        return Message(
            role="tool",
            text=body,
            tool_name=name,
            created_at=created_at,
            model=model,
        )

    if itype == "function_call_output":
        out = item.get("output")
        if isinstance(out, dict):
            try:
                body = json.dumps(out, ensure_ascii=False)
            except (TypeError, ValueError):
                body = str(out)
        else:
            body = str(out or "")
        if not body.strip():
            return None
        return Message(
            role="tool",
            text=body[:_TOOL_OUTPUT_MAX],
            tool_name="output",
            created_at=created_at,
            model=model,
        )

    return None


def _extract_message_text(item: dict) -> str:
    content = item.get("content")
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for c in content:
        if isinstance(c, dict):
            t = c.get("text")
            if isinstance(t, str) and t:
                parts.append(t)
    return "\n".join(parts).strip()
