"""Shared helpers: safe SQLite open, time parsing, token estimation."""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional


def ro_connect(path: Path) -> sqlite3.Connection:
    """Open a SQLite database strictly read-only, WAL-aware.

    Using ``mode=ro`` prevents any writes. We do NOT use ``immutable=1`` because
    these databases may be actively written by the host app, and immutable mode
    would skip reading the live WAL file.
    """
    if not path.exists():
        raise FileNotFoundError(path)
    uri = f"file:{path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


_SINCE_RE = re.compile(r"^(\d+)\s*(m|h|d|w)$")


def parse_since(spec: Optional[str]) -> Optional[datetime]:
    """Parse a relative duration like '7d' / '24h' / '30m' / '2w' into a UTC datetime."""
    if not spec:
        return None
    m = _SINCE_RE.match(spec.strip().lower())
    if not m:
        raise ValueError(f"invalid --since value: {spec!r} (use e.g. 30m, 24h, 7d, 2w)")
    n, unit = int(m.group(1)), m.group(2)
    delta = {
        "m": timedelta(minutes=n),
        "h": timedelta(hours=n),
        "d": timedelta(days=n),
        "w": timedelta(weeks=n),
    }[unit]
    return datetime.now(tz=timezone.utc) - delta


def to_datetime(value) -> Optional[datetime]:
    """Coerce a timestamp in unknown format to a UTC datetime.

    Accepts: ISO-8601 string, unix seconds, unix milliseconds, or None.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        # Heuristic: values above ~10^12 are almost certainly milliseconds.
        if value > 1e12:
            return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc)
        return datetime.fromtimestamp(value, tz=timezone.utc)
    if isinstance(value, str):
        try:
            # Handle trailing Z
            s = value.rstrip("Z")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            try:
                n = float(value)
                return to_datetime(n)
            except ValueError:
                return None
    return None


def estimate_tokens(text: str) -> int:
    """Rough token estimate for budgeting (no tokenizer dep)."""
    if not text:
        return 0
    # ~4 chars per token is a safe overestimate for mixed prose/code.
    return max(1, len(text) // 4)


def format_relative(dt: Optional[datetime]) -> str:
    if dt is None:
        return "?"
    now = datetime.now(tz=timezone.utc)
    delta = now - dt
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return dt.isoformat(sep=" ", timespec="minutes")
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    if seconds < 86400 * 14:
        return f"{seconds // 86400}d ago"
    return dt.strftime("%Y-%m-%d")


def extract_lexical_text(node) -> str:
    """Recursively pull text nodes from a Lexical richText JSON tree."""
    if not isinstance(node, dict):
        return ""
    if node.get("type") == "text":
        return node.get("text", "") or ""
    children = node.get("children")
    if isinstance(children, list):
        return "".join(extract_lexical_text(c) for c in children)
    if "root" in node and isinstance(node["root"], dict):
        return extract_lexical_text(node["root"])
    return ""
