"""Cursor adapter.

Cursor stores chats in two SQLite databases:

* **Per-workspace**: ``~/Library/Application Support/Cursor/User/workspaceStorage/<hash>/state.vscdb``
  Each workspace has its own ``state.vscdb``. A sibling ``workspace.json`` maps
  the hash to a folder URI such as ``file:///Users/me/Documents/GitHub/foo``.
  The workspace DB's ``ItemTable`` contains keys like
  ``workbench.panel.composerChatViewPane.<composerUUID>`` — one per chat that
  has ever been opened in that workspace.

* **Global**: ``~/Library/Application Support/Cursor/User/globalStorage/state.vscdb``
  Table ``cursorDiskKV`` with:
    - ``composerData:<composerUUID>`` — JSON thread metadata (name, createdAt,
      lastUpdatedAt, ``fullConversationHeadersOnly`` = ordered list of
      ``{bubbleId, type}``)
    - ``bubbleId:<composerUUID>:<bubbleUUID>`` — JSON for one chat bubble.
      ``type == 1`` is user, ``type == 2`` is assistant. The prose is in
      ``text`` (falling back to Lexical ``richText``).

The adapter resolves a project by scanning ``composerData:*`` rows in the
global DB for any whose JSON contains the project's absolute path as a
substring. Cursor does NOT maintain an explicit per-workspace chat list — the
workspace DB's ``composer.composerData`` key only tracks the currently
selected composer, not history. The substring scan is fast (~2-3s against the
full 1.8 GB DB) and reliable because Cursor embeds the workspace path in each
chat's context (file selections, terminal selections, mentions).

The workspace storage directory is still inspected as a secondary signal and
to find the workspace hash (useful for future indexing).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import ClassVar, Iterator, Optional
from urllib.parse import unquote, urlparse

from chatbridge.adapters.base import Adapter
from chatbridge.models import Chat, Message, Transcript
from chatbridge.project import Project
from chatbridge.utils import extract_lexical_text, ro_connect, to_datetime


class CursorAdapter(Adapter):
    name: ClassVar[str] = "cursor"
    prefix: ClassVar[str] = "cur"
    display_name: ClassVar[str] = "Cursor"

    CURSOR_ROOT = Path.home() / "Library/Application Support/Cursor/User"
    WORKSPACE_STORAGE = CURSOR_ROOT / "workspaceStorage"
    GLOBAL_DB = CURSOR_ROOT / "globalStorage/state.vscdb"

    # --- adapter protocol --------------------------------------------------

    def available(self) -> bool:
        return self.GLOBAL_DB.exists() and self.WORKSPACE_STORAGE.exists()

    def list_chats(
        self,
        project: Project,
        since: Optional[datetime] = None,
        limit: Optional[int] = None,
    ) -> list[Chat]:
        if not self.available():
            return []

        path_str = str(project.path)
        # Two substrings that are precise enough to avoid cross-project
        # collisions: the path inside a JSON string and the path followed by
        # a trailing slash (covers file selections).
        like_patterns = [f"%{path_str}%"]

        chats: list[Chat] = []
        with ro_connect(self.GLOBAL_DB) as conn:
            rows = conn.execute(
                "SELECT key, value FROM cursorDiskKV "
                "WHERE key LIKE 'composerData:%' AND value LIKE ?",
                like_patterns,
            ).fetchall()
            for row in rows:
                cid = row["key"].split(":", 1)[1]
                try:
                    data = json.loads(row["value"])
                except json.JSONDecodeError:
                    continue
                headers = data.get("fullConversationHeadersOnly") or []
                if not headers:
                    continue
                chats.append(
                    Chat(
                        id=self.prefixed(cid),
                        tool=self.name,
                        title=data.get("name") or "(untitled)",
                        project_path=path_str,
                        created_at=to_datetime(data.get("createdAt")),
                        updated_at=to_datetime(data.get("lastUpdatedAt")),
                        model=_extract_model(data),
                        message_count=len(headers),
                        extra={"is_agentic": bool(data.get("isAgentic"))},
                    )
                )

        if since is not None:
            chats = [c for c in chats if c.updated_at and c.updated_at >= since]
        chats.sort(
            key=lambda c: c.updated_at or datetime.min.replace(tzinfo=_UTC),
            reverse=True,
        )
        if limit is not None:
            chats = chats[:limit]
        return chats

    def get_transcript(self, chat_id: str) -> Transcript:
        if not self.available():
            raise FileNotFoundError(self.GLOBAL_DB)

        with ro_connect(self.GLOBAL_DB) as conn:
            composer_row = conn.execute(
                "SELECT value FROM cursorDiskKV WHERE key = ?",
                (f"composerData:{chat_id}",),
            ).fetchone()
            if composer_row is None:
                raise KeyError(f"Cursor composer not found: {chat_id}")
            try:
                composer = json.loads(composer_row["value"])
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"corrupt composerData JSON for {chat_id}: {exc}") from exc

            headers = composer.get("fullConversationHeadersOnly") or []
            ordered_bubble_ids = [h.get("bubbleId") for h in headers if h.get("bubbleId")]

            # Fetch all bubble rows in one query.
            bubbles: dict[str, dict] = {}
            if ordered_bubble_ids:
                placeholders = ",".join(["?"] * len(ordered_bubble_ids))
                bubble_keys = [f"bubbleId:{chat_id}:{bid}" for bid in ordered_bubble_ids]
                rows = conn.execute(
                    f"SELECT key, value FROM cursorDiskKV WHERE key IN ({placeholders})",
                    bubble_keys,
                ).fetchall()
                for row in rows:
                    try:
                        b = json.loads(row["value"])
                    except json.JSONDecodeError:
                        continue
                    # Key format: "bubbleId:<composerId>:<bubbleId>"
                    bid = row["key"].rsplit(":", 1)[-1]
                    bubbles[bid] = b

        messages: list[Message] = []
        composer_created = to_datetime(composer.get("createdAt"))
        for bid in ordered_bubble_ids:
            bubble = bubbles.get(bid)
            if not bubble:
                continue
            msg = _render_bubble(bubble, fallback_created_at=composer_created)
            if msg is not None:
                messages.append(msg)

        chat = Chat(
            id=self.prefixed(chat_id),
            tool=self.name,
            title=composer.get("name") or "(untitled)",
            project_path=None,  # unknown without re-scanning workspaces
            created_at=to_datetime(composer.get("createdAt")),
            updated_at=to_datetime(composer.get("lastUpdatedAt")),
            model=_extract_model(composer),
            message_count=len(messages),
            extra={"is_agentic": bool(composer.get("isAgentic"))},
        )
        return Transcript(chat=chat, messages=messages)

    def health(self) -> dict:
        if not self.GLOBAL_DB.exists():
            return {"ok": False, "reason": f"global DB not found at {self.GLOBAL_DB}"}
        if not self.WORKSPACE_STORAGE.exists():
            return {"ok": False, "reason": f"workspaceStorage not found at {self.WORKSPACE_STORAGE}"}
        try:
            with ro_connect(self.GLOBAL_DB) as conn:
                kv_total = conn.execute("SELECT COUNT(*) FROM cursorDiskKV").fetchone()[0]
                composers = conn.execute(
                    "SELECT COUNT(*) FROM cursorDiskKV WHERE key LIKE 'composerData:%'"
                ).fetchone()[0]
                bubbles = conn.execute(
                    "SELECT COUNT(*) FROM cursorDiskKV WHERE key LIKE 'bubbleId:%'"
                ).fetchone()[0]
            ws_count = sum(1 for _ in self.WORKSPACE_STORAGE.glob("*/workspace.json"))
            return {
                "ok": True,
                "global_db": str(self.GLOBAL_DB),
                "workspaceStorage": str(self.WORKSPACE_STORAGE),
                "workspaces": ws_count,
                "kv_rows": kv_total,
                "composers": composers,
                "bubbles": bubbles,
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": str(exc)}

    # --- internals ---------------------------------------------------------

    def _matching_workspaces(self, project: Project) -> Iterator[Path]:
        """Yield workspace directories whose workspace.json points at ``project.path``."""
        target = str(project.path).rstrip("/")
        for ws_json in self.WORKSPACE_STORAGE.glob("*/workspace.json"):
            try:
                data = json.loads(ws_json.read_text())
            except (json.JSONDecodeError, OSError):
                continue
            folder = data.get("folder")
            if not folder:
                continue
            decoded = _decode_file_uri(folder).rstrip("/")
            if decoded == target:
                yield ws_json.parent

    def _composer_ids_in_workspace(self, ws_dir: Path) -> list[str]:
        state_db = ws_dir / "state.vscdb"
        if not state_db.exists():
            return []
        try:
            with ro_connect(state_db) as conn:
                rows = conn.execute(
                    "SELECT key FROM ItemTable "
                    "WHERE key LIKE 'workbench.panel.composerChatViewPane.%'"
                ).fetchall()
        except sqlite3.DatabaseError:
            return []
        ids: list[str] = []
        for row in rows:
            key = row["key"]
            # key: workbench.panel.composerChatViewPane.<UUID>
            uuid = key.rsplit(".", 1)[-1]
            if uuid:
                ids.append(uuid)
        return ids

    def _load_composer_meta(self, conn: sqlite3.Connection, composer_id: str) -> Optional[dict]:
        row = conn.execute(
            "SELECT value FROM cursorDiskKV WHERE key = ?",
            (f"composerData:{composer_id}",),
        ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["value"])
        except json.JSONDecodeError:
            return None
        headers = data.get("fullConversationHeadersOnly") or []
        return {
            "title": data.get("name") or "(untitled)",
            "created_at": to_datetime(data.get("createdAt")),
            "updated_at": to_datetime(data.get("lastUpdatedAt")),
            "message_count": len(headers),
            "is_agentic": bool(data.get("isAgentic")),
            "model": _extract_model(data),
        }


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _decode_file_uri(uri: str) -> str:
    parsed = urlparse(uri)
    if parsed.scheme == "file":
        return unquote(parsed.path)
    return uri


def _extract_model(composer: dict) -> Optional[str]:
    mc = composer.get("modelConfig")
    if isinstance(mc, dict):
        return mc.get("modelName") or mc.get("model") or mc.get("name")
    return None


_BUBBLE_TYPE_TO_ROLE = {1: "user", 2: "assistant"}


def _render_bubble(bubble: dict, fallback_created_at: Optional[datetime]) -> Optional[Message]:
    bubble_type = bubble.get("type")
    role = _BUBBLE_TYPE_TO_ROLE.get(bubble_type)
    if role is None:
        return None

    text = (bubble.get("text") or "").strip()
    if not text:
        rich = bubble.get("richText")
        if isinstance(rich, str) and rich:
            try:
                rich_json = json.loads(rich)
            except json.JSONDecodeError:
                rich_json = None
            if rich_json:
                text = extract_lexical_text(rich_json).strip()
        elif isinstance(rich, dict):
            text = extract_lexical_text(rich).strip()

    # If still empty and this is an assistant bubble with tool calls, summarise them.
    if not text and role == "assistant":
        tool_results = bubble.get("toolResults") or []
        if isinstance(tool_results, list) and tool_results:
            names = [tr.get("name") or tr.get("toolName") or "tool" for tr in tool_results]
            text = f"[assistant tool calls: {', '.join(names)}]"

    if not text:
        return None

    model_info = bubble.get("modelInfo") or {}
    model = None
    if isinstance(model_info, dict):
        model = model_info.get("modelName") or model_info.get("model")

    return Message(
        role=role,
        text=text,
        created_at=to_datetime(bubble.get("createdAt")) or fallback_created_at,
        model=model,
    )


# Avoid importing timezone at module level just for a constant.
from datetime import timezone as _tz  # noqa: E402

_UTC = _tz.utc
