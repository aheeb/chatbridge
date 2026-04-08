"""Human- and agent-friendly output formatting."""
from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from typing import Iterable

from chatbridge.models import Chat, Message, Transcript
from chatbridge.utils import estimate_tokens, format_relative


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------


def _json_default(obj):
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"not serializable: {type(obj)}")


def chats_to_json(chats: Iterable[Chat]) -> str:
    return json.dumps(
        [asdict(c) for c in chats], indent=2, default=_json_default, ensure_ascii=False
    )


def transcript_to_json(transcript: Transcript) -> str:
    return json.dumps(
        {"chat": asdict(transcript.chat), "messages": [asdict(m) for m in transcript.messages]},
        indent=2,
        default=_json_default,
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# Chat list
# ---------------------------------------------------------------------------


def format_chat_list(chats: list[Chat]) -> str:
    if not chats:
        return "(no chats found)"
    rows = [
        ("TOOL", "ID", "WHEN", "MSGS", "MODEL", "TITLE"),
    ]
    for c in chats:
        rows.append(
            (
                c.tool,
                c.id,
                format_relative(c.updated_at),
                str(c.message_count if c.message_count is not None else "?"),
                (c.model or "-")[:18],
                (c.title or "")[:70],
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = []
    for i, row in enumerate(rows):
        line = "  ".join(cell.ljust(widths[j]) for j, cell in enumerate(row))
        lines.append(line.rstrip())
        if i == 0:
            lines.append("  ".join("-" * w for w in widths))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Transcript (markdown)
# ---------------------------------------------------------------------------


_ROLE_EMOJI = {
    "user": "👤",
    "assistant": "🤖",
    "tool": "🔧",
    "reasoning": "💭",
    "system": "⚙️",
}


def _render_header(chat: Chat) -> str:
    lines = [f"# {chat.title}"]
    meta = []
    meta.append(f"tool: **{chat.tool}**")
    meta.append(f"id: `{chat.id}`")
    if chat.model:
        meta.append(f"model: `{chat.model}`")
    if chat.updated_at:
        meta.append(f"updated: {chat.updated_at.isoformat(sep=' ', timespec='seconds')}")
    if chat.message_count is not None:
        meta.append(f"messages: {chat.message_count}")
    if chat.project_path:
        meta.append(f"project: `{chat.project_path}`")
    lines.append(" · ".join(meta))
    lines.append("")
    return "\n".join(lines)


def _render_message(msg: Message) -> str:
    emoji = _ROLE_EMOJI.get(msg.role, "•")
    header_bits = [f"## {emoji} {msg.role}"]
    if msg.tool_name:
        header_bits[0] += f" — {msg.tool_name}"
    if msg.created_at:
        header_bits.append(f"*{msg.created_at.isoformat(sep=' ', timespec='seconds')}*")
    lines = [" ".join(header_bits), "", msg.text.rstrip(), ""]
    return "\n".join(lines)


def format_transcript(transcript: Transcript) -> str:
    parts = [_render_header(transcript.chat)]
    for msg in transcript.messages:
        parts.append(_render_message(msg))
    return "\n".join(parts).rstrip() + "\n"


def format_transcript_brief(transcript: Transcript, max_chars: int = 600) -> str:
    c = transcript.chat
    first_user = next((m for m in transcript.messages if m.role == "user"), None)
    last_assistant = next(
        (m for m in reversed(transcript.messages) if m.role == "assistant"), None
    )
    pieces = [f"### [{c.tool}] {c.title}"]
    meta = [f"`{c.id}`"]
    if c.updated_at:
        meta.append(format_relative(c.updated_at))
    if c.model:
        meta.append(c.model)
    if c.message_count is not None:
        meta.append(f"{c.message_count} msgs")
    pieces.append(" · ".join(meta))
    if first_user:
        snippet = first_user.text.strip().replace("\n", " ")
        if len(snippet) > max_chars:
            snippet = snippet[: max_chars - 1] + "…"
        pieces.append(f"**first user prompt:** {snippet}")
    if last_assistant and last_assistant is not first_user:
        snippet = last_assistant.text.strip().replace("\n", " ")
        if len(snippet) > max_chars:
            snippet = snippet[: max_chars - 1] + "…"
        pieces.append(f"**last assistant reply:** {snippet}")
    pieces.append("")
    return "\n\n".join(pieces)


# ---------------------------------------------------------------------------
# Recent / agent-bridge bundle
# ---------------------------------------------------------------------------


def format_recent_bundle(
    transcripts: list[Transcript],
    max_tokens: int,
    mode: str = "full",
) -> str:
    """Bundle multiple transcripts into a single markdown blob, newest first,
    respecting a token budget. ``mode`` is 'full' or 'brief'.
    """
    if not transcripts:
        return "(no recent chats found for this project across any tool)"

    header = (
        f"# chatbridge: {len(transcripts)} recent chat(s) across tools\n"
        f"*budget: ~{max_tokens} tokens · mode: {mode}*\n"
    )
    parts: list[str] = [header]
    used = estimate_tokens(header)
    included = 0
    for t in transcripts:
        rendered = (
            format_transcript(t) if mode == "full" else format_transcript_brief(t)
        )
        cost = estimate_tokens(rendered)
        if used + cost > max_tokens and included > 0:
            # Budget exhausted after at least one chat already fits.
            parts.append(
                f"\n---\n*[truncated: {len(transcripts) - included} older chat(s) "
                f"omitted to fit token budget]*\n"
            )
            break
        if used + cost > max_tokens and included == 0 and mode == "full":
            # First chat alone blows the budget — emit a brief for it instead.
            rendered = format_transcript_brief(t)
            cost = estimate_tokens(rendered)
        parts.append("\n---\n")
        parts.append(rendered)
        used += cost + estimate_tokens("\n---\n")
        included += 1
    return "".join(parts).rstrip() + "\n"
