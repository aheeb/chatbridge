"""Claude Code adapter.

Reads append-only JSONL session files at:

    ~/.claude/projects/<encoded-cwd>/<session-uuid>.jsonl

The encoded-cwd is the absolute project path with every non-alphanumeric
character replaced by ``-``. For example
``/Users/me/Documents/GitHub/foo`` → ``-Users-me-Documents-GitHub-foo``,
and ``.../Documents - Andri's Mac/foo`` → ``...-Documents---Andri-s-Mac-foo``.

Each file is an append-only stream of events written by Claude Code as the
session progresses. The session UUID is the filename stem and matches the
``sessionId`` field inside every record, so ``get_transcript`` is a direct
file open — no index lookup needed.

Relevant event ``type`` values:
    user        — role=user message; content is either a plain string (a real
                  user prompt) or a list of ``tool_result`` blocks (tool output
                  coming back from a tool call)
    assistant   — role=assistant message; ``content`` is a list of blocks:
                  ``text``, ``thinking`` (extended thinking), ``tool_use``

Skipped event types:
    file-history-snapshot, permission-mode, last-prompt, system (all metadata)

Sidechain messages (``isSidechain: true``) are Task-tool sub-agent turns
embedded inside the parent's session file. They would duplicate context
visible through the parent's ``tool_use``/``tool_result`` pair, so we exclude
them from both list counts and transcript output — matching the Codex
subagent filter.

Claude Code auto-injects ``<system-reminder>``, ``<command-name>``, and
``<command-message>`` XML blocks into user content before sending to the API.
These aren't things the human typed, so we strip them before rendering.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import ClassVar, Iterator, Optional

from chatbridge.adapters.base import Adapter
from chatbridge.models import Chat, Message, Transcript
from chatbridge.project import Project, path_matches_project
from chatbridge.utils import to_datetime


_UTC = timezone.utc


class ClaudeCodeAdapter(Adapter):
    name: ClassVar[str] = "claude-code"
    prefix: ClassVar[str] = "cc"
    display_name: ClassVar[str] = "Claude Code"

    PROJECTS_ROOT = Path.home() / ".claude/projects"

    # --- adapter protocol --------------------------------------------------

    def available(self) -> bool:
        return self.PROJECTS_ROOT.exists()

    def list_chats(
        self,
        project: Project,
        since: Optional[datetime] = None,
        limit: Optional[int] = None,
    ) -> list[Chat]:
        if not self.available():
            return []

        proj_dirs: list[Path] = []
        for key in project.path_keys():
            candidate = self.PROJECTS_ROOT / _encode_project_path(Path(key))
            if candidate.exists() and candidate not in proj_dirs:
                proj_dirs.append(candidate)
        if not proj_dirs:
            return []

        chats: list[Chat] = []
        for proj_dir in proj_dirs:
            for jsonl in proj_dir.glob("*.jsonl"):
                meta = _scan_session(jsonl)
                if meta is None:
                    continue
                # Encoding is lossy for '-', spaces, and punctuation, so
                # verify the cwd inside the file. No cwd = pre-cwd session.
                if meta.get("cwd") and not path_matches_project(meta["cwd"], project):
                    continue
                updated_at = meta.get("updated_at")
                if since is not None and (updated_at is None or updated_at < since):
                    continue
                chats.append(self._meta_to_chat(meta, jsonl))

        chats.sort(
            key=lambda c: c.updated_at or datetime.min.replace(tzinfo=_UTC),
            reverse=True,
        )
        if limit is not None:
            chats = chats[:limit]
        return chats

    def get_transcript(self, chat_id: str) -> Transcript:
        if not self.available():
            raise FileNotFoundError(self.PROJECTS_ROOT)

        # The session UUID is the filename stem. Iterate project directories
        # at the top level and stat for <id>.jsonl — much cheaper than rglob.
        for proj_dir in self.PROJECTS_ROOT.iterdir():
            if not proj_dir.is_dir():
                continue
            candidate = proj_dir / f"{chat_id}.jsonl"
            if candidate.exists():
                return self._render(candidate)
        raise KeyError(f"Claude Code session not found: {chat_id}")

    def health(self) -> dict:
        if not self.available():
            return {"ok": False, "reason": f"not found at {self.PROJECTS_ROOT}"}
        try:
            proj_dirs = [d for d in self.PROJECTS_ROOT.iterdir() if d.is_dir()]
            sessions = sum(1 for d in proj_dirs for _ in d.glob("*.jsonl"))
            return {
                "ok": True,
                "root": str(self.PROJECTS_ROOT),
                "projects": len(proj_dirs),
                "sessions": sessions,
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": str(exc)}

    # --- internals ---------------------------------------------------------

    def _render(self, path: Path) -> Transcript:
        meta = _scan_session(path) or {}
        messages = list(_parse_messages(path))
        chat = self._meta_to_chat(meta, path, message_count=len(messages))
        return Transcript(chat=chat, messages=messages)

    def _meta_to_chat(
        self,
        meta: dict,
        path: Path,
        message_count: Optional[int] = None,
    ) -> Chat:
        session_id = meta.get("session_id") or path.stem
        return Chat(
            id=self.prefixed(session_id),
            tool=self.name,
            title=meta.get("title") or "(untitled)",
            project_path=meta.get("cwd"),
            created_at=meta.get("created_at"),
            updated_at=meta.get("updated_at"),
            model=meta.get("model"),
            message_count=message_count if message_count is not None else meta.get("message_count"),
            extra={
                "git_branch": meta.get("git_branch"),
                "file": str(path),
            },
        )


# ---------------------------------------------------------------------------
# JSONL scanning and rendering
# ---------------------------------------------------------------------------


def _encode_project_path(p: Path) -> str:
    """Match Claude Code's project-dir encoding: non-alphanumeric → '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(p))


_SKIP_TYPES = {"file-history-snapshot", "permission-mode", "last-prompt", "system"}

# Auto-injected XML blocks in user content that we strip before rendering.
# Matches <system-reminder>, <command-*>, and <local-command-*> tag families
# (covers system-reminder, command-name/message/args, and
# local-command-caveat/stdout/stderr plus any future variants).
_INJECTED_RE = re.compile(
    r"<(system-reminder|(?:local-)?command-[a-z-]+)>.*?</\1>",
    re.DOTALL,
)

_TOOL_OUTPUT_MAX = 500


def _strip_injected(text: str) -> str:
    """Remove Claude Code's auto-injected XML blocks from user content."""
    return _INJECTED_RE.sub("", text).strip()


def _first_meaningful_line(text: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if s:
            return s
    return text.strip()


def _extract_user_text(content) -> str:
    """Pull a real user-typed string out of a ``user`` record's ``message.content``.

    ``content`` is either a plain string or a list of content blocks. Returns
    the first non-empty text after stripping auto-injected tag blocks. Used
    for title extraction and search indexing — ignores tool_result blocks.
    """
    if isinstance(content, str):
        return _strip_injected(content)
    if not isinstance(content, list):
        return ""
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") != "text":
            continue  # skip tool_result etc.
        stripped = _strip_injected(block.get("text") or "")
        if stripped:
            return stripped
    return ""


def _scan_session(path: Path) -> Optional[dict]:
    """Single-pass scan of a session file to extract list-view metadata."""
    title: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    message_count = 0
    cwd: Optional[str] = None
    git_branch: Optional[str] = None
    model: Optional[str] = None
    session_id: Optional[str] = None

    try:
        fh = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return None

    with fh as f:
        for raw in f:
            line = raw.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = rec.get("type")
            if t in _SKIP_TYPES:
                continue
            if t not in ("user", "assistant"):
                continue
            if rec.get("isSidechain"):
                continue

            message_count += 1
            if session_id is None:
                session_id = rec.get("sessionId")
            if cwd is None:
                cwd = rec.get("cwd")
                git_branch = rec.get("gitBranch")

            ts = to_datetime(rec.get("timestamp"))
            if ts:
                if created_at is None:
                    created_at = ts
                updated_at = ts

            if title is None and t == "user":
                msg = rec.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                candidate = _extract_user_text(content)
                if candidate:
                    title = _first_meaningful_line(candidate)[:120]

            if model is None and t == "assistant":
                msg = rec.get("message")
                if isinstance(msg, dict):
                    model = msg.get("model")

    if message_count == 0:
        return None
    return {
        "title": title,
        "session_id": session_id,
        "cwd": cwd,
        "git_branch": git_branch,
        "model": model,
        "created_at": created_at,
        "updated_at": updated_at,
        "message_count": message_count,
    }


def _parse_messages(path: Path) -> Iterator[Message]:
    try:
        fh = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh as f:
        for raw in f:
            line = raw.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = rec.get("type")
            if t in _SKIP_TYPES or t not in ("user", "assistant"):
                continue
            if rec.get("isSidechain"):
                continue

            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            ts = to_datetime(rec.get("timestamp"))
            model = msg.get("model") if t == "assistant" else None
            yield from _render_content(t, msg.get("content"), ts, model)


def _render_content(
    role: str,
    content,
    ts: Optional[datetime],
    model: Optional[str],
) -> Iterator[Message]:
    # Plain string content = a real user prompt (stripped of injected tags).
    if isinstance(content, str):
        stripped = _strip_injected(content)
        if stripped:
            yield Message(role=role, text=stripped, created_at=ts, model=model)
        return

    if not isinstance(content, list):
        return

    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")

        if btype == "text":
            text = (block.get("text") or "").strip()
            if text:
                yield Message(role=role, text=text, created_at=ts, model=model)

        elif btype == "thinking":
            text = (block.get("thinking") or "").strip()
            if text:
                yield Message(role="reasoning", text=text, created_at=ts, model=model)

        elif btype == "tool_use":
            name = str(block.get("name") or "tool")
            input_ = block.get("input")
            if input_ is None:
                body = ""
            else:
                try:
                    body = json.dumps(input_, ensure_ascii=False)[:_TOOL_OUTPUT_MAX]
                except (TypeError, ValueError):
                    body = str(input_)[:_TOOL_OUTPUT_MAX]
            yield Message(
                role="tool",
                text=body,
                tool_name=name,
                created_at=ts,
                model=model,
            )

        elif btype == "tool_result":
            rc = block.get("content")
            if isinstance(rc, str):
                body = rc
            elif isinstance(rc, list):
                parts: list[str] = []
                for r in rc:
                    if isinstance(r, dict) and r.get("type") == "text":
                        t = r.get("text") or ""
                        if t:
                            parts.append(t)
                body = "\n".join(parts)
            else:
                body = ""
            body = body.strip()
            if body:
                yield Message(
                    role="tool",
                    text=body[:_TOOL_OUTPUT_MAX],
                    tool_name="output",
                    created_at=ts,
                    model=model,
                )
